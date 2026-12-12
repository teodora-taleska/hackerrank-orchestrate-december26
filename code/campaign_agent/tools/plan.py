"""submit_plan: the agent's final answer. Code turns it into output cells, fixes code-owned numbers,
and validates it. Errors go back to the agent as the tool result so it can repair the plan."""

from __future__ import annotations

from typing import Any

from ..agent.llm import ToolSpec
from .performance import cell_metrics_entry

_STR_LIST = {"type": "array", "items": {"type": "string"}}
_NULLABLE_STR = {"type": ["string", "null"]}
_NULLABLE_NUM = {"type": ["number", "null"]}
_NULLABLE_BOOL = {"type": ["boolean", "null"]}

SPEC = ToolSpec(
    name="submit_plan",
    description=(
        "Submit the final recommendation for this case. Call it exactly once when you are done; if the result "
        "reports errors, fix them and call it again. Code computes every metric value and the unallocated budget "
        "from the records, so list in metric_cells the ad x scope cells that affected the decision (funded cells "
        "are added automatically). Allocations are whole US dollars. A proposed test never reduces the "
        "unallocated budget; give its estimated_cost_usd only when the request or records give prices."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "allocations": {
                "type": "array",
                "description": "Rollout spend only. Omit cells you would not fund.",
                "items": {
                    "type": "object",
                    "properties": {
                        "ad_variant_id": {"type": "string"},
                        "scope_id": {"type": "string"},
                        "allocation_usd": {"type": "number"},
                    },
                    "required": ["ad_variant_id", "scope_id", "allocation_usd"],
                    "additionalProperties": False,
                },
            },
            "metric_cells": {
                "type": "array",
                "description": "Ad x scope cells whose metrics affected the decision (funded, rejected or pending).",
                "items": {
                    "type": "object",
                    "properties": {"ad_variant_id": {"type": "string"}, "scope_id": {"type": "string"}},
                    "required": ["ad_variant_id", "scope_id"],
                    "additionalProperties": False,
                },
            },
            "creative_recommendations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "ad_variant_id": _NULLABLE_STR,
                        "element": {"type": "string"},
                        "proposed_change": {"type": "string"},
                        "reference": _NULLABLE_STR,
                        "reason": _NULLABLE_STR,
                        "source_id": _NULLABLE_STR,
                    },
                    "required": ["ad_variant_id", "element", "proposed_change"],
                    "additionalProperties": False,
                },
            },
            "comparisons": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string", "enum": ["analyzed", "proposed"]},
                        "comparison_id": _NULLABLE_STR,
                        "arms": _STR_LIST,
                        "varied": _STR_LIST,
                        "held_fixed": _STR_LIST,
                        "finding": _NULLABLE_STR,
                        "decision_rule": _NULLABLE_STR,
                        "estimated_cost_usd": _NULLABLE_NUM,
                        "fits_deadline": _NULLABLE_BOOL,
                    },
                    "required": ["status", "comparison_id", "arms", "varied", "held_fixed"],
                    "additionalProperties": False,
                },
            },
            "evidence_refs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"source_id": {"type": "string"}, "detail": {"type": "string"}},
                    "required": ["source_id", "detail"],
                    "additionalProperties": False,
                },
            },
            "rationale": {"type": "string", "description": "Two to four plain sentences for the client."},
        },
        "required": ["allocations", "metric_cells", "creative_recommendations", "comparisons", "evidence_refs", "rationale"],
        "additionalProperties": False,
    },
)


def to_output_plan(view, args: dict[str, Any]) -> dict[str, Any]:
    """Convert submit_plan input into output cells (before fixing and validation)."""
    request = view.request
    allocations = [
        {"ad_variant_id": a["ad_variant_id"], "scope": {"scope_id": a["scope_id"]}, "allocation_usd": a["allocation_usd"]}
        for a in args.get("allocations") or []
    ]
    cells: list[tuple[str, str]] = []
    for c in list(args.get("metric_cells") or []) + [
        {"ad_variant_id": a["ad_variant_id"], "scope_id": a["scope_id"]} for a in args.get("allocations") or []
    ]:
        key = (c.get("ad_variant_id"), c.get("scope_id"))
        if key not in cells:
            cells.append(key)
    metrics = []
    for ad, scope in cells:
        if view.scope(scope) is not None:
            metrics.append(cell_metrics_entry(view, ad, scope))
        else:  # left for the validator to reject with a clear message
            metrics.append({"ad_variant_id": ad, "scope": {"scope_id": scope}, "primary": {}, "secondary": {}})
    comparisons = []
    for c in args.get("comparisons") or []:
        c = {k: v for k, v in c.items() if v is not None or k == "comparison_id"}
        comparisons.append(c)
    creative = [{k: v for k, v in r.items() if v is not None or k == "ad_variant_id"} for r in args.get("creative_recommendations") or []]
    total = sum(float(a["allocation_usd"]) for a in allocations) if allocations else 0.0
    return {
        "case_id": request.case_id,
        "allocations_json": allocations,
        "unallocated_budget_usd": round(request.budget_usd - total, 2),
        "decision_metrics_json": metrics,
        "creative_recommendations_json": creative,
        "comparisons_json": comparisons,
        "evidence_refs_json": list(args.get("evidence_refs") or []),
        "rationale": args.get("rationale") or "",
    }
