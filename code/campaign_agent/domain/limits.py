"""Spend caps per ad x scope: the scope cap and the latest ad limit in force at the cutoff."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..data.cutoff import CutoffView


@dataclass
class CellCap:
    ad_id: str
    scope_id: str
    eligible: bool
    scope_cap_usd: float | None
    ad_limit_usd: float | None
    ad_limit_id: str | None
    remaining_capacity: int | None
    cap_usd: float  # effective dollar cap (0 when not fundable by limits)
    pending_limits: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ad_id": self.ad_id,
            "scope_id": self.scope_id,
            "eligible": self.eligible,
            "scope_cap_usd": self.scope_cap_usd,
            "ad_limit_usd": self.ad_limit_usd,
            "ad_limit_id": self.ad_limit_id,
            "remaining_capacity": self.remaining_capacity,
            "effective_cap_usd": self.cap_usd,
            "announced_not_in_force": self.pending_limits,
            "notes": self.notes,
        }


def _latest_in_force(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    in_force = [r for r in rows if r["in_force"]]
    if not in_force:
        return None
    return max(in_force, key=lambda r: (r["effective_on"], r["reported_on"], r["limit_id"]))


def cell_cap(view: CutoffView, ad_id: str, scope_id: str) -> CellCap:
    scope = view.scope(scope_id)
    notes: list[str] = []
    if scope is None:
        return CellCap(ad_id, scope_id, False, None, None, None, None, 0.0, notes=["scope is not part of this case"])
    eligible = scope["eligible"] == 1
    scope_cap = scope["max_spend_usd"]
    rows = [r for r in view.ad_limits(include_future=True) if r["scope_id"] == scope_id and r["ad_id"] == ad_id]
    current = _latest_in_force(rows)
    pending = [
        {"limit_id": r["limit_id"], "max_spend_usd": r["max_spend_usd"], "effective_on": r["effective_on"]}
        for r in rows
        if not r["in_force"]
    ]
    ad_limit = current["max_spend_usd"] if current else None
    capacity = current["remaining_capacity"] if current else None

    caps = [c for c in (scope_cap, ad_limit) if c is not None]
    cap = float(min(caps)) if caps else 0.0
    if not eligible:
        cap = 0.0
        notes.append("scope is not eligible")
    if scope_cap is None:
        notes.append("scope has no spend cap on record")
        if ad_limit is None:
            cap = 0.0
            notes.append("no dollar cap available: cannot size an allocation")
    if capacity == 0:
        notes.append(f"{current['limit_id']} reports remaining_capacity 0")
    if pending:
        notes.append("an ad limit is announced but takes effect after the cutoff")
    return CellCap(
        ad_id=ad_id,
        scope_id=scope_id,
        eligible=eligible,
        scope_cap_usd=scope_cap,
        ad_limit_usd=ad_limit,
        ad_limit_id=current["limit_id"] if current else None,
        remaining_capacity=capacity,
        cap_usd=max(cap, 0.0),
        pending_limits=pending,
        notes=notes,
    )
