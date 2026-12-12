# Campaign allocation agent

This is a work in progress. It is an LLM agent with tools that decides which ads to fund, in which scopes, and how to split each request's budget. Code enforces the hard limits. The design is in [ARCHITECTURE.md](ARCHITECTURE.md), and the dataset findings are in [DATA_NOTES.md](DATA_NOTES.md).

## Setup

Run these from `code/`, on Windows:

```powershell
py -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt
```

Configuration comes only from environment variables. [env.example](env.example) lists them. Set the credential your provider needs in your shell (`ANTHROPIC_API_KEY`, or `OPENAI_API_KEY` for an OpenAI-compatible endpoint). Never put it in a file.

## Run

```powershell
.venv/Scripts/python main.py                       # all 500 scored requests -> ../output.csv
.venv/Scripts/python main.py --requests sample_marketing_requests.csv --output runs/sample_output.csv --trace-dir runs/sample_traces
.venv/Scripts/python main.py --cases case_01,case_12 --requests sample_marketing_requests.csv --output runs/try.csv
```

`--resume` reuses cases whose trace already has a final plan, and `--workers N` runs cases in parallel. Responses are cached in `.cache/`, so a rerun replays identical answers at no cost (`--no-cache` turns this off). Each case writes a JSONL trace to `traces/<case_id>.jsonl` with every model call, tool call, validation, repair and the final plan. The run ends by printing token usage and estimated cost.

### Model providers

| Provider | Settings |
| --- | --- |
| Claude (default) | `LLM_PROVIDER=anthropic`, `LLM_MODEL=claude-opus-5-5`; credentials from `ant auth login` or `ANTHROPIC_API_KEY` |
| OpenAI-compatible (OpenAI, xAI, a gateway) | `LLM_PROVIDER=openai_compatible`, `LLM_MODEL=<model>`, `LLM_BASE_URL=<endpoint>`, `OPENAI_API_KEY` |
| Local Ollama (free) | `LLM_PROVIDER=openai_compatible`, `LLM_MODEL=qwen3:4b-instruct`, `LLM_BASE_URL=http://localhost:11434/v1` |

Claude runs with adaptive thinking at `AGENT_EFFORT` (default `high`), prompt caching, and the server-side refusal fallback. Sampling parameters such as temperature aren't sent, because current Claude models reject them; reproducibility comes from the response cache.

## Tests

These make no model calls and take about 2 seconds:

```powershell
.venv/Scripts/python -m pytest -q tests
```

They check that the metric engine reproduces all 270 metric entries in `dataset/sample_output.csv`. They also check that the validator accepts all 37 worked answers and rejects guardrail breaches, cap and budget overruns, and unknown, foreign or post-cutoff sources, and that `output.csv` is written to the contract. A scripted model drives the real agent loop through accepted plans, repairs, fallbacks, cache replay, tool errors and injected text. The tests use `sample_output.csv` only as a regression oracle. The agent never reads it.

## Layout so far

| Path | Role |
| --- | --- |
| `campaign_agent/config.py` | Settings from environment variables |
| `campaign_agent/data/` | Read-only store, a case-scoped view filtered at the cutoff, and source-ID registry |
| `campaign_agent/domain/` | Metrics, spend caps and small-sample statistics, all computed in code |
| `campaign_agent/guard/` | Output schema, validator and deterministic fixer |
| `campaign_agent/output/` | CSV writer (exact header, UTF-8, LF, compact JSON) |
| `campaign_agent/tracing/`, `cache/` | Per-case JSONL traces, usage report, and response cache |
| `campaign_agent/agent/` | Model adapters (`llm.py`) and the agent loop (`loop.py`) |
| `campaign_agent/tools/` | `get_client_brief`, `query_performance`, `compare_variants` (arm metrics, lift, Fisher tests, Wilson intervals, design checks), `propose_test` (cost, budget fit, per-arm affordability and schedule from verified quotes), `inspect_creative` (labelled image and video frames sent to a vision model, cached by file hash), `submit_plan`, and the data envelope with the injection scanner |
| `campaign_agent/media/` | Frame extraction with OpenCV: images, crops, and video frames at a regular interval and at every engagement segment boundary |
| `campaign_agent/prompts/` | Versioned agent and vision prompts |
| `campaign_agent/guard/fallback.py` | Conservative code-computed plan, used only when the agent fails |

**Guards on every case.** Any unexpected error, a cut-off reply, or running past the turn, repair, token or time budget ends in the code-computed fallback plan, labelled as such in the rationale and the trace. Only setup errors (bad key, unknown model) stop the run. Tool inputs are checked against their schemas before a tool runs, results over 60,000 characters are refused with a request to narrow the query, and at most 8 data tool calls run per turn. The limits are in `env.example`.

Still to build: the evaluator, the adversarial suite and the full run (ARCHITECTURE.md §10, steps 9–11).

Videos are inspected as frames only; audio isn't analyzed, and the agent says so when it matters. `--no-vision` turns creative inspection off for text-only models.
