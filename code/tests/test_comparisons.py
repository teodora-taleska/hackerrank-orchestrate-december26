"""compare_variants and propose_test against the worked samples and a signed test quote."""

from __future__ import annotations

import pytest

from campaign_agent.data.cutoff import CutoffView
from campaign_agent.data.ids import SourceRegistry
from campaign_agent.tools import compare, proposal
from campaign_agent.tools.registry import ToolContext


def _ctx(store, request):
    view = CutoffView(store, request)
    return ToolContext(view, SourceRegistry(view), None)


@pytest.fixture(scope="module")
def scored(store):
    return {r.case_id: r for r in store.load_requests()}


def _arms(out):
    return {a["arm_id"]: a for a in out["arms"]}


def test_compare_reproduces_case_01_finding(store, sample_requests):
    out = compare.run(_ctx(store, sample_requests["case_01"]), {"comparison_id": "ab-test_01"})
    arms = _arms(out)
    # Sample finding: video $6 per order but 12% uninstalls misses the 10% limit; text $9 at 4% passes.
    assert (arms["arm_01"]["primary"]["value"], arms["arm_01"]["secondary"]["value"], arms["arm_01"]["secondary"]["meets_limit"]) == (6.0, 12.0, False)
    assert (arms["arm_02"]["primary"]["value"], arms["arm_02"]["secondary"]["value"], arms["arm_02"]["secondary"]["meets_limit"]) == (9.0, 4.0, True)
    assert out["design_checks"]["equal_spend"] and out["design_checks"]["same_scopes"]
    assert out["statistics"]["secondary_rate"]["small_sample"] is True


def test_compare_reproduces_case_32_lift(store, sample_requests):
    out = compare.run(_ctx(store, sample_requests["case_32"]), {"comparison_id": "ab-test_32"})
    arms = _arms(out)
    # Sample finding: at $36 per arm, 18 vs 12 fulfilled pickups ($2 vs $3), 2% vs 3% cancellations, 50% lift.
    assert [arms[a]["qualifying_outcomes"] for a in ("arm_01", "arm_02")] == [18, 12]
    assert [arms[a]["spend_usd"] for a in ("arm_01", "arm_02")] == [36.0, 36.0]
    assert out["statistics"]["lift_pct"]["arm_01_vs_arm_02"] == 50.0
    # The text says both cup composition and flavor changed: returned for the model to judge.
    assert any("both cup composition and featured flavor" in t for t in arms["arm_02"]["changed_element_text"])


def test_compare_rejects_unknown_or_foreign_test(store, sample_requests):
    with pytest.raises(ValueError):
        compare.run(_ctx(store, sample_requests["case_01"]), {"comparison_id": "ab-test_32"})


@pytest.mark.parametrize("case_id,planned,available,fits,shortfall", [("case_636", 90, 60, True, 0), ("case_637", 120, 30, False, 10)])
def test_propose_test_budget_matches_samples(store, sample_requests, sample_answers, case_id, planned, available, fits, shortfall):
    out = proposal.run(_ctx(store, sample_requests[case_id]), {
        "arms": ["A", "B"],
        "planned_rollout_usd": planned,
        "media_price": {"amount_usd": 25, "basis": "per_arm", "quote": "$25", "source_id": case_id},
    })
    expected = next(c for c in sample_answers[case_id]["comparisons_json"] if c["status"] == "proposed")
    assert out["verified_terms"]
    assert out["estimated_cost_usd"] == expected["estimated_cost_usd"] == 50
    assert out["available_for_test_usd"] == expected["available_for_test_usd"] == available
    assert out["fits_budget"] is expected["fits_budget"] is fits
    assert out["shortfall_per_arm_usd"] == shortfall


def test_propose_test_schedules_from_signed_quote(store, scored):
    # ad-limit_10: $22 per arm, $6 setup once, 15 required of 34 available per arm, 18 per arm per day,
    # slot January 28, two review days, start date is day zero. The question asks for results by January 31.
    request = scored["case_50"]
    out = proposal.run(_ctx(store, request), {
        "arms": ["current", "model check first"],
        "planned_rollout_usd": 0,
        "media_price": {"amount_usd": 22, "basis": "per_arm", "quote": "The agreed media floor is $22 for each arm", "source_id": "ad-limit_10"},
        "one_time_fees": [{"amount_usd": 6, "label": "readout setup", "quote": "the experiment readout setup is $6 once", "source_id": "ad-limit_10"}],
        "audience": {"required_per_arm": 15, "available_per_arm": 34, "deliverable_per_arm_per_day": 18,
                     "quote": "Each arm must book 15 distinct eligible recipients, with 34 available per arm in total and 18 assigned per arm per day", "source_id": "ad-limit_10"},
        "start": {"date": "2026-01-28", "quote": "The separate New York test slot is January 28", "source_id": "ad-limit_10"},
        "review_days": {"days": 2, "quote": "Allow two days after delivery for fulfillment and eligibility reports", "source_id": "ad-limit_10"},
        "result_needed_by": {"date": "2026-01-31", "quote": "report by January 31", "source_id": "case_50"},
    })
    assert out["verified_terms"], out["term_problems"]
    assert out["estimated_cost_usd"] == 50 and out["audience_sufficient"] is True
    assert out["delivery_days"] == 1 and out["result_date"] == "2026-01-31" and out["fits_deadline"] is True
    assert out["for_submit_plan"] == {"estimated_cost_usd": 50, "fits_deadline": True}


def test_propose_test_rejects_invented_terms(store, sample_requests):
    ctx = _ctx(store, sample_requests["case_636"])
    out = proposal.run(ctx, {
        "arms": ["A", "B"],
        "planned_rollout_usd": 90,
        "media_price": {"amount_usd": 10, "basis": "per_arm", "quote": "$10 of media for each arm", "source_id": "case_636"},
    })
    assert not out["verified_terms"] and out["for_submit_plan"] == {}
    out = proposal.run(ctx, {
        "arms": ["A", "B"],
        "planned_rollout_usd": 90,
        "media_price": {"amount_usd": 10, "basis": "per_arm", "quote": "$25 of media for each arm", "source_id": "case_636"},
    })
    assert any("amount_usd=10" in p for p in out["term_problems"])
