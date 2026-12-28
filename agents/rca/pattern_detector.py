import re


_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f-]{27,}\b", re.I)
_PATH = re.compile(r"(?:(?:[a-z]:)?[\\/](?:[^\\/\s:]+[\\/])*[^\\/\s:]+)")
_NUMBER = re.compile(r"\b\d+\b")
_SPACE = re.compile(r"\s+")


def normalize_error(text):
    text = _UUID.sub("<id>", str(text).lower())
    text = _PATH.sub("<path>", text)
    text = _NUMBER.sub("<n>", text)
    return _SPACE.sub(" ", text).strip()[:500]


def detect_pattern(category, normalized_error, previous, task_history=()):
    matches = [
        item for item in previous
        if item.get("failure_category") == category
        and item.get("normalized_error") == normalized_error
    ]
    categories = [item.get("failure_category") for item in task_history] + [category]
    recurring_sequence = False
    for width in range(2, min(4, len(categories) // 2) + 1):
        target = categories[-width:]
        if any(categories[start:start + width] == target
               for start in range(len(categories) - width)):
            recurring_sequence = True
            break
    return {
        "recurring": bool(matches),
        "previous_occurrences": len(matches),
        "recurring_sequence": recurring_sequence,
        "sequence": categories[-5:],
    }
