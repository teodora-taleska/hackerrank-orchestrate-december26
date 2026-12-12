"""Repair hints computed by code: which cells of the case can still be funded, and how much room
each has under its own cap, its scope's cap and the budget. Sent back with a rejected plan, and
once when an accepted plan leaves fundable budget unspent. Hints only: the model decides."""

from __future__ import annotations

import collections
from typing import Any

from ..data.cutoff import CutoffView
from ..domain.limits import cell_cap
from ..domain.metrics import all_cells
from .fallback import _efficiency


def fundable_cells(view: CutoffView, plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Every fundable cell (eligible scope, confirmed primary, confirmed secondary within the limit),
    best on the objective first, with what the plan gives it and the room left."""
    request = view.request
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]): float(a["allocation_usd"]) for a in plan.get("allocations_json") or []}
    by_scope: dict[str, float] = collections.defaultdict(float)
    for (_, s), amount in funded.items():
        by_scope[s] += amount
    budget_left = float(request.budget_usd) - sum(funded.values())
    cells = sorted((c for c in all_cells(view, eligible_only=True) if c.fundable),
                   key=lambda c: (-_efficiency(request.objective, c), c.scope_id, c.ad_id))
    out = []
    for c in cells:
        cap = cell_cap(view, c.ad_id, c.scope_id)
        have = funded.get((c.ad_id, c.scope_id), 0.0)
        scope_cap = cap.scope_cap_usd if cap.scope_cap_usd is not None else cap.cap_usd
        room = max(0.0, min(cap.cap_usd - have, scope_cap - by_scope[c.scope_id], budget_left))
        out.append({
            "ad_id": c.ad_id, "scope_id": c.scope_id, "effective_cap_usd": cap.cap_usd, "in_plan_usd": have,
            "room_usd": int(room), "primary_value": c.primary_value, "secondary_pct": c.secondary_value,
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


def describe(cells: list[dict[str, Any]], limit: int = 8) -> str:
    if not cells:
        return "No cell of this case is fundable on the evidence at the cutoff (eligible scope, confirmed primary, confirmed secondary within the limit)."
    lines = [f"- {c['ad_id']} in {c['scope_id']}: cap ${c['effective_cap_usd']:g}, in plan ${c['in_plan_usd']:g}, room ${c['room_usd']}, "
             f"primary {c['primary_value']}, secondary {c['secondary_pct']}%" for c in cells[:limit]]
    return "Fundable cells, best on the objective first (code-computed):\n" + "\n".join(lines)
