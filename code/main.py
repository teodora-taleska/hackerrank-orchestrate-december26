"""Entry point: run the agent on every request and write output.csv.

    py code/main.py                                  # all 500 scored requests -> output.csv
    py code/main.py --requests sample_marketing_requests.csv --output code/runs/sample_output.csv
    py code/main.py --cases case_01,case_12 --output code/runs/try.csv

Configuration comes from environment variables (see env.example).
"""

from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from campaign_agent.agent.llm import FatalLLMError, make_session_factory, make_vision_client  # noqa: E402
from campaign_agent.agent.loop import CaseResult, run_case  # noqa: E402
from campaign_agent.cache.disk_cache import DiskCache  # noqa: E402
from campaign_agent.config import load_settings  # noqa: E402
from campaign_agent.data.cutoff import CutoffView  # noqa: E402
from campaign_agent.data.store import Store  # noqa: E402
from campaign_agent.guard.fallback import fallback_plan  # noqa: E402
from campaign_agent.output.csv_writer import write_output  # noqa: E402
from campaign_agent.tracing.trace import CaseTrace, read_trace  # noqa: E402
from campaign_agent.tracing.usage import collect_usage, render_usage_report  # noqa: E402


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--requests", default="marketing_requests.csv", help="request file inside dataset/")
    p.add_argument("--cases", help="comma-separated case IDs to run")
    p.add_argument("--limit", type=int, help="run only the first N requests")
    p.add_argument("--output", help="CSV path (default: output.csv at the repo root, full scored run only)")
    p.add_argument("--trace-dir", help="trace directory (default: code/traces)")
    p.add_argument("--workers", type=int, help="parallel cases (default: MAX_WORKERS)")
    p.add_argument("--resume", action="store_true", help="reuse cases whose trace already has a final plan")
    p.add_argument("--no-cache", action="store_true", help="do not read or write the response cache")
    p.add_argument("--no-vision", action="store_true", help="disable inspect_creative (for text-only models)")
    p.add_argument("--finalize", action="store_true",
                   help="run no model: write the output from finished traces, with the code fallback (labelled) for unfinished cases")
    p.add_argument("--checkpoint-every", type=int, default=25,
                   help="rewrite the output every N finished cases, unfinished ones as labelled fallbacks (0 = only at the end)")
    p.add_argument("--usage-report", help="also write the usage report (markdown) to this path")
    return p.parse_args(argv)


def _resume(trace: CaseTrace) -> CaseResult | None:
    if not trace.has_final():
        return None
    final = [e for e in read_trace(trace.path) if e["event"] == "final"][-1]
    return CaseResult(trace.case_id, final["plan"], final["status"], final.get("reason", ""))


def main(argv=None) -> int:
    args = parse_args(argv)
    settings = load_settings()
    if args.trace_dir:
        settings = replace(settings, trace_dir=Path(args.trace_dir))
    if args.workers:
        settings = replace(settings, max_workers=args.workers)

    store = Store(settings.dataset_dir)
    requests = store.load_requests(args.requests)
    full_scored_run = args.requests == "marketing_requests.csv" and not args.cases and not args.limit
    if args.cases:
        wanted = [c.strip() for c in args.cases.split(",") if c.strip()]
        unknown = sorted(set(wanted) - {r.case_id for r in requests})
        if unknown:
            print(f"unknown case IDs: {unknown}", file=sys.stderr)
            return 2
        requests = [r for r in requests if r.case_id in wanted]
    if args.limit:
        requests = requests[: args.limit]
    output = Path(args.output) if args.output else (settings.output_path if full_scored_run else None)
    if output is None:
        print("a partial run needs --output (output.csv is only written by the full scored run)", file=sys.stderr)
        return 2

    def finalized_plans(done: dict[str, CaseResult]) -> list[dict]:
        """Finished cases keep their plan; any other case gets the code fallback, labelled as such,
        so a valid output exists even if the run is stopped before the deadline."""
        plans = []
        for r in requests:
            res = done.get(r.case_id) or _resume(CaseTrace(settings.trace_dir, r.case_id))
            plans.append(res.plan if res else fallback_plan(CutoffView(store, r), "case not run before the output was written"))
        return plans

    if args.finalize:
        plans = finalized_plans({})
        write_output(plans, output, expected_case_ids=[r.case_id for r in requests])
        unfinished = sum(1 for r in requests if not CaseTrace(settings.trace_dir, r.case_id).has_final())
        print(f"wrote {output} ({len(plans)} rows) from traces; {unfinished} unfinished case(s) as fallback plans")
        return 0

    cache = None if args.no_cache else DiskCache(settings.cache_dir, "llm")
    try:
        factory = make_session_factory(settings, cache)
        vision = None if args.no_vision else make_vision_client(settings, cache)
    except FatalLLMError as exc:
        print(f"LLM setup failed: {exc}", file=sys.stderr)
        return 3

    def work(request) -> CaseResult:
        trace = CaseTrace(settings.trace_dir, request.case_id)
        if args.resume:
            done = _resume(trace)
            if done:
                return done
        trace.start_fresh()
        return run_case(request, store, settings, factory, trace, vision)

    started = time.time()
    results: dict[str, CaseResult] = {}
    print(f"running {len(requests)} case(s) with {settings.llm_provider}/{settings.llm_model}, {settings.max_workers} worker(s)")
    with ThreadPoolExecutor(max_workers=max(1, settings.max_workers)) as pool:
        futures = {pool.submit(work, r): r.case_id for r in requests}
        try:
            for fut in as_completed(futures):
                res = fut.result()
                results[res.case_id] = res
                print(f"  {res.case_id}: {res.status}{' (' + res.reason + ')' if res.reason else ''}  [{len(results)}/{len(requests)}, {time.time() - started:.0f}s]", flush=True)
                if args.checkpoint_every and len(results) % args.checkpoint_every == 0 and len(results) < len(requests):
                    write_output(finalized_plans(results), output, expected_case_ids=[r.case_id for r in requests])
        except FatalLLMError as exc:
            for f in futures:
                f.cancel()
            print(f"stopping: {exc}", file=sys.stderr)
            return 3

    plans = [results[r.case_id].plan for r in requests]
    write_output(plans, output, expected_case_ids=[r.case_id for r in requests])
    accepted = sum(r.status == "accepted" for r in results.values())
    print(f"wrote {output} ({len(plans)} rows): {accepted} accepted, {len(plans) - accepted} fallback, {time.time() - started:.0f}s")
    report = render_usage_report(collect_usage(settings.trace_dir))
    print(report)
    if args.usage_report:
        Path(args.usage_report).write_text(report + "\n", encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
