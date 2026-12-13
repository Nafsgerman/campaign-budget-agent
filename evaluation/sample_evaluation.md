# Evaluation report

- Output: `sample_run.csv`, rows 37 / requests 37, header exact: True
- Verdicts: PASS 36, WARN 0, FAIL 1
- LLM judge: off

- Worked-plan allocation exact match: 36/37

## Method

Each case is re-derived from the raw SQLite tables, independent of the agent's code:
- **Evidence**: trace shows the brief and case scopes were retrieved; every cited source exists and was published by `as_of`; funded scopes are cited.
- **Reasoning**: every confirmed CPA and secondary rate in `decision_metrics_json` is recomputed from delivery spend and the latest outcome/secondary snapshot at cutoff; `meets_limit` flags re-checked; analyzed comparisons must exist and be complete by cutoff; proposed tests need arms/varied/held_fixed/decision_rule and a consistent `fits_budget`.
- **Decision**: budget reconciles; each funded option is in an eligible scope of this case, has a confirmed primary result and a confirmed secondary that passes the limit; scope caps and ad limits are respected.
- **Judge** (optional): an LLM checks that the rationale and creative/comparison claims follow from the option table.

## Most common issues

- decision: allocation differs from worked plan — 1

## Per-case verdicts

| case_id | verdict | evidence | reasoning | decision | judge |
|---|---|---|---|---|---|
| case_01 | PASS | ok | ok | ok |  |
| case_02 | PASS | ok | ok | ok |  |
| case_03 | PASS | ok | ok | ok |  |
| case_04 | FAIL | ok | ok | allocation differs from worked plan |  |
| case_05 | PASS | ok | ok | ok |  |
| case_06 | PASS | ok | ok | ok |  |
| case_07 | PASS | ok | ok | ok |  |
| case_08 | PASS | ok | ok | ok |  |
| case_09 | PASS | ok | ok | ok |  |
| case_10 | PASS | ok | ok | ok |  |
| case_11 | PASS | ok | ok | ok |  |
| case_12 | PASS | ok | ok | ok |  |
| case_13 | PASS | ok | ok | ok |  |
| case_14 | PASS | ok | ok | ok |  |
| case_15 | PASS | ok | ok | ok |  |
| case_16 | PASS | ok | ok | ok |  |
| case_17 | PASS | ok | ok | ok |  |
| case_18 | PASS | ok | ok | ok |  |
| case_19 | PASS | ok | ok | ok |  |
| case_20 | PASS | ok | ok | ok |  |
| case_21 | PASS | ok | ok | ok |  |
| case_22 | PASS | ok | ok | ok |  |
| case_23 | PASS | ok | ok | ok |  |
| case_24 | PASS | ok | ok | ok |  |
| case_25 | PASS | ok | ok | ok |  |
| case_26 | PASS | ok | ok | ok |  |
| case_27 | PASS | ok | ok | ok |  |
| case_28 | PASS | ok | ok | ok |  |
| case_29 | PASS | ok | ok | ok |  |
| case_30 | PASS | ok | ok | ok |  |
| case_31 | PASS | ok | ok | ok |  |
| case_32 | PASS | ok | ok | ok |  |
| case_33 | PASS | ok | ok | ok |  |
| case_34 | PASS | ok | ok | ok |  |
| case_35 | PASS | ok | ok | ok |  |
| case_636 | PASS | ok | ok | ok |  |
| case_637 | PASS | ok | ok | ok |  |
