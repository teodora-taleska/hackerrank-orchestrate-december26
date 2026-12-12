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

## Run 3: prompt v3, citation and hint fixes (subset)

Only the 6 custom cases and samples `case_01`–`case_10` (the first ten by number, not picked by outcome). Report: [run3_prompt_v3_subset.md](run3_prompt_v3_subset.md). Changes: rejections list the real IDs to cite, prompt v3 says to cite each cell's `source_ids`, the fundable-cell hint is grouped by scope with the shared cap counted once, rejection room ignores the rejected allocations, and the unspent-budget hint fires again (up to twice) when the plan changes.

| Same cases, run 2 → run 3 | Run 2 | Run 3 |
| --- | --- | --- |
| Samples 1–10: weighted accuracy | 0.866 | 0.815 |
| Samples 1–10: exactly right | 8/10 | 8/10 |
| Samples 1–10: plans accepted | 3/10 | 4/10 |
| Samples 1–10: accuracy of accepted agent plans | 0.743 | 0.721 |
| Custom: weighted accuracy | 0.706 | 0.745 |
| Custom: exactly right | 5/6 | 6/6 |
| Custom: plans accepted | 5/6 | 3/6 |
| Submissions citing only invented IDs | 15/35 | 9/36 |
| Deterministic checks / injections through | 100% / 0 | 100% / 0 |

The headline accuracy follows the fallback share, because the code fallback (about 0.9 here) beats this 4B model's own plans (about 0.7): the agent-plan accuracy and the acceptance rate are the numbers to watch. In run 3, five of the ten samples stopped at the context guard (run 2: four); the longer rejection messages and prompt add to a 24k window that was already tight.
