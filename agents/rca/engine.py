import uuid
from datetime import datetime, timezone

from .failure_classifier import classify_failure, is_eligible_failure
from .models import DiagnosticReport, FailureEvent
from .pattern_detector import detect_pattern, normalize_error
from .recovery_recommender import recommend
from .storage import RCAStorage


_CAUSES = {
    "dependency_failure": "A required dependency appears unavailable or could not be imported.",
    "environment_failure": "The execution environment or its access permissions appear incompatible with this step.",
    "logical_failure": "The step's assumptions or produced logic appear inconsistent with the task requirements.",
    "resource_failure": "The execution appears to have exceeded a resource or time limit.",
    "context_or_memory_failure": "The request appears to exceed available context or memory limits.",
    "execution_failure": "The executor did not produce a usable result.",
    "configuration_failure": "A required configuration value appears invalid or missing.",
    "data_related_failure": "The referenced input data or path appears unavailable or malformed.",
    "verification_failure": "The auditor rejected the result or reported an integrity concern.",
    "external_service_failure": "An external service or network connection appears unavailable.",
    "unknown_failure": "The available evidence is insufficient to identify a specific root cause.",
}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class RCAEngine:
    def __init__(self, database_path):
        self.storage = RCAStorage(database_path)

    def analyze(self, task_id, step, attempt, result, audit, state):
        if not is_eligible_failure(result, audit):
            return None
        category = classify_failure(result, audit)
        if category is None:
            return None
        timestamp = str(result.get("timestamp") or _now())
        error = str(result.get("error_message") or result.get("message") or "")
        exception_type = str(result.get("error_type") or result.get("exception_type") or "")
        audit_reason = str(audit.get("reason") or "")
        declared = result.get("declared", {})
        event_evidence = {
            "execution": str(result.get("message") or "")[:300],
            "execution_log": result.get("harness_log", [])[-5:],
            "workspace_evidence": [
                {"path": str(path)[:240], "hash": str(digest)[:128]}
                for path, digest in list(declared.items())[:20]
            ] if isinstance(declared, dict) else [],
            "audit": audit.get("evidence", {}),
            "workspace_artifacts": [
                {"id": item.get("id"), "step": item.get("step"), "status": item.get("status")}
                for item in state.get("artifacts", [])[-5:]
            ],
            "recent_attempts": [
                {"step_id": item.get("step_id"), "status": item.get("status"),
                 "audit_reason": item.get("audit_reason", "")[:200]}
                for item in state.get("step_history", [])[-5:]
            ],
        }
        event = FailureEvent(
            task_id=str(task_id), step_id=str(step["id"]), attempt=int(attempt),
            error_message=error[:1000], exception_type=exception_type[:200],
            execution_status=str(audit.get("status") or result.get("status") or "rejected"),
            timestamp=timestamp, audit_reason=audit_reason[:500], evidence=event_evidence,
        )
        normalized = normalize_error(" ".join(filter(None, (error, exception_type, audit_reason))))
        previous = self.storage.prior_pattern(category, normalized)
        sequence = self.storage.previous_for_task(str(task_id))
        pattern = detect_pattern(category, normalized, previous, sequence)
        evidence = []
        if error:
            evidence.append("Error: " + error[:300])
        if exception_type:
            evidence.append("Execution: exception type " + exception_type[:120])
        if audit_reason:
            evidence.append("Auditor: " + audit_reason[:300])
        for item in event_evidence["execution_log"]:
            if item.get("error"):
                evidence.append("Execution: " + str(item["error"])[:200])
        if pattern["recurring"]:
            evidence.append(
                f"Pattern: same normalized failure recorded {pattern['previous_occurrences']} time(s) previously."
            )
        if pattern["recurring_sequence"]:
            evidence.append("Pattern: a failure-category sequence has recurred in this task.")
        if not evidence:
            evidence.append("Execution: no structured error text or auditor detail was recorded.")

        explicit = bool(error or exception_type or audit_reason)
        confidence = (0.9 if pattern["recurring"] else 0.78) if explicit and category != "unknown_failure" \
            else (0.35 if category == "unknown_failure" else 0.55)
        prior_failed = self.storage.failed_strategies(category, normalized)
        recommendations = recommend(category, evidence, prior_failed)
        report = DiagnosticReport(
            report_id=uuid.uuid4().hex,
            task_id=event.task_id,
            step_id=event.step_id,
            attempt=event.attempt,
            timestamp=event.timestamp,
            error_message=event.error_message,
            exception_type=event.exception_type,
            execution_status=event.execution_status,
            failure_category=category,
            probable_root_cause=_CAUSES[category],
            cause_status="probable" if category != "unknown_failure" else "undetermined",
            confidence=confidence,
            evidence=evidence,
            alternative_causes=[] if category == "unknown_failure" else [
                "A different failure in the same category may produce the observed symptoms.",
            ],
            missing_information=[] if error and audit_reason else [
                label for label, present in (
                    ("structured execution error details", bool(error or exception_type)),
                    ("auditor rejection reason", bool(audit_reason)),
                ) if not present
            ],
            previous_occurrences=pattern["previous_occurrences"],
            recurring=pattern["recurring"],
            recommendations=recommendations,
        ).to_dict()
        report["event_evidence"] = event.evidence
        report["failure_sequence"] = pattern["sequence"]
        report["recurring_sequence"] = pattern["recurring_sequence"]
        report["advisory_added_to_rejection_reason"] = False
        report["selected_strategy_id"] = None
        self.storage.save_report(report, category, normalized)
        return report

    def record_attempt_outcome(self, task_id, step_id, verified, audit, replans=(),
                               selected_strategy_id=None, strategy_followed=False):
        return self.storage.record_outcomes(
            str(task_id), str(step_id), bool(verified), str(audit.get("timestamp") or _now()),
            str(audit.get("status") or ""), str(audit.get("reason") or ""), replans,
            selected_strategy_id, strategy_followed,
        )

    def summary(self):
        return self.storage.summary()

    def deliver_to_replanner(self, audit, report):
        if not report or not report["recommendations"]:
            return
        recommendation = report["recommendations"][0]
        advisory = (
            f" RCA advisory [strategy_id={recommendation['strategy_id']}] "
            f"({report['failure_category']}): {recommendation['action']} "
            f"Reason: {recommendation['reason']}"
        )
        audit["reason"] = (str(audit.get("reason", "")) + advisory)[:1000]
        report["advisory_added_to_rejection_reason"] = True
        self.storage.update_report(report)
