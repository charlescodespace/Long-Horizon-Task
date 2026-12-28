from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class FailureEvent:
    task_id: str
    step_id: str
    attempt: int
    error_message: str
    exception_type: str
    execution_status: str
    timestamp: str
    audit_reason: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class RecoveryRecommendation:
    strategy_id: str
    action: str
    reason: str
    evidence: list[str]
    expected_outcome: str
    risk_level: str
    confidence: float
    approval_required: bool = False


@dataclass
class DiagnosticReport:
    report_id: str
    task_id: str
    step_id: str
    attempt: int
    timestamp: str
    error_message: str
    exception_type: str
    execution_status: str
    failure_category: str
    probable_root_cause: str
    cause_status: str
    confidence: float
    evidence: list[str]
    alternative_causes: list[str]
    missing_information: list[str]
    previous_occurrences: int
    recurring: bool
    recommendations: list[RecoveryRecommendation]
    recovery_outcome: dict[str, Any] = field(default_factory=lambda: {
        "resolved": None,
        "recovery_attempts": 0,
        "selected_strategy_attempts": 0,
        "selected_strategy_id": None,
        "strategy_followed": False,
        "diagnosis_supported": None,
    })

    def to_dict(self):
        return asdict(self)
