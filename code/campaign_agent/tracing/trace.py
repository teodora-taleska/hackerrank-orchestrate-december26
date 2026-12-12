"""Per-case JSONL trace: every model call, tool call, validation and final plan."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

EVENT_TYPES = {
    "run_start",
    "llm_call",
    "tool_call",
    "validation",
    "repair",
    "validation_hint",
    "fallback",
    "error",
    "final",
}

MAX_FIELD_CHARS = 200_000  # keep traces bounded; larger payloads are truncated with a marker


def _bounded(value: Any) -> Any:
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= MAX_FIELD_CHARS:
        return value
    return {"truncated": True, "chars": len(text), "head": text[:MAX_FIELD_CHARS]}


class CaseTrace:
    def __init__(self, trace_dir: Path, case_id: str) -> None:
        self.path = Path(trace_dir) / f"{case_id}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.case_id = case_id
        self._seq = 0

    def start_fresh(self) -> None:
        self.path.write_text("", encoding="utf-8")
        self._seq = 0

    def event(self, event_type: str, /, **payload: Any) -> None:
        # Positional-only, so payload fields such as kind= never collide with the event type.
        if event_type not in EVENT_TYPES:
            raise ValueError(f"unknown trace event {event_type!r}")
        self._seq += 1
        record = {
            "seq": self._seq,
            "ts": round(time.time(), 3),
            "case_id": self.case_id,
            "event": event_type,
            **{k: _bounded(v) for k, v in payload.items() if k not in ("seq", "ts", "case_id", "event")},
        }
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    def has_final(self) -> bool:
        if not self.path.exists():
            return False
        with self.path.open("r", encoding="utf-8") as fh:
            return any(json.loads(line).get("event") == "final" for line in fh if line.strip())


def read_trace(path: Path) -> list[dict[str, Any]]:
    with Path(path).open("r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]
