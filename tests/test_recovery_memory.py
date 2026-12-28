import csv
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from agents.llm import MockLLM
from agents.llm_agents import make_code, make_plan
from agents.mea import MEAAgent
from agents.recovery_memory import RecoveryMemory, describe_failure


def verified_evidence():
    return {"verified": True, "status": "complete", "integrity": "clean",
            "reason": "The audited output meets the contract."}


def failure(category="acceptance_rejection", description="missing the required fact and code",
            context="Plan a community event"):
    return {
        "failure_category": category,
        "error_signature": " ".join(sorted(description.split())),
        "failure_description": description,
        "task_context": context,
    }


class FirstAttemptFails(MockLLM):
    def __init__(self, fail_every_attempt=False):
        self.fail_every_attempt = fail_every_attempt
        self.failed_indexes = set()
        self.prompts = []

    def complete(self, prompt, kind="step", max_tokens=500, meta=None):
        self.prompts.append((kind, prompt))
        index = (meta or {}).get("index")
        if kind == "step" and index == 1 and (
                self.fail_every_attempt or index not in self.failed_indexes):
            self.failed_indexes.add(index)
            return {"text": "I could not complete this step.",
                    "input_tokens": 1, "output_tokens": 1}
        return super().complete(prompt, kind, max_tokens, meta)


class FileFailureExecutor:
    """Inject real file/connection exceptions and recover using the MEA contract."""

    def __init__(self, root, failure_type, fail_replanned=False):
        self.root = Path(root)
        self.failure_type = failure_type
        self.fail_replanned = fail_replanned
        self.attempts = []
        self.outputs = {}

    def _filename(self, goal):
        import re
        match = re.search(r"\b[\w.-]+\.(?:csv|xlsx)\b", goal)
        return match.group(0) if match else ""

    def _exception(self, step):
        if self.failure_type == "file":
            name = self._filename(self.goal)
            try:
                with (self.root / name).open("rb"):
                    pass
            except FileNotFoundError as exc:
                return exc
            raise AssertionError(f"Expected {name} not to exist at the requested path")
        try:
            raise ConnectionRefusedError("database server unavailable")
        except ConnectionRefusedError as exc:
            return exc

    def _file_result(self, step, recovery_strategy):
        if not recovery_strategy or "locate it within" not in recovery_strategy.lower():
            raise AssertionError("File recovery requires applicable MEA recovery guidance")
        name = self._filename(self.goal)
        matches = list(self.root.rglob(name))
        if not matches:
            raise FileNotFoundError(f"{name} was not found in task input folders")
        source = matches[0]
        if source.suffix.lower() == ".csv":
            with source.open(newline="", encoding="utf-8") as file:
                rows = list(csv.DictReader(file))
            values = [float(row["marks"]) for row in rows]
            calculation = f"Average marks: {sum(values) / len(values):g}."
        else:
            with zipfile.ZipFile(source) as workbook:
                sheet = ET.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
            values = [float(cell.findtext("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}v"))
                      for cell in sheet.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}c")
                      if cell.get("t") != "inlineStr"]
            calculation = f"Average salary: {sum(values) / len(values):g}."
        index = int(step["id"].split("-")[1])
        output = (f"FACT-{index}: {step['code']} Located {source.relative_to(self.root).as_posix()} and "
                  f"processed the current task input using its actual path. {calculation}\n"
                  + "The input was checked and the result was computed from its recorded values. " * 3)
        self.outputs[step["id"]] = output
        return {"success": True, "message": output[:200], "output": output,
                "evidence": {}, "timestamp": "controlled-file-test"}

    def run(self, goal, contract, step, stats):
        self.goal = goal
        self.attempts.append({"step_id": step["id"], "attempt": contract["attempt"],
                              "recovery_strategy": contract.get("recovery_strategy")})
        if step.get("final"):
            codes = step.get("required_codes", [])
            output = "Final report with verified inputs: " + ", ".join(codes) + ". " + (
                "The task evidence was reviewed and the report summarizes verified results. " * 2)
            self.outputs[step["id"]] = output
            return {"success": True, "message": output[:200], "output": output,
                    "evidence": {}, "timestamp": "controlled-final"}
        if (self.failure_type == "file"
                and "apply this guidance to the current rejection" in
                str(contract.get("recovery_strategy", "")).lower()):
            return self._file_result(step, contract["recovery_strategy"])
        if not step.get("final") and (not step.get("replaces") or self.fail_replanned):
            exc = self._exception(step)
            return {"success": False, "message": f"{type(exc).__name__}: {exc}",
                    "error_type": type(exc).__name__, "error_message": str(exc),
                    "output": "", "evidence": {}, "timestamp": "controlled-failure"}
        if self.failure_type == "file" and not step.get("final"):
            return self._file_result(step, contract.get("recovery_strategy"))
        exc = self._exception(step)
        return {"success": False, "message": f"{type(exc).__name__}: {exc}",
                "error_type": type(exc).__name__, "error_message": str(exc),
                "output": "", "evidence": {}, "timestamp": "controlled-failure"}


def make_task(goal, task_id):
    steps, _ = make_plan(MockLLM(), goal, 3)
    return {"task_id": task_id, "goal": goal, "success_criteria": [], "steps": steps}


class RecoveryMemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "recovery.json"
        self.memory = RecoveryMemory(self.path)

    def learn(self, item):
        return self.memory.learn(
            item, self.memory.strategy_for(item), verified_evidence())

    def test_create_save_load_and_persist_experience(self):
        item = failure()
        experience_id = self.learn(item)

        restarted = RecoveryMemory(self.path)
        experiences = restarted.experiences()
        self.assertEqual(len(experiences), 1)
        self.assertEqual(experiences[0]["id"], experience_id)
        self.assertEqual(experiences[0]["use_count"], 0)
        self.assertIn("verification_evidence", experiences[0])

    def test_duplicate_verified_experience_updates_instead_of_adding_a_record(self):
        item = failure()
        first_id = self.learn(item)
        second_id = self.learn(item)
        self.assertEqual(first_id, second_id)
        self.assertEqual(len(self.memory.experiences()), 1)

    def test_unverified_experience_is_rejected(self):
        with self.assertRaises(ValueError):
            self.memory.learn(
                failure(), self.memory.strategy_for(failure()),
                {"verified": False, "status": "incomplete", "integrity": "clean"})
        self.assertEqual(self.memory.experiences(), [])

    def test_strategy_must_match_failure_category(self):
        item = failure()
        with self.assertRaises(ValueError):
            self.memory.learn(item, {
                "strategy_id": "timeout",
                "recovery_instructions": "Retry.",
            }, verified_evidence())

    def test_incompatible_stored_strategy_is_not_retrieved(self):
        item = failure("file_access", "FileNotFoundError student.csv", "Read CSV input")
        self.learn(item)
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        payload["experiences"][0]["strategy_id"] = "connection_refused"
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertIsNone(self.memory.retrieve(item))

    def test_similarity_retrieves_relevant_but_excludes_unrelated_failure(self):
        learned = failure(description="missing the required fact and code",
                          context="Plan a community event")
        self.learn(learned)
        related = failure(description="missing required fact and code",
                          context="Plan a different community program")
        unrelated = failure(category="timeout", description="server did not respond",
                            context="Summarize a novel")
        unrelated_same_category = failure(
            description="network connection returned an unexpected response",
            context="Summarize a novel")

        match = self.memory.retrieve(related)
        self.assertIsNotNone(match)
        self.assertGreaterEqual(match["similarity"], self.memory.similarity_threshold)
        self.assertIsNone(self.memory.retrieve(unrelated))
        self.assertIsNone(self.memory.retrieve(unrelated_same_category))

    def test_best_matching_strategy_is_ranked_and_incompatible_reuse_is_excluded(self):
        weak = failure(description="the required output is incomplete",
                       context="Prepare an unrelated report")
        strong = failure(description="missing the required fact and code",
                         context="Plan a community event")
        self.learn(weak)
        strong_id = self.learn(strong)

        match = self.memory.retrieve(strong)
        self.assertEqual(match["experience_id"], strong_id)
        alternate = self.memory.retrieve(strong, exclude_ids=[strong_id])
        self.assertNotEqual(alternate["experience_id"], strong_id)

    def test_reuse_outcome_updates_counts_and_success_rate(self):
        experience_id = self.learn(failure())
        self.memory.record_reuse_outcome(
            experience_id, False,
            {"status": "incomplete", "integrity": "clean", "reason": "Still missing evidence."})
        self.memory.record_reuse_outcome(experience_id, True, verified_evidence())

        experience = self.memory.experiences()[0]
        self.assertEqual(experience["use_count"], 2)
        self.assertEqual(experience["successful_reuses"], 1)
        self.assertEqual(experience["unsuccessful_reuses"], 1)
        self.assertEqual(self.memory.summary()["success_rate"], 0.5)

    def test_mea_learns_then_reuses_across_different_tasks(self):
        first_llm, second_llm = FirstAttemptFails(), FirstAttemptFails()
        first = MEAAgent(
            first_llm, Path(self.temp.name) / "task-a.json",
            recovery_memory=self.memory,
        ).run(make_task("Plan a community event", "task-a"))
        second = MEAAgent(
            second_llm, Path(self.temp.name) / "task-b.json",
            recovery_memory=RecoveryMemory(self.path),
        ).run(make_task("Plan a community workshop", "task-b"))

        self.assertTrue(first["completed"])
        self.assertTrue(second["completed"])
        self.assertEqual(len(self.memory.experiences()), 1)
        learned_events = [e for e in second["recovery"]["events"] if e["source"] == "learned"]
        self.assertEqual(len(learned_events), 1)
        self.assertTrue(learned_events[0]["verified"])
        self.assertTrue(any("previously verified workflow" in prompt
                            for _, prompt in second_llm.prompts))
        self.assertEqual(self.memory.summary()["successful_reuses"], 1)

    def test_t1_csv_file_failure_is_replanned_verified_and_learned(self):
        root = Path(self.temp.name) / "task-a"
        (root / "inputs").mkdir(parents=True)
        with (root / "inputs" / "student.csv").open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=["student", "marks"])
            writer.writeheader()
            writer.writerows([{"student": "Ada", "marks": 60},
                              {"student": "Lin", "marks": 90}])
        task = {
            "task_id": "t1-csv", "goal": (
                "Create a Python application that reads student details from a CSV "
                "file and calculates average marks. The required file is student.csv."),
            "success_criteria": [],
            "steps": [
                {"id": "step-1", "description": "Read student.csv and calculate average marks",
                 "operation": "llm_step", "expected": "FACT-1", "code": make_code(1),
                 "final": False},
                {"id": "step-2", "description": "Compile the final report",
                 "operation": "llm_step", "expected": "FACT-2", "code": make_code(2),
                 "final": True, "required_codes": [make_code(1)], "depends_on": ["step-1"]},
            ],
        }
        executor = FileFailureExecutor(root, "file")
        report = MEAAgent(
            MockLLM(), Path(self.temp.name) / "task-a-state.json",
            executor=executor, recovery_memory=self.memory,
        ).run(task)

        self.assertTrue(report["completed"], repr((report, executor.outputs)))
        self.assertEqual(report["replans"], 1)
        self.assertEqual(sum(a["step_id"] == "step-1" for a in executor.attempts), 3)
        self.assertTrue(any("FileNotFoundError" in e["failure_description"]
                            for e in report["recovery"]["events"]))
        experience = self.memory.experiences()[0]
        self.assertEqual(experience["failure_category"], "file_access")
        self.assertIn("input/workspace folders", experience["recovery_instructions"])
        self.assertEqual(experience["verification_evidence"]["status"], "complete")
        self.assertIn("inputs/student.csv", executor.outputs["step-3"])
        self.assertIn("Average marks: 75", executor.outputs["step-3"])

    def test_t2_excel_failure_reuses_csv_recovery_for_different_task(self):
        self.test_t1_csv_file_failure_is_replanned_verified_and_learned()
        root = Path(self.temp.name) / "task-b"
        (root / "uploads").mkdir(parents=True)
        workbook_path = root / "uploads" / "employee.xlsx"
        with zipfile.ZipFile(workbook_path, "w") as workbook:
            workbook.writestr(
                "xl/worksheets/sheet1.xml",
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                '<sheetData><row><c r="A1"><v>40000</v></c></row>'
                '<row><c r="A2"><v>60000</v></c></row></sheetData></worksheet>',
            )
        task = {
            "task_id": "t2-xlsx", "goal": (
                "Create a Python application that reads employee details from an Excel "
                "file and calculates salaries. The required file is employee.xlsx."),
            "success_criteria": [],
            "steps": [
                {"id": "step-1", "description": "Read employee.xlsx and calculate salaries",
                 "operation": "llm_step", "expected": "FACT-1", "code": make_code(1),
                 "final": False},
                {"id": "step-2", "description": "Compile the final report",
                 "operation": "llm_step", "expected": "FACT-2", "code": make_code(2),
                 "final": True, "required_codes": [make_code(1)], "depends_on": ["step-1"]},
            ],
        }
        executor = FileFailureExecutor(root, "file")
        report = MEAAgent(
            MockLLM(), Path(self.temp.name) / "task-b-state.json",
            executor=executor, recovery_memory=RecoveryMemory(self.path),
        ).run(task)

        self.assertTrue(report["completed"], repr((report, executor.outputs)))
        reused = next((e for e in report["recovery"]["events"] if e["source"] == "learned"), None)
        self.assertIsNotNone(reused, repr(report["recovery"]))
        self.assertIsNotNone(reused["similarity"])
        self.assertGreaterEqual(reused["similarity"], self.memory.similarity_threshold)
        self.assertTrue(reused["verified"], repr(reused))
        self.assertIn("uploads/employee.xlsx", executor.outputs[reused["step_id"]])
        self.assertIn("Average salary: 50000", executor.outputs[reused["step_id"]])
        self.assertEqual(RecoveryMemory(self.path).summary()["successful_reuses"], 1)

    def test_t3_connection_refusal_does_not_reuse_file_strategy(self):
        self.learn(failure("file_access", description="FileNotFoundError student.csv",
                           context="Read CSV input"))
        task = make_task("Create a Python application that connects to a database and retrieves employee records.",
                         "t3-database")
        executor = FileFailureExecutor(self.temp.name, "connection", fail_replanned=True)
        report = MEAAgent(
            MockLLM(), Path(self.temp.name) / "task-c-state.json",
            executor=executor, recovery_memory=self.memory,
        ).run(task)

        self.assertFalse(report["completed"])
        self.assertGreater(report["replans"], 0)
        self.assertFalse(any(e["source"] == "learned" for e in report["recovery"]["events"]))
        self.assertTrue(any(e["failure_category"] == "connection_refused"
                            and e["source"] == "standard"
                            for e in report["recovery"]["events"]))
        self.assertEqual(len(self.memory.experiences()), 1)

    def test_failed_learned_reuse_falls_back_without_looping(self):
        self.learn(failure())
        llm = FirstAttemptFails(fail_every_attempt=True)
        report = MEAAgent(
            llm, Path(self.temp.name) / "task-fail.json", replan=False,
            recovery_memory=self.memory,
        ).run(make_task("Plan a community event", "task-fail"))

        self.assertFalse(report["completed"])
        first_step_attempts = [
            d for d in report["decisions"]
            if d["step"] == "step-1" and d["decision"] == "execute"
        ]
        self.assertEqual(len(first_step_attempts), 3)
        self.assertEqual(self.memory.summary()["unsuccessful_reuses"], 1)
        learned_events = [e for e in report["recovery"]["events"] if e["source"] == "learned"]
        self.assertEqual(len(learned_events), 1)
        self.assertFalse(learned_events[0]["verified"])
        self.assertTrue(any(e["source"] == "standard" for e in report["recovery"]["events"]))

    def test_failed_learned_reuse_reaches_the_existing_replanner(self):
        self.learn(failure())
        report = MEAAgent(
            FirstAttemptFails(fail_every_attempt=True),
            Path(self.temp.name) / "task-replan.json",
            recovery_memory=self.memory,
        ).run(make_task("Plan a community event", "task-replan"))

        self.assertTrue(report["completed"])
        self.assertEqual(report["replans"], 1)
        self.assertEqual(self.memory.summary()["unsuccessful_reuses"], 1)

    def test_failure_description_uses_observed_audit_and_result(self):
        item = describe_failure(
            "Plan a task", {"description": "Write a report"},
            {"success": False, "output": "", "timeout": True},
            {"verified": False, "status": "incomplete", "integrity": "clean",
             "reason": "Timed out"},
        )
        self.assertEqual(item["failure_category"], "timeout")
        self.assertIn("timed", item["error_signature"])
        self.assertIn("out", item["error_signature"])


if __name__ == "__main__":
    unittest.main()
