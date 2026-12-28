# Root Cause Analysis

RCA is an optional, deterministic diagnostic layer for failed MEA executions. It is off by default and does not replace the Manager, Executor, Auditor, task memory, or Replanner. It does not execute recommendations.

## Architecture

- `agents/rca/failure_classifier.py` classifies only observed, non-interrupted failures.
- `pattern_detector.py` normalizes messages and matches exact normalized errors.
- `engine.py` collects bounded execution/audit/history evidence, writes a report, and offers an advisory to the existing Replanner through its rejection reason.
- `recovery_recommender.py` maps categories to low-risk, human-readable next steps.
- `storage.py` maintains RCA diagnostics and observed follow-up outcomes in a separate SQLite database.
- `models.py` defines report, event, and recommendation data structures.

The existing JSON task-state format is unchanged. RCA diagnostics are saved only in the RCA SQLite database. A later verified attempt on the same step, including an alternative step created by the existing Replanner, records that the step resolved; a later rejected attempt records an unresolved outcome. A successful outcome does not prove the original probable cause was correct.

## Classifications

Repeated exact normalized errors and repeated task-local category sequences are included in each report.

The rule-based classifier recognizes dependency, environment, logical, resource, context/memory, execution, configuration, data, verification, external-service, and unknown failures. It does not diagnose paused, cancelled, or interrupted runs. Confidence is a heuristic tied to explicit evidence and exact repeats, not a statistically calibrated probability. Unknown causes stay undetermined.

## Recommendations and safety

The highest-ranked advisory is placed in the rejection reason available to retries and the existing Replanner. RCA does not infer that the advice was followed or that a later success supports the diagnosis. A caller may explicitly supply a selected strategy ID and confirm it was followed; only an explicitly followed strategy that fails is suppressed for the same normalized error.

Recommendations include the failure, probable cause, evidence, a suggested next step, expected outcome, risk, and heuristic confidence. Recommendations are advisory only. The existing Replanner can receive the recommendation in the recorded rejection reason when MEA has replanning enabled. No files, dependencies, services, or environments are changed automatically. SQLite records later audit outcomes; it does not claim that a recommendation was followed unless a caller explicitly provides that information.

## Enable or disable

RCA defaults to disabled (`RCA_ENABLED = False`). To enable it for a CLI MEA run:

```powershell
python solve.py "Plan a product launch" --only mea --rca
```

By default, history is stored at `data/rca/rca_history.db`. An alternate path can be set with `--rca-db <path>`. The dashboard exposes an unchecked-by-default RCA checkbox for MEA runs. Disable it by omitting `--rca` or unchecking that box. Direct `MEAAgent` callers opt in by passing an `RCAEngine` instance.

## Tests and evaluation

Run focused tests with:

```powershell
python -m unittest discover -s tests -p test_rca.py
```

Existing benchmarks are not modified. No comparative performance or model-accuracy claim is made by this deterministic implementation. Benchmark it against controlled failures with known causes and report simulated/mock outcomes separately from real model runs.

## Limitations

Exact normalized matching does not detect semantically similar messages. Diagnosis is rule-based and may only identify a probable category. The engine does not inspect arbitrary filesystem contents, launch an optional LLM, or execute recovery actions. Recovery success is based on the subsequent independent Auditor result for the step (or its recorded replan replacement), and is attributed to a recommendation only with explicit caller markers.
Recovery attribution is explicit: an executor result may include
`rca_selected_strategy_id` (matching a recommendation's `strategy_id`) and
`rca_strategy_followed: true`. RCA records a strategy as followed only when both
markers are present and the ID was recommended for that diagnostic. An audited
success without these markers resolves the diagnostic but is not attributed to
a recovery strategy. The dashboard enables MEA replanning together with RCA for
MEA-containing runs.
