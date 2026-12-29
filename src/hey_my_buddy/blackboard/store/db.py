"""Schema-versioned SQLite storage for the hey-my-buddy blackboard.

One database file owns every authoritative fact: tasks, attempts,
messages, artifacts, events, command receipts and resource claims. Connections are
owned per thread, transactions are short, and no transaction ever spans RPC, a
subprocess, an LLM call or an event wait.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import platform
import secrets
import sqlite3
import sys
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from ...errors import BoardError

ROUTER_SETTINGS_DDL = """CREATE TABLE router_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    default_mode TEXT NOT NULL CHECK (default_mode IN ('fast','review')),
    model_response_wait_seconds INTEGER NOT NULL DEFAULT 60 CHECK (typeof(model_response_wait_seconds)='integer' AND model_response_wait_seconds BETWEEN 1 AND 86400),
    retry_interval_seconds INTEGER NOT NULL CHECK (retry_interval_seconds >= 1)
, maintenance_buddy_id TEXT, maintenance_interval_seconds INTEGER NOT NULL DEFAULT 3600 CHECK (maintenance_interval_seconds >= 1)
, exploration_every INTEGER DEFAULT 5 CHECK (exploration_every IS NULL OR exploration_every >= 2)
, profile_buddy_id TEXT REFERENCES buddies(buddy_id) ON DELETE RESTRICT);"""

SCHEMA_VERSION = 53
DB_FILE = "board.sqlite3"
SECRET_KEY = "capability_secret"
AGENT_TOKEN_VERSION = 1

WORKFLOW_REQUESTS_DDL = """
CREATE TABLE IF NOT EXISTS workflow_requests (
    request_id          TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    turn_id             TEXT,
    attempt_id          TEXT,
    summary             TEXT,
    reason_code         TEXT,
    reason_params_json  TEXT,
    decision_id         TEXT REFERENCES evaluation_decisions(decision_id) ON DELETE RESTRICT,
    payload_json        TEXT NOT NULL,
    state               TEXT NOT NULL CHECK (state IN ('open','resolved','superseded','cancelled')),
    resolution_json     TEXT,
    response_kind       TEXT CHECK (response_kind IN ('continue','resolution')),
    response_id         TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    decided_at          TEXT,
    CHECK ((response_kind IS NULL) = (response_id IS NULL)),
    CHECK (CASE
        WHEN resolution_json IS NULL THEN
            (state IN ('open','superseded','cancelled') AND response_kind IS NULL)
            OR (state='superseded' AND response_kind IS 'continue')
        WHEN json_valid(resolution_json) AND json_type(resolution_json) IS 'object' AND state='resolved' THEN
            CASE WHEN response_kind IS NULL THEN
                json_type(resolution_json,'$.legacy') IS 'true'
                AND json_type(resolution_json,'$.resolution') IS 'object'
                AND json_type(resolution_json,'$.resolution.conflictId') IS 'text'
                AND length(json_extract(resolution_json,'$.resolution.conflictId')) > 0
                AND json_type(resolution_json,'$.resolution.action') IS 'text'
                AND json_extract(resolution_json,'$.resolution.action') IN ('restore','adopt','abandon')
                AND json_type(resolution_json,'$.resolution.state') IS 'text'
                AND json_extract(resolution_json,'$.resolution.state') IN ('open','restored','adopted','abandoned')
                AND json_type(resolution_json,'$.resolution.actor') IS 'object'
                AND json_type(resolution_json,'$.parameters') IS NULL
                AND json_type(resolution_json,'$.result') IS NULL
            ELSE
                json_type(resolution_json,'$.legacy') IS NULL
                AND json_type(resolution_json,'$.resolution') IS NULL
                AND json_type(resolution_json,'$.result') IS 'object'
                AND json_type(resolution_json,'$.result.conflictId') IS 'text'
                AND length(json_extract(resolution_json,'$.result.conflictId')) > 0
                AND json_type(resolution_json,'$.result.state') IS 'text'
                AND json_extract(resolution_json,'$.result.state') IN ('open','restored','adopted','abandoned')
                AND json_type(resolution_json,'$.result.resolvedFingerprint') IS 'text'
                AND length(json_extract(resolution_json,'$.result.resolvedFingerprint')) > 0
                AND (json_type(resolution_json,'$.result.artifactId') IS 'null'
                    OR (json_type(resolution_json,'$.result.artifactId') IS 'text'
                        AND length(json_extract(resolution_json,'$.result.artifactId')) > 0))
                AND CASE
                    WHEN response_kind='resolution' THEN
                        response_id=json_extract(resolution_json,'$.result.conflictId')
                        AND json_type(resolution_json,'$.parameters') IS 'object'
                        AND json_type(resolution_json,'$.parameters.resolution') IS 'text'
                        AND json_extract(resolution_json,'$.parameters.resolution') IN ('restore','adopt','abandon')
                        AND json_type(resolution_json,'$.parameters.observedFingerprint') IS 'text'
                        AND length(json_extract(resolution_json,'$.parameters.observedFingerprint')) > 0
                    WHEN response_kind='continue' THEN
                        json_type(resolution_json,'$.parameters') IS NULL
                    ELSE 0 END
            END
        ELSE 0 END),
    CHECK ((summary IS NOT NULL AND reason_code IS NULL AND reason_params_json IS NULL AND decision_id IS NULL)
        OR (summary IS NULL AND reason_code IS NOT NULL AND reason_params_json IS NOT NULL
            AND json_valid(reason_params_json) AND json_type(reason_params_json)='object')
        OR (summary IS NULL AND reason_code IS NULL AND reason_params_json IS NULL AND decision_id IS NOT NULL))
);
"""

ALLOCATION_REVOCATIONS_DDL = """
CREATE TABLE IF NOT EXISTS allocation_revocations (
    allocation_id TEXT PRIMARY KEY,
    request_id    TEXT NOT NULL,
    revoked_at    TEXT NOT NULL
);
"""

MACRO_TASK_DELETIONS_DDL = """
CREATE TABLE IF NOT EXISTS macro_task_deletions (
    deletion_id      TEXT PRIMARY KEY,
    target_kind      TEXT NOT NULL CHECK (target_kind IN ('macro-task','micro-task-tree')),
    target_id        TEXT NOT NULL,
    UNIQUE(target_kind, target_id)
);
"""
#: Every task state the durable model may hold. See ``docs/board.md`` for the
#: documented transition table; ``store.py`` enforces it.
TASK_STATES = (
    "queued",
    "running",
    "cancelling",
    "completed",
    "interrupted",
    "failed",
    "cancelled",
    "reconciliation-needed",
)
TERMINAL_TASK_STATES = frozenset({"completed", "interrupted", "failed", "cancelled"})

ATTEMPT_STATES = ("starting", "executing", "finalizing", "uncertain", "finished")
ACTIVE_ATTEMPT_STATES = frozenset({"starting", "executing", "finalizing", "uncertain"})

MESSAGE_STATES = ("queued", "claimed", "delivered", "answered", "discarded", "unavailable")
TERMINAL_MESSAGE_STATES = frozenset({"answered", "discarded", "unavailable"})

from ...protocol.stop import TERMINATION_REASONS  # noqa: F401 - shared receipt vocabulary

MESSAGES_DDL = """
CREATE TABLE IF NOT EXISTS messages (
    message_id      TEXT PRIMARY KEY,
    task_id         TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    attempt_id      TEXT REFERENCES attempts(attempt_id) ON DELETE RESTRICT,
    inquiry_id      TEXT NOT NULL,
    direction       TEXT NOT NULL,
    author_role     TEXT,
    author_id       TEXT,
    body            TEXT NOT NULL,
    payload_hash    TEXT NOT NULL,
    state           TEXT NOT NULL
        CHECK (state IN ('queued','claimed','delivered','answered','discarded','unavailable')),
    reason_code     TEXT,
    reason_params_json TEXT,
    delivery_json   TEXT,
    answer_json     TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    revision        INTEGER NOT NULL DEFAULT 1,
    CHECK ((reason_code IS NULL AND reason_params_json IS NULL)
        OR (reason_code IS NOT NULL AND reason_params_json IS NOT NULL
            AND json_valid(reason_params_json) AND json_type(reason_params_json)='object'
            AND state IN ('delivered','unavailable'))),
    CHECK (state != 'unavailable' OR reason_code IS NOT NULL),
    CHECK ((author_role IS NULL AND author_id IS NULL)
        OR (author_role IS NOT NULL AND author_id IS NOT NULL)),
    UNIQUE(task_id, inquiry_id)
);
CREATE INDEX IF NOT EXISTS messages_task_idx ON messages(task_id, created_at);
CREATE INDEX IF NOT EXISTS messages_state_idx ON messages(state);
"""

EVENTS_ROUTER_CLAIMED_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS events_router_claimed_idx
    ON events(json_extract(payload_json, '$.buddyId'), seq)
    WHERE kind='router.claimed';
"""

CORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS "tasks" (
    task_id                 TEXT PRIMARY KEY,
    request_id              TEXT NOT NULL UNIQUE,
    spec_json               TEXT NOT NULL,
    input_fingerprint       TEXT NOT NULL,
    fingerprint_version     INTEGER NOT NULL,
    adapter                 TEXT NOT NULL,
    cwd                     TEXT NOT NULL,
    state                   TEXT NOT NULL
        CHECK (state IN ('queued','running','cancelling','completed','failed','interrupted','cancelled','reconciliation-needed')),
    queue_reason            TEXT,
    revision                INTEGER NOT NULL,
    selected_attempt_id     TEXT,
    active_attempt_id       TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    accepted_at             TEXT,
    acceptance_note         TEXT,
    review_rejected_at      TEXT,
    review_rejection_note   TEXT,
    CHECK ((adapter='decision' AND json_extract(spec_json,'$.expectedSeconds') IS NULL)
        OR (adapter!='decision' AND json_type(spec_json,'$.expectedSeconds') IS 'integer'
            AND json_extract(spec_json,'$.expectedSeconds') > 0)),
    -- A running task's reason lives on its active attempt row; the task's own
    -- reason is the queued writer's fact and never coexists with an attempt.
    CHECK (active_attempt_id IS NULL OR queue_reason IS NULL),
    CHECK (queue_reason IS NULL OR queue_reason NOT IN ('attempt-uncertain-after-restart','execution-connection-unknown','harness-probe-unknown','router-input-unknown'))
);
CREATE INDEX IF NOT EXISTS tasks_state_idx ON tasks(state, created_at);

CREATE TABLE attempts (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    attempt_id          TEXT PRIMARY KEY,
    task_id             TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    generation          INTEGER NOT NULL,
    nonce_verifier      TEXT NOT NULL,
    execution_state     TEXT NOT NULL
        CHECK (execution_state IN ('starting','executing','finalizing','uncertain','finished')),
    ownership           TEXT NOT NULL DEFAULT 'owned' CHECK (ownership IN ('owned','uncertain')),
    -- The attempt's own waiting facts, each owned by exactly one writer: the
    -- connection reason while the execution's liveness is unresolved, an unknown
    -- harness probe observed before or without a reconnect, and the Router's
    -- control wait. A restart-marked uncertain attempt and a live-session
    -- disconnect are distinguished by the reason itself.
    connection_reason TEXT CHECK (connection_reason IN ('attempt-uncertain-after-restart','execution-connection-unknown')),
    probe_unknown     INTEGER NOT NULL DEFAULT 0 CHECK (probe_unknown IN (0,1)),
    waiting_reason    TEXT CHECK (waiting_reason IN ('router-input-unknown')),
    -- The monotone barrier of the execution's waiting hints: every hint carries
    -- a per-attempt sequence, and only a higher one rewrites waiting_reason,
    -- so a late replay of an older dispatch cannot revive a cleared wait.
    waiting_hint_seq  INTEGER NOT NULL DEFAULT 0 CHECK (waiting_hint_seq >= 0),
    -- Frozen at admission for the attempt's own recorded session file.
    session_group_id   TEXT,
    runtime_identity    TEXT,
    adapter             TEXT NOT NULL,
    -- Frozen model-service identity (harness/provider/model, no effort dimension).
    -- Written once by the claim transaction that resolved it and never updated
    -- afterwards, so a historical or shutdown-uncertain attempt can never change
    -- which model service's concurrency slot it occupies. NULL for model-less work
    -- (commands) which counts only against the machine-wide ceiling.
    model_harness       TEXT,
    model_provider      TEXT,
    model_model         TEXT,
    model_id            TEXT REFERENCES models(model_id) ON DELETE RESTRICT,
    result_json         TEXT,
    result_form         TEXT CHECK (result_form IN ('archived-report-v1','current-report-v2')),
    shutdown_confirmed  INTEGER NOT NULL DEFAULT 0,
    cancel_requested_at TEXT,
    stop_initiator      TEXT CHECK (stop_initiator IN ('host','lead','console','service','unknown','node-owner')),
    stop_purpose        TEXT CHECK (stop_purpose IN ('pause','end')),
    grace_deadline      TEXT,
    force_reason        TEXT,
    force_requested_at  TEXT,
    identity_confirmed_at TEXT,
    cleanup_pending     INTEGER NOT NULL DEFAULT 0 CHECK (cleanup_pending IN (0,1)),
    started_at          TEXT,
    finished_at         TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    revision            INTEGER NOT NULL DEFAULT 1,
    CHECK ((result_json IS NULL AND result_form IS NULL)
        OR (result_json IS NOT NULL AND result_form IS NOT NULL)),
    -- The connection reason names why a still-running attempt is uncertain: it
    -- is bound to execution_state, not ownership, because a finished attempt may
    -- keep its historical uncertain ownership, and a committed result ends every
    -- live connection question without proving a stop.
    CHECK ((execution_state='uncertain' AND result_json IS NULL AND connection_reason IS NOT NULL)
        OR ((execution_state!='uncertain' OR result_json IS NOT NULL) AND connection_reason IS NULL)),
    -- Receiving a receipt settles every wait: no probe flag or Router wait may
    -- survive into finalizing, finished or a committed result.
    CHECK ((execution_state NOT IN ('finalizing','finished') AND result_json IS NULL)
        OR (probe_unknown = 0 AND waiting_reason IS NULL)),
    UNIQUE(task_id, generation)
);
-- Relational guarantee of the documented invariant: at most one effective active
-- attempt per task. An unconfirmed (uncertain) attempt keeps its slot, so a
-- replacement cannot be created while a survivor may still be running.
CREATE UNIQUE INDEX attempts_effective_unique ON attempts(task_id)
    WHERE execution_state IN ('starting','executing','finalizing','uncertain');
CREATE INDEX attempts_active_idx ON attempts(execution_state);
CREATE INDEX attempts_model_service_idx
    ON attempts(node_id, model_harness, model_provider, model_model) WHERE model_model IS NOT NULL;
"""

MODEL_IDENTITY_SCHEMA = """
CREATE TABLE IF NOT EXISTS models (
    model_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL
);
CREATE TABLE model_correspondences (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    correspondence_id TEXT PRIMARY KEY,
    harness TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    model_id TEXT NOT NULL REFERENCES models(model_id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('same-name','profile','user')),
    evidence_url TEXT,
    evidence_date TEXT,
    CHECK ((source='profile' AND evidence_url IS NOT NULL AND evidence_url <> '' AND evidence_date IS NOT NULL AND evidence_date <> '')
        OR (source!='profile' AND evidence_url IS NULL AND evidence_date IS NULL))
);
CREATE INDEX model_correspondences_service_idx
    ON model_correspondences(node_id, harness, provider, model);
CREATE TRIGGER model_correspondences_no_update BEFORE UPDATE ON model_correspondences
BEGIN SELECT RAISE(ABORT, 'model correspondence rows cannot be updated; undo deletes the latest change'); END;
CREATE TRIGGER model_correspondences_delete_latest_only BEFORE DELETE ON model_correspondences
WHEN NOT EXISTS(SELECT 1 FROM model_correspondences h
                WHERE h.node_id=OLD.node_id AND h.harness=OLD.harness AND h.provider=OLD.provider
                  AND h.model=OLD.model AND h.rowid<OLD.rowid)
    OR EXISTS(SELECT 1 FROM model_correspondences h
                WHERE h.node_id=OLD.node_id AND h.harness=OLD.harness AND h.provider=OLD.provider
                  AND h.model=OLD.model AND h.rowid>OLD.rowid)
BEGIN SELECT RAISE(ABORT, 'model correspondences only delete the latest change of a service'); END;
CREATE TABLE IF NOT EXISTS profile_runs (
    profile_run_id TEXT PRIMARY KEY,
    model_id TEXT NOT NULL REFERENCES models(model_id) ON DELETE RESTRICT,
    buddy_id TEXT NOT NULL REFERENCES buddies(buddy_id) ON DELETE RESTRICT,
    task_id TEXT NOT NULL UNIQUE REFERENCES tasks(task_id) ON DELETE RESTRICT,
    state TEXT NOT NULL CHECK (state IN ('running','completed','failed')),
    reason_code TEXT,
    reason_params_json TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    correction_rounds INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(correction_rounds)='integer' AND correction_rounds >= 0),
    usage_json TEXT CHECK (usage_json IS NULL OR (json_valid(usage_json) AND json_type(usage_json)='object')),
    CHECK ((state='running') = (finished_at IS NULL)),
    CHECK ((reason_code IS NULL AND reason_params_json IS NULL)
        OR (reason_code IS NOT NULL AND reason_params_json IS NOT NULL
            AND json_valid(reason_params_json) AND json_type(reason_params_json)='object')),
    CHECK (state!='failed' OR reason_code IS NOT NULL),
    CHECK (finished_at IS NULL OR finished_at >= started_at)
);
CREATE TABLE IF NOT EXISTS model_profiles (
    model_id TEXT PRIMARY KEY REFERENCES models(model_id) ON DELETE RESTRICT,
    positioning TEXT NOT NULL,
    built_at TEXT NOT NULL,
    profile_run_id TEXT NOT NULL REFERENCES profile_runs(profile_run_id) ON DELETE RESTRICT
);
CREATE TABLE IF NOT EXISTS model_profile_claims (
    model_id TEXT NOT NULL REFERENCES model_profiles(model_id) ON DELETE RESTRICT,
    ordinal INTEGER NOT NULL CHECK (typeof(ordinal)='integer' AND ordinal >= 0),
    polarity TEXT NOT NULL CHECK (polarity IN ('strength','weakness')),
    claim TEXT NOT NULL,
    source_url TEXT NOT NULL,
    source_date TEXT NOT NULL,
    source_kind TEXT NOT NULL CHECK (source_kind IN ('vendor','third-party')),
    PRIMARY KEY (model_id, ordinal)
);
"""

#: One row per recorded execution root. POSIX roots carry their boot session and
#: session-leader PID with no Job; Windows roots carry the exclusively created
#: root Job with no boot identifier.
ATTEMPT_PROCESS_IDENTITIES_DDL = """
CREATE TABLE IF NOT EXISTS "attempt_process_identities" (
    attempt_id          TEXT PRIMARY KEY REFERENCES attempts(attempt_id) ON DELETE RESTRICT,
    boot_id             TEXT,
    root_pid            INTEGER NOT NULL CHECK (root_pid > 0),
    root_started_at     INTEGER NOT NULL CHECK (root_started_at > 0),
    job_name            TEXT,
    CHECK ((boot_id IS NOT NULL AND job_name IS NULL)
        OR (boot_id IS NULL AND job_name IS NOT NULL))
);
"""

ATTEMPT_RECEIVED_RECEIPTS_DDL = """
CREATE TABLE IF NOT EXISTS attempt_received_receipts (
    attempt_id          TEXT PRIMARY KEY REFERENCES attempts(attempt_id) ON DELETE RESTRICT,
    sha256              TEXT NOT NULL
);
"""

CORE_SCHEMA_TAIL = """

CREATE TABLE IF NOT EXISTS attempt_interruptions (
    attempt_id          TEXT PRIMARY KEY REFERENCES attempts(attempt_id) ON DELETE RESTRICT,
    evidence_kind       TEXT NOT NULL CHECK (evidence_kind IN ('boot-changed','identity-absent','orphan-stopped')),
    state               TEXT NOT NULL CHECK (state IN ('sealing','settled')),
    seal_error          TEXT
);

CREATE TABLE IF NOT EXISTS attempt_shutdown_evidence (
    attempt_id          TEXT PRIMARY KEY REFERENCES attempts(attempt_id) ON DELETE RESTRICT,
    evidence_kind       TEXT NOT NULL,
    detail_json         TEXT NOT NULL,
    observed_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS execution_issues (
    attempt_id          TEXT NOT NULL REFERENCES attempts(attempt_id) ON DELETE RESTRICT,
    stage               TEXT NOT NULL,
    code                TEXT NOT NULL,
    message             TEXT NOT NULL,
    observed_at         TEXT NOT NULL,
    occurrence_seq      INTEGER NOT NULL UNIQUE REFERENCES events(seq) ON DELETE RESTRICT,
    PRIMARY KEY (attempt_id, stage)
);

CREATE TABLE IF NOT EXISTS service_issues (
    stage               TEXT PRIMARY KEY,
    code                TEXT NOT NULL,
    message             TEXT NOT NULL,
    observed_at         TEXT NOT NULL,
    occurrence_seq      INTEGER NOT NULL UNIQUE REFERENCES events(seq) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id     TEXT PRIMARY KEY,
    task_id         TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    attempt_id      TEXT REFERENCES attempts(attempt_id) ON DELETE RESTRICT,
    kind            TEXT NOT NULL,
    location        TEXT NOT NULL,
    content_hash    TEXT NOT NULL,
    size_bytes      INTEGER NOT NULL,
    verified        INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    UNIQUE(attempt_id, location, content_hash)
);
CREATE INDEX IF NOT EXISTS artifacts_task_idx ON artifacts(task_id);

CREATE TABLE IF NOT EXISTS events (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT REFERENCES tasks(task_id) ON DELETE RESTRICT,
    attempt_id   TEXT,
    revision     INTEGER,
    kind         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    actor_role   TEXT,
    actor_id     TEXT,
    created_at   TEXT NOT NULL,
    CHECK ((actor_role IS NULL AND actor_id IS NULL)
        OR actor_role='host'
        OR (actor_role IS NOT NULL AND actor_role!='host' AND actor_id IS NOT NULL)),
    CHECK (actor_role IS NULL OR actor_role IN ('host','lead','console','service','workflow','bridge'))
);
CREATE INDEX IF NOT EXISTS events_task_idx ON events(task_id, seq);
CREATE INDEX IF NOT EXISTS events_issue_occurrences_idx
    ON events(kind, attempt_id, json_extract(payload_json, '$.stage'), seq)
    WHERE kind='execution.issue' OR kind='service.issue'
    OR kind='execution.issue_updated' OR kind='service.issue_updated';
CREATE INDEX IF NOT EXISTS events_decision_status_idx ON events(kind, seq DESC)
    WHERE kind IN ('decision.completed','decision.failed','decision.needs_host','decision.cancelled');

CREATE TABLE IF NOT EXISTS commands (
    command_id      TEXT PRIMARY KEY,
    task_id         TEXT,
    attempt_id      TEXT,
    kind            TEXT NOT NULL,
    request_hash    TEXT NOT NULL,
    response_json   TEXT NOT NULL,
    subject         TEXT
);

CREATE TABLE IF NOT EXISTS resource_claims (
    claim_id    TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    attempt_id  TEXT,
    resource    TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind='cwd'),
    state       TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    UNIQUE(task_id, resource)
);
CREATE INDEX IF NOT EXISTS resource_claims_state_idx ON resource_claims(state);

-- One bounded latest activity projection per attempt. It is a projection, not a
-- history: a native controller publishes phase/tool/waiting observations through
-- the attempt-private sidecar, the Worker forwards them, and the newest monotone
-- receipt replaces the previous row. The row is bound to the attempt generation and
-- is never inherited by a replacement attempt.
CREATE TABLE IF NOT EXISTS attempt_activity (
    attempt_id     TEXT PRIMARY KEY REFERENCES attempts(attempt_id) ON DELETE RESTRICT,
    task_id        TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    activity_json  TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS attempt_activity_task_idx ON attempt_activity(task_id, updated_at);
"""

#: Published settings and discovery/decision history.
EVALUATION_DECISIONS_DDL = """
CREATE TABLE IF NOT EXISTS evaluation_decisions (
    decision_id       TEXT PRIMARY KEY,
    status            TEXT NOT NULL,
    buddy_id        TEXT,
    reason_code       TEXT,
    reason_params_json TEXT,
    note              TEXT,
    created_at        TEXT NOT NULL,
    CHECK ((reason_code IS NULL AND reason_params_json IS NULL)
        OR (reason_code IS NOT NULL AND reason_params_json IS NOT NULL
            AND json_valid(reason_params_json) AND json_type(reason_params_json)='object'))
);
"""

DECISION_REQUESTS_DDL = """
CREATE TABLE IF NOT EXISTS decision_requests (
    decision_id            TEXT PRIMARY KEY REFERENCES evaluation_decisions(decision_id) ON DELETE RESTRICT,
    request_id             TEXT NOT NULL UNIQUE,
    input_fingerprint      TEXT NOT NULL,
    task_id                TEXT,
    attempt_id             TEXT,
    generation             INTEGER,
    selected_json          TEXT,
    output_json            TEXT,
    requested_json         TEXT NOT NULL DEFAULT '{}',
    request_form           TEXT NOT NULL DEFAULT 'manifest-reference-v2'
        CHECK (request_form IN ('archived-inline-v1','manifest-reference-v2')),
    updated_at             TEXT NOT NULL
);
"""

CONCURRENCY_GROUPS_DDL = """
CREATE TABLE concurrency_groups (
    group_id TEXT PRIMARY KEY CHECK (length(trim(group_id)) > 0),
    name TEXT NOT NULL UNIQUE CHECK (length(trim(name)) > 0),
    default_key TEXT UNIQUE,
    concurrency_limit INTEGER CHECK (concurrency_limit >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

COOLING_GROUPS_DDL = """
CREATE TABLE cooling_groups (
    group_id TEXT PRIMARY KEY CHECK (length(trim(group_id)) > 0),
    name TEXT NOT NULL UNIQUE CHECK (length(trim(name)) > 0),
    consecutive_rejections INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_rejections >= 0),
    cooling_until TEXT,
    last_rejected_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((consecutive_rejections = 0 AND cooling_until IS NULL AND last_rejected_at IS NULL)
        OR (consecutive_rejections > 0 AND last_rejected_at IS NOT NULL))
);
"""

MODEL_SERVICES_DDL = """
CREATE TABLE model_services (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    harness           TEXT NOT NULL,
    provider          TEXT NOT NULL,
    model             TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    context_window INTEGER,
    input_modalities_json TEXT NOT NULL DEFAULT '[]',
    unavailable_code TEXT,
    unavailable_params_json TEXT,
    unavailable_content TEXT,
    pending_since TEXT,
    confirmed_absent_at TEXT,
    concurrency_group_id TEXT NOT NULL REFERENCES concurrency_groups(group_id) ON DELETE RESTRICT,
    cooling_group_id TEXT REFERENCES cooling_groups(group_id) ON DELETE SET NULL,
    source_sequence INTEGER,
    CHECK ((unavailable_code IS NULL) = (unavailable_params_json IS NULL)),
    PRIMARY KEY (node_id, harness, provider, model)
);
"""

MODEL_SERVICE_COOLING_DDL = """
CREATE TABLE model_service_cooling (
    node_id TEXT NOT NULL,
    harness TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    consecutive_rejections INTEGER NOT NULL CHECK (consecutive_rejections > 0),
    cooling_until TEXT,
    last_rejected_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (node_id, harness, provider, model),
    FOREIGN KEY (node_id, harness, provider, model)
        REFERENCES model_services(node_id, harness, provider, model) ON DELETE CASCADE
);
"""

EVALUATION_TABLES = (
    """
CREATE TABLE catalog_current (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    harness TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    status TEXT NOT NULL,
    reason TEXT,
    content TEXT,
    updated_at TEXT NOT NULL,
    read_at TEXT,
    account_status TEXT NOT NULL DEFAULT 'unknown',
    PRIMARY KEY (node_id, harness)
);
""",
    """
CREATE TABLE buddies (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    buddy_id          TEXT PRIMARY KEY,
    alias             TEXT,
    harness             TEXT NOT NULL,
    provider            TEXT NOT NULL,
    model               TEXT NOT NULL,
    effort              TEXT NOT NULL,
    effort_rank         INTEGER NOT NULL DEFAULT 0,
    retired             INTEGER NOT NULL DEFAULT 0,
    enabled             INTEGER NOT NULL DEFAULT 1,
    UNIQUE (node_id, harness, provider, model, effort),
    FOREIGN KEY (node_id, harness, provider, model)
        REFERENCES model_services(node_id, harness, provider, model) ON DELETE RESTRICT
);
""",
    """
CREATE INDEX buddies_harness_idx ON buddies(node_id, harness, buddy_id);
""",
    CONCURRENCY_GROUPS_DDL,
    COOLING_GROUPS_DDL,
    MODEL_SERVICES_DDL,
    MODEL_SERVICE_COOLING_DDL,
    "CREATE INDEX model_services_concurrency_group_idx ON model_services(concurrency_group_id);",
    "CREATE INDEX model_services_cooling_group_idx ON model_services(cooling_group_id) WHERE cooling_group_id IS NOT NULL;",
    """
CREATE TABLE IF NOT EXISTS evaluation_preferences (
    buddy_id        TEXT PRIMARY KEY REFERENCES buddies(buddy_id) ON DELETE RESTRICT,
    mode              TEXT NOT NULL CHECK (mode IN ('prefer','pin','exclude')),
    note              TEXT
);
CREATE INDEX IF NOT EXISTS evaluation_preferences_mode_idx ON evaluation_preferences(mode, buddy_id);
""",
    EVALUATION_DECISIONS_DDL,
    # Extended decision state. ``evaluation_decisions`` stays the bounded public
    # history row the console reads. This table preserves the request and
    # routing evidence for detailed review.
    DECISION_REQUESTS_DDL,
    """
CREATE INDEX IF NOT EXISTS decision_requests_task_idx ON decision_requests(task_id);
""",
    """
CREATE INDEX IF NOT EXISTS evaluation_decisions_created_idx
    ON evaluation_decisions(created_at, decision_id);
""",
)

EVALUATION_SCHEMA = "\n".join(EVALUATION_TABLES)

WORKFLOW_TURNS_DDL = """
CREATE TABLE IF NOT EXISTS workflow_turns (
    turn_id             TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    attempt_id          TEXT REFERENCES attempts(attempt_id) ON DELETE RESTRICT,
    generation          INTEGER,
    turn_index          INTEGER NOT NULL,
    resume_mode         TEXT NOT NULL
        CHECK (resume_mode IN ('initial','reconstructed-new-session','native-session')),
    previous_session_id TEXT,
    input_json          TEXT NOT NULL,
    workspace_id        TEXT,
    workspace_manifest_sha256 TEXT,
    response_kind       TEXT,
    response_id         TEXT,
    -- Frozen access for this turn, independent of later run intent changes.
    access              TEXT NOT NULL CHECK (access IN ('read','write','full')),
    -- Only an explicit full turn carries the Host's one-line note.
    access_note         TEXT,
    expected_seconds    INTEGER NOT NULL CHECK (expected_seconds > 0),
    state               TEXT NOT NULL CHECK (state IN ('prepared','running','returned','failed','interrupted','rejected')),
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    CHECK ((response_kind IS NULL) = (response_id IS NULL)),
    CHECK (response_kind IS NULL OR response_kind='continue'),
    CHECK ((access='full') = (access_note IS NOT NULL)),
    CHECK ((json_extract(input_json,'$.version') IS 5
            AND json_extract(input_json,'$.executionWorkspace.kind') IS 'none'
            AND workspace_id IS NULL AND workspace_manifest_sha256 IS NULL)
        OR (json_type(input_json,'$.version') IS 'integer'
            AND json_extract(input_json,'$.version') IS 6
            AND COALESCE(json_extract(input_json,'$.executionWorkspace.kind') IN ('scratch','macro'), 0)
            AND workspace_id IS NOT NULL
            AND json_extract(input_json,'$.executionWorkspace.workspaceId') IS workspace_id
            AND workspace_manifest_sha256 IS NULL)
        OR (json_type(input_json,'$.version') IS 'integer'
            AND json_extract(input_json,'$.version') BETWEEN 1 AND 4
            AND workspace_id IS NOT NULL AND workspace_manifest_sha256 IS NOT NULL)),
    UNIQUE(run_id, turn_index)
);
"""

#: Current micro-task productivity workflow tables. A micro-task run is the existing
#: logical task (``run_id`` = ``task_id``) plus durable turn, request,
#: continuation, workspace-reservation, pinned-artifact and attempt-scoped
#: credential records.
WORKFLOW_RUNS_DDL = """
CREATE TABLE workflow_runs (
    target_node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    run_id                  TEXT PRIMARY KEY REFERENCES tasks(task_id) ON DELETE RESTRICT,
    macro_task_id            TEXT REFERENCES macro_tasks(macro_task_id) ON DELETE RESTRICT,
    standalone_project_id    TEXT REFERENCES projects(project_id) ON DELETE RESTRICT,
    project_kind             TEXT NOT NULL CHECK (project_kind IN ('git','folder')),
    checkout                 TEXT NOT NULL CHECK (checkout IN ('existing','worktree','none','scratch','macro')),
    title                   TEXT,
    activity_seq            INTEGER NOT NULL DEFAULT 0,
    activity_at             TEXT,
    creation_key            TEXT,
    buddy_json TEXT,
    buddy_revision INTEGER NOT NULL DEFAULT 0,
    validated_buddy_revision INTEGER,
    current_routing_id      TEXT,
    execution_workspace_json TEXT NOT NULL,
    workspace_id            TEXT,
    workspace_manifest_sha256 TEXT,
    state                   TEXT NOT NULL
        CHECK (state IN ('executing','awaiting-host','waiting-owned','delivered','interrupted','failed','accepted','cancelled')),
    active_request_id       TEXT,
    current_turn_id         TEXT,
    current_attempt_id      TEXT,
    continuation_count      INTEGER NOT NULL DEFAULT 0,
    final_artifact_id       TEXT,
    final_attempt_id        TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    delegation_authority INTEGER NOT NULL DEFAULT 0 CHECK (delegation_authority IN (0,1)),
    CHECK ((macro_task_id IS NULL AND standalone_project_id IS NOT NULL)
        OR (macro_task_id IS NOT NULL AND standalone_project_id IS NULL)),
    CHECK ((checkout='none' AND workspace_id IS NULL AND workspace_manifest_sha256 IS NULL)
        OR (checkout IN ('scratch','macro') AND workspace_manifest_sha256 IS NULL
            AND (checkout='scratch' OR macro_task_id IS NOT NULL)
            AND ((state IN ('accepted','cancelled')) = (workspace_id IS NULL)))
        OR (checkout IN ('existing','worktree') AND project_kind='git' AND
            ((state IN ('accepted','cancelled') AND workspace_id IS NULL AND workspace_manifest_sha256 IS NULL)
            OR (state NOT IN ('accepted','cancelled') AND workspace_id IS NOT NULL AND workspace_manifest_sha256 IS NOT NULL))))
);
"""

WORKFLOW_TABLES = (
    """
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    kind       TEXT NOT NULL CHECK (kind IN ('git','folder')),
    path       TEXT,
    CHECK (kind = 'folder' OR path IS NOT NULL)
);
""",
    """
CREATE TABLE IF NOT EXISTS macro_tasks (
    macro_task_id       TEXT PRIMARY KEY,
    title              TEXT NOT NULL,
    project_id         TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
    project_kind       TEXT NOT NULL CHECK (project_kind IN ('git','folder')),
    project_cwd       TEXT NOT NULL,
    repository_path   TEXT,
    creation_key      TEXT,
    created_at         TEXT NOT NULL,
    activity_seq       INTEGER NOT NULL DEFAULT 0,
    activity_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS macro_tasks_activity_idx ON macro_tasks(activity_seq DESC, macro_task_id DESC);
CREATE INDEX IF NOT EXISTS macro_tasks_project_idx ON macro_tasks(project_id, activity_seq DESC, macro_task_id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS macro_tasks_creation_key_unique ON macro_tasks(creation_key) WHERE creation_key IS NOT NULL;
""",
    """
CREATE TABLE IF NOT EXISTS macro_task_goals (
    macro_task_id TEXT NOT NULL REFERENCES macro_tasks(macro_task_id) ON DELETE CASCADE,
    revision      INTEGER NOT NULL,
    body          TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (macro_task_id, revision)
);
""",
    # The logical micro task and its prepared workspace.
    # The immutable submitted spec and fingerprint live in tasks; continuations
    # record their own effective input in workflow_continuations.
    WORKFLOW_RUNS_DDL,
    """
CREATE TABLE IF NOT EXISTS work_pauses (
    macro_task_id TEXT REFERENCES macro_tasks(macro_task_id) ON DELETE RESTRICT,
    run_id        TEXT REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    paused_at     TEXT NOT NULL,
    CHECK ((macro_task_id IS NULL) <> (run_id IS NULL)),
    UNIQUE (macro_task_id),
    UNIQUE (run_id)
);
""",
    """
CREATE INDEX workflow_runs_state_idx ON workflow_runs(state, updated_at);
CREATE INDEX workflow_runs_macro_task_idx ON workflow_runs(macro_task_id, activity_seq DESC, run_id DESC);
CREATE INDEX workflow_runs_activity_idx ON workflow_runs(activity_seq);
CREATE UNIQUE INDEX workflow_runs_creation_key_unique ON workflow_runs(creation_key) WHERE creation_key IS NOT NULL;
""",
    """
CREATE TABLE IF NOT EXISTS remote_managed_workspaces (
    workspace_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    run_id TEXT REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    macro_task_id TEXT REFERENCES macro_tasks(macro_task_id) ON DELETE RESTRICT,
    state TEXT NOT NULL CHECK (state IN ('active','clearing','cleaned')),
    node_ledger_id TEXT,
    created_at TEXT NOT NULL,
    cleared_at TEXT,
    CHECK ((run_id IS NULL) <> (macro_task_id IS NULL)),
    CHECK ((state = 'cleaned') = (cleared_at IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS remote_managed_workspaces_run_unique
    ON remote_managed_workspaces(node_id, run_id)
    WHERE run_id IS NOT NULL AND state IN ('active','clearing');
CREATE UNIQUE INDEX IF NOT EXISTS remote_managed_workspaces_macro_unique
    ON remote_managed_workspaces(node_id, macro_task_id)
    WHERE macro_task_id IS NOT NULL AND state IN ('active','clearing');
""",
    # Each routing link binds one existing decision task to a run; old
    # links remain auditable and retain their real attempt/stop evidence.
    # exploration is this routing's frozen quota fact: what the routing was
    # allowed and what it did with it, written while the routing runs and never
    # rewritten after it settles.
    """
CREATE TABLE IF NOT EXISTS workflow_routes (
    decision_id         TEXT PRIMARY KEY REFERENCES decision_requests(decision_id) ON DELETE RESTRICT,
    run_id              TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    state               TEXT NOT NULL CHECK (state IN ('pending','resolved','needs-host','fenced')),
    exploration         TEXT NOT NULL CHECK (exploration IN ('pre-exploration','ineligible','counted','quota-kept','quota-reselected')),
    created_at          TEXT NOT NULL
);
""",
    """
CREATE INDEX IF NOT EXISTS workflow_routes_run_idx ON workflow_routes(run_id);
CREATE INDEX IF NOT EXISTS workflow_routes_exploration_idx ON workflow_routes(exploration);
""",
    # One row per actual execution turn. The turn input is written to disk by the
    # adapter; this row pins the service-owned identity, the bounded context and the
    # validated structured outcome. Access is the frozen permission of this
    # turn; a full-access note belongs only to that explicit choice.
    WORKFLOW_TURNS_DDL,
    """
CREATE INDEX IF NOT EXISTS workflow_turns_attempt_idx ON workflow_turns(attempt_id);
""",
    # Worker, routing and system requests at the run's own boundary.
    WORKFLOW_REQUESTS_DDL,
    """
CREATE INDEX IF NOT EXISTS workflow_requests_run_idx ON workflow_requests(run_id, state);
""",
    # Lead ownership survives turns.
    """
CREATE TABLE IF NOT EXISTS workflow_lead_tasks (
    owned_run_id        TEXT PRIMARY KEY REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    lead_run_id         TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    lead_turn_id        TEXT NOT NULL REFERENCES workflow_turns(turn_id) ON DELETE RESTRICT,
    created_at          TEXT NOT NULL,
    CHECK (owned_run_id <> lead_run_id)
);
""",
    """
CREATE INDEX IF NOT EXISTS workflow_lead_tasks_lead_idx ON workflow_lead_tasks(lead_run_id);
""",
    # Durable continuation inputs. An automatic continuation is one-use authority
    # tied to the request and prepared workspace; a manual continuation invalidates
    # every unconsumed automatic trigger in the same transaction.
    """
CREATE TABLE IF NOT EXISTS workflow_continuations (
    continuation_id   TEXT PRIMARY KEY,
    run_id            TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    kind              TEXT NOT NULL CHECK (kind IN ('manual','lead-wakeup')),
    request_id        TEXT,
    artifact_id       TEXT REFERENCES workflow_artifacts(artifact_id) ON DELETE RESTRICT,
    response_turn_id  TEXT REFERENCES workflow_turns(turn_id) ON DELETE RESTRICT,
    buddy_selection_json TEXT,
    access_selection_json TEXT,
    resolution_json   TEXT,
    trigger_event_json TEXT,
    input_text        TEXT NOT NULL,
    note              TEXT,
    workspace_id      TEXT,
    workspace_manifest_sha256 TEXT,
    workspace_facts_role TEXT NOT NULL CHECK (workspace_facts_role IN ('pending','owner','reference','none')),
    workspace_kind    TEXT CHECK (workspace_kind IN ('existing','worktree')),
    checkout_root     TEXT,
    repository_path   TEXT,
    input_commit      TEXT,
    staged_commit     TEXT,
    state             TEXT NOT NULL CHECK (state IN ('recorded','queued','consumed','cancelled','invalidated')),
    attempt_id        TEXT,
    turn_id           TEXT,
    created_at        TEXT NOT NULL,
    consumed_at       TEXT,
    CHECK (kind!='manual' OR (request_id IS NOT NULL) + (artifact_id IS NOT NULL) + (response_turn_id IS NOT NULL) <= 1),
    CHECK (buddy_selection_json IS NULL OR json_valid(buddy_selection_json)),
    CHECK (access_selection_json IS NULL OR json_valid(access_selection_json)),
    CHECK (resolution_json IS NULL OR json_valid(resolution_json)),
    CHECK ((workspace_facts_role='none' AND workspace_id IS NULL AND workspace_manifest_sha256 IS NULL
            AND workspace_kind IS NULL AND checkout_root IS NULL AND repository_path IS NULL
            AND input_commit IS NULL AND staged_commit IS NULL)
        OR ((workspace_facts_role='pending' AND workspace_id IS NULL AND workspace_manifest_sha256 IS NULL
            AND workspace_kind IS NULL AND checkout_root IS NULL AND repository_path IS NULL
            AND input_commit IS NULL AND staged_commit IS NULL)
        OR (workspace_facts_role='owner' AND workspace_id IS NOT NULL AND workspace_manifest_sha256 IS NOT NULL
            AND workspace_kind IS NOT NULL AND checkout_root IS NOT NULL AND repository_path IS NOT NULL
            AND input_commit IS NOT NULL AND staged_commit IS NOT NULL)
        OR (workspace_facts_role='reference' AND workspace_id IS NOT NULL AND workspace_manifest_sha256 IS NOT NULL
            AND workspace_kind IS NULL AND checkout_root IS NULL AND repository_path IS NULL
            AND input_commit IS NULL AND staged_commit IS NULL))),
    CHECK ((kind='manual' AND trigger_event_json IS NULL)
        OR (kind='lead-wakeup' AND trigger_event_json IS NOT NULL
            AND json_valid(trigger_event_json) AND json_type(trigger_event_json)='object'))
);
""",
    """
CREATE INDEX IF NOT EXISTS workflow_continuations_run_idx ON workflow_continuations(run_id, state);
CREATE UNIQUE INDEX IF NOT EXISTS workflow_continuations_workspace_owner_unique
    ON workflow_continuations(workspace_id, workspace_manifest_sha256) WHERE workspace_facts_role='owner';
""",
    """
CREATE UNIQUE INDEX IF NOT EXISTS workflow_continuations_lead_pending_unique
    ON workflow_continuations(run_id) WHERE kind='lead-wakeup' AND state IN ('recorded','queued');
""",
    # Durable workspace reservations independent of attempt capacity. The partial
    # unique index is the relational guarantee that one checkout root has at most one
    # held writer, while readers share a concrete unchanged snapshot.
    """
CREATE TABLE IF NOT EXISTS workspace_reservations (
    reservation_id  TEXT PRIMARY KEY,
    workspace_id    TEXT NOT NULL,
    checkout_root   TEXT,
    access          TEXT NOT NULL CHECK (access IN ('read','write')),
    holder_task_id  TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    manifest_sha256 TEXT,
    state           TEXT NOT NULL CHECK (state IN ('held','released')),
    created_at      TEXT NOT NULL,
    released_at     TEXT,
    CHECK ((checkout_root IS NULL) = (manifest_sha256 IS NULL))
);
""",
    """
CREATE UNIQUE INDEX IF NOT EXISTS workspace_reservations_writer_unique
    ON workspace_reservations(COALESCE(checkout_root, workspace_id)) WHERE state='held' AND access='write';
""",
    """
CREATE INDEX IF NOT EXISTS workspace_reservations_workspace_idx ON workspace_reservations(workspace_id, state);
""",
    """
CREATE INDEX IF NOT EXISTS workspace_reservations_checkout_idx ON workspace_reservations(checkout_root, state);
""",
    """
CREATE INDEX IF NOT EXISTS workspace_reservations_holder_idx ON workspace_reservations(holder_task_id, state);
""",
    # Append-only authorization scope per micro-task run. ``scope_version`` is a
    # per-run monotonic counter, deliberately distinct from the input snapshot it
    # happened to see: a later amendment never rewrites an earlier scope, an
    # earlier input manifest or the original submission. Version 1 is recorded
    # when the run is attached; a new row is only added for an approved stage.
    """
CREATE TABLE IF NOT EXISTS workflow_scope_versions (
    run_id              TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    scope_version       INTEGER NOT NULL,
    actor_role          TEXT NOT NULL,
    actor_id            TEXT,
    note                TEXT,
    write_scope_json    TEXT NOT NULL,
    manifest_sha256     TEXT,
    stopped_evidence_json TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    PRIMARY KEY (run_id, scope_version),
    CHECK (actor_role IN ('host','lead','console','service','workflow','bridge')),
    CHECK (actor_role='host' OR actor_id IS NOT NULL)
);
""",
    # Durable evidence of a failed seal that found managed changes outside the
    # authorized write scope, plus the Host's later restore/adopt/abandon decision.
    # The failed site stays on disk and is never promoted to a baseline by itself.
    # ``delivery_json`` separately records a Host-resolution delivery: when the only
    # failure was that seal and the attempt's own native completed outcome is intact,
    # a full restore/adopt makes the resolved artifact deliverable without another
    # model turn while the original attempt, turn and command receipts stay unchanged.
    """
CREATE TABLE IF NOT EXISTS workflow_workspace_conflicts (
    conflict_id             TEXT PRIMARY KEY,
    run_id                  TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    attempt_id              TEXT NOT NULL,
    turn_id                 TEXT,
    observed_fingerprint    TEXT NOT NULL,
    evidence_json           TEXT NOT NULL,
    state                   TEXT NOT NULL CHECK (state IN ('open','restored','adopted','abandoned')),
    action                  TEXT CHECK (action IN ('restore','adopt','abandon')),
    resolved_paths_json     TEXT NOT NULL DEFAULT '[]',
    conflicting_paths_json  TEXT NOT NULL DEFAULT '[]',
    artifact_id             TEXT,
    actor_role              TEXT,
    actor_id                TEXT,
    note                    TEXT,
    delivery_json           TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    UNIQUE(run_id, attempt_id, observed_fingerprint),
    CHECK ((actor_role IS NULL AND actor_id IS NULL)
        OR actor_role='host'
        OR (actor_role IS NOT NULL AND actor_role!='host' AND actor_id IS NOT NULL)),
    CHECK (actor_role IS NULL OR actor_role IN ('host','lead','console','service','workflow','bridge'))
);
""",
    """
CREATE INDEX IF NOT EXISTS workflow_workspace_conflicts_run_idx ON workflow_workspace_conflicts(run_id, state);
""",
    # One immutable integration record per (artifact, target, strategy). The
    # before/after commits and trees are resolved from the actual target checkout,
    # never taken on trust from the caller; an accepted micro task must hold a verified
    # record or an explicit not-required decision bound to its final artifact.
    """
CREATE TABLE IF NOT EXISTS workflow_integrations (
    integration_id        TEXT PRIMARY KEY,
    run_id                TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    artifact_id           TEXT NOT NULL,
    strategy              TEXT NOT NULL,
    binding_sha256        TEXT NOT NULL,
    target_path           TEXT NOT NULL DEFAULT '',
    target_ref            TEXT NOT NULL DEFAULT '',
    target_project_id     TEXT, -- NULL when the target was unmarked at verification
    source_commit         TEXT,
    source_tree           TEXT,
    before_commit         TEXT,
    after_commit          TEXT,
    before_tree           TEXT,
    after_tree            TEXT,
    verification_json     TEXT NOT NULL,
    note                  TEXT,
    actor_role            TEXT NOT NULL,
    actor_id              TEXT,
    created_at            TEXT NOT NULL,
    CHECK (actor_role IN ('host','lead','console','service','workflow','bridge')),
    CHECK (actor_role='host' OR actor_id IS NOT NULL),
    UNIQUE(binding_sha256)
);
""",
    """
CREATE INDEX IF NOT EXISTS workflow_integrations_run_idx ON workflow_integrations(run_id, artifact_id, created_at);
""",
    # One cleanup plan per disposable managed checkout. The plan binds the exact
    # path, the project identity and the evidence that permitted it;
    # apply rechecks all of them and deletes only that registered linked worktree.
    """
CREATE TABLE IF NOT EXISTS workspace_cleanup_plans (
    plan_id          TEXT PRIMARY KEY,
    run_id           TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    workspace_id     TEXT NOT NULL,
    path             TEXT NOT NULL,
    kind             TEXT NOT NULL,
    state            TEXT NOT NULL CHECK (state IN ('planned','applying','applied','blocked')),
    evidence_json    TEXT NOT NULL,
    retention_json   TEXT NOT NULL,
    reasons_json     TEXT NOT NULL DEFAULT '[]',
    result_json      TEXT,
    revision         INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL,
    applied_at       TEXT);
""",
    """
CREATE INDEX IF NOT EXISTS workspace_cleanup_plans_run_idx ON workspace_cleanup_plans(run_id, state);
""",
    # Attempt-scoped credentials handed to a DSH child. The token is derived from
    # the service secret and never stored; only its verifier is persisted, and the
    # service enforces the permitted operation set on every request that presents
    # one. Revoked automatically when the attempt finishes.
    """
CREATE TABLE IF NOT EXISTS agent_credentials (
    credential_id   TEXT PRIMARY KEY,
    run_id          TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    attempt_id      TEXT NOT NULL REFERENCES attempts(attempt_id) ON DELETE RESTRICT,
    turn_id         TEXT,
    token_verifier  TEXT NOT NULL,
    state           TEXT NOT NULL CHECK (state IN ('active','revoked'))
);
""",
    """
CREATE UNIQUE INDEX IF NOT EXISTS agent_credentials_attempt_unique
    ON agent_credentials(attempt_id) WHERE state='active';
""",
    """
CREATE INDEX IF NOT EXISTS agent_credentials_run_idx ON agent_credentials(run_id, state);
""",
    # Fixed Git inputs/outputs and none execution receipts have distinct forms.
    # A worktree may be removed later; these references stay readable.
    """
CREATE TABLE IF NOT EXISTS workflow_artifacts (
    artifact_id     TEXT PRIMARY KEY,
    run_id          TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    turn_id         TEXT,
    attempt_id      TEXT,
    kind            TEXT NOT NULL CHECK (kind IN ('input','turn-input','output','resolved-output','partial-output','abandoned-site','shared-refs','result')),
    content_form    TEXT NOT NULL CHECK (content_form IN ('sealed-inline-v1','input-reference','record-reference','result-reference')),
    manifest_json   TEXT,
    workspace_id    TEXT,
    input_manifest_sha256 TEXT,
    output_snapshot_sha256 TEXT,
    shared_refs_sha256 TEXT,
    record_path     TEXT,
    record_sha256   TEXT,
    response_kind   TEXT,
    response_id     TEXT,
    workspace_facts_role TEXT CHECK (workspace_facts_role IN ('owner','reference')),
    workspace_kind  TEXT CHECK (workspace_kind IN ('existing','worktree')),
    checkout_root   TEXT,
    repository_path TEXT,
    input_commit    TEXT,
    staged_commit   TEXT,
    output_workspace_id TEXT,
    output_manifest_sha256 TEXT,
    output_commit   TEXT,
    output_action   TEXT CHECK (output_action IN ('restore','adopt')),
    output_origin   TEXT CHECK (output_origin IN ('worker','host')),
    created_at      TEXT NOT NULL,
    CHECK ((response_kind IS NULL) = (response_id IS NULL)),
    CHECK (response_kind IS NULL OR response_kind IN ('accept','continue','cancel')),
    CHECK (response_kind IS NULL OR kind IN ('output','resolved-output','partial-output','abandoned-site','result')),
    CHECK ((kind IN ('input','turn-input') AND workspace_id IS NOT NULL AND input_manifest_sha256 IS NOT NULL
            AND output_snapshot_sha256 IS NULL AND shared_refs_sha256 IS NULL)
        OR (kind IN ('output','resolved-output','partial-output','abandoned-site') AND workspace_id IS NULL
            AND input_manifest_sha256 IS NULL AND output_snapshot_sha256 IS NOT NULL AND shared_refs_sha256 IS NULL)
        OR (kind='shared-refs' AND workspace_id IS NULL AND input_manifest_sha256 IS NULL
            AND output_snapshot_sha256 IS NULL AND shared_refs_sha256 IS NOT NULL)
        OR (kind='result' AND workspace_id IS NULL AND input_manifest_sha256 IS NULL
            AND output_snapshot_sha256 IS NULL AND shared_refs_sha256 IS NULL)),
    CHECK ((content_form='sealed-inline-v1' AND manifest_json IS NOT NULL AND record_path IS NULL AND record_sha256 IS NULL)
        OR (content_form='input-reference' AND kind='input' AND manifest_json IS NULL
            AND record_path IS NULL AND record_sha256 IS NULL)
        OR (content_form='record-reference' AND kind IN ('output','resolved-output','partial-output','abandoned-site')
            AND manifest_json IS NULL AND record_path IS NOT NULL AND record_sha256 IS NOT NULL)
        OR (content_form='result-reference' AND kind='result' AND turn_id IS NOT NULL AND attempt_id IS NOT NULL
            AND manifest_json IS NULL AND record_path IS NOT NULL AND record_sha256 IS NOT NULL)),
    CHECK ((kind='result') = (content_form='result-reference')),
    CHECK ((kind='input' AND workspace_facts_role='owner' AND workspace_kind IS NOT NULL
            AND checkout_root IS NOT NULL AND repository_path IS NOT NULL
            AND input_commit IS NOT NULL AND staged_commit IS NOT NULL)
        OR (kind='input' AND workspace_facts_role='reference' AND workspace_kind IS NULL
            AND checkout_root IS NULL AND repository_path IS NULL
            AND input_commit IS NULL AND staged_commit IS NULL)
        OR (kind!='input' AND workspace_facts_role IS NULL AND workspace_kind IS NULL
            AND checkout_root IS NULL AND repository_path IS NULL
            AND input_commit IS NULL AND staged_commit IS NULL)),
    CHECK (kind!='input' OR workspace_facts_role IS NOT NULL),
    CHECK ((kind IN ('output','resolved-output','partial-output','abandoned-site')
            AND attempt_id IS NOT NULL AND output_workspace_id IS NOT NULL
            AND output_manifest_sha256 IS NOT NULL AND output_commit IS NOT NULL)
        OR (kind NOT IN ('output','resolved-output','partial-output','abandoned-site')
            AND output_workspace_id IS NULL AND output_manifest_sha256 IS NULL
            AND output_commit IS NULL AND output_action IS NULL)),
    CHECK ((kind='resolved-output' AND output_action IS NOT NULL)
        OR (kind!='resolved-output' AND output_action IS NULL)),
    CHECK ((kind IN ('output','partial-output') AND output_origin IS NOT NULL)
        OR (kind NOT IN ('output','partial-output') AND output_origin IS NULL))
);
""",
    """
CREATE INDEX IF NOT EXISTS workflow_artifacts_run_idx ON workflow_artifacts(run_id, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS workflow_artifacts_input_unique
    ON workflow_artifacts(run_id, attempt_id, input_manifest_sha256) WHERE input_manifest_sha256 IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS workflow_artifacts_output_unique
    ON workflow_artifacts(run_id, attempt_id, output_snapshot_sha256) WHERE output_snapshot_sha256 IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS workflow_artifacts_result_unique
    ON workflow_artifacts(run_id, attempt_id) WHERE kind='result';
CREATE UNIQUE INDEX IF NOT EXISTS workflow_artifacts_shared_refs_unique
    ON workflow_artifacts(run_id, attempt_id, shared_refs_sha256) WHERE shared_refs_sha256 IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS workflow_artifacts_workspace_owner_unique
    ON workflow_artifacts(workspace_id, input_manifest_sha256) WHERE workspace_facts_role='owner';
""",
    # Bounded suggestions an attempt-scoped credential may record on its own run.
    """
CREATE TABLE IF NOT EXISTS workflow_suggestions (
    suggestion_id TEXT PRIMARY KEY,
    run_id        TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    attempt_id    TEXT,
    body          TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
""",
    """
CREATE INDEX IF NOT EXISTS workflow_suggestions_run_idx ON workflow_suggestions(run_id, created_at);
""",
)

WORKFLOW_SCHEMA = "\n".join(WORKFLOW_TABLES)

HARNESS_SCHEMA = """
CREATE TABLE harness_account_reads (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    harness TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    PRIMARY KEY (node_id, harness)
);
CREATE TABLE harness_health (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    harness TEXT NOT NULL,
    manual_path TEXT,
    revision INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'unknown'
        CHECK (status IN ('unknown','ready','missing','login-required','unhealthy')),
    record_json TEXT NOT NULL DEFAULT '{}',
    checked_at TEXT,
    expires_at TEXT,
    scan_after TEXT,
    PRIMARY KEY (node_id, harness)
);
"""

#: The only supported schema; used to create a fresh state directory.
WORKFLOW_CANCELLATION_TABLE = """
CREATE TABLE IF NOT EXISTS workflow_cancellations (
    cancellation_id    TEXT PRIMARY KEY,
    run_id           TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    attempt_id       TEXT REFERENCES attempts(attempt_id) ON DELETE RESTRICT,
    execution_status TEXT NOT NULL CHECK (execution_status IN ('failed','interrupted','awaiting-host','delivered')),
    note             TEXT,
    reason_code      TEXT,
    reason_params_json TEXT,
    artifact_id      TEXT REFERENCES workflow_artifacts(artifact_id) ON DELETE RESTRICT,
    actor_role       TEXT NOT NULL,
    actor_id         TEXT,
    created_at       TEXT NOT NULL,
    CHECK (actor_role IN ('host','lead','console','service','workflow','bridge')),
    CHECK (actor_role='host' OR actor_id IS NOT NULL),
    CHECK ((note IS NOT NULL AND reason_code IS NULL AND reason_params_json IS NULL)
        OR (note IS NULL AND reason_code IS NOT NULL AND reason_params_json IS NOT NULL
            AND json_valid(reason_params_json) AND json_type(reason_params_json)='object'))
);
"""
WORKFLOW_CANCELLATION_INDEX = "CREATE UNIQUE INDEX IF NOT EXISTS workflow_cancellations_run_idx ON workflow_cancellations(run_id)"
ROUTER_REQUESTS_DDL = """
CREATE TABLE IF NOT EXISTS router_requests (
    decision_id      TEXT NOT NULL REFERENCES decision_requests(decision_id) ON DELETE RESTRICT,
    round            INTEGER NOT NULL CHECK (round >= 1),
    snapshot_json    TEXT NOT NULL,
    snapshot_form    TEXT NOT NULL DEFAULT 'manifest-reference-v2'
        CHECK (snapshot_form IN ('archived-inline-v1','manifest-reference-v2')),
    frozen_at        TEXT NOT NULL,
    PRIMARY KEY (decision_id, round)
);
"""

ROUTER_DISPATCHES_DDL = """
CREATE TABLE router_dispatches (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    task_id      TEXT NOT NULL PRIMARY KEY REFERENCES tasks(task_id) ON DELETE RESTRICT,
    decision_id  TEXT NOT NULL,
    round        INTEGER NOT NULL CHECK (round >= 1),
    router_index INTEGER NOT NULL CHECK (router_index >= 0),
    buddy_id   TEXT NOT NULL,
    harness      TEXT NOT NULL,
    provider     TEXT NOT NULL,
    model        TEXT NOT NULL,
    effort       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    FOREIGN KEY (decision_id, round) REFERENCES router_requests(decision_id, round) ON DELETE RESTRICT
);
"""

ROUTER_OUTCOMES_DDL = """
CREATE TABLE IF NOT EXISTS router_outcomes (
    receipt_id   TEXT NOT NULL PRIMARY KEY,
    request_id   TEXT NOT NULL,
    router_index INTEGER NOT NULL CHECK (router_index >= 0),
    buddy_id   TEXT NOT NULL,
    phase        TEXT NOT NULL,
    task_id      TEXT REFERENCES tasks(task_id) ON DELETE RESTRICT,
    attempt_id   TEXT,
    outcome      TEXT NOT NULL CHECK (outcome IN ('answered','no_answer')),
    code         TEXT,
    event_seq    INTEGER NOT NULL UNIQUE REFERENCES events(seq) ON DELETE RESTRICT,
    CHECK (attempt_id IS NULL OR task_id IS NOT NULL),
    FOREIGN KEY (attempt_id, task_id) REFERENCES attempts(attempt_id, task_id) ON DELETE RESTRICT
);
"""

ROUTER_SCHEMA = f"""
{ROUTER_SETTINGS_DDL}
CREATE TABLE IF NOT EXISTS router_buddies (
    position INTEGER PRIMARY KEY CHECK (position >= 0),
    buddy_id TEXT NOT NULL UNIQUE
);
{ROUTER_REQUESTS_DDL}
{ROUTER_DISPATCHES_DDL}
CREATE UNIQUE INDEX attempts_router_binding_unique ON attempts(attempt_id, task_id, generation);
CREATE TABLE IF NOT EXISTS router_claims (
    attempt_id TEXT NOT NULL PRIMARY KEY,
    task_id    TEXT NOT NULL REFERENCES router_dispatches(task_id) ON DELETE RESTRICT,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    FOREIGN KEY (attempt_id, task_id, generation) REFERENCES attempts(attempt_id, task_id, generation) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    UNIQUE (task_id, generation)
);
CREATE UNIQUE INDEX attempts_router_outcome_binding_unique ON attempts(attempt_id, task_id);
{ROUTER_OUTCOMES_DDL}
CREATE INDEX IF NOT EXISTS router_outcomes_buddy_idx ON router_outcomes(buddy_id, event_seq);
CREATE INDEX IF NOT EXISTS router_outcomes_task_idx ON router_outcomes(task_id, event_seq);
CREATE INDEX IF NOT EXISTS router_outcomes_attempt_idx ON router_outcomes(attempt_id);
"""

DOMAIN_EVALUATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS maintenance_runs (
    maintenance_run_id TEXT NOT NULL PRIMARY KEY,
    trigger_type       TEXT NOT NULL CHECK (trigger_type IN ('interval','manual')),
    buddy_id           TEXT NOT NULL,
    task_id            TEXT NOT NULL UNIQUE REFERENCES tasks(task_id) ON DELETE RESTRICT,
    state              TEXT NOT NULL CHECK (state IN ('running','completed','failed')),
    reason_code        TEXT,
    reason_params_json TEXT,
    started_at         TEXT NOT NULL,
    finished_at        TEXT,
    CHECK ((state='running') = (finished_at IS NULL)),
    CHECK ((reason_code IS NULL AND reason_params_json IS NULL)
        OR (reason_code IS NOT NULL AND reason_params_json IS NOT NULL
            AND json_valid(reason_params_json) AND json_type(reason_params_json)='object')),
    CHECK (state!='failed' OR reason_code IS NOT NULL),
    CHECK (finished_at IS NULL OR finished_at >= started_at)
);
CREATE UNIQUE INDEX IF NOT EXISTS maintenance_runs_running_unique
    ON maintenance_runs(state) WHERE state='running';

CREATE TABLE IF NOT EXISTS domain_nodes (
    node_id            TEXT NOT NULL PRIMARY KEY,
    name               TEXT NOT NULL CHECK (length(trim(name)) > 0),
    definition         TEXT NOT NULL CHECK (length(trim(definition)) > 0),
    parent_id          TEXT REFERENCES domain_nodes(node_id) ON DELETE RESTRICT,
    merged_into_id     TEXT REFERENCES domain_nodes(node_id) ON DELETE RESTRICT,
    maintenance_run_id TEXT NOT NULL REFERENCES maintenance_runs(maintenance_run_id) ON DELETE RESTRICT,
    CHECK (parent_id IS NULL OR parent_id != node_id),
    CHECK (merged_into_id IS NULL OR merged_into_id != node_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS domain_nodes_active_name_unique
    ON domain_nodes(name) WHERE merged_into_id IS NULL;
CREATE INDEX IF NOT EXISTS domain_nodes_parent_idx ON domain_nodes(parent_id);

CREATE TABLE IF NOT EXISTS micro_task_classifications (
    run_id             TEXT NOT NULL PRIMARY KEY REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    domain_node_id     TEXT NOT NULL REFERENCES domain_nodes(node_id) ON DELETE RESTRICT,
    task_type          TEXT NOT NULL CHECK (task_type IN ('create','change','debug','verify','review','research','write')),
    maintenance_run_id TEXT NOT NULL REFERENCES maintenance_runs(maintenance_run_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS kind_summaries (
    harness            TEXT NOT NULL,
    model_id           TEXT NOT NULL REFERENCES models(model_id) ON DELETE RESTRICT,
    effort             TEXT NOT NULL,
    text               TEXT NOT NULL,
    maintenance_run_id TEXT NOT NULL REFERENCES maintenance_runs(maintenance_run_id) ON DELETE RESTRICT,
    PRIMARY KEY (harness, model_id, effort)
);
CREATE TABLE IF NOT EXISTS kind_summary_evidence (
    harness TEXT NOT NULL,
    model_id TEXT NOT NULL REFERENCES models(model_id) ON DELETE RESTRICT,
    effort  TEXT NOT NULL,
    run_id  TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    cited   INTEGER NOT NULL CHECK (cited IN (0, 1)),
    PRIMARY KEY (harness, model_id, effort, run_id),
    FOREIGN KEY (harness, model_id, effort) REFERENCES kind_summaries(harness, model_id, effort) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS kind_summary_evidence_run_idx ON kind_summary_evidence(run_id);

CREATE TABLE IF NOT EXISTS routing_judgments (
    decision_id    TEXT NOT NULL PRIMARY KEY REFERENCES evaluation_decisions(decision_id) ON DELETE RESTRICT,
    domain_node_id TEXT REFERENCES domain_nodes(node_id) ON DELETE RESTRICT,
    task_type      TEXT NOT NULL CHECK (task_type IN ('create','change','debug','verify','review','research','write'))
);
"""
STATISTICS_SCHEMA = """
CREATE TABLE IF NOT EXISTS kind_statistics (
    harness TEXT NOT NULL,
    model_id TEXT NOT NULL REFERENCES models(model_id) ON DELETE RESTRICT,
    effort TEXT NOT NULL,
    samples INTEGER NOT NULL CHECK (typeof(samples)='integer' AND samples > 0),
    successes INTEGER NOT NULL CHECK (typeof(successes)='integer' AND successes >= 0),
    first_passes INTEGER NOT NULL CHECK (typeof(first_passes)='integer' AND first_passes >= 0 AND first_passes <= successes),
    rework_rounds INTEGER NOT NULL CHECK (typeof(rework_rounds)='integer' AND rework_rounds >= 0),
    failures INTEGER NOT NULL CHECK (typeof(failures)='integer' AND failures >= 0),
    defects INTEGER NOT NULL DEFAULT 0 CHECK (typeof(defects)='integer' AND defects >= 0 AND defects <= successes),
    PRIMARY KEY (harness, model_id, effort),
    CHECK (successes + failures = samples)
);
CREATE TABLE IF NOT EXISTS kind_cell_statistics (
    harness TEXT NOT NULL,
    model_id TEXT NOT NULL REFERENCES models(model_id) ON DELETE RESTRICT,
    effort TEXT NOT NULL,
    domain_node_id TEXT NOT NULL REFERENCES domain_nodes(node_id) ON DELETE RESTRICT,
    task_type TEXT NOT NULL CHECK (task_type IN ('create','change','debug','verify','review','research','write')),
    samples INTEGER NOT NULL CHECK (typeof(samples)='integer' AND samples > 0),
    successes INTEGER NOT NULL CHECK (typeof(successes)='integer' AND successes >= 0),
    first_passes INTEGER NOT NULL CHECK (typeof(first_passes)='integer' AND first_passes >= 0 AND first_passes <= successes),
    rework_rounds INTEGER NOT NULL CHECK (typeof(rework_rounds)='integer' AND rework_rounds >= 0),
    failures INTEGER NOT NULL CHECK (typeof(failures)='integer' AND failures >= 0),
    defects INTEGER NOT NULL DEFAULT 0 CHECK (typeof(defects)='integer' AND defects >= 0 AND defects <= successes),
    PRIMARY KEY (harness, model_id, effort, domain_node_id, task_type),
    CHECK (successes + failures = samples)
);
CREATE TABLE IF NOT EXISTS kind_statistics_buckets (
    harness TEXT NOT NULL,
    model_id TEXT NOT NULL REFERENCES models(model_id) ON DELETE RESTRICT,
    effort TEXT NOT NULL,
    metric TEXT NOT NULL CHECK (metric IN ('delivery_seconds','input_tokens','cached_input_tokens','output_tokens')),
    sign INTEGER NOT NULL CHECK (typeof(sign)='integer' AND sign IN (-1,0,1)),
    bucket INTEGER NOT NULL CHECK (typeof(bucket)='integer'),
    count INTEGER NOT NULL CHECK (typeof(count)='integer' AND count > 0),
    CHECK (sign != 0 OR bucket = 0),
    CHECK (sign != -1 OR metric = 'delivery_seconds'),
    PRIMARY KEY (harness, model_id, effort, metric, sign, bucket),
    FOREIGN KEY (harness, model_id, effort) REFERENCES kind_statistics(harness, model_id, effort) ON DELETE RESTRICT
);
CREATE TABLE IF NOT EXISTS kind_cell_statistics_buckets (
    harness TEXT NOT NULL,
    model_id TEXT NOT NULL REFERENCES models(model_id) ON DELETE RESTRICT,
    effort TEXT NOT NULL,
    domain_node_id TEXT NOT NULL,
    task_type TEXT NOT NULL,
    metric TEXT NOT NULL CHECK (metric IN ('delivery_seconds','input_tokens','cached_input_tokens','output_tokens')),
    sign INTEGER NOT NULL CHECK (typeof(sign)='integer' AND sign IN (-1,0,1)),
    bucket INTEGER NOT NULL CHECK (typeof(bucket)='integer'),
    count INTEGER NOT NULL CHECK (typeof(count)='integer' AND count > 0),
    CHECK (sign != 0 OR bucket = 0),
    CHECK (sign != -1 OR metric = 'delivery_seconds'),
    PRIMARY KEY (harness, model_id, effort, domain_node_id, task_type, metric, sign, bucket),
    FOREIGN KEY (harness, model_id, effort, domain_node_id, task_type)
        REFERENCES kind_cell_statistics(harness, model_id, effort, domain_node_id, task_type) ON DELETE RESTRICT
);
CREATE TABLE buddy_infrastructure_failures (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    buddy_id TEXT PRIMARY KEY,
    harness TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    effort TEXT NOT NULL,
    count INTEGER NOT NULL CHECK (typeof(count)='integer' AND count > 0),
    last_at TEXT NOT NULL,
    UNIQUE (node_id, harness, provider, model, effort)
);
"""
FIX_SCHEMA = """
CREATE TABLE IF NOT EXISTS workflow_fixes (
    run_id TEXT NOT NULL PRIMARY KEY REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    fixed_run_id TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL,
    CHECK (run_id <> fixed_run_id)
);
CREATE INDEX IF NOT EXISTS workflow_fixes_target_idx ON workflow_fixes(fixed_run_id, created_at);
"""
REMINDER_SCHEMA = """
CREATE TABLE IF NOT EXISTS reminder_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    silence_seconds INTEGER NOT NULL CHECK (silence_seconds >= 1),
    updated_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1)
);
CREATE TABLE IF NOT EXISTS attempt_reminders (
    reminder_id INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id),
    silence_started_at TEXT NOT NULL,
    last_native_event_at TEXT,
    tool_in_progress INTEGER NOT NULL CHECK (tool_in_progress IN (0, 1)),
    created_at TEXT NOT NULL,
    delivery_id TEXT UNIQUE
);
CREATE UNIQUE INDEX IF NOT EXISTS attempt_reminders_silence_idx
    ON attempt_reminders(attempt_id, silence_started_at);

CREATE TABLE IF NOT EXISTS issue_deliveries (
    task_id         TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    occurrence_seq  INTEGER NOT NULL REFERENCES events(seq) ON DELETE RESTRICT,
    observation_seq INTEGER NOT NULL REFERENCES events(seq) ON DELETE RESTRICT,
    observed_at     TEXT NOT NULL,
    wait_id         TEXT NOT NULL UNIQUE,
    PRIMARY KEY (task_id, occurrence_seq)
);
"""
EXECUTION_NODE_SCHEMA = """
CREATE TABLE board_identity (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    board_id TEXT NOT NULL CHECK (length(trim(board_id)) > 0),
    created_at TEXT NOT NULL
);

CREATE TABLE execution_nodes (
    node_id TEXT PRIMARY KEY CHECK (length(trim(node_id)) > 0),
    node_name TEXT NOT NULL CHECK (length(trim(node_name)) > 0),
    alias TEXT CHECK (alias IS NULL OR length(trim(alias)) > 0),
    is_local INTEGER NOT NULL DEFAULT 0 CHECK (is_local IN (0, 1)),
    platform TEXT NOT NULL CHECK (length(trim(platform)) > 0),
    arch TEXT NOT NULL CHECK (length(trim(arch)) > 0),
    trust_state TEXT NOT NULL DEFAULT 'active' CHECK (trust_state IN ('active','revoked')),
    relay_route TEXT CHECK ((is_local=1 AND relay_route IS NULL) OR is_local=0),
    ledger_id TEXT CHECK (ledger_id IS NULL OR length(trim(ledger_id)) > 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    account_scope TEXT NOT NULL DEFAULT 'shared' CHECK (account_scope IN ('shared','separate')),
    peer_board_id TEXT CHECK (peer_board_id IS NULL OR length(trim(peer_board_id)) > 0),
    bridge_id TEXT CHECK ((is_local = 1 AND bridge_id IS NULL) OR is_local = 0),
    CHECK (is_local = 0 OR account_scope = 'shared'),
    CHECK (lower(trim(node_name)) != 'local')
);
CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_display_name_unique ON execution_nodes(COALESCE(alias, node_name)) WHERE trust_state = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_local_unique ON execution_nodes(is_local) WHERE is_local = 1;
CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_relay_route_unique ON execution_nodes(relay_route) WHERE relay_route IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_peer_board_unique ON execution_nodes(peer_board_id) WHERE peer_board_id IS NOT NULL;
"""

ATTEMPT_DISPATCH_SCHEMA = """
CREATE TABLE attempt_dispatches (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id) ON DELETE RESTRICT,
    request_sha256 TEXT CHECK (length(request_sha256) = 64),
    input_ref_json TEXT CHECK (input_ref_json IS NULL OR (json_valid(input_ref_json) AND json_type(input_ref_json) = 'object')),
    current_call_id TEXT,
    dispatch_state TEXT NOT NULL
        CHECK (dispatch_state IN ('preparing-input','pending-unstarted','inflight-unknown','busy-backoff','accepted')),
    retry_after TEXT,
    receipt_sha256 TEXT CHECK (receipt_sha256 IS NULL OR length(receipt_sha256) = 64),
    archive_sha256 TEXT CHECK (archive_sha256 IS NULL OR length(archive_sha256) = 64),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((dispatch_state = 'busy-backoff') = (retry_after IS NOT NULL)),
    CHECK ((request_sha256 IS NULL) = (input_ref_json IS NULL)),
    CHECK ((dispatch_state = 'preparing-input') = (request_sha256 IS NULL AND input_ref_json IS NULL))
);
CREATE INDEX attempt_dispatches_state_idx ON attempt_dispatches(dispatch_state, retry_after);
"""

SCHEMA = "\n".join((EXECUTION_NODE_SCHEMA, MODEL_IDENTITY_SCHEMA, CORE_SCHEMA, ATTEMPT_DISPATCH_SCHEMA, ATTEMPT_PROCESS_IDENTITIES_DDL, ATTEMPT_RECEIVED_RECEIPTS_DDL, CORE_SCHEMA_TAIL,
                    EVENTS_ROUTER_CLAIMED_INDEX_DDL, MESSAGES_DDL, ALLOCATION_REVOCATIONS_DDL, MACRO_TASK_DELETIONS_DDL, EVALUATION_SCHEMA, WORKFLOW_SCHEMA, HARNESS_SCHEMA,
                    WORKFLOW_CANCELLATION_TABLE, WORKFLOW_CANCELLATION_INDEX + ";", ROUTER_SCHEMA, DOMAIN_EVALUATION_SCHEMA, STATISTICS_SCHEMA,
                    REMINDER_SCHEMA, FIX_SCHEMA))


def utc_now() -> str:
    """Canonical timestamp used for every durable row."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def board_id(connection: sqlite3.Connection) -> str:
    return connection.execute("SELECT board_id FROM board_identity WHERE id=1").fetchone()[0]


def local_node(connection: sqlite3.Connection) -> sqlite3.Row:
    return connection.execute("SELECT * FROM execution_nodes WHERE is_local=1").fetchone()


def local_node_id(connection: sqlite3.Connection) -> str:
    return connection.execute("SELECT node_id FROM execution_nodes WHERE is_local=1").fetchone()[0]


def execution_target_view(node) -> dict:
    return {"nodeId": node["node_id"], "alias": node["alias"] or node["node_name"], "isLocal": bool(node["is_local"])}


def execution_target(connection, node_id: str) -> dict:
    return execution_target_view(connection.execute(
        "SELECT * FROM execution_nodes WHERE node_id=?", (node_id,)).fetchone())


def node_by_alias(connection, alias: str):
    return next((row for row in connection.execute(
        "SELECT *, COALESCE(alias, node_name) AS node_alias FROM execution_nodes WHERE trust_state='active'")
        if row["node_alias"].casefold() == alias.casefold()), None)


def execution_node_view(node) -> dict:
    return {**execution_target_view(node), "nodeName": node["node_name"], "userAlias": node["alias"],
            "platform": node["platform"], "arch": node["arch"], "trustState": node["trust_state"],
            "relayRoute": node["relay_route"], "accountScope": node["account_scope"], "peerBoardId": node["peer_board_id"],
            "bridgeId": node["bridge_id"],
            "createdAt": node["created_at"], "updatedAt": node["updated_at"]}


def ordered_execution_nodes(connection):
    return connection.execute(
        "SELECT * FROM execution_nodes WHERE trust_state='active'"
        " ORDER BY is_local DESC, COALESCE(alias, node_name) COLLATE NOCASE, node_id")


def resolve_execution_target(connection: sqlite3.Connection, raw_target: str) -> sqlite3.Row:
    if not isinstance(raw_target, str) or not raw_target.strip() or raw_target.strip().casefold() == "any":
        raise BoardError("INVALID_ARGUMENT", "executionTarget must name one execution node")
    target = raw_target.strip()
    if target.casefold() == "local":
        return local_node(connection)
    row = connection.execute("SELECT * FROM execution_nodes WHERE node_id=?", (target,)).fetchone()
    if row is None:
        row = node_by_alias(connection, target)
    if row is None:
        raise BoardError("INVALID_ARGUMENT", "Unknown executionTarget", executionTarget=target)
    return row


def require_same_execution_target(connection, run, target_node_id: str) -> None:
    if run["target_node_id"] != target_node_id:
        target = execution_target(connection, run["target_node_id"])
        raise BoardError("CONFLICT", f"The existing micro task targets {target['alias']}",
                         runId=run["run_id"], executionTarget=target)


def initialize_execution_identity(connection: sqlite3.Connection) -> None:
    now = utc_now()
    connection.execute("INSERT INTO board_identity(id, board_id, created_at) VALUES(1, ?, ?)",
                       (str(uuid.uuid4()), now))
    node_id = str(uuid.uuid4())
    prefix = {"darwin": "mac", "win32": "win", "linux": "linux"}.get(sys.platform, "node")
    connection.execute(
        "INSERT INTO execution_nodes(node_id, node_name, alias, is_local, platform, arch, created_at, updated_at) "
        "VALUES(?, ?, 'local', 1, ?, ?, ?, ?)",
        (node_id, f"{prefix}-{node_id[:4]}", sys.platform, platform.machine() or "unknown", now, now),
    )


def initialize_defaults(connection: sqlite3.Connection) -> None:
    """Seed the configuration shared by a fresh board and a disposable sample."""
    from ..routing.router import initialize_configuration
    initialize_configuration(connection)
    connection.execute(
        "INSERT INTO reminder_settings(id, silence_seconds, updated_at, revision) "
        "VALUES(1, 900, ?, 1)", (utc_now(),)
    )


class Corruption(RuntimeError):
    """The database cannot be used as the current board."""


class Database:
    """Owns the SQLite file, current schema, pragmas and capability secret."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.path = self.directory / DB_FILE
        self._lock = threading.Lock()
        self._secret: bytes | None = None
        self._connection_lock = threading.Condition(threading.Lock())
        self._connections: dict[tuple[int, int], sqlite3.Connection] = {}
        self._connection_files: dict[tuple[int, int], tuple[int, int]] = {}
        self._connection_depths: dict[int, int] = {}
        self._transaction_callbacks: dict[sqlite3.Connection, tuple[list, list]] = {}
        self._file_identity: tuple[int, int] | None = None
        self._closed = False

    # -- connections ---------------------------------------------------------
    def _configure(self, connection: sqlite3.Connection) -> None:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA busy_timeout=10000")
        connection.execute("PRAGMA trusted_schema=OFF")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Reuse one configured connection per thread and nesting depth."""
        # Native C-Two callbacks may rebuild their Python thread state between
        # calls. Keep ownership by thread identity, not in threading.local().
        identity = threading.get_ident()
        with self._connection_lock:
            if self._closed:
                raise RuntimeError("Database is closed")
            if self._connections:
                information = self.path.stat()
                file_identity = (information.st_dev, information.st_ino)
                if file_identity != self._file_identity:
                    # A restore replaces the file. Retire idle connections now;
                    # active transactions keep their original file until exit.
                    self._file_identity = file_identity
                    for old_key, old_connection in tuple(self._connections.items()):
                        owner, level = old_key
                        if level >= self._connection_depths.get(owner, 0):
                            old_connection.close()
                            del self._connections[old_key]
                            del self._connection_files[old_key]
            depth = self._connection_depths.get(identity, 0)
            key = (identity, depth)
            connection = self._connections.get(key)
            if connection is None:
                # Shutdown and file replacement may close other threads' idle connections.
                connection = sqlite3.connect(self.path, isolation_level=None, timeout=10, check_same_thread=False)
                try:
                    self._configure(connection)
                except BaseException:
                    connection.close()
                    raise
                self._connections[key] = connection
                information = self.path.stat()
                self._file_identity = (information.st_dev, information.st_ino)
                self._connection_files[key] = self._file_identity
            self._connection_depths[identity] = depth + 1
        try:
            yield connection
        finally:
            with self._connection_lock:
                if depth:
                    self._connection_depths[identity] = depth
                else:
                    del self._connection_depths[identity]
                if self._connection_files[key] != self._file_identity:
                    connection.close()
                    del self._connections[key]
                    del self._connection_files[key]
                self._connection_lock.notify_all()

    def close(self) -> None:
        """Refuse new borrows and wait for all borrowed connections before closing."""
        with self._connection_lock:
            self._closed = True
            # Request callbacks and background threads can outlive their
            # listener/scheduler. Only connect()'s exit proves SQLite is idle.
            while self._connection_depths:
                self._connection_lock.wait()
            connections = list(self._connections.values())
            for connection in connections[:-1]:
                connection.close()
            if connections:
                last = connections[-1]
                try:
                    wal = self.path.with_name(self.path.name + "-wal")
                    if self.path.exists() and wal.exists():
                        last.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                finally:
                    last.close()
            self._connections.clear()
            self._connection_files.clear()
            self._connection_depths.clear()

    @contextmanager
    def write(self, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        """One short write transaction; rolled back on any exception."""
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            callbacks = ([], [])
            self._transaction_callbacks[connection] = callbacks
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                connection.rollback()
                del self._transaction_callbacks[connection]
                for callback in callbacks[1]:
                    callback()
                raise
            else:
                del self._transaction_callbacks[connection]
                for callback in callbacks[0]:
                    callback()

    def after_commit(self, connection: sqlite3.Connection, callback) -> None:
        """Run an owned filesystem effect only after this writer commits."""
        self._transaction_callbacks[connection][0].append(callback)

    def after_rollback(self, connection: sqlite3.Connection, callback) -> None:
        """Remove material published by a writer whose facts did not commit."""
        self._transaction_callbacks[connection][1].append(callback)

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """One short read transaction, so a multi-query view is internally coherent."""
        with self.connect() as connection:
            connection.execute("BEGIN")
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                connection.rollback()
                raise

    # -- lifecycle -----------------------------------------------------------
    def _require_current_schema(self) -> None:
        """Refuse unsupported files before opening a writable/WAL connection."""
        guidance = (f"This build accepts only schema {SCHEMA_VERSION}. "
                    "Retain other unsupported state as an archive")
        try:
            connection = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
            try:
                meta = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
                if meta is None:
                    raise Corruption(f"Existing board has no current schema marker. {guidance}")
                version = connection.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                if version is None or version[0] != str(SCHEMA_VERSION):
                    found = None if version is None else version[0]
                    raise Corruption(f"Unsupported board schema version {found!r}. {guidance}")
            finally:
                connection.close()
        except sqlite3.DatabaseError as error:
            raise Corruption(f"Existing board is not a readable current database. {guidance}") from error

    def initialize(self) -> None:
        with self._lock:
            fresh = not self.path.exists()
            if not fresh:
                self._require_current_schema()
            self.directory.mkdir(parents=True, exist_ok=True)
            if fresh:
                # SQLite's own creation mode follows the umask, so create the
                # file with its final mode before handing it to SQLite.
                os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            with self.connect() as connection:
                if fresh:
                    try:
                        connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
                        connection.execute(
                            "INSERT INTO meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),)
                        )
                        connection.execute(
                            "INSERT INTO meta(key, value) VALUES(?, ?)", (SECRET_KEY, secrets.token_hex(32))
                        )
                        initialize_execution_identity(connection)
                        initialize_defaults(connection)
                        connection.execute("COMMIT")
                    except BaseException:
                        connection.rollback()
                        raise
                integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
                if integrity != "ok":
                    raise Corruption(f"Board database integrity check failed: {integrity}")
                violations = connection.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    # Refuse to serve from a database whose relational invariants are
                    # already broken instead of building on corrupt facts.
                    raise Corruption(
                        f"Board database has {len(violations)} foreign-key violation(s); manual recovery is required"
                    )
        self._load_secret()

    def _load_secret(self) -> bytes:
        if self._secret is not None:
            return self._secret
        with self.read() as connection:
            row = connection.execute("SELECT value FROM meta WHERE key=?", (SECRET_KEY,)).fetchone()
        if row is None:
            raise Corruption("Existing board has no capability secret")
        self._secret = bytes.fromhex(row["value"])
        return self._secret

    @property
    def secret(self) -> bytes:
        return self._load_secret()

    def nonce_verifier(self, nonce: str) -> str:
        return hmac.new(self.secret, f"nonce:{nonce}".encode("utf-8"), hashlib.sha256).hexdigest()

    def execution_nonce(self, attempt_id: str, generation: int) -> str:
        return hmac.new(self.secret, f"node-execution:{attempt_id}:{generation}".encode(), hashlib.sha256).hexdigest()

    def agent_token(self, run_id: str, attempt_id: str, generation: int) -> str:
        """Derive the attempt-scoped credential handed to a DSH child."""
        message = f"{AGENT_TOKEN_VERSION}:agent:{run_id}:{attempt_id}:{generation}".encode("utf-8")
        return hmac.new(self.secret, message, hashlib.sha256).hexdigest()

    def agent_token_verifier(self, token: str) -> str:
        return hmac.new(self.secret, f"agent-token:{token}".encode("utf-8"), hashlib.sha256).hexdigest()
