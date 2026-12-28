import re


_CANCELLED = re.compile(r"\b(cancelled|canceled|interrupted|paused|stopped by user)\b", re.I)


def is_eligible_failure(result, audit):
    status = str(result.get("status", "")).lower()
    error_type = str(result.get("error_type") or result.get("exception_type") or "").lower()
    message = str(result.get("error_message") or result.get("message") or "")
    if result.get("cancelled") or result.get("interrupted") or status in {
        "cancelled", "canceled", "interrupted", "paused", "stopped",
    } or any(item in error_type for item in ("keyboardinterrupt", "cancellederror")) \
            or _CANCELLED.search(message):
        return False
    return not audit.get("verified", False)


def classify_failure(result, audit):
    """Return a deterministic category based only on observed errors and audit data."""
    error_type = str(result.get("error_type") or result.get("exception_type") or "").lower()
    message = " ".join(str(result.get("error_message") or result.get("message") or "").lower().split())
    reason = " ".join(str(audit.get("reason", "")).lower().split())
    evidence = audit.get("evidence", {})
    combined = " ".join((error_type, message, reason))

    if not is_eligible_failure(result, audit):
        return None
    if any(token in combined for token in ("modulenotfounderror", "importerror", "no module named")):
        return "dependency_failure"
    if any(token in combined for token in (
        "memoryerror", "out of memory", "disk full", "no space left", "resource exhausted",
    )):
        return "resource_failure"
    if any(token in combined for token in (
        "connectionerror", "connection refused", "connectionreset", "service unavailable",
        "dns", "http 5", "external service",
    )):
        return "external_service_failure"
    if any(token in combined for token in (
        "invalid configuration", "configurationerror", "configparser", "missing configuration",
        "invalid config", "valueerror",
    )):
        return "configuration_failure"
    if any(token in combined for token in (
        "filenotfounderror", "no such file", "invalid path", "file path",
        "jsondecodeerror", "unicode decode", "keyerror", "invalid data",
    )):
        return "data_related_failure"
    if any(token in combined for token in (
        "timeout", "timed out", "timeouterror", "context length", "context window",
        "token limit", "context overflow",
    )):
        return ("context_or_memory_failure" if any(
            item in combined for item in ("context", "token limit")) else "resource_failure")
    if any(token in combined for token in (
        "permissionerror", "oserror", "environmenterror", "environment failure",
        "executable not found",
    )):
        return "environment_failure"
    if any(token in combined for token in ("assertionerror", "syntaxerror", "logical error")):
        return "logical_failure"
    if not result.get("success", True) and error_type in {
        "runtimeerror", "executionerror", "executorerror", "subprocesserror",
        "calledprocesserror",
    }:
        return "execution_failure"
    if audit.get("status", evidence.get("status")) == "blocked":
        return "dependency_failure"
    if audit.get("integrity", evidence.get("integrity", "clean")) != "clean":
        return "verification_failure"
    if audit.get("status") == "incomplete" or audit.get("reason"):
        return "verification_failure"
    if error_type or result.get("error_message"):
        return "unknown_failure"
    if not result.get("success", True) or (
        "output" in result and not str(result.get("output", "")).strip()
    ):
        return "execution_failure"
    return "unknown_failure"
