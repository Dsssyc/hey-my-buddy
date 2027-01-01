"""Schema 52 folds historical Worker requests into one action text."""
from __future__ import annotations

import json
import sqlite3


_OLD_FIELDS = ("summary", "attempted", "neededWork", "expectedArtifacts", "acceptance")


def _items(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    return []


def _action_text(summary: str, payload: dict) -> str:
    """Project every distinct old request fact without changing the sealed turn."""
    seen: set[str] = set()
    paragraphs: list[str] = []

    def distinct(value: object) -> list[str]:
        result = []
        for item in _items(value):
            if item.strip() and item not in seen:
                seen.add(item)
                result.append(item)
        return result

    paragraphs.extend(distinct(summary))
    paragraphs.extend(distinct(payload.get("summary")))
    for key, label in (
        ("neededWork", "Needed work"),
        ("attempted", "Attempted"),
        ("expectedArtifacts", "Expected artifacts"),
        ("acceptance", "Acceptance"),
    ):
        values = distinct(payload.get(key))
        if values:
            paragraphs.append(f"{label}:\n" + "\n".join(f"- {item}" for item in values))
    return "\n\n".join(paragraphs)


def upgrade(connection: sqlite3.Connection) -> None:
    """Convert active Worker request rows inside the installer's transaction."""
    rows = connection.execute(
        "SELECT request_id,summary,payload_json FROM workflow_requests WHERE summary IS NOT NULL"
    ).fetchall()
    for request_id, summary, payload_json in rows:
        payload = json.loads(payload_json)
        action = _action_text(summary, payload)
        retained = {key: value for key, value in payload.items() if key not in _OLD_FIELDS}
        connection.execute(
            "UPDATE workflow_requests SET summary=?,payload_json=? WHERE request_id=?",
            (action, json.dumps(retained, ensure_ascii=False, sort_keys=True, separators=(",", ":")), request_id),
        )
    connection.execute("UPDATE meta SET value='52' WHERE key='schema_version'")
