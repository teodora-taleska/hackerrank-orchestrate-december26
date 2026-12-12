"""query_performance: scopes, caps, computed metrics and (on request) the raw records behind them.

Every number in `cells` is computed by code from records available by the cutoff. Raw records are
returned so the model can read definitions, settle dates and free-text terms, and cite IDs.
"""

from __future__ import annotations

from typing import Any

from ..agent.llm import ToolSpec
from ..domain.limits import cell_cap
from ..domain.metrics import all_cells, compute_cell
from ..domain.stats import guardrail_headroom
from .envelope import clean_text

SECTIONS = ["cells", "scopes", "limits", "ads", "deliveries", "outcome_reports", "secondary_reports", "ab_tests", "video_segments", "peers"]
DEFAULT_SECTIONS = ["cells", "scopes", "limits", "ads"]

SPEC = ToolSpec(
    name="query_performance",
    description=(
        "Returns this case's performance evidence as of the request's cutoff (`as_of`); rows published later "
        "are withheld and counted in `hidden_by_cutoff`. Sections:\n"
        "- cells: per ad x scope, code-computed spend, qualifying outcomes, primary metric, secondary metric with "
        "numerator/denominator, whether it meets the client's limit, the effective spend cap, and the record IDs used.\n"
        "- scopes: market, audience, platform, language, eligibility and the scope's spend cap (shared by all ads in the scope).\n"
        "- limits: ad limits reported by the cutoff, including ones announced but not yet in force, with their reason text.\n"
        "- ads: copy, CTA, media files and source (campaign or peer).\n"
        "- deliveries, outcome_reports (every funnel event, with measurement definitions and settle dates), "
        "secondary_reports, ab_tests, video_segments: the raw records.\n"
        "- peers: competitor benchmark ads and their deliveries (never fundable; compare only when goal, audience "
        "and measurement window are comparable).\n"
        "Filter with scope_ids and ad_ids. Default sections: cells, scopes, limits, ads."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "sections": {"type": "array", "items": {"type": "string", "enum": SECTIONS}},
            "scope_ids": {"type": "array", "items": {"type": "string"}},
            "ad_ids": {"type": "array", "items": {"type": "string"}},
        },
        "additionalProperties": False,
    },
)


def _scope_row(s: dict[str, Any]) -> dict[str, Any]:
    keys = ["scope_id", "eligible", "max_spend_usd", "country", "region", "audience", "platform", "channel", "device", "os", "language", "age_band"]
    row = {k: s.get(k) for k in keys}
    row["eligible"] = s.get("eligible") == 1
    row["audience_text"] = clean_text(row.pop("audience"))
    return row


def _cell_row(view, c) -> dict[str, Any]:
    req = view.request
    out = c.to_output(req)
    cap = cell_cap(view, c.ad_id, c.scope_id)
    sec = out["secondary"]
    if c.secondary_status == "confirmed" and c.secondary_denominator:
        sec = {
            **sec,
            "numerator": c.secondary_numerator,
            "denominator": c.secondary_denominator,
            "headroom": guardrail_headroom(c.secondary_numerator, c.secondary_denominator, req.secondary_operator, req.secondary_limit_pct),
        }
    return {
        "ad_id": c.ad_id,
        "scope_id": c.scope_id,
        "scope_eligible": cap.eligible,
        "spend_usd": out["spend_usd"],
        "qualifying_outcomes": out["qualifying_outcomes"],
        "primary": out["primary"],
        "secondary": sec,
        "fundable_by_evidence": c.fundable,
        "effective_cap_usd": cap.cap_usd,
        "cap_detail": {k: v for k, v in cap.to_dict().items() if k not in ("ad_id", "scope_id", "eligible", "effective_cap_usd")},
        "source_ids": c.sources,
        "notes": c.notes,
    }


def _ad_row(view, a: dict[str, Any]) -> dict[str, Any]:
    media = [p.name for p in view.store.media_paths(a.get("media_path"))]
    return {
        "ad_id": a["ad_id"],
        "ad_source": a["ad_source"],
        "brand_text": clean_text(a.get("brand")),
        "ad_copy_text": clean_text(a.get("ad_copy")),
        "cta_text": clean_text(a.get("cta")),
        "media_files": media,
        "media_types": sorted({"video" if m.lower().endswith((".mp4", ".mov", ".webm")) else "image" for m in media}),
    }


def _outcome_row(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "report_id": r["report_id"],
        "delivery_id": r["delivery_id"],
        "stage": r["stage"],
        "event": r["event"],
        "count": r["count"],
        "reported_on": r["reported_on"],
        "settles_on": r["settles_on"],
        "measurement_definition_text": clean_text(r.get("measurement_definition")),
    }


def _ab_row(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "comparison_id": r["comparison_id"],
        "arm_id": r["arm_id"],
        "delivery_id": r["delivery_id"],
        "reported_on": r["reported_on"],
        "assignment_method_text": clean_text(r.get("assignment_method")),
        "changed_element_text": clean_text(r.get("changed_element")),
        "held_fixed_text": clean_text(r.get("held_fixed")),
    }


def run(ctx, args: dict[str, Any]) -> dict[str, Any]:
    view = ctx.view
    sections = args.get("sections") or DEFAULT_SECTIONS
    unknown = [s for s in sections if s not in SECTIONS]
    if unknown:
        raise ValueError(f"unknown sections {unknown}; choose from {SECTIONS}")
    scope_filter = set(args.get("scope_ids") or []) or None
    ad_filter = set(args.get("ad_ids") or []) or None
    foreign = sorted((scope_filter or set()) - set(view.scope_ids))
    if scope_filter and not (scope_filter & set(view.scope_ids)):
        # An empty "success" here reads as "no data"; first eval run: case_18 guessed scope IDs and
        # funded nothing. Fail loudly with the real IDs.
        raise ValueError(f"none of scope_ids {sorted(scope_filter)} is a scope of this case; its scopes are {sorted(view.scope_ids)}. Omit scope_ids to get all of them.")
    case_ad_ids = {a["ad_id"] for a in view.case_ads()} | {a["ad_id"] for a in view.peer_ads()}
    if ad_filter and not (ad_filter & case_ad_ids):
        raise ValueError(f"none of ad_ids {sorted(ad_filter)} is an ad of this case; its ads are {sorted(a['ad_id'] for a in view.case_ads())}. Omit ad_ids to get all of them.")
    deliveries = [
        d for d in view.deliveries()
        if (scope_filter is None or d["scope_id"] in scope_filter) and (ad_filter is None or d["ad_id"] in ad_filter)
    ]
    delivery_ids = [d["delivery_id"] for d in deliveries]
    out: dict[str, Any] = {"case_id": view.request.case_id, "as_of": view.as_of, "hidden_by_cutoff": view.hidden_row_counts()}
    if foreign:
        out["ignored_scope_ids"] = {"ids": foreign, "reason": "not scopes of this case"}

    if "scopes" in sections:
        out["scopes"] = [_scope_row(s) for s in view.scopes() if scope_filter is None or s["scope_id"] in scope_filter]
    if "cells" in sections:
        cells = all_cells(view)
        out["cells"] = [
            _cell_row(view, c) for c in cells
            if (scope_filter is None or c.scope_id in scope_filter) and (ad_filter is None or c.ad_id in ad_filter)
        ]
    if "limits" in sections:
        out["limits"] = [
            {
                "limit_id": r["limit_id"], "scope_id": r["scope_id"], "ad_id": r["ad_id"],
                "max_spend_usd": r["max_spend_usd"], "remaining_capacity": r["remaining_capacity"],
                "effective_on": r["effective_on"], "reported_on": r["reported_on"], "in_force": r["in_force"],
                "reason_text": clean_text(r.get("reason")),
            }
            for r in view.ad_limits(include_future=True)
            if (scope_filter is None or r["scope_id"] in scope_filter) and (ad_filter is None or r["ad_id"] in ad_filter)
        ]
    if "ads" in sections:
        ads = view.case_ads()
        out["ads"] = [_ad_row(view, a) for a in ads if ad_filter is None or a["ad_id"] in ad_filter]
    if "deliveries" in sections:
        out["deliveries"] = deliveries
    if "outcome_reports" in sections:
        out["outcome_reports"] = [_outcome_row(r) for r in view.outcome_reports(delivery_ids)]
    if "secondary_reports" in sections:
        out["secondary_reports"] = view.secondary_reports(delivery_ids)
    if "ab_tests" in sections:
        out["ab_tests"] = [_ab_row(r) for r in view.ab_tests(delivery_ids)]
    if "video_segments" in sections:
        out["video_segments"] = view.video_segments(delivery_ids)
    if "peers" in sections:
        peer_deliveries = view.peer_deliveries()
        pids = [d["delivery_id"] for d in peer_deliveries]
        out["peers"] = {
            "note": "Competitor benchmarks. Never fundable. Compare only when goal, audience and measurement window match.",
            "ads": [_ad_row(view, a) for a in view.peer_ads()],
            "deliveries": [{**d, "audience_text": clean_text(d.pop("audience", None))} for d in peer_deliveries],
            "outcome_reports": [_outcome_row(r) for r in view.outcome_reports(pids)],
            "secondary_reports": view.secondary_reports(pids),
            "video_segments": view.video_segments(pids),
        }
    return out


def cell_metrics_entry(view, ad_id: str, scope_id: str) -> dict[str, Any]:
    """decision_metrics_json entry, computed by code."""
    return compute_cell(view, ad_id, scope_id).to_output(view.request)
