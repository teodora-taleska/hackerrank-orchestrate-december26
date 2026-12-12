"""LLM-as-judge: do the comparisons support the claims?

Code assembles the facts (cell metrics and full compare_variants statistics for every recorded
test of the case), so the judge never has to compute; it only decides whether each claim in the
plan follows from them. Uses the same provider adapters, cache and usage tracing as the agent.
JUDGE_MODEL overrides the model (default: LLM_MODEL). A judge from the same model family as the
agent shares its blind spots, so the deterministic checks remain the primary signal.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from campaign_agent.agent.llm import FatalLLMError, ToolSpec, make_session_factory
from campaign_agent.cache.disk_cache import DiskCache
from campaign_agent.data.cutoff import CutoffView
from campaign_agent.data.ids import SourceRegistry
from campaign_agent.domain.limits import cell_cap
from campaign_agent.domain.metrics import all_cells
from campaign_agent.tools import compare
from campaign_agent.tools.registry import ToolContext
from campaign_agent.tracing.trace import CaseTrace

PROMPT = (Path(__file__).resolve().parent / "judge_prompt_v1.md").read_text(encoding="utf-8")
SCORE = {"supported": 1.0, "partly_supported": 0.5, "unsupported": 0.0, "no_claims": None}

VERDICT_TOOL = ToolSpec(
    name="record_verdict",
    description="Record whether the plan's comparisons support its claims.",
    input_schema={
        "type": "object",
        "properties": {
            "verdict": {"type": "string", "enum": ["supported", "partly_supported", "unsupported", "no_claims"]},
            "claims": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "claim": {"type": "string"},
                        "supported": {"type": "string", "enum": ["yes", "partly", "no"]},
                        "reason": {"type": "string"},
                    },
                    "required": ["claim", "supported", "reason"],
                    "additionalProperties": False,
                },
            },
            "summary": {"type": "string"},
        },
        "required": ["verdict", "claims", "summary"],
        "additionalProperties": False,
    },
    strict=True,
)


CLAIM_SCORE = {"yes": 1.0, "partly": 0.5, "no": 0.0}


def verdict_from_claims(claims: list[dict[str, Any]]) -> tuple[str, float | None]:
    """The verdict follows the per-claim labels, computed by code. A small judge often labels four
    claims "yes" and one "no" and then calls the whole plan unsupported; the model's own overall
    verdict is kept as model_verdict for reference only."""
    labels = [CLAIM_SCORE[c.get("supported")] for c in claims if c.get("supported") in CLAIM_SCORE]
    if not labels:
        return "no_claims", None
    score = sum(labels) / len(labels)
    verdict = "supported" if score == 1 else "unsupported" if score == 0 else "partly_supported"
    return verdict, round(score, 3)


def facts_for(view: CutoffView, row: dict[str, Any]) -> dict[str, Any]:
    """Every cell of the case, not only those the plan reports: a claim about an ad the plan does not
    fund ("ad_142 misses the limit") must be checkable too."""
    request = view.request
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]): a["allocation_usd"] for a in row.get("allocations_json") or []}
    scopes = {s["scope_id"]: s for s in view.scopes()}
    metrics = []
    for c in all_cells(view):
        if not c.delivery_ids:
            continue
        cap = cell_cap(view, c.ad_id, c.scope_id)
        entry = c.to_output(request)
        entry["secondary"].update({"numerator": c.secondary_numerator, "denominator": c.secondary_denominator})
        entry.update({
            "notes": c.notes,  # pending reports with their settle dates, missing reports
            "cap_detail": {k: v for k, v in cap.to_dict().items() if k in ("scope_cap_usd", "ad_limit_usd", "ad_limit_id", "remaining_capacity", "announced_not_in_force", "notes")},
            "scope_eligible": cap.eligible,
            "scope_market": {k: scopes.get(c.scope_id, {}).get(k) for k in ("country", "region", "audience", "platform")},
            "effective_cap_usd": cap.cap_usd,
            "fundable_by_evidence": c.fundable,
            "funded_in_plan_usd": funded.get((c.ad_id, c.scope_id), 0),
        })
        metrics.append(entry)
    ctx = ToolContext(view, SourceRegistry(view), None)
    tests = []
    for cid in sorted({t["comparison_id"] for t in view.ab_tests()}):
        try:
            tests.append(compare.run(ctx, {"comparison_id": cid}))
        except ValueError:
            continue
    limits = [
        {k: row.get(k) for k in ("limit_id", "ad_id", "scope_id", "max_spend_usd", "remaining_capacity", "effective_on", "reported_on", "in_force")}
        | {"reason": (row.get("reason") or "")[:400]}
        for row in view.ad_limits(include_future=True)
    ]
    return {
        "request": {
            "question": request.question, "decision_deadline": request.decision_deadline,
            "objective": request.objective, "success_event": request.success_event, "budget_usd": request.budget_usd,
            "secondary_limit": f"{request.secondary_metric} {request.secondary_operator} {request.secondary_limit_pct:g}%",
            "as_of": request.as_of,
        },
        "cell_metrics": metrics,
        "ad_limits": limits,
        "recorded_tests": tests,
    }


class Judge:
    def __init__(self, settings, cache_dir: Path, trace_dir: Path, factory=None) -> None:
        model = os.environ.get("JUDGE_MODEL") or settings.llm_model
        self.settings = replace(settings, llm_model=model)
        self.factory = factory or make_session_factory(self.settings, DiskCache(cache_dir, "llm"))
        self.trace_dir = trace_dir
        self.model = model

    def judge(self, view: CutoffView, row: dict[str, Any]) -> dict[str, Any]:
        plan = {k: row.get(k) for k in ("allocations_json", "comparisons_json", "creative_recommendations_json", "rationale")}
        message = json.dumps({"plan_under_review": plan, "facts": facts_for(view, row)}, ensure_ascii=False, default=str)
        trace = CaseTrace(self.trace_dir, row["case_id"])
        trace.start_fresh()
        session = self.factory(PROMPT, [VERDICT_TOOL], "medium")
        session.add_user_text(message)
        for attempt in range(2):
            started = time.time()
            try:
                res = session.step()
            except FatalLLMError:
                raise
            except Exception as exc:
                trace.event("error", kind=type(exc).__name__, message=str(exc))
                return {"verdict": "judge_error", "score": None, "summary": f"{type(exc).__name__}: {exc}", "claims": []}
            trace.event("llm_call", role="judge", provider=session.provider, model=res.model, cache_hit=res.cache_hit,
                        usage=res.usage, stop_reason=res.stop_reason, ms=round(1000 * (time.time() - started)))
            call = next((c for c in res.tool_calls if c.name == VERDICT_TOOL.name), None)
            if call is not None:
                v = call.input or {}
                claims = [c for c in (v.get("claims") or []) if isinstance(c, dict)]
                verdict, score = verdict_from_claims(claims)
                result = {"verdict": verdict, "score": score, "model_verdict": v.get("verdict"),
                          "summary": str(v.get("summary", ""))[:600], "claims": claims}
                trace.event("final", status="judged", plan=result)
                if res.tool_calls:
                    session.add_tool_results([(c.id, '{"status":"recorded"}', False) for c in res.tool_calls])
                return result
            if res.tool_calls:
                session.add_tool_results([(c.id, '{"error":"use record_verdict"}', True) for c in res.tool_calls])
            session.add_operator_note("Call record_verdict now with your verdict.")
        return {"verdict": "judge_error", "score": None, "summary": "the judge did not call record_verdict", "claims": []}
