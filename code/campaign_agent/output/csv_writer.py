"""Writes output.csv: exact header, UTF-8, LF line endings, compact single-line JSON cells."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Iterable

from ..guard.schema import OUTPUT_COLUMNS

JSON_COLUMNS = [c for c in OUTPUT_COLUMNS if c.endswith("_json")]


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _format_number(x: Any) -> str:
    x = float(x)
    return str(int(round(x))) if abs(x - round(x)) < 1e-9 else f"{round(x, 2):.2f}".rstrip("0").rstrip(".")


def row_to_cells(plan: dict[str, Any]) -> dict[str, str]:
    cells = {"case_id": plan["case_id"]}
    for col in JSON_COLUMNS:
        value = plan.get(col, [])
        if not isinstance(value, list):
            raise ValueError(f"{col} must be a JSON array")
        cells[col] = compact_json(value)
    cells["unallocated_budget_usd"] = _format_number(plan["unallocated_budget_usd"])
    cells["rationale"] = " ".join(str(plan.get("rationale", "")).split())
    return cells


def write_output(rows: Iterable[dict[str, Any]], path: Path, expected_case_ids: list[str] | None = None) -> int:
    rows = list(rows)
    if expected_case_ids is not None:
        got = [r["case_id"] for r in rows]
        if sorted(got) != sorted(expected_case_ids) or len(set(got)) != len(got):
            missing = sorted(set(expected_case_ids) - set(got))
            raise ValueError(f"output must have exactly one row per case; missing {missing[:5]}…")
        order = {c: i for i, c in enumerate(expected_case_ids)}
        rows.sort(key=lambda r: order[r["case_id"]])
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=OUTPUT_COLUMNS, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
        writer.writeheader()
        for row in rows:
            writer.writerow(row_to_cells(row))
    tmp.replace(path)
    return len(rows)
