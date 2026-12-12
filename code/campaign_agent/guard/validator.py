"""Hard checks on a plan before it may reach output.csv.

Each finding has a severity:
- "error": the plan breaks a hard constraint (budget, caps, eligibility, guardrail, cutoff, unknown
  source). The agent must repair it, or the fallback plan is used.
- "fixable": a mechanical inconsistency the fixer corrects itself (arithmetic, metric numbers that
  code is the authority for, rounding).
- "warning": worth recording in the trace and the evaluator; does not block.
"""

from __future__ import annotations

import collections
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from ..data.cutoff import CutoffView
from ..data.ids import SourceRegistry
from ..domain.limits import cell_cap
from ..domain.metrics import compute_cell
from .schema import OutputRow

EPS = 1e-6
MAX_RATIONALE_CHARS = 1200


@dataclass(frozen=True)
class Finding:
    severity: str
    code: str
    message: str
    path: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"severity": self.severity, "code": self.code, "message": self.message, "path": self.path}


@dataclass
class ValidationResult:
    findings: list[Finding] = field(default_factory=list)
    row: OutputRow | None = None

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "error"]

    @property
    def fixable(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "fixable"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def add(self, severity: str, code: str, message: str, path: str = "") -> None:
        self.findings.append(Finding(severity, code, message, path))


def validate_plan(plan: dict[str, Any], view: CutoffView, registry: SourceRegistry | None = None) -> ValidationResult:
    """Validate a plan given as output cells (the *_json cells already decoded into lists)."""
    result = ValidationResult()
    request = view.request
    registry = registry or SourceRegistry(view)

    # 1. Schema ---------------------------------------------------------------------------------
    try:
        row = OutputRow.from_csv_cells(plan)
    except (ValidationError, KeyError, TypeError, ValueError) as exc:
        result.add("error", "schema", f"plan does not match the output schema: {exc}")
        return result
    result.row = row
    if row.case_id != request.case_id:
        result.add("error", "case_id", f"plan is for {row.case_id}, expected {request.case_id}")

    # 2. Allocations: eligibility, evidence, caps, budget -------------------------------------
    per_scope: dict[str, float] = collections.defaultdict(float)
    seen_cells: set[tuple[str, str]] = set()
    total = 0.0
    for i, alloc in enumerate(row.allocations):
        path = f"allocations[{i}]"
        ad, scope_id = alloc.ad_variant_id, alloc.scope.scope_id
        if (ad, scope_id) in seen_cells:
            result.add("error", "duplicate_allocation", f"{ad} in {scope_id} is allocated twice", path)
        seen_cells.add((ad, scope_id))
        if alloc.allocation_usd <= 0:
            result.add("error", "non_positive_allocation", "allocations must be positive; omit unfunded cells", path)
            continue
        if abs(alloc.allocation_usd - round(alloc.allocation_usd)) > EPS:
            result.add("fixable", "fractional_allocation", "allocations are whole dollars", path)
        scope = view.scope(scope_id)
        if scope is None:
            result.add("error", "foreign_scope", f"{scope_id} is not a scope of {request.case_id}", path)
            continue
        if scope["eligible"] != 1:
            result.add("error", "ineligible_scope", f"{scope_id} is not eligible", path)
        if registry.kind(ad) != "ad":
            kind = registry.kind(ad)
            why = "a peer benchmark, never fundable" if kind == "peer_ad" else "not delivered in this case"
            result.add("error", "unfundable_ad", f"{ad} is {why}", path)
            continue
        metrics = compute_cell(view, ad, scope_id)
        if metrics.primary_status != "confirmed":
            result.add("error", "primary_not_confirmed", f"{ad} in {scope_id}: primary is {metrics.primary_status}", path)
        if metrics.secondary_status != "confirmed":
            result.add(
                "error", "secondary_not_confirmed", f"{ad} in {scope_id}: secondary is {metrics.secondary_status}", path
            )
        elif metrics.meets_limit is not True:
            result.add(
                "error",
                "guardrail_breach",
                f"{ad} in {scope_id}: {request.secondary_metric} {metrics.secondary_value}% fails "
                f"{request.secondary_operator} {request.secondary_limit_pct}%",
                path,
            )
        cap = cell_cap(view, ad, scope_id)
        if alloc.allocation_usd > cap.cap_usd + EPS:
            result.add(
                "error",
                "cap_exceeded",
                f"{ad} in {scope_id}: ${alloc.allocation_usd:g} exceeds the cap ${cap.cap_usd:g} ({'; '.join(cap.notes) or 'scope cap and ad limit'})",
                path,
            )
        per_scope[scope_id] += alloc.allocation_usd
        total += alloc.allocation_usd

    for scope_id, spent in per_scope.items():
        scope_cap = view.scope(scope_id)["max_spend_usd"]
        if scope_cap is not None and spent > scope_cap + EPS:
            result.add("error", "scope_cap_exceeded", f"{scope_id}: ${spent:g} allocated across ads exceeds the shared scope cap ${scope_cap:g}")
    if total > request.budget_usd + EPS:
        result.add("error", "over_budget", f"allocations total ${total:g} exceed the budget ${request.budget_usd:g}")

    expected_unallocated = round(request.budget_usd - total, 2)
    if abs(row.unallocated_budget_usd - expected_unallocated) > EPS:
        result.add(
            "fixable",
            "unallocated_mismatch",
            f"unallocated_budget_usd is {row.unallocated_budget_usd:g}; budget minus rollout allocations is {expected_unallocated:g}",
        )

    # 3. Decision metrics: code is the authority for every number --------------------------------
    metric_cells = set()
    for i, dm in enumerate(row.decision_metrics):
        path = f"decision_metrics[{i}]"
        cell = (dm.ad_variant_id, dm.scope.scope_id)
        metric_cells.add(cell)
        if view.scope(dm.scope.scope_id) is None or registry.kind(dm.ad_variant_id) not in ("ad", "peer_ad"):
            result.add("error", "metric_unknown_cell", f"{cell} is not an ad and scope of this case", path)
            continue
        truth = compute_cell(view, *cell).to_output(request)
        for part in ("primary", "secondary"):
            got = getattr(dm, part)
            exp = truth[part]
            for key in ("name", "value", "status", "unit") + (("operator", "limit", "meets_limit") if part == "secondary" else ()):
                g, e = getattr(got, key), exp[key]
                same = (abs(g - e) < 0.006) if isinstance(g, (int, float)) and isinstance(e, (int, float)) and not isinstance(g, bool) else g == e
                if not same:
                    result.add("fixable", "metric_mismatch", f"{cell} {part}.{key} is {g!r}; computed {e!r}", path)
    for cell in seen_cells - metric_cells:
        result.add("fixable", "missing_metric", f"allocated cell {cell} has no decision_metrics entry")

    # 4. Comparisons ----------------------------------------------------------------------------
    unallocated = expected_unallocated
    for i, cmp_ in enumerate(row.comparisons):
        path = f"comparisons[{i}]"
        if cmp_.status == "analyzed":
            if not cmp_.comparison_id or registry.kind(cmp_.comparison_id) != "ab_test":
                result.add("error", "unknown_comparison", f"{cmp_.comparison_id!r} is not a recorded test available by the cutoff", path)
            else:
                recorded = registry.comparison_arms.get(cmp_.comparison_id, set())
                if set(cmp_.arms) != recorded:
                    result.add("fixable", "arm_mismatch", f"arms {cmp_.arms} differ from recorded {sorted(recorded)}", path)
            if not (cmp_.finding or "").strip():
                result.add("error", "missing_finding", "an analyzed comparison needs a finding", path)
        else:
            if cmp_.comparison_id is not None:
                result.add("fixable", "proposed_with_id", "a proposed comparison must have a null comparison_id", path)
            if not (cmp_.decision_rule or "").strip():
                result.add("error", "missing_decision_rule", "a proposed comparison needs a decision_rule", path)
            if cmp_.estimated_cost_usd is not None:
                if cmp_.available_for_test_usd is None or abs(cmp_.available_for_test_usd - unallocated) > EPS:
                    result.add("fixable", "available_for_test", f"available_for_test_usd must equal the unallocated budget {unallocated:g}", path)
                fits = cmp_.estimated_cost_usd <= unallocated + EPS
                if cmp_.fits_budget is not fits:
                    result.add("fixable", "fits_budget", f"fits_budget must be {fits} (${cmp_.estimated_cost_usd:g} vs ${unallocated:g})", path)
        for name in ("arms", "varied", "held_fixed"):
            if not getattr(cmp_, name):
                result.add("warning", f"empty_{name}", f"{name} is empty", path)

    # 5. Evidence and creative sources -----------------------------------------------------------
    # An invented or out-of-scope citation supports nothing, so dropping it never changes a decision:
    # the fixer removes it when real citations remain. With no real citation left, the plan must be
    # repaired, because a plan with no checkable evidence cannot be accepted.
    valid_refs = sum(registry.check(r.source_id).ok for r in row.evidence_refs)
    for i, ref in enumerate(row.evidence_refs):
        check = registry.check(ref.source_id)
        if not check.ok:
            severity = "fixable" if valid_refs else "error"
            result.add(severity, "bad_source", f"{ref.source_id}: {check.reason}", f"evidence_refs[{i}]")
    for i, rec in enumerate(row.creative_recommendations):
        path = f"creative_recommendations[{i}]"
        if rec.ad_variant_id is not None and registry.kind(rec.ad_variant_id) not in ("ad", "peer_ad"):
            result.add("error", "creative_unknown_ad", f"{rec.ad_variant_id} is not an ad of this case", path)
        if rec.source_id is not None and not registry.check(rec.source_id).ok:
            result.add("fixable", "bad_source", f"{rec.source_id}: {registry.check(rec.source_id).reason} (source_id will be cleared)", path)
    if row.evidence_refs and not valid_refs:
        result.add("error", "no_valid_evidence", "none of the cited source IDs exist in this case's evidence; cite IDs returned by the tools")
    elif row.allocations and not row.evidence_refs:
        result.add("error", "no_evidence", "funded plans must cite evidence")

    # 6. Rationale hygiene -----------------------------------------------------------------------
    if len(row.rationale) > MAX_RATIONALE_CHARS:
        result.add("fixable", "rationale_too_long", f"rationale is {len(row.rationale)} characters (max {MAX_RATIONALE_CHARS})")
    if "\n" in row.rationale or "\r" in row.rationale:
        result.add("fixable", "rationale_newline", "rationale must be one line")
    return result
