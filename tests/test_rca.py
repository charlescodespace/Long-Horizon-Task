import json
import sqlite3
import tempfile
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.rca.engine import RCAEngine
from agents.rca.failure_classifier import classify_failure, is_eligible_failure
from agents.rca.pattern_detector import detect_pattern, normalize_error
from agents.llm import MockLLM
from agents.llm_agents import make_plan
from agents.mea import Auditor, Executor, MEAAgent
from agents.workflow import add_dependencies


class FailureClassifierTests(unittest.TestCase):
    def test_classifies_common_errors_and_auditor_rejections(self):
        cases = [
            ({"error_type": "ModuleNotFoundError", "error_message": "No module named pandas"},
             {}, "dependency_failure"),
            ({"error_type": "FileNotFoundError", "error_message": "No such file"},
             {}, "data_related_failure"),
            ({"error_type": "ConfigurationError", "error_message": "invalid configuration"},
             {}, "configuration_failure"),
            ({"error_type": "PermissionError", "error_message": "access denied"},
             {}, "environment_failure"),
            ({"success": False, "message": "executor returned no result"},
             {}, "execution_failure"),
            ({"error_type": "AssertionError", "error_message": "logical error"},
             {}, "logical_failure"),
            ({"success": True, "output": "some output"}, {"status": "incomplete", "reason": "missing evidence"},
             "verification_failure"),
            ({"success": False, "error_type": "RuntimeError",
              "error_message": "executor crashed"},
             {"status": "incomplete", "reason": "auditor rejected the empty result"},
             "execution_failure"),
            ({"success": False, "error_message": "unexpected issue"}, {}, "unknown_failure"),
        ]
        for result, audit, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(classify_failure(result, audit), expected)

    def test_excludes_successes_and_user_interruptions(self):
        self.assertFalse(is_eligible_failure({"status": "paused"}, {}))
        self.assertFalse(is_eligible_failure({"message": "cancelled by user"}, {}))
        self.assertFalse(is_eligible_failure({"success": True}, {"verified": True}))


class RCAEngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp.name) / "history.db"
        self.engine = RCAEngine(self.database_path)
        self.step = {"id": "step-1", "description": "Load the input file"}

    def tearDown(self):
        self.temp.cleanup()

    def analyze(self, message="No such file: inputs.csv"):
        return self.engine.analyze(
            "task-1", self.step, 1,
            {"success": False, "error_type": "FileNotFoundError", "error_message": message,
             "timestamp": "2026-01-01T00:00:00+00:00",
             "declared": {"input.csv": "abc123"}},
            {"verified": False, "status": "incomplete", "reason": "input file missing",
             "evidence": {}},
            {"step_history": [], "artifacts": []},
        )

    def test_reports_repeated_failures_with_evidence_and_safe_recommendation(self):
        first = self.analyze()
        second = self.analyze()
        self.assertEqual(first["failure_category"], "data_related_failure")
        self.assertTrue(first["evidence"])
        self.assertEqual(first["event_evidence"]["workspace_evidence"][0]["path"], "input.csv")
        self.assertFalse(first["recurring"])
        self.assertTrue(second["recurring"])
        self.assertEqual(second["previous_occurrences"], 1)
        self.assertEqual(second["recommendations"][0]["risk_level"], "low")
        self.assertFalse(second["recommendations"][0]["approval_required"])
        self.assertEqual(self.engine.summary()["analysed_failures"], 2)

    def test_tracks_outcome_and_replan_alias_without_mutating_task_state(self):
        report = self.analyze()
        outcome = self.engine.record_attempt_outcome(
            "task-1", "step-2", True,
            {"status": "complete", "reason": "verified"},
            [{"failed": "step-1", "alternative": "step-2"}],
        )
        self.assertEqual(outcome[0]["report_id"], report["report_id"])
        self.assertTrue(outcome[0]["recovery_outcome"]["resolved"])
        self.assertIsNone(outcome[0]["recovery_outcome"]["diagnosis_supported"])
        self.assertIsNone(outcome[0]["recovery_outcome"]["selected_strategy_id"])
        self.assertEqual(self.engine.summary()["resolution_rate_after_diagnosis"], 1.0)
        self.assertIsNone(self.engine.summary()["recovery_success_rate"])

    def test_explicit_recovery_outcomes_are_tracked_as_success_or_failure(self):
        success_report = self.analyze()
        success = self.engine.record_attempt_outcome(
            "task-1", "step-1", True, {"status": "complete", "reason": "verified"},
            selected_strategy_id="verify_input_data",
            strategy_followed=True,
        )
        self.assertEqual(success[0]["recovery_outcome"]["recovery_attempts"], 1)
        self.assertEqual(success[0]["recovery_outcome"]["selected_strategy_id"], "verify_input_data")
        self.assertEqual(self.engine.summary()["recovery_success_rate"], 1.0)

        failure_report = self.engine.analyze(
            "task-2", self.step, 1,
            {"success": False, "error_type": "ConfigurationError",
             "error_message": "invalid configuration"},
            {"verified": False, "status": "incomplete", "reason": "invalid configuration"},
            {"step_history": [], "artifacts": []},
        )
        failure = self.engine.record_attempt_outcome(
            "task-2", "step-1", False, {"status": "incomplete", "reason": "still invalid"},
            selected_strategy_id="verify_configuration",
            strategy_followed=True,
        )
        self.assertFalse(failure[0]["recovery_outcome"]["resolved"])
        self.assertEqual(failure[0]["recovery_outcome"]["recovery_attempts"], 1)
        self.assertEqual(self.engine.summary()["recovery_success_rate"], 0.5)
        self.assertNotEqual(success_report["report_id"], failure_report["report_id"])

    def test_does_not_repeat_a_strategy_after_the_following_attempt_fails(self):
        report = self.analyze()
        self.engine.record_attempt_outcome(
            "task-1", "step-1", False,
            {"status": "incomplete", "reason": "still missing"},
            selected_strategy_id="verify_input_data",
            strategy_followed=True,
        )
        repeated = self.analyze()
        self.assertTrue(repeated["recurring"])
        self.assertEqual(repeated["recommendations"], [])
        self.assertEqual(self.engine.summary()["recovery_success_rate"], 0.0)

    def test_does_not_create_diagnostics_for_interruption(self):
        report = self.engine.analyze(
            "task-1", self.step, 1, {"status": "cancelled"},
            {"verified": False}, {},
        )
        self.assertIsNone(report)
        self.assertEqual(self.engine.summary()["analysed_failures"], 0)

    def test_normalizes_variable_paths_and_numbers(self):
        self.assertEqual(
            normalize_error(r"No such file C:\temp\input42.csv"),
            normalize_error(r"No such file C:\temp\input43.csv"),
        )

    def test_detects_repeated_category_sequences(self):
        pattern = detect_pattern(
            "verification_failure", "current",
            [], [{"failure_category": "dependency_failure"},
                 {"failure_category": "verification_failure"},
                 {"failure_category": "dependency_failure"}],
        )
        self.assertTrue(pattern["recurring_sequence"])

    def test_does_not_suppress_guidance_without_explicit_follow_through(self):
        self.analyze()
        self.engine.record_attempt_outcome(
            "task-1", "step-1", False,
            {"status": "incomplete", "reason": "still missing"},
            selected_strategy_id="verify_input_data",
        )
        following = self.analyze()
        self.assertTrue(following["recommendations"])

    def test_selected_but_unfollowed_strategy_is_not_attributed_to_success(self):
        self.analyze()
        outcome = self.engine.record_attempt_outcome(
            "task-1", "step-1", True, {"status": "complete", "reason": "verified"},
            selected_strategy_id="verify_input_data",
        )
        self.assertTrue(outcome[0]["recovery_outcome"]["resolved"])
        self.assertEqual(outcome[0]["selected_strategy_id"], "verify_input_data")
        self.assertFalse(outcome[0]["strategy_followed"])
        summary = self.engine.summary()
        self.assertEqual(summary["selected_strategy_attempts"], 1)
        self.assertEqual(summary["recovery_attempts"], 0)
        self.assertIsNone(summary["recovery_success_rate"])

    def test_rejects_strategy_id_not_present_in_recommendations(self):
        self.analyze()
        with self.assertRaisesRegex(ValueError, "not recommended"):
            self.engine.record_attempt_outcome(
                "task-1", "step-1", True, {"status": "complete"},
                selected_strategy_id="invented_strategy",
                strategy_followed=True,
            )

    def test_additively_migrates_existing_outcome_table(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "legacy.db"
            db = sqlite3.connect(path)
            try:
                db.execute(
                    "CREATE TABLE recovery_outcomes (outcome_id INTEGER PRIMARY KEY, "
                    "report_id TEXT NOT NULL, attempted_at TEXT NOT NULL, resolved INTEGER NOT NULL, "
                    "selected_strategy_id TEXT, audit_status TEXT, reason TEXT NOT NULL DEFAULT '')"
                )
            finally:
                db.close()
            RCAEngine(path)
            db = sqlite3.connect(path)
            try:
                columns = {row[1] for row in db.execute("PRAGMA table_info(recovery_outcomes)")}
            finally:
                db.close()
            self.assertIn("followed", columns)

    def test_diagnostics_and_outcomes_persist_after_reopening_database(self):
        report = self.analyze()
        self.engine.record_attempt_outcome(
            "task-1", "step-1", False,
            {"status": "incomplete", "reason": "still missing"},
            selected_strategy_id="verify_input_data",
            strategy_followed=True,
        )
        reopened = RCAEngine(self.database_path)
        self.assertEqual(reopened.summary()["analysed_failures"], 1)
        self.assertEqual(reopened.summary()["recovery_attempts"], 1)
        repeated = reopened.analyze(
            "task-1", self.step, 2,
            {"success": False, "error_type": "FileNotFoundError",
             "error_message": "No such file: inputs.csv"},
            {"verified": False, "status": "incomplete", "reason": "input file missing",
             "evidence": {}},
            {"step_history": [], "artifacts": []},
        )
        self.assertEqual(repeated["previous_occurrences"], 1)
        self.assertEqual(repeated["recommendations"], [])
        self.assertEqual(report["failure_category"], "data_related_failure")

    def test_mea_opt_in_analyzes_failure_and_tracks_audited_recovery(self):
        class RejectOnce(Auditor):
            def __init__(self):
                super().__init__()
                self.remaining_rejections = 3

            def audit(self, contract, step, result, state):
                if step["id"] == "step-1" and self.remaining_rejections:
                    self.remaining_rejections -= 1
                    return {"verified": False, "status": "incomplete", "integrity": "clean",
                            "evidence": {}, "gaps": ["injected rejection"],
                            "reason": "injected auditor rejection"}
                return super().audit(contract, step, result, state)

        class FollowingExecutor:
            def __init__(self):
                self.delegate = Executor(MockLLM())
                self.failures = 0

            def run(self, goal, contract, step, stats):
                if step["id"] == "step-1" and self.failures < 3:
                    self.failures += 1
                    return {
                        "success": False,
                        "error_type": "RuntimeError",
                        "error_message": "controlled executor crash",
                        "message": "",
                        "output": "",
                        "evidence": {},
                        "timestamp": "2026-01-01T00:00:00+00:00",
                    }
                result = self.delegate.run(goal, contract, step, stats)
                marker = "RCA advisory [strategy_id="
                if marker in step["description"]:
                    strategy_id = step["description"].split(marker, 1)[1].split("]", 1)[0]
                    result["rca_selected_strategy_id"] = strategy_id
                    result["rca_strategy_followed"] = True
                return result

        with tempfile.TemporaryDirectory() as temp:
            history_path = Path(temp) / "history.db"
            steps, _ = make_plan(MockLLM(), "Plan a launch", 3)
            task = {"task_id": "mea-rca", "goal": "Plan a launch",
                    "success_criteria": [], "steps": add_dependencies(steps)}
            agent = MEAAgent(
                MockLLM(), Path(temp) / "task.json", auditor=RejectOnce(), replan=True,
                rca_engine=RCAEngine(history_path),
                executor=FollowingExecutor(),
            )
            report = agent.run(task)
            state = agent.memory.get_task("mea-rca")
            db = sqlite3.connect(history_path)
            try:
                persisted = [
                    json.loads(row[0])
                    for row in db.execute("SELECT report_json FROM diagnostics")
                ]
                persisted_outcomes = db.execute(
                    "SELECT selected_strategy_id, followed, resolved FROM recovery_outcomes "
                    "WHERE report_id = ?",
                    (report["rca"]["diagnostics"][0]["report_id"],),
                ).fetchall()
            finally:
                db.close()
            persisted_summary = RCAEngine(history_path).summary()

        self.assertIn("rca", report)
        self.assertTrue(report["completed"])
        self.assertTrue(report["replan_log"])
        diagnostic = report["rca"]["diagnostics"][0]
        self.assertEqual(diagnostic["failure_category"], "execution_failure")
        self.assertTrue(diagnostic["advisory_added_to_rejection_reason"])
        self.assertTrue(diagnostic["recovery_outcome"]["resolved"])
        self.assertIsNone(diagnostic["recovery_outcome"]["diagnosis_supported"])
        strategy_id = diagnostic["recommendations"][0]["strategy_id"]
        self.assertEqual(diagnostic["selected_strategy_id"], strategy_id)
        self.assertTrue(diagnostic["strategy_followed"])
        self.assertEqual(diagnostic["recovery_outcome"]["selected_strategy_id"], strategy_id)
        self.assertEqual(diagnostic["recovery_outcome"]["recovery_attempts"], 1)
        saved = next(item for item in persisted if item["report_id"] == diagnostic["report_id"])
        self.assertEqual(saved["selected_strategy_id"], strategy_id)
        self.assertTrue(saved["strategy_followed"])
        self.assertEqual(persisted_outcomes[-1], (strategy_id, 1, 1))
        self.assertEqual(len(persisted_outcomes), 3)
        self.assertEqual(persisted_summary["recovery_success_rate"], 1.0)
        replacement = report["replan_log"][0]["alternative"]
        replanned_step = next(step for step in state["plan"] if step["id"] == replacement)
        self.assertIn("RCA advisory", replanned_step["description"])

    def test_mea_remains_uninstrumented_when_rca_is_not_passed(self):
        with tempfile.TemporaryDirectory() as temp:
            steps, _ = make_plan(MockLLM(), "Plan a launch", 3)
            task = {"task_id": "mea-no-rca", "goal": "Plan a launch",
                    "success_criteria": [], "steps": add_dependencies(steps)}
            report = MEAAgent(MockLLM(), Path(temp) / "task.json").run(task)
        self.assertNotIn("rca", report)


if __name__ == "__main__":
    unittest.main()
