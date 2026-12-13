"""Duplicate-pair consistency. In the scored set, 171 pairs of requests share the question text and
every structured field but have their own scopes and deliveries (DATA_NOTES.md). An agent that answers
from the text alone, or a cache keyed on it, gets one of each pair wrong.

Scope IDs differ between the two cases of a pair, so plans are compared through an ID-free description
of each scope (market, audience, platform, eligibility, cap). Different data do not always call for
different plans: in 37 of the 169 pairs whose data differ, the code fallback (which decides from each
case's own records) gives the same plan to both. So the reference is the fallback:
- pair_plan_follows_data (major): the two cases' records lead to different plans (the fallback plans
  differ), yet the agent gave both the same plan. It was not decided from the case's own records.
- pair_same_data_same_plan (minor): the records lead to the same plan, yet the agent's plans differ.
  Not wrong by itself (a test, a creative call, a tie), but worth a look.
"""

from __future__ import annotations

import collections
import json
from typing import Any

from campaign_agent.data.cutoff import CutoffView
from campaign_agent.domain.limits import cell_cap
from campaign_agent.domain.metrics import all_cells
from campaign_agent.guard.fallback import fallback_plan

from evaluation import checks

SCOPE_KEYS = ("country", "region", "audience", "platform", "channel", "device", "os", "language", "age_band", "eligible", "max_spend_usd")


def _scope_key(scope: dict[str, Any] | None) -> str:
    return json.dumps({k: (scope or {}).get(k) for k in SCOPE_KEYS}, sort_keys=True, default=str)


def evidence_signature(view: CutoffView) -> str:
    """What the decision should depend on: per scope description and ad, the evidence and cap."""
    request = view.request
    rows = []
    for c in all_cells(view):
        if not c.delivery_ids:
            continue
        cap = cell_cap(view, c.ad_id, c.scope_id)
        rows.append((_scope_key(view.scope(c.scope_id)), c.ad_id, c.fundable, round(cap.cap_usd or 0, 2),
                     c.primary_value if c.fundable else None, c.to_output(request)["secondary"].get("value")))
    return json.dumps(sorted(rows, key=str), default=str)


def plan_signature(view: CutoffView, row: dict[str, Any]) -> str:
    allocs = sorted((_scope_key(view.scope(a["scope"]["scope_id"])), a["ad_variant_id"], float(a["allocation_usd"]))
                    for a in row.get("allocations_json") or [])
    return json.dumps([allocs, float(row.get("unallocated_budget_usd") or 0)], default=str)


def _text_key(request) -> str:
    fields = (request.question.strip(), request.campaign_id, request.as_of, request.decision_deadline, request.budget_usd,
              request.objective, request.success_event, request.secondary_metric, request.secondary_limit_pct)
    return json.dumps(fields, default=str)


def find_pairs(requests: list) -> list[tuple[Any, Any]]:
    groups = collections.defaultdict(list)
    for r in requests:
        groups[_text_key(r)].append(r)
    return [(g[0], g[1]) for g in groups.values() if len(g) == 2]


def check_pairs(items: list[tuple[Any, Any]], rows: dict[str, dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """items: (request, store) for every case. Returns findings by case ID."""
    stores = {r.case_id: s for r, s in items}
    out: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for a, b in find_pairs([r for r, _ in items]):
        if a.case_id not in rows or b.case_id not in rows:
            continue
        va, vb = CutoffView(stores[a.case_id], a), CutoffView(stores[b.case_id], b)
        same_data = plan_signature(va, fallback_plan(va, "reference")) == plan_signature(vb, fallback_plan(vb, "reference"))
        same_plan = plan_signature(va, rows[a.case_id]) == plan_signature(vb, rows[b.case_id])
        for me, other in ((a, b), (b, a)):
            if same_data:
                out[me.case_id].append(checks.finding(
                    "pair_same_data_same_plan", same_plan, "minor",
                    f"paired with {other.case_id} (same question; its records lead to the same plan): " + ("same plan" if same_plan else "plans differ"),
                    group="consistency"))
            else:
                out[me.case_id].append(checks.finding(
                    "pair_plan_follows_data", not same_plan, "major",
                    f"paired with {other.case_id} (same question; its records lead to a different plan): "
                    + ("identical plan, so it was not decided from this case's records" if same_plan else "plans differ with the data"),
                    group="consistency"))
    return out
