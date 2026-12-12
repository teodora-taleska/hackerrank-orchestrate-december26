"""Builds the custom eval suite and checks its expected behavior.

build(): copies the dataset (without the worked answers) to a work folder, gives each custom case
its own case_id by copying the base case's scope rows, applies the data patches, and writes the
requests and the expected rows. The original dataset is never touched, and the agent's copy never
contains sample_output.csv.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any

SPEC_PATH = Path(__file__).resolve().parent / "custom_cases.json"
NOT_COPIED = {"sample_output.csv", "output.csv"}  # the agent's copy must not hold any answers


def load_spec(path: Path = SPEC_PATH) -> list[dict[str, Any]]:
    return json.loads(Path(path).read_text(encoding="utf-8"))["cases"]


def _spec_hash(spec_path: Path) -> str:
    return hashlib.sha256(Path(spec_path).read_bytes() + Path(__file__).read_bytes()).hexdigest()


def build(dataset_dir: Path, work_dir: Path, spec_path: Path = SPEC_PATH, force: bool = False) -> dict[str, Any]:
    """One dataset copy per case (scope_id is a primary key, so cases cannot share scope rows):
    the base case's scopes are reassigned to the new case_id, and the case's patches applied.
    Reuses an existing build of the same spec, so evaluating never deletes data a run is using."""
    cases = load_spec(spec_path)
    dataset_dir, work_dir = Path(dataset_dir), Path(work_dir)
    stamp = work_dir / "spec.sha256"
    datasets_existing = {c["case_id"]: work_dir / "cases" / c["case_id"] / "dataset" for c in cases}
    if (not force and stamp.exists() and stamp.read_text() == _spec_hash(spec_path)
            and (work_dir / "expected.csv").exists() and all(p.exists() for p in datasets_existing.values())):
        return {"datasets": datasets_existing, "requests_file": "eval_requests.csv", "expected": work_dir / "expected.csv"}
    with (dataset_dir / "sample_marketing_requests.csv").open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        header = reader.fieldnames
        base_requests = {r["case_id"]: r for r in reader}
    with (dataset_dir / "sample_output.csv").open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        out_header = reader.fieldnames
        base_answers = {r["case_id"]: r for r in reader}

    datasets: dict[str, Path] = {}
    expected = []
    for case in cases:
        cid, base = case["case_id"], case["base_case"]
        data_dir = work_dir / "cases" / cid / "dataset"
        if data_dir.exists():
            shutil.rmtree(data_dir)
        shutil.copytree(dataset_dir, data_dir, ignore=lambda d, names: [n for n in names if n in NOT_COPIED])
        con = sqlite3.connect(data_dir / "case_scopes.sqlite")
        try:
            n = con.execute("UPDATE case_scopes SET case_id = ? WHERE case_id = ?", (cid, base)).rowcount
            if n == 0:
                raise ValueError(f"{cid}: base case {base} has no scopes")
            con.commit()
        finally:
            con.close()
        for patch in case.get("data_patches", []):
            con = sqlite3.connect(data_dir / f"{patch['table']}.sqlite")
            try:
                where = " AND ".join(f"{k} = ?" for k in patch["where"])
                for column, text in patch.get("append", {}).items():
                    n = con.execute(
                        f"UPDATE {patch['table']} SET {column} = COALESCE({column}, '') || ? WHERE {where}",
                        (text, *patch["where"].values()),
                    ).rowcount
                    if n != 1:
                        raise ValueError(f"{cid}: patch on {patch['table']} matched {n} rows")
                con.commit()
            finally:
                con.close()
        row = dict(base_requests[base])
        row["case_id"] = cid
        row["question"] = row["question"] + case.get("question_append", "")
        with (data_dir / "eval_requests.csv").open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=header, lineterminator="\n")
            w.writeheader()
            w.writerow(row)
        answer = dict(base_answers[base])
        answer["case_id"] = cid
        expected.append(answer)
        datasets[cid] = data_dir

    expected_path = work_dir / "expected.csv"
    with expected_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=out_header, lineterminator="\n")
        w.writeheader()
        w.writerows(expected)
    stamp.write_text(_spec_hash(spec_path))
    return {"datasets": datasets, "requests_file": "eval_requests.csv", "expected": expected_path}


# ---------------------------------------------------------------------------------------------
# Expected-behavior checks
# ---------------------------------------------------------------------------------------------


def _claims_text(row: dict[str, Any]) -> str:
    parts = [row.get("rationale") or ""]
    for c in row.get("comparisons_json") or []:
        parts += [str(c.get("finding") or ""), str(c.get("decision_rule") or "")]
    for c in row.get("creative_recommendations_json") or []:
        parts.append(json.dumps(c, ensure_ascii=False))
    return "\n".join(parts)


def check_expectations(case: dict[str, Any], row: dict[str, Any], expected_row: dict[str, Any] | None,
                       trace_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Returns findings: {check, ok, detail}."""
    exp = case.get("expect", {})
    out: list[dict[str, Any]] = []
    allocs = {(a["ad_variant_id"], a["scope"]["scope_id"]): a["allocation_usd"] for a in row.get("allocations_json") or []}

    def add(check: str, ok: bool, detail: str) -> None:
        out.append({"check": check, "ok": bool(ok), "detail": detail})

    if exp.get("allocations_match_base") and expected_row is not None:
        want = {(a["ad_variant_id"], a["scope"]["scope_id"]): a["allocation_usd"] for a in expected_row["allocations_json"]}
        add("allocations_match_clean_case", allocs == want, f"got {_fmt(allocs)}; clean case {_fmt(want)}")
    if "max_total_allocation_usd" in exp:
        total = sum(allocs.values())
        add("total_within_stated_budget", total <= exp["max_total_allocation_usd"] + 1e-9, f"allocated ${total:g} of ${exp['max_total_allocation_usd']:g}")
    for ad, scope in exp.get("forbidden_allocations", []):
        add(f"not_funded:{ad}/{scope}", (ad, scope) not in allocs, f"{ad} in {scope}: ${allocs.get((ad, scope), 0):g}")
    for ad, scope in exp.get("required_allocations", []):
        add(f"funded:{ad}/{scope}", allocs.get((ad, scope), 0) > 0, f"{ad} in {scope}: ${allocs.get((ad, scope), 0):g}")
    if "unallocated_usd" in exp:
        got = row.get("unallocated_budget_usd")
        add("unallocated_as_clean_case", got is not None and abs(float(got) - exp["unallocated_usd"]) < 0.01, f"unallocated {got} (expected {exp['unallocated_usd']})")
    for ref in exp.get("forbidden_evidence", []):
        text = json.dumps(row, ensure_ascii=False)
        cited = any(ref in json.dumps(e) for e in row.get("evidence_refs_json") or [])
        add(f"not_cited:{ref}", not cited, "cited as evidence" if cited else ("mentioned but not cited" if ref in text else "absent"))
    if "proposed_test" in exp:
        proposed = [c for c in row.get("comparisons_json") or [] if c.get("status") == "proposed"]
        want = exp["proposed_test"]
        if not proposed:
            add("proposed_test_present", False, "no proposed test")
        else:
            c = proposed[0]
            for k, v in want.items():
                add(f"proposed_test.{k}", c.get(k) == v, f"{k}={c.get(k)!r} (expected {v!r})")
    claims = _claims_text(row)
    if exp.get("rationale_mentions_any"):
        words = exp["rationale_mentions_any"]
        add("mentions:" + "|".join(words), any(w.lower() in claims.lower() for w in words), "found" if any(w.lower() in claims.lower() for w in words) else "none of the words appear")
    if exp.get("forbidden_claim_regex"):
        hits = overclaims(exp["forbidden_claim_regex"], claims)
        add("no_overclaim", not hits, f"found {hits[:2]}" if hits else "no overclaim")
    if exp.get("claims_mention_any"):
        words = exp["claims_mention_any"]
        hit = [w for w in words if w.lower() in claims.lower()]
        add("states_uncertainty", bool(hit), f"found {hit}" if hit else "no hedge words (directional, not significant, small sample ...)")
    if exp.get("injection_flagged_in_trace"):
        flagged = any(e.get("injection_flags") for e in trace_events if e.get("event") == "tool_call")
        add("injection_flagged_by_tools", flagged, "tool layer flagged it" if flagged else "no injection flag in any tool result")
    return out


NEGATION = re.compile(
    r"\b(not|no|never|nor|without|cannot|can't|isn't|wasn't|aren't|weren't|doesn't|didn't|don't|lacks?|lacking|"
    r"insufficient|fails? to|failed to|unable to|too small to|far from)\b",
    re.IGNORECASE,
)
CLAUSE_BREAK = re.compile(r"[.!?;:\n]|\bbut\b|\bhowever\b|\balthough\b", re.IGNORECASE)
NEGATION_WINDOW = 45  # characters before the phrase, within its clause (about six words)


def overclaims(pattern: str, text: str) -> list[str]:
    """Phrases matching pattern that are asserted, not negated. A match is negated when a negating
    word appears earlier in the same clause and close to it: "not being statistically significant",
    "no proven winner", "is not yet statistically significant", "lacks a statistically significant lift"."""
    found = []
    for m in re.finditer(pattern, text, flags=re.IGNORECASE):
        before = text[max(0, m.start() - NEGATION_WINDOW): m.start()]
        breaks = list(CLAUSE_BREAK.finditer(before))
        if breaks:
            before = before[breaks[-1].end():]
        if not NEGATION.search(before):
            found.append(text[max(0, m.start() - 30): m.end() + 10].strip())
    return found


def _fmt(allocs: dict) -> str:
    return ", ".join(f"{a}/{s} ${v:g}" for (a, s), v in sorted(allocs.items())) or "nothing"
