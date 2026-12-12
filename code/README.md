# Campaign allocation agent

This is a work in progress. It is an LLM agent with tools that decides which ads to fund, in which scopes, and how to split each request's budget. Code enforces the hard limits. The design is in [ARCHITECTURE.md](ARCHITECTURE.md), and the dataset findings are in [DATA_NOTES.md](DATA_NOTES.md).

## Setup

Run these from `code/`, on Windows:

```powershell
py -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt
```

Configuration comes only from environment variables. [env.example](env.example) lists them. Set the credential your provider needs in your shell (`ANTHROPIC_API_KEY`, or `OPENAI_API_KEY` for an OpenAI-compatible endpoint). Never put it in a file.

## Tests

These make no model calls and take about 2 seconds:

```powershell
.venv/Scripts/python -m pytest -q tests
```

They check that the metric engine reproduces all 270 metric entries in `dataset/sample_output.csv`. They also check that the validator accepts all 37 worked answers and rejects guardrail breaches, cap and budget overruns, and unknown, foreign or post-cutoff sources, and that `output.csv` is written to the contract. The tests use `sample_output.csv` only as a regression oracle. The agent never reads it.

## Layout so far

| Path | Role |
| --- | --- |
| `campaign_agent/config.py` | Settings from environment variables |
| `campaign_agent/data/` | Read-only store, a case-scoped view filtered at the cutoff, and source-ID registry |
| `campaign_agent/domain/` | Metrics, spend caps and small-sample statistics, all computed in code |
| `campaign_agent/guard/` | Output schema, validator and deterministic fixer |
| `campaign_agent/output/` | CSV writer (exact header, UTF-8, LF, compact JSON) |
| `campaign_agent/tracing/`, `cache/` | Per-case JSONL traces, usage report, and response cache |

Still to build: the agent loop and tools, creative inspection, the repair loop and fallback, the evaluator, and the full run (ARCHITECTURE.md §10, steps 5–11).
