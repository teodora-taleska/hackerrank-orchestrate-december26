"""Eval suites: where each suite's data, requests, agent output, traces and expected answers live,
and how to run the agent on it (through code/main.py, exactly as a real run)."""

from __future__ import annotations

import csv
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = CODE_DIR.parent
DATASET = REPO_ROOT / "dataset"
EVAL_DIR = CODE_DIR / "runs" / "eval"


@dataclass
class Suite:
    name: str
    output: Path
    traces: Path
    expected: Path | None  # worked answers; None for the scored run
    # (case_id or None for all, dataset dir, requests file inside it)
    sources: list[tuple[str | None, Path, str]] = field(default_factory=list)
    expectations: Path | None = None  # custom_cases.json for the custom suite
    only: list[str] | None = None  # evaluate and run just these case IDs (a subset check)
    judge_all: bool = False  # judge rows without an agent trace (calibration on worked answers)


def samples_suite() -> Suite:
    d = EVAL_DIR / "samples"
    return Suite("samples", d / "output.csv", d / "traces", DATASET / "sample_output.csv",
                 [(None, DATASET, "sample_marketing_requests.csv")])


def custom_suite() -> Suite:
    from .custom_cases import SPEC_PATH, build

    d = EVAL_DIR / "custom"
    built = build(DATASET, d)
    return Suite("custom", d / "output.csv", d / "traces", built["expected"],
                 [(cid, path, built["requests_file"]) for cid, path in built["datasets"].items()], SPEC_PATH)


def oracle_suite() -> Suite:
    """The worked answers themselves, scored as if they were output. Calibrates the evaluator:
    every check should pass, and the judge should find their claims supported. What the judge
    flags here is its false-alarm rate."""
    d = EVAL_DIR / "oracle"
    return Suite("oracle", DATASET / "sample_output.csv", d / "traces", DATASET / "sample_output.csv",
                 [(None, DATASET, "sample_marketing_requests.csv")], judge_all=True)


def scored_suite() -> Suite:
    return Suite("scored", REPO_ROOT / "output.csv", CODE_DIR / "traces", None, [(None, DATASET, "marketing_requests.csv")])


SUITES = {"samples": samples_suite, "custom": custom_suite, "oracle": oracle_suite, "scored": scored_suite}


def run_agent(suite: Suite, extra_args: list[str], resume: bool = True) -> int:
    """Runs code/main.py once per source. Custom cases each have their own dataset copy, so their
    one-row outputs are merged into the suite's output file afterwards. With resume, finished cases
    are kept (main.py --resume replays a case whose trace has a final plan)."""
    if suite.name in ("scored", "oracle"):
        raise SystemExit(f"the {suite.name} suite is not run through this helper")
    parts: list[Path] = []
    for case_id, dataset, requests in suite.sources:
        out = suite.output if case_id is None else suite.output.parent / "parts" / f"{case_id}.csv"
        if resume and case_id is not None and out.exists():
            print(f"[{suite.name}] {case_id}: already done", flush=True)
            parts.append(out)
            continue
        cmd = [sys.executable, str(CODE_DIR / "main.py"), "--requests", requests, "--output", str(out),
               "--trace-dir", str(suite.traces), *(["--resume"] if resume else []),
               *(["--cases", ",".join(suite.only)] if suite.only and case_id is None else []), *extra_args]
        env = dict(os.environ, CAMPAIGN_DATASET_DIR=str(dataset))
        print(f"[{suite.name}] {case_id or 'all cases'}: {' '.join(cmd[1:])}", flush=True)
        rc = subprocess.call(cmd, env=env, cwd=str(REPO_ROOT))
        if rc != 0:
            return rc
        parts.append(out)
    if any(c is not None for c, _, _ in suite.sources):
        rows, header = [], None
        for p in parts:
            with p.open(encoding="utf-8", newline="") as fh:
                r = csv.DictReader(fh)
                header = r.fieldnames
                rows += list(r)
        with suite.output.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=header, lineterminator="\n")
            w.writeheader()
            w.writerows(rows)
    return 0
