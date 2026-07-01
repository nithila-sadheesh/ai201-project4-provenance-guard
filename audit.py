"""Structured audit log for Provenance Guard.

Every attribution decision (and later, every appeal) appends one JSON object as
a line to audit_log.jsonl. Append-only JSON Lines keeps entries structured and
easy to read back, without a database dependency.
"""

import json
import os
from datetime import datetime, timezone

LOG_PATH = os.path.join(os.path.dirname(__file__), "audit_log.jsonl")


def _now_iso():
    # UTC ISO-8601 with millisecond precision and a trailing Z.
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
        f"{datetime.now(timezone.utc).microsecond // 1000:03d}Z"


def log_entry(entry):
    """Append a dict as one JSON line. Returns the entry (with timestamp)."""
    entry = {"timestamp": _now_iso(), **entry}
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    return entry


def get_log(limit=50):
    """Return the most recent `limit` entries, newest last."""
    if not os.path.exists(LOG_PATH):
        return []
    with open(LOG_PATH, "r", encoding="utf-8") as f:
        lines = [line.strip() for line in f if line.strip()]
    entries = [json.loads(line) for line in lines]
    return entries[-limit:]
