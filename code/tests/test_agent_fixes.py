"""Fixes from the first eval run (step 9): each test replays the failure mode that the eval found."""

from __future__ import annotations

import copy
import json
from dataclasses import replace

import pytest

from campaign_agent.agent import loop
from campaign_agent.agent.llm import ToolCall
from campaign_agent.data.cutoff import CutoffView
from campaign_agent.data.ids import SourceRegistry
from campaign_agent.guard import advice
from campaign_agent.tools import registry
from campaign_agent.tracing.trace import read_trace

from test_agent_loop import ScriptedClient, _Resp, _case01_plan, _factory, _settings, _trace


def _events(trace, kind):
    return [e for e in read_trace(trace.path) if e["event"] == kind]


class _Trace:
    def event(self, *a, **k):
        pass


def _ctx(store, request, **kw):
    view = CutoffView(store, request)
    return registry.ToolContext(view, SourceRegistry(view), _Trace(), **kw)


class SizedClient(ScriptedClient):
    """ScriptedClient that reports a given prompt size per turn."""

    def __init__(self, turns, prompt_tokens):
        super().__init__(turns)
        self.prompt_tokens = prompt_tokens

    def create(self, **payload):
        resp = super().create(**payload)
        data = resp.model_dump()
        data["usage"]["prompt_tokens"] = self.prompt_tokens[min(self.calls - 1, len(self.prompt_tokens) - 1)]
        return _Resp(data)


def test_foreign_scope_ids_are_an_error_with_the_real_ids(store, sample_requests):
    # case_18: the model guessed "scope_101", got an empty success, and concluded there was no data.
    ctx = _ctx(store, sample_requests["case_18"])
    out = registry.run_read_tool(ctx, ToolCall("1", "query_performance", {"scope_ids": ["scope_101", "scope_102"]}))
    assert out.is_error and "is a scope of this case" in out.content
    assert all(s in out.content for s in ctx.view.scope_ids)


def test_unknown_comparison_lists_recorded_tests(store, sample_requests):
    ctx = _ctx(store, sample_requests["case_32"])
    out = registry.run_read_tool(ctx, ToolCall("1", "compare_variants", {"comparison_id": "ab_test_01"}))
    assert out.is_error and "recorded tests:" in out.content


def test_repeated_failing_calls_are_not_run_and_the_tool_is_stopped(store, sample_requests):
    ctx = _ctx(store, sample_requests["case_32"])
    bad = ToolCall("1", "compare_variants", {"comparison_id": "nope"})
    assert registry.run_read_tool(ctx, bad).is_error
    again = registry.run_read_tool(ctx, bad)
    assert again.is_error and "already failed" in again.content
    for i in range(2):
        registry.run_read_tool(ctx, ToolCall("x", "compare_variants", {"comparison_id": f"nope{i}"}))
    stopped = registry.run_read_tool(ctx, ToolCall("y", "compare_variants", {"comparison_id": "other"}))
    assert stopped.is_error and "stop calling it" in stopped.content


def test_result_over_the_context_limit_is_refused(store, sample_requests):
    ctx = _ctx(store, sample_requests["case_14"], result_limit=24_576)
    all_sections = ["cells", "scopes", "limits", "ads", "deliveries", "outcome_reports", "secondary_reports", "ab_tests", "video_segments", "peers"]
    big = registry.run_read_tool(ctx, ToolCall("1", "query_performance", {"sections": all_sections}))
    assert big.is_error and "too large" in big.content
    assert not registry.run_read_tool(ctx, ToolCall("2", "query_performance", {})).is_error  # defaults fit


def test_truncated_conversation_falls_back(tmp_path, store, sample_requests):
    # eval_high_click_low_conversion: Ollama cut a 24.4k-token prompt to 8.6k and the model said "no data".
    client = SizedClient([[("get_client_brief", {})]] * 5, [15_000, 20_000, 8_600])
    settings = replace(_settings(tmp_path), context_window_tokens=24_576)
    trace = _trace(tmp_path, "case_01")
    res = loop.run_case(sample_requests["case_01"], store, settings, _factory(client), trace)
    assert res.status == "fallback" and "truncated" in res.reason and res.turns == 3


def test_full_context_warns_then_falls_back(tmp_path, store, sample_requests):
    client = SizedClient([[("get_client_brief", {})]] * 5, [18_000, 23_000])
    settings = replace(_settings(tmp_path), context_window_tokens=24_576)
    trace = _trace(tmp_path, "case_01")
    res = loop.run_case(sample_requests["case_01"], store, settings, _factory(client), trace)
    assert res.status == "fallback" and "nearly full" in res.reason
    notes = [m["content"] for m in client.seen_payloads[1]["messages"] if m["role"] in ("system", "user") and "context tokens" in str(m["content"])]
    assert notes, "the model is told to submit before the hard stop"


def test_rejection_lists_the_fundable_alternative(tmp_path, store, sample_requests, sample_answers):
    # case_01: ad_13 in scope_110 breaks the uninstall limit; the repair dropped the scope instead
    # of moving to ad_12 there (fundable up to $55).
    bad = _case01_plan(sample_answers)
    bad["allocations"] = [{"ad_variant_id": "ad_13", "scope_id": "scope_110", "allocation_usd": 55},
                          {"ad_variant_id": "ad_13", "scope_id": "scope_29", "allocation_usd": 110}]
    client = ScriptedClient([[("submit_plan", bad)], [("submit_plan", _case01_plan(sample_answers))]])
    trace = _trace(tmp_path, "case_01")
    res = loop.run_case(sample_requests["case_01"], store, _settings(tmp_path), _factory(client), trace)
    assert res.status == "accepted"
    rejection = next(m["content"] for m in client.seen_payloads[1]["messages"] if m["role"] == "tool")
    assert "Fundable cells" in rejection and "- scope_110:" in rejection and "    ad_12:" in rejection


def test_unspent_fundable_room_is_sent_back_once(tmp_path, store, sample_requests, sample_answers):
    # case_637 / case_14: an empty or short plan was accepted while fundable cells had room.
    short = _case01_plan(sample_answers)
    short["allocations"] = [a for a in short["allocations"] if a["scope_id"] != "scope_110"]
    client = ScriptedClient([[("submit_plan", short)], [("submit_plan", short)]])
    trace = _trace(tmp_path, "case_01")
    res = loop.run_case(sample_requests["case_01"], store, _settings(tmp_path), _factory(client), trace)
    assert res.status == "accepted" and res.turns == 2 and res.repairs == 0  # resubmitting the same plan is accepted
    hint = next(m["content"] for m in client.seen_payloads[1]["messages"] if m["role"] == "tool")
    assert "Not accepted yet" in hint and "- scope_110:" in hint and "    ad_12:" in hint
    assert _events(trace, "validation_hint")[0]["kind"] == "unspent_fundable_room"


@pytest.mark.parametrize("case_id", ["case_01", "case_02", "case_14", "case_32", "case_637"])
def test_worked_answers_leave_no_fundable_room(store, sample_requests, sample_answers, case_id):
    # The nudge must never fire on a correct plan (checked on all 37 samples while designing it).
    assert advice.unspent_room(CutoffView(store, sample_requests[case_id]), sample_answers[case_id]) == []


def test_hint_counts_the_shared_scope_cap_once(store, sample_requests):
    # Run 2, eval_guardrail_breaker: two ads with "$77 of room" each in a $77 scope were both funded.
    view = CutoffView(store, sample_requests["case_02"])
    cells = advice.fundable_cells(view, {"allocations_json": []})
    by_scope = {}
    for c in cells:
        by_scope.setdefault(c["scope_id"], []).append(c)
    shared = next(g for g in by_scope.values() if len(g) > 1)
    assert all(c["scope_room_usd"] == shared[0]["scope_room_usd"] for c in shared)
    text = advice.describe(cells)
    assert "shared scope cap" in text and "for all its ads together" in text


def test_rejection_room_ignores_the_rejected_allocations(store, sample_requests):
    # Run 2: room computed on the rejected plan ($154 in a $77 scope) showed $0 and the scope was dropped.
    view = CutoffView(store, sample_requests["case_02"])
    first = next(c for c in advice.fundable_cells(view, {"allocations_json": []}) if c["scope_room_usd"] > 0)
    s = first["scope_id"]
    bad = {"allocations_json": [{"ad_variant_id": first["ad_id"], "scope": {"scope_id": s}, "allocation_usd": first["scope_cap_usd"] * 2}]}
    errors = [{"code": "scope_cap_exceeded", "path": "", "message": f"{s}: too much"}]
    room = {(c["ad_id"], c["scope_id"]): c["room_usd"] for c in advice.fundable_cells(view, advice.without_rejected(bad, errors))}
    assert room[(first["ad_id"], s)] == first["room_usd"] > 0


def test_invented_citations_get_the_real_ids_back(tmp_path, store, sample_requests, sample_answers):
    # Run 2: plans citing only "cells" / "cell_ad_27_scope_02" were rejected with no hint of the real IDs.
    bad = _case01_plan(sample_answers)
    bad["evidence_refs"] = [{"source_id": "cells", "detail": "metrics"}, {"source_id": "cell_ad_12_scope_110", "detail": "x"}]
    client = ScriptedClient([[("submit_plan", bad)], [("submit_plan", _case01_plan(sample_answers))]])
    trace = _trace(tmp_path, "case_01")
    res = loop.run_case(sample_requests["case_01"], store, _settings(tmp_path), _factory(client), trace)
    assert res.status == "accepted"
    rejection = next(m["content"] for m in client.seen_payloads[1]["messages"] if m["role"] == "tool")
    assert "Cite these record IDs" in rejection and "- ad_12 in scope_110:" in rejection and "delivery_" in rejection


def test_unspent_hint_fires_again_when_the_plan_changes(tmp_path, store, sample_requests, sample_answers):
    full = _case01_plan(sample_answers)
    short1 = copy.deepcopy(full); short1["allocations"] = [a for a in full["allocations"] if a["scope_id"] != "scope_110"]
    short2 = copy.deepcopy(full); short2["allocations"] = [{**a, "allocation_usd": a["allocation_usd"] - 10} for a in short1["allocations"]]
    client = ScriptedClient([[("submit_plan", short1)], [("submit_plan", short2)], [("submit_plan", full)]])
    trace = _trace(tmp_path, "case_01")
    res = loop.run_case(sample_requests["case_01"], store, _settings(tmp_path), _factory(client), trace)
    assert res.status == "accepted" and res.turns == 3 and len(_events(trace, "validation_hint")) == 2


def test_identical_resubmission_of_a_rejected_plan_stops_the_case(tmp_path, store, sample_requests, sample_answers):
    # Run 3: eval_high_click_low_conversion sent the same invented citations three times.
    bad = _case01_plan(sample_answers)
    bad["evidence_refs"] = [{"source_id": "cells", "detail": "metrics"}]
    client = ScriptedClient([[("submit_plan", bad)], [("submit_plan", bad)], [("submit_plan", _case01_plan(sample_answers))]])
    trace = _trace(tmp_path, "case_01")
    res = loop.run_case(sample_requests["case_01"], store, _settings(tmp_path), _factory(client), trace)
    assert res.status == "fallback" and "unchanged" in res.reason and client.calls == 2
