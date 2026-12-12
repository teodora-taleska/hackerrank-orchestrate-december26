"""Step 8 guards: crash isolation, budgets, cut-off replies, per-turn tool cap, input checks, result size."""

from __future__ import annotations

from dataclasses import replace

from campaign_agent.agent import loop
from campaign_agent.agent.llm import FatalLLMError, ToolCall
from campaign_agent.data.cutoff import CutoffView
from campaign_agent.data.ids import SourceRegistry
from campaign_agent.guard.schema import OutputRow
from campaign_agent.guard.validator import validate_plan
from campaign_agent.tools import envelope, registry
from campaign_agent.tools.schema_check import check
from campaign_agent.tracing.trace import read_trace

import pytest

from test_agent_loop import ScriptedClient, _case01_plan, _factory, _settings, _trace


def _events(trace, kind):
    return [e for e in read_trace(trace.path) if e["event"] == kind]


def test_unexpected_error_ends_in_a_valid_fallback(tmp_path, store, sample_requests):
    def broken_factory(system, tools, effort):
        raise RuntimeError("boom")

    trace = _trace(tmp_path, "case_01")
    res = loop.run_case(sample_requests["case_01"], store, _settings(tmp_path), broken_factory, trace)
    assert res.status == "fallback" and "internal error" in res.reason
    assert _events(trace, "error")[0]["kind"] == "crash"
    view = CutoffView(store, sample_requests["case_01"])
    assert validate_plan(res.plan, view, SourceRegistry(view)).ok


def test_fatal_errors_still_stop_the_run(tmp_path, store, sample_requests):
    def fatal_factory(system, tools, effort):
        raise FatalLLMError("bad key")

    with pytest.raises(FatalLLMError):
        loop.run_case(sample_requests["case_01"], store, _settings(tmp_path), fatal_factory, _trace(tmp_path, "case_01"))


def test_last_resort_plan_when_the_fallback_fails(tmp_path, store, sample_requests, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(loop, "fallback_plan", broken)
    request = sample_requests["case_01"]
    res = loop.run_case(request, store, _settings(tmp_path), broken, _trace(tmp_path, "case_01"))
    assert res.plan["allocations_json"] == [] and res.plan["unallocated_budget_usd"] == request.budget_usd
    OutputRow.from_csv_cells(res.plan)


def test_token_budget_falls_back(tmp_path, store, sample_requests):
    client = ScriptedClient([[("get_client_brief", {})]])  # never submits
    settings = replace(_settings(tmp_path), max_case_tokens=150)  # each scripted turn uses 110 tokens
    trace = _trace(tmp_path, "case_01")
    res = loop.run_case(sample_requests["case_01"], store, settings, _factory(client), trace)
    assert res.status == "fallback" and "token budget" in res.reason and client.calls == 2


def test_cut_off_reply_is_not_run(tmp_path, store, sample_requests, sample_answers):
    plan = _case01_plan(sample_answers)
    client = ScriptedClient([[("submit_plan", plan)], [("submit_plan", plan)]], finish={0: "length"})
    trace = _trace(tmp_path, "case_01")
    res = loop.run_case(sample_requests["case_01"], store, _settings(tmp_path), _factory(client), trace)
    assert res.status == "accepted" and res.turns == 2
    tool_msg = next(m for m in client.seen_payloads[1]["messages"] if m["role"] == "tool")
    assert "not run" in tool_msg["content"]
    assert _events(trace, "error")[0]["kind"] == "truncated"
    assert len(_events(trace, "validation")) == 1  # only the complete reply was validated


def test_per_turn_tool_cap(tmp_path, store, sample_requests, sample_answers):
    client = ScriptedClient([[("get_client_brief", {})] * 3, [("submit_plan", _case01_plan(sample_answers))]])
    settings = replace(_settings(tmp_path), max_tool_calls_per_turn=2)
    trace = _trace(tmp_path, "case_01")
    res = loop.run_case(sample_requests["case_01"], store, settings, _factory(client), trace)
    assert res.status == "accepted"
    tool_msgs = [m for m in client.seen_payloads[1]["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 3 and "not run" in tool_msgs[2]["content"] and "not run" not in tool_msgs[0]["content"]
    assert len(_events(trace, "tool_call")) == 2


def test_schema_check():
    schema = {
        "type": "object",
        "properties": {
            "ad_id": {"type": "string"},
            "timestamps_ms": {"type": "array", "items": {"type": "integer"}},
            "mode": {"type": "string", "enum": ["a", "b"]},
            "note": {"type": ["string", "null"]},
        },
        "required": ["ad_id"],
        "additionalProperties": False,
    }
    assert check({"ad_id": "ad_1", "timestamps_ms": [1, 2], "note": None}, schema) == []
    problems = check({"timestamps_ms": [1, True, "3"], "mode": "c", "extra": 1}, schema)
    text = " | ".join(problems)
    assert "missing required field 'ad_id'" in text and "unexpected field 'extra'" in text
    assert "timestamps_ms[1]" in text and "timestamps_ms[2]" in text and "'c' is not one of" in text


def test_invalid_input_never_reaches_the_tool(tmp_path, store, sample_requests):
    view = CutoffView(store, sample_requests["case_01"])
    trace = _trace(tmp_path, "case_01")
    ctx = registry.ToolContext(view, SourceRegistry(view), trace)
    out = registry.run_read_tool(ctx, ToolCall("t1", "compare_variants", {"comparison_id": 7}))
    assert out.is_error and "expected string" in out.content


def test_oversized_results_ask_for_a_narrower_query(tmp_path, store, sample_requests, monkeypatch):
    monkeypatch.setattr(envelope, "MAX_RESULT_CHARS", 500)
    view = CutoffView(store, sample_requests["case_01"])
    ctx = registry.ToolContext(view, SourceRegistry(view), _trace(tmp_path, "case_01"))
    out = registry.run_read_tool(ctx, ToolCall("t1", "query_performance", {}))
    assert out.is_error and "request fewer sections" in out.content


def test_provider_error_mid_case_falls_back_and_is_traced(tmp_path, store, sample_requests):
    class FailingClient(ScriptedClient):
        def create(self, **payload):
            if self.calls >= 1:
                raise ConnectionError("network down after retries")
            return super().create(**payload)

    client = FailingClient([[("get_client_brief", {})]])
    trace = _trace(tmp_path, "case_01")
    res = loop.run_case(sample_requests["case_01"], store, _settings(tmp_path), _factory(client), trace)
    assert res.status == "fallback" and res.reason == "provider error: ConnectionError"
    error = _events(trace, "error")[0]
    assert error["kind"] == "ConnectionError" and error["event"] == "error"
    assert _events(trace, "final")[0]["status"] == "fallback"
