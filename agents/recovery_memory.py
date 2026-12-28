"""Persistent, locally matched recovery experience for the MEA agent."""
import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path


_WORD = re.compile(r"[a-z]{3,}")
_IDENTIFIER = re.compile(r"\b(?:fact-\d+|k\d+-[0-9a-f]+|step-\d+)\b", re.I)
_STOP_WORDS = {
    "about", "after", "again", "also", "and", "are", "because", "been",
    "before", "being", "but", "can", "could", "does", "during", "each",
    "exact", "for", "from", "have", "into", "its", "last", "missing",
    "more", "must", "only", "other", "previous", "should", "than", "that",
    "their", "then", "there", "these", "this", "those", "through", "under",
    "was", "were", "what", "when", "where", "which", "while", "with", "would",
    "no", "such",
}
_INSTRUCTIONS = {
    "file_access": (
        "For a missing input file, use the filename required by the current task "
        "and locate it within the current task's available input/workspace folders. "
        "Use the discovered path for this task, and do not reuse another task's "
        "filename or path. If no matching file exists, report that input is needed."
    ),
    "connection_refused": (
        "For a refused database connection, check the current task's configured "
        "host, port, and service availability. Do not assume another task's "
        "database settings or claim records were retrieved without evidence."
    ),
    "acceptance_rejection": (
        "Treat the Auditor's last rejection as a checklist. Correct the stated "
        "deficiency and explicitly satisfy every acceptance criterion; do not "
        "claim success without producing the required evidence."
    ),
    "content_rejection": (
        "Correct the content-check issue described by the Auditor. Keep the "
        "requested language and constraints, and verify the revised output "
        "against every acceptance criterion."
    ),
    "dependency_block": (
        "Do not invent missing prerequisite evidence. Use only verified "
        "dependency facts, and produce the evidence required by this step."
    ),
    "integrity_failure": (
        "Resolve the reported integrity or artifact issue. Make the deliverable "
        "consistent with the permitted step output and verify it against the "
        "acceptance criteria."
    ),
    "executor_failure": (
        "Retry the requested work directly, addressing the reported execution "
        "failure while keeping the result within the step's acceptance criteria."
    ),
    "timeout": (
        "Retry with a concise, direct response that completes the requested "
        "step and meets its acceptance criteria without unnecessary work."
    ),
}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _tokens(text):
    cleaned = _IDENTIFIER.sub(" ", str(text).lower())
    return {word for word in _WORD.findall(cleaned) if word not in _STOP_WORDS}


def _similarity(left, right):
    a, b = _tokens(left), _tokens(right)
    return len(a & b) / len(a | b) if a and b else 0.0


def classify_failure(result, audit):
    """Classify a rejected attempt from observable execution and audit evidence."""
    evidence = audit.get("evidence", {})
    error_type = str(result.get("error_type", "")).lower()
    error_message = str(result.get("error_message") or result.get("message") or "").lower()
    if result.get("timeout") or "timeout" in error_type:
        return "timeout"
    if "filenotfounderror" in error_type or "no such file" in error_message:
        return "file_access"
    if "connectionrefusederror" in error_type or "connection refused" in error_message:
        return "connection_refused"
    if audit.get("integrity", evidence.get("integrity", "clean")) != "clean":
        return "integrity_failure"
    if audit.get("status", evidence.get("status")) == "blocked":
        return "dependency_block"
    if evidence.get("content_check"):
        return "content_rejection"
    if not result.get("success") or not result.get("output", "").strip():
        return "executor_failure"
    return "acceptance_rejection"


def describe_failure(goal, step, result, audit):
    """Return bounded, reusable failure context without storing a full prompt/output."""
    category = classify_failure(result, audit)
    exception = " ".join(filter(None, (
        str(result.get("error_type", "")).strip(),
        str(result.get("error_message", "")).strip(),
    )))
    audit_reason = " ".join(str(audit.get("reason", "")).split())
    reason = " ".join(part for part in (exception, audit_reason) if part)
    if not reason:
        reason = " ".join(str(result.get("message") or "Execution rejected").split())
    signature = " ".join(sorted(_tokens(reason))) or category
    context = " ".join(
        str(value).strip()
        for value in (goal, step.get("description", ""))
        if str(value).strip()
    )[:400]
    key = hashlib.sha256(
        f"{category}|{signature}|{context.lower()}".encode("utf-8")
    ).hexdigest()[:20]
    return {
        "failure_key": key,
        "failure_category": category,
        "error_signature": signature[:240],
        "failure_description": reason[:300],
        "task_context": context,
    }


class RecoveryMemory:
    """JSON-backed collection of independently verified recovery experiences."""

    def __init__(self, path, similarity_threshold=0.42):
        if not 0 <= similarity_threshold <= 1:
            raise ValueError("similarity_threshold must be between 0 and 1")
        self.path = Path(path)
        self.similarity_threshold = similarity_threshold

    def _read(self):
        if not self.path.exists():
            return {"version": 1, "experiences": []}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            raise ValueError(f"Invalid or unreadable recovery memory: {exc}") from exc
        if (not isinstance(data, dict) or data.get("version") != 1
                or not isinstance(data.get("experiences"), list)):
            raise ValueError("Invalid recovery memory format")
        return data

    def _write(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(self.path.suffix + ".tmp")
        with temp.open("w", encoding="utf-8") as file:
            file.write(json.dumps(data, indent=2, ensure_ascii=False))
            file.flush()
            os.fsync(file.fileno())
        for attempt in range(8):
            try:
                temp.replace(self.path)
                return
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def experiences(self):
        return list(self._read()["experiences"])

    @staticmethod
    def strategy_for(failure):
        category = failure["failure_category"]
        if category not in _INSTRUCTIONS:
            category = "acceptance_rejection"
        return {
            "strategy_id": failure["failure_category"],
            "recovery_instructions": _INSTRUCTIONS.get(
                category, _INSTRUCTIONS["acceptance_rejection"]),
        }

    def retrieve(self, failure, exclude_ids=()):
        """Return the best compatible experience, or None when evidence is weak."""
        excluded = set(exclude_ids)
        ranked = []
        for experience in self._read()["experiences"]:
            if (experience["id"] in excluded
                    or experience["failure_category"] != failure["failure_category"]
                    or experience["strategy_id"] != failure["failure_category"]
                    or not str(experience.get("recovery_instructions", "")).strip()):
                continue
            unsuccessful = experience.get("unsuccessful_reuses", 0)
            successful = experience.get("successful_reuses", 0)
            if unsuccessful >= 2 and successful == 0:
                continue
            score = (
                0.4 * (experience["failure_category"] == failure["failure_category"])
                + 0.3 * _similarity(experience["error_signature"], failure["error_signature"])
                + 0.2 * _similarity(experience["failure_description"],
                                    failure["failure_description"])
                + 0.1 * _similarity(experience["task_context"], failure["task_context"])
            )
            if score < self.similarity_threshold:
                continue
            reliability = (successful + 1) / (successful + unsuccessful + 2)
            ranked.append((score * (0.7 + 0.3 * reliability), score, experience))
        if not ranked:
            return None
        _, score, experience = max(ranked, key=lambda row: (row[0], row[1], row[2]["id"]))
        instructions = (
            experience["recovery_instructions"]
            + "\nApply this guidance to the current rejection: "
            + str(failure.get("failure_description", ""))[:240]
        )
        return {
            "experience_id": experience["id"],
            "failure_category": experience["failure_category"],
            "recovery_instructions": instructions,
            "similarity": round(score, 4),
        }

    def learn(self, failure, strategy, verification_evidence):
        """Persist an experience only after a complete, clean Auditor verification."""
        if (not verification_evidence.get("verified")
                or verification_evidence.get("status") != "complete"
                or verification_evidence.get("integrity") != "clean"):
            raise ValueError("Only complete, clean, verified recoveries can be learned")
        strategy_id = strategy["strategy_id"]
        if strategy_id != failure["failure_category"]:
            raise ValueError("Recovery strategy is incompatible with the failure category")
        signature = str(failure["error_signature"])[:240]
        experience_id = hashlib.sha256(
            f"{failure['failure_category']}|{signature}|{strategy_id}".encode("utf-8")
        ).hexdigest()[:20]
        data = self._read()
        experience = next((item for item in data["experiences"]
                           if item["id"] == experience_id), None)
        verification = {
            "verified": True,
            "status": verification_evidence["status"],
            "integrity": verification_evidence["integrity"],
            "reason": str(verification_evidence.get("reason", ""))[:200],
            "at": _now(),
        }
        if experience is None:
            experience = {
                "id": experience_id,
                "failure_category": failure["failure_category"],
                "error_signature": signature,
                "failure_description": str(failure["failure_description"])[:300],
                "task_context": str(failure["task_context"])[:400],
                "strategy_id": strategy_id,
                "recovery_instructions": str(strategy["recovery_instructions"])[:700],
                "verification_evidence": verification,
                "learned_at": _now(),
                "use_count": 0,
                "successful_reuses": 0,
                "unsuccessful_reuses": 0,
            }
            data["experiences"].append(experience)
        else:
            experience["verification_evidence"] = verification
            experience["failure_description"] = str(failure["failure_description"])[:300]
            experience["task_context"] = str(failure["task_context"])[:400]
        self._write(data)
        return experience_id

    def record_reuse_outcome(self, experience_id, verified, verification_evidence):
        """Record one actual strategy reuse and its independent audit outcome."""
        data = self._read()
        experience = next((item for item in data["experiences"]
                           if item["id"] == experience_id), None)
        if experience is None:
            raise KeyError(f"Unknown recovery experience: {experience_id}")
        experience["use_count"] = experience.get("use_count", 0) + 1
        key = "successful_reuses" if verified else "unsuccessful_reuses"
        experience[key] = experience.get(key, 0) + 1
        experience["last_reuse"] = {
            "verified": bool(verified),
            "status": verification_evidence.get("status"),
            "integrity": verification_evidence.get("integrity"),
            "reason": str(verification_evidence.get("reason", ""))[:200],
            "at": _now(),
        }
        self._write(data)

    def summary(self):
        experiences = self._read()["experiences"]
        successful = sum(item.get("successful_reuses", 0) for item in experiences)
        unsuccessful = sum(item.get("unsuccessful_reuses", 0) for item in experiences)
        total = successful + unsuccessful
        return {
            "experience_count": len(experiences),
            "strategy_uses": sum(item.get("use_count", 0) for item in experiences),
            "successful_reuses": successful,
            "unsuccessful_reuses": unsuccessful,
            "success_rate": round(successful / total, 4) if total else 0.0,
        }
