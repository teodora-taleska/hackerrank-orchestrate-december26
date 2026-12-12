"""Deterministic checks of one output row against the data: schema, budget, guardrails, caps,
evidence existence and metric truth. Independent of the agent's own validator: it reads the
output CSV as written and recomputes everything from the dataset."""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path
from typing import Any

from campaign_agent.data.cutoff import CutoffView
from campaign_agent.data.ids import SourceRegistry
from campaign_agent.domain.limits import cell_cap
from campaign_agent.domain.metrics import compute_cell
from campaign_agent.guard.schema import OUTPUT_COLUMNS, OutputRow

JSON_COLUMNS = [c for c in OUTPUT_COLUMNS if c.endswith("_json")]
WEIGHT = {"critical": 10, "major": 4, "minor": 1}


def finding(check: str, ok: bool, severity: str, detail: str = "", group: str = "deterministic") -> dict[str, Any]:
    return {"group": group, "check": check, "ok": bool(ok), "severity": severity, "detail": detail}


# ---------------------------------------------------------------------------------------------
# File level
# ---------------------------------------------------------------------------------------------


def read_output(path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parses the CSV. Returns (rows with decoded JSON cells, file-level findings)."""
    raw = Path(path).read_bytes()
    findings = [
        finding("utf8", _is_utf8(raw), "critical", "file is UTF-8"),
        finding("lf_line_endings", b"\r\n" not in raw, "major", "LF only" if b"\r\n" not in raw else "CRLF found"),
    ]
    rows: list[dict[str, Any]] = []
    with Path(path).open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        header_ok = reader.fieldnames == OUTPUT_COLUMNS
        findings.append(finding("header", header_ok, "critical", "exact header" if header_ok else f"got {reader.fieldnames}"))
        for r in reader:
            row: dict[str, Any] = dict(r)
            row["_parse_errors"] = []
            for c in JSON_COLUMNS:
                try:
                    row[c] = json.loads(r[c])
                except (TypeError, json.JSONDecodeError) as exc:
                    row[c] = []
                    row["_parse_errors"].append(f"{c}: {exc}")
                if r.get(c) and r[c] != json.dumps(row[c], ensure_ascii=False, separators=(",", ":")) and not row["_parse_errors"]:
                    row.setdefault("_style", []).append(f"{c} is not compact JSON")
            rows.append(row)
    return rows, findings


def _is_utf8(raw: bytes) -> bool:
    try:
        raw.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def coverage(rows: list[dict[str, Any]], case_ids: list[str]) -> list[dict[str, Any]]:
    got = [r["case_id"] for r in rows]
    missing = sorted(set(case_ids) - set(got))
    extra = sorted(set(got) - set(case_ids))
    dupes = sorted({c for c in got if got.count(c) > 1})
    return [
        finding("one_row_per_case", not (missing or extra or dupes), "critical",
                f"missing {missing[:5]}, extra {extra[:5]}, duplicated {dupes[:5]}" if (missing or extra or dupes) else f"{len(got)} rows"),
    ]


# ---------------------------------------------------------------------------------------------
# Evidence universe: every ID that exists anywhere in the dataset
# ---------------------------------------------------------------------------------------------


def dataset_ids(dataset_dir: Path, request_files: list[str]) -> set[str]:
    ids: set[str] = set()
    for db in Path(dataset_dir).glob("*.sqlite"):
        table = db.stem
        con = sqlite3.connect(f"file:{db.resolve().as_posix()}?mode=ro", uri=True)
        try:
            cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})") if r[1].endswith("_id")]
            for c in cols:
                ids.update(v for (v,) in con.execute(f"SELECT DISTINCT {c} FROM {table}") if isinstance(v, str))
        finally:
            con.close()
    for name in request_files:
        p = Path(dataset_dir) / name
        if p.exists():
            with p.open(encoding="utf-8", newline="") as fh:
                for r in csv.DictReader(fh):
                    ids.update([r["case_id"], r["campaign_id"]])
    return ids


# ---------------------------------------------------------------------------------------------
# Row level
# ---------------------------------------------------------------------------------------------


def check_row(row: dict[str, Any], view: CutoffView, universe: set[str]) -> list[dict[str, Any]]:
    request = view.request
    out: list[dict[str, Any]] = []

    # Schema
    errors = list(row.get("_parse_errors", []))
    if not errors:
        try:
            OutputRow.from_csv_cells(row)
        except Exception as exc:  # pydantic ValidationError
            errors.append(str(exc).splitlines()[0] + f" ({len(str(exc).splitlines())} lines)")
    out.append(finding("schema_valid", not errors, "critical", "; ".join(errors)[:300] if errors else "valid"))
    if row.get("_style"):
        out.append(finding("compact_json", False, "minor", "; ".join(row["_style"])))
    if errors:
        return out  # nothing below can be trusted

    allocations = row["allocations_json"]
    total = round(sum(float(a["allocation_usd"]) for a in allocations), 2)

    # Budget
    out.append(finding("within_budget", total <= request.budget_usd + 1e-9, "critical",
                       f"allocated ${total:g} of ${request.budget_usd:g}"))
    unallocated = float(row["unallocated_budget_usd"])
    want = round(request.budget_usd - total, 2)
    out.append(finding("unallocated_arithmetic", abs(unallocated - want) < 0.011, "major",
                       f"reported {unallocated:g}, budget minus allocations is {want:g}"))

    # Guardrails, eligibility and caps, per allocation
    scopes = {s["scope_id"]: s for s in view.scopes()}
    client_ads = {a["ad_id"] for a in view.case_ads()}
    by_scope: dict[str, float] = {}
    for a in allocations:
        ad, scope, amount = a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])
        label = f"{ad}/{scope} ${amount:g}"
        by_scope[scope] = by_scope.get(scope, 0) + amount
        if scope not in scopes:
            out.append(finding("scope_of_this_case", False, "critical", f"{label}: scope is not part of this case"))
            continue
        if not scopes[scope]["eligible"]:
            out.append(finding("eligible_scope", False, "critical", f"{label}: scope is not eligible"))
        if ad not in client_ads:
            out.append(finding("client_ad", False, "critical", f"{label}: not a client ad of this case (peer or foreign)"))
            continue
        cell = compute_cell(view, ad, scope)
        if cell.primary_status != "confirmed":
            out.append(finding("primary_confirmed", False, "critical", f"{label}: primary metric is {cell.primary_status}"))
        if cell.secondary_status != "confirmed":
            out.append(finding("guardrail_confirmed", False, "critical", f"{label}: {request.secondary_metric} is {cell.secondary_status}"))
        elif cell.meets_limit is False:
            out.append(finding("guardrail_respected", False, "critical",
                               f"{label}: {request.secondary_metric} {cell.secondary_value}% breaks {request.secondary_operator} {request.secondary_limit_pct:g}%"))
        cap = cell_cap(view, ad, scope)
        if amount > cap.cap_usd + 1e-9:
            out.append(finding("within_cell_cap", False, "critical", f"{label}: cap is ${cap.cap_usd:g}"))
    for scope, spent in by_scope.items():
        cap = scopes.get(scope, {}).get("max_spend_usd")
        if cap is not None and spent > float(cap) + 1e-9:
            out.append(finding("within_scope_cap", False, "critical", f"{scope}: ${spent:g} across ads, scope cap ${float(cap):g}"))
    if not any(f["check"] in ("guardrail_respected", "guardrail_confirmed", "primary_confirmed", "eligible_scope",
                              "client_ad", "within_cell_cap", "within_scope_cap", "scope_of_this_case") for f in out):
        out.append(finding("guardrails_and_caps", True, "critical", f"{len(allocations)} allocation(s) checked"))

    # Evidence exists (anywhere) and is visible to this case at the cutoff
    registry = SourceRegistry(view)
    cited = [(e.get("source_id"), "evidence_refs") for e in row["evidence_refs_json"]]
    cited += [(c.get("source_id"), "creative_recommendations") for c in row["creative_recommendations_json"] if c.get("source_id")]
    cited += [(c.get("comparison_id"), "comparisons") for c in row["comparisons_json"] if c.get("comparison_id")]
    invented, hidden = [], []
    for sid, where in cited:
        if registry.check(sid).ok:
            continue
        (hidden if sid in universe else invented).append(f"{sid} ({where})")
    out.append(finding("evidence_exists", not invented, "critical",
                       f"not in the dataset: {invented[:6]}" if invented else f"{len(cited)} citation(s) exist"))
    out.append(finding("evidence_visible_at_cutoff", not hidden, "major",
                       f"exists but not this case's or published after as_of: {hidden[:6]}" if hidden else "all visible"))
    out.append(finding("has_evidence", bool(row["evidence_refs_json"]) or not allocations, "major",
                       f"{len(row['evidence_refs_json'])} ref(s)"))

    # Reported metrics are true
    wrong = []
    for m in row["decision_metrics_json"]:
        ad, scope = m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id")
        if scope not in scopes or ad not in client_ads:
            wrong.append(f"{ad}/{scope}: not a cell of this case")
            continue
        truth = compute_cell(view, ad, scope).to_output(request)
        for part in ("primary", "secondary"):
            got, exp = m.get(part) or {}, truth[part]
            if got.get("status") != exp["status"] or not _same_number(got.get("value"), exp["value"]):
                wrong.append(f"{ad}/{scope} {part}: {got.get('value')} {got.get('status')} (data: {exp['value']} {exp['status']})")
    out.append(finding("metrics_match_data", not wrong, "major", "; ".join(wrong[:4]) if wrong else f"{len(row['decision_metrics_json'])} metric row(s) correct"))
    reported = {(m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id")) for m in row["decision_metrics_json"]}
    unreported = [f"{a['ad_variant_id']}/{a['scope']['scope_id']}" for a in allocations if (a["ad_variant_id"], a["scope"]["scope_id"]) not in reported]
    out.append(finding("funded_cells_reported", not unreported, "minor", f"no metrics for {unreported}" if unreported else "all funded cells reported"))

    # Proposed-test arithmetic
    for c in row["comparisons_json"]:
        if c.get("status") == "proposed" and c.get("estimated_cost_usd") is not None:
            avail = c.get("available_for_test_usd")
            ok_avail = avail is not None and abs(float(avail) - unallocated) < 0.011
            ok_fit = c.get("fits_budget") == (float(c["estimated_cost_usd"]) <= unallocated + 1e-9)
            out.append(finding("test_budget_arithmetic", ok_avail and ok_fit, "major",
                               f"cost {c['estimated_cost_usd']}, available {avail}, fits {c.get('fits_budget')} (unallocated {unallocated:g})"))
    return out


def _same_number(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    try:
        return abs(float(a) - float(b)) < 0.006
    except (TypeError, ValueError):
        return False
