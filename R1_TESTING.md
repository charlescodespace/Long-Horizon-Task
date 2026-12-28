# R1 Testing and Debugging Report — E1 Learning-Based Recovery

## 1. Repository inspection findings

E1 is integrated into the existing MEA execution loop. The Manager selects a
ready step; the Executor runs it; the Auditor verifies its output; and the
MemoryManager persists task state. With recovery memory enabled, MEA classifies
unverified attempts, looks up a compatible verified experience, provides its
instructions to the Executor, and records the recovery outcome after the
Auditor's decision. The Replanner remains responsible for replacing exhausted
steps. Failure context is carried to replacement steps so it can still be
matched and learned.

Recovery experiences are stored separately from task state in a JSON file.
Only a verified, complete, clean Auditor result can be learned. Matching first
requires compatible failure and strategy categories, then ranks candidates
using weighted similarity; the configured default threshold is `0.42`.
Unsuccessful reuse is recorded and the same experience is excluded from a
repeated attempt for that failure.

The test fixtures use temporary directories and controlled exceptions; they do
not overwrite project or user memory. T1 reads a real temporary CSV, and T2
reads a minimal temporary XLSX archive using Python's standard library. The
test Executor is deterministic and injected into the real MEA/Replanner/
Auditor flow; these tests do not claim to validate an external LLM's ability
to interpret the recovery guidance.

No separate E1 benchmark script was identified. The E1-specific tests below
include both RecoveryMemory unit coverage and MEA integration scenarios.

## 2. Test cases and actual outputs

| Test ID | Feature / Requirement | Input | Expected Output | Actual Output | Pass / Fail |
|---|---|---|---|---|---|
| T1 | Learn a verified recovery after file-access failure | “Create a Python application that reads student details from a CSV file and calculates average marks. The required file is student.csv.” Injected `FileNotFoundError`; CSV fixture at `inputs/student.csv` contains marks 60 and 90. | Recovery is replanned, the file is found, the mean is calculated, Auditor verifies cleanly, and the strategy is persisted. | `completed=True`; `replans=1`; `rounds=5`; `final_verified=True`. Verified replacement output: `FACT-3: K3-28f3 Located inputs/student.csv ... Average marks: 75.` Recovery event: `failure_category=file_access`, `source=standard`, `audit_status=complete`, `integrity=clean`; one experience persisted. | PASS |
| T2 | Retrieve and reuse T1's strategy for a different file/task | “Create a Python application that reads employee details from an Excel file and calculates salaries. The required file is employee.xlsx.” Injected `FileNotFoundError`; XLSX fixture at `uploads/employee.xlsx` contains 40000 and 60000. T1 is executed first in the same recovery-memory store. | Retrieve the prior compatible strategy, report its computed similarity, adapt to the current file, pass audit, and update reuse statistics. | `completed=True`; `replans=0`; `rounds=3`; learned event `source=learned`, similarity `0.867` (threshold `0.42`), `verified=True`, `audit_status=complete`, `integrity=clean`. Output: `FACT-1: K1-8592 Located uploads/employee.xlsx ... Average salary: 50000.` Persistent summary: `strategy_uses=1`, `successful_reuses=1`, `unsuccessful_reuses=0`. | PASS |
| T3 | Reject an unrelated database failure and fall back to replanning | “Create a Python application that connects to a database and retrieves employee records.” Seed a verified file-access experience; inject `ConnectionRefusedError: database server unavailable`. | Do not reuse the file strategy; classify and record the connection failure; use existing replanning. | `completed=False`; `replans=2`; `rounds=9`; stopped at `round_budget` because the controlled database failure remained unresolved. Events were classified `connection_refused` and `source=standard`; no learned event occurred and the seeded file experience remained the only experience. | PASS |
| T4 | Persistence across a fresh RecoveryMemory instance | Learn a verified experience with category `acceptance_rejection`, description `missing the required fact and code`, and context `Plan a community event`; reload from the same temporary JSON path. | The saved experience remains available with its identity and initial reuse count. | Fresh instance loaded exactly one experience with the same ID; `use_count=0`; verification evidence was present. | PASS |
| T5 | Failed learned reuse, retry limit, and fallback | Seed the same verified `Plan a community event` experience; run the task with `FirstAttemptFails(fail_every_attempt=True)`. | Record unsuccessful reuse, never mark it successful, stop after the attempt limit, and preserve the existing replanning path. | Non-replanning run: `completed=False`, exactly 3 executions of `step-1`, one learned event with `verified=False`, `unsuccessful_reuses=1`, and a standard fallback event. Companion integration test with replanning enabled completed through one Replanner replacement; unsuccessful reuse remained recorded as 1. | PASS |
| T6 | Similarity ranking and incompatibility rejection | Seed weak experience (`the required output is incomplete`; `Prepare an unrelated report`) and stronger experience (`missing the required fact and code`; `Plan a community event`). Query the stronger failure, timeout `server did not respond` / `Summarize a novel`, same-category network failure `network connection returned an unexpected response` / `Summarize a novel`, and a stored strategy with a mismatched strategy category. | Select the best compatible candidate; reject unrelated or incompatible candidates. | The stronger experience ID was selected; unrelated candidates returned `None`; incompatible category/strategy entries were excluded. The related match met the configured `0.42` threshold. | PASS |
| T7 | Verification integrity gate | Attempt to save category `acceptance_rejection`, description `missing the required fact and code`, context `Plan a community event` with `verified=False`, `status=incomplete`, and `integrity=clean`. | Reject the attempted learning and leave successful memory unchanged. | `RecoveryMemory.learn` raised `ValueError`; the experience list remained empty. | PASS |

T1–T3 are deterministic integration tests, not live model runs. T3 is a
successful negative-path test: it confirms unsuitable memory was not reused
and replanning was attempted, not that an unavailable database was recovered.

## 3. Test summary

| Scope | Tests executed | Passed | Failed | Skipped | Execution time | Coverage |
|---|---:|---:|---:|---:|---:|---|
| E1 focused (`test_recovery_memory.py`) | 15 | 15 | 0 | 0 | 2.612 s | Not measured |
| Complete project (`python -m unittest discover -s tests`) | 166 | 166 | 0 | 0 | 41.373 s | Not measured |

The complete suite was run with the project's Python 3.13.1 virtual
environment. Pylance reported no errors in the changed E1 source and focused
test files. No coverage command was run.

## 4. Bugs identified and fixes applied

| Bug | Root Cause | Fix | Evidence |
|---|---|---|---|
| File-access and connection-refusal exceptions were not distinguished as reusable failure categories. | Recovery classification did not use the exception type/message as category evidence. | Added explicit classification for `FileNotFoundError` and `ConnectionRefusedError`, with category-specific recovery instructions. | T1 events classified as `file_access`; T3 events classified as `connection_refused`, with no file strategy reuse. |
| A failure could lose its recovery context when the Replanner replaced the exhausted step. | Replacement steps had new IDs, and the original structured failure was not copied to the replacement. | Copied the structured failure context to its replacement step and made MEA search it when executing that step. | T1 completed after one replan and persisted a verified experience; failed learned-reuse integration retained Replanner behavior. |
| The initial T2 scenario did not actually seed the experience it expected to retrieve. | T1 and T2 were separate test cases with separate temporary memories. | T2 now runs T1 first against the same temporary recovery store before starting the different task. | Initial run raised `StopIteration` while searching for a `source=learned` event. With T1 seeded, T2 produced a learned event with similarity `0.867`. |
| The deterministic file test executor only recovered on a replanned step, so it could not exercise successful same-step learned reuse. | The fixture ignored retrieved guidance before checking the replacement-step condition. | The fixture now performs its controlled file lookup/calculation when MEA supplies the retrieved learned instructions. | Initial learned event was `verified=False` with Auditor reason `Missing: a line starting FACT-1, the exact code K1-1a2b in that line, at least 80 characters of work.` After correction, T2 had `replans=0`, one successful reuse, and the expected salary average. |
| T2's hard-coded fact code did not match the project's generated code, causing the final Auditor contract to reject the fixture output. | Test codes were literals rather than the values produced by `make_code`. | Built test codes with the existing `make_code` helper. | The preceding run stopped at `round_budget` after `Final report missing or lacks required step codes.` T2 final audit is now complete and clean; the full project suite passes. |

The last three findings were test-fixture defects, not product runtime defects.
The first two were E1 implementation gaps corrected before final validation.

## 5. Integration details

- **MEA controller:** After an unsuccessful audit, MEA records structured
  failure context. On the next attempt it retrieves the best compatible
  experience or uses the category's standard recovery guidance. It records
  whether a learned or standard strategy was used and the Auditor's outcome.
- **Manager:** Continues to choose runnable steps and enforce its existing
  attempt behavior. Recovery does not replace Manager decisions.
- **Executor:** Receives recovery instructions through the existing step
  contract/prompt. The Executor still produces output; that output is not
  considered successful until audited.
- **Auditor:** Remains the verification gate. Learning requires `verified=True`,
  `status=complete`, and `integrity=clean`. A failed reuse increments the
  unsuccessful count, not the successful count.
- **Replanner:** Continues to replace exhausted steps. The replacement keeps
  the original structured failure context, allowing compatible lookup and
  accurate event recording after replanning.
- **Persistent recovery memory:** A separate JSON store holds verified
  experiences, instructions, provenance, reuse counts, last outcomes, and
  verification evidence. Writes use a temporary file and atomic replacement.

Observed flow: injected failure → MEA classifies failure from execution/audit
evidence → compatible experience lookup (or standard fallback) → Executor
retry → independent Auditor decision → persistent learning or reuse-stat
update. If the learned attempt fails, the attempt is recorded and normal
retry/replanning behavior continues.

## 6. Final execution result

E1 acceptance scenarios T1–T7 passed in the focused suite. The full project
suite also passed: **166 tests, 0 failures, 0 skipped**. Cross-task reuse was
observed and verified at similarity `0.867`; unrelated database failures did
not reuse the file-access experience.

## 7. Remaining issues

- T3 intentionally leaves the database failure unresolved; the controlled
  executor keeps returning `ConnectionRefusedError`. Replanning is exercised,
  but no database service is started in this test.
- Tests establish the MEA integration and strategy plumbing with a
  deterministic injected executor. They do not prove that every external
  model/provider will follow recovery instructions correctly.
- Test coverage was not measured, and no E1-specific benchmark script was
  available to run.
