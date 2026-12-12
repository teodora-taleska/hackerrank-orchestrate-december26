"""Read-only access to the supplied dataset (SQLite tables, request CSVs, campaign briefs).

Nothing here applies the evidence cutoff; use CutoffView for anything the agent sees.
"""

from __future__ import annotations

import csv
import re
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TABLES = (
    "ab_tests",
    "ad_limits",
    "ads",
    "case_scopes",
    "delivery_report",
    "outcome_reports",
    "secondary_reports",
    "video_segment_metrics",
)


def _opt_float(value: str) -> float | None:
    value = (value or "").strip()
    return float(value) if value else None


@dataclass(frozen=True)
class CaseRequest:
    case_id: str
    campaign_id: str
    question: str
    as_of: str
    decision_deadline: str
    budget_usd: float
    objective: str
    success_event: str
    outcome_value_usd: float | None
    incentive_cost_usd: float | None
    secondary_metric: str
    secondary_operator: str
    secondary_limit_pct: float

    @classmethod
    def from_row(cls, row: dict[str, str]) -> "CaseRequest":
        return cls(
            case_id=row["case_id"].strip(),
            campaign_id=row["campaign_id"].strip(),
            question=row["question"],
            as_of=row["as_of"].strip(),
            decision_deadline=row["decision_deadline"].strip(),
            budget_usd=float(row["budget_usd"]),
            objective=row["objective"].strip(),
            success_event=row["success_event"].strip(),
            outcome_value_usd=_opt_float(row.get("outcome_value_usd", "")),
            incentive_cost_usd=_opt_float(row.get("incentive_cost_usd", "")),
            secondary_metric=row["secondary_metric"].strip(),
            secondary_operator=row["secondary_operator"].strip(),
            secondary_limit_pct=float(row["secondary_limit_pct"]),
        )


@dataclass(frozen=True)
class Brief:
    campaign_id: str
    path: Path
    text: str


class Store:
    """Opens every table read-only. Rows come back as plain dicts."""

    def __init__(self, dataset_dir: Path) -> None:
        self.dataset_dir = Path(dataset_dir)
        # uri=True so ATTACH accepts read-only file: URIs (mode=ro).
        self.db = sqlite3.connect("file::memory:", uri=True, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        for table in TABLES:
            uri = (self.dataset_dir / f"{table}.sqlite").resolve().as_uri() + "?mode=ro"
            self.db.execute(f"ATTACH DATABASE ? AS {table}", (uri,))
        self._briefs: dict[str, Brief] | None = None
        self._lock = threading.Lock()  # one shared connection; case workers run in threads

    # -- generic -------------------------------------------------------------
    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self.db.execute(sql, params).fetchall()]

    # -- requests --------------------------------------------------------------
    def load_requests(self, filename: str = "marketing_requests.csv") -> list[CaseRequest]:
        with (self.dataset_dir / filename).open("r", encoding="utf-8", newline="") as fh:
            return [CaseRequest.from_row(r) for r in csv.DictReader(fh)]

    # -- briefs ----------------------------------------------------------------
    def briefs(self) -> dict[str, Brief]:
        if self._briefs is None:
            found: dict[str, Brief] = {}
            for path in sorted((self.dataset_dir / "campaign_briefs").glob("*.md")):
                text = path.read_text(encoding="utf-8")
                match = re.search(r"campaign_\d+", text)
                if match:
                    found[match.group(0)] = Brief(match.group(0), path, text)
            self._briefs = found
        return self._briefs

    def brief(self, campaign_id: str) -> Brief | None:
        return self.briefs().get(campaign_id)

    # -- media -----------------------------------------------------------------
    def media_paths(self, media_field: str | None) -> list[Path]:
        """Resolve an ads.media_path value (newline-separated for carousels) to files inside media/."""
        if not media_field:
            return []
        media_root = (self.dataset_dir / "media").resolve()
        paths: list[Path] = []
        for part in media_field.split("\n"):
            part = part.strip()
            if not part:
                continue
            resolved = (self.dataset_dir / part).resolve()
            if media_root not in resolved.parents:
                raise ValueError(f"media path escapes the media folder: {part!r}")
            paths.append(resolved)
        return paths
