"""Checks that a cited source ID exists, belongs to the case, and was available by the cutoff."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property

from .cutoff import CutoffView


@dataclass(frozen=True)
class SourceCheck:
    source_id: str
    ok: bool
    reason: str = ""


class SourceRegistry:
    def __init__(self, view: CutoffView) -> None:
        self.view = view

    @cached_property
    def _deliveries(self) -> dict[str, dict]:
        return {d["delivery_id"]: d for d in self.view.deliveries()}

    @cached_property
    def _allowed(self) -> dict[str, str]:
        """source_id -> kind, for every ID the agent may cite in this case."""
        v = self.view
        allowed: dict[str, str] = {v.request.case_id: "case", v.request.campaign_id: "brief"}
        allowed.update({s: "scope" for s in v.scope_ids})
        allowed.update({d: "delivery" for d in self._deliveries})
        allowed.update({a["ad_id"]: "ad" for a in v.case_ads()})
        allowed.update({a["ad_id"]: "peer_ad" for a in v.peer_ads()})
        allowed.update({l["limit_id"]: "ad_limit" for l in v.ad_limits(include_future=True)})
        ids = list(self._deliveries)
        allowed.update({r["report_id"]: "outcome_report" for r in v.outcome_reports(ids)})
        allowed.update({r["report_id"]: "secondary_report" for r in v.secondary_reports(ids)})
        allowed.update({r["comparison_id"]: "ab_test" for r in v.ab_tests(ids)})
        allowed.update({r["segment_report_id"]: "video_segment" for r in v.video_segments(ids)})
        # Peer benchmark deliveries (scopes with no case) may be cited, never funded.
        peer_ids = [d["delivery_id"] for d in v.peer_deliveries()]
        allowed.update({d: "peer_delivery" for d in peer_ids})
        allowed.update({r["report_id"]: "peer_outcome_report" for r in v.outcome_reports(peer_ids)})
        allowed.update({r["report_id"]: "peer_secondary_report" for r in v.secondary_reports(peer_ids)})
        allowed.update({r["segment_report_id"]: "peer_video_segment" for r in v.video_segments(peer_ids)})
        return allowed

    def kind(self, source_id: str) -> str | None:
        return self._allowed.get(source_id)

    def check(self, source_id: str) -> SourceCheck:
        if not isinstance(source_id, str) or not source_id:
            return SourceCheck(str(source_id), False, "empty source_id")
        if source_id in self._allowed:
            return SourceCheck(source_id, True)
        return SourceCheck(
            source_id,
            False,
            "not found in this case's evidence available by the cutoff (unknown, another case's, or published after as_of)",
        )

    def text_for(self, source_id: str) -> str | None:
        """Free text behind a source ID, for checking that a quoted term really appears there."""
        v = self.view
        kind = self.kind(source_id)
        if kind == "case":
            return v.request.question
        if kind == "brief":
            brief = v.store.brief(source_id)
            return brief.text if brief else None
        if kind == "ad_limit":
            row = next((r for r in v.ad_limits(include_future=True) if r["limit_id"] == source_id), None)
            return row["reason"] if row else None
        if kind == "ab_test":
            rows = v.ab_test(source_id)
            return " ".join(" ".join(filter(None, (r["assignment_method"], r["changed_element"], r["held_fixed"]))) for r in rows)
        if kind in ("outcome_report", "peer_outcome_report"):
            ids = list(self._deliveries) + [d["delivery_id"] for d in v.peer_deliveries()]
            row = next((r for r in v.outcome_reports(ids) if r["report_id"] == source_id), None)
            return row["measurement_definition"] if row else None
        if kind in ("ad", "peer_ad"):
            row = next(iter(v.ads([source_id])), None)
            return " ".join(filter(None, (row["ad_copy"], row["cta"]))) if row else None
        return None

    @cached_property
    def comparison_arms(self) -> dict[str, set[str]]:
        arms: dict[str, set[str]] = {}
        for r in self.view.ab_tests():
            arms.setdefault(r["comparison_id"], set()).add(r["arm_id"])
        return arms
