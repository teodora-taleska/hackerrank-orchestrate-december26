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

`--resume` reuses cases whose trace already has a final plan, and `--workers N` runs cases in parallel. Responses are cached in `.cache/`, so a rerun replays identical answers at no cost (`--no-cache` turns this off). Each case writes a JSONL trace to `traces/<case_id>.jsonl` with every model call, tool call, validation, repair and the final plan. The run ends by printing token usage and estimated cost; `--usage-report evaluation/usage_report.md` also writes it to a file.

For a deadline: the full run rewrites `output.csv` every 25 finished cases (`--checkpoint-every N`), with unfinished cases as labelled code-fallback plans, so a valid file exists even if the run is stopped. `--finalize` writes the output from the finished traces without calling a model. A stopped run continues with `--resume`.

Settings can also go in `code/.env` (copy `env.example`; gitignored and never packaged). A variable already set in the shell wins.

### Model providers

| Provider | Settings |
| --- | --- |
| Claude (default) | `LLM_PROVIDER=anthropic`, `LLM_MODEL=claude-opus-5-5`; credentials from `ant auth login` or `ANTHROPIC_API_KEY` |
| OpenAI-compatible (OpenAI, xAI, a gateway) | `LLM_PROVIDER=openai_compatible`, `LLM_MODEL=<model>`, `LLM_BASE_URL=<endpoint>`, `OPENAI_API_KEY` |
| Local Ollama (free) | `LLM_PROVIDER=openai_compatible`, `LLM_MODEL=qwen3:4b-instruct`, `LLM_BASE_URL=http://localhost:11434/v1`, and `CONTEXT_WINDOW_TOKENS=<the model's num_ctx>` so cases stop before Ollama silently drops messages |

Claude goes through the native Anthropic adapter rather than an OpenAI-compatible endpoint, so it keeps prompt caching, adaptive thinking and refusal fallbacks; everything above the adapter (loop, tools, guards, traces) is the same code path for every provider, and switching is a settings change. Claude runs with adaptive thinking at `AGENT_EFFORT` (default `high`), prompt caching, and the server-side refusal fallback. Sampling parameters such as temperature aren't sent, because current Claude models reject them; reproducibility comes from the response cache.

## Tests

These make no model calls and take about 2 seconds:

```powershell
.venv/Scripts/python -m pytest -q tests
```

They check that the metric engine reproduces all 270 metric entries in `dataset/sample_output.csv`. They also check that the validator accepts all 37 worked answers and rejects guardrail breaches, cap and budget overruns, and unknown, foreign or post-cutoff sources, and that `output.csv` is written to the contract. A scripted model drives the real agent loop through accepted plans, repairs, fallbacks, cache replay, tool errors and injected text. The tests use `sample_output.csv` only as a regression oracle. The agent never reads it.

## Evaluation

`evaluation/` reviews a whole agent run, case by case:

1. **Deterministic checks** on the CSV as written, recomputed from the dataset: header, UTF-8, LF and one row per case; schema; total within budget and the unallocated arithmetic; every allocation in an eligible scope of the case, on a client ad, with a confirmed primary metric and a confirmed guardrail that meets the limit, within the cell and shared scope caps; every cited ID existing in the dataset and visible to the case at the cutoff; reported metrics equal to the data; proposed-test budget arithmetic.
2. **Trace checks:** the agent's plan was accepted (not the code fallback), and it retrieved the brief, every funded cell, every cited source, every analyzed test (`compare_variants`), every priced test (`propose_test`) and every creative it proposes to change (`inspect_creative`).
3. **LLM judge:** do the comparisons support the claims? Code supplies the facts: every cell of the case with counts, pending dates, caps and limits, plus full test statistics. The judge labels each claim, and code computes the verdict from those labels (`evaluation/judge_prompt_v1.md`). `JUDGE_MODEL` picks the model; the default is `LLM_MODEL`.
   The judge is **calibrated on the worked answers** (`--suites oracle`), which should come out supported. Its verdicts only rank failures when it gives them a mean support of at least 0.8; otherwise the report marks it untrusted. The local qwen3 4B model scores 0.23, so it is untrusted.
4. **Accuracy** against the expected answers: exact allocations, funded-cell F1, unallocated, metrics, comparisons and test fields, evidence recall and creative targets, combined in a weighted score.

Suites: `samples` (the 37 worked samples), `oracle` (the worked answers themselves, scored to calibrate the evaluator and the judge), `custom` (adversarial cases in `evaluation/custom_cases.json`, each with its expected behavior, built from a sample with hostile text in the question or in a copy of the data) and `scored` (the full run, which has no expected answers).

```powershell
py code/evaluation/main.py --suites oracle samples custom --run --agent-args "--no-vision"
```

`--run` runs the agent first; without it, existing runs under `code/runs/eval/` are evaluated. The summary and the worst failures are printed and written to `code/runs/eval/report.md` (plus a `.json` with every finding). `--no-judge` skips the model calls.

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
| `evaluation/` | The evaluator: deterministic, trace, judge and accuracy checks, the custom adversarial cases and the suite runner |
| `campaign_agent/guard/fallback.py` | Conservative code-computed plan, used only when the agent fails |

**Guards on every case.** Any unexpected error, a cut-off reply, or running past the turn, repair, token or time budget ends in the code-computed fallback plan, labelled as such in the rationale and the trace. Only setup errors (bad key, unknown model) stop the run. Tool inputs are checked against their schemas before a tool runs, results over 60,000 characters are refused with a request to narrow the query, and at most 8 data tool calls run per turn. The limits are in `env.example`.

Still to build: the full adversarial suite and the full run (ARCHITECTURE.md §10, steps 10–11).

Videos are inspected as frames only; audio isn't analyzed, and the agent says so when it matters. `--no-vision` turns creative inspection off for text-only models.
