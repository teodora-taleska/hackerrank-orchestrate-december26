from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

CODE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE_DIR))

from campaign_agent.data.store import Store  # noqa: E402

DATASET = CODE_DIR.parent / "dataset"


@pytest.fixture(scope="session")
def store() -> Store:
    return Store(DATASET)


@pytest.fixture(scope="session")
def sample_requests(store):
    return {r.case_id: r for r in store.load_requests("sample_marketing_requests.csv")}


@pytest.fixture(scope="session")
def sample_answers():
    """Worked answers, with every _json cell parsed. Used only as a regression oracle in tests."""
    with (DATASET / "sample_output.csv").open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    for row in rows:
        for key in list(row):
            if key.endswith("_json"):
                row[key] = json.loads(row[key])
    return {r["case_id"]: r for r in rows}
