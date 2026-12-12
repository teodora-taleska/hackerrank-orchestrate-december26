"""Token and cost accounting, built from the llm_call events in the case traces."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .trace import read_trace

# USD per million tokens. Rates for models not listed must be supplied before a run is reported.
PRICES_PER_MTOK: dict[str, dict[str, float]] = {
    "claude-opus-5-5": {"input": 4.00, "output": 20.00, "cache_read": 0.20},
    "claude-sonnet-5-5": {"input": 2.00, "output": 10.00, "cache_read": 0.10},
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50},
    "claude-fable-5-2": {"input": 8.00, "output": 40.00, "cache_read": 0.20},
}


@dataclass
class ModelUsage:
    provider: str = ""
    calls: int = 0
    cached_replays: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def cost_usd(self, model: str) -> float | None:
        price = PRICES_PER_MTOK.get(model)
        if price is None:
            return None
        cache_read_rate = price.get("cache_read", price["input"])
        cache_write_rate = price.get("cache_write", price["input"])
        return (
            self.input_tokens * price["input"]
            + self.output_tokens * price["output"]
            + self.cache_read_tokens * cache_read_rate
            + self.cache_write_tokens * cache_write_rate
        ) / 1_000_000


@dataclass
class RunUsage:
    requests: int = 0
    by_model: dict[str, ModelUsage] = field(default_factory=lambda: defaultdict(ModelUsage))


def collect_usage(trace_dir: Path) -> RunUsage:
    run = RunUsage()
    for path in sorted(Path(trace_dir).glob("*.jsonl")):
        run.requests += 1
        for event in read_trace(path):
            if event.get("event") != "llm_call":
                continue
            usage = event.get("usage") or {}
            m = run.by_model[event.get("model", "unknown")]
            m.provider = event.get("provider", m.provider)
            if event.get("cache_hit"):
                m.cached_replays += 1
                continue  # replayed from the local cache: not billed in this run
            m.calls += 1
            m.input_tokens += int(usage.get("input_tokens") or 0)
            m.output_tokens += int(usage.get("output_tokens") or 0)
            m.cache_read_tokens += int(usage.get("cache_read_input_tokens") or 0)
            m.cache_write_tokens += int(usage.get("cache_creation_input_tokens") or 0)
    return run


def render_usage_report(run: RunUsage) -> str:
    lines = ["# Token usage and cost", "", f"Requests in run: {run.requests}", ""]
    lines.append("| Provider | Model | Calls | Cache replays | Input | Cache read | Cache write | Output | Est. cost (USD) |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    total_tokens = 0
    total_cost = 0.0
    cost_known = True
    for model, m in sorted(run.by_model.items()):
        cost = m.cost_usd(model)
        cost_known &= cost is not None
        total_cost += cost or 0.0
        total_tokens += m.input_tokens + m.output_tokens + m.cache_read_tokens + m.cache_write_tokens
        lines.append(
            f"| {m.provider} | {model} | {m.calls} | {m.cached_replays} | {m.input_tokens:,} | {m.cache_read_tokens:,} | "
            f"{m.cache_write_tokens:,} | {m.output_tokens:,} | {'n/a' if cost is None else f'{cost:,.2f}'} |"
        )
    n = max(run.requests, 1)
    lines += [
        "",
        f"- Total tokens: {total_tokens:,}",
        f"- Average tokens per request: {total_tokens / n:,.0f}",
        f"- Estimated total cost: {'unknown (missing price)' if not cost_known else f'${total_cost:,.2f}'}",
        f"- Estimated cost per request: {'unknown' if not cost_known else f'${total_cost / n:,.4f}'}",
    ]
    return "\n".join(lines) + "\n"
