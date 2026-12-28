from .models import RecoveryRecommendation


_GUIDANCE = {
    "dependency_failure": (
        "verify_dependency", "Check the declared dependency and its availability in the active environment.",
        "The observed import/dependency error points to a missing or unavailable dependency.",
        "The dependency issue is identified without changing the environment automatically.",
    ),
    "environment_failure": (
        "inspect_environment", "Inspect the reported environment, permissions, and required paths.",
        "The failure indicates an environment or access problem.",
        "The relevant environment constraint is identified for a deliberate correction.",
    ),
    "logical_failure": (
        "review_step_logic", "Recheck the failed step's assumptions and its output against the task criteria.",
        "The evidence indicates that the produced result does not satisfy the intended logic.",
        "A corrected result addresses the stated criteria.",
    ),
    "resource_failure": (
        "reduce_resource_demand", "Check resource limits and retry with a smaller, bounded operation if appropriate.",
        "The observed failure is consistent with a resource or timeout limit.",
        "The same work completes within available limits.",
    ),
    "context_or_memory_failure": (
        "reduce_context", "Review the context/token limit and provide only the evidence needed for this step.",
        "The observed error indicates context or memory pressure.",
        "The request fits the available context without dropping required evidence.",
    ),
    "execution_failure": (
        "inspect_execution_error", "Review the executor error and retry only after its cause is understood.",
        "The executor did not produce a usable result.",
        "The step produces a result that can be independently audited.",
    ),
    "configuration_failure": (
        "verify_configuration", "Check the named configuration value against the documented expected format.",
        "The error text points to invalid or missing configuration.",
        "The required configuration is valid and present.",
    ),
    "data_related_failure": (
        "verify_input_data", "Check the referenced input path and data format; request missing input instead of guessing.",
        "The failure is consistent with unavailable, malformed, or unexpected input data.",
        "The step uses valid, available input or reports exactly what is missing.",
    ),
    "verification_failure": (
        "address_audit_feedback", "Use the auditor's rejection reason as a checklist and provide verifiable evidence.",
        "The auditor rejected the result or flagged its integrity.",
        "The revised result satisfies the auditor's stated requirements.",
    ),
    "external_service_failure": (
        "verify_service_availability", "Check service status and connection settings; do not assume unavailable results.",
        "The error indicates a remote service or connection failure.",
        "The external dependency responds successfully or the limitation is reported.",
    ),
    "unknown_failure": (
        "collect_failure_details", "Collect the exact error, relevant logs, and the failing input before retrying.",
        "Available evidence does not establish a more specific cause.",
        "Additional evidence narrows the diagnosis without presuming a cause.",
    ),
}


def recommend(category, evidence, failed_strategy_ids=()):
    strategy_id, action, reason, expected = _GUIDANCE[category]
    if strategy_id in set(failed_strategy_ids):
        return []
    explicit = [item for item in evidence if item.startswith(("Error:", "Auditor:", "Execution:"))]
    return [RecoveryRecommendation(
        strategy_id=strategy_id,
        action=action,
        reason=reason,
        evidence=explicit[:3] or evidence[:2],
        expected_outcome=expected,
        risk_level="low",
        confidence=0.75 if category != "unknown_failure" else 0.35,
        approval_required=False,
    )]
