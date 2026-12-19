"""Durable terminal cancellation of a stopped micro task."""
from __future__ import annotations

from ...protocol.reasons import reason_from_json


def current(connection, run):
    if run["state"] != "cancelled":
        return None
    return connection.execute(
        "SELECT * FROM workflow_cancellations WHERE run_id=?", (run["run_id"],)
    ).fetchone()


def view(row):
    if row is None:
        return None
    return {"cancellationId": row["cancellation_id"], "attemptId": row["attempt_id"],
            "executionStatus": row["execution_status"], "note": row["note"],
            "reason": reason_from_json(row["reason_code"], row["reason_params_json"]),
            "artifactId": row["artifact_id"],
            "actor": {"role": row["actor_role"], **({"id": row["actor_id"]} if row["actor_id"] is not None else {})}, "createdAt": row["created_at"]}
