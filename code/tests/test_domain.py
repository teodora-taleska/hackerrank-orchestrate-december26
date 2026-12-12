"""Metric engine, caps and statistics, checked against the worked sample answers."""

from __future__ import annotations

import collections

import pytest

from campaign_agent.data.cutoff import CutoffView
from campaign_agent.domain.limits import cell_cap
from campaign_agent.domain.metrics import compute_cell
from campaign_agent.domain.stats import fisher_exact_two_sided, guardrail_headroom, wilson_interval


def _close(a, b):
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
        return abs(a - b) < 0.006
    return a == b


def test_every_sample_metric_entry_is_reproduced(store, sample_requests, sample_answers):
    mismatches = []
    checked = 0
    for case_id, answer in sample_answers.items():
        request = sample_requests[case_id]
        view = CutoffView(store, request)
        for entry in answer["decision_metrics_json"]:
            out = compute_cell(view, entry["ad_variant_id"], entry["scope"]["scope_id"]).to_output(request)
            pairs = {
                "primary.value": (entry["primary"].get("value"), out["primary"]["value"]),
                "primary.status": (entry["primary"].get("status"), out["primary"]["status"]),
                "secondary.value": (entry["secondary"].get("value"), out["secondary"]["value"]),
                "secondary.status": (entry["secondary"].get("status"), out["secondary"]["status"]),
                "secondary.meets_limit": (entry["secondary"].get("meets_limit"), out["secondary"]["meets_limit"]),
            }
            if "spend_usd" in entry:
                pairs["spend_usd"] = (entry["spend_usd"], out["spend_usd"])
            if "qualifying_outcomes" in entry:
                pairs["qualifying_outcomes"] = (entry["qualifying_outcomes"], out["qualifying_outcomes"])
            checked += 1
            for name, (expected, got) in pairs.items():
                if not _close(expected, got):
                    mismatches.append((case_id, entry["ad_variant_id"], entry["scope"]["scope_id"], name, expected, got))
    assert checked == 270
    assert not mismatches, mismatches[:10]


def test_sample_allocations_respect_cell_and_scope_caps(store, sample_requests, sample_answers):
    for case_id, answer in sample_answers.items():
        view = CutoffView(store, sample_requests[case_id])
        per_scope = collections.defaultdict(float)
        for alloc in answer["allocations_json"]:
            ad, scope = alloc["ad_variant_id"], alloc["scope"]["scope_id"]
            cap = cell_cap(view, ad, scope)
            assert alloc["allocation_usd"] <= cap.cap_usd + 1e-9, (case_id, ad, scope)
            assert compute_cell(view, ad, scope).fundable, (case_id, ad, scope)
            per_scope[scope] += alloc["allocation_usd"]
        for scope, total in per_scope.items():
            scope_cap = view.scope(scope)["max_spend_usd"]
            assert scope_cap is None or total <= scope_cap + 1e-9, (case_id, scope)


def test_cutoff_hides_future_rows(store, sample_requests):
    # case_01's Seattle text uninstall report settles after the decision; it must not be confirmed.
    view = CutoffView(store, sample_requests["case_01"])
    for table in ("outcome_reports", "secondary_reports"):
        rows = getattr(view, table)([d["delivery_id"] for d in view.deliveries()])
        assert all(r["reported_on"] <= view.as_of for r in rows)
    assert all(r["reported_on"] <= view.as_of for r in view.ad_limits(include_future=True))
    assert all(d["delivery_date"] <= view.as_of for d in view.deliveries())


def test_case_scoping_rejects_foreign_scopes(store, sample_requests):
    view = CutoffView(store, sample_requests["case_01"])
    other = CutoffView(store, sample_requests["case_12"])
    foreign = other.scope_ids[0]
    assert view.deliveries([foreign]) == []
    assert cell_cap(view, "ad_12", foreign).cap_usd == 0.0


def test_fisher_and_wilson_known_values():
    assert fisher_exact_two_sided(3, 1, 1, 3) == pytest.approx(0.4857, abs=1e-4)
    assert fisher_exact_two_sided(10, 0, 0, 10) == pytest.approx(1.08e-5, rel=0.01)
    lo, hi = wilson_interval(0, 10)
    assert lo == 0.0 and hi == pytest.approx(0.2775, abs=1e-4)


def test_guardrail_headroom():
    # 1 of 23 late orders against <= 5%: at most 1 late order is allowed.
    assert guardrail_headroom(1, 23, "<=", 5)["max_events_within_limit"] == 1
    assert guardrail_headroom(1, 9, "<=", 12)["max_events_within_limit"] == 1
