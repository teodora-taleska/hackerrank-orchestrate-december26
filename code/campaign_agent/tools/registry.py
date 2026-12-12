"""Tool registry bound to one case. Tools take IDs only, read through the cutoff view, and never
write, fetch URLs or touch paths outside the dataset."""

from __future__ import annotations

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


@dataclass
class ToolOutcome:
    content: str
    is_error: bool
    flags: list[dict[str, Any]]


def specs(include_vision: bool = True) -> list[ToolSpec]:
    """Deterministic order keeps the prompt-cache prefix stable."""
    tools = [spec for name, (spec, _) in READ_TOOLS.items() if include_vision or name != creative.SPEC.name]
    return tools + [plan.SPEC]


def run_read_tool(ctx: ToolContext, call: ToolCall) -> ToolOutcome:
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
        ctx.trace.event(
            "tool_call", tool=call.name, input=call.input, output=data, injection_flags=flags,
            output_chars=len(content), ms=round(1000 * (time.time() - started)),
        )
        return ToolOutcome(content, False, flags)
    except Exception as exc:  # tool errors go back to the model, never crash the case
        msg = f"{type(exc).__name__}: {exc}"
        ctx.trace.event("tool_call", tool=call.name, input=call.input, error=msg)
        return ToolOutcome(envelope.error(call.name, msg), True, [])
