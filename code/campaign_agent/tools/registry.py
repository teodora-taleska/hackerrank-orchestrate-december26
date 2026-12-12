"""Tool registry bound to one case. Tools take IDs only, read through the cutoff view, and never
write, fetch URLs or touch paths outside the dataset."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable

from ..agent.llm import ToolCall, ToolSpec
from ..data.cutoff import CutoffView
from ..data.ids import SourceRegistry
from ..tracing.trace import CaseTrace
from . import brief, envelope, performance, plan

READ_TOOLS: dict[str, tuple[ToolSpec, Callable[[Any, dict], Any]]] = {
    brief.SPEC.name: (brief.SPEC, brief.run),
    performance.SPEC.name: (performance.SPEC, performance.run),
}
SUBMIT = plan.SPEC.name


@dataclass
class ToolContext:
    view: CutoffView
    registry: SourceRegistry
    trace: CaseTrace


@dataclass
class ToolOutcome:
    content: str
    is_error: bool
    flags: list[dict[str, Any]]


def specs() -> list[ToolSpec]:
    """Deterministic order keeps the prompt-cache prefix stable."""
    return [spec for spec, _ in READ_TOOLS.values()] + [plan.SPEC]


def run_read_tool(ctx: ToolContext, call: ToolCall) -> ToolOutcome:
    started = time.time()
    entry = READ_TOOLS.get(call.name)
    if entry is None:
        content = envelope.error(call.name, f"unknown tool {call.name!r}")
        ctx.trace.event("tool_call", tool=call.name, input=call.input, error="unknown tool")
        return ToolOutcome(content, True, [])
    try:
        data = entry[1](ctx, call.input or {})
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
