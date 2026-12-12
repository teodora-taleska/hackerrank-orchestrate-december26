"""Deterministic metric engine: primary and secondary metrics per ad x scope.

The agent never computes these numbers itself. Rules (see DATA_NOTES.md section 9):
- Use only rows reported by the cutoff (the CutoffView already filters them).
- For each delivery, the latest outcome snapshot for the request's success event wins.
- A NULL count or numerator means the review is still open: status "pending".
- No report at all means status "unavailable".
- Values are rounded to 2 decimals with Python's round(); limit checks use the unrounded value.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..data.cutoff import CutoffView

PRIMARY_UNITS = {"cost_per_outcome": "USD", "net_value": "USD", "max_confirmed_outcomes": "count"}


def latest(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Latest row by reported_on (ties broken by ID order, which never happens in the shipped data)."""
    return max(rows, key=lambda r: (r["reported_on"], r.get("report_id", ""))) if rows else None


def meets(value: float, operator: str, limit: float) -> bool:
    if operator == "<=":
        return value <= limit
    if operator == ">=":
        return value >= limit
    if operator == "<":
        return value < limit
    if operator == ">":
        return value > limit
    raise ValueError(f"unsupported operator {operator!r}")


def round2(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


@dataclass
class CellMetrics:
    ad_id: str
    scope_id: str
    delivery_ids: list[str]
    spend_usd: float
    outcomes: int | None
    primary_value: float | int | None
    primary_status: str
    secondary_numerator: int | None
    secondary_denominator: int | None
    secondary_value: float | None
    secondary_status: str
    meets_limit: bool | None
    sources: dict[str, list[str]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def fundable(self) -> bool:
        """Evidence rule: confirmed primary and a confirmed secondary that meets the limit."""
        return self.primary_status == "confirmed" and self.secondary_status == "confirmed" and self.meets_limit is True

    def to_output(self, request) -> dict[str, Any]:
        """Shape used in decision_metrics_json."""
        return {
            "ad_variant_id": self.ad_id,
            "scope": {"scope_id": self.scope_id},
            "spend_usd": round2(self.spend_usd),
            "qualifying_outcomes": self.outcomes,
            "primary": {
                "name": request.objective,
                "unit": PRIMARY_UNITS.get(request.objective, ""),
                "value": self.primary_value,
                "status": self.primary_status,
            },
            "secondary": {
                "name": request.secondary_metric,
                "unit": "percent",
                "value": self.secondary_value,
                "status": self.secondary_status,
                "limit": request.secondary_limit_pct,
                "operator": request.secondary_operator,
                "meets_limit": self.meets_limit,
            },
        }


def _primary_value(objective: str, spend: float, outcomes: int, request) -> float | int | None:
    if objective == "cost_per_outcome":
        return round2(spend / outcomes) if outcomes > 0 else None
    if objective == "net_value":
        value = request.outcome_value_usd or 0.0
        incentive = request.incentive_cost_usd or 0.0
        return round2(outcomes * (value - incentive) - spend)
    if objective == "max_confirmed_outcomes":
        return outcomes
    raise ValueError(f"unsupported objective {objective!r}")


def compute_cell(view: CutoffView, ad_id: str, scope_id: str) -> CellMetrics:
    return compute_for_deliveries(view, view.deliveries([scope_id], [ad_id]), ad_id, scope_id)


def compute_for_deliveries(view: CutoffView, deliveries: list[dict[str, Any]], ad_id: str, scope_id: str) -> CellMetrics:
    """Metrics over an explicit set of deliveries (an ad x scope cell, or one arm of a test)."""
    request = view.request
    delivery_ids = [d["delivery_id"] for d in deliveries]
    spend = float(sum(d["spend_usd"] for d in deliveries))
    sources: dict[str, list[str]] = {"deliveries": delivery_ids, "outcome_reports": [], "secondary_reports": []}
    notes: list[str] = []

    # Primary: latest snapshot of the success event per delivery, summed when several deliveries exist.
    outcome_rows = [r for r in view.outcome_reports(delivery_ids) if r["event"] == request.success_event]
    primary_status = "confirmed"
    total_outcomes: int | None = 0
    if not deliveries:
        primary_status, total_outcomes = "unavailable", None
        notes.append("no delivery for this ad in this scope by the cutoff")
    for did in delivery_ids:
        snap = latest([r for r in outcome_rows if r["delivery_id"] == did])
        if snap is None:
            primary_status, total_outcomes = "unavailable", None
            notes.append(f"{did}: no {request.success_event} report by the cutoff")
            break
        sources["outcome_reports"].append(snap["report_id"])
        if snap["count"] is None:
            primary_status, total_outcomes = "pending", None
            notes.append(f"{did}: outcome count pending ({snap['report_id']})")
            break
        total_outcomes += int(snap["count"])

    primary_value = None
    if total_outcomes is not None:
        primary_value = _primary_value(request.objective, spend, total_outcomes, request)
        if primary_value is None:
            primary_status = "unavailable"
            notes.append("zero qualifying outcomes: cost per outcome undefined")

    # Secondary: latest report of the request's secondary metric per delivery, pooled as counts.
    sec_rows = [r for r in view.secondary_reports(delivery_ids) if r["metric"] == request.secondary_metric]
    secondary_status = "confirmed"
    num: int | None = 0
    den: int | None = 0
    if not deliveries:
        secondary_status, num, den = "unavailable", None, None
    for did in delivery_ids:
        snap = latest([r for r in sec_rows if r["delivery_id"] == did])
        if snap is None:
            secondary_status, num, den = "unavailable", None, None
            notes.append(f"{did}: no {request.secondary_metric} report by the cutoff")
            break
        sources["secondary_reports"].append(snap["report_id"])
        if snap["numerator"] is None:
            secondary_status, num = "pending", None
            den = None
            settles = snap.get("settles_on")
            notes.append(f"{did}: {request.secondary_metric} pending ({snap['report_id']}, settles {settles})")
            break
        num += int(snap["numerator"])
        den += int(snap["denominator"])

    secondary_value = None
    meets_limit = None
    if secondary_status == "confirmed":
        if den:
            rate = 100.0 * num / den
            secondary_value = round2(rate)
            meets_limit = meets(rate, request.secondary_operator, request.secondary_limit_pct)
        else:
            secondary_status = "unavailable"
            notes.append("secondary denominator is zero")

    return CellMetrics(
        ad_id=ad_id,
        scope_id=scope_id,
        delivery_ids=delivery_ids,
        spend_usd=spend,
        outcomes=total_outcomes,
        primary_value=primary_value,
        primary_status=primary_status,
        secondary_numerator=num if secondary_status == "confirmed" else None,
        secondary_denominator=den if secondary_status == "confirmed" else None,
        secondary_value=secondary_value,
        secondary_status=secondary_status,
        meets_limit=meets_limit,
        sources=sources,
        notes=notes,
    )


def all_cells(view: CutoffView, eligible_only: bool = False) -> list[CellMetrics]:
    """Metrics for every ad x scope pair that has deliveries in the case."""
    eligible = {s["scope_id"] for s in view.scopes() if s["eligible"] == 1}
    pairs = sorted({(d["ad_id"], d["scope_id"]) for d in view.deliveries()}, key=lambda p: (p[1], p[0]))
    return [compute_cell(view, ad, scope) for ad, scope in pairs if not eligible_only or scope in eligible]
