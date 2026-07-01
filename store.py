"""Content decision store for Provenance Guard.

The audit log is append-only history; this store holds the CURRENT state of each
piece of content keyed by content_id, so /appeal can look a decision up and
update its status. Persisted as a single JSON file for simplicity.
"""

import json
import os

STORE_PATH = os.path.join(os.path.dirname(__file__), "content_store.json")


def _read():
    if not os.path.exists(STORE_PATH):
        return {}
    with open(STORE_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def _write(data):
    with open(STORE_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def save_decision(record):
    """Store/replace the current decision for record['content_id']."""
    data = _read()
    data[record["content_id"]] = record
    _write(data)
    return record


def get_decision(content_id):
    """Return the stored decision dict, or None if unknown."""
    return _read().get(content_id)


def update_status(content_id, status, appeal=None):
    """Set a content's status; optionally attach the appeal. Returns the record
    or None if the content_id is unknown."""
    data = _read()
    record = data.get(content_id)
    if record is None:
        return None
    record["status"] = status
    if appeal is not None:
        record.setdefault("appeals", []).append(appeal)
    _write(data)
    return record
