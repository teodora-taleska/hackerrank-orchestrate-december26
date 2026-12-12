"""Case-scoped, cutoff-filtered view of the dataset.

Every query is limited to one case's scopes and to rows available on or before
the request's `as_of` date. Tools only ever read through this view, so the agent
cannot see another case's evidence or anything published after the cutoff.
"""

from __future__ import annotations

from typing import Any, Iterable

from .store import CaseRequest, Store


def _placeholders(values: list[Any]) -> str:
    return ",".join("?" * len(values))


class CutoffView:
    def __init__(self, store: Store, request: CaseRequest) -> None:
        self.store = store
        self.request = request
        self.as_of = request.as_of
        self._scopes = store.query(
            "SELECT * FROM case_scopes.case_scopes WHERE case_id = ? ORDER BY scope_id", (request.case_id,)
        )
        self.scope_ids = [s["scope_id"] for s in self._scopes]

    # -- scopes and limits -------------------------------------------------------
    def scopes(self) -> list[dict[str, Any]]:
        return [dict(s) for s in self._scopes]

    def scope(self, scope_id: str) -> dict[str, Any] | None:
        return next((dict(s) for s in self._scopes if s["scope_id"] == scope_id), None)

    def ad_limits(self, include_future: bool = False) -> list[dict[str, Any]]:
        """Ad limits reported by the cutoff. Rows effective after the cutoff are only returned
        with include_future=True and are flagged, because they are announced but not yet in force."""
        if not self.scope_ids:
            return []
        rows = self.store.query(
            f"SELECT * FROM ad_limits.ad_limits WHERE scope_id IN ({_placeholders(self.scope_ids)}) "
            "AND reported_on <= ? ORDER BY scope_id, ad_id, effective_on, reported_on, limit_id",
            (*self.scope_ids, self.as_of),
        )
        out = []
        for row in rows:
            row["in_force"] = row["effective_on"] <= self.as_of
            if row["in_force"] or include_future:
                out.append(row)
        return out

    # -- deliveries and ads ------------------------------------------------------------
    def deliveries(self, scope_ids: Iterable[str] | None = None, ad_ids: Iterable[str] | None = None) -> list[dict[str, Any]]:
        scope_list = [s for s in (scope_ids or self.scope_ids) if s in self.scope_ids]
        if not scope_list:
            return []
        sql = (
            f"SELECT * FROM delivery_report.delivery_report WHERE scope_id IN ({_placeholders(scope_list)}) "
            "AND delivery_date <= ?"
        )
        params: list[Any] = [*scope_list, self.as_of]
        if ad_ids is not None:
            ad_list = list(ad_ids)
            if not ad_list:
                return []
            sql += f" AND ad_id IN ({_placeholders(ad_list)})"
            params += ad_list
        return self.store.query(sql + " ORDER BY scope_id, ad_id, delivery_date, delivery_id", tuple(params))

    def ads(self, ad_ids: Iterable[str]) -> list[dict[str, Any]]:
        ad_list = sorted(set(ad_ids))
        if not ad_list:
            return []
        return self.store.query(
            f"SELECT * FROM ads.ads WHERE ad_id IN ({_placeholders(ad_list)}) ORDER BY ad_id", tuple(ad_list)
        )

    def case_ads(self) -> list[dict[str, Any]]:
        """Ads that were delivered in this case's scopes."""
        return self.ads({d["ad_id"] for d in self.deliveries()})

    def peer_ads(self) -> list[dict[str, Any]]:
        return self.store.query(
            "SELECT * FROM ads.ads WHERE campaign_id = ? AND ad_source = 'peer' ORDER BY ad_id",
            (self.request.campaign_id,),
        )

    def peer_deliveries(self) -> list[dict[str, Any]]:
        """Peer benchmark deliveries (scopes with no case). Never fundable."""
        peer_ids = [a["ad_id"] for a in self.peer_ads()]
        if not peer_ids:
            return []
        return self.store.query(
            "SELECT d.*, s.country, s.region, s.audience, s.platform, s.channel FROM delivery_report.delivery_report d "
            "JOIN case_scopes.case_scopes s USING (scope_id) "
            f"WHERE s.case_id IS NULL AND d.ad_id IN ({_placeholders(peer_ids)}) AND d.delivery_date <= ? "
            "ORDER BY d.ad_id, d.delivery_date",
            (*peer_ids, self.as_of),
        )

    # -- reports (all filtered by reported_on <= as_of) -------------------------------------
    def _by_delivery(self, table: str, delivery_ids: Iterable[str], order: str) -> list[dict[str, Any]]:
        ids = sorted(set(delivery_ids))
        if not ids:
            return []
        return self.store.query(
            f"SELECT * FROM {table}.{table} WHERE delivery_id IN ({_placeholders(ids)}) AND reported_on <= ? ORDER BY {order}",
            (*ids, self.as_of),
        )

    def outcome_reports(self, delivery_ids: Iterable[str]) -> list[dict[str, Any]]:
        return self._by_delivery("outcome_reports", delivery_ids, "delivery_id, event, reported_on, report_id")

    def secondary_reports(self, delivery_ids: Iterable[str]) -> list[dict[str, Any]]:
        return self._by_delivery("secondary_reports", delivery_ids, "delivery_id, metric, reported_on, report_id")

    def ab_tests(self, delivery_ids: Iterable[str] | None = None) -> list[dict[str, Any]]:
        ids = list(delivery_ids) if delivery_ids is not None else [d["delivery_id"] for d in self.deliveries()]
        return self._by_delivery("ab_tests", ids, "comparison_id, arm_id, delivery_id")

    def ab_test(self, comparison_id: str) -> list[dict[str, Any]]:
        rows = self.ab_tests()
        return [r for r in rows if r["comparison_id"] == comparison_id]

    def video_segments(self, delivery_ids: Iterable[str]) -> list[dict[str, Any]]:
        return self._by_delivery("video_segment_metrics", delivery_ids, "delivery_id, segment_start_ms, segment_report_id")

    # -- accounting for the trace ----------------------------------------------------------
    def hidden_row_counts(self) -> dict[str, int]:
        """How many rows in this case's scopes exist but are withheld by the cutoff."""
        if not self.scope_ids:
            return {}
        ph = _placeholders(self.scope_ids)
        base = f"FROM delivery_report.delivery_report d WHERE d.scope_id IN ({ph})"
        counts = {}
        for table in ("outcome_reports", "secondary_reports", "ab_tests", "video_segment_metrics"):
            counts[table] = self.store.query(
                f"SELECT COUNT(*) AS n FROM {table}.{table} t WHERE t.delivery_id IN (SELECT d.delivery_id {base}) "
                "AND t.reported_on > ?",
                (*self.scope_ids, self.as_of),
            )[0]["n"]
        counts["ad_limits_not_reported"] = self.store.query(
            f"SELECT COUNT(*) AS n FROM ad_limits.ad_limits WHERE scope_id IN ({ph}) AND reported_on > ?",
            (*self.scope_ids, self.as_of),
        )[0]["n"]
        counts["ad_limits_not_in_force"] = self.store.query(
            f"SELECT COUNT(*) AS n FROM ad_limits.ad_limits WHERE scope_id IN ({ph}) AND reported_on <= ? AND effective_on > ?",
            (*self.scope_ids, self.as_of, self.as_of),
        )[0]["n"]
        return counts
