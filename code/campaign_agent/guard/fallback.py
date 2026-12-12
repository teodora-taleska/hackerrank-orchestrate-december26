"""Conservative plan computed by code, used only when the agent fails to produce a valid plan
(turn or repair limit reached, model declined, provider error). It is labelled as a fallback in the
rationale and the trace so the evaluator never mistakes it for agent output."""

from __future__ import annotations

import collections
from typing import Any

from ..data.cutoff import CutoffView
from ..domain.limits import cell_cap
from ..domain.metrics import all_cells


def _efficiency(objective: str, cell) -> float:
    spend = cell.spend_usd or 0.0
    if objective == "cost_per_outcome":
        return -(cell.primary_value or float("inf"))
    if objective == "net_value":
        return (cell.primary_value or 0.0) / spend if spend else float("-inf")
    return (cell.outcomes or 0) / spend if spend else float("-inf")


def fallback_plan(view: CutoffView, reason: str) -> dict[str, Any]:
    request = view.request
    cells = all_cells(view, eligible_only=True)
    fundable = sorted(
        (c for c in cells if c.fundable),
        key=lambda c: (-_efficiency(request.objective, c), c.scope_id, c.ad_id),
    )
    remaining = float(request.budget_usd)
    used_by_scope: dict[str, float] = collections.defaultdict(float)
    allocations = []
    for c in fundable:
        if remaining < 1:
            break
        cap = cell_cap(view, c.ad_id, c.scope_id)
        scope_cap = cap.scope_cap_usd if cap.scope_cap_usd is not None else cap.cap_usd
        room = min(cap.cap_usd, scope_cap - used_by_scope[c.scope_id], remaining)
        amount = int(room)  # whole dollars, never above a cap
        if amount <= 0:
            continue
        allocations.append({"ad_variant_id": c.ad_id, "scope": {"scope_id": c.scope_id}, "allocation_usd": amount})
        used_by_scope[c.scope_id] += amount
        remaining -= amount
    metrics = [c.to_output(request) for c in cells if c.delivery_ids]
    refs = [{"source_id": request.case_id, "detail": f"budget ${request.budget_usd:g}; {request.secondary_metric} {request.secondary_operator} {request.secondary_limit_pct:g}%"}]
    for a in allocations:
        c = next(x for x in fundable if x.ad_id == a["ad_variant_id"] and x.scope_id == a["scope"]["scope_id"])
        for rid in c.sources.get("outcome_reports", [])[:1] + c.sources.get("secondary_reports", [])[:1]:
            refs.append({"source_id": rid, "detail": f"{c.ad_id} in {c.scope_id}: confirmed result used for funding"})
    total = sum(a["allocation_usd"] for a in allocations)
    return {
        "case_id": request.case_id,
        "allocations_json": allocations,
        "unallocated_budget_usd": round(request.budget_usd - total, 2),
        "decision_metrics_json": metrics,
        "creative_recommendations_json": [],
        "comparisons_json": [],
        "evidence_refs_json": refs,
        "rationale": (
            "Fallback plan computed by code because the agent did not return a valid plan "
            f"({reason}). It funds only eligible cells with confirmed results that meet the "
            f"{request.secondary_metric} limit, best first, within every cap."
        ),
    }
