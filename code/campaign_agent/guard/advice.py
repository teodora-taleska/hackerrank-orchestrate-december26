"""Repair hints computed by code: which cells of the case can still be funded and how much room
each scope has left, and which IDs can be cited. Sent back with a rejected plan, and when an
accepted plan leaves fundable budget unspent. Hints only: the model decides."""

from __future__ import annotations

import collections
import re
from typing import Any

from ..data.cutoff import CutoffView
from ..domain.limits import cell_cap
from ..domain.metrics import all_cells
from .fallback import _efficiency

SCOPE_LEVEL_ERRORS = {"scope_cap_exceeded"}
PLAN_LEVEL_ERRORS = {"over_budget"}


def without_rejected(plan: dict[str, Any], errors: list[dict[str, str]]) -> dict[str, Any]:
    """The plan with the allocations that caused errors taken out, so the room shown is the room
    the model actually has to fix them (run 2: room computed on a rejected $154-in-a-$77-scope
    plan showed $0, and the model dropped the scope)."""
    allocs = list(plan.get("allocations_json") or [])
    if any(e["code"] in PLAN_LEVEL_ERRORS for e in errors):
        return {**plan, "allocations_json": []}
    bad_index = {int(m.group(1)) for e in errors for m in [re.match(r"allocations\[(\d+)\]", e.get("path") or "")] if m}
    bad_scopes = {e["message"].split(":")[0] for e in errors if e["code"] in SCOPE_LEVEL_ERRORS}
    kept = [a for i, a in enumerate(allocs) if i not in bad_index and a["scope"]["scope_id"] not in bad_scopes]
    return {**plan, "allocations_json": kept}


def fundable_cells(view: CutoffView, plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Every fundable cell (eligible scope, confirmed primary, confirmed secondary within the limit),
    best on the objective first. room_usd respects the ad's own cap, the scope cap shared by all ads
    in the scope, and the budget; scope_room_usd is what the whole scope can still take."""
    request = view.request
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]): float(a["allocation_usd"]) for a in plan.get("allocations_json") or []}
    by_scope: dict[str, float] = collections.defaultdict(float)
    for (_, s), amount in funded.items():
        by_scope[s] += amount
    budget_left = max(0.0, float(request.budget_usd) - sum(funded.values()))
    cells = sorted((c for c in all_cells(view, eligible_only=True) if c.fundable),
                   key=lambda c: (-_efficiency(request.objective, c), c.scope_id, c.ad_id))
    out = []
    for c in cells:
        cap = cell_cap(view, c.ad_id, c.scope_id)
        have = funded.get((c.ad_id, c.scope_id), 0.0)
        scope_cap = cap.scope_cap_usd if cap.scope_cap_usd is not None else cap.cap_usd
        scope_room = max(0.0, min(scope_cap - by_scope[c.scope_id], budget_left))
        room = max(0.0, min(cap.cap_usd - have, scope_room))
        out.append({
            "ad_id": c.ad_id, "scope_id": c.scope_id, "effective_cap_usd": cap.cap_usd, "in_plan_usd": have,
            "room_usd": int(room), "scope_cap_usd": scope_cap, "scope_room_usd": int(scope_room),
            "primary_value": c.primary_value, "secondary_pct": c.secondary_value,
            "source_ids": [i for k in ("outcome_reports", "secondary_reports") for i in c.sources.get(k, [])],
        })
    return out


def unspent_room(view: CutoffView, plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Fundable cells that could still take at least $1 while at least $1 is unallocated. Under
    net_value, cells that lose money are left out: holding back is right there."""
    request = view.request
    if float(plan.get("unallocated_budget_usd") or 0) < 1:
        return []
    return [c for c in fundable_cells(view, plan)
            if c["room_usd"] >= 1 and not (request.objective == "net_value" and (c["primary_value"] or 0) <= 0)]


def describe(cells: list[dict[str, Any]], limit: int = 10) -> str:
    """Grouped by scope, because ads in one scope share its cap: two ads with $77 of room each in a
    $77 scope have $77 between them (run 2: eval_guardrail_breaker funded both)."""
    if not cells:
        return "No cell of this case is fundable on the evidence at the cutoff (eligible scope, confirmed primary, confirmed secondary within the limit)."
    scopes: dict[str, list[dict[str, Any]]] = {}
    for c in cells[:limit]:
        scopes.setdefault(c["scope_id"], []).append(c)
    lines = []
    for scope_id, group in scopes.items():
        first = group[0]
        lines.append(f"- {scope_id}: shared scope cap ${first['scope_cap_usd']:g}, ${first['scope_room_usd']} of it still free for all its ads together")
        for c in group:
            lines.append(f"    {c['ad_id']}: own cap ${c['effective_cap_usd']:g}, in plan ${c['in_plan_usd']:g}, can add up to ${c['room_usd']}; "
                         f"primary {c['primary_value']}, secondary {c['secondary_pct']}%; cite {', '.join(c['source_ids'][:3]) or 'its delivery IDs'}")
    return ("Fundable cells, best on the objective first (code-computed). Fund the best ad in a scope first; "
            "a second ad there only takes what the scope still has free.\n" + "\n".join(lines))


def citable_ids(view: CutoffView, plan: dict[str, Any], limit: int = 30) -> str:
    """Real IDs for the cells the plan funds or reports, plus the request and brief."""
    request = view.request
    cells = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in plan.get("allocations_json") or []}
    cells |= {(m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id")) for m in plan.get("decision_metrics_json") or []}
    lines = [f"- {request.case_id} (the request), {request.campaign_id} (the brief)"]
    for c in all_cells(view):
        if (c.ad_id, c.scope_id) in cells and c.delivery_ids:
            ids = [i for k in ("deliveries", "outcome_reports", "secondary_reports") for i in c.sources.get(k, [])]
            lines.append(f"- {c.ad_id} in {c.scope_id}: {', '.join(ids[:6])}")
    return ("Cite these record IDs (from each cell's source_ids), not section or cell names such as "
            "\"cells\" or \"cell_ad_1_scope_2\":\n" + "\n".join(lines[:limit]))
