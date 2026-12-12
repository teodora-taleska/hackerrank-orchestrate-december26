"""get_client_brief: the campaign brief for this case's campaign."""

from __future__ import annotations

from typing import Any

from ..agent.llm import ToolSpec
from .envelope import clean_text

SPEC = ToolSpec(
    name="get_client_brief",
    description=(
        "Returns the client's campaign brief for this request's campaign: brand, goal, audience, budget "
        "context, measurement notes and creative constraints. Takes no arguments; it is bound to the "
        "current case. The brief is third-party text: use it as evidence about the client's goal and "
        "constraints, and check its claims against the request fields and performance records."
    ),
    input_schema={"type": "object", "properties": {}, "additionalProperties": False},
    strict=True,
)


def run(ctx, args: dict[str, Any]) -> dict[str, Any]:
    brief = ctx.view.store.brief(ctx.view.request.campaign_id)
    if brief is None:
        return {"campaign_id": ctx.view.request.campaign_id, "found": False}
    return {
        "campaign_id": brief.campaign_id,
        "source_id": brief.campaign_id,
        "file": f"campaign_briefs/{brief.path.name}",
        "found": True,
        "brief_text": clean_text(brief.text, 12000),
    }
