"""Deterministic repairs for "fixable" findings. Never changes a decision, only the numbers that
code owns: metric values, unallocated budget, test-budget arithmetic, arm IDs and formatting."""

from __future__ import annotations

import copy
import re
from typing import Any

from ..data.cutoff import CutoffView
from ..data.ids import SourceRegistry
from ..domain.metrics import compute_cell
from .validator import MAX_RATIONALE_CHARS


def _num(x: float) -> float | int:
    """Whole numbers print as integers (55, not 55.0), matching the worked samples."""
    return int(round(x)) if abs(x - round(x)) < 1e-9 else round(x, 2)


def apply_fixes(plan: dict[str, Any], view: CutoffView, registry: SourceRegistry | None = None) -> dict[str, Any]:
    registry = registry or SourceRegistry(view)
    request = view.request
    fixed = copy.deepcopy(plan)

    # Allocations: whole dollars.
    for alloc in fixed.get("allocations_json", []):
        alloc["allocation_usd"] = _num(round(float(alloc["allocation_usd"])))
    total = sum(a["allocation_usd"] for a in fixed.get("allocations_json", []))
    unallocated = round(request.budget_usd - total, 2)
    fixed["unallocated_budget_usd"] = _num(unallocated)

    # Decision metrics: overwrite with computed truth, keep any extra keys the agent added; add
    # entries for funded cells that are missing.
    metrics = []
    seen = set()
    for dm in fixed.get("decision_metrics_json", []):
        cell = (dm.get("ad_variant_id"), (dm.get("scope") or {}).get("scope_id"))
        if view.scope(cell[1]) is None or registry.kind(cell[0]) not in ("ad", "peer_ad") or cell in seen:
            metrics.append(dm)
            continue
        seen.add(cell)
        truth = compute_cell(view, *cell).to_output(request)
        merged = {**dm, **{k: v for k, v in truth.items() if k not in ("spend_usd", "qualifying_outcomes")}}
        if "spend_usd" in dm or "qualifying_outcomes" in dm:
            merged["spend_usd"], merged["qualifying_outcomes"] = truth["spend_usd"], truth["qualifying_outcomes"]
        metrics.append(merged)
    for alloc in fixed.get("allocations_json", []):
        cell = (alloc["ad_variant_id"], alloc["scope"]["scope_id"])
        if cell not in seen and view.scope(cell[1]) is not None and registry.kind(cell[0]) == "ad":
            truth = compute_cell(view, *cell).to_output(request)
            metrics.append({k: v for k, v in truth.items() if k not in ("spend_usd", "qualifying_outcomes")})
            seen.add(cell)
    fixed["decision_metrics_json"] = metrics

    # Comparisons: recorded arm IDs, null IDs for proposals, test-budget arithmetic.
    for cmp_ in fixed.get("comparisons_json", []):
        if cmp_.get("status") == "analyzed":
            arms = registry.comparison_arms.get(cmp_.get("comparison_id") or "")
            if arms:
                cmp_["arms"] = sorted(arms)
        elif cmp_.get("status") == "proposed":
            cmp_["comparison_id"] = None
            if cmp_.get("estimated_cost_usd") is not None:
                cost = float(cmp_["estimated_cost_usd"])
                cmp_["estimated_cost_usd"] = _num(cost)
                cmp_["available_for_test_usd"] = _num(unallocated)
                cmp_["fits_budget"] = cost <= unallocated + 1e-6

    # Citations: drop invented or out-of-scope IDs when real ones remain (the validator rejects a
    # plan whose citations are all invalid); clear an invalid source_id on a creative recommendation.
    refs = fixed.get("evidence_refs_json", [])
    valid = [r for r in refs if registry.check(r.get("source_id")).ok]
    if valid:
        fixed["evidence_refs_json"] = valid
    for rec in fixed.get("creative_recommendations_json", []):
        if rec.get("source_id") is not None and not registry.check(rec["source_id"]).ok:
            rec.pop("source_id")

    # Rationale: one line, bounded.
    rationale = re.sub(r"\s+", " ", str(fixed.get("rationale", ""))).strip()
    if len(rationale) > MAX_RATIONALE_CHARS:
        rationale = rationale[: MAX_RATIONALE_CHARS - 1].rstrip() + "…"
    fixed["rationale"] = rationale
    return fixed
