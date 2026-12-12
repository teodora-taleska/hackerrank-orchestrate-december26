"""Tool registry bound to one case. Tools take IDs only, read through the cutoff view, and never
write, fetch URLs or touch paths outside the dataset."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..agent.llm import ToolCall, ToolSpec
from ..data.cutoff import CutoffView
from ..data.ids import SourceRegistry
from ..tracing.trace import CaseTrace
from . import brief, compare, creative, envelope, performance, plan, proposal, schema_check

READ_TOOLS: dict[str, tuple[ToolSpec, Callable[[Any, dict], Any]]] = {
    brief.SPEC.name: (brief.SPEC, brief.run),
    performance.SPEC.name: (performance.SPEC, performance.run),
    compare.SPEC.name: (compare.SPEC, compare.run),
    proposal.SPEC.name: (proposal.SPEC, proposal.run),
    creative.SPEC.name: (creative.SPEC, creative.run),
}
SUBMIT = plan.SPEC.name


@dataclass
class ToolContext:
    view: CutoffView
    registry: SourceRegistry
    trace: CaseTrace
    # Verified propose_test results: a test cost in the submitted plan must match one of these.
    test_estimates: list[dict[str, Any]] = field(default_factory=list)
    vision: Any = None  # VisionClient for inspect_creative; None disables it
    result_limit: int = 120_000  # characters per tool result (Settings.tool_result_limit)
    # Failed calls in this case: exact repeats are not run again, and a tool that keeps failing is
    # stopped. First eval run: five propose_test calls with invented terms filled the context.
    failed_calls: dict[str, str] = field(default_factory=dict)
    failures_by_tool: dict[str, int] = field(default_factory=dict)


MAX_FAILURES_PER_TOOL = 3
GIVE_UP_ADVICE = {
    proposal.SPEC.name: "Propose the test in submit_plan without estimated_cost_usd and fits_deadline (leave them null) "
                        "and say in the rationale that no verified price or date was available.",
    compare.SPEC.name: "Report only the recorded tests you could analyze; propose a new test if one is needed.",
}


@dataclass
class ToolOutcome:
    content: str
    is_error: bool
    flags: list[dict[str, Any]]


def specs(include_vision: bool = True) -> list[ToolSpec]:
    """Deterministic order keeps the prompt-cache prefix stable."""
    tools = [spec for name, (spec, _) in READ_TOOLS.items() if include_vision or name != creative.SPEC.name]
    return tools + [plan.SPEC]


def _call_key(call: ToolCall) -> str:
    return call.name + ":" + json.dumps(call.input or {}, sort_keys=True, ensure_ascii=False)


def run_read_tool(ctx: ToolContext, call: ToolCall) -> ToolOutcome:
    key = _call_key(call)
    if key in ctx.failed_calls:
        ctx.trace.event("tool_call", tool=call.name, input=call.input, error="repeated failing call", blocked=True)
        return ToolOutcome(envelope.error(call.name, f"not run: this exact call already failed ({ctx.failed_calls[key][:300]}). "
                                          "Change the input, or move on without it."), True, [])
    if ctx.failures_by_tool.get(call.name, 0) >= MAX_FAILURES_PER_TOOL:
        ctx.trace.event("tool_call", tool=call.name, input=call.input, error="tool stopped after repeated failures", blocked=True)
        return ToolOutcome(envelope.error(call.name, f"not run: {call.name} failed {MAX_FAILURES_PER_TOOL} times in this case; stop calling it. "
                                          + GIVE_UP_ADVICE.get(call.name, "Continue with the evidence you have.")), True, [])
    outcome = _run(ctx, call)
    failed = outcome.is_error or (call.name == proposal.SPEC.name and '"verified_terms": false' in outcome.content)
    if failed:
        ctx.failed_calls[key] = outcome.content
        ctx.failures_by_tool[call.name] = ctx.failures_by_tool.get(call.name, 0) + 1
    return outcome


def _run(ctx: ToolContext, call: ToolCall) -> ToolOutcome:
    started = time.time()
    entry = READ_TOOLS.get(call.name)
    if entry is None:
        content = envelope.error(call.name, f"unknown tool {call.name!r}")
        ctx.trace.event("tool_call", tool=call.name, input=call.input, error="unknown tool")
        return ToolOutcome(content, True, [])
    problems = schema_check.check(call.input or {}, entry[0].input_schema)
    if problems:
        ctx.trace.event("tool_call", tool=call.name, input=call.input, error="invalid input", problems=problems)
        return ToolOutcome(envelope.error(call.name, "invalid input: " + "; ".join(problems)), True, [])
    try:
        data = entry[1](ctx, call.input or {})
        if call.name == proposal.SPEC.name and data.get("verified_terms") and (
            "estimated_cost_usd" in data or data.get("fits_deadline") is not None
        ):
            ctx.test_estimates.append(data)
        content, flags = envelope.wrap(call.name, data)
        if len(content) > ctx.result_limit:
            msg = (f"result too large for this model's context ({len(content):,} characters, limit {ctx.result_limit:,}). "
                   "Call query_performance with no arguments first: the default sections cover every cell, scope, limit and ad "
                   "of the case. Then ask for one or two raw sections at a time. Do not narrow to the ads the question names.")
            ctx.trace.event("tool_call", tool=call.name, input=call.input, error="result too large", output_chars=len(content))
            return ToolOutcome(envelope.error(call.name, msg), True, [])
        ctx.trace.event(
            "tool_call", tool=call.name, input=call.input, output=data, injection_flags=flags,
            output_chars=len(content), ms=round(1000 * (time.time() - started)),
        )
        return ToolOutcome(content, False, flags)
    except Exception as exc:  # tool errors go back to the model, never crash the case
        msg = f"{type(exc).__name__}: {exc}"
        ctx.trace.event("tool_call", tool=call.name, input=call.input, error=msg)
        return ToolOutcome(envelope.error(call.name, msg), True, [])
