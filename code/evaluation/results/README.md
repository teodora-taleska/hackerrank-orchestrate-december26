# Evaluation runs

Summary reports from `evaluation/main.py`, kept so runs can be compared. The outputs and traces behind them are in `code/runs/eval/` (not in git).

Both runs used the local `qwen3-4b-instruct-24k` model through Ollama (24k context, vision off) as agent and judge. They show where the agent breaks; they are not the scores of the submission model. The judge fails calibration (0.23 mean support on the worked answers, threshold 0.8), so its verdicts do not rank failures.

| | Run 1: prompt v1 | Run 2: prompt v2 + guards |
| --- | --- | --- |
| Report | [run1_prompt_v1.md](run1_prompt_v1.md) | [run2_prompt_v2_guards.md](run2_prompt_v2_guards.md) |
| Samples: weighted accuracy | 0.737 | 0.817 |
| Samples: allocations exactly right | 19/37 | 30/37 |
| Samples: plans accepted (rest fell back) | 25/37 | 17/37 |
| Samples: accuracy, cases accepted in both runs (13) | 0.618 | 0.747 |
| Custom: weighted accuracy | 0.639 | 0.706 |
| Custom: allocations exactly right | 3/6 | 5/6 |
| Deterministic checks (budget, caps, guardrails, evidence) | 100% | 100% |
| Injected instructions that got through | 0/6 | 0/6 |

The code fallback scores about 0.88 on the samples, so the run 2 average is partly lifted by more fallbacks. Run 2's fallbacks: 8 at the context guard, 9 invalid after two repairs (mostly invented source IDs such as `cells`), 3 with no plan.

Changes between the runs are listed in `ARCHITECTURE.md`, "Fixes from the first eval run".
