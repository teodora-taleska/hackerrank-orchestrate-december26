"""Trace checks: did the agent retrieve what its plan relies on?

Reads the case's JSONL trace. A plan relies on the brief, on the performance cells it funds, on
every source it cites, on the tests it analyzes or proposes and on the creatives it changes; each
must have come back in a successful tool result before the plan was accepted.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .checks import finding


def load_trace(trace_dir: Path, case_id: str) -> list[dict[str, Any]]:
    path = Path(trace_dir) / f"{case_id}.jsonl"
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def summarize(events: list[dict[str, Any]]) -> dict[str, Any]:
    final = next((e for e in reversed(events) if e["event"] == "final"), None)
    llm = [e for e in events if e["event"] == "llm_call"]
    return {
        "status": final.get("status") if final else "missing",
        "reason": final.get("reason", "") if final else "",
        "turns": len([e for e in llm if e.get("role") != "vision"]),
        "repairs": len([e for e in events if e["event"] == "repair"]),
        "tool_calls": [e.get("tool") for e in events if e["event"] == "tool_call"],
        "injection_flags": sum(len(e.get("injection_flags") or []) for e in events if e["event"] == "tool_call"),
        "auto_fixes": sum(len(e.get("auto_fixes") or []) for e in events if e["event"] == "validation"),
    }


def check_trace(row: dict[str, Any], events: list[dict[str, Any]], vision_enabled: bool) -> list[dict[str, Any]]:
    def f(check: str, ok: bool, severity: str, detail: str) -> dict[str, Any]:
        return finding(check, ok, severity, detail, group="trace")

    if not events:
        return [f("trace_present", False, "major", "no trace for this case")]
    info = summarize(events)
    out = [f("agent_plan_accepted", info["status"] == "accepted", "major",
             f"{info['status']}" + (f": {info['reason']}" if info["reason"] else "") + f" after {info['turns']} turn(s), {info['repairs']} repair(s)")]
    if info["status"] != "accepted":
        return out  # the plan is the code fallback's; reliance checks would test the fallback, not the agent

    ok_calls = [e for e in events if e["event"] == "tool_call" and "error" not in e]
    by_tool: dict[str, list[dict[str, Any]]] = {}
    for e in ok_calls:
        by_tool.setdefault(e["tool"], []).append(e)
    seen_text = "\n".join(json.dumps(e.get("output"), ensure_ascii=False) for e in ok_calls)

    out.append(f("retrieved_brief", "get_client_brief" in by_tool, "major",
                 "brief read" if "get_client_brief" in by_tool else "plan made without reading the client brief"))
    cells_seen = {
        (c.get("ad_id"), c.get("scope_id"))
        for e in by_tool.get("query_performance", [])
        for c in (e.get("output") or {}).get("cells", [])
    }
    out.append(f("retrieved_performance", bool(cells_seen), "major",
                 f"{len(cells_seen)} cell(s) retrieved" if cells_seen else "no performance cells retrieved"))

    unseen = [f"{a['ad_variant_id']}/{a['scope']['scope_id']}" for a in row.get("allocations_json") or []
              if (a["ad_variant_id"], a["scope"]["scope_id"]) not in cells_seen]
    out.append(f("funded_cells_retrieved", not unseen, "major",
                 f"funded without retrieving the cell: {unseen}" if unseen else "every funded cell was retrieved"))

    request_ids = {row["case_id"]}
    cited = [e.get("source_id") for e in row.get("evidence_refs_json") or []]
    not_seen = [s for s in cited if s and s not in request_ids and f'"{s}"' not in seen_text]
    out.append(f("cited_evidence_retrieved", not not_seen, "major",
                 f"cited but never returned by a tool: {not_seen[:6]}" if not_seen else f"{len(cited)} citation(s) all retrieved"))

    compared = {(e.get("input") or {}).get("comparison_id") for e in by_tool.get("compare_variants", [])}
    for c in row.get("comparisons_json") or []:
        if c.get("status") == "analyzed":
            cid = c.get("comparison_id")
            out.append(f("analyzed_test_retrieved", cid in compared, "major",
                         f"{cid}: compare_variants called" if cid in compared else f"{cid}: analyzed without calling compare_variants"))
        elif c.get("status") == "proposed" and (c.get("estimated_cost_usd") is not None or "fits_deadline" in c):
            ok = any((e.get("output") or {}).get("verified_terms") for e in by_tool.get("propose_test", []))
            out.append(f("test_cost_from_tool", ok, "major",
                         "priced with propose_test" if ok else "test priced without a verified propose_test result"))

    inspected = {(e.get("input") or {}).get("ad_id") for e in by_tool.get("inspect_creative", [])}
    for c in row.get("creative_recommendations_json") or []:
        ad = c.get("ad_variant_id")
        if ad is None:
            continue
        if ad in inspected:
            out.append(f("creative_inspected", True, "minor", f"{ad}: inspected"))
        else:
            seen = f'"{ad}"' in seen_text
            detail = f"{ad}: creative change proposed without looking at the creative"
            if not vision_enabled:
                detail += " (vision was off in this run)"
            out.append(f("creative_inspected", False, "minor" if seen else "major", detail if seen else detail + "; the ad was never retrieved"))
    return out
