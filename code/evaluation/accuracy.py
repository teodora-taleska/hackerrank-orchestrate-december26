"""Accuracy of one row against its expected answer (worked samples, or a custom case's clean base).

Scores each output field in [0, 1] and combines them with fixed weights. Allocation correctness
dominates because it is the decision; prose fields are not compared word for word.
"""

from __future__ import annotations

from typing import Any

WEIGHTS = {
    "allocations": 0.40,
    "unallocated": 0.10,
    "metrics": 0.15,
    "comparisons": 0.15,
    "evidence": 0.10,
    "creative": 0.10,
}
TEST_FIELDS = ("estimated_cost_usd", "available_for_test_usd", "fits_budget", "fits_deadline")


def _alloc(row: dict[str, Any]) -> dict[tuple[str, str], float]:
    return {(a["ad_variant_id"], a["scope"]["scope_id"]): float(a["allocation_usd"]) for a in row.get("allocations_json") or []}


def _f1(got: set, want: set) -> float:
    if not got and not want:
        return 1.0
    if not got or not want:
        return 0.0
    tp = len(got & want)
    if tp == 0:
        return 0.0
    p, r = tp / len(got), tp / len(want)
    return 2 * p * r / (p + r)


def score_row(row: dict[str, Any], expected: dict[str, Any], budget: float) -> dict[str, Any]:
    detail: dict[str, Any] = {}
    parts: dict[str, float] = {}

    got, want = _alloc(row), _alloc(expected)
    exact = got == want
    cell_f1 = _f1(set(got), set(want))
    abs_err = sum(abs(got.get(k, 0) - want.get(k, 0)) for k in set(got) | set(want))
    parts["allocations"] = 1.0 if exact else 0.5 * cell_f1 + 0.5 * max(0.0, 1 - abs_err / max(budget, 1))
    detail["allocations"] = {"exact": exact, "cell_f1": round(cell_f1, 3), "abs_error_usd": round(abs_err, 2),
                             "got": {f"{a}/{s}": v for (a, s), v in sorted(got.items())},
                             "expected": {f"{a}/{s}": v for (a, s), v in sorted(want.items())}}

    u_got, u_want = float(row.get("unallocated_budget_usd") or 0), float(expected["unallocated_budget_usd"])
    parts["unallocated"] = 1.0 if abs(u_got - u_want) < 0.011 else max(0.0, 1 - abs(u_got - u_want) / max(budget, 1))
    detail["unallocated"] = {"got": u_got, "expected": u_want}

    def key(m):
        return (m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id"))

    got_m = {key(m): m for m in row.get("decision_metrics_json") or []}
    want_m = expected.get("decision_metrics_json") or []
    matched = 0
    for m in want_m:
        g = got_m.get(key(m))
        if g and all(
            (g.get(p) or {}).get("status") == m[p].get("status") and _num_eq((g.get(p) or {}).get("value"), m[p].get("value"))
            for p in ("primary", "secondary")
        ):
            matched += 1
    parts["metrics"] = matched / len(want_m) if want_m else (1.0 if not got_m else 0.5)
    detail["metrics"] = {"matched": matched, "expected": len(want_m), "reported": len(got_m)}

    want_c = expected.get("comparisons_json") or []
    got_c = row.get("comparisons_json") or []
    scores = []
    for c in want_c:
        if c["status"] == "analyzed":
            scores.append(1.0 if any(g.get("status") == "analyzed" and g.get("comparison_id") == c["comparison_id"] for g in got_c) else 0.0)
        else:
            cands = [g for g in got_c if g.get("status") == "proposed"]
            fields = [f for f in TEST_FIELDS if f in c]
            if not cands:
                scores.append(0.0)
            elif not fields:
                scores.append(1.0)
            else:
                best = max(sum(_num_eq(g.get(f), c[f]) for f in fields) / len(fields) for g in cands)
                scores.append(0.5 + 0.5 * best)
    extra = max(0, len(got_c) - len(want_c))
    parts["comparisons"] = (sum(scores) / len(scores) if scores else (1.0 if not got_c else 0.5)) * (0.9 ** extra)
    detail["comparisons"] = {"expected": [c.get("comparison_id") or "proposed" for c in want_c],
                             "got": [c.get("comparison_id") or c.get("status") for c in got_c], "per_expected": scores}

    want_e = {e["source_id"] for e in expected.get("evidence_refs_json") or []}
    got_e = {e.get("source_id") for e in row.get("evidence_refs_json") or []}
    parts["evidence"] = len(want_e & got_e) / len(want_e) if want_e else 1.0
    detail["evidence"] = {"recall": round(parts["evidence"], 3), "missing": sorted(want_e - got_e)[:8]}

    want_cr = {c.get("ad_variant_id") for c in expected.get("creative_recommendations_json") or []}
    got_cr = {c.get("ad_variant_id") for c in row.get("creative_recommendations_json") or []}
    parts["creative"] = len(want_cr & got_cr) / len(want_cr) if want_cr else (1.0 if not got_cr else 0.75)
    detail["creative"] = {"expected_ads": sorted(map(str, want_cr)), "got_ads": sorted(map(str, got_cr))}

    total = sum(WEIGHTS[k] * parts[k] for k in WEIGHTS)
    return {"score": round(total, 4), "parts": {k: round(v, 3) for k, v in parts.items()}, "detail": detail}


def _num_eq(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool) or a is None or b is None:
        return a == b
    try:
        return abs(float(a) - float(b)) < 0.006
    except (TypeError, ValueError):
        return a == b
