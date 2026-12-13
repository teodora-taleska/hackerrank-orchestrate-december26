"""Run operations for the deadline: .env settings, output that exists even if the run is stopped."""

from __future__ import annotations

import csv
import os

import main as entry
from campaign_agent.config import load_env_file


def test_env_file_fills_unset_variables_only(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("# comment\nLLM_MODEL=from-file\nexport LLM_BASE_URL='http://x/v1'\nEMPTY=\n", encoding="utf-8")
    monkeypatch.setenv("LLM_MODEL", "from-shell")
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    loaded = load_env_file([env])
    assert os.environ["LLM_MODEL"] == "from-shell" and os.environ["LLM_BASE_URL"] == "http://x/v1"
    assert loaded == ["LLM_BASE_URL"]


def test_finalize_writes_every_row_without_a_model(tmp_path):
    out = tmp_path / "out.csv"
    rc = entry.main(["--requests", "sample_marketing_requests.csv", "--output", str(out),
                     "--trace-dir", str(tmp_path / "traces"), "--finalize"])
    assert rc == 0
    rows = list(csv.DictReader(out.open(encoding="utf-8", newline="")))
    assert len(rows) == 37 and all("case not run before the output was written" in r["rationale"] for r in rows)
