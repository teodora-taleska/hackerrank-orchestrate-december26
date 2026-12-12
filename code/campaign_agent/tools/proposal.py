"""propose_test: prices and schedules a proposed two-arm test in code.

Every term the model uses (price, fees, audience minimums, delivery rate, start date, review days,
result deadline) must come with a verbatim quote and the source ID it was quoted from. Code checks
that the quote appears in that source and that the number appears in the quote, then does all the
arithmetic: cost, money left after rollout, per-arm affordability, shortfall, delivery days, result
date and whether it meets the deadline.
"""

from __future__ import annotations

import math
import re
from datetime import date, timedelta
from typing import Any

from ..agent.llm import ToolSpec
from ..domain.metrics import round2

NUMBER_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30,
}
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"]


def _quoted_term(extra: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            **extra,
            "quote": {"type": "string", "description": "Exact words copied from the source that state this term."},
            "source_id": {"type": "string", "description": "ID of the record quoted: the case ID (question), a limit ID, a comparison ID, the campaign ID (brief) or a report ID."},
        },
        "required": required + ["quote", "source_id"],
        "additionalProperties": False,
    }


SPEC = ToolSpec(
    name="propose_test",
    description=(
        "Prices and schedules a proposed two-arm test. Give each term you rely on with a verbatim quote and the "
        "source ID it comes from; code checks the quote and computes the estimated cost (both arms plus one-time "
        "fees), the money available after your planned rollout, whether it fits, what each arm could afford, the "
        "shortfall, the number of delivery days, the result date (start date is day zero, then full delivery days, "
        "then full review days) and whether it meets the result deadline. Omit terms the request and records do "
        "not give. Use the returned estimated_cost_usd and fits_deadline in submit_plan."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "arms": {"type": "array", "items": {"type": "string"}, "description": "Short arm names, e.g. current vs edited."},
            "planned_rollout_usd": {"type": "number", "description": "Total rollout allocation you plan to submit."},
            "media_price": _quoted_term(
                {
                    "amount_usd": {"type": "number"},
                    "basis": {"type": "string", "enum": ["per_arm", "total"]},
                },
                ["amount_usd", "basis"],
            ),
            "one_time_fees": {"type": "array", "items": _quoted_term({"amount_usd": {"type": "number"}, "label": {"type": "string"}}, ["amount_usd", "label"])},
            "audience": _quoted_term(
                {
                    "required_per_arm": {"type": "integer"},
                    "available_per_arm": {"type": "integer"},
                    "deliverable_per_arm_per_day": {"type": "integer"},
                },
                ["required_per_arm"],
            ),
            "start": _quoted_term({"date": {"type": "string", "description": "YYYY-MM-DD"}}, ["date"]),
            "review_days": _quoted_term({"days": {"type": "integer"}}, ["days"]),
            "result_needed_by": _quoted_term({"date": {"type": "string", "description": "YYYY-MM-DD"}}, ["date"]),
        },
        "required": ["arms", "planned_rollout_usd"],
        "additionalProperties": False,
    },
)


def _norm(text: str) -> str:
    text = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", text).strip().lower()


def _number_in(quote: str, value: float) -> bool:
    q = _norm(quote)
    nums = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", q)]
    if any(abs(n - value) < 1e-6 for n in nums):
        return True
    return any(re.search(rf"\b{w}\b", q) for w, n in NUMBER_WORDS.items() if n == value)


def _date_in(quote: str, iso: str) -> bool:
    try:
        d = date.fromisoformat(iso)
    except ValueError:
        return False
    q = _norm(quote)
    month = MONTHS[d.month - 1]
    return iso in q or bool(re.search(rf"\b({month}|{month[:3]})\.? {d.day}(st|nd|rd|th)?\b", q)) or bool(
        re.search(rf"\b{d.day}(st|nd|rd|th)? ({month}|{month[:3]})\b", q)
    )


def _check(ctx, term: dict[str, Any] | None, name: str, number_keys=(), date_key=None) -> list[str]:
    if not term:
        return []
    problems = []
    source = ctx.registry.text_for(term["source_id"])
    if source is None:
        return [f"{name}: {term['source_id']} has no text that can be quoted (or is not a source of this case)"]
    if _norm(term["quote"]) not in _norm(source):
        problems.append(f"{name}: the quote does not appear verbatim in {term['source_id']}")
    for key in number_keys:
        if term.get(key) is not None and not _number_in(term["quote"], term[key]):
            problems.append(f"{name}: {key}={term[key]} is not stated in the quote")
    if date_key and term.get(date_key) and not _date_in(term["quote"], term[date_key]):
        problems.append(f"{name}: {date_key}={term[date_key]} is not stated in the quote")
    return problems


def run(ctx, args: dict[str, Any]) -> dict[str, Any]:
    request = ctx.view.request
    arms = args.get("arms") or []
    n_arms = max(len(arms), 2)
    price = args.get("media_price")
    fees = args.get("one_time_fees") or []
    audience = args.get("audience")
    start = args.get("start")
    review = args.get("review_days")
    needed_by = args.get("result_needed_by")

    problems: list[str] = []
    problems += _check(ctx, price, "media_price", ("amount_usd",))
    for i, fee in enumerate(fees):
        problems += _check(ctx, fee, f"one_time_fees[{i}]", ("amount_usd",))
    problems += _check(ctx, audience, "audience", ("required_per_arm", "available_per_arm", "deliverable_per_arm_per_day"))
    problems += _check(ctx, start, "start", date_key="date")
    problems += _check(ctx, review, "review_days", ("days",))
    problems += _check(ctx, needed_by, "result_needed_by", date_key="date")

    out: dict[str, Any] = {"arms": arms, "verified_terms": not problems, "term_problems": problems}
    planned = float(args.get("planned_rollout_usd") or 0.0)
    available = round2(request.budget_usd - planned)
    out["available_for_test_usd"] = available
    if planned > request.budget_usd + 1e-6:
        out["warning"] = f"planned rollout ${planned:g} exceeds the budget ${request.budget_usd:g}"

    fee_total = sum(float(f["amount_usd"]) for f in fees)
    if price:
        media = float(price["amount_usd"]) * (n_arms if price["basis"] == "per_arm" else 1)
        cost = round2(media + fee_total)
        out["estimated_cost_usd"] = cost
        out["cost_breakdown"] = {"media_usd": round2(media), "one_time_fees_usd": round2(fee_total), "arms": n_arms}
        out["fits_budget"] = cost <= available + 1e-6
        affordable = (available - fee_total) / n_arms
        out["affordable_media_per_arm_usd"] = round2(max(affordable, 0.0))
        if price["basis"] == "per_arm":
            out["shortfall_per_arm_usd"] = round2(max(float(price["amount_usd"]) - affordable, 0.0))
        out["shortfall_total_usd"] = round2(max(cost - available, 0.0))

    if audience:
        req_n = audience["required_per_arm"]
        avail_n = audience.get("available_per_arm")
        rate = audience.get("deliverable_per_arm_per_day")
        if avail_n is not None:
            out["audience_sufficient"] = req_n <= avail_n
        if rate:
            out["delivery_days"] = math.ceil(req_n / rate)

    if start and review is not None and "delivery_days" in out:
        try:
            result_date = date.fromisoformat(start["date"]) + timedelta(days=out["delivery_days"] + review["days"])
            out["result_date"] = result_date.isoformat()
            if needed_by:
                out["fits_deadline"] = result_date <= date.fromisoformat(needed_by["date"])
        except ValueError as exc:
            problems.append(f"date error: {exc}")
    elif needed_by:
        out["fits_deadline"] = None
        out["deadline_note"] = "cannot schedule: start date, review days and delivery rate are all needed"

    out["for_submit_plan"] = {k: out[k] for k in ("estimated_cost_usd", "fits_deadline") if k in out and out[k] is not None}
    if problems:
        out["for_submit_plan"] = {}
        out["advice"] = "Fix the quoted terms (copy the exact words from the named source) and call propose_test again."
    return out
