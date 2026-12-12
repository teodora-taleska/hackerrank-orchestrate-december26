"""compare_variants: a recorded A/B test, arm by arm, with statistics computed in code.

Code reports what the numbers support (per-arm metrics, lift, intervals, exact tests, sample-size
flags, and mechanical design checks). Whether the design was clean (what changed, what was held
fixed, how arms were assigned) is in third-party text the model must read and judge.
"""

from __future__ import annotations

from typing import Any

from ..agent.llm import ToolSpec
from ..domain.metrics import compute_for_deliveries, round2
from ..domain.stats import ArmRate, compare_rates
from .envelope import clean_text

SPEC = ToolSpec(
    name="compare_variants",
    description=(
        "Analyzes one recorded A/B test (comparison_id from query_performance's ab_tests section) as of the cutoff. "
        "For each arm: deliveries, scope, ad, dates, spend, impressions, clicks, qualifying outcomes, the client's "
        "primary metric, the secondary rate with its counts, and whether it meets the limit. Across arms: lift in "
        "outcomes per dollar, exact (Fisher) tests and 95% Wilson intervals for outcomes per click and for the "
        "secondary rate, small-sample flags, and mechanical design checks (equal spend, same scope and dates). "
        "The test's own description of what changed, what was held fixed and how arms were assigned is returned "
        "as text: judge from it whether only one element changed and assignment was clean before crediting the change."
    ),
    input_schema={
        "type": "object",
        "properties": {"comparison_id": {"type": "string"}},
        "required": ["comparison_id"],
        "additionalProperties": False,
    },
    strict=True,
)


def _arm_summary(view, arm_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    ids = {r["delivery_id"] for r in rows}
    deliveries = [d for d in view.deliveries() if d["delivery_id"] in ids]
    missing = sorted(ids - {d["delivery_id"] for d in deliveries})
    ads = sorted({d["ad_id"] for d in deliveries})
    scopes = sorted({d["scope_id"] for d in deliveries})
    metrics = compute_for_deliveries(view, deliveries, "+".join(ads), "+".join(scopes))
    out = metrics.to_output(view.request)
    return {
        "arm_id": arm_id,
        "delivery_ids": sorted(ids),
        "not_visible_delivery_ids": missing,
        "ad_ids": ads,
        "scope_ids": scopes,
        "delivery_dates": sorted({d["delivery_date"] for d in deliveries}),
        "spend_usd": round2(metrics.spend_usd),
        "impressions": sum(d["impressions"] or 0 for d in deliveries),
        "clicks": sum(d["clicks"] or 0 for d in deliveries),
        "qualifying_outcomes": metrics.outcomes,
        "primary": out["primary"],
        "secondary": {
            **out["secondary"],
            "numerator": metrics.secondary_numerator,
            "denominator": metrics.secondary_denominator,
        },
        "source_ids": metrics.sources,
        "notes": metrics.notes,
        "assignment_method_text": [clean_text(r.get("assignment_method")) for r in rows],
        "changed_element_text": [clean_text(r.get("changed_element")) for r in rows],
        "held_fixed_text": [clean_text(r.get("held_fixed")) for r in rows],
        "reported_on": max(r["reported_on"] for r in rows),
        "_metrics": metrics,
    }


def run(ctx, args: dict[str, Any]) -> dict[str, Any]:
    view = ctx.view
    cid = args.get("comparison_id")
    rows = view.ab_test(cid)
    if not rows:
        known = sorted({r["comparison_id"] for r in view.ab_tests([d["delivery_id"] for d in view.deliveries()])})
        raise ValueError(f"{cid!r} is not a recorded test of this case available by the cutoff; recorded tests: {known or 'none'}"
                         + ("" if known else ". With no recorded test, propose one in submit_plan instead (status proposed)."))
    by_arm: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_arm.setdefault(r["arm_id"], []).append(r)
    arms = [_arm_summary(view, arm, by_arm[arm]) for arm in sorted(by_arm)]
    out: dict[str, Any] = {"comparison_id": cid, "source_id": cid, "arms": []}

    checks: dict[str, Any] = {}
    if len(arms) == 2:
        a, b = arms
        ma, mb = a["_metrics"], b["_metrics"]
        spends = [ma.spend_usd, mb.spend_usd]
        checks["equal_spend"] = bool(max(spends) and abs(spends[0] - spends[1]) <= 0.01 * max(spends))
        checks["same_scopes"] = a["scope_ids"] == b["scope_ids"]
        checks["same_delivery_dates"] = a["delivery_dates"] == b["delivery_dates"]
        checks["pooled_deliveries"] = any(len(x["delivery_ids"]) > 1 for x in arms)
        stats: dict[str, Any] = {}
        if ma.outcomes is not None and mb.outcomes is not None:
            opd_a = ma.outcomes / ma.spend_usd if ma.spend_usd else None
            opd_b = mb.outcomes / mb.spend_usd if mb.spend_usd else None
            stats["outcomes_per_dollar"] = {a["arm_id"]: round2(opd_a), b["arm_id"]: round2(opd_b)}
            if opd_a and opd_b:
                stats["lift_pct"] = {
                    f"{a['arm_id']}_vs_{b['arm_id']}": round2(100 * (opd_a / opd_b - 1)),
                    f"{b['arm_id']}_vs_{a['arm_id']}": round2(100 * (opd_b / opd_a - 1)),
                }
            if a["clicks"] and b["clicks"] and ma.outcomes <= a["clicks"] and mb.outcomes <= b["clicks"]:
                stats["outcomes_per_click"] = compare_rates(
                    ArmRate(a["arm_id"], ma.outcomes, a["clicks"]), ArmRate(b["arm_id"], mb.outcomes, b["clicks"])
                ).to_dict()
        else:
            stats["primary"] = "not comparable yet: an arm's outcome count is pending or unavailable"
        if ma.secondary_denominator and mb.secondary_denominator:
            stats["secondary_rate"] = compare_rates(
                ArmRate(a["arm_id"], ma.secondary_numerator, ma.secondary_denominator),
                ArmRate(b["arm_id"], mb.secondary_numerator, mb.secondary_denominator),
            ).to_dict()
        else:
            stats["secondary_rate"] = "not comparable yet: an arm's secondary result is pending or unavailable"
        out["statistics"] = stats
    out["design_checks"] = checks
    out["arms"] = [{k: v for k, v in arm.items() if k != "_metrics"} for arm in arms]
    out["reminder"] = (
        "Credit the changed element only if the text shows one element changed and assignment was clean. "
        "Report both arms' primary and secondary results and which meet the limit."
    )
    return out
