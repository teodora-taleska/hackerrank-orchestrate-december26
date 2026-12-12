"""The validator must accept every worked sample answer and reject plans that break hard limits."""

from __future__ import annotations

import copy
import csv
import io

import pytest

from campaign_agent.data.cutoff import CutoffView
from campaign_agent.guard.fixer import apply_fixes
from campaign_agent.guard.schema import OUTPUT_COLUMNS
from campaign_agent.guard.validator import validate_plan
from campaign_agent.output.csv_writer import write_output


def _codes(result, severity=None):
    return sorted({f.code for f in result.findings if severity is None or f.severity == severity})


def test_all_sample_answers_pass_without_errors(store, sample_requests, sample_answers):
    failures = {}
    for case_id, answer in sample_answers.items():
        result = validate_plan(answer, CutoffView(store, sample_requests[case_id]))
        if not result.ok:
            failures[case_id] = [f.to_dict() for f in result.errors]
    assert not failures, failures


def test_fixer_is_idempotent_on_samples(store, sample_requests, sample_answers):
    for case_id, answer in sample_answers.items():
        view = CutoffView(store, sample_requests[case_id])
        fixed = apply_fixes(answer, view)
        result = validate_plan(fixed, view)
        assert result.ok and not result.fixable, (case_id, [f.to_dict() for f in result.findings if f.severity != "warning"])
        assert apply_fixes(fixed, view) == fixed


def _case01(store, sample_requests, sample_answers):
    return copy.deepcopy(sample_answers["case_01"]), CutoffView(store, sample_requests["case_01"])


def test_rejects_guardrail_breach(store, sample_requests, sample_answers):
    plan, view = _case01(store, sample_requests, sample_answers)
    # ad_13 in scope_110 has 12% uninstalls against a 10% limit.
    plan["allocations_json"].append({"ad_variant_id": "ad_13", "scope": {"scope_id": "scope_110"}, "allocation_usd": 10})
    assert "guardrail_breach" in _codes(validate_plan(plan, view), "error")


def test_rejects_cap_and_budget_violations(store, sample_requests, sample_answers):
    plan, view = _case01(store, sample_requests, sample_answers)
    plan["allocations_json"][0]["allocation_usd"] = 500
    codes = _codes(validate_plan(plan, view), "error")
    assert {"cap_exceeded", "over_budget"} <= set(codes)


def test_invalid_citations_are_dropped_when_real_ones_remain(store, sample_requests, sample_answers):
    plan, view = _case01(store, sample_requests, sample_answers)
    real = len(plan["evidence_refs_json"])
    plan["evidence_refs_json"].append({"source_id": "outcome-report_99999", "detail": "made up"})
    plan["evidence_refs_json"].append({"source_id": "scope_46", "detail": "another case's scope"})
    plan["creative_recommendations_json"][0]["source_id"] = "cell_01"
    result = validate_plan(plan, view)
    assert result.ok
    assert [f.code for f in result.fixable].count("bad_source") == 3
    fixed = apply_fixes(plan, view)
    assert len(fixed["evidence_refs_json"]) == real
    assert "source_id" not in fixed["creative_recommendations_json"][0]
    assert validate_plan(fixed, view).ok and not validate_plan(fixed, view).fixable


def test_plan_with_only_invalid_citations_is_rejected(store, sample_requests, sample_answers):
    plan, view = _case01(store, sample_requests, sample_answers)
    plan["evidence_refs_json"] = [{"source_id": "cell_01", "detail": "x"}, {"source_id": "cell_02", "detail": "y"}]
    codes = _codes(validate_plan(plan, view), "error")
    assert "no_valid_evidence" in codes and "bad_source" in codes
    # The fixer leaves an all-invalid list alone, so the rejection stands until the agent repairs it.
    assert "no_valid_evidence" in _codes(validate_plan(apply_fixes(plan, view), view), "error")


def test_rejects_foreign_scope_and_peer_ad(store, sample_requests, sample_answers):
    plan, view = _case01(store, sample_requests, sample_answers)
    plan["allocations_json"] = [{"ad_variant_id": "ad_53", "scope": {"scope_id": "scope_46"}, "allocation_usd": 10}]
    assert "foreign_scope" in _codes(validate_plan(plan, view), "error")


def test_fixer_recomputes_unallocated_and_metrics(store, sample_requests, sample_answers):
    plan, view = _case01(store, sample_requests, sample_answers)
    plan["unallocated_budget_usd"] = 0
    plan["decision_metrics_json"][0]["primary"]["value"] = 1.23
    result = validate_plan(plan, view)
    assert {"unallocated_mismatch", "metric_mismatch"} <= set(_codes(result, "fixable"))
    fixed = apply_fixes(plan, view)
    assert fixed["unallocated_budget_usd"] == 15
    assert fixed["decision_metrics_json"][0]["primary"]["value"] == 6.0
    assert validate_plan(fixed, view).ok


def test_schema_errors_are_reported(store, sample_requests, sample_answers):
    plan, view = _case01(store, sample_requests, sample_answers)
    plan["allocations_json"] = [{"ad_variant_id": "ad_12"}]
    assert _codes(validate_plan(plan, view), "error") == ["schema"]


def test_writer_round_trip(tmp_path, sample_answers):
    rows = list(sample_answers.values())
    path = tmp_path / "output.csv"
    write_output(rows, path, expected_case_ids=[r["case_id"] for r in rows])
    raw = path.read_bytes()
    assert b"\r\n" not in raw
    text = raw.decode("utf-8")
    assert text.splitlines()[0] == ",".join(OUTPUT_COLUMNS)
    parsed = list(csv.DictReader(io.StringIO(text)))
    assert len(parsed) == len(rows)
    assert parsed[0]["allocations_json"].startswith("[{") and ": " not in parsed[0]["allocations_json"][:40]


def test_writer_requires_every_case(tmp_path, sample_answers):
    rows = list(sample_answers.values())[:3]
    with pytest.raises(ValueError):
        write_output(rows, tmp_path / "o.csv", expected_case_ids=list(sample_answers))
