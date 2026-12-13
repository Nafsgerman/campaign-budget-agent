# Campaign Budget Agent — HackerRank Orchestrate Dec-26

Recommends which ads to fund, where, and how much, for each marketing request, with
metrics, creative recommendations, A/B findings or proposed tests, citations and a rationale.

## Architecture

```
request ─► tools.py (retrieval, as_of-filtered)  ─► evidence.py (pack + (ad,scope) metric table)
        ─► LLM #1 policy extraction (Haiku)       ─► solver.py (deterministic allocation)
        ─► LLM #2 analyst writer (Sonnet, sees ad images / video frames)
        ─► planner.assemble (schema, ID whitelist, fits_budget recomputed) ─► output.csv + traces/<case>.json
evaluation/main.py ─► independent re-derivation from SQLite + optional LLM judge ─► evaluation.md
```

- **Tools** (`agent/tools.py`): brief lookup, case scopes, deliveries, outcome / secondary snapshots,
  ad limits, A/B arms, video segments, ad catalog, media. Everything is filtered to `reported_on <= as_of`;
  snapshots published later are logged in the trace and never used.
- **Metrics** (`agent/evidence.py`): per (ad, scope) spend, latest qualifying-outcome snapshot for the request's
  `success_event`, pooled secondary numerator/denominator, status (`confirmed`/`pending`/`unavailable`), `meets_limit`.
- **Policy (LLM)**: reads the free-text question and brief and extracts constraints the solver enforces:
  minimum confirmed outcomes, per-ad contribution terms (net value), excluded ads, test prices, result date, what is being asked.
  Output is validated against known IDs; with no API key a small heuristic fallback is used.
- **Solver**: only eligible scopes with cap > 0; only options whose primary is confirmed and whose secondary is
  confirmed and within the limit. Ranks by outcomes per dollar (cost / count objectives) or net value per dollar
  (net_value), then fills scope caps and ad-specific limits (`max_spend_usd`, `remaining_capacity × CPA`),
  allowing a second ad in a scope when the first is ad-capped. Leftover stays unallocated.
- **Writer (LLM, multimodal)**: given the fixed allocation, the full option table (with block reasons), precomputed A/B
  arm results, video segment CTA-per-100-starts, ad copy and images / extracted video frames, it writes the
  comparison findings, creative recommendations with timestamps or copy lines, proposed tests (arms, varied,
  held_fixed, decision rule, cost) and the rationale. It cannot change the allocation.
- **Guards**: cited IDs must exist in the case pack; `available_for_test_usd` and `fits_budget` are recomputed from the
  rollout's unallocated budget; numbers in `decision_metrics_json` and A/B `arm_results` are code-computed, not LLM text.

### How comparisons are used
Completed A/B arms (from `ab_tests.sqlite`, complete by `as_of`) are pooled per arm across their deliveries; the code
computes spend, outcomes, CPA and secondary rate per arm. The LLM explains what changed, whether the test isolates a
single element, and whether it changes the recommendation. Proposed tests are a plan for later and never move today's budget.

## Setup & run

Python 3.10+, stdlib only (optional `ffmpeg` on PATH for video frames).

```bash
cp code/.env.example code/.env        # add ANTHROPIC_API_KEY
python3 code/main.py --input dataset/sample_marketing_requests.csv --output code/evaluation/sample_run.csv
python3 code/evaluation/main.py --sample          # compare with worked plans -> evaluation/sample_evaluation.md
python3 code/main.py                              # scored run -> output.csv, traces/, evaluation/usage_report.md
EVAL_LLM=1 python3 code/evaluation/main.py        # verdict per case -> evaluation/evaluation.md
```

Env: `POLICY_MODEL` (default `claude-haiku-4-5`), `PLAN_MODEL` (default `claude-sonnet-4-5`), `JUDGE_MODEL`,
`WORKERS` (default 8), `NO_LLM=1` for the deterministic fallback, `VIDEO_FRAMES=0` to skip frame extraction.

## Reproducibility
Temperature 0 and a prompt-hash disk cache (`code/.cache/llm`) make reruns identical; first runs can still vary
slightly with the model version. Allocations are deterministic given the extracted policy. Traces for every scored
case are in `code/traces/`.
