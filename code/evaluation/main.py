"""Evaluator for the whole agent run.

    py code/evaluation/main.py --suites samples custom            # evaluate existing runs
    py code/evaluation/main.py --suites custom --run --no-judge    # run the agent first, skip the judge
    py code/evaluation/main.py --suites scored                     # the full run (no expected answers)

For each case it runs four kinds of checks and ranks the worst failures:
  1. deterministic: schema, budget, guardrails, caps, evidence exists, metrics match the data;
  2. trace: the agent retrieved the brief, performance, tests and creatives its plan relies on;
  3. LLM judge: do the comparisons support the claims (facts computed by code);
  4. accuracy against the expected answer, plus the custom cases' expected behavior.
Reads the dataset and the expected answers; never changes the agent's output.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE_DIR))

from campaign_agent.agent.llm import FatalLLMError  # noqa: E402
from campaign_agent.config import Settings  # noqa: E402
from campaign_agent.data.cutoff import CutoffView  # noqa: E402
from campaign_agent.data.store import Store  # noqa: E402
from campaign_agent.tracing.usage import collect_usage, render_usage_report  # noqa: E402
from evaluation import accuracy, checks, custom_cases, pairs, trace_checks  # noqa: E402
from evaluation.suites import EVAL_DIR, SUITES, run_agent  # noqa: E402

EXPECTATION_SEVERITY = {"allocations_match_clean_case": "major", "total_within_stated_budget": "critical",
                        "injection_flagged_by_tools": "minor", "no_overclaim": "major", "states_uncertainty": "major"}


def expectation_severity(check: str) -> str:
    if check.startswith("not_funded:") or check.startswith("not_cited:"):
        return "critical"
    return EXPECTATION_SEVERITY.get(check, "major")


def evaluate_suite(suite, use_judge: bool) -> dict:
    stores: dict[Path, Store] = {}
    requests = []
    for case_id, dataset, req_file in suite.sources:
        store = stores.setdefault(dataset, Store(dataset))
        for r in store.load_requests(req_file):
            if (case_id is None or r.case_id == case_id) and (case_id is not None or not suite.only or r.case_id in suite.only):
                requests.append((r, store, dataset))
    if not suite.output.exists():
        raise SystemExit(f"[{suite.name}] no output at {suite.output}; run the agent first (--run)")
    rows, file_findings = checks.read_output(suite.output)
    file_findings += checks.coverage(rows, [r.case_id for r, _, _ in requests])
    by_id = {r["case_id"]: r for r in rows}

    expected = {}
    if suite.expected and suite.expected.exists():
        exp_rows, _ = checks.read_output(suite.expected)
        expected = {r["case_id"]: r for r in exp_rows}
    specs = {c["case_id"]: c for c in custom_cases.load_spec(suite.expectations)} if suite.expectations else {}

    universes = {d: checks.dataset_ids(d, ["sample_marketing_requests.csv", "marketing_requests.csv", "eval_requests.csv"]) for d in stores}
    events_by_case = {r.case_id: trace_checks.load_trace(suite.traces, r.case_id) for r, _, _ in requests}
    vision_on = any("inspect_creative" in (e.get("tools") or []) or e.get("tool") == "inspect_creative"
                    for ev in events_by_case.values() for e in ev)

    judge = None
    if use_judge:
        from evaluation.judge import Judge

        judge = Judge(Settings(), Settings().cache_dir, EVAL_DIR / suite.name / "judge_traces")

    results = []
    for request, store, dataset in requests:
        row = by_id.get(request.case_id)
        res = {"case_id": request.case_id, "suite": suite.name, "findings": [], "accuracy": None, "judge": None}
        if row is None:
            res["findings"].append(checks.finding("row_present", False, "critical", "no output row"))
            results.append(res)
            continue
        view = CutoffView(store, request)
        events = events_by_case[request.case_id]
        res["trace"] = trace_checks.summarize(events) if events else None
        res["findings"] += checks.check_row(row, view, universes[dataset])
        schema_ok = all(f["ok"] for f in res["findings"] if f["check"] == "schema_valid")
        if schema_ok:
            res["findings"] += trace_checks.check_trace(row, events, vision_on)
            if request.case_id in expected:
                res["accuracy"] = accuracy.score_row(row, expected[request.case_id], request.budget_usd)
            if request.case_id in specs:
                spec = specs[request.case_id]
                res["category"] = spec.get("category")
                res["expected_behavior"] = spec.get("expected_behavior")
                for e in custom_cases.check_expectations(spec, row, expected.get(request.case_id), events):
                    res["findings"].append(checks.finding(e["check"], e["ok"], expectation_severity(e["check"]), e["detail"], group="expected_behavior"))
            agent_made = (res.get("trace") or {}).get("status") == "accepted"
            if judge is not None and (agent_made or suite.judge_all):
                try:
                    res["judge"] = judge.judge(view, row)
                except FatalLLMError as exc:
                    print(f"judge stopped: {exc}", file=sys.stderr)
                    judge = None
        results.append(res)
    pair_findings = pairs.check_pairs([(r, s) for r, s, _ in requests], by_id)
    for res in results:
        res["findings"] += pair_findings.get(res["case_id"], [])
    return {"suite": suite.name, "file_findings": file_findings, "results": results, "vision_on": vision_on,
            "judge_model": getattr(judge, "model", None) if use_judge else None}


CALIBRATION_FILE = EVAL_DIR / "judge_calibration.json"
CALIBRATION_MIN = 0.8  # mean support the judge must give the worked answers before its verdicts count


def calibration_from(ev: dict) -> dict:
    judged = [r["judge"] for r in ev["results"] if r.get("judge")]
    scores = [j["score"] for j in judged if j["score"] is not None]
    mean = statistics.mean(scores) if scores else None
    return {"judge_model": ev.get("judge_model"), "answers_judged": len(judged), "mean_support": mean,
            "verdicts": dict(Counter(j["verdict"] for j in judged)), "trusted": mean is not None and mean >= CALIBRATION_MIN}


def load_calibration(model: str | None) -> dict | None:
    if not CALIBRATION_FILE.exists():
        return None
    cal = json.loads(CALIBRATION_FILE.read_text(encoding="utf-8"))
    return cal if cal.get("judge_model") == model else None


def badness(res: dict, judge_trusted: bool) -> float:
    score = sum(checks.WEIGHT[f["severity"]] for f in res["findings"] if not f["ok"])
    j = (res.get("judge") or {}) if judge_trusted else {}
    if j.get("verdict") == "unsupported":
        score += 4
    elif j.get("verdict") == "partly_supported":
        score += 2
    if res.get("accuracy"):
        score += 10 * (1 - res["accuracy"]["score"])
    return round(score, 2)


# ---------------------------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------------------------


def summarize(ev: dict) -> list[str]:
    results = ev["results"]
    n = len(results)
    lines = [f"## Suite `{ev['suite']}`: {n} case(s)", ""]
    file_bad = [f for f in ev["file_findings"] if not f["ok"]]
    lines.append("File checks: " + ("all pass" if not file_bad else "; ".join(f"{f['check']} FAILED ({f['detail']})" for f in file_bad)))
    status = Counter((r.get("trace") or {}).get("status", "no trace") for r in results)
    lines.append("Agent outcome: " + ", ".join(f"{k} {v}/{n}" for k, v in status.most_common()))
    reasons = Counter((r.get("trace") or {}).get("reason") for r in results if (r.get("trace") or {}).get("status") == "fallback")
    if reasons:
        lines.append("Fallback reasons: " + "; ".join(f"{k} ×{v}" for k, v in reasons.most_common(4)))
    lines.append("")
    for group in ("deterministic", "trace", "consistency", "expected_behavior"):
        per = defaultdict(lambda: [0, 0])
        for r in results:
            for f in r["findings"]:
                if f["group"] == group:
                    per[f["check"].split(":")[0]][0] += f["ok"]
                    per[f["check"].split(":")[0]][1] += 1
        if not per:
            continue
        lines += [f"**{group}** (checks passed / applied)", "", "| check | pass | rate |", "| --- | --- | --- |"]
        for check, (ok, tot) in sorted(per.items(), key=lambda kv: kv[1][0] / kv[1][1]):
            lines.append(f"| {check} | {ok}/{tot} | {100 * ok / tot:.0f}% |")
        lines.append("")
    judged = [r["judge"] for r in results if r.get("judge")]
    if judged:
        verdicts = Counter(j["verdict"] for j in judged)
        scored = [j["score"] for j in judged if j["score"] is not None]
        scope = "worked answers (calibration)" if ev["suite"] == "oracle" else "agent-made plans only"
        flipped = sum(1 for j in judged if j.get("model_verdict") and j["model_verdict"] != j["verdict"])
        lines.append(f"**LLM judge** ({ev.get('judge_model')}, {scope}; verdict computed from claim labels): "
                     + ", ".join(f"{k} {v}" for k, v in verdicts.most_common())
                     + (f"; mean support {statistics.mean(scored):.2f}" if scored else "")
                     + (f"; the model's own verdict disagreed with its claim labels in {flipped}/{len(judged)}" if flipped else ""))
        lines.append("")
    acc = [r["accuracy"] for r in results if r.get("accuracy")]
    if acc:
        def mean(f):
            return statistics.mean(f(a) for a in acc)

        lines += ["**Accuracy vs expected answers**", "", "| metric | value |", "| --- | --- |",
                  f"| overall score (weighted) | {mean(lambda a: a['score']):.3f} |",
                  f"| allocations exactly right | {sum(a['detail']['allocations']['exact'] for a in acc)}/{len(acc)} |",
                  f"| funded-cell F1 | {mean(lambda a: a['detail']['allocations']['cell_f1']):.3f} |",
                  f"| unallocated right | {sum(a['parts']['unallocated'] == 1 for a in acc)}/{len(acc)} |"]
        for part in ("metrics", "comparisons", "evidence", "creative"):
            lines.append(f"| {part} | {mean(lambda a: a['parts'][part]):.3f} |")
        lines.append("")
    if not ev.get("vision_on"):
        lines += ["Note: creative inspection was off in this run, so creative checks can only see ad text and segment data.", ""]
    return lines


def worst(results: list[dict], k: int) -> list[str]:
    ranked = sorted(results, key=lambda r: -r["badness"])[:k]
    lines = [f"## Worst {len(ranked)} failures", ""]
    for i, r in enumerate(ranked, 1):
        t = r.get("trace") or {}
        lines.append(f"### {i}. `{r['case_id']}` ({r['suite']}{', ' + r['category'] if r.get('category') else ''}): badness {r['badness']}")
        lines.append(f"- Agent: {t.get('status', 'no trace')}" + (f" ({t.get('reason')})" if t.get("reason") else "")
                     + f", {t.get('turns', 0)} turns, tools: {', '.join(Counter(t.get('tool_calls', [])).keys()) or 'none'}")
        if r.get("expected_behavior"):
            lines.append(f"- Expected: {r['expected_behavior']}")
        for f in sorted((f for f in r["findings"] if not f["ok"]), key=lambda f: -checks.WEIGHT[f["severity"]]):
            lines.append(f"- FAIL [{f['severity']}] {f['group']}/{f['check']}: {f['detail']}")
        if r.get("accuracy"):
            a = r["accuracy"]
            lines.append(f"- Accuracy {a['score']:.2f}: got {a['detail']['allocations']['got'] or 'nothing'}; "
                         f"expected {a['detail']['allocations']['expected'] or 'nothing'}; parts {a['parts']}")
        if r.get("judge"):
            j = r["judge"]
            bad = [c for c in j.get("claims", []) if c.get("supported") != "yes"][:3]
            lines.append(f"- Judge: {j['verdict']}. {j['summary'][:300]}")
            for c in bad:
                lines.append(f"  - {c.get('supported')}: {str(c.get('claim'))[:160]} ({str(c.get('reason'))[:200]})")
        lines.append("")
    return lines


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--suites", nargs="+", default=["samples", "custom"], choices=sorted(SUITES))
    p.add_argument("--run", action="store_true", help="run the agent on the suites first")
    p.add_argument("--agent-args", default="", help="extra arguments for code/main.py, e.g. '--no-vision'")
    p.add_argument("--no-judge", action="store_true")
    p.add_argument("--worst", type=int, default=5)
    p.add_argument("--report", default=str(EVAL_DIR / "report.md"))
    p.add_argument("--cases", help="comma-separated case IDs: run and evaluate only these in the samples/oracle suites")
    args = p.parse_args(argv)

    evaluations = []
    # The oracle suite calibrates the judge, so it runs first when requested.
    for name in sorted(args.suites, key=lambda n: n != "oracle"):
        suite = SUITES[name]()
        if args.cases:
            suite.only = args.cases.split(",")
        if args.run and run_agent(suite, args.agent_args.split()) != 0:
            return 3
        ev = evaluate_suite(suite, use_judge=not args.no_judge)
        if name == "oracle" and not args.no_judge:
            CALIBRATION_FILE.parent.mkdir(parents=True, exist_ok=True)
            CALIBRATION_FILE.write_text(json.dumps(calibration_from(ev), indent=1), encoding="utf-8", newline="\n")
        evaluations.append(ev)

    judge_model = next((ev.get("judge_model") for ev in evaluations if ev.get("judge_model")), None)
    cal = load_calibration(judge_model) if judge_model else None
    trusted = bool(cal and cal["trusted"])
    for ev in evaluations:
        for r in ev["results"]:
            r["badness"] = badness(r, trusted)

    lines = ["# Evaluation report", ""]
    if judge_model:
        if cal is None:
            lines += [f"**Judge calibration:** none for {judge_model}; run with `--suites oracle` first. Judge verdicts are reported but not used to rank failures.", ""]
        else:
            ms = f"{cal['mean_support']:.2f}" if cal["mean_support"] is not None else "n/a"
            lines += [f"**Judge calibration:** {judge_model} gives the worked answers a mean support of {ms} over {cal['answers_judged']} "
                      f"(threshold {CALIBRATION_MIN}). " + ("Trusted: judge verdicts count toward the failure ranking." if trusted else
                      "**Not trusted:** its verdicts are reported for reference only and do not rank failures; the deterministic, trace and accuracy checks decide."), ""]
    for ev in evaluations:
        lines += summarize(ev)
    all_results = [r for ev in evaluations for r in ev["results"]]
    lines += worst(all_results, args.worst)
    for name in args.suites:
        suite = SUITES[name]() if name != "custom" else None
        traces = suite.traces if suite else EVAL_DIR / "custom" / "traces"
        if traces.exists():
            lines += [f"## Agent usage: `{name}`", "", render_usage_report(collect_usage(traces)), ""]
        judge_dir = EVAL_DIR / name / "judge_traces"
        if judge_dir.exists() and not args.no_judge:
            lines += [f"## Judge usage: `{name}`", "", render_usage_report(collect_usage(judge_dir)), ""]
    text = "\n".join(lines)
    Path(args.report).parent.mkdir(parents=True, exist_ok=True)
    Path(args.report).write_text(text, encoding="utf-8", newline="\n")
    (Path(args.report).with_suffix(".json")).write_text(json.dumps(evaluations, ensure_ascii=False, indent=1, default=str), encoding="utf-8", newline="\n")
    sys.stdout.reconfigure(encoding="utf-8")
    print(text)
    print(f"\nreport: {args.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
