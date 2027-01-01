#!/usr/bin/env python3
"""Deterministic synthetic preview server for the macro task console.

Safety boundary:

* Every ``/api/`` byte is a synthetic fixture declared in this file. Nothing is
  read from a board, state directory, credential or running service, and no
  daemon, Worker, model call or production connection is started. Responses are
  labelled by the ``X-Hey-My-Buddy-Preview: synthetic-fixture-data`` header.
* The server binds ``127.0.0.1`` only (ephemeral port by default).
* It never reads or sets a browser cookie. ``hey_my_buddy_console_session`` is scoped
  to host ``127.0.0.1`` without a port, so emitting one here could clobber a
  real private console on another port; the fixed synthetic session and CSRF
  strings exist only inside the JSON snapshot.
* ``POST /api/command`` serves
  read operations (``workflow_get``,
  ``message_list``, ``selection_get``, ``selection_list``, ``buddy_list``)
  with fixed-shape fixture payloads. A harness check (``capabilities``)
  answers synthetic rows and ``profile_start`` answers a synthetic
  unavailable reason without probing or starting anything. Operations the
  0.15.1 browser allowlist removed (decide/continue/acknowledge/takeover/
  per-run cancel/retry and friends) answer ``METHOD_NOT_FOUND`` exactly like
  the real console. A user policy publication applies to the case's in-memory
  catalogue and node record. Its command receipt and edits are case-local.
  ``macro_task_pause``, ``macro_task_resume`` and ``macro_task_end`` return
  service-shaped replies with instance-local command receipts and project their
  synthetic effects through subsequent reads. The deletion preview and confirmed
  deletion, plus provider cooldown clearing, operate only
  on an instance's in-memory synthetic records; no files, processes, sessions
  or Git objects are removed.
* Fixture records reuse the same field names as the console DTOs
  (``apps/console/src/macro-task-types.ts`` and the console snapshot/task views).
  The list includes six summary-only rows to exercise grouped paging, the
  original task timelines and ADR-032 empty, folder, none and Git delivery
  scenes. Reads reflect that server's synthetic controls and deletion. Those
  actions advance its cursor; deletion removes the target from later reads.
* Session content is an in-memory ACP-shaped fixture. Its byte offsets mimic grouped JSONL; reads never open a session file or inspect a harness home.

Usage::

    python tests/probes/macro_task_console_preview.py --assets ABS_PATH
    python tests/probes/macro_task_console_preview.py --assets ABS_PATH --palette
    python tests/probes/macro_task_console_preview.py --assets ABS_PATH --scenario truncated
    python tests/probes/macro_task_console_preview.py --assets ABS_PATH --smoke
    python tests/probes/macro_task_console_preview.py --check
    python tests/probes/macro_task_console_preview.py --emit-fixtures DIR

Scenarios: ``normal`` (complete), ``truncated`` (explicit row/span/event truncation), ``error``
(timeline reads fail with a 503 envelope while the list stays readable), and ``readme``
(a bilingual product story for documentation captures, selected with ``--language en|zh``).

``--emit-fixtures DIR`` writes the deterministic fixture tree a frontend
regression test consumes: the exact JSON bodies of the three regression scenarios
(``normal``, ``truncated``, ``error``) plus
``manifest.json``, which lists each file with its endpoint, its exact request
parameters, its HTTP status and the parser outcome (``accepted``, or
``rejected`` with the expected ``ApiError`` code). ``incompatible/`` holds
deliberately wrong shapes a strict parser must refuse; each documents its
``mutation``. The mode needs no ``--assets`` and writes nothing else.

The fixture keeps recorded cancellations, partial outputs and token usage.
Current ADR-032 projections add empty macro tasks, folder project kinds, fixed
results for checkout ``none``, Git integration sources and version 2 three-way
verification. Micro task ``workflow_get`` views carry ``cancellation`` and
``interruption``; artifacts add ``partial``/``verified``/``final`` flags, ``kind`` may be
``partial-output`` and an artifact may carry ``cumulativePatch``; integration
verification adds ``hostPaths``; task views, attempts and turns carry a
per-attempt ``tokenUsage`` (``null`` when unknown, never a zero); and the
console snapshot adds four harness rows with provider cooling facts, current
model correspondences, a profile and recorded profile runs.
Absent or unknown values stay explicitly null.

The asset directory is Host-supplied; the repository's current bundle lives at
``src/hey_my_buddy/console/assets``.

Session view fixtures (GET /api/tasks/<taskId>/attempts/<attemptId>/session):
``preview-run-a1/att-a1-2`` is a paginated Codex session; its failed command
starts on the earlier page and finishes on the latest page. The long command
keeps 2,400 output lines and ``FULL_OUTPUT_END``.
``preview-run-a1-h1/att-h1-2`` is a multi-page session of over three thousand
records, for scrolling from the latest page back to the beginning.
``preview-run-a3/att-a3-1``
is a running Claude Code session; ``preview-run-b10/att-b10-1`` is an ended
Claude read/search session. ``preview-run-b1/att-b1-2`` is a ZCode session
with tool inputs, and ``att-b1-1`` models an older input-free projection.
``preview-run-b9/att-b9-2`` is a DSH question/answer session.
``preview-run-a1-router/att-router-a1`` is a Router decision session.
``preview-run-a2-router-abstention/att-router-a2-abstention`` is a review-mode
Router abstention tied to its recorded routing span.
Error pairs are listed in SESSION_ERRORS below.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import signal
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import Any

from hey_my_buddy.blackboard.tasks.macro_tasks import LIST_FIRST_LIMIT, LIST_GROUP_LIMIT
from hey_my_buddy.errors import BoardError
from hey_my_buddy.protocol import schemas

PREVIEW_HEADER = "X-Hey-My-Buddy-Preview"
PREVIEW_VALUE = "synthetic-fixture-data"
SCENARIOS = ("normal", "truncated", "error", "readme", "domains", "nodes")
SYNTHETIC_CSRF = "synthetic-preview-csrf-not-a-credential"
SYNTHETIC_SESSION_ID = "synthetic-preview-session-not-a-credential"


def host_actor() -> dict[str, str]:
    return {"role": "host"}


FIXTURE_DAY = datetime(2026, 9, 27, tzinfo=timezone.utc)
OBSERVED_AT = "2026-09-27T10:00:00.000Z"
# Emitted parser fixtures use the fixed fixture clock, so two independent
# emissions are byte-identical. The live browser server uses its own clock,
# keeping the visible cooldown inside the product's 24-hour maximum.
_cooling_clock = FIXTURE_DAY + timedelta(hours=10) if {"--emit-fixtures", "--check"} & set(sys.argv) \
    else datetime.now(timezone.utc)
COOLING_UNTIL = (_cooling_clock + timedelta(minutes=30)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
HEAD = 21
MAX_BODY_BYTES = 1024 * 1024
MAX_ASSET_BYTES = 8 * 1024 * 1024

MACRO_TASK_ID = re.compile(r"^(macro-[A-Za-z0-9-]{1,120}|run:[A-Za-z0-9._:-]{1,128})$")
RUN_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9._-]+$")
INTEGER = re.compile(r"^[0-9]{1,7}$")
CONSOLE_ID = re.compile(r"^[0-9a-f]{24}$")

MACRO_A = "macro-11111111-1111-4111-8111-111111111111"
MACRO_B = "macro-22222222-2222-4222-8222-222222222222"
MACRO_C = "macro-33333333-3333-4333-8333-333333333333"
MACRO_INPUT = "macro-55555555-5555-4555-8555-555555555555"
MACRO_PALETTE = "macro-44444444-4444-4444-8444-444444444444"
MACRO_EMPTY = "macro-66666666-6666-4666-8666-666666666666"
MACRO_FOLDER = "macro-77777777-7777-4777-8777-777777777777"
MACRO_DELIVERY = "macro-88888888-8888-4888-8888-888888888888"
MACRO_REMOTE = "macro-99999999-9999-4999-8999-999999999999"
REMOTE_RUNS = ("preview-run-macro", "preview-run-scratch", "preview-run-retired-remote")
STANDALONE = "preview-run-c1"
STANDALONE_GROUP = f"run:{STANDALONE}"
# Ordinary regression scenarios also exercise list pagination; authored scenes
# can select a smaller list without inheriting these unrelated rows.
LIST_PADDING_COUNT = 6

PROJECTS = {
    "alpha": {"id": "synthetic-preview-alpha", "kind": "git", "path": "/synthetic-preview/hey-my-buddy",
              "label": "hey-my-buddy"},
    "beta": {"id": "synthetic-preview-beta", "kind": "git", "path": "/synthetic-preview/dsh-harness",
             "label": "dsh-harness"},
    "folder": {"id": "synthetic-preview-folder", "kind": "folder", "path": "/synthetic-preview/field-notes",
               "label": "field-notes"},
    "retired": {"id": "synthetic-preview-retired", "kind": "folder", "path": None,
                "label": "历史远端任务 · 54ab"},
}
CFG_FLASH = {"harness": "dsh", "provider": "deepseek-official", "model": "deepseek-flash", "effort": "max"}
CFG_CODEX = {"harness": "codex", "provider": "openai", "model": "gpt-5-codex", "effort": "high"}
CFG_GLM = {"harness": "zcode", "provider": "zai", "model": "glm-5", "effort": "high"}
CFG_CLAUDE = {"harness": "claude", "provider": "anthropic", "model": "claude-opus-5-5", "effort": "high"}
CONFIGS = (CFG_FLASH, CFG_CODEX, CFG_GLM, CFG_CLAUDE)
MODEL_IDS = {
    "deepseek-flash": "00000000-0000-4000-8000-000000000001",
    "deepseek-v4-pro": "00000000-0000-4000-8000-000000000002",
    "gpt-5-codex": "00000000-0000-4000-8000-000000000003",
    "gpt-5-mini": "00000000-0000-4000-8000-000000000004",
    "glm-5": "00000000-0000-4000-8000-000000000005",
    "claude-opus-5-5": "00000000-0000-4000-8000-000000000006",
    "claude-sonnet-5-5": "00000000-0000-4000-8000-000000000007",
    "claude-haiku-4-5": "00000000-0000-4000-8000-000000000008",
}
PROFILE_UNAVAILABLE_REASON = {"code": "profile-web-unsupported", "params": {}}
ROUTER_BUDDY = CFG_CODEX
ROUTER_BUDDY_ID = ":".join(ROUTER_BUDDY[key] for key in ("harness", "provider", "model", "effort"))
ROUTING_FACT_KEYS = ("routerBuddyIds", "routerIdentities", "routerBuddyId", "routerBuddy", "routerIndex",
                     "routingMode", "modelResponseWaitSeconds", "routerRetryIntervalSeconds", "routerProblem", "exploration")
#: The synthetic model catalogue: every model with its reasoning-effort levels,
#: and the levels that are enabled. The four buddies above, which the runs use,
#: are among them. The other rows only fill the catalogue, so that the models
#: table shows every kind of row: several levels, a model nobody enabled, a
#: pending model, a new one, and a harness that is not logged in.
CATALOG = (
    ("dsh", "deepseek-official", "deepseek-flash", ("off", "max"), ("off", "max")),
    ("dsh", "deepseek-official", "deepseek-v4-pro", ("high", "max"), ()),
    ("dsh", "deepseek-partner", "deepseek-flash", ("max",), ("max",)),
    ("codex", "openai", "gpt-5-codex", ("medium", "high", "max"), ("high", "max")),
    ("codex", "openai", "gpt-5-mini", ("low", "medium", "high", "max"), ("high",)),
    ("zcode", "zai", "glm-5", ("high", "max"), ("high",)),
    ("claude", "anthropic", "claude-opus-5-5", ("medium", "high", "max"), ("high",)),
    ("claude", "anthropic", "claude-sonnet-5-5", ("low", "medium", "high", "max"), ()),
    ("claude", "anthropic", "claude-haiku-4-5", ("default",), ()),
)
#: The harness whose buddies cannot work in the preview, and the recorded reason.
LOGGED_OUT_HARNESS = "claude"
PENDING_MODEL = ("zcode", "zai", "glm-5")
#: The one 503 message both the server's error scenario and the emitted
#: ``error/`` fixtures use, so the frontend test asserts the same string.
ERROR_SCENARIO_MESSAGE = "synthetic preview: simulated read failure (--scenario error)"
#: The synthetic harness quota failure the schema-15 fixtures model.
QUOTA_ERROR = "synthetic preview: harness quota exhausted before completion"
#: A terminal Host or Lead cancellation of a stopped micro task, never a worker success claim.
CANCELLATION_KEYS = {"cancellationId", "attemptId", "executionStatus", "note", "reason",
                     "artifactId", "actor", "createdAt"}
INTERRUPTION_KEYS = {"eventId", "actor", "note"}
TOKEN_USAGE_KEYS = {"inputTokens", "cachedInputTokens", "outputTokens", "source", "scope"}

#: ``--emit-fixtures`` manifest: the scenario order and exact fixture files
#: (entries are sorted by scenario, then path).
EMIT_SOURCE = "tests/probes/macro_task_console_preview.py"
EMIT_SCENARIOS = ("normal", "truncated", "error")
EMIT_LAYOUT = {
    "normal": ("console.json", "macro-tasks.json", "messages-preview-run-a1.json", "messages-preview-run-a3.json",
               "messages-preview-run-b8.json", "messages-preview-run-b9.json",
               "nodes-live-mesh.json", "nodes-live.json", "runtime-version.json", "tasks.json",
               "timeline-macro-a.json", "timeline-macro-b.json", "timeline-macro-c.json", "timeline-macro-delivery.json",
               "timeline-macro-empty.json", "timeline-macro-folder.json", "timeline-macro-input.json",
               "timeline-macro-remote.json", "timeline-standalone.json",
               "workflow-audit-preview-run-a1.json", "workflow-audit-preview-run-a2.json",
               "workflow-preview-run-a1.json", "workflow-preview-run-a2.json", "workflow-preview-run-a4.json",
               "workflow-preview-run-b1-h1.json", "workflow-preview-run-b1.json", "workflow-preview-run-b10.json",
               "workflow-preview-run-b2.json", "workflow-preview-run-b3.json",
               "workflow-preview-run-b4.json", "workflow-preview-run-b5.json",
               "workflow-preview-run-b6.json", "workflow-preview-run-b7.json", "workflow-preview-run-b8.json",
               "workflow-preview-run-b9.json", "workflow-preview-run-d1.json", "workflow-preview-run-d2.json",
               "workflow-preview-run-d3.json", "workflow-preview-run-d4.json",
               "workflow-preview-run-d5-h1.json", "workflow-preview-run-d5-h2.json", "workflow-preview-run-d5.json",
               "workflow-preview-run-d6.json",
               "workflow-preview-run-git-commits.json", "workflow-preview-run-git-patch.json",
               "workflow-preview-run-input-native.json", "workflow-preview-run-input-preflight.json",
               "workflow-preview-run-macro.json", "workflow-preview-run-none-read.json", "workflow-preview-run-none-write.json",
               "workflow-preview-run-retired-remote.json", "workflow-preview-run-scratch.json"),
    "truncated": ("console.json", "macro-tasks.json", "timeline-macro-a.json", "workflow-preview-run-a1.json"),
    "error": ("console.json", "macro-tasks.json", "timeline-macro-a.json", "workflow-preview-run-a1.json"),
    "incompatible": ("snapshot-legacy-single-router.json", "snapshot-missing-session.json",
                     "snapshot-missing-tasks.json", "workflow-missing-state.json"),
}

MARKER_EVENTS = {"dispatch": "task.submitted", "decide": "workflow.workspace_resolved",
                 "continue": "workflow.continued", "integrate": "workflow.integration_recorded",
                 "accept": "workflow.acknowledged", "reject": "workflow.acknowledged",
                 "cancel": "workflow.host_cancelled", "interrupt": "workflow.interrupted",
                 "takeover": "workflow.takeover"}
#: The preview's browser command allowlist: five reads, profile availability,
#: settings operations, synthetic work controls and the two deletion operations.
ALLOWED_OPERATIONS = (
    "selection_get", "selection_list", "buddy_list", "workflow_get", "message_list", "user_policy_publish",
    "model_catalog_refresh", "macro_task_pause", "macro_task_resume", "macro_task_end",
    "capabilities", "reminder_settings_set",
    "macro_task_deletion_preview", "macro_task_delete", "cooling_clear", "profile_start",
    "concurrency_group_create", "concurrency_group_update", "concurrency_group_assign", "concurrency_group_delete",
    "cooling_group_create", "cooling_group_update", "cooling_group_assign", "cooling_group_delete",
    "node_list", "node_rename", "node_pair", "node_revoke", "node_account_scope", "node_workspace_root", "harness_set",
    "storage_plan", "storage_apply",
    "mesh_configure", "mesh_invite", "mesh_invite_revoke", "mesh_pair", "inbound_list", "inbound_stop", "inbound_revoke",
)
#: Operations the 0.15.1 read-only repair removed from the browser surface.
REMOVED_OPERATIONS = (
    "task_cancel", "task_retry", "task_acknowledge", "workflow_submit",
    "workflow_decide", "workflow_continue", "workflow_takeover", "workflow_cancel",
    "workflow_interrupt", "workflow_conclude",
    "workflow_acknowledge", "workflow_scope_amend", "workflow_workspace_resolve",
    "workflow_integration_record", "workspace_cleanup_plan", "workspace_cleanup_apply", "workflow_suggest",
)
#: Reads served by the synthetic preview.
PREVIEW_READ_OPERATIONS = ("workflow_get", "message_list", "selection_get", "selection_list", "buddy_list")

STATUS_BY_CODE = {"INVALID_ARGUMENT": 400, "PAIRING_NOT_FOUND": 404, "C4_UNAVAILABLE": 503, "METHOD_NOT_FOUND": 404, "NOT_FOUND": 404, "FORBIDDEN": 403,
                  "UNSUPPORTED": 501, "SERVICE_UNAVAILABLE": 503,
                  "INTERNAL_ERROR": 500, "MESSAGE_TOO_LARGE": 413,
                  "REVISION_CONFLICT": 409, "CONFLICT": 409, "ALIAS_CONFLICT": 409, "PAIRING_CONFLICT": 409,
                  "BRIDGE_TOKEN_MISMATCH": 409, "BRIDGE_IN_USE": 409, "MACRO_TASK_NOT_SETTLED": 409,
                  "SESSION_NOT_INTEGRATED": 501, "SESSION_NOT_RECORDED": 404,
                  "SESSION_DELETED": 410, "SESSION_INVALID_RECORD": 422, "SESSION_UNREADABLE": 500,
                  "PLAN_EXPIRED": 409, "STORAGE_INCOMPLETE": 503, "WORKSPACE_UNSAFE": 409, "WORKSPACE_UNAVAILABLE": 409}

SESSION_LONG = ("preview-run-a1", "att-a1-2")
SESSION_VERY_LONG = ("preview-run-a1-h1", "att-h1-2")
SESSION_RUNNING = ("preview-run-a3", "att-a3-1")
SESSION_ROUTER = ("preview-run-a1-router", "att-router-a1")
SESSION_ROUTER_DECISION = {
    "callId": "router-submit-accepted",
    "decision": {
        "domainNodeId": "preview-domain-ui", "taskType": "change",
        "buddyId": "dsh:deepseek-official:deepseek-flash:max", "note": "合成任务由 DeepSeek Flash 执行。",
        "evidence": [{"kind": "modelProfile", "ref": "deepseek-flash"}],
    },
}
SESSION_ROUTER_REVIEW = ("preview-run-a2-router-abstention", "att-router-a2-abstention")
SESSION_CLAUDE = ("preview-run-b10", "att-b10-1")
SESSION_ZCODE = ("preview-run-b1", "att-b1-2")
SESSION_ZCODE_OLD = ("preview-run-b1", "att-b1-1")
SESSION_DSH = ("preview-run-b9", "att-b9-2")
SESSION_MACRO_REMOTE = ("preview-run-macro", "att-preview-run-macro")
SESSION_PAIRS = (SESSION_LONG, SESSION_VERY_LONG, SESSION_RUNNING, SESSION_ROUTER, SESSION_ROUTER_REVIEW,
                 SESSION_CLAUDE, SESSION_ZCODE, SESSION_ZCODE_OLD, SESSION_DSH, SESSION_MACRO_REMOTE)
SESSION_ERRORS = {
    ("preview-run-a2", "att-a2-1"): (501, "SESSION_NOT_INTEGRATED", "session.not-integrated",
                                       "Session projection is not integrated for this harness"),
    ("preview-run-b3", "att-b3-1"): (404, "SESSION_NOT_RECORDED", "session.not-recorded",
                                       "This attempt has no session record"),
    ("preview-run-d1", "att-d1-1"): (410, "SESSION_DELETED", "session.deleted",
                                       "The session record was deleted"),
    ("preview-run-b7", "att-b7-1"): (422, "SESSION_INVALID_RECORD", "session.invalid-record",
                                        "The session record is invalid"),
    ("preview-run-a1", "att-a1-1"): (500, "SESSION_UNREADABLE", "session.unreadable",
                                       "The session record could not be read"),
}

ASSET_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8", ".map": "application/json; charset=utf-8",
    ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".ico": "image/x-icon", ".woff": "font/woff",
    ".woff2": "font/woff2", ".ttf": "font/ttf", ".txt": "text/plain; charset=utf-8",
    ".wasm": "application/wasm",
}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "font-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")

SETUP_PAGE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>工作目标预览：合成夹具</title>
<style>body{{font:16px system-ui,sans-serif;max-width:760px;margin:8vh auto;padding:0 24px;color:#20332e;background:#f4f7f5}}
code{{background:#e5ece8;padding:2px 6px;border-radius:4px}}pre{{background:#fff;padding:16px;border-radius:10px;white-space:pre-wrap}}</style>
<h1>合成预览：资产目录没有 index.html</h1>
<p><strong>此地址只提供合成夹具数据，不是真实黑板，也不会启动任何后台进程。</strong></p>
<p><code>{assets}</code> 下缺少 <code>index.html</code>；JSON 接口仍然可用：</p>
<pre>{endpoints}</pre></html>"""


class PreviewError(Exception):
    def __init__(self, code: str, message: str, **details: Any):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


def error_envelope(code: str, message: str, **details: Any) -> dict:
    """The one error body the server sends and the emitted error fixtures reuse."""
    return {"ok": False, "error": {"code": code, "message": message, **({"details": details} if details else {})}}


def instant(hour: int, minute: int, second: int = 0) -> str:
    return (FIXTURE_DAY + timedelta(hours=hour, minutes=minute, seconds=second)
            ).isoformat(timespec="milliseconds").replace("+00:00", "Z")


EXECUTION_NODE_ID = "00000000-0000-4000-8000-000000000045"
REMOTE_NODE_ID = "00000000-0000-4000-8000-000000000046"
REVOKED_NODE_ID = "00000000-0000-4000-8000-000000000047"
PREVIEW_BOARD_ID = "00000000-0000-4000-8000-000000000048"
REMOTE_BOARD_ID = "00000000-0000-4000-8000-000000000049"
PREVIEW_BRIDGE_ID = "00000000-0000-4000-8000-000000000061"
LOCAL_NODE = {"nodeId": EXECUTION_NODE_ID, "nodeName": f"node-{EXECUTION_NODE_ID[:4]}", "userAlias": "local",
              "alias": "local", "isLocal": True, "accountScope": "shared", "peerBoardId": None, "bridgeId": None,
              "platform": "synthetic", "arch": "synthetic", "trustState": "active", "relayRoute": None,
              "createdAt": instant(0, 0), "updatedAt": instant(0, 0)}
REMOTE_NODE = {**LOCAL_NODE, "nodeId": REMOTE_NODE_ID, "nodeName": "Windows lab", "userAlias": None,
               "alias": "Windows lab", "isLocal": False, "accountScope": "separate", "peerBoardId": REMOTE_BOARD_ID,
               "bridgeId": PREVIEW_BRIDGE_ID,
               "platform": "Windows", "arch": "AMD64", "relayRoute": f"hmb-node-{REMOTE_NODE_ID}"}
REVOKED_NODE = {**REMOTE_NODE, "nodeId": REVOKED_NODE_ID, "nodeName": "Retired runner", "alias": "Retired runner", "trustState": "revoked",
                "relayRoute": f"hmb-node-{REVOKED_NODE_ID}", "accountScope": "shared", "peerBoardId": None, "bridgeId": None}

BRIDGE_NODE_ID = "00000000-0000-4000-8000-000000000051"
OFFLINE_NODE_ID = "00000000-0000-4000-8000-000000000052"
TICKET_NODE_ID = "00000000-0000-4000-8000-000000000053"
PREVIEW_BRIDGE = "https://bridge.synthetic.invalid"
SECOND_BRIDGE_ID = "00000000-0000-4000-8000-000000000062"
SECOND_BRIDGE = "https://bridge-two.synthetic.invalid"
PREVIEW_SEED = "iroh://" + "5" * 64


def extra_mesh_node(node_id: str, name: str, bridge_id: str) -> dict:
    return {**REMOTE_NODE, "nodeId": node_id, "nodeName": name, "alias": name, "platform": "Linux", "arch": "x86_64",
            "accountScope": "shared", "peerBoardId": None, "relayRoute": f"hmb-node-{node_id}", "bridgeId": bridge_id}


MESH_NODES = (extra_mesh_node(BRIDGE_NODE_ID, "Singapore GPU", SECOND_BRIDGE_ID),
              extra_mesh_node(OFFLINE_NODE_ID, "Lab ARM box", PREVIEW_BRIDGE_ID))
REMOTE_WORKSPACES = tuple(
    {"workspaceId": f"ws-{index:032x}", "nodeId": node["nodeId"], "nodeAlias": node["alias"],
     "state": "active", "createdAt": instant(0, index)}
    for index, node in enumerate((MESH_NODES[0], REMOTE_NODE), 1)
)
TICKET_PEER = {"nodeId": TICKET_NODE_ID, "nodeName": "Dev VM", "platform": "linux", "arch": "x86_64",
               "boardId": "00000000-0000-4000-8000-000000000057", "contractVersion": "0.86.0",
               "relayRoute": f"hmb-node-{TICKET_NODE_ID}"}
INBOUND_PEER = {"boardId": REMOTE_BOARD_ID, "peerNodeId": REMOTE_NODE_ID, "peerNodeName": REMOTE_NODE["nodeName"],
                "pairedAt": instant(8, 12), "state": "active", "activeCount": 1, "bridgeId": PREVIEW_BRIDGE_ID}
INBOUND_EXECUTION = {
    "boardId": REMOTE_BOARD_ID, "nodeId": EXECUTION_NODE_ID, "generation": 1,
    "taskId": "00000000-0000-4000-8000-000000000058", "attemptId": "00000000-0000-4000-8000-000000000059",
    "ledgerId": "00000000-0000-4000-8000-000000000060", "sourceNodeName": REMOTE_NODE["nodeName"],
    "status": "running", "stopped": False, "cancelRequested": False, "stopInitiator": None, "terminationReason": None,
    "acceptedAt": instant(9, 12), "startedAt": instant(9, 12, 5), "finishedAt": None,
    "displayHarness": "codex", "displayModel": "gpt-5-codex",
}


def preview_nodes(multinode: bool, mesh: bool) -> tuple[dict, ...]:
    if mesh:
        return ({**LOCAL_NODE, "platform": "macOS", "arch": "ARM64"},
                {**REMOTE_NODE, "accountScope": "shared"}, *MESH_NODES)
    if multinode:
        return (LOCAL_NODE, REMOTE_NODE, MESH_NODES[0], REVOKED_NODE)
    return (LOCAL_NODE,)


SERVICE_FIELDS = ("nodeId", "harness", "provider", "model")


def execution_target(state: PreviewState | None = None, run_id: str | None = None) -> dict:
    node = execution_node(state, run_id)
    return {key: node[key] for key in ("nodeId", "alias", "isLocal")}


def execution_node(state: PreviewState | None = None, run_id: str | None = None) -> dict:
    if run_id in REMOTE_RUNS:
        return REMOTE_NODE
    node_id = REMOTE_NODE_ID if state is not None and state.multinode and run_id == "preview-run-a1" else EXECUTION_NODE_ID
    return next(node for node in execution_nodes(state) if node["nodeId"] == node_id)


def execution_nodes(state: PreviewState | None = None) -> list[dict]:
    if state is None or state.policy_db is None:
        return [LOCAL_NODE.copy()] if state is None else [node.copy() for node in preview_nodes(state.multinode, state.mesh_topology)]
    from hey_my_buddy.blackboard.store.db import execution_node_view, ordered_execution_nodes
    return [execution_node_view(row) for row in ordered_execution_nodes(state.policy_db)]


def _bridge_peers(state: PreviewState) -> dict[str, list[dict]]:
    peers: dict[str, list[dict]] = {item["bridgeId"]: [] for item in state.mesh_bridges}

    def peer(node_id, kind, rtt=None):
        return {"nodeId": node_id, "relayId": f"hmb-node-{node_id}", "status": "Alive" if kind else "Dead",
                "routeCount": 3 if kind else 0, "selectedPath": {
                    "kind": kind, "rttMs": rtt, "sentBytes": 18_400_000, "receivedBytes": 7_100_000,
                } if kind else None}

    home, lab = PREVIEW_BRIDGE_ID, SECOND_BRIDGE_ID
    if state.multinode:
        peers.setdefault(home, []).append(peer(REMOTE_NODE_ID, "direct_ipv4", 1.4))
        peers.setdefault(lab, []).append(peer(BRIDGE_NODE_ID, "bridge", 38.2))
    if state.mesh_topology:
        peers.setdefault(home, []).append(peer(OFFLINE_NODE_ID, None))
    if state.discovery_paired:
        peers.setdefault(home, []).append(peer(TICKET_NODE_ID, "direct_ipv6", 2.8))
    return peers


def bridge_views(state: PreviewState | None = None) -> list[dict]:
    if state is None:
        return []
    def origin(item):
        if not item.get('bridge'):
            return None
        url = urllib.parse.urlsplit(item['bridge'])
        return f"{url.scheme}://{url.netloc.rsplit('@', 1)[-1]}"

    peers = _bridge_peers(state)
    return [{'bridgeId': item['bridgeId'], 'label': item.get('label'), 'configured': True, 'state': 'online',
             'relayId': f'hmb-node-{EXECUTION_NODE_ID}', 'bridgeUrl': origin(item),
             'seedUrl': PREVIEW_SEED, 'peers': peers.get(item['bridgeId'], []), 'lastError': None}
            for item in state.mesh_bridges]


def workspace_root_view(path: str | None) -> dict:
    default_root = "/synthetic-preview/state/workspaces"
    base = path.rstrip("/") + "/hmb" if path else default_root
    units = len((base + "/w-aaaaaaaaaaaaaa-000001/work.removing").encode("utf-16-le")) // 2
    warnings = []
    if units > 120:
        warnings.append("The managed removal path exceeds the recommended 120 Windows UTF-16 units.")
    if path and (not path.isascii() or any(char.isspace() for char in path)):
        warnings.append("Spaces or non-ASCII characters in the workspace root may affect scientific computing tools.")
    return {"workspaceRoot": path, "defaultRoot": default_root, "defaultCacheRoot": "/synthetic-preview/state/r",
            "windowsUtf16Units": units, "windowsRemainingUnits": 259 - units, "warnings": warnings}


def nodes_live(state: PreviewState | None = None) -> dict:
    bridges = bridge_views(state)
    result = {"boardId": PREVIEW_BOARD_ID, 'bridges': bridges,
              'c4': {'available': True, 'version': '0.9.0-rc.9', 'pinnedVersion': '0.9.0-rc.9',
                     'minimumVersion': '0.9.0-rc.9', 'source': 'private'}, "inboundPeers": [],
              "inboundExecutions": [], "activeExecutionsByNode": {}, "activeInvites": [], "authRevokedNodeIds": [],
              "workspaceRoot": workspace_root_view(state.workspace_root if state is not None else None)}
    if state is None or not bridges:
        return result
    state.active_invites = {key: invite for key, invite in state.active_invites.items()
                            if invite['expiresAt'] > time.time()}
    result['activeInvites'] = sorted(state.active_invites.values(), key=lambda invite: invite['expiresAt'])
    if state.mesh_topology:
        result["activeExecutionsByNode"] = {EXECUTION_NODE_ID: 1, REMOTE_NODE_ID: 1}
    result.update(inboundPeers=list(state.inbound_peers.values()), inboundExecutions=list(state.inbound_executions.values()))
    return result


def buddy_view(identity: dict | None, state: PreviewState | None = None, run_id: str | None = None) -> dict | None:
    if identity is None:
        return None
    node = execution_node(state, run_id)
    alias = None
    if state is not None and state.policy_db is not None:
        fields = (identity["harness"], identity["provider"], identity["model"], identity["effort"])
        row = state.policy_db.execute(
            "SELECT alias FROM buddies WHERE node_id=? AND harness=? AND provider=? AND model=? AND effort=?",
            (node["nodeId"], *fields),
        ).fetchone()
        alias = row["alias"] if row is not None else None
    return {**identity, "nodeId": node["nodeId"], "nodeAlias": node["alias"], "alias": alias}


def routing_view(record: dict, state: PreviewState | None) -> dict:
    return {
        **record,
        **{key: buddy_view(record[key], state) for key in ("routerBuddy", "selectedBuddy") if key in record},
        **({"routerIdentities": [buddy_view(identity, state) for identity in record["routerIdentities"]]}
           if "routerIdentities" in record else {}),
    }


def long_title(text: str, limit: int = 200) -> str:
    pad = " synthetic-preview-long-title-padding"
    value = text
    while len(value) < limit:
        value += pad
    return value[:limit]


def digest(tag: str) -> str:
    return hashlib.sha256(f"synthetic-preview:{tag}".encode()).hexdigest()


def reason(code: str, **params: Any) -> dict:
    """A program fact; all author-supplied text lives in a separate note."""
    return {"code": code, "params": params}


# --------------------------------------------------------------------------- #
# Fixture records (the payloads themselves, not a board simulation)            #
# --------------------------------------------------------------------------- #
def attempt(attempt_id: str, turn_index: int, state: str, confirmed: bool, started: str,
            finished: str | None, buddy: dict | None, *, error: str | None = None,
            result: str | dict | None = None, disposition: str = "completed",
            usage: dict | None = None, expected_seconds: int = 1800,
            stop_initiator: str | None = None, cancel_requested_at: str | None = None,
            grace_deadline: str | None = None, result_status: str | None = None,
            termination_reason: str | None = None, release_reason: dict | None = None,
            turn_state: str | None = None, issues: list[dict] | None = None) -> dict:
    # `result` is the stored worker receipt: {"status", "result", "shutdownConfirmed"},
    # exactly what store.task_result unpacks; the adapter payload nests under `result`.
    # `usage` is the ADR-018 per-attempt token usage: null when the record is
    # unknown, never a synthetic zero.
    receipt = None if result is None else {"status": result_status or ("failed" if error else "ok"),
                                           "result": result if isinstance(result, dict) else {"finalText": result}, "shutdownConfirmed": confirmed,
                                           "terminationReason": termination_reason or ("harness-error" if error else "completed")}
    return {"attemptId": attempt_id, "turnId": f"turn-{attempt_id}", "turnIndex": turn_index,
            "generation": turn_index, "state": state, "shutdownConfirmed": confirmed,
            "startedAt": started, "finishedAt": finished, "buddy": buddy,
            "error": error, "result": receipt, "disposition": disposition, "usage": usage,
            "issues": issues if issues is not None else [],
            "expectedSeconds": expected_seconds,
            "stopInitiator": stop_initiator, "cancelRequestedAt": cancel_requested_at,
            "graceDeadline": grace_deadline,
            "releaseReason": release_reason,
            "turnState": turn_state,
            "uncertain": state == "uncertain" or (state == "finished" and not confirmed)}


def usage(source: str, input_tokens: int | None, cached_input_tokens: int | None,
          output_tokens: int | None) -> dict:
    """One ADR-018 per-attempt token usage record (never session-cumulative).

    ``inputTokens`` always includes the cached tokens; ``cachedInputTokens`` is
    a subset and must not be added again.
    """
    return {"inputTokens": input_tokens, "cachedInputTokens": cached_input_tokens,
            "outputTokens": output_tokens, "source": source, "scope": "attempt"}


def patch_for(run_id: str, paths: list[str]) -> dict:
    """A synthetic cumulative patch from the run workspace input to an output."""
    return {"baseCommit": digest(f"{run_id}-input")[:40],
            "path": f"/synthetic-preview/patches/{run_id}.patch", "sha256": digest(f"{run_id}-patch"),
            "changedPaths": list(paths)}


def cancellation_record(cancellation_id: str, *, attempt_id: str | None, execution_status: str, note: str,
                        artifact_id: str | None, actor: dict[str, str], created_at: str,
                        reason: dict | None = None) -> dict:
    """One terminal cancellation of a stopped micro task (`workflow_cancellations`)."""
    return {"cancellationId": cancellation_id, "attemptId": attempt_id, "executionStatus": execution_status,
            "note": note, "reason": reason, "artifactId": artifact_id, "actor": actor,
            "createdAt": created_at}


def interruption_record(*, actor: dict[str, str] | None, note: str | None) -> dict:
    """One recorded interrupt request (`workflow.interrupted` and its helpers)."""
    return {"eventId": 0, "actor": actor, "note": note}


def span(span_id: str, kind: str, start: str, end: str | None, state: str, *, attempt_id: str | None = None,
         request_id: str | None = None, buddy: dict | None = None,
         confirmed: bool | None = None, uncertain: bool = False, generation: int | None = None,
         disposition: str | None = None, error: str | None = None, request_reason: dict | None = None,
         summary: str | None = None, decision_task: str | None = None,
         turn_index: int | None = None, result_status: str | None = None,
         routing_record: dict | None = None) -> dict:
    view = {"spanId": span_id, "kind": kind, "startAt": start, "endAt": end, "state": state,
            "attemptId": attempt_id, "turnId": f"turn-{attempt_id}" if attempt_id and kind != "routing" else None,
            "turnIndex": turn_index, "requestId": request_id, "buddy": buddy,
            "shutdownConfirmed": confirmed, "uncertain": uncertain,
            "clockSkew": bool(start and end and end < start)}
    extras = {"generation": generation, "disposition": disposition, "error": error,
              "reason": request_reason, "summary": summary, "decisionTaskId": decision_task}
    view.update({key: value for key, value in extras.items() if value is not None})
    if routing_record is not None:
        view["decisionId"] = routing_record["decisionId"]
        view["routing"] = {key: routing_record[key] for key in
                           (*ROUTING_FACT_KEYS, "selectedBuddy", "reason", "note", "policyCheck", "usage")}
    if kind in ("execution", "routing") and state in ("finished", "rejected"):
        view["resultStatus"] = result_status or ("failed" if error else "ok")
    return view


def marker(at: str, kind: str, *, actor: dict[str, str] | None = None, note: str | None = None,
           **extra: Any) -> dict:
    names = {"request_id": "requestId", "artifact_id": "artifactId", "integration_id": "integrationId",
             "continuation_id": "continuationId", "attempt_id": "attemptId"}
    return {"seq": 0, "runId": None, "kind": kind, "at": at,
            "verdict": None, "state": None, "strategy": None, "note": note,
            "actor": actor, "attemptId": None,
            "requestId": None, "artifactId": None, "integrationId": None, "continuationId": None,
            "eventKind": MARKER_EVENTS[kind], **{names.get(key, key): value for key, value in extra.items()}}


ACTIVE_REQUEST = {
    "requestId": "req-a2-2", "decisionId": None, "routing": False, "state": "open",
    "createdAt": instant(9, 20), "decidedAt": None,
    "summary": "需要 Host 决定是否允许在合成预览中访问外部样例仓库（等待中）",
    "reason": None,
}
LEAD_REQUEST = {
    "requestId": "req-b4-1", "decisionId": None, "routing": False, "state": "open",
    "createdAt": instant(7, 25), "decidedAt": None,
    "summary": "请由 Lead 确定后续核对范围",
    "reason": None,
}
def routing(decision_id: str, task_id: str, status: str, selected: dict | None, note: str,
            constraints: dict, *,
            attempt_id: str,
            user_outcome: str = "none",
            elapsed_ms: int = 180000, tool_calls: int = 3,
            mode: str = "review",
            program_reason: dict | None = None) -> dict:
    """One recorded routing decision, shaped like ``workflow._routing_view``."""
    return {"status": status, "decisionId": decision_id, "taskId": task_id, "attemptId": attempt_id,
            "generation": 1, "selectedBuddy": ({**{key: selected[key] for key in ("harness", "provider", "model", "effort")}, "alias": None} if selected else None), "reason": program_reason, "note": note,
            "routerBuddyIds": [ROUTER_BUDDY_ID], "routerIdentities": [ROUTER_BUDDY],
            "routerBuddyId": ROUTER_BUDDY_ID, "routerBuddy": ROUTER_BUDDY, "routerIndex": 0,
            "exploration": {"quota": False, "reselected": False, "preferredBuddyId": None},
            "routingMode": mode, "modelResponseWaitSeconds": 60, "routerRetryIntervalSeconds": 600, "routerProblem": None,
            "constraints": constraints,
            "requiredCapabilities": [], "routingBasis": None,
            "source": "model-selection" if decision_id else None,
            "policyCheck": {"hardConstraints": constraints,
                            "userPreference": user_outcome},
            "usage": {"elapsedMs": elapsed_ms, "toolCalls": tool_calls}}


ROUTING_A1 = routing("preview-decision-a1", "preview-run-a1-router", "completed", CFG_FLASH,
                     "合成预览：选择 DeepSeek Flash；符合委派偏好，偏离用户偏好以缩短路由等待。",
                     {}, attempt_id="att-router-a1", user_outcome="alternative",
                     mode="fast",
                     elapsed_ms=60000, tool_calls=0)
ROUTING_A1.update(routerBuddyIds=["dsh:deepseek-official:deepseek-flash:max"],
                  routerIdentities=[CFG_FLASH], routerBuddyId="dsh:deepseek-official:deepseek-flash:max",
                  routerBuddy=CFG_FLASH, domainNodeId="preview-domain-ui",
                  domainNodeName="界面工程", taskType="change",
                  exploration={"quota": True, "reselected": True,
                               "preferredBuddyId": "dsh:deepseek-official:deepseek-v4-pro:max"})
ROUTING_A2 = routing("preview-decision-a2", "preview-run-a2-router", "failed", None,
                     "合成预览：候选超出路由边界，等待 Host 选择配置。", {"harness": "claude"},
                     attempt_id="att-router-a2", program_reason=reason("router-out-of-bounds", bound="constraints"))
ROUTING_A3 = routing("preview-decision-a3", "preview-run-a3-router", "cancelled", None,
                     "合成预览：Host 取消路由并显式指定执行配置。", {"harness": "claude"},
                     attempt_id="att-router-a3", program_reason=reason("decision-cancelled"))
ROUTING_A2_ABSTENTION = routing("preview-decision-a2-abstention", "preview-run-a2-router-abstention",
                               "needs-host", None, "合成预览：证据不足，主动放弃选择并等待 Host。",
                               {"harness": "claude"}, elapsed_ms=60000, tool_calls=2,
                               attempt_id="att-router-a2-abstention", program_reason=reason("router-abstained"))
ROUTING_A4 = routing("preview-decision-a4", "preview-run-a4-router", "needs-host", None,
                     "合成预览：所有候选均在冷却，等待 Host 决定。", {"harness": "dsh", "provider": "deepseek-official"},
                     attempt_id="att-router-a4", program_reason=reason("all-candidates-cooling",
                                                               retryAt=COOLING_UNTIL))
ROUTING_A4.update(taskId=None, attemptId=None, generation=None, routerBuddyId=None, routerBuddy=None,
                  routerIndex=None, routerIdentities=[], routingMode=None, modelResponseWaitSeconds=None, usage=None,
                  source="no-candidate")
ROUTING_A4["routingBasis"] = {
    "candidateCount": 0, "excludedBuddies": [], "overloadedModelServices": [], "coolingBuddies": [
        {"buddyId": f"dsh:deepseek-official:{model}:max", "harness": "dsh",
         "provider": "deepseek-official", "model": model, "effort": "max", "note": None,
         "coolingUntil": COOLING_UNTIL}
        for model in ("deepseek-flash", "deepseek-v4-pro")],
}
ROUTING_B9 = routing("preview-decision-b9-reassign", "preview-run-b9-router-reassign", "completed", CFG_FLASH,
                     "合成预览：前一 buddy 在模型开始前被额度拒绝，重新路由到 DSH。", {},
                     attempt_id="att-router-b9-reassign", mode="fast", elapsed_ms=15000, tool_calls=0)


def decision_result(record: dict) -> dict:
    """The structured result of DecisionAdapter.collect, not a Worker finalText."""
    selected = record["selectedBuddy"]
    ok = record["status"] in ("completed", "needs-host")
    return {
        "operation": "select", "status": "ok" if ok else "error",
        "requested": record["constraints"], "resolved": None, "observed": None,
        "modelStarted": True, "nativeIdentity": None,
        "usage": record["usage"], "toolEvidence": [], "harnessVersion": "synthetic-preview",
        "nativeEvidence": None, "nativeFailure": None, "correctionCount": 0,
        "inputVerification": None,
        **{key: record[key] for key in ROUTING_FACT_KEYS},
        "stopEvidence": {"shutdownConfirmed": True, "native": "stopped",
                         "nativeInterruptRequested": False, "nativeInterruptAcknowledged": False},
        **({"decision": {"domainNodeId": None, "taskType": "change", "buddyId": ":".join(selected[key] for key in ("harness", "provider", "model", "effort")) if selected else None,
                         "note": record["note"], "evidence": []}} if ok else
           {"code": "router-out-of-bounds" if record["status"] == "failed" else "cancelled"}),
    }


def run(run_id: str, *, project: str | None, title: str | None, title_source: str, task_text: str, created: str,
        updated: str, state: str, status: str, category: str, buddy: dict | None,
        parent: str | None = None,
        group: str | None = None, lead_owner: tuple[str, str] | None = None,
        accepted: str | None = None, result: bool = False,
        artifacts: list[dict] | None = None,
        integrations: list[dict] | None = None, routing: dict | None = None,
        active_request: dict | None = None, spans: list[dict] | None = None,
        markers: list[dict] | None = None, attempts: list[dict] | None = None,
        shutdown_confirmed: bool = True, micro_task: bool = True, adapter: str | None = None,
        continuation_count: int = 0, expected_seconds: int = 1800,
        model_response_wait_seconds: int | None = None, revision: int = 3,
        delegation_authority: bool = False,
        messages: list[dict] | None = None,
        continuations: list[dict] | None = None, activity: dict | None = None,
        cancellation: dict | None = None, interruption: dict | None = None,
        checkout: str = "worktree", access: str = "write") -> dict:
    return {
        "runId": run_id, "parentRunId": parent, "group": group, "project": project, "title": title,
        "titleSource": title_source, "task": task_text, "createdAt": created, "updatedAt": updated,
        "state": state, "status": status, "category": category, "buddy": buddy,
        "acceptedAt": accepted,
        "leadOwner": lead_owner,
        "resultAvailable": result,
        "artifacts": artifacts or [], "integrations": integrations or [], "routing": routing,
        "activeRequest": active_request, "spans": spans or [], "markers": markers or [],
        "attempts": attempts or [], "shutdownConfirmed": shutdown_confirmed,
        "adapter": adapter, "continuationCount": continuation_count,
        **({"modelResponseWaitSeconds": model_response_wait_seconds} if adapter == "decision"
           else {"expectedSeconds": expected_seconds}),
        "revision": revision,
        "delegationAuthority": delegation_authority,
        "messages": messages or [], "continuations": continuations or [],
        "activity": activity,
        "cancellation": cancellation,
        "interruption": interruption,
        "checkout": checkout, "access": access,
        "kind": ("decision" if adapter == "decision" else "execution") if not micro_task else "micro-task",
    }


def artifact(artifact_id: str, attempt_id: str, diff_path: str,
             paths: list[str], *, kind: str = "output", partial: bool = False,
             verified: bool = True, final: bool = True,
             cumulative_patch: dict | None = None) -> dict:
    # ADR-018: a sealed partial output is `partial-output` with
    # partial/verified/final = true/false/false and is never the final artifact.
    view = {"artifactId": artifact_id, "kind": kind, "contentForm": "sealed-inline-v1", "attemptId": attempt_id,
            "turnId": f"turn-{attempt_id}", "manifestSha256": digest(f"{artifact_id}-manifest"),
            "diffPath": diff_path, "diffSha256": digest(f"{artifact_id}-diff"),
            "changedPaths": paths, "partial": partial, "verified": verified, "final": final,
            "sealedEvidence": {"snapshotSha256": digest(f"{artifact_id}-snapshot"),
                               "tree": digest(f"{artifact_id}-tree")[:40]}}
    if cumulative_patch is not None:
        view["cumulativePatch"] = cumulative_patch
        view["integrationSource"] = {"kind": "patch", "baseCommit": cumulative_patch["baseCommit"],
                                     "path": cumulative_patch["path"], "sha256": cumulative_patch["sha256"]}
    return view


def delivery_artifact(artifact_id: str, attempt_id: str, *, source: str) -> dict:
    run_id = "preview-run-git-commits" if source == "commits" else "preview-run-git-patch"
    commit = digest(f"{artifact_id}-worker-head")[:40]
    paths = ["src/import/parse.py", "tests/test_import.py"]
    view = artifact(artifact_id, attempt_id, f"/synthetic-preview/diffs/{artifact_id}.patch", paths,
                    cumulative_patch=patch_for(run_id, paths))
    view["contentForm"] = "record-reference"
    view["recordFile"] = {"path": f"<state>/outputs/{artifact_id}.json", "sha256": digest(f"{artifact_id}-record")}
    del view["manifestSha256"]
    view["sealedEvidence"] = {"snapshotSha256": digest(f"{artifact_id}-snapshot"),
                              "tree": digest(f"{artifact_id}-tree")[:40]}
    view["integrationSource"] = ({"kind": "commits", "baseCommit": digest(f"{run_id}-input")[:40],
                                  "headCommit": commit} if source == "commits" else
                                 {"kind": "patch", "baseCommit": digest(f"{run_id}-input")[:40],
                                  "path": f"/synthetic-preview/patches/{run_id}.patch",
                                  "sha256": digest(f"{run_id}-patch")})
    return view


def result_artifact(artifact_id: str, run_id: str, attempt_id: str, *, access: str) -> dict:
    return {"artifactId": artifact_id, "kind": "result", "contentForm": "result-reference",
            "attemptId": attempt_id, "turnId": f"turn-{attempt_id}", "sourceTaskId": run_id,
            "runId": run_id, "generation": 1,
            "resultFile": {"path": f"<state>/attempts/{run_id}/{attempt_id}/result-receipt.json",
                           "sha256": digest(f"{artifact_id}-result")},
            "createdAt": instant(9, 32 if access == "read" else 38),
            **({"unsealedChanges": True} if access == "write" else {})}


def artifact_views(entry: dict) -> list[dict]:
    """Every seal of a run as the compact record lists it. The outputs carry the flags of a partial output only;
    the seal of what the micro task was delegated with has no attempt and no source task, and each turn is
    sealed with its input and its shared refs, none of which has an output."""
    base = digest(f"{entry['runId']}-input")[:40]
    if entry["checkout"] == "none":
        return entry["artifacts"]
    seal = {"path": entry["cwd"], "baseCommit": base, "inputCommit": base}
    seals = [{"artifactId": f"seal-{entry['runId']}-input", "kind": "input", "attemptId": None, "turnId": None,
              "sourceTaskId": None, "contentForm": "sealed-inline-v1", "manifestSha256": digest(f"{entry['runId']}-input-seal"),
              "createdAt": entry["createdAt"], **seal}]
    for item in entry["attempts"]:
        for kind in ("turn-input", "shared-refs"):
            view = {"artifactId": f"seal-{item['attemptId']}-{kind}", "kind": kind, "attemptId": item["attemptId"],
                    "turnId": item["turnId"], "sourceTaskId": entry["runId"], "contentForm": "sealed-inline-v1",
                    "manifestSha256": digest(f"{item['attemptId']}-{kind}"), "createdAt": item["startedAt"]}
            seals.append({**view, **seal} if kind == "turn-input" else
                         {**view, "sharedStash": {"state": "observed", "entryCount": 0}})
    outputs = [item if item["kind"] == "partial-output"
               else {key: value for key, value in item.items() if key not in ("partial", "verified", "final")}
               for item in entry["artifacts"]]
    return [*outputs, *seals]


def integration(integration_id: str, artifact_id: str, attempt_id: str, *,
                host_paths: list[str] | None = None) -> dict:
    return {"integrationId": integration_id, "artifactId": artifact_id, "attemptId": attempt_id,
            "state": "verified", "strategy": "merge",
            "target": {"kind": "git", "path": PROJECTS["alpha"]["path"],
                       "ref": "refs/heads/synthetic-preview", "repositoryId": digest("repo")[:40],
                       "checkoutId": digest("checkout")[:40]},
            "sourceTree": digest("source-tree")[:40],
            "beforeCommit": digest("before")[:40], "afterCommit": digest("after")[:40],
            "beforeTree": digest("before-tree")[:40], "afterTree": digest("after-tree")[:40],
            "verification": {"matchingPaths": [], "differingPaths": [], "missingPaths": [],
                             "hostPaths": list(host_paths or [])}, "note": "synthetic preview integration record", "actor": host_actor(),
            "createdAt": None}


def integration_v2(integration_id: str, artifact_id: str, attempt_id: str, *, adjusted: bool) -> dict:
    conflicting = ["src/import/parse.py"] if adjusted else []
    adjustments = ["src/import/parse.py"] if adjusted else []
    return {"integrationId": integration_id, "runId": "preview-run-git-patch" if adjusted else "preview-run-git-commits",
            "artifactId": artifact_id, "attemptId": attempt_id, "state": "verified",
            "strategy": "three-way-adjusted" if adjusted else "three-way",
            "target": {"kind": "checkout", "path": PROJECTS["alpha"]["path"],
                       "ref": "refs/heads/synthetic-preview", "projectId": PROJECTS["alpha"]["id"]},
            "sourceTree": digest(f"{artifact_id}-source-tree")[:40],
            "beforeCommit": digest(f"{artifact_id}-before")[:40],
            "afterCommit": digest(f"{artifact_id}-after")[:40],
            "beforeTree": digest(f"{artifact_id}-before-tree")[:40],
            "afterTree": digest(f"{artifact_id}-after-tree")[:40],
            "verification": {"version": 2, "mergeBaseCommit": digest(f"{artifact_id}-merge-base")[:40],
                             "expectedTree": digest(f"{artifact_id}-expected-tree")[:40],
                             "matchingPaths": ["tests/test_import.py"], "differingPaths": [],
                             "missingPaths": [], "conflictingPaths": conflicting,
                             "adjustments": adjustments,
                             "hostPaths": ["docs/release.md"] if adjusted else [],
                             "note": "保留目标分支的日期解析规则，调整导入校验的调用；补充发布记录。" if adjusted
                                     else "已核对任务书、封存证据及目标树。"},
            "note": "已核对封存改动、冲突处的调整和补充的发布记录。" if adjusted else "已核对目标树。",
            "actor": host_actor(), "createdAt": instant(9, 48 if adjusted else 40)}


def message(message_id: str, attempt_id: str | None, question: str, *, created: str, state: str,
            reason: dict | None = None,
            delivered: str | None = None, answer: str | None = None,
            answered: str | None = None, delivery_mode: str | None = None) -> dict:
    """One inquiry as ``message_list`` returns it; ``taskId`` is set when the run is assembled."""
    return {"messageId": message_id, "taskId": None, "attemptId": attempt_id, "inquiryId": message_id,
            "direction": "question", "author": host_actor(),
            "question": question, "questionBytes": len(question.encode()),
            "questionSha256": digest(f"question-{message_id}"), "state": state, "reason": reason,
            "delivery": ({**({"deliveredAt": delivered} if delivered else {}),
                          **({"admittedDelivery": delivery_mode} if delivery_mode else {})} or None),
            "answer": ({"text": answer, "bytes": len(answer.encode()), "via": "tool", "toolCallId": None,
                        "at": answered, "truncated": False, "source": "native"} if answer else None),
            "createdAt": created, "updatedAt": answered or delivered or created, "revision": 2}


def continuation(continuation_id: str, attempt_id: str, text: str, *, request_id: str | None,
                 created: str, note: str | None = None) -> dict:
    """One Host continuation as the audit lists it: the input the next turn was given."""
    return {"continuationId": continuation_id, "kind": "manual", "state": "consumed", "requestId": request_id,
            "note": note, "input": text,
            "attemptId": attempt_id, "turnId": f"turn-{attempt_id}",
            "createdAt": created, "consumedAt": created}


def input_rejection_runs() -> list[dict]:
    """Two model-free input failures, frozen at local and native admission."""
    entries = []
    for suffix, known, buddy in (("input-preflight", True, CFG_CODEX), ("input-native", False, CFG_CLAUDE)):
        form = "cli-app-server" if known else "cli-stream-json"
        limit = {"state": "known" if known else "unknown", "form": form,
                 "scope": "turn-start-text", "source": "synthetic-preview-declaration"}
        sizes = {"role": 1000, "task": 1000000, "hostInput": 20000,
                 "context": 26000, "delivery": 1000, "format": 577}
        measured = {"unit": "unicode-scalars", "total": sum(sizes.values()), "parts": sizes}
        if known:
            limit.update(value=1048576, unit="unicode-scalars", versions=["synthetic-1.0"])
        else:
            limit["note"] = "Synthetic declaration has no numeric limit."
            measured.update(utf8Bytes=sum(sizes.values()) * 2,
                            utf8Parts={key: size * 2 for key, size in sizes.items()})
        failure = {"version": 1, "stage": "preflight" if known else "native-admission",
                   "harness": {"name": buddy["harness"], "form": form, "version": "synthetic-1.0"},
                   "limit": limit, "measurement": measured,
                   "nativeRequestSent": not known, "modelStarted": False}
        if not known:
            failure.update(nativeMethod="synthetic/admit", nativeCode="input_too_large",
                           max_chars=1000000, actual_chars=1048577, message="Synthetic input rejection.")
        run_id, attempt_id, request_id = f"preview-run-{suffix}", f"att-{suffix}", f"req-{suffix}"
        explanation = reason("workflow.input-rejected", harness=buddy["harness"])
        title = "本地核对拒收输入" if known else "原生拒收输入（声明上限未知）"
        entries.append(run(run_id, project="alpha", group=MACRO_INPUT, title=title, title_source="title",
            task_text="合成输入拒收：核对声明、实际总量与六个部分。", created=instant(1, 40), updated=instant(1, 42),
            state="awaiting-host", status="failed", category="host", buddy=buddy, result=True,
            active_request={"requestId": request_id, "decisionId": None, "routing": False, "state": "open",
                            "summary": "Synthetic input rejection", "reason": explanation, "inputFailure": failure,
                            "createdAt": instant(1, 42), "decidedAt": None},
            attempts=[attempt(attempt_id, 1, "finished", True, instant(1, 41), instant(1, 42), buddy,
                              error="Synthetic input rejection", disposition="attention", result_status="failed",
                              result={"code": "HARNESS_INPUT_REJECTED", "inputFailure": failure})],
            spans=[span(f"execution:{attempt_id}", "execution", instant(1, 41), instant(1, 42), "finished",
                        attempt_id=attempt_id, buddy=buddy, confirmed=True, generation=1, turn_index=1,
                        result_status="failed", error="Synthetic input rejection"),
                   span(f"host:{request_id}", "host", instant(1, 42), None, "open", request_id=request_id,
                        summary="Synthetic input rejection")],
            markers=[marker(instant(1, 40), "dispatch", actor=host_actor())]))
    return entries


def build_runs() -> dict[str, dict]:
    """The micro tasks, including a parked Lead, and four internal routing rows."""
    runs = [
        run("preview-run-a1", project="alpha", group=MACRO_A,
            title=long_title("工作目标时间轴：预览服务器合成夹具与只读接口验证 —— 这是一个刻意加长的委派标题，"
                             "用来检查列表两行截断、时间轴标签单行省略、详情头部两行截断与 title 完整文本；"),
            title_source="title",
            task_text="设计并实现工作目标时间轴的只读预览夹具，核对列表、时间轴与详情在长标题下的截断。",
            created=instant(6, 0), updated=instant(7, 5), state="accepted", status="completed",
            category="ended", buddy=CFG_CODEX, accepted=instant(7, 5),
            result=True,
            spans=[
                span("queue:att-a1-1", "queue", instant(6, 0), instant(6, 2), "admitted",
                     attempt_id="att-a1-1"),
                span("routing:att-router-a1", "routing", instant(6, 2), instant(6, 5), "finished",
                     attempt_id="att-router-a1", confirmed=True, decision_task="preview-run-a1-router",
                     disposition="completed", routing_record=ROUTING_A1),
                span("execution:att-a1-1", "execution", instant(6, 5), instant(6, 40), "finished",
                     attempt_id="att-a1-1", buddy=CFG_FLASH, confirmed=True, generation=1,
                     disposition="completed", turn_index=1),
                span("host:req-a1-1", "host", instant(6, 40), instant(6, 44), "resolved",
                     request_id="req-a1-1", request_reason=reason("workspace-scope-violation", conflictIds=["conflict-a1"]),
                     summary="需要 Host 处置工作树中超出授权范围的改动"),
                span("queue:att-a1-2", "queue", instant(6, 45), instant(6, 46), "admitted",
                     attempt_id="att-a1-2"),
                span("execution:att-a1-2", "execution", instant(6, 46), instant(7, 0), "finished",
                     attempt_id="att-a1-2", buddy=CFG_CODEX, confirmed=True, generation=2,
                     disposition="completed", turn_index=2),
            ],
            attempts=[
                attempt("att-a1-1", 1, "finished", True, instant(6, 5), instant(6, 40), CFG_FLASH,
                        result="合成预览：第一轮完成并确认停止。",
                        usage=usage("dsh-native", 12000, 9000, 1500)),
                attempt("att-a1-2", 2, "finished", True, instant(6, 46), instant(7, 0), CFG_CODEX,
                        result="合成预览：第二轮完成并确认停止。",
                        usage=usage("codex-native", 20000, 15000, 800), expected_seconds=900),
            ],
            markers=[
                marker(instant(6, 0), "dispatch", actor=host_actor()),
                marker(instant(6, 44), "decide", actor=host_actor(), request_id="req-a1-1"),
                marker(instant(6, 45), "continue", actor=host_actor(), continuation_id="cont-a1-1"),
                marker(instant(7, 3), "integrate", actor=host_actor(), artifact_id="art-a1",
                       integration_id="int-a1", strategy="merge", state="verified"),
                marker(instant(7, 5), "accept", actor=host_actor(), artifact_id="art-a1", verdict="accepted"),
            ],
            artifacts=[artifact("art-a1", "att-a1-2", "/synthetic-preview/diffs/a1.diff",
                                ["tests/probes/macro_task_console_preview.py"],
                                cumulative_patch=patch_for("preview-run-a1", ["tests/probes/macro_task_console_preview.py"]))],
            integrations=[integration("int-a1", "art-a1", "att-a1-2",
                                      host_paths=["docs/reference/console.md"])],
            routing=ROUTING_A1,
            messages=[
                message("inq-a1-1", "att-a1-1", "目前读到哪个文件了？", created=instant(6, 20),
                        state="answered", delivered=instant(6, 20, 4), answered=instant(6, 21),
                        answer="正在核对 tests/probes/macro_task_console_preview.py 的夹具；还剩路径与合成数据两处。"),
                message("inq-a1-2", "att-a1-1", "收到请回复。", created=instant(6, 41),
                        state="unavailable", reason=reason("inquiry-no-live-agent")),
                # Put while no turn was executing, and naming no attempt: it belongs to the turn that came next.
                message("inq-a1-3", None, "上一轮停下了吗？", created=instant(6, 42),
                        state="discarded", reason=reason("inquiry-root-turn-ended")),
            ],
            continuations=[continuation("cont-a1-1", "att-a1-2", "继续。核对恢复后的合成样例目录及路径边界。",
                                        request_id=None, created=instant(6, 45), note="恢复后继续")]),
        run("preview-run-a1-h1", project="alpha", group=MACRO_A,
            title="补充 schema 升级离线副本的验证测试", title_source="title",
            task_text="为 board_prepare 的离线副本补充验证测试，覆盖行数不变与来源文件哈希不变。",
            created=instant(6, 20), updated=instant(6, 55), state="delivered", status="completed",
            category="review", buddy=CFG_GLM, result=True,

            spans=[
                span("queue:att-h1-1", "queue", instant(6, 20), instant(6, 24), "admitted",
                     attempt_id="att-h1-1"),
                span("execution:att-h1-1", "execution", instant(6, 24), instant(6, 36), "finished",
                     attempt_id="att-h1-1", buddy=CFG_GLM, confirmed=True, generation=1,
                     disposition="completed", turn_index=1,
                     error="synthetic preview failure: test command timed out"),
                span("queue:att-h1-2", "queue", instant(6, 36), instant(6, 38), "admitted",
                     attempt_id="att-h1-2"),
                span("execution:att-h1-2", "execution", instant(6, 38), instant(6, 55), "finished",
                     attempt_id="att-h1-2", buddy=CFG_GLM, confirmed=True, generation=2,
                     disposition="completed", turn_index=2),
            ],
            attempts=[
                attempt("att-h1-1", 1, "finished", True, instant(6, 24), instant(6, 36), CFG_GLM,
                        error="synthetic preview failure: test command timed out",
                        result="synthetic preview failure: test command timed out",
                        usage=None),
                attempt("att-h1-2", 2, "finished", True, instant(6, 38), instant(6, 55), CFG_GLM,
                        result="合成预览：重试后通过。",
                        usage=usage("zcode-native", 8000, 2000, 1200)),
            ],
            markers=[marker(instant(6, 20), "dispatch", actor=host_actor())],
            artifacts=[artifact("art-a1h", "att-h1-2", "/synthetic-preview/diffs/a1h.diff", ["tests/python/test_board_prepare.py"])]),
        run("preview-run-a1-h1-h1", project="alpha", group=MACRO_A,
            title="核对离线副本的跨平台路径边界", title_source="task",
            task_text="核对 Windows 与 macOS 下离线副本路径大小写与分隔符的边界记录。",
            created=instant(6, 56), updated=instant(7, 2), state="executing", status="reconciliation-needed",
            category="active", buddy=CFG_CLAUDE, result=True, shutdown_confirmed=False,

            spans=[
                span("queue:att-h2-1", "queue", instant(6, 56), instant(6, 57), "admitted",
                     attempt_id="att-h2-1"),
                span("execution:att-h2-1", "execution", instant(6, 57), instant(7, 2), "finished",
                     attempt_id="att-h2-1", buddy=CFG_CLAUDE, confirmed=False, uncertain=True,
                     generation=1, disposition="completed", turn_index=1),
            ],
            attempts=[attempt("att-h2-1", 1, "finished", False, instant(6, 57), instant(7, 2), CFG_CLAUDE,
                              result="合成预览：结果已收到，但停止未确认。",
                              usage=None)],
            markers=[marker(instant(6, 56), "dispatch", actor=host_actor())]),
        run("preview-run-a2", project="alpha", group=MACRO_A,
            title="修正 Host 等待片段与决定标记的渲染", title_source="title",
            task_text="修正第一轮时间轴中等待 Host 的开放片段、决定标记与边界请求的呈现。",
            created=instant(8, 30), updated=instant(9, 20), state="awaiting-host", status="completed",
            category="host", buddy=CFG_CLAUDE, result=True, continuation_count=1,
            routing=ROUTING_A2_ABSTENTION,
            active_request=ACTIVE_REQUEST,
            spans=[
                span("queue:att-a2-1", "queue", instant(8, 30), instant(8, 33), "admitted",
                     attempt_id="att-a2-1"),
                span("routing:att-router-a2", "routing", instant(8, 33), instant(8, 36), "finished",
                     attempt_id="att-router-a2", confirmed=True, decision_task="preview-run-a2-router",
                     disposition="completed", result_status="failed", routing_record=ROUTING_A2,
                     error="synthetic preview: routing bounds rejected"),
                span("execution:att-a2-1", "execution", instant(8, 36), instant(8, 55), "finished",
                     attempt_id="att-a2-1", buddy=CFG_GLM, confirmed=True, generation=1,
                     disposition="completed", turn_index=1),
                span("host:req-a2-1", "host", instant(8, 55), instant(9, 1), "resolved",
                     request_id="req-a2-1", request_reason=reason("workspace-scope-violation", conflictIds=["conflict-a2"]),
                     summary="合成预览：Host 采纳了超出授权范围的改动"),
                span("routing:att-router-a2-abstention", "routing", instant(9, 0), instant(9, 1), "finished",
                     attempt_id="att-router-a2-abstention", confirmed=True, disposition="abstention",
                     decision_task="preview-run-a2-router-abstention", routing_record=ROUTING_A2_ABSTENTION),
                span("queue:att-a2-2", "queue", instant(9, 1), instant(9, 2), "admitted",
                     attempt_id="att-a2-2"),
                span("execution:att-a2-2", "execution", instant(9, 2), instant(9, 20), "finished",
                     attempt_id="att-a2-2", buddy=CFG_CLAUDE, confirmed=True, generation=2,
                     disposition="assistance", turn_index=2),
                span("host:req-a2-2", "host", instant(9, 20), None, "open", request_id="req-a2-2",
                     summary="需要 Host 决定是否允许在合成预览中访问外部样例仓库（等待中）"),
            ],
            attempts=[
                attempt("att-a2-1", 1, "finished", True, instant(8, 36), instant(8, 55), CFG_GLM,
                        result="合成预览：第一轮结束，交给 Host 决定。",
                        usage=usage("zcode-native", 6000, 4000, 900)),
                attempt("att-a2-2", 2, "finished", True, instant(9, 2), instant(9, 20), CFG_CLAUDE,
                        disposition="assistance", result="合成预览：第二轮结束，需要 Host 决定。",
                        usage=usage("claude-native", 9500, 7000, 1100)),
            ],
            markers=[
                marker(instant(8, 30), "dispatch", actor=host_actor()),
                marker(instant(9, 1), "continue", actor=host_actor(), continuation_id="cont-a2-1"),
                marker(instant(9, 1), "decide", actor=host_actor(), request_id="req-a2-1"),
            ],
            continuations=[continuation("cont-a2-1", "att-a2-2", "工作区已采纳；改用 Claude 继续，保留第一轮的结论。",
                                        request_id="req-a2-1", created=instant(9, 1))]),
        run("preview-run-a3", project="alpha", group=MACRO_A,
            title="修正折叠区间的键盘焦点顺序", title_source="title",
            task_text="修正第一轮时间轴中折叠空闲区间的键盘焦点顺序，并补充可访问性检查。",
            created=instant(9, 35), updated=instant(9, 39), state="executing", status="running",
            category="active", buddy=CFG_CLAUDE, shutdown_confirmed=False, routing=ROUTING_A3,
            expected_seconds=600,
            spans=[
                span("queue:att-a3-1", "queue", instant(9, 35), instant(9, 36), "admitted",
                     attempt_id="att-a3-1"),
                span("routing:att-router-a3", "routing", instant(9, 36), instant(9, 39), "finished",
                     attempt_id="att-router-a3", confirmed=True, decision_task="preview-run-a3-router",
                     disposition="cancelled", result_status="cancelled", routing_record=ROUTING_A3),
                span("execution:att-a3-1", "execution", instant(9, 39), None, "executing",
                     attempt_id="att-a3-1", buddy=CFG_CLAUDE, confirmed=False, generation=1,
                     disposition="completed", turn_index=1),
            ],
            attempts=[attempt("att-a3-1", 1, "executing", False, instant(9, 39), None, CFG_CLAUDE,
                              usage=None, expected_seconds=600)],
            markers=[marker(instant(9, 35), "dispatch", actor=host_actor())],
            activity={"phase": "tool-running", "observedAt": instant(9, 41), "eventSeq": 12,
                      "lastToolActivityAt": instant(9, 41), "toolName": "Bash",
                      "counts": {"modelTurns": 7, "toolCalls": 23}},
            messages=[message("inq-a3-1", "att-a3-1", "测试跑了很久还没有结束，卡在哪一步？", created=instant(9, 55), state="delivered", delivered=instant(9, 55, 3))]),
        run("preview-run-a4", project="alpha", group=MACRO_A,
            title="等待全部候选冷却结束", title_source="title",
            task_text="核对冷却中的候选，等待 Host 决定下一步。",
            created=instant(9, 43), updated=instant(9, 44), state="awaiting-host", status="queued",
            category="host", buddy=None, routing=ROUTING_A4,
            active_request={"requestId": "req-a4-cooling", "decisionId": ROUTING_A4["decisionId"], "routing": True,
                            "state": "open", "summary": None, "reason": ROUTING_A4["reason"],
                            "createdAt": instant(9, 44), "decidedAt": None},
            spans=[span("host:req-a4-cooling", "host", instant(9, 44), None, "open",
                        request_id="req-a4-cooling")],
            markers=[marker(instant(9, 43), "dispatch", actor=host_actor())]),
        run("preview-run-b1", project="beta", group=MACRO_B,
            title=long_title("DSH 插件在 Windows 路径下的沙箱回归排查与修复记录，包含长标题截断检查："),
            title_source="title",
            task_text="排查 DSH 插件在 Windows 路径下的沙箱回归，修复后等待最终验收。",
            created=instant(3, 0), updated=instant(5, 35), state="delivered", status="completed",
            category="review", buddy=CFG_GLM, result=True, continuation_count=1,
            delegation_authority=True,

            spans=[
                span("queue:att-b1-1", "queue", instant(3, 0), instant(3, 4), "admitted",
                     attempt_id="att-b1-1"),
                span("execution:att-b1-1", "execution", instant(3, 4), instant(3, 30), "finished",
                     attempt_id="att-b1-1", buddy=CFG_GLM, confirmed=True, generation=1,
                     disposition="completed", turn_index=1),
                span("queue:att-b1-2", "queue", instant(5, 1), instant(5, 2), "admitted",
                     attempt_id="att-b1-2"),
                span("execution:att-b1-2", "execution", instant(5, 2), instant(5, 30), "finished",
                     attempt_id="att-b1-2", buddy=CFG_GLM, confirmed=True, generation=2,
                     disposition="completed", turn_index=2),
            ],
            attempts=[
                attempt("att-b1-1", 1, "finished", True, instant(3, 4), instant(3, 30), CFG_GLM,
                        result="合成预览：第一轮探测完成。",
                        usage=usage("zcode-native", None, None, 4200)),
                attempt("att-b1-2", 2, "finished", True, instant(5, 2), instant(5, 30), CFG_GLM,
                        result="合成预览：修复完成，等待验收。",
                        usage=usage("zcode-native", 15000, 11000, 2200)),
            ],
            markers=[
                marker(instant(3, 0), "dispatch", actor=host_actor()),
                marker(instant(4, 1), "takeover", actor=host_actor()),
                marker(instant(5, 1), "continue", actor=host_actor(), continuation_id="cont-b1-1"),
                marker(instant(5, 35), "integrate", actor=host_actor(), artifact_id="art-b1",
                       integration_id="int-b1", strategy="merge", state="verified"),
            ],
            artifacts=[artifact("art-b1", "att-b1-2", "/synthetic-preview/diffs/b1.diff",
                                ["harnesses/dsh/plugins/sandbox.js"])],
            integrations=[integration("int-b1", "art-b1", "att-b1-2", host_paths=[])]),
        run("preview-run-b1-h1", project="beta", group=MACRO_B, lead_owner=("preview-run-b1", "turn-att-b1-1"),
            title="整理 macOS 与 Windows 沙箱规则差异清单", title_source="title",
            task_text="整理两个平台的沙箱规则差异清单。",
            created=instant(3, 10), updated=instant(3, 25), state="cancelled", status="cancelled",
            category="ended", buddy=CFG_GLM, result=True,

            spans=[
                span("queue:att-b1h-1", "queue", instant(3, 10), instant(3, 11), "admitted",
                     attempt_id="att-b1h-1"),
                span("execution:att-b1h-1", "execution", instant(3, 11), instant(3, 25), "finished",
                     attempt_id="att-b1h-1", buddy=CFG_GLM, confirmed=True, generation=1,
                     disposition="completed", turn_index=1,
                     error="synthetic preview cancellation: Lead cancelled the micro task", result_status="cancelled"),
            ],
            attempts=[attempt("att-b1h-1", 1, "finished", True, instant(3, 11), instant(3, 25), CFG_GLM,
                              error="synthetic preview cancellation: Lead cancelled the micro task",
                              result="synthetic preview cancellation: Lead cancelled the micro task",
                              usage=usage("zcode-native", 2500, 1500, 300),
                              stop_initiator="lead", cancel_requested_at=instant(3, 24, 30),
                              grace_deadline=instant(3, 25, 15), result_status="cancelled", termination_reason="wrap-up")],
            interruption=interruption_record(actor={"role": "lead", "id": "preview-run-b1"}, note="Lead 接手剩余工作"),
            artifacts=[artifact("art-b1h-partial", "att-b1h-1", "/synthetic-preview/diffs/b1h.partial.diff",
                                ["harnesses/dsh/plugins/sandbox-rules.md"],
                                kind="partial-output", partial=True, verified=False, final=False,
                                cumulative_patch=patch_for("preview-run-b1-h1",
                                                           ["harnesses/dsh/plugins/sandbox-rules.md"]))],
            cancellation=cancellation_record("preview-conclusion-b1-h1", attempt_id="att-b1h-1",
                                       execution_status="interrupted",
                                       note="synthetic preview cancellation: Lead cancelled the micro task",
                                       artifact_id="art-b1h-partial",
                                       actor={"role": "lead", "id": "preview-run-b1"}, created_at=instant(3, 25)),
            markers=[marker(instant(3, 10), "dispatch", actor={"role": "lead", "id": "preview-run-b1"}),
                     marker(instant(3, 24, 30), "interrupt", actor={"role": "lead", "id": "preview-run-b1"}, stopInitiator="lead", note="Lead 接手剩余工作"),
                     marker(instant(3, 26), "cancel", actor={"role": "lead", "id": "preview-run-b1"}, state="interrupted")]),
        run("preview-run-b2", project="beta", group=MACRO_B,
            lead_owner=("preview-run-b1", "turn-att-b1-2"),
            title="封存配额耗尽时的部分输出", title_source="title",
            task_text="排查执行器在配额耗尽后仍未封存部分输出的路径，并补齐封存记录。",
            created=instant(6, 5), updated=instant(6, 26), state="cancelled", status="cancelled",
            category="ended", buddy=CFG_GLM, result=True,

            spans=[
                span("queue:att-b2-1", "queue", instant(6, 5), instant(6, 7), "admitted",
                     attempt_id="att-b2-1"),
                span("execution:att-b2-1", "execution", instant(6, 7), instant(6, 26), "finished",
                     attempt_id="att-b2-1", buddy=CFG_GLM, confirmed=True, generation=1,
                     disposition="completed", turn_index=1, error=QUOTA_ERROR, result_status="failed"),
            ],
            attempts=[attempt("att-b2-1", 1, "finished", True, instant(6, 7), instant(6, 26), CFG_GLM,
                              error=QUOTA_ERROR, result={"finalText": QUOTA_ERROR,
                                                        "providerRejection": {"code": "quota-exceeded", "rejectionPhase": "during-model"}},
                              usage=usage("zcode-native", None, None, 4200))],
            markers=[marker(instant(6, 5), "dispatch", actor={"role": "lead", "id": "preview-run-b1"}),
                     marker(instant(6, 26), "cancel", actor={"role": "lead", "id": "preview-run-b1"}, state="failed")],
            artifacts=[artifact("art-b2-partial", "att-b2-1", "/synthetic-preview/diffs/b2.partial.diff",
                                ["harnesses/dsh/plugins/quota.js"],
                                kind="partial-output", partial=True, verified=False, final=False,
                                cumulative_patch=patch_for("preview-run-b2", ["harnesses/dsh/plugins/quota.js"]))],
            cancellation=cancellation_record("preview-conclusion-b2", attempt_id="att-b2-1",
                                       execution_status="failed", note=QUOTA_ERROR,
                                       artifact_id="art-b2-partial",
                                       actor={"role": "lead", "id": "preview-run-b1"},
                                       created_at=instant(6, 26))),
        # The owned micro task’s boundary wakes the Lead after its first waiting return.
        # Its second input already includes that request; another owned micro
        # task remains queued, with no later boundary to wake the parked Lead.
        run("preview-run-b3", project="beta", group=MACRO_B,
            title="Lead 核对平台路径", title_source="title",
            task_text="协调路径样例核对，等待名下微任务交回结果后继续。",
            created=instant(7, 0), updated=instant(7, 35), state="waiting-owned", status="completed",
            category="active", buddy=CFG_CODEX, delegation_authority=True, result=True, continuation_count=1,

            spans=[
                span("queue:att-b3-1", "queue", instant(7, 0), instant(7, 5), "admitted",
                     attempt_id="att-b3-1"),
                span("execution:att-b3-1", "execution", instant(7, 5), instant(7, 20), "finished",
                     attempt_id="att-b3-1", buddy=CFG_CODEX, confirmed=True, generation=1,
                     disposition="waiting", turn_index=1),
                span("queue:att-b3-2", "queue", instant(7, 25), instant(7, 30), "admitted",
                     attempt_id="att-b3-2"),
                span("execution:att-b3-2", "execution", instant(7, 30), instant(7, 35), "finished",
                     attempt_id="att-b3-2", buddy=CFG_CODEX, confirmed=True, generation=2,
                     disposition="waiting", turn_index=2),
            ],
            attempts=[attempt("att-b3-1", 1, "finished", True, instant(7, 5), instant(7, 20), CFG_CODEX,
                              disposition="waiting", result="等待名下的路径核对微任务。",
                              usage=usage("codex-native", 8000, 3000, 1200)),
                      attempt("att-b3-2", 2, "finished", True, instant(7, 30), instant(7, 35), CFG_CODEX,
                              disposition="waiting", result="已收到范围请求，等待另一条名下微任务执行。",
                              usage=usage("codex-native", 10000, 7000, 500))],
            markers=[marker(instant(7, 0), "dispatch", actor=host_actor())]),
        run("preview-run-b4", project="beta", group=MACRO_B,
            lead_owner=("preview-run-b3", "turn-att-b3-1"), title="确认路径样例范围", title_source="title",
            task_text="核对合成路径样例，遇到范围差异时请求 Lead 决定。",
            created=instant(7, 10), updated=instant(7, 25), state="awaiting-host", status="completed",
            category="active", buddy=CFG_GLM, result=True, active_request=LEAD_REQUEST,

            spans=[
                span("queue:att-b4-1", "queue", instant(7, 10), instant(7, 11), "admitted",
                     attempt_id="att-b4-1"),
                span("execution:att-b4-1", "execution", instant(7, 11), instant(7, 25), "finished",
                     attempt_id="att-b4-1", buddy=CFG_GLM, confirmed=True, generation=1,
                     disposition="assistance", turn_index=1),
                span("host:req-b4-1", "host", instant(7, 25), None, "open", request_id="req-b4-1",
                     summary=LEAD_REQUEST["summary"]),
            ],
            attempts=[attempt("att-b4-1", 1, "finished", True, instant(7, 11), instant(7, 25), CFG_GLM,
                              disposition="assistance", result=LEAD_REQUEST["summary"],
                              usage=usage("zcode-native", 3000, 1000, 400))],
            markers=[marker(instant(7, 10), "dispatch", actor={"role": "lead", "id": "preview-run-b3"})]),
        run("preview-run-b5", project="beta", group=MACRO_B,
            lead_owner=("preview-run-b3", "turn-att-b3-1"), title="执行平台路径核对", title_source="title",
            task_text="持续核对合成平台路径样例，完成后向 Lead 交回。",
            created=instant(7, 12), updated=instant(7, 12), state="executing", status="queued",
            category="active", buddy=CFG_FLASH,
            spans=[span("queue:preview-run-b5", "queue", instant(7, 12), None, "queued")],
            markers=[marker(instant(7, 12), "dispatch", actor={"role": "lead", "id": "preview-run-b3"})]),
        run("preview-run-b6", project="beta", group=MACRO_B,
            lead_owner=("preview-run-b3", "turn-att-b3-1"), title="停止重复的路径核对", title_source="title",
            task_text="核对重复的路径样例，Lead 确认范围重复后停止。",
            created=instant(7, 13), updated=instant(7, 19), state="interrupted", status="interrupted",
            category="ended", buddy=CFG_GLM, result=True,

            interruption=interruption_record(actor={"role": "lead", "id": "preview-run-b3"}, note="路径样例与已有核对重复"),
            spans=[span("execution:att-b6-1", "execution", instant(7, 14), instant(7, 19), "finished",
                        attempt_id="att-b6-1", buddy=CFG_GLM, confirmed=True, generation=1,
                        turn_index=1, result_status="cancelled")],
            attempts=[attempt("att-b6-1", 1, "finished", True, instant(7, 14), instant(7, 19), CFG_GLM,
                              result="合成预览：已有序收尾。", result_status="cancelled", termination_reason="wrap-up",
                              usage=usage("zcode-native", 1800, 500, 200),
                              stop_initiator="lead", cancel_requested_at=instant(7, 18, 30), grace_deadline=instant(7, 19, 15))],
            markers=[marker(instant(7, 13), "dispatch", actor={"role": "lead", "id": "preview-run-b3"}),
                     marker(instant(7, 18, 30), "interrupt", actor={"role": "lead", "id": "preview-run-b3"},
                            stopInitiator="lead", note="路径样例与已有核对重复")]),
        run("preview-run-b9", project="beta", group=MACRO_B,
            lead_owner=("preview-run-b3", "turn-att-b3-1"), title="核对路径样例编码", title_source="title",
            task_text="核对合成平台路径中的字符编码并交回结果。",
            created=instant(7, 14), updated=instant(7, 18), state="accepted", status="completed",
            category="ended", buddy=CFG_FLASH, result=True, accepted=instant(7, 18),
            routing=ROUTING_B9,
            spans=[span("execution:att-b9-1", "execution", instant(7, 15), instant(7, 15, 10), "rejected",
                        attempt_id="att-b9-1", buddy=CFG_GLM, confirmed=True, generation=1, turn_index=1,
                        error=QUOTA_ERROR, result_status="failed"),
                   span("routing:att-router-b9-reassign", "routing", instant(7, 15, 10), instant(7, 15, 20), "finished",
                        attempt_id="att-router-b9-reassign", confirmed=True,
                        decision_task="preview-run-b9-router-reassign", routing_record=ROUTING_B9),
                   span("execution:att-b9-2", "execution", instant(7, 16), instant(7, 18), "finished",
                        attempt_id="att-b9-2", buddy=CFG_FLASH, confirmed=True, generation=2, turn_index=2)],
            attempts=[attempt("att-b9-1", 1, "finished", True, instant(7, 15), instant(7, 15, 10), CFG_GLM,
                              error=QUOTA_ERROR, result={"finalText": QUOTA_ERROR,
                                                        "providerRejection": {"code": "quota-exceeded", "rejectionPhase": "before-model"}},
                              usage=None, turn_state="rejected"),
                      attempt("att-b9-2", 2, "finished", True, instant(7, 16), instant(7, 18), CFG_FLASH,
                              result="合成预览：编码样例一致。", usage=usage("dsh-native", 1700, 500, 200))],
            messages=[
                message("inq-b9-unanswered", "att-b9-2", "编码核对结束前，请说明尚未覆盖的路径样例。", created=instant(7, 17), state="unavailable", delivered=instant(7, 17, 3),
                        delivery_mode="cooperative-checkpoint", reason=reason("inquiry-delivered-at-attempt-end")),
                message("inq-b9-after-end", "att-b9-2", "回合结束后提出的问题是否还能排入？", created=instant(7, 18, 30), state="unavailable", reason=reason("inquiry-root-turn-ended")),
            ],
            artifacts=[artifact("art-b9", "att-b9-2", "/synthetic-preview/diffs/b9.diff", ["synthetic/path-encoding.txt"])],
            markers=[marker(instant(7, 14), "dispatch", actor={"role": "lead", "id": "preview-run-b3"}),
                     marker(instant(7, 18), "accept", actor={"role": "lead", "id": "preview-run-b3"}, verdict="accepted")]),
        run("preview-run-b10", project="beta", group=MACRO_B,
            title="独立核对路径文档", title_source="title", task_text="独立核对合成路径文档中的示例。",
            created=instant(7, 15), updated=instant(7, 18), state="accepted", status="completed",
            category="ended", buddy=CFG_CLAUDE, result=True, accepted=instant(7, 18),
            spans=[span("execution:att-b10-1", "execution", instant(7, 16), instant(7, 18), "finished",
                        attempt_id="att-b10-1", buddy=CFG_CLAUDE, confirmed=True, generation=1, turn_index=1)],
            attempts=[attempt("att-b10-1", 1, "finished", True, instant(7, 16), instant(7, 18), CFG_CLAUDE,
                              result="合成预览：文档样例一致。", usage=None)],
            artifacts=[artifact("art-b10", "att-b10-1", "/synthetic-preview/diffs/b10.diff", ["synthetic/path-guide.txt"])],
            markers=[marker(instant(7, 15), "dispatch", actor=host_actor())]),
        # Lead stopped its owned run first. Host then stopped the Lead; its own
        # process is confirmed gone while the owned execution is still wrapping up.
        run("preview-run-b7", project="beta", group=MACRO_B,
            title="Lead 停止平台核对", title_source="title", task_text="协调另一批平台核对并停止名下的微任务。",
            created=instant(9, 44), updated=instant(9, 59, 50), state="interrupted", status="interrupted",
            category="ended", buddy=CFG_CODEX, delegation_authority=True, result=True,
            interruption=interruption_record(actor=host_actor(), note="停止本批平台核对"),
            spans=[span("execution:att-b7-1", "execution", instant(9, 45), instant(9, 59, 50), "finished",
                        attempt_id="att-b7-1", buddy=CFG_CODEX, confirmed=True, generation=1,
                        turn_index=1, result_status="cancelled")],
            attempts=[attempt("att-b7-1", 1, "finished", True, instant(9, 45), instant(9, 59, 50), CFG_CODEX,
                              result="合成预览：已请求停止名下微任务，自身已有序收尾。", result_status="cancelled",
                              usage=usage("codex-native", 3500, 1200, 400),
                              termination_reason="wrap-up", stop_initiator="host",
                              cancel_requested_at=instant(9, 59, 40), grace_deadline=instant(10, 0, 25))],
            markers=[marker(instant(9, 44), "dispatch", actor=host_actor()),
                     marker(instant(9, 59, 40), "interrupt", actor=host_actor(),
                            stopInitiator="host", note="停止本批平台核对")]),
        run("preview-run-b8", project="beta", group=MACRO_B,
            lead_owner=("preview-run-b7", "turn-att-b7-1"), title="等待平台核对停止", title_source="title",
            task_text="核对平台样例，停止后须交回真实的进程退出证据。",
            created=instant(9, 46), updated=instant(9, 59, 40), state="interrupted", status="cancelling",
            category="active", buddy=CFG_GLM, shutdown_confirmed=False,
            interruption=interruption_record(actor={"role": "lead", "id": "preview-run-b7"}, note="Lead 停止这条平台核对"),
            spans=[span("execution:att-b8-1", "execution", instant(9, 47), None, "executing",
                        attempt_id="att-b8-1", buddy=CFG_GLM, confirmed=False, generation=1, turn_index=1)],
            attempts=[attempt("att-b8-1", 1, "executing", False, instant(9, 47), None, CFG_GLM,
                              usage=usage("zcode-native", None, None, None),
                              stop_initiator="lead", cancel_requested_at=instant(9, 59, 30),
                              grace_deadline=instant(10, 0, 15))],
            messages=[message("inq-b8-checkpoint", "att-b8-1", "请在下次检查点报告当前平台核对进度。", created=instant(9, 50), state="queued", delivery_mode="cooperative-checkpoint")],
            markers=[marker(instant(9, 46), "dispatch", actor={"role": "lead", "id": "preview-run-b7"}),
                     marker(instant(9, 59, 30), "interrupt", actor={"role": "lead", "id": "preview-run-b7"},
                            stopInitiator="lead", note="Lead 停止这条平台核对")]),
        run(STANDALONE, project="beta", delegation_authority=True,
            title="修复标题回退在 CRLF 输入下的显示", title_source="task",
            task_text="修复标题回退在 CRLF 输入下的显示，并补充回归测试。",
            created=instant(5, 0), updated=instant(5, 35), state="accepted", status="completed",
            category="ended", buddy=CFG_FLASH, accepted=instant(5, 35),
            result=True,
            spans=[
                span("queue:att-c1-1", "queue", instant(5, 0), instant(5, 4), "admitted",
                     attempt_id="att-c1-1"),
                span("execution:att-c1-1", "execution", instant(5, 4), instant(5, 20), "finished",
                     attempt_id="att-c1-1", buddy=CFG_FLASH, confirmed=True, generation=1,
                     disposition="completed", turn_index=1),
            ],
            attempts=[attempt("att-c1-1", 1, "finished", True, instant(5, 4), instant(5, 20), CFG_FLASH,
                              result="合成预览：CRLF 标题回退修复完成。",
                              usage=usage("dsh-native", 5000, 1000, 700))],
            markers=[marker(instant(5, 0), "dispatch", actor=host_actor()),
                     marker(instant(5, 30), "takeover", actor=host_actor()),
                     marker(instant(5, 35), "accept", actor=host_actor(), artifact_id="art-c1", verdict="accepted")],
            artifacts=[artifact("art-c1", "att-c1-1", "/synthetic-preview/diffs/c1.diff",
                                ["apps/console/src/task-title.test.tsx"])],
            integrations=[integration("int-c1", "art-c1", "att-c1-1")]),
        run("preview-run-c1-h1", project="beta", group=None, lead_owner=(STANDALONE, "turn-att-c1-1"),
            title=None, title_source="none", task_text="   ",
            created=instant(5, 6), updated=instant(5, 25), state="delivered", status="completed",
            category="review", buddy=CFG_GLM, result=True,

            spans=[
                span("queue:att-c1h-1", "queue", instant(5, 6), instant(5, 8), "admitted",
                     attempt_id="att-c1h-1"),
                span("execution:att-c1h-1", "execution", instant(5, 8), instant(5, 18), "finished",
                     attempt_id="att-c1h-1", buddy=CFG_GLM, confirmed=True, generation=1,
                     disposition="completed", turn_index=1),
            ],
            attempts=[attempt("att-c1h-1", 1, "finished", True, instant(5, 8), instant(5, 18), CFG_GLM,
                              result="合成预览：交付被记录为验收问题。", usage=None)],
            markers=[marker(instant(5, 6), "dispatch", actor=host_actor()),
                     marker(instant(5, 25), "reject", actor=host_actor(), artifact_id="art-c1h", verdict="rejected")],
            artifacts=[artifact("art-c1h", "att-c1h-1", "/synthetic-preview/diffs/c1h.diff", ["apps/console/src/task-title.ts"])]),
        # A synthetic deletion target with open failures/interrupts and a
        # cancelled failure for comparing their state counts and detail heads.
        run("preview-run-d1", project="alpha", group=MACRO_C, title="合成删除核对已完成", title_source="title",
            task_text="只核对虚构的删除范围，不接触任何真实文件或会话。",
            created=instant(1, 0), updated=instant(1, 20), state="accepted", status="completed",
            category="ended", buddy=CFG_CODEX, delegation_authority=True,
            accepted=instant(1, 20), result=True,
            spans=[span("execution:att-d1-1", "execution", instant(1, 2), instant(1, 10), "finished",
                        attempt_id="att-d1-1", buddy=CFG_CODEX, confirmed=True, generation=1, turn_index=1)],
            attempts=[attempt("att-d1-1", 1, "finished", True, instant(1, 2), instant(1, 10), CFG_CODEX,
                              result="合成预览：已核对虚构的删除范围。", usage=usage("codex-native", 1200, 500, 150))],
            artifacts=[artifact("art-d1", "att-d1-1", "/synthetic-preview/diffs/d1.diff", ["synthetic/deletion-scope.txt"])],
            markers=[marker(instant(1, 0), "dispatch", actor=host_actor()),
                     marker(instant(1, 20), "accept", actor=host_actor(), verdict="accepted")]),
        run("preview-run-d2", project="alpha", group=MACRO_C, title=None, title_source="none", task_text="   ",
            created=instant(1, 15), updated=instant(1, 16), state="failed", status="failed",
            category="host", buddy=CFG_GLM,
            attempts=[attempt("att-d2-1", 1, "finished", True, instant(1, 16), instant(1, 16), CFG_GLM,
                              error="synthetic preview: service stopped before launch",
                              release_reason=reason("service-stopped-before-launch"))],
            markers=[marker(instant(1, 15), "dispatch", actor=host_actor())]),
        run("preview-run-d3", project="alpha", group=MACRO_C, title="取消后等待 Host 处理", title_source="title",
            task_text="核对尚未由 Host 结束的取消。",
            created=instant(1, 17), updated=instant(1, 22), state="interrupted", status="interrupted",
            category="host", buddy=CFG_CODEX, result=True,
            spans=[span("execution:att-d3-1", "execution", instant(1, 18), instant(1, 22), "finished",
                        attempt_id="att-d3-1", buddy=CFG_CODEX, confirmed=True, generation=1,
                        turn_index=1, result_status="cancelled")],
            attempts=[attempt("att-d3-1", 1, "finished", True, instant(1, 18), instant(1, 22), CFG_CODEX,
                              result="合成预览：已停止，等待 Host 处理。", result_status="cancelled",
                              termination_reason="wrap-up", stop_initiator="host",
                              cancel_requested_at=instant(1, 21), grace_deadline=instant(1, 23))],
            interruption=interruption_record(actor=host_actor(), note="停止这次核对"),
            markers=[marker(instant(1, 17), "dispatch", actor=host_actor()),
                     marker(instant(1, 21), "interrupt", actor=host_actor(), stopInitiator="host")]),
        run("preview-run-d4", project="alpha", group=MACRO_C, title="Host 已结束的失败", title_source="title",
            task_text="核对已由 Host 结束的失败。",
            created=instant(1, 18), updated=instant(1, 24), state="cancelled", status="cancelled",
            category="ended", buddy=CFG_GLM, result=True,
            spans=[span("execution:att-d4-1", "execution", instant(1, 19), instant(1, 23), "finished",
                        attempt_id="att-d4-1", buddy=CFG_GLM, confirmed=True, generation=1,
                        turn_index=1, result_status="failed", error="Synthetic execution failure")],
            attempts=[attempt("att-d4-1", 1, "finished", True, instant(1, 19), instant(1, 23), CFG_GLM,
                              result="合成预览：执行失败。", error="Synthetic execution failure", result_status="failed")],
            cancellation=cancellation_record("preview-conclusion-d4", attempt_id="att-d4-1", execution_status="failed",
                                       note="Host 已结束这次失败。", artifact_id=None,
                                       actor=host_actor(), created_at=instant(1, 24)),
            markers=[marker(instant(1, 18), "dispatch", actor=host_actor()),
                     marker(instant(1, 24), "cancel", actor=host_actor(), state="failed")]),
    ]
    runs.extend(input_rejection_runs())
    # Concluded micro tasks retain their execution outcomes.
    runs.extend([
        run("preview-run-d5", project="alpha", group=MACRO_C, title="已验收的核对工作", title_source="title",
            task_text="核对并验收路径样例。",
            created=instant(1, 25), updated=instant(1, 36), state="accepted", status="completed",
            category="ended", buddy=CFG_CODEX, accepted=instant(1, 36), result=True,
            spans=[span("execution:att-d5-1", "execution", instant(1, 25), instant(1, 35), "finished",
                        attempt_id="att-d5-1", buddy=CFG_CODEX, confirmed=True, generation=1, turn_index=1)],
            attempts=[attempt("att-d5-1", 1, "finished", True, instant(1, 25), instant(1, 35), CFG_CODEX,
                              result="合成预览：已完成路径样例核对。")],
            artifacts=[artifact("art-d5", "att-d5-1", "/synthetic-preview/diffs/d5.diff", ["synthetic/review-result.txt"])],
            markers=[marker(instant(1, 25), "dispatch", actor=host_actor()),
                     marker(instant(1, 36), "accept", actor=host_actor(), verdict="accepted")]),
        run("preview-run-d5-h1", project="alpha", group=MACRO_C,
            title="已作结论的失败微任务", title_source="title", task_text="保留失败结果与 Host 结论。",
            created=instant(1, 26), updated=instant(1, 30), state="cancelled", status="cancelled",
            cancellation=cancellation_record("conclusion-d5-1", attempt_id="att-d5h1-1", execution_status="failed",
                                       note="合成预览结论", artifact_id=None, actor=host_actor(), created_at=instant(1, 30)),
            category="ended", buddy=CFG_GLM, result=True,
            spans=[span("execution:att-d5h1-1", "execution", instant(1, 27), instant(1, 30), "finished",
                        attempt_id="att-d5h1-1", buddy=CFG_GLM, confirmed=True, generation=1, turn_index=1,
                        result_status="failed", error="Synthetic execution failure")],
            attempts=[attempt("att-d5h1-1", 1, "finished", True, instant(1, 27), instant(1, 30), CFG_GLM,
                              result="合成预览：执行失败。", error="Synthetic execution failure",
                              result_status="failed", turn_state="failed")],
            markers=[marker(instant(1, 26), "dispatch", actor=host_actor()),
                     marker(instant(1, 30), "cancel", actor=host_actor(), state="failed")]),
        run("preview-run-d5-h2", project="alpha", group=MACRO_C,
            title="已作结论的取消微任务", title_source="title", task_text="保留取消结果与 Host 结论。",
            created=instant(1, 26, 30), updated=instant(1, 31), state="cancelled", status="cancelled",
            cancellation=cancellation_record("conclusion-d5-2", attempt_id="att-d5h2-1", execution_status="interrupted",
                                       note="合成预览结论", artifact_id=None, actor=host_actor(), created_at=instant(1, 31)),
            category="ended", buddy=CFG_GLM, result=True,
            spans=[span("execution:att-d5h2-1", "execution", instant(1, 28), instant(1, 31), "finished",
                        attempt_id="att-d5h2-1", buddy=CFG_GLM, confirmed=True, generation=1, turn_index=1,
                        result_status="cancelled")],
            attempts=[attempt("att-d5h2-1", 1, "finished", True, instant(1, 28), instant(1, 31), CFG_GLM,
                              result="合成预览：执行已取消。", result_status="cancelled",
                              termination_reason="wrap-up", turn_state="failed")],
            markers=[marker(instant(1, 26, 30), "dispatch", actor=host_actor()),
                     marker(instant(1, 31), "cancel", actor=host_actor(), state="interrupted")]),
        run("preview-run-d6", project="alpha", group=MACRO_C,
            title="已交付后取消的核对", title_source="title", task_text="保留已交付结果与 Host 取消决定。",
            created=instant(1, 32), updated=instant(1, 36), state="cancelled", status="cancelled",
            cancellation=cancellation_record("conclusion-d6", attempt_id="att-d6-1", execution_status="delivered",
                                       note="合成预览结论", artifact_id="art-d6", actor=host_actor(), created_at=instant(1, 36)),
            category="ended", buddy=CFG_GLM, result=True,
            spans=[span("execution:att-d6-1", "execution", instant(1, 32), instant(1, 35), "finished",
                        attempt_id="att-d6-1", buddy=CFG_GLM, confirmed=True, generation=1, turn_index=1)],
            attempts=[attempt("att-d6-1", 1, "finished", True, instant(1, 32), instant(1, 35), CFG_GLM,
                              result="合成预览：已交付结果。")],
            artifacts=[artifact("art-d6", "att-d6-1", "/synthetic-preview/diffs/d6.diff", ["synthetic/delivered-result.txt"])],
            markers=[marker(instant(1, 32), "dispatch", actor=host_actor()),
                     marker(instant(1, 36), "cancel", actor=host_actor(), state="delivered")]),
    ])
    # Internal routing rows: real task history, never macro task rows.
    for owner, record in (("preview-run-a1", ROUTING_A1), ("preview-run-a2", ROUTING_A2),
                          ("preview-run-a3", ROUTING_A3), ("preview-run-a2", ROUTING_A2_ABSTENTION),
                          ("preview-run-b9", ROUTING_B9)):
        router = record["taskId"]
        owner_entry = next(entry for entry in runs if entry["runId"] == owner)
        recorded_span = next(item for item in owner_entry["spans"] if item.get("decisionId") == record["decisionId"])
        runs.append(run(router, project=owner_entry["project"], parent=owner, title=None, title_source="none",
                        task_text="Choose the execution buddy for this synthetic task.",
                        created=recorded_span["startAt"], updated=recorded_span["endAt"],
                        state="cancelled" if record["status"] == "cancelled" else "accepted",
                        status=record["status"] if record["status"] in ("failed", "cancelled") else "completed",
                        category="ended", buddy=CFG_FLASH if record is ROUTING_A1 else CFG_CODEX,
                        micro_task=False, routing=record,
                        adapter="decision", model_response_wait_seconds=record["modelResponseWaitSeconds"],
                        accepted=recorded_span["endAt"], result=True,
                        attempts=[attempt(record["attemptId"], 1, "finished", True,
                                          recorded_span["startAt"], recorded_span["endAt"],
                                          CFG_FLASH if record is ROUTING_A1 else CFG_CODEX,
                                          error=("router-out-of-bounds" if record["status"] == "failed" else None),
                                          result=decision_result(record), disposition=("abstention" if record["status"] == "needs-host" else record["status"]),
                                          usage=usage("synthetic-preview", 2100, 400, 200))],
                        revision=1))
        runs[-1]["decisionId"] = record["decisionId"]
        runs[-1]["requestId"] = f"request-{router}"
    # An internal command execution record has no collaboration row.
    # The board may also have no project attribution for such a record.
    runs.append(run("preview-command-c1", project=None, title=None, title_source="none",
                    task_text="printf 'synthetic preview command'", created=instant(-20, 10),
                    updated=instant(-20, 11), state="accepted", status="completed",
                    category="ended", buddy=None, micro_task=False, adapter="command",
                    accepted=instant(-20, 11), result=True,
                    attempts=[attempt("att-command-c1", 1, "finished", True,
                                      instant(-20, 10, 5), instant(-20, 10, 8), None,
                                      result="synthetic preview command")]))
    # ADR-032: the folder's read/write turns retain a fixed result receipt,
    # while the write itself remains in the original folder and is unsealed.
    for access, index, title, text in (
        ("read", 1, "归档清单核对", "已核对 18 份索引与目录清单，发现 2 处重复编号。"),
        ("write", 2, "索引格式整理", "已统一 18 份索引中的日期格式，补齐 2 处缺失标题。"),
    ):
        run_id = f"preview-run-none-{access}"
        attempt_id = f"att-none-{access}-1"
        artifact_id = f"result-none-{access}"
        start, end = instant(9, 20 + index * 4), instant(9, 22 + index * 8)
        runs.append(run(run_id, project="folder", group=MACRO_FOLDER, title=title, title_source="title",
                        task_text=title, created=start, updated=end, state="delivered", status="completed",
                        category="review", buddy=CFG_CODEX, result=True, checkout="none", access=access,
                        attempts=[attempt(attempt_id, 1, "finished", True, start, end, CFG_CODEX, result=text)],
                        spans=[span(f"execution:{attempt_id}", "execution", start, end, "finished",
                                    attempt_id=attempt_id, buddy=CFG_CODEX, confirmed=True,
                                    generation=1, disposition="completed", turn_index=1)],
                        artifacts=[result_artifact(artifact_id, run_id, attempt_id, access=access)],
                        markers=[marker(start, "dispatch", actor=host_actor())]))
    for checkout, run_id, title, project in zip(
        ("macro", "scratch", "none"), REMOTE_RUNS,
        ("远端宏任务计算", "远端临时计算", "已归档的远端微任务"), ("folder", "folder", "retired"),
    ):
        start, end = instant(-21, 0), instant(-21, 2)
        attempt_id, artifact_id = f"att-{run_id}", f"result-{run_id}"
        runs.append(run(run_id, project=project, group=MACRO_REMOTE if checkout == "macro" else None,
                        title=title, title_source="title", task_text=title, created=start, updated=end,
                        state="accepted", status="completed", category="ended", accepted=end,
                        buddy=CFG_CODEX, result=True, checkout=checkout,
                        attempts=[attempt(attempt_id, 1, "finished", True, start, end, CFG_CODEX, result="合成固定结果。")],
                        spans=[span(f"execution:{attempt_id}", "execution", start, end, "finished",
                                    attempt_id=attempt_id, buddy=CFG_CODEX, confirmed=True,
                                    generation=1, disposition="completed", turn_index=1)],
                        artifacts=[result_artifact(artifact_id, run_id, attempt_id, access="write")],
                        markers=[marker(start, "dispatch", actor=host_actor()),
                                 marker(end, "accept", actor=host_actor(), artifact_id=artifact_id, verdict="accepted")]))
    for source, minute in (("commits", 34), ("patch", 42)):
        run_id = f"preview-run-git-{source}"
        attempt_id = f"att-git-{source}-1"
        artifact_id = f"art-git-{source}"
        start, end = instant(9, minute), instant(9, minute + 6)
        runs.append(run(run_id, project="alpha", group=MACRO_DELIVERY,
                        title="Worker 提交区间" if source == "commits" else "固定补丁",
                        title_source="title", task_text="核对导入校验交付。", created=start, updated=end,
                        state="accepted", status="completed", category="ended", buddy=CFG_GLM,
                        accepted=end, result=True, checkout="worktree", access="write",
                        attempts=[attempt(attempt_id, 1, "finished", True, start, end, CFG_GLM,
                                          result="已补齐导入校验，覆盖重复编号与日期解析。")],
                        spans=[span(f"execution:{attempt_id}", "execution", start, end, "finished",
                                    attempt_id=attempt_id, buddy=CFG_GLM, confirmed=True,
                                    generation=1, disposition="completed", turn_index=1)],
                        artifacts=[delivery_artifact(artifact_id, attempt_id, source=source)],
                        integrations=[integration_v2(f"int-git-{source}", artifact_id, attempt_id,
                                                     adjusted=source == "patch")],
                        markers=[marker(start, "dispatch", actor=host_actor()),
                                 marker(end, "accept", actor=host_actor(),
                                        artifact_id=artifact_id, verdict="accepted")]))
        runs[-1]["acceptanceNote"] = runs[-1]["integrations"][0]["note"]
    # Opt-in colour review: twelve distinct synthetic buddies in one macro task.
    # Keep the normal parser/browser fixtures unchanged.
    if "--palette" in sys.argv:
        for index in range(12):
            buddy = {**CONFIGS[index % len(CONFIGS)], "model": f"palette-buddy-{index + 1:02}"}
            identifier = f"palette-{index + 1:02}"
            start, failed_end = instant(8, index), instant(8, 30 + index)
            retry, end = instant(8, 45 + index), instant(9, 20 + index)
            runs.append(run(identifier, project="alpha", group=MACRO_PALETTE,
                            title=f"配色核对 {index + 1:02} · Buddy colour review", title_source="title",
                            task_text="Synthetic timeline colour and status review.", created=start, updated=end,
                            state="executing", status="reconciliation-needed", category="active", buddy=buddy,
                            result=True, shutdown_confirmed=False,
                            spans=[span(f"execution:{identifier}-failed", "execution", start, failed_end, "finished",
                                        attempt_id=f"att-{identifier}-1", buddy=buddy, confirmed=True,
                                        generation=1, disposition="completed", turn_index=1,
                                        error="Synthetic failed execution"),
                                   span(f"execution:{identifier}-unknown", "execution", retry, end, "finished",
                                        attempt_id=f"att-{identifier}-2", buddy=buddy, confirmed=False, uncertain=True,
                                        generation=2, disposition="completed", turn_index=2)],
                            attempts=[attempt(f"att-{identifier}-1", 1, "finished", True, start, failed_end,
                                              buddy, result="Synthetic failure.", error="Synthetic failed execution"),
                                      attempt(f"att-{identifier}-2", 2, "finished", False, retry, end,
                                              buddy, result="Synthetic stop unconfirmed.")],
                            markers=[marker(start, "dispatch", actor=host_actor())]))
    return index_runs(runs)


def index_runs(runs: list[dict]) -> dict:
    """Bind constructor records into the synthetic read projections."""
    by_id = {entry["runId"]: entry for entry in runs}
    for entry in runs:
        root = entry["runId"]
        while by_id[root]["parentRunId"] is not None:
            root = by_id[root]["parentRunId"]
        entry["rootRunId"] = root
        if entry["kind"] not in ("decision", "execution"):
            if entry["state"] == "awaiting-host":
                entry["category"] = "active" if by_id[root]["leadOwner"] else "host"
            elif entry["status"] in ("queued", "running", "cancelling", "reconciliation-needed"):
                entry["category"] = "active"
            elif entry["state"] in ("failed", "interrupted"):
                entry["category"] = "active" if by_id[root]["leadOwner"] else "host"
        entry["requestId"] = entry.get("requestId") or f"request-{entry['runId']}"
        entry["cwd"] = ("." if entry["runId"] in REMOTE_RUNS else
                        PROJECTS[entry["project"]]["path"] if entry["checkout"] == "none"
                        else f"/synthetic-preview/checkouts/{entry['runId']}")
        project = PROJECTS[entry["project"]] if entry["project"] else None
        routing_owner = by_id[entry["parentRunId"]] if entry["adapter"] == "decision" else None
        entry["lineage"] = {
            "kind": entry["kind"],
            "actor": ({"role": "lead", "id": by_id[root]["leadOwner"][0]}
                      if by_id[root]["leadOwner"] else {"role": "host"})
                     if entry["kind"] not in ("execution", "decision") else None,
            "parentRunId": entry["parentRunId"],
            "rootRunId": root if entry["kind"] != "execution" else None,
            "rootLeadRunId": by_id[root]["leadOwner"][0] if by_id[root]["leadOwner"] else None,
            "leadOwnership": ({"leadRunId": entry["leadOwner"][0], "leadTurnId": entry["leadOwner"][1],
                               "createdAt": entry["createdAt"]} if entry["leadOwner"] else None),
            "delegationAuthority": entry["delegationAuthority"],
            "project": ({"id": project["id"], "kind": project["kind"],
                         "path": project["path"], "label": project["label"]}
                        if project else None),
            "buddy": entry["buddy"],
            "routingTask": ({"runId": routing_owner["runId"], "title": routing_owner["title"],
                             "titleSource": "title", "macroTaskId": routing_owner["group"],
                             "macroTaskTitle": (MACRO_TASKS[routing_owner["group"]]["title"]
                                                if routing_owner["group"] else None)} if routing_owner else None),
        }
        for item in entry["artifacts"]:
            item["sourceTaskId"] = entry["runId"]
            item["createdAt"] = entry["updatedAt"]
        for item in entry["integrations"]:
            item["runId"] = entry["runId"]
            item["createdAt"] = entry["updatedAt"]
        for item in entry["spans"]:
            item["runId"] = entry["runId"]
        for item in entry["messages"]:
            item["taskId"] = entry["runId"]
    order = [entry["runId"] for entry in runs]
    sequence = sorted(((entry["runId"], item) for entry in runs for item in entry["markers"]),
                      key=lambda pair: (pair[1]["at"], pair[0]))
    for number, (run_id, item) in enumerate(sequence, start=1):
        item["seq"] = number
        item["runId"] = run_id
    for entry in runs:
        interruption = entry.get("interruption")
        if interruption is not None and not interruption.get("eventId"):
            marker = next((item for item in entry["markers"] if item["kind"] == "interrupt"), None)
            interruption["eventId"] = marker["seq"] if marker is not None else 0
    activity = {entry["runId"]: (0, entry["createdAt"]) for entry in runs}
    for run_id, item in sequence:
        activity[run_id] = (item["seq"], item["at"])
    groups: dict[str, list[str]] = {}
    for entry in runs:
        if entry["kind"] in ("decision", "execution"):
            continue
        group = entry["group"] or (f"run:{by_id[entry['parentRunId']]['rootRunId']}"
                                   if entry["parentRunId"] else f"run:{entry['leadOwner'][0] if entry['leadOwner'] else entry['runId']}")
        groups.setdefault(group, []).append(entry["runId"])
    for macro_id in MACRO_TASKS:
        groups.setdefault(macro_id, [])
    group_activity = {group: (max((activity[run_id] for run_id in members), key=lambda item: item[0])
                              if members else (0, MACRO_TASKS[group]["createdAt"]))
                      for group, members in groups.items()}
    return {"runs": by_id, "order": order, "groups": groups, "activity": activity,
            "group_activity": group_activity, "head": len(sequence), "markers": sequence}


MACRO_TASKS = {
    MACRO_A: {"title": long_title("工作目标时间轴：设计、接口与合成预览夹具的实现与核对（含超长标题与折叠区间）："),
            "goal": {"body": "按用户认可的第 X 节设计工作目标时间轴。本目标覆盖只读接口、前端呈现与合成预览夹具的自检。",
                     "revision": 1, "createdAt": instant(6, 0)},
            "project": "alpha", "createdAt": instant(6, 0)},
    MACRO_B: {"title": "0.13 控制台入口候选版最后整理与文档", "goal": None, "project": "beta",
            "createdAt": instant(3, 0)},
    MACRO_C: {"title": "合成删除范围核对", "goal": None, "project": "alpha",
            "createdAt": instant(1, 0)},
    MACRO_INPUT: {"title": "合成输入拒收", "goal": None, "project": "alpha",
                  "createdAt": instant(1, 39)},
    MACRO_EMPTY: {"title": "梳理归档", "goal": {"body": "梳理归档目录中的资料，列出下一轮需要核查的主题。",
                                               "revision": 1, "createdAt": instant(9, 55)},
                  "project": "folder", "createdAt": instant(9, 55)},
    MACRO_FOLDER: {"title": "目录索引", "goal": {"body": "核对资料索引，并整理文件夹内的格式。",
                                                "revision": 1, "createdAt": instant(9, 15)},
                   "project": "folder", "createdAt": instant(9, 15)},
    MACRO_DELIVERY: {"title": "校验导入", "goal": {"body": "核对 Worker 提交和固定补丁的交付来源。",
                                                  "revision": 1, "createdAt": instant(9, 0)},
                     "project": "alpha", "createdAt": instant(9, 0)},
    MACRO_REMOTE: {"title": "远端工作区核对", "goal": {"body": "验证远端计算的固定结果。",
                                                  "revision": 1, "createdAt": instant(-21, 0)},
                   "project": "folder", "createdAt": instant(-21, 0)},
}


if "--palette" in sys.argv:
    MACRO_TASKS[MACRO_PALETTE] = {"title": "12 个 buddy 的时间轴配色 · Timeline palette",
                                "goal": {"body": "Synthetic colour review", "revision": 1,
                                         "createdAt": instant(8, 0)}, "project": "alpha",
                                "createdAt": instant(8, 0)}

FIXTURES = build_runs()


class PreviewState:
    """One synthetic case's volatile control state, never a connection to a board."""

    def __init__(self, *, multinode=False, mesh_topology=False):
        self.multinode = multinode
        self.mesh_topology = mesh_topology
        self.autostart_enabled = False
        self.mesh_bridges = ([
            {'bridgeId': PREVIEW_BRIDGE_ID, 'label': 'Home Bridge', 'bridge': PREVIEW_BRIDGE,
             'bridgeToken': 'synthetic-preview-token', 'clusterSecret': 'f' * 64, 'seeds': [PREVIEW_SEED]},
            {'bridgeId': SECOND_BRIDGE_ID, 'label': 'Lab Bridge', 'bridge': SECOND_BRIDGE,
             'bridgeToken': 'synthetic-preview-token-2', 'clusterSecret': 'a' * 64, 'seeds': [PREVIEW_SEED]},
        ] if multinode else [])
        self.discovery_paired = False
        self.active_invites = {}
        self.inbound_peers = {REMOTE_BOARD_ID: INBOUND_PEER.copy()} if mesh_topology else {}
        self.inbound_executions = {INBOUND_EXECUTION["attemptId"]: INBOUND_EXECUTION.copy()} if mesh_topology else {}
        self.deleted: dict[str, dict] = {}
        self.removed_runs: set[str] = set()
        self.quota_receipts: dict[tuple[str, str], tuple[dict, dict]] = {}
        self.node_changes = 0
        self.harness_paths: dict[tuple[str, str], str | None] = {}
        self.workspace_root: str | None = None
        self.storage_plans: dict[str, dict] = {}
        self.storage_receipts: dict[str, dict] = {}
        self.cleared_storage: set[str] = set()
        self.work_control_receipts: dict[str, tuple[str, dict, dict]] = {}
        self.policy_receipts: dict[str, tuple[bytes, dict]] = {}
        self.policy_db: sqlite3.Connection | None = None
        self.paused_groups: set[str] = set()
        self.ended_runs: set[str] = set()
        self.delivered_runs: set[str] = set()
        self.session_after_polls = 0
        self.session_appends: list[dict] = []
        self.lock = threading.RLock()

    @property
    def cursor(self) -> int:
        return (FIXTURES["head"] + len(self.deleted) + len(self.work_control_receipts) + len(self.policy_receipts)
                + len(self.quota_receipts) + self.node_changes)


def projected_run(entry: dict, state: PreviewState | None) -> dict:
    if state is None:
        return entry
    if entry["runId"] in state.delivered_runs:
        return {**entry, "state": "delivered", "status": "completed", "category": "review"}
    if entry["runId"] not in state.ended_runs:
        return entry
    underlying = entry["state"] if entry["state"] in ("failed", "interrupted", "awaiting-host", "delivered") else "interrupted"
    cancellation = cancellation_record(f"console-end-{entry['runId']}",
                                       attempt_id=entry["attempts"][-1]["attemptId"] if entry["attempts"] else None,
                                       execution_status=underlying, note="", artifact_id=None,
                                       reason={"code": "macro-task-ended", "params": {}},
                                       actor={"role": "console", "id": SYNTHETIC_SESSION_ID}, created_at=OBSERVED_AT)
    return {**entry, "state": "cancelled", "status": "cancelled", "category": "ended",
            "cancellation": cancellation}


def fixture_run(run_id: str, state: PreviewState | None = None) -> dict:
    if run_id not in FIXTURES["runs"] or state is not None and run_id in state.removed_runs:
        raise PreviewError("NOT_FOUND", "Unknown runId")
    return FIXTURES["runs"][run_id]


SESSION_HEADER = {"protocol": "acp", "protocolVersion": 1, "projectionVersion": 1}


def session_event(attempt_id: str, session_update: str, **fields: Any) -> dict:
    return {"sessionId": attempt_id, "update": {"sessionUpdate": session_update, **fields}}


def session_text(text: str) -> dict:
    return {"type": "text", "text": text}


def session_events(pair: tuple[str, str]) -> list[dict]:
    """Invented content with ACP v1 fields, tied to existing preview attempts."""
    attempt_id = pair[1]
    if pair == SESSION_LONG:
        events = [session_event(attempt_id, "user_message_chunk",
                                content=session_text("请检查合成预览的会话分页和完整工具输出。"))]
        for index in range(9):
            call_id = f"codex-setup-{index:02d}"
            events.extend((
                session_event(attempt_id, "tool_call", toolCallId=call_id,
                              title=f"rg -n 'fixture-{index}' tests/probes", kind="execute",
                              status="in_progress",
                              rawInput={"command": f"rg -n 'fixture-{index}' tests/probes"}),
                session_event(attempt_id, "tool_call_update", toolCallId=call_id,
                              status="completed", rawOutput={"aggregatedOutput": f"fixture-{index}: checked\n",
                                                             "exitCode": 0},
                              content=[{"type": "content", "content": session_text(f"fixture-{index}: checked\n")}]),
            ))
        events.append(session_event(attempt_id, "agent_message_chunk",
                                    content=session_text("已核对起始样例，继续检查失败路径。")))
        events.extend((
            session_event(attempt_id, "tool_call", toolCallId="codex-no-output-command",
                          title="bash -lc 'printf first\\nprintf second'", kind="execute", status="in_progress",
                          rawInput={"command": "bash -lc 'printf first\nprintf second'"}),
            session_event(attempt_id, "tool_call_update", toolCallId="codex-no-output-command",
                          status="completed", rawOutput={"aggregatedOutput": None, "exitCode": 0,
                                                         "durationMs": 17, "output": None}),
            session_event(attempt_id, "tool_call", toolCallId="codex-edit-fixture",
                          title="fileChange", kind="edit", status="in_progress",
                          locations=[{"path": "/synthetic-preview/hey-my-buddy/fixture.txt"}]),
            session_event(attempt_id, "tool_call_update", toolCallId="codex-edit-fixture",
                          status="completed", rawOutput={"changes": [{"path": "/synthetic-preview/hey-my-buddy/fixture.txt",
                                                                      "kind": "update", "diff": "@@ -1 +1 @@\n-old\n+new"}]},
                          content=[{"type": "content", "content": session_text("@@ -1 +1 @@\n-old\n+new")}]),
            session_event(attempt_id, "agent_message_chunk", content=session_text("[subAgentActivity]"),
                          _meta={"nativeItemId": "subagent-activity", "contentSegment": "marker",
                                 "nativeType": "subAgentActivity", "marker": True}),
            session_event(attempt_id, "agent_message_chunk", content=session_text("[subAgentActivity]"),
                          _meta={"nativeItemId": "subagent-activity-2", "contentSegment": "marker",
                                 "nativeType": "subAgentActivity", "marker": True}),
            session_event(attempt_id, "agent_message_chunk", content=session_text("[contextCompaction]"),
                          _meta={"nativeItemId": "context-compaction", "contentSegment": "marker",
                                 "nativeType": "contextCompaction", "marker": True}),
        ))
        # The opening is the last event of the earlier page. A native Codex
        # diff marker and the failed update start the latest page.
        events.append(session_event(attempt_id, "tool_call", toolCallId="codex-failed-command",
                                    title="synthetic-preview-missing --verify", kind="execute",
                                    status="in_progress",
                                    rawInput={"command": "bash -lc 'synthetic-preview-missing --verify'"}))
        events.extend((
            session_event(attempt_id, "agent_message_chunk",
                          content=session_text("[turn/diff/updated]\n"
                                               "diff --git a/synthetic-preview/fixture.txt b/synthetic-preview/fixture.txt\n"
                                               "index 1111111..2222222 100644\n"
                                               "--- a/synthetic-preview/fixture.txt\n"
                                               "+++ b/synthetic-preview/fixture.txt\n"
                                               "@@ -1,3 +1,3 @@\n"
                                               " unchanged context\n"
                                               "-old fixture line\n"
                                               "+new fixture line\n"
                                               " trailing context\n"),
                          _meta={"nativeItemId": "turn/diff/updated:att-a1-2", "contentSegment": "diff/0",
                                 "nativeType": "turn/diff/updated", "marker": True, "replace": True}),
            session_event(attempt_id, "tool_call_update", toolCallId="codex-failed-command",
                          status="failed", rawOutput={"exitCode": 127},
                          content=[{"type": "content", "content": session_text("command not found\n")}]),
        ))
        for index in range(45):
            call_id = f"codex-check-{index:02d}"
            command = f"python -m compileall -q synthetic-preview/part-{index:02d}.py"
            events.extend((
                session_event(attempt_id, "tool_call", toolCallId=call_id,
                              title=command, kind="execute", status="in_progress",
                              rawInput={"command": command}),
                session_event(attempt_id, "tool_call_update", toolCallId=call_id,
                              status="completed", rawOutput={"exitCode": 0},
                              content=[{"type": "content", "content": session_text(f"part {index:02d}: OK\n")}]),
            ))
        events.extend((
            session_event(attempt_id, "agent_thought_chunk",
                          content=session_text("Codex 提供的推理摘要片段；内部未提供的推理不在记录中。"),
                          _meta={"nativeItemId": "reasoning-1", "contentSegment": "summary-0",
                                 "reasoning": "summary"}),
            session_event(attempt_id, "tool_call", toolCallId="tool-long", title="检查合成源码与测试",
                          kind="execute", status="in_progress",
                          rawInput={"command": "pwd && synthetic-preview-check", "cwd": "/synthetic-preview/hey-my-buddy",
                                    "commandActions": [{"command": "pwd"}, {"command": "synthetic-preview-check"}]},
                          content=[{"type": "content", "content": session_text("开始输出\n")}],
                          _meta={"nativeItemId": "tool-long", "contentSegment": "stdout"}),
            session_event(attempt_id, "tool_call_update", toolCallId="tool-long", status="in_progress",
                          content=[{"type": "content", "content": session_text("增量 1：读取完成\n")}],
                          _meta={"nativeItemId": "tool-long", "contentSegment": "stdout"}),
            session_event(attempt_id, "tool_call_update", toolCallId="tool-long", status="completed",
                          rawOutput={"exitCode": 0},
                          content=[{"type": "content", "content": session_text("增量 2：\n" + "完整输出行。\n" * 2400)}],
                          _meta={"nativeItemId": "tool-long", "contentSegment": "stdout"}),
            session_event(attempt_id, "tool_call_update", toolCallId="tool-long", status="completed",
                          content=[{"type": "content", "content": session_text("最终完整快照：增量 1 与增量 2 已合并。\n" + "完整快照输出行。\n" * 2400 + "FULL_OUTPUT_END")}],
                          _meta={"nativeItemId": "tool-long", "contentSegment": "stdout", "replace": True}),
            session_event(attempt_id, "plan", entries=[
                {"content": "核对会话分页", "status": "completed", "priority": "high"},
                {"content": "检查完整输出", "status": "in_progress", "priority": "medium"}]),
            session_event(attempt_id, "agent_message_chunk",
                          content=session_text("[synthetic/previewMarker]\n检查结束，保留这条带正文的标记。"),
                          _meta={"nativeItemId": "marker-1", "contentSegment": "marker",
                                 "nativeType": "synthetic/previewMarker", "marker": True}),
            session_event(attempt_id, "agent_message_chunk",
                          content=session_text("最终答复：合成预览会话已结束。")),
        ))
        return events
    if pair == SESSION_VERY_LONG:
        # A session of many pages: reading 256 at a time takes more than ten
        # loads to reach the opening below.
        events = [session_event(attempt_id, "user_message_chunk",
                                content=session_text("长会话合成夹具：从最新处一直向前滚动，应能读到这条开头。"))]
        for index in range(1500):
            call_id = f"long-read-{index:04d}"
            events.extend((
                session_event(attempt_id, "tool_call", toolCallId=call_id, title="Read", kind="read",
                              status="in_progress",
                              rawInput={"file_path": f"synthetic/long/part-{index:04d}.txt"}),
                session_event(attempt_id, "tool_call_update", toolCallId=call_id,
                              status="completed", rawOutput={"lines": 1},
                              content=[{"type": "content", "content": session_text(f"part-{index:04d}: 一行。\n")}]),
            ))
            if index % 10 == 9:
                events.append(session_event(attempt_id, "agent_message_chunk",
                                            content=session_text(f"长会话第 {index + 1} 次读取完成，继续向前核对。")))
        events.append(session_event(attempt_id, "agent_message_chunk",
                                    content=session_text("长会话结束：已核对到最新一条。")))
        return events
    if pair == SESSION_RUNNING:
        return [session_event(attempt_id, "user_message_chunk", content=session_text("运行中的合成回合。")),
                session_event(attempt_id, "tool_call", toolCallId="claude-running-read", title="Read",
                              kind="read", status="in_progress",
                              rawInput={"file_path": "apps/console/src/session-view/blocks.ts"}),
                session_event(attempt_id, "tool_call_update", toolCallId="claude-running-read",
                              status="completed", rawOutput="读取 124 行。"),
                session_event(attempt_id, "tool_call", toolCallId="claude-running-search", title="Grep",
                              kind="search", status="in_progress",
                              rawInput={"pattern": "aria-expanded", "glob": "apps/console/src/**/*.tsx"}),
                session_event(attempt_id, "tool_call_update", toolCallId="claude-running-search",
                              status="completed", rawOutput="找到 3 处。"),
                session_event(attempt_id, "tool_call", toolCallId="claude-running-pending", title="Read",
                              kind="read", status="in_progress",
                              rawInput={"file_path": "apps/console/src/session-view/ToolRow.tsx"}),
                session_event(attempt_id, "agent_message_chunk",
                              content=session_text("开始核对当前结果。\n\n" + "运行中上下文，保留阅读位置。\n\n" * 50))]
    if pair == SESSION_CLAUDE:
        return [session_event(attempt_id, "user_message_chunk",
                              content=session_text("独立核对合成路径文档中的示例。")),
                session_event(attempt_id, "tool_call", toolCallId="claude-read-guide", title="Read",
                              kind="read", status="in_progress",
                              rawInput={"file_path": "docs/reference/path-guide.md"}),
                session_event(attempt_id, "tool_call_update", toolCallId="claude-read-guide",
                              status="completed", rawOutput="文档中的相对路径示例。",
                              content=[{"type": "content", "content": session_text("文档中的相对路径示例。")}]),
                session_event(attempt_id, "tool_call", toolCallId="claude-search-path", title="Grep",
                              kind="search", status="in_progress",
                              rawInput={"pattern": "synthetic/path", "glob": "docs/**/*.md"}),
                session_event(attempt_id, "tool_call_update", toolCallId="claude-search-path",
                              status="completed", rawOutput="2 个匹配。",
                              content=[{"type": "content", "content": session_text("2 个匹配。")}]),
                session_event(attempt_id, "agent_message_chunk",
                              content=session_text("路径示例与说明一致，准备提交结构化核对结果。")),
                session_event(attempt_id, "tool_call", toolCallId="claude-structured-output",
                              title="StructuredOutput", kind="other", status="in_progress",
                              rawInput={"outcome": {"disposition": "completed",
                                                    "summary": "独立核对完成：路径示例与说明一致。",
                                                    "needed": None}}),
                session_event(attempt_id, "tool_call_update", toolCallId="claude-structured-output",
                              status="in_progress"),
                session_event(attempt_id, "tool_call_update", toolCallId="claude-structured-output",
                              status="completed", rawOutput={"accepted": True})]
    if pair == SESSION_ZCODE:
        return [session_event(attempt_id, "user_message_chunk",
                              content=session_text("核对合成平台路径并交回有格式的结果。")),
                session_event(attempt_id, "tool_call", toolCallId="zcode-read", title="read_file",
                              kind="read", status="pending",
                              rawInput={"path": "synthetic/path-guide.txt"}),
                session_event(attempt_id, "tool_call_update", toolCallId="zcode-read",
                              status="completed", rawOutput={"success": True, "truncated": False,
                                                             "content": "路径示例已读取。", "lineCount": 1},
                              content=[{"type": "content", "content": session_text("路径示例已读取。")}]),
                session_event(attempt_id, "tool_call", toolCallId="zcode-checkpoint",
                              title="mcp__blackboard__hey_my_buddy_checkpoint", kind="other",
                              status="pending", rawInput={"note": "路径样例已核对"}),
                session_event(attempt_id, "tool_call_update", toolCallId="zcode-checkpoint",
                              status="completed", rawOutput={"ok": True}),
                session_event(attempt_id, "tool_call", toolCallId="zcode-finish",
                              title="mcp__blackboard__hey_my_buddy_finish_turn", kind="other",
                              status="pending", rawInput={"summary": "路径核对完成"}),
                session_event(attempt_id, "tool_call_update", toolCallId="zcode-finish",
                              status="completed", rawOutput={"ok": True}),
                session_event(attempt_id, "agent_message_chunk",
                              content=session_text("## 核对结果\n\n- 路径编码一致。\n- 示例可读取。"))]
    if pair == SESSION_ZCODE_OLD:
        return [session_event(attempt_id, "user_message_chunk",
                              content=session_text("读取旧版合成路径记录。")),
                session_event(attempt_id, "tool_call", toolCallId="zcode-old-read", title="read_file",
                              kind="read", status="pending"),
                session_event(attempt_id, "tool_call_update", toolCallId="zcode-old-read",
                              status="completed", rawOutput={"content": "旧记录没有保留工具输入。"}),
                session_event(attempt_id, "agent_message_chunk",
                              content=session_text("旧记录的读取结果已确认。"))]
    if pair == SESSION_DSH:
        return [session_event(attempt_id, "user_message_chunk",
                              content=session_text("合成平台路径的编码是否一致？")),
                session_event(attempt_id, "agent_message_chunk",
                              content=session_text("一致。合成样例里的路径可以正常读取。"))]
    if pair == SESSION_MACRO_REMOTE:
        return [session_event(attempt_id, "agent_message_chunk", content=session_text("远端计算完成，固定结果已交付。"))]
    if pair == SESSION_ROUTER:
        title = "mcp__hey_my_buddy_snapshot__submit_decision"
        accepted_id = SESSION_ROUTER_DECISION["callId"]
        return [session_event(attempt_id, "user_message_chunk",
                              content=session_text("ROLE: Router buddy\n为合成任务选择执行 buddy。")),
                session_event(attempt_id, "tool_call", toolCallId="router-submit-rejected", title=title,
                              kind="other", status="in_progress", rawInput={"buddyId": "outside-candidates"}),
                session_event(attempt_id, "tool_call_update", toolCallId="router-submit-rejected", status="failed",
                              rawOutput={"response": {"error": {"code": "router-out-of-bounds", "remainingRetries": 3}}}),
                session_event(attempt_id, "tool_call", toolCallId=accepted_id, title=title,
                              kind="other", status="in_progress", rawInput=SESSION_ROUTER_DECISION["decision"]),
                session_event(attempt_id, "tool_call_update", toolCallId=accepted_id, status="completed",
                              rawOutput={"response": {"data": {"accepted": True}}}),
                session_event(attempt_id, "agent_message_chunk", content=session_text("Done."))]
    if pair == SESSION_ROUTER_REVIEW:
        return [session_event(attempt_id, "user_message_chunk",
                              content=session_text("ROLE: Router buddy\nReview the synthetic Claude-only routing request.")),
                session_event(attempt_id, "tool_call", toolCallId="router-review-read", title="Read",
                              kind="read", status="in_progress",
                              rawInput={"file_path": "docs/reference/path-guide.md"}),
                session_event(attempt_id, "tool_call_update", toolCallId="router-review-read",
                              status="completed", rawOutput="Insufficient evidence for a confident selection."),
                session_event(attempt_id, "agent_message_chunk",
                              content=session_text(json.dumps({"domainNodeId": None, "taskType": "change", "buddyId": None,
                                                               "note": "合成证据不足，请 Host 选择。",
                                                               "evidence": ["候选约束仅指定 Claude。"]},
                                                              ensure_ascii=False)))]
    return []


def session_line(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def session_query(query: str) -> dict[str, int]:
    values = urllib.parse.parse_qs(query, keep_blank_values=True)
    if any(key not in ("before", "after", "limit") or len(items) != 1 for key, items in values.items()):
        raise PreviewError("INVALID_ARGUMENT", "Unknown or duplicate session parameter")
    params = {}
    for key, items in values.items():
        if re.fullmatch(r"[0-9]+", items[0]) is None:
            raise PreviewError("INVALID_ARGUMENT", "Session parameters must be decimal integers")
        params[key] = int(items[0])
    if "before" in params and "after" in params:
        raise PreviewError("INVALID_ARGUMENT", "before and after are mutually exclusive")
    if not 1 <= params.get("limit", 100) <= 256:
        raise PreviewError("INVALID_ARGUMENT", "limit must be between 1 and 256")
    return params


def session_coverage(pair: tuple[str, str]) -> dict:
    """Invented coverage examples for the synthetic preview, not native evidence."""
    coverage = {kind: {"status": "unverified"}
                for kind in ("messages", "reasoning", "tool-input", "tool-output", "plan")}
    coverage["messages"] = {"status": "evidenced", "version": "fixture CLI 1"}
    if pair in (SESSION_LONG, SESSION_ROUTER_REVIEW):
        coverage["reasoning"] = {"status": "unavailable", "reason": reason("session.not-recorded")}
    return coverage


def session_page(pair: tuple[str, str], params: dict[str, int], state: PreviewState) -> dict:
    """Page by JSONL byte boundaries, with bounded future appends for the running fixture."""
    metadata = {"state": "running" if pair == SESSION_RUNNING else "ended",
                "coverage": session_coverage(pair), "stopped": None}
    if pair == SESSION_ROUTER:
        metadata["acceptedDecision"] = SESSION_ROUTER_DECISION
    events = session_events(pair) + (state.session_appends if pair == SESSION_RUNNING else [])
    start = len(session_line(SESSION_HEADER))
    boundaries = [start]
    for event in events:
        boundaries.append(boundaries[-1] + len(session_line(event)))
    cursor = params.get("before", params.get("after"))
    if cursor == 0:
        if "before" in params:
            return {**metadata, "events": [], "before": 0, "after": 0, "hasEarlier": False}
        cursor = start
    if cursor is not None and cursor not in boundaries:
        raise PreviewError("INVALID_ARGUMENT", "Session offset is outside the event area or not a line boundary")
    if pair == SESSION_RUNNING and "after" in params:
        state.session_after_polls += 1
        if state.session_after_polls % 2 == 0:
            index = len(state.session_appends) + 1
            added = session_event(pair[1], "agent_message_chunk",
                                  content=session_text(f"运行中追加 {index}：合成输出继续到达。"),
                                  _meta={"nativeItemId": "running-message", "contentSegment": "main"})
            state.session_appends.append(added)
            events.append(added)
            boundaries.append(boundaries[-1] + len(session_line(added)))
    limit = params.get("limit", 100)
    if "after" in params:
        first = boundaries.index(cursor)
        last = min(len(events), first + limit)
    else:
        last = boundaries.index(cursor) if cursor is not None else len(events)
        first = max(0, last - limit)
    return {**metadata, "events": events[first:last], "before": boundaries[first], "after": boundaries[last],
            "hasEarlier": first > 0}


def session_read(task_id: str, attempt_id: str, params: dict[str, int], state: PreviewState) -> dict:
    entry = FIXTURES["runs"].get(task_id)
    if entry is None or attempt_id not in {item["attemptId"] for item in entry["attempts"]}:
        raise PreviewError("NOT_FOUND", "Not found")
    pair = (task_id, attempt_id)
    if task_id in state.removed_runs:
        raise PreviewError("SESSION_DELETED", "The session record was deleted",
                           reason=reason("session.deleted"))
    if pair in SESSION_ERRORS:
        _status, code, reason_code, message = SESSION_ERRORS[pair]
        raise PreviewError(code, message, reason=reason(reason_code))
    if pair not in SESSION_PAIRS:
        raise PreviewError("SESSION_NOT_RECORDED", "This attempt has no session record",
                           reason=reason("session.not-recorded"))
    return session_page(pair, params, state)


def deletion_scope(group: str) -> dict:
    """Invented storage facts; no file, native session or Git inspection occurs."""
    entries = [FIXTURES["runs"][run_id] for run_id in FIXTURES["groups"][group]]
    return {
        "artifacts": {"count": len({item["artifactId"] for entry in entries for item in artifact_views(entry)}),
                      "bytes": 16384 if group == MACRO_C else 0 if group == MACRO_EMPTY else None},
        "sessions": {"count": {MACRO_A: 7, MACRO_B: 9, MACRO_C: 1, STANDALONE_GROUP: 2, MACRO_REMOTE: 1}.get(group, 0),
                     "bytes": 0 if group == MACRO_EMPTY else None},
        "checkouts": sum(entry["checkout"] in ("existing", "worktree") for entry in entries),
        "gitRefs": {MACRO_A: 15, MACRO_B: 27, STANDALONE_GROUP: 6, MACRO_DELIVERY: 2}.get(group, 0),
    }


def deletion_preview(group: str, state: PreviewState | None = None) -> dict:
    if group not in FIXTURES["groups"] or state is not None and group in state.deleted:
        raise PreviewError("NOT_FOUND", "Unknown macroTaskId")
    members = set(FIXTURES["groups"][group])
    entries = [entry for entry in FIXTURES["runs"].values()
               if entry["runId"] in members or entry["kind"] == "decision" and entry["parentRunId"] in members]
    blockers: dict[tuple[str, str], dict] = {}

    def block(entry: dict, code: str, attempt_ids: list[str] | None = None) -> None:
        micro_task = entry["runId"] in members
        title = entry["title"] if micro_task else task_first_line(entry["task"])
        title_source = entry["titleSource"] if micro_task else "task" if title is not None else "none"
        blockers[(entry["runId"], code)] = {
            "runId": entry["runId"] if micro_task else None, "taskId": entry["runId"],
            "title": title, "titleSource": title_source,
            "state": entry["status"], "runState": entry["state"] if micro_task else None,
            "reason": reason(f"macro-task-deletion.{code}"), "attemptIds": sorted(attempt_ids or []),
        }

    for entry in entries:
        unconfirmed = [item["attemptId"] for item in entry["attempts"]
                       if item["state"] != "finished" or not item["shutdownConfirmed"]]
        if unconfirmed or not entry["shutdownConfirmed"]:
            block(entry, "stop-unconfirmed", unconfirmed)
        if entry["status"] in ("queued", "running", "cancelling", "reconciliation-needed"):
            block(entry, "queued" if entry["status"] == "queued" else "running")
        if entry["runId"] in members and entry["state"] not in ("accepted", "cancelled", "interrupted", "failed"):
            block(entry, {"delivered": "review", "awaiting-host": "awaiting-host"}.get(entry["state"], "running"))
        if entry["activeRequest"] is not None and entry["activeRequest"]["state"] == "open":
            block(entry, "awaiting-host")
        if any(item["state"] in ("recorded", "queued") for item in entry["continuations"]):
            block(entry, "queued")
    ordered = sorted(blockers.values(), key=lambda item: (item["taskId"], item["reason"]["code"]))
    return {"macroTaskId": group, "microTaskCount": len(members),
            "unconcludedFailureCount": sum(entry["runId"] in members and entry["state"] in ("failed", "interrupted")
                                           and entry["acceptedAt"] is None
                                           for entry in entries),
            "blockerTotal": len(ordered), "blockers": ordered[:50],
            "backupRetention": "until-backup-rotation", "deletionState": None, "scope": deletion_scope(group)}


def delete_macro_task(params: dict, state: PreviewState) -> dict:
    """The command route holds the instance lock across its mutation and reply."""
    group, count = params["macroTaskId"], params["microTaskCount"]
    preview = deletion_preview(group, state)
    if count != preview["microTaskCount"]:
        raise PreviewError("REVISION_CONFLICT", "The micro task count changed", microTaskCount=preview["microTaskCount"])
    if preview["blockerTotal"]:
        raise PreviewError("MACRO_TASK_NOT_SETTLED", "The macro task is not settled",
                           macroTaskId=group, blockerTotal=preview["blockerTotal"], blockers=preview["blockers"])
    members = set(FIXTURES["groups"][group])
    state.removed_runs.update(entry["runId"] for entry in FIXTURES["runs"].values()
                              if entry["runId"] in members or entry["kind"] == "decision" and entry["parentRunId"] in members)
    result = {"deletionId": f"synthetic-deletion-{group}", "macroTaskId": group,
              "microTaskCount": count, "state": "deleted", "deletedAt": OBSERVED_AT,
              "duplicate": False}
    state.deleted[group] = result
    state.work_control_receipts = {
        command_id: receipt for command_id, receipt in state.work_control_receipts.items()
        if receipt[1]["macroTaskId"] != group}
    return result


# --------------------------------------------------------------------------- #
# Thin projections: fixture record -> console DTO                              #
# --------------------------------------------------------------------------- #
def shutdown_view(entry: dict) -> dict:
    """Recorded stop evidence over Lead-owned micro tasks, excluding routing."""
    unconfirmed: list[str] = []
    stack = [entry]
    while stack:
        current = stack.pop()
        if not current["shutdownConfirmed"]:
            unconfirmed.append(current["runId"])
        stack.extend(child for child in FIXTURES["runs"].values()
                     if child["kind"] == "micro-task"
                     and child["leadOwner"] is not None and child["leadOwner"][0] == current["runId"])
    own = entry["shutdownConfirmed"]
    return {"selfConfirmed": own, "descendantsConfirmed": unconfirmed == ([] if own else [entry["runId"]]),
            "unconfirmedRunIds": unconfirmed[:32], "unconfirmedCount": len(unconfirmed), "truncated": False}


def attempt_view(entry: dict, item: dict) -> dict:
    buddy = item["buddy"]
    return {
        "attemptId": item["attemptId"], "taskId": entry["runId"], "generation": item["generation"],
        "workerId": "synthetic-worker-1", "workerIdentity": "synthetic preview worker (fixture)",
        "workerInstance": "synthetic-instance-1", "adapter": entry["adapter"] or buddy["harness"],
        "executionState": item["state"], "ownership": "owned", "issues": item["issues"],
        "runtimeIdentity": None, "leaseExpiresAt": None, "leaseSeconds": 900, "logPaths": {},
        "resultAvailable": item["result"] is not None, "shutdownConfirmed": item["shutdownConfirmed"],
        "cancelRequested": item["cancelRequestedAt"] is not None, "cancelRequestedAt": item["cancelRequestedAt"],
        "stopInitiator": item["stopInitiator"], "graceDeadline": item["graceDeadline"],
        "exitCode": 0 if item["state"] == "finished" else None, "signal": None, "error": item["error"],
        "startedAt": item["startedAt"], "finishedAt": item["finishedAt"], "createdAt": item["startedAt"],
        "updatedAt": item["finishedAt"] or item["startedAt"], "revision": 1,
        "tokenUsage": item["usage"],
        **({"providerRejection": item["result"]["result"]["providerRejection"]}
           if item["result"] is not None and "providerRejection" in item["result"]["result"] else {}),
        "releaseReason": item["releaseReason"],
        "reminders": ({"possiblyStuck": True, "lastNativeEventAt": instant(9, 40), "toolInProgress": False}
                      if entry["runId"] == "preview-run-a3"
                      else {"possiblyStuck": False, "lastNativeEventAt": None, "toolInProgress": False}),
        **({"result": item["result"]} if item["result"] is not None else {}),
    }


def task_view(entry: dict, state: PreviewState | None = None) -> dict:
    selected = entry["attempts"][-1] if entry["attempts"] else None
    receipt = selected["result"] if selected is not None and entry["resultAvailable"] else None
    adapter = entry["adapter"] or (entry["buddy"] or {}).get("harness", "dsh")
    duration = ({"modelResponseWaitSeconds": entry["modelResponseWaitSeconds"]} if adapter == "decision"
                else {"expectedSeconds": entry["expectedSeconds"]})
    spec: dict[str, Any] = {"task": entry["task"], "adapter": adapter, "cwd": entry["cwd"],
                            "workspace": entry["checkout"] != "none", **duration}
    if adapter == "command":
        spec["argv"] = ["/bin/printf", "synthetic preview command"]
    if entry["group"]:
        spec["macroTaskId"] = entry["group"]
    if entry["adapter"] == "decision" and entry.get("decisionId"):
        spec["decision"] = {"decisionId": entry["decisionId"], "kind": "select"}
    lineage = {**entry["lineage"], "buddy": buddy_view(entry["buddy"], state, entry["runId"])}
    if entry["kind"] == "micro-task":
        lineage["executionTarget"] = execution_target(state, entry["runId"])
    view: dict[str, Any] = {
        "runId": entry["runId"], "requestId": entry["requestId"],
        "owner": None if entry["kind"] == "micro-task" else "synthetic-worker-1", "adapter": adapter, "cwd": entry["cwd"], "task": entry["task"],
        "spec": spec, "inputFingerprint": digest(f"{entry['runId']}-fingerprint"), "fingerprintVersion": 3,
        "requiredCapabilities": [], "exclusiveResources": [], **duration,
        "state": entry["status"],
        "queueReason": "awaiting-owned" if entry["state"] == "waiting-owned" else None,
        "revision": entry["revision"],
        "selectedAttemptId": selected["attemptId"] if selected else None,
        "activeAttemptId": (selected["attemptId"] if selected and selected["state"] == "executing" else None),
        "createdAt": entry["createdAt"], "updatedAt": entry["updatedAt"], "acceptedAt": entry["acceptedAt"],
        "acceptanceNote": entry.get("acceptanceNote"),
        "resultAvailable": receipt is not None, "shutdownConfirmed": entry["shutdownConfirmed"],
        "cancellation": entry["cancellation"],
        "stopInitiator": selected["stopInitiator"] if selected else None,
        "graceDeadline": selected["graceDeadline"] if selected else None,
        "activity": entry["activity"], "lineage": lineage, "artifacts": entry["artifacts"],
        "artifactCount": len(entry["artifacts"]), "inquiries": {},
        # ADR-018: the selected attempt's per-attempt usage, also inside
        # `selectedAttempt`; null when no usage was recorded (never 0).
        "tokenUsage": selected["usage"] if selected is not None else None,
    }
    if entry["kind"] == "micro-task":
        view["workflow"] = workflow_extension(entry)
        view["workflowState"] = entry["state"]
        view["awaitingHost"] = entry["state"] == "awaiting-host"
        view["workflowShutdown"] = shutdown_view(entry)
    if selected is not None:
        view["selectedAttempt"] = attempt_view(entry, selected)
        view["attemptGeneration"] = selected["generation"]
        view["attemptState"] = selected["state"]
        view["workerId"] = "synthetic-worker-1"
        view["logPaths"] = {}
        view["cancelRequested"] = selected["cancelRequestedAt"] is not None
    if receipt is not None:
        # The route merges `task_result`: the adapter payload at `result` and the
        # receipt's remaining fields at `resultMeta`.
        view.update({"result": receipt["result"],
                     "resultMeta": {key: value for key, value in receipt.items() if key != "result"},
                     "attemptId": selected["attemptId"], "resultDelivered": True})
        if "providerRejection" in receipt["result"]:
            view["providerRejection"] = receipt["result"]["providerRejection"]
        if "inputFailure" in receipt["result"]:
            view["inputFailure"] = receipt["result"]["inputFailure"]
    return view


def workflow_actions(entry: dict) -> list[str]:
    """Host verbs allowed on the synthetic micro task in its current state."""
    state, status = entry["state"], entry["status"]
    if state in ("accepted", "cancelled"):
        return ["get"]
    if status in ("queued", "running", "cancelling", "reconciliation-needed") or state in ("executing", "waiting-owned"):
        actions = ["await", "inquire"]
        if entry["interruption"] is None:
            actions.append("interrupt")
        return actions + ["get"]
    if state == "delivered":
        return ["accept", "continue", "cancel", "get"]
    if state == "awaiting-host":
        return ["continue", "cancel", "get"]
    if state in ("interrupted", "failed"):
        return (["continue"] if entry["attempts"] else []) + ["cancel", "get"]
    return ["get"]


def workflow_extension(entry: dict) -> dict:
    extension = {"state": entry["state"], "awaitingHost": entry["state"] == "awaiting-host",
                 "checkout": entry["checkout"], "projectKind": PROJECTS[entry["project"]]["kind"] if entry["project"] else None,
                 "continuationCount": entry["continuationCount"],
                 "activeRequestId": (entry["activeRequest"]["requestId"] if entry["activeRequest"] else None),
                 "title": entry["title"],
                 "macroTaskId": entry["group"],
                 "actions": workflow_actions(entry),
                 "cancellation": entry["cancellation"], "interruption": entry["interruption"]}
    if entry["activeRequest"]:
        extension["requestSummary"] = entry["activeRequest"]["summary"]
        extension["requestReason"] = entry["activeRequest"]["reason"]
        extension["requestRouting"] = entry["activeRequest"]["routing"]
    return extension


def turn_view(entry: dict, item: dict, state: PreviewState | None = None) -> dict:
    """One turn as the board lists it: no turn carries its result here."""
    return {
        "turnId": item["turnId"], "turnIndex": item["turnIndex"], "attemptId": item["attemptId"],
        "expectedSeconds": item["expectedSeconds"],
        "checkout": entry["checkout"], "projectKind": PROJECTS[entry["project"]]["kind"] if entry["project"] else None,
        "access": entry["access"],
        "generation": item["generation"], "resumeMode": "reconstructed-new-session",
        "sessionId": None, "state": item["turnState"] or ("returned" if item["state"] == "finished" else "open"),
        "disposition": item["disposition"], "createdAt": item["startedAt"],
        "updatedAt": item["finishedAt"] or item["startedAt"],
        "buddy": buddy_view(item["buddy"], state, entry["runId"]),
        "routing": ({"decisionId": entry["routing"]["decisionId"], "buddyRevision": 2}
                    if entry["routing"] and entry["routing"]["decisionId"]
                    and item["turnIndex"] == len(entry["attempts"])
                    else None),
        # Each turn keeps its own per-attempt usage record; never a
        # session-cumulative number.
        "tokenUsage": item["usage"],
        **({"inputFailure": item["result"]["result"]["inputFailure"]}
           if item["result"] is not None and "inputFailure" in item["result"]["result"] else {}),
    }


def turn_views(entry: dict, state: PreviewState | None = None) -> list[dict]:
    """Turn index, newest first, like ``workflow.compact``."""
    return [turn_view(entry, item, state) for item in reversed(entry["attempts"])]


def turn_summary(item: dict) -> str:
    return ((item["result"] or {}).get("result") or {}).get("finalText", "")


def request_records(entry: dict) -> list[dict]:
    """Every request of the run as the audit lists it, oldest first; the open one is the active request."""
    records = []
    for span_item in entry["spans"]:
        if span_item["kind"] != "host":
            continue
        active = entry["activeRequest"] if entry["activeRequest"] and entry["activeRequest"]["requestId"] == span_item["requestId"] else None
        records.append(active or {
            "requestId": span_item["requestId"], "decisionId": None, "routing": False,
            "state": span_item["state"], "summary": span_item.get("summary") or "",
            "reason": span_item.get("reason"),
            "createdAt": span_item["startAt"], "decidedAt": span_item["endAt"],
        })
    return records


PREVIEW_RESOLUTIONS = {
    "req-a1-1": {"legacy": True, "resolution": {
        "conflictId": "conflict-a1", "action": "restore", "state": "restored", "actor": host_actor(),
    }},
    "req-a2-1": {"result": {"conflictId": "conflict-a2", "state": "adopted",
                            "artifactId": "art-a2-partial", "resolvedFingerprint": digest("conflict-a2")}},
}


def workflow_view(entry: dict, state: PreviewState | None = None) -> dict:
    """The micro task view consumed by ``TaskDetails``/``WorkflowPanel``."""
    turns = turn_views(entry, state)
    owned = [{"runId": child["runId"], "leadTurnId": child["leadOwner"][1],
              "createdAt": child["createdAt"], "state": child["state"]}
             for child in FIXTURES["runs"].values()
             if child["leadOwner"] and child["leadOwner"][0] == entry["runId"]]
    routing = ({key: entry["routing"][key] for key in
                ("status", "decisionId", "taskId", "attemptId", "generation", "selectedBuddy", "reason", "note",
                 "constraints", "requiredCapabilities", "source", "routingBasis", *ROUTING_FACT_KEYS)}
               if entry["routing"] else {"status": "explicit" if entry["buddy"] else "needs-host",
                                         "decisionId": None, "taskId": None, "constraints": {},
                                         "source": "original-explicit" if entry["buddy"] else None})
    return {
        "runId": entry["runId"],
        "requestId": entry["requestId"], "title": entry["title"], "macroTaskId": entry["group"],
        "project": {"id": PROJECTS[entry["project"]]["id"], "kind": PROJECTS[entry["project"]]["kind"]} if entry["project"] else None,
        "checkout": entry["checkout"], "access": entry["access"], "accessNote": None,
        "executionWorkspace": {"kind": entry["checkout"], "access": entry["access"],
                               "cwd": entry["cwd"], "projectId": PROJECTS[entry["project"]]["id"] if entry["project"] else None,
                               "integrator": False},
        **({"unsealedChanges": True} if entry["checkout"] in ("none", "scratch", "macro") and entry["access"] != "read" else {}),
        "state": entry["state"], "status": entry["status"],
        "queueReason": "awaiting-owned" if entry["state"] == "waiting-owned" else None,
        "awaitingHost": entry["state"] == "awaiting-host",
        "continuationCount": entry["continuationCount"],
        # ADR-012: whether the Host may still re-choose the buddy, and the
        # recorded interruption and terminal cancellation of a stopped micro task.
        "cancellation": entry["cancellation"],
        "interruption": entry["interruption"],
        "microTask": {"task": entry["task"],
                 "harness": entry["adapter"] or (entry["buddy"] or {}).get("harness", "dsh"),
                 "cwd": entry["cwd"], "fingerprint": digest(f"{entry['runId']}-micro-task")},
        "buddy": buddy_view(entry["buddy"], state, entry["runId"]),
        "executionTarget": execution_target(state, entry["runId"]),
        "providerCooling": ({"provider": "deepseek-official", "coolingUntil": COOLING_UNTIL,
                             "consecutiveRejections": 2}
                            if entry["buddy"] and entry["buddy"]["harness"] == "dsh"
                            and entry["buddy"]["provider"] == "deepseek-official" else None),
        "buddyRevision": 2 if entry["buddy"] else None,
        "routing": routing_view(routing, state), "turns": turns,
        "currentTurn": ({**turns[0], "summary": turn_summary(entry["attempts"][-1]),
                         "needed": entry["activeRequest"]["summary"] if entry["activeRequest"] and entry["attempts"][-1].get("disposition") == "attention" else None} if turns else None),
        "activeRequest": entry["activeRequest"],
        "requests": [{key: record[key] for key in ("requestId", "state", "createdAt", "decidedAt",
                                                       "decisionId", "routing", "reason") if key in record}
                     | ({"inputFailure": record["inputFailure"]} if "inputFailure" in record else {})
                     for record in request_records(entry)],
        "delegationAuthority": entry["delegationAuthority"],
        "counts": {"turns": len(turns),
                                                            "openRequests": 1 if entry["activeRequest"] else 0,
                                                            "ownedMicroTasks": len(owned),
                                                            "artifacts": len(entry["artifacts"])},
        "ownedMicroTasks": owned, "workspaceConflicts": [
            {"conflictId": "conflict-a2", "action": "adopt", "actor": host_actor(), "note": None}
        ] if entry["runId"] == "preview-run-a2" else [], "artifacts": artifact_views(entry), "integrations": entry["integrations"],
        "shutdown": shutdown_view(entry),
        "truncated": {"turns": 0, "requests": 0, "ownedMicroTasks": 0, "artifacts": 0, "pendingRequests": 0},
        "workspace": ({"kind": "none", "path": entry["cwd"],
                       "projectId": PROJECTS[entry["project"]]["id"], "projectKind": PROJECTS[entry["project"]]["kind"],
                       "access": entry["access"], "integrator": False,
                       **({"unsealedChanges": True} if entry["access"] == "write" else {})}
                      if entry["checkout"] == "none" else None if entry["checkout"] in ("scratch", "macro") else
                      {"workspaceId": f"ws-{entry['runId']}", "path": entry["cwd"], "kind": "worktree",
                       "access": "write", "inputCommit": digest(f"{entry['runId']}-input")[:40],
                       "manifestSha256": digest(f"{entry['runId']}-workspace")}),
        "createdAt": entry["createdAt"], "updatedAt": entry["updatedAt"],
        # A sealed partial output is never the run's final artifact.
        "finalArtifactId": next((item["artifactId"] for item in reversed(entry["artifacts"])
                                 if item.get("final", True)), None),
        "finalAttemptId": (entry["attempts"][-1]["attemptId"]
                           if entry["resultAvailable"] and entry["attempts"]
                           and entry["state"] in ("delivered", "awaiting-host", "accepted")
                           and shutdown_view(entry)["descendantsConfirmed"]
                           and entry["attempts"][-1]["disposition"] == "completed" else None),
        "task": task_view(entry, state),
    }


def task_first_line(task_text: str) -> str | None:
    """The bounded first nonempty task line, like the 0.15.1 read projection."""
    for line in task_text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:200]
    return None


PREVIEW_FIXES = {"preview-run-a2": "preview-run-a1", "preview-run-a3": "preview-run-a1"}


def timeline_row(entry: dict, state: PreviewState | None = None) -> dict:
    attempts = entry["attempts"]
    confirmed = sum(1 for item in attempts if item["state"] == "finished" and item["shutdownConfirmed"])
    row = {
        "runId": entry["runId"], "rootRunId": entry["rootRunId"],
        "rootLeadRunId": entry["lineage"]["rootLeadRunId"],
        "leadOwnership": entry["lineage"]["leadOwnership"],
        "delegationAuthority": entry["delegationAuthority"],
        "title": entry["title"], "titleSource": entry["titleSource"],
        "taskSummary": task_first_line(entry["task"]),
        "createdAt": entry["createdAt"], "state": entry["state"], "status": entry["status"],
        "conclusionStatus": entry["cancellation"]["executionStatus"] if entry["cancellation"] else None,
        "category": entry["category"], "shutdownConfirmed": len(attempts) == confirmed,
        "kind": entry["kind"],
        "buddy": buddy_view(entry["buddy"], state, entry["runId"]),
        "executionTarget": execution_target(state, entry["runId"]),
        "acceptedAt": entry["acceptedAt"],
        "reviewRejectedAt": None, "reviewRejectionNote": None,
    }
    if entry["runId"] in PREVIEW_FIXES:
        target = FIXTURES["runs"][PREVIEW_FIXES[entry["runId"]]]
        row["fixes"] = target["runId"]
        row["fixesTitle"] = target["title"]
        row["fixesTitleSource"] = target["titleSource"]
    fixed_by = [run_id for run_id, target in PREVIEW_FIXES.items() if target == entry["runId"]]
    if fixed_by:
        row["fixedBy"] = fixed_by
    return row


def macro_task_summary(group: str, matching: set[str], state: PreviewState | None = None) -> dict:
    entries = [projected_run(FIXTURES["runs"][run_id], state) for run_id in FIXTURES["groups"][group]]
    counts = {"roots": 0, "accepted": 0, "failed": 0, "active": 0, "host": 0, "review": 0, "ended": 0,
              "unfinished": 0, "delivered": 0}
    for entry in entries:
        counts[entry["category"]] += 1
        counts["roots"] += 1
        if entry["state"] not in ("accepted", "cancelled", "delivered"):
            counts["unfinished"] += 1
        if entry["state"] == "delivered":
            counts["delivered"] += 1
        if entry["acceptedAt"] is not None:
            counts["accepted"] += 1
        if (entry["cancellation"] or {}).get("executionStatus") == "failed":
            counts["failed"] += 1
    category_state = next((name for name in ("host", "active", "review") if counts[name]), "ended")
    if group.startswith("macro-"):
        meta = MACRO_TASKS[group]
        title, title_source, project = meta["title"], "macro-task", meta["project"]
        created, kind = meta["createdAt"], "macro-task"
        roots = [entry["runId"] for entry in entries]
    else:
        root = FIXTURES["runs"][group[len("run:"):]]
        title, title_source, project = root["title"], root["titleSource"], root["project"]
        created, kind, roots = root["createdAt"], "standalone", [root["runId"]]
    seq, at = FIXTURES["group_activity"][group]
    return {
        "macroTaskId": group, "kind": kind, "title": title, "titleSource": title_source,
        "project": PROJECTS[project],
        "createdAt": created, "lastActivityAt": at, "lastActivitySeq": seq,
        "state": "empty" if not entries and kind == "macro-task" else category_state,
        "paused": ({"pausedAt": OBSERVED_AT, "shutdownConfirmed": all(
            entry["shutdownConfirmed"] for entry in entries)}
                   if state is not None and group in state.paused_groups else None),
        "counts": counts, "matchingRuns": len(matching), "rootRunIds": roots,
    }


def span_views(entry: dict, state: PreviewState | None = None) -> list[dict]:
    attempts = {item["attemptId"]: item for item in entry["attempts"]}
    selected = entry["attempts"][-1] if entry["attempts"] else None
    views = []
    for item in entry["spans"]:
        execution = item["kind"] == "execution"
        attempt = attempts.get(item["attemptId"]) if execution else None
        current = (attempt is not None and attempt is selected and entry["status"] == "running"
                   and attempt["state"] != "finished" and attempt["result"] is None)
        usage_attempt = (next(record for record in FIXTURES["runs"][item["decisionTaskId"]]["attempts"]
                              if record["attemptId"] == item["attemptId"]) if item["kind"] == "routing" else attempt)
        views.append({
            **{key: value for key, value in item.items() if key != "summary"}, "runId": entry["runId"],
            # Match execution reads from attempts, which do not record effort.
            "buddy": buddy_view({**item["buddy"], "effort": None} if execution and item["buddy"] else item["buddy"], state),
            **({"routing": routing_view(item["routing"], state)} if "routing" in item else {}),
            "expectedSeconds": attempt["expectedSeconds"]
            if attempt is not None else None,
            "reminders": attempt_view(entry, attempt)["reminders"] if current else None,
            "inquiries": [{key: message[key] for key in ("inquiryId", "createdAt", "author", "state")}
                          for message in entry["messages"] if message["attemptId"] == attempt["attemptId"]]
            if attempt is not None else None,
            **({"terminationReason": attempt["result"]["terminationReason"]}
               if execution and attempt is not None and attempt["result"] is not None else {}),
            **({"tokenUsage": usage_attempt["usage"]} if usage_attempt is not None else {}),
        })
    return views


def marker_views(run_ids: list[str]) -> list[dict]:
    wanted = set(run_ids)
    return [item for _run_id, item in FIXTURES["markers"] if item["runId"] in wanted]


# --------------------------------------------------------------------------- #
# Filters and one-page reads                                                    #
# --------------------------------------------------------------------------- #
def parse_query(query: str, allowed: frozenset[str]) -> dict:
    entries = urllib.parse.parse_qs(query, keep_blank_values=True)
    params: dict[str, Any] = {}
    for name in sorted(entries):
        if name not in allowed:
            raise PreviewError("INVALID_ARGUMENT", f"Unknown parameter: {name}")
        if len(entries[name]) != 1 or not entries[name][0]:
            raise PreviewError("INVALID_ARGUMENT", f"{name} must be a single nonempty value")
        params[name] = entries[name][0]
    return params


def parse_limit(params: dict, default: int, maximum: int) -> int:
    if "limit" not in params:
        return default
    if not INTEGER.match(params["limit"]):
        raise PreviewError("INVALID_ARGUMENT", "limit must be a nonnegative integer")
    value = int(params["limit"])
    if not 1 <= value <= maximum:
        raise PreviewError("INVALID_ARGUMENT", f"limit must be between 1 and {maximum}")
    return value


def applied_filters(params: dict) -> dict:
    applied: dict[str, Any] = {}
    for key, limit in (("query", 200),):
        if params.get(key):
            if len(params[key]) > limit:
                raise PreviewError("INVALID_ARGUMENT", f"{key} is too long")
            applied[key] = params[key]
    name = params.get("filter") or "all"
    if name not in ("all", "active", "host", "review"):
        raise PreviewError("INVALID_ARGUMENT", "filter must be one of: all, active, host, review")
    if name != "all":
        applied["filter"] = name
    return applied


def matches(entry: dict, applied: dict) -> bool:
    """The fixture member predicate: project/host/query and the shared filters."""
    if applied.get("query"):
        buddy = entry["buddy"] or {}
        project_path = (PROJECTS[entry["project"]]["path"] or PROJECTS[entry["project"]]["label"]) if entry["project"] else ""
        haystack = " ".join((entry["runId"], entry["title"] or "", project_path,
                             buddy.get("harness", ""), buddy.get("model", ""))).casefold()
        if applied["query"].casefold() not in haystack:
            return False
    name = applied.get("filter", "all")
    if name == "all":
        return True
    if name == "host":
        return entry["category"] == "host"
    if name == "active":
        return entry["status"] in ("queued", "running", "cancelling", "reconciliation-needed") or \
            entry["state"] in ("executing", "awaiting-host", "waiting-owned", "failed", "interrupted")
    return entry["category"] == "review"


def group_matching(group: str, applied: dict, state: PreviewState | None = None) -> set[str]:
    return {run_id for run_id in FIXTURES["groups"][group]
            if matches(projected_run(FIXTURES["runs"][run_id], state), applied)}


def preview_list_rows(applied: dict, state: PreviewState | None) -> list[dict]:
    rows = []
    for group in FIXTURES["groups"]:
        if state is not None and group in state.deleted:
            continue
        matching = group_matching(group, applied, state)
        meta = MACRO_TASKS.get(group)
        query = (applied.get("query") or "").casefold()
        macro_text = (" ".join((group, meta["title"], meta["goal"]["body"] if meta["goal"] else "",
                                 PROJECTS[meta["project"]]["id"],
                                 PROJECTS[meta["project"]]["path"])) if meta else "").casefold()
        macro_match = bool(meta and (not query or query in macro_text))
        filter_name = applied.get("filter", "all")
        has_filtered_member = bool(group_matching(group, {"filter": filter_name}, state))
        if matching or macro_match and (filter_name == "all" or has_filtered_member):
            rows.append(macro_task_summary(group, matching, state))
    # These rows exercise a page boundary without changing the timeline fixtures.
    template = macro_task_summary(MACRO_C, set(FIXTURES["groups"][MACRO_C]))
    for index in range(LIST_PADDING_COUNT):
        row = {**template, "macroTaskId": f"macro-preview-list-{index + 1}",
               "title": f"合成分页任务 {index + 1}",
               "createdAt": instant(0, index + 1), "lastActivityAt": instant(0, index + 1),
               "lastActivitySeq": index + 1, "state": "ended", "matchingRuns": 1,
               "rootRunIds": [], "counts": {**template["counts"], "roots": 1,
                                            "accepted": 1, "failed": 0, "active": 0, "host": 0,
                                            "review": 0, "ended": 1, "unfinished": 0, "delivered": 0}}
        if applied.get("query") and applied["query"].casefold() not in (row["title"] + " " + row["project"]["label"]).casefold():
            continue
        if applied.get("filter") in ("active", "host", "review"):
            continue
        rows.append(row)
    return rows


def macro_task_page(params: dict, state: PreviewState | None = None) -> dict:
    group_id = params.get("group")
    if "before" in params and group_id is None:
        raise PreviewError("INVALID_ARGUMENT", "before requires group")
    if group_id is not None and not (group_id.startswith("project:") and group_id[8:].strip()):
        raise PreviewError("INVALID_ARGUMENT", "group must be project:<projectId>")
    limit = parse_limit(params, LIST_GROUP_LIMIT if group_id is not None else LIST_FIRST_LIMIT, 100)
    applied = applied_filters(params)
    sort = params.get("sort", "activity-desc")
    if sort not in ("activity-desc", "activity-asc", "created-desc", "created-asc"):
        raise PreviewError("INVALID_ARGUMENT", "sort must be one of: activity-desc, activity-asc, created-desc, created-asc")
    base_scope = {key: value for key, value in applied.items() if key != "filter"}
    totals = {name: len(preview_list_rows({**base_scope, "filter": name}, state))
              for name in ("all", "active", "host", "review")}
    rows = preview_list_rows(applied, state)
    if sort.startswith("activity"):
        rows.sort(key=lambda row: (row["lastActivitySeq"], row["macroTaskId"]),
                  reverse=sort.endswith("desc"))
    else:
        rows.sort(key=lambda row: (row["createdAt"] or "", row["macroTaskId"]),
                  reverse=sort.endswith("desc"))
    grouped: dict[str, dict] = {}
    for row in rows:
        identity = f"project:{row['project']['id']}"
        grouped.setdefault(identity, {"id": identity, "project": row["project"],
                                      "total": 0, "macroTasks": [], "nextCursor": None})
        grouped[identity]["macroTasks"].append(row)
        grouped[identity]["total"] += 1
    before = params.get("before")
    if before is not None and (not before.startswith(f"preview:{group_id}:") or
                               not before.removeprefix(f"preview:{group_id}:").isdigit()):
        raise PreviewError("INVALID_ARGUMENT", "invalid group cursor")
    offset = int(before.rsplit(":", 1)[1]) if before is not None else 0
    if group_id is not None and group_id not in grouped:
        return {"groups": [{"id": group_id, "project": None, "total": 0, "macroTasks": [], "nextCursor": None}],
                "totals": totals, "cursor": state.cursor if state is not None else FIXTURES["head"], "changed": False,
                "defaults": {"firstLimit": LIST_FIRST_LIMIT, "groupLimit": LIST_GROUP_LIMIT}}
    selected = [grouped[group_id]] if group_id is not None else list(grouped.values())
    for group in selected:
        full = group["macroTasks"]
        group["macroTasks"] = full[offset:offset + limit]
        group["nextCursor"] = f"preview:{group['id']}:{offset + limit}" if offset + limit < len(full) else None
    return {
        "groups": selected, "totals": totals,
        "cursor": state.cursor if state is not None else FIXTURES["head"], "changed": False,
        "defaults": {"firstLimit": LIST_FIRST_LIMIT, "groupLimit": LIST_GROUP_LIMIT},
    }


CAPS = {"normal": (200, 800, 800), "error": (200, 800, 800), "readme": (200, 800, 800),
        "truncated": (3, 3, 3)}


def macro_task_timeline(params: dict, scenario: str, state: PreviewState | None = None) -> dict:
    group = params.get("macroTaskId", "")
    if not MACRO_TASK_ID.match(group) or group not in FIXTURES["groups"] or state is not None and group in state.deleted:
        raise PreviewError("NOT_FOUND", "Unknown macroTaskId")
    limit = parse_limit(params, 100, 200)
    applied = applied_filters(params)
    entries = [projected_run(FIXTURES["runs"][run_id], state) for run_id in FIXTURES["groups"][group]]
    matching = group_matching(group, applied, state)
    selected = sorted((entry for entry in entries if entry["runId"] in matching),
                      key=lambda entry: (entry["createdAt"], entry["runId"]))
    row_cap, span_cap, event_cap = CAPS.get(scenario, CAPS["normal"])
    shown = selected[:min(limit, row_cap)]
    spans = sorted((item for entry in shown for item in span_views(entry, state)),
                   key=lambda item: (item["startAt"] or "", item["runId"], item["spanId"]))
    markers = marker_views([entry["runId"] for entry in shown])
    span_total, marker_total = len(spans), len(markers)
    spans, markers = spans[:span_cap], markers[:event_cap]
    truncated = {"rows": len(selected) > len(shown), "spans": span_total > len(spans),
                 "events": marker_total > len(markers)}
    return {
        "macroTask": {**macro_task_summary(group, matching, state),
                      "goal": MACRO_TASKS[group]["goal"] if group.startswith("macro-") else None},
        "remoteWorkspaces": available_remote_workspaces(state) if group == MACRO_REMOTE else [],
        "observedAt": OBSERVED_AT,
        "cursor": state.cursor if state is not None else FIXTURES["head"], "rows": [timeline_row(entry, state) for entry in shown],
        "spans": spans, "events": markers,
        "totals": {"rows": len(selected), "spans": span_total, "events": marker_total,
                   "allRows": len(entries)},
        "truncated": truncated, "filtered": bool(applied),
        "scopeComplete": not applied and not any(truncated.values()),
    }


def available_remote_workspaces(state: PreviewState | None) -> list[dict]:
    cleared = state.cleared_storage if state is not None else ()
    return [workspace.copy() for workspace in REMOTE_WORKSPACES if workspace["workspaceId"] not in cleared]


def preview_storage_plan(params: dict, state: PreviewState) -> dict:
    macro_id = params.get("macroTaskId")
    if macro_id is not None:
        if macro_id not in MACRO_TASKS or macro_id in state.deleted:
            raise PreviewError("NOT_FOUND", "Unknown macro task")
        rows = available_remote_workspaces(state) if macro_id == MACRO_REMOTE else []
    else:
        rows = available_remote_workspaces(state) if MACRO_REMOTE not in state.deleted else []
    now = datetime.now(timezone.utc)
    candidates = []
    for workspace in rows:
        if params.get("nodeId", workspace["nodeId"]) != workspace["nodeId"]:
            continue
        missing = macro_id is not None and workspace["nodeId"] == BRIDGE_NODE_ID
        measured = macro_id is not None
        candidates.append({
            **workspace, "id": workspace["workspaceId"], "category": "remote-workspaces",
            "macroTaskId": MACRO_REMOTE, "macroTitle": MACRO_TASKS[MACRO_REMOTE]["title"],
            "nodeLedgerId": str(uuid.UUID(int=1)), "bytes": (0 if missing else 2_097_152) if measured else None,
            "fingerprint": digest(workspace["workspaceId"]) if measured and not missing else None,
            "measuredAt": now.isoformat() if measured else None, "remoteState": ("missing" if missing else "present") if measured else "unknown",
            "missingAtPath": missing, "neverDispatched": False, "eligible": measured,
            "reasons": [] if measured else ["retained-macro-workspace"],
            "warning": "Files you place in the managed directory will also be removed when it is cleared.",
        })
    categories = ["remote-workspaces"]
    if macro_id is None:
        for index, category in enumerate(("inbound-workspaces", "repository-caches", "backup"), 1):
            categories.append(category)
            if category not in state.cleared_storage:
                candidates.append({"id": category, "category": category, "path": f"/synthetic-preview/storage/{category}",
                                   "eligible": category != "backup", "bytes": index * 1024,
                                   "reasons": ["durable-record"] if category == "backup" else []})
    summaries = []
    for category in categories:
        items = [item for item in candidates if item["category"] == category]
        eligible = [item for item in items if item["eligible"]]
        summaries.append({"id": category, "bytes": sum(item["bytes"] or 0 for item in items), "count": len(items),
                          "reclaimableBytes": sum(item["bytes"] or 0 for item in eligible), "eligibleCount": len(eligible),
                          "reasons": sorted({reason for item in items for reason in item["reasons"]})})
    plan = {"planId": f"stg-{uuid.uuid4().hex}", "createdAt": now.isoformat(), "expiresAt": (now + timedelta(minutes=15)).isoformat(),
            "categories": summaries, "candidates": candidates, "orphanProcesses": []}
    state.storage_plans[plan["planId"]] = plan
    return plan


def preview_storage_apply(params: dict, state: PreviewState) -> dict:
    plan_id, command_id = params["planId"], params["commandId"]
    receipt = state.storage_receipts.get(command_id)
    if receipt is not None:
        if receipt["planId"] != plan_id:
            raise PreviewError("CONFLICT", "This command belongs to another storage plan")
        return receipt
    plan = state.storage_plans.get(plan_id)
    if plan is None:
        raise PreviewError("NOT_FOUND", "Unknown storage plan")
    if datetime.fromisoformat(plan["expiresAt"]) <= datetime.now(timezone.utc):
        raise PreviewError("PLAN_EXPIRED", "Storage plan expired")
    removed, skipped = [], []
    for row in plan["candidates"]:
        if not row["eligible"]:
            continue
        identity = {name: row[name] for name in ("id", "path", "workspaceId", "nodeId", "macroTaskId", "missingAtPath") if name in row}
        if row["id"] in state.cleared_storage or row.get("macroTaskId") in state.deleted:
            skipped.append(identity | {"reasons": ["workspace-changed-replan"]})
        else:
            removed.append(identity | {"bytes": row["bytes"]})
            state.cleared_storage.add(row["id"])
    receipt = {"planId": plan_id, "removedBytes": sum(row["bytes"] for row in removed), "removed": removed,
               "skipped": skipped, "complete": True}
    state.storage_receipts[command_id] = receipt
    return receipt


def buddy_views(state: PreviewState | None = None) -> list[dict]:
    # All buddy claims here are synthetic, including decision support. They
    # provide UI choices without asserting native verification of real models.
    views = []
    target = execution_target(state)
    settings = ({row["buddy_id"]: row for row in state.policy_db.execute("SELECT buddy_id,alias,enabled FROM buddies")}
                if state is not None and state.policy_db is not None else {})
    for harness, provider, model, efforts, enabled in CATALOG:
        for effort_rank, effort in enumerate(efforts):
            available = harness != LOGGED_OUT_HARNESS
            pending = (harness, provider, model) == PENDING_MODEL
            buddy_id = f"{harness}:{provider}:{model}:{effort}"
            saved = settings.get(buddy_id)
            view = {"buddyId": buddy_id, "nodeId": target["nodeId"], "nodeAlias": target["alias"],
                    "isLocal": target["isLocal"], "alias": saved["alias"] if saved is not None else None,
                    "harness": harness, "provider": provider, "model": model,
                    "effort": effort, "effortRank": effort_rank,
                    "available": available, "enabled": bool(saved["enabled"]) if saved is not None else effort in enabled,
                    "capabilities": [f"execution:{harness}", "routing:fast"],
                    "contextWindow": 200000, "description": "synthetic preview model catalog entry",
                    "source": "synthetic-preview", "catalogState": "ready", "catalogReason": None,
                    "catalogStatus": "pending" if pending else "available",
                    "providerCooling": ({"provider": "deepseek-official", "coolingUntil": COOLING_UNTIL,
                                         "consecutiveRejections": 2}
                                        if harness == "dsh" and provider == "deepseek-official" else None),
                    "billing": {'kind': 'subscription' if harness in ('codex', 'claude') else 'metered',
                                'source': 'synthetic-preview', 'observedAt': OBSERVED_AT}}
            if not available:
                view["unavailableReason"] = reason("harness.login-required", operation="execution")
            if pending:
                view["pendingSince"] = "2026-09-26T03:00:00Z"
            views.append(view)
    if state is not None and state.multinode:
        remote = next(node for node in execution_nodes(state) if node["nodeId"] == REMOTE_NODE_ID)
        views.extend(remote_buddies(views, remote, settings))
    if state is not None and state.policy_db is not None:
        from hey_my_buddy.blackboard.routing.cooling import cooling
        for buddy in views:
            buddy["providerCooling"] = cooling(state.policy_db, buddy, now=_cooling_clock.isoformat())
    # The four buddies the runs use come first, as the snapshot always listed them.
    used = [f"{cfg['harness']}:{cfg['provider']}:{cfg['model']}:{cfg['effort']}" for cfg in CONFIGS]
    return sorted(views, key=lambda view: used.index(view["buddyId"]) if view["buddyId"] in used else len(used))


def remote_buddies(local_buddies, remote, settings):
    """A second host offering the same Codex model service and its effort variants."""
    views = []
    for buddy in local_buddies:
        if buddy["model"] != "gpt-5-codex":
            continue
        remote_id = f'windows:{buddy["buddyId"]}'
        saved = settings.get(remote_id)
        views.append({
            **buddy, "buddyId": remote_id, "nodeId": remote["nodeId"], "nodeAlias": remote["alias"],
            "isLocal": False, "available": remote["trustState"] == "active", "alias": saved["alias"] if saved else None,
            "enabled": bool(saved["enabled"]) if saved else buddy["effort"] == "high",
        })
    return views


def model_views() -> dict:
    """Current model identities, profile facts and service correspondences."""
    names: dict[str, list[dict]] = {name: [] for name in MODEL_IDS}
    correspondences = []
    for harness, provider, name, _efforts, _enabled in CATALOG:
        service = {"nodeId": EXECUTION_NODE_ID, "harness": harness, "provider": provider, "model": name}
        names[name].append(service)
        source = ("profile" if name == "gpt-5-mini"
                  else "user" if harness == "zcode" else "same-name")
        correspondences.append({**service,
                                "correspondenceId": f"synthetic-correspondence-{len(correspondences) + 1}",
                                "modelId": MODEL_IDS[name], "createdAt": instant(1, len(correspondences)),
                                "source": source,
                                "evidenceUrl": "https://example.org/synthetic-preview/model" if source == "profile" else None,
                                "evidenceDate": "2026-09-20" if source == "profile" else None,
                                "canUndo": source != "same-name"})
    profiled_id = MODEL_IDS["gpt-5-codex"]
    profile_run = {"profileRunId": "synthetic-profile-run-completed", "taskId": "synthetic-profile-task-completed",
                   "buddyId": ROUTER_BUDDY_ID, "buddy": ROUTER_BUDDY,
                   "state": "completed", "reason": None, "startedAt": instant(8, 10),
                   "finishedAt": instant(8, 12), "correctionRounds": 0,
                   "toolSummary": [{"toolName": "web_search", "calls": 2, "failed": 0, "unknown": 1},
                                   {"toolName": "web_fetch", "calls": 2, "failed": 2, "unknown": 0},
                                   {"toolName": None, "calls": 1, "failed": 0, "unknown": 1}],
                   "usage": {"attempts": [{"attemptId": "synthetic-profile-attempt-completed",
                                           "elapsedMs": 120000, "toolCalls": 5,
                                           "tokenUsage": {"inputTokens": 4200, "cachedInputTokens": 900,
                                                          "outputTokens": 650, "source": "synthetic-preview",
                                                          "scope": "attempt", "inputBasis": "includes-cached"}}]}}
    failed_run = {"profileRunId": "synthetic-profile-run-failed", "taskId": "synthetic-profile-task-failed",
                  "buddyId": ROUTER_BUDDY_ID, "buddy": ROUTER_BUDDY,
                  "state": "failed", "reason": {"code": "profile-answer-invalid",
                                                  "params": {"errors": ["answer.claims[0].sourceUrl: required"]}},
                  "startedAt": instant(8, 20), "finishedAt": instant(8, 21),
                  "correctionRounds": 1,
                  "toolSummary": [{"toolName": "web_search", "calls": 6, "failed": 0, "unknown": 0},
                                  {"toolName": "web_fetch", "calls": 8, "failed": 8, "unknown": 0}],
                  "usage": {"attempts": [{"attemptId": "synthetic-profile-attempt-failed",
                                          "elapsedMs": 60000, "toolCalls": 14,
                                          "tokenUsage": {"inputTokens": 12480, "cachedInputTokens": 2048, "outputTokens": 1620, "source": "synthetic-preview", "scope": "attempt"}},
                                         {"attemptId": "synthetic-profile-attempt-failed-2", "elapsedMs": 60000, "toolCalls": 0,
                                          "tokenUsage": {"inputTokens": 9200, "cachedInputTokens": 4096, "outputTokens": 840, "source": "synthetic-preview", "scope": "attempt"}}]}}
    models = []
    for name, model_id in sorted(MODEL_IDS.items()):
        profile = None
        latest_run = None
        if model_id == profiled_id:
            profile = {"positioning": "Synthetic preview: strong at coding and repository work.",
                       "builtAt": instant(8, 12), "profileRunId": profile_run["profileRunId"],
                       "claims": [{"polarity": "strength", "claim": "Handles multi-file code changes.",
                                   "sourceUrl": "https://example.org/synthetic-preview/coding",
                                   "sourceDate": "2026-09-20", "sourceKind": "vendor"},
                                  {"polarity": "weakness", "claim": "Long tasks can consume more tokens.",
                                   "sourceUrl": "https://example.org/synthetic-preview/usage",
                                   "sourceDate": "2026-09-21", "sourceKind": "third-party"}]}
            latest_run = profile_run
        elif name == "glm-5":
            latest_run = failed_run
        elif name == "gpt-5-mini":
            latest_run = {**profile_run, "profileRunId": "synthetic-profile-running", "taskId": "synthetic-profile-task-running",
                          "state": "running", "startedAt": instant(8, 19), "finishedAt": None,
                          "usage": {"attempts": []}, "toolSummary": None}
        models.append({"modelId": model_id, "displayName": name, "names": names[name],
                       "profile": profile, "latestProfileRun": latest_run})
    return {"models": models, "modelCorrespondences": correspondences}


def policy_views(state: PreviewState | None = None) -> dict:
    """Synthetic buddy preferences and model identities."""
    if state is not None and state.policy_db is not None:
        from hey_my_buddy.blackboard.evaluation import user_policy

        seeded = {row["modelId"]: row for row in model_views()["models"]}
        views = user_policy.policy_view(state.policy_db, [row["buddyId"] for row in buddy_views(state)])
        # Preserve the authored profile and session examples on the seeded model IDs.
        for model in views["models"]:
            original = seeded.get(model["modelId"])
            if original:
                model["profile"] = original["profile"]
                model["latestProfileRun"] = original["latestProfileRun"]
        return views
    def buddy_id(cfg: dict) -> str:
        return f"{cfg['harness']}:{cfg['provider']}:{cfg['model']}:{cfg['effort']}"

    preferences = [{"buddyId": buddy_id(CFG_FLASH), "mode": "prefer", "note": "synthetic preview choice"},
                   {"buddyId": buddy_id(CFG_CLAUDE), "mode": "exclude", "note": "synthetic preview exclusion"},
                   {"buddyId": buddy_id(CFG_CODEX), "mode": "pin", "note": None}]
    return {
        "preferences": sorted(preferences, key=lambda entry: entry["buddyId"]),
        **model_views(),
    }


def concurrency_and_cooling_views(state: PreviewState | None = None) -> dict:
    from hey_my_buddy.blackboard.evaluation.user_policy import (
        concurrency_group_views,
        cooling_group_views,
        standalone_cooling_views,
    )

    def project(connection):
        active = {}
        for row in connection.execute(
            "SELECT concurrency_group_id,COUNT(*) FROM model_services"
            " WHERE model IN ('gpt-5-codex','claude-opus-5-5') GROUP BY concurrency_group_id"
        ):
            active[row[0]] = row[1]
        return {
            "concurrencyGroups": concurrency_group_views(connection, active),
            "coolingGroups": cooling_group_views(connection),
            "standaloneCooling": standalone_cooling_views(connection),
        }

    if state is not None and state.policy_db is not None:
        return project(state.policy_db)
    with closing(fixture_evaluation_db(preview_domains())) as connection:
        return project(connection)


def harness_account(harness: str, status: str, *, account_type: str | None = None,
                    reason: dict | None = None) -> dict:
    """The native login facts displayed by the console."""
    return {"harness": harness, "status": status, "accountType": account_type, "checkedAt": instant(9, 55),
            "reason": reason}


def harness_rows(state: PreviewState | None = None, node_id: str = EXECUTION_NODE_ID) -> list[dict]:
    """Four synthetic harnesses with active, expired, and cleared provider rows."""
    rows = [
        {"harness": "dsh", "status": "ready", "revision": 3, "manualPath": None,
         "permissions": {"none": "enforced", "read": "convention", "write": "convention", "full": "convention"},
         "executable": "/synthetic-preview/harnesses/dsh/dsh", "version": "synthetic-preview-1.0",
         "permissionsVerifiedVersion": "0.2.2-rc.1",
         "account": harness_account("dsh", "ready", account_type="apiKey"),
         "billingByProvider": {"deepseek-official": {"kind": "metered", "source": "synthetic-preview",
                                                     "observedAt": OBSERVED_AT},
                               "deepseek-partner": {"kind": "metered", "source": "synthetic-preview",
                                                    "observedAt": OBSERVED_AT}},
         "source": "synthetic-preview", "checkedAt": instant(9, 55),
         "providers": [{"provider": "deepseek-official", "coolingUntil": COOLING_UNTIL,
                        "consecutiveRejections": 2},
                       {"provider": "deepseek-partner", "coolingUntil": None,
                        "consecutiveRejections": 1}]},
        {"harness": "zcode", "status": "ready", "revision": 1, "manualPath": None,
         "executable": "/synthetic-preview/harnesses/zcode/zcode", "version": "synthetic-preview-0.4",
         "permissionsVerifiedVersion": None,
         "account": harness_account("zcode", "ready"),
         "source": "synthetic-preview", "checkedAt": instant(9, 55),
         "providers": [{"provider": "zai", "coolingUntil": "2020-01-01T00:00:00.000Z",
                        "consecutiveRejections": 1}]},
        {"harness": "codex", "status": "ready", "revision": 1, "manualPath": None,
         'executable': '/synthetic-preview/codex', 'version': '0.159.0',
         'permissionsVerifiedVersion': None,
         "account": harness_account("codex", "ready", account_type="chatgpt"),
         'billingByProvider': {'openai': {'kind': 'subscription', 'source': 'synthetic-preview', 'observedAt': OBSERVED_AT}},
         'permissions': {'none': 'enforced', 'read': 'enforced', 'write': 'enforced', 'full': 'enforced'},
         "source": "synthetic-preview", "checkedAt": instant(9, 55), "providers": []},
        {"harness": "claude", "status": "login-required", "revision": 1, "manualPath": None,
         "executable": "/synthetic-preview/harnesses/claude/claude", "version": "synthetic-preview-2.1",
         "permissionsVerifiedVersion": None,
         "account": harness_account("claude", "logged-out", reason=reason("account.login-required")),
         "source": "synthetic-preview", "checkedAt": instant(9, 55),
         "reason": reason("harness.login-required", operation="execution"), "providers": []},
    ]
    if node_id != EXECUTION_NODE_ID:
        rows = [{"harness": "codex", "status": "ready", "revision": 1, "permissionsVerifiedVersion": None,
                 "version": "0.159.0", "source": "synthetic-preview", "providers": []}]
    for row in rows:
        row["nodeId"] = node_id
    if state is not None:
        if state.policy_db is not None:
            from hey_my_buddy.blackboard.routing.cooling import providers
            for row in rows:
                row["providers"] = providers(state.policy_db, row["harness"], node_id=node_id)
        for row in rows:
            key = (node_id, row["harness"])
            if key in state.harness_paths:
                row["manualPath"] = state.harness_paths[key]
                if row["manualPath"]:
                    row["executable"] = row["manualPath"]
    return rows


def pending_root_count(state: PreviewState | None = None) -> int:
    """The slim snapshot's board-wide awaiting-Host root count.

    Mirrors ``macro_tasks.pending_root_count`` over the synthetic runs: one
    distinct lineage root per Host wait, including stopped root outcomes,
    deduplicated by ``rootRunId`` exactly like the service computes it.
    """
    roots = {entry["lineage"]["rootRunId"] for entry in FIXTURES["runs"].values()
             if entry["kind"] == "micro-task" and entry["category"] == "host"
             and (state is None or entry["runId"] not in state.removed_runs)}
    return len(roots)


def runtime_version_report() -> dict:
    """The version facts the settings page reads once: one synthetic installed runtime, in use."""
    facts = {"softwareVersion": "0.0.0", "contractVersion": "0.0.0", "schemaVersion": 0,
             "sourceCommit": "0" * 40, "installedAt": "2026-09-26T00:00:00Z"}
    return {"running": {"mode": "runtime", **facts}, "installed": dict(facts)}


PREVIEW_ROUTER_IDS = ("dsh:deepseek-official:deepseek-flash:max", "codex:openai:gpt-5-mini:high",
                      "claude:anthropic:claude-opus-5-5:high")


def preview_configuration(state: PreviewState | None = None) -> dict:
    if state is not None and state.policy_db is not None:
        from hey_my_buddy.blackboard.routing.router import configuration

        return {**configuration(state.policy_db), "profileUnavailableReason": PROFILE_UNAVAILABLE_REASON}
    return {"routerBuddyIds": list(PREVIEW_ROUTER_IDS), "routerRetryIntervalSeconds": 600,
            "explorationEvery": 5, "defaultRoutingMode": "fast", "modelResponseWaitSeconds": 60,
            "maintenanceBuddyId": PREVIEW_ROUTER_IDS[0], "maintenanceIntervalSeconds": 3600,
            "profileBuddyId": "dsh:deepseek-partner:deepseek-flash:max",
            "profileUnavailableReason": PROFILE_UNAVAILABLE_REASON}


def router_records(buddies: list[dict], ordered: list[str]) -> list[dict]:
    """Synthetic Router observations, in the published order."""
    first, waiting, _unavailable = PREVIEW_ROUTER_IDS
    facts = {
        first: {"answeredCount": 3, "noAnswerCount": 1, "lastAnsweredAt": instant(6, 5),
                "lastNoAnswerAt": instant(4, 12),
                "lastError": {"code": "router-out-of-bounds", "at": instant(4, 12), "phase": "answer"}},
        waiting: {"inSkipWindow": True, "skipUntil": instant(8, 46), "retryAt": instant(8, 46),
                  "answeredCount": 1, "noAnswerCount": 2, "consecutiveNoAnswers": 2,
                  "lastAnsweredAt": instant(3, 2), "lastNoAnswerAt": instant(8, 36),
                  "lastError": {"code": "router-no-answer", "at": instant(8, 36), "phase": "start"}},
    }
    by_id = {buddy["buddyId"]: buddy for buddy in buddies}
    rows = []
    for index, buddy_id in enumerate(ordered):
        buddy = by_id[buddy_id]
        eligible = buddy["available"] and buddy["enabled"]
        rows.append({"buddyId": buddy_id, "index": index,
                     "identity": {key: buddy[key] for key in (*SERVICE_FIELDS, "nodeAlias", "effort")},
                     "eligible": eligible, "code": (None if eligible else
                                                    "harness-unavailable" if not buddy["available"] else "buddy-disabled"),
                     "inSkipWindow": False, "skipUntil": None, "retryAt": None,
                     "retryInProgress": False, "answeredCount": 0, "noAnswerCount": 0, "consecutiveNoAnswers": 0,
                     "lastAnsweredAt": None, "lastNoAnswerAt": None, "lastError": None, **facts.get(buddy_id, {})})
    return rows


def fixture_evaluation_db(domains: list[dict], *, multinode=False, mesh_topology=False) -> sqlite3.Connection:
    """Load invented catalogue, policy and evaluation facts into a private in-memory database."""
    from hey_my_buddy.blackboard.store.db import SCHEMA
    from hey_my_buddy.blackboard.routing.statistics import _add_sample
    from hey_my_buddy.blackboard.routing import router

    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.executescript(SCHEMA)
        node_id = EXECUTION_NODE_ID
        nodes = preview_nodes(multinode, mesh_topology)
        connection.executemany(
            "INSERT INTO execution_nodes(node_id,node_name,alias,is_local,platform,arch,trust_state,relay_route,"
            " created_at,updated_at,account_scope,peer_board_id,bridge_id)"
            " VALUES(:nodeId,:nodeName,:userAlias,:isLocal,:platform,:arch,:trustState,:relayRoute,"
            " :createdAt,:updatedAt,:accountScope,:peerBoardId,:bridgeId)", nodes)
        facts = model_views()
        connection.executemany("INSERT INTO models(model_id,display_name) VALUES(?,?)",
                               [(row["modelId"], row["displayName"]) for row in facts["models"]])
        # A retired identity with no current service retains high-effort evidence.
        # The current correspondence below stays newer.
        previous_model_id = "synthetic-previous-codex"
        connection.execute("INSERT INTO models(model_id,display_name) VALUES(?,?)",
                           (previous_model_id, "Earlier Codex"))
        connection.execute("INSERT INTO model_correspondences VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (node_id, "synthetic-earlier-codex", "codex", "openai", "gpt-5-codex",
                            previous_model_id, instant(0, 0), "user", None, None))
        # A user or profile correspondence was written over the same-name reading.
        connection.executemany(
            "INSERT INTO model_correspondences VALUES(?,?,?,?,?,?,?,'same-name',NULL,NULL)",
            [(node_id, f'{row["correspondenceId"]}-initial', row["harness"], row["provider"],
              row["model"], row["modelId"], instant(0, 0))
             for row in facts["modelCorrespondences"] if row["canUndo"]])
        connection.executemany(
            "INSERT INTO model_correspondences VALUES(?,?,?,?,?,?,?,?,?,?)",
            [(node_id, row["correspondenceId"], row["harness"], row["provider"], row["model"], row["modelId"],
              row["createdAt"], row["source"], row["evidenceUrl"], row["evidenceDate"])
             for row in facts["modelCorrespondences"]])
        if multinode:
            connection.execute(
                "INSERT INTO model_correspondences VALUES(?,?,?,?,?,?,?,'same-name',NULL,NULL)",
                (REMOTE_NODE_ID, "synthetic-windows-codex", "codex", "openai", "gpt-5-codex",
                 MODEL_IDS["gpt-5-codex"], instant(0, 0)))
        buddies = buddy_views()
        if multinode:
            buddies.extend(remote_buddies(buddies, REMOTE_NODE, {}))
        services = {tuple(row[key] for key in SERVICE_FIELDS) for row in buddies}
        deepseek_cooling_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "synthetic-preview:cooling:deepseek-official"))
        connection.execute(
            "INSERT INTO cooling_groups(group_id,name,consecutive_rejections,cooling_until,last_rejected_at,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (deepseek_cooling_id, "DeepSeek Official Pool", 2, COOLING_UNTIL, OBSERVED_AT, instant(0, 0), instant(0, 0)),
        )
        for node, harness, provider, model in sorted(services):
            default_key = json.dumps((harness, provider, model), separators=(",", ":"))
            name = " / ".join((harness, provider, model))
            if (harness, model) == ("codex", "gpt-5-codex"):
                name = "Codex subscription"
            elif (harness, model) == ("dsh", "deepseek-flash"):
                name = "DeepSeek Flash" if provider == "deepseek-official" else name
            group_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"synthetic-preview:{default_key}"))
            connection.execute(
                "INSERT INTO concurrency_groups(group_id,name,default_key,concurrency_limit,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?) ON CONFLICT(group_id) DO NOTHING",
                (group_id, name, default_key, 1 if model == "deepseek-v4-pro" else None,
                 instant(0, 0), instant(0, 0)),
            )
            cooling_group_id = deepseek_cooling_id if (harness, provider) == ("dsh", "deepseek-official") else None
            connection.execute(
                "INSERT INTO model_services(node_id,harness,provider,model,concurrency_group_id,cooling_group_id) VALUES(?,?,?,?,?,?)",
                (node, harness, provider, model, group_id, cooling_group_id),
            )
            if cooling_group_id is None and (harness == "zcode" or provider == "deepseek-partner"):
                connection.execute(
                    "INSERT INTO model_service_cooling(node_id,harness,provider,model,consecutive_rejections,cooling_until,last_rejected_at,updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (node, harness, provider, model, 1,
                     "2020-01-01T00:00:00.000Z" if harness == "zcode" else None,
                     OBSERVED_AT, instant(0, 0)),
                )
        connection.executemany(
            "INSERT INTO buddies(node_id,buddy_id,harness,provider,model,effort,enabled)"
            " VALUES(:nodeId,:buddyId,:harness,:provider,:model,:effort,:enabled)", buddies)
        connection.executemany(
            "INSERT INTO harness_health(node_id,harness,status,record_json) VALUES(?,?,?,?)",
            [(node_id, row["harness"], row["status"], json.dumps({"reason": row.get("reason")}))
             for row in harness_rows()])
        connection.executemany(
            "INSERT INTO evaluation_preferences(buddy_id,mode,note) VALUES(:buddyId,:mode,:note)",
            policy_views()["preferences"])
        configuration = preview_configuration()
        del configuration["profileUnavailableReason"]
        router.initialize_configuration(connection)
        router._write_settings(connection, configuration)
        now = instant(8, 0)
        project = PROJECTS["alpha"]
        connection.execute("INSERT INTO projects VALUES(?,?,?)", (project["id"], "git", project["path"]))
        connection.execute(
            "INSERT INTO macro_tasks(macro_task_id,title,project_id,project_kind,project_cwd,created_at,activity_at)"
            " VALUES(?,?,?,'git',?,?,?)", (MACRO_A, "合成预览", project["id"], project["path"], now, now))
        for task_id in ("preview-run-a1", "preview-run-maintenance-1"):
            connection.execute(
                "INSERT INTO tasks(task_id,request_id,spec_json,input_fingerprint,fingerprint_version,"
                "adapter,cwd,state,revision,created_at,updated_at) VALUES(?,?,?,'synthetic',1,'command',?,'completed',1,?,?)",
                (task_id, task_id, json.dumps({"expectedSeconds": 60}), project["path"], now, now))
        connection.execute(
            "INSERT INTO workflow_runs(target_node_id,run_id,macro_task_id,project_kind,checkout,title,execution_workspace_json,"
            "state,created_at,updated_at) VALUES(?,'preview-run-a1',?,'git','none','合成预览任务 A1','{}','accepted',?,?)",
            (node_id, MACRO_A, now, now))
        maintenance_id = "preview-maintenance-1"
        connection.execute(
            "INSERT INTO maintenance_runs VALUES(?,'manual',?,'preview-run-maintenance-1','completed',NULL,NULL,?,?)",
            (maintenance_id, ROUTER_BUDDY_ID, now, now))
        connection.executemany("INSERT INTO domain_nodes VALUES(?,?,?,?,?,?)",
                               [(row["nodeId"], row["name"], row["definition"], row["parentId"],
                                 row["mergedIntoId"], maintenance_id) for row in domains])
        flash = ("dsh", MODEL_IDS["deepseek-flash"], "max")
        codex = ("codex", MODEL_IDS["gpt-5-codex"], "high")
        for kind, text in ((flash, "合成样例：界面改造有过一次返工，路由验证一次通过。"),
                           (codex, "合成样例：只有样式与排版这个节点有样本。")):
            connection.execute("INSERT INTO kind_summaries VALUES(?,?,?,?,?)", (*kind, text, maintenance_id))
        connection.execute("INSERT INTO kind_summary_evidence VALUES(?,?,?,'preview-run-a1',1)", flash)
        # Three UI changes, one routing verification and one deep-node debug.
        for kind, cell, outcomes in (
            (flash, ("preview-domain-ui", "change"), ((True, True, 0), (True, False, 1), (False, False, 0))),
            (flash, ("preview-domain-routing", "verify"), ((True, True, 0),)),
            (codex, ("preview-domain-tokens", "debug"), ((True, True, 0),)),
        ):
            for success, first_pass, rework in outcomes:
                sample = {"success": success, "first_pass": first_pass, "rework": rework,
                          "durations": [540], "usage": (2400, 600, 360)}
                _add_sample(connection, kind, sample, None)
                _add_sample(connection, kind, sample, cell)
        previous_kind = ("codex", previous_model_id, "high")
        previous_sample = {"success": True, "first_pass": True, "rework": 0,
                           "durations": [720], "usage": (3000, 400, 500)}
        _add_sample(connection, previous_kind, previous_sample, None)
        _add_sample(connection, previous_kind, previous_sample, ("preview-domain-ui", "change"))
        connection.execute("INSERT INTO buddy_infrastructure_failures"
                           " (node_id,buddy_id,harness,provider,model,effort,count,last_at)"
                           " VALUES(?,'dsh:deepseek-official:deepseek-flash:max','dsh','deepseek-official',"
                           "'deepseek-flash','max',1,?)", (node_id, instant(8, 36)))
        connection.commit()
        return connection
    except BaseException:
        connection.close()
        raise


def kind_evaluation_views(domains: list[dict], state: PreviewState | None = None) -> list[dict]:
    from hey_my_buddy.console.reads import _kind_evaluations

    if state is not None and state.policy_db is not None:
        return _kind_evaluations(state.policy_db)
    with closing(fixture_evaluation_db(domains)) as connection:
        return _kind_evaluations(connection)


def large_domain_tree() -> list[dict]:
    """A dense invented tree: 41 roots, 81 nodes and one third-level group.

    Only the shape and root totals model a large board. The names and IDs are
    neutral invented labels; this function never reads a real board.
    """
    totals = (139, 103, 89, 75, 74, 67, 51, 44, 41, 37, 28, 24, 20, 18,
              17, 17, 16, 15, 15, 14, 14, 13, 12, 12, 10, 10, 8, 8, 7, 6,
              5, 5, 3, 3, 3, 3, 2, 1, 1, 1, 1)
    branches = (6, 3, 3, 3, 3, 3, 2, 2, 2, 2, 2, 2, 1, 1)
    nodes = []

    def add(node_id: str, name: str, parent: str | None, count: int) -> None:
        nodes.append({"nodeId": node_id, "name": name,
                      "definition": "Invented domain for the synthetic outline preview.",
                      "parentId": parent, "mergedIntoId": None, "directCount": count})

    for index, total in enumerate(totals):
        node_id = f"preview-outline-{index + 1:02}"
        children = branches[index] if index < len(branches) else 0
        share = total // (children + 2)
        add(node_id, f"Luma {index + 1:02}", None, total - children * share)
        for child in range(children):
            child_id = f"{node_id}-{child + 1}"
            grandchildren = 5 if index == 0 and child == 0 else 0
            add(child_id, f"Neri {index + 1:02}.{child + 1}", node_id, share - grandchildren)
            for grandchild in range(grandchildren):
                add(f"{child_id}-{grandchild + 1}", f"Sela {grandchild + 1}", child_id, 1)
    return nodes

def preview_domains() -> list[dict]:
    return [
        {"nodeId": "preview-domain-ui", "name": "界面工程", "definition": "构建和调整用户界面。",
         "parentId": None, "mergedIntoId": None, "directCount": 3},
        {"nodeId": "preview-domain-routing", "name": "路由判断", "definition": "核对选择依据和路由结果。",
         "parentId": "preview-domain-ui", "mergedIntoId": None, "directCount": 1},
        {"nodeId": "preview-domain-console", "name": "控制台", "definition": "读取并呈现黑板事实。",
         "parentId": "preview-domain-ui", "mergedIntoId": None, "directCount": 2},
        {"nodeId": "preview-domain-tokens", "name": "样式与排版", "definition": "控制台的颜色、间距与字号。",
         "parentId": "preview-domain-console", "mergedIntoId": None, "directCount": 1},
        {"nodeId": "preview-domain-docs", "name": "文档与技能", "definition": "说明、决定与共享技能。",
         "parentId": None, "mergedIntoId": None, "directCount": 2},
        {"nodeId": "preview-domain-skill", "name": "共享技能", "definition": "交给 agent 的使用说明。",
         "parentId": "preview-domain-docs", "mergedIntoId": None, "directCount": 1},
        {"nodeId": "preview-domain-science", "name": "科研计算", "definition": "数值计算与可重复的实验。", "parentId": None, "mergedIntoId": None, "directCount": 7},
        {"nodeId": "preview-domain-mesh", "name": "网格生成", "definition": "计算网格与网格质量。", "parentId": "preview-domain-science", "mergedIntoId": None, "directCount": 4},
        {"nodeId": "preview-domain-statistics", "name": "统计分析", "definition": "统计模型与假设检验。", "parentId": None, "mergedIntoId": None, "directCount": 2},
        {"nodeId": "preview-domain-old-ui", "name": "前端界面", "definition": "此前的界面分类。", "parentId": None, "mergedIntoId": "preview-domain-console", "directCount": 3},
        {"nodeId": "preview-domain-old-console", "name": "旧控制台界面", "definition": "曾使用的界面分类。", "parentId": None, "mergedIntoId": "preview-domain-old-ui", "directCount": 2},
    ]


def console_snapshot(scenario: str, assets_ready: bool, state: PreviewState | None = None) -> dict:
    if scenario == "nodes" and state is None:
        state = PreviewState(multinode=True)
        with closing(preview_policy_db(state)):
            return console_snapshot(scenario, assets_ready, state)
    if state is not None and state.multinode:
        preview_policy_db(state)
    nodes = execution_nodes(state)
    harnesses = harness_rows(state)
    domains = preview_domains()
    evaluations = kind_evaluation_views(domains, state)
    if scenario == "domains":
        domains = large_domain_tree()
    buddies = buddy_views(state)
    configuration = preview_configuration(state)
    routers = router_records(buddies, configuration["routerBuddyIds"])
    current_router = next((row["buddyId"] for row in routers if row["eligible"] and not row["inSkipWindow"]), None)
    return {
        "executionNodes": nodes,
        "bridges": bridge_views(state),
        "harnessesByNode": {node["nodeId"]: harnesses if node["isLocal"] else harness_rows(state, node["nodeId"])
                            for node in nodes if node["trustState"] == "active"},
        "csrfToken": SYNTHETIC_CSRF,
        "runtimeIdentity": "synthetic-preview-runtime",
        "eventCursor": state.cursor if state is not None else FIXTURES["head"],
        "consoleAccess": {"requireLogin": False, "revision": 0, "sessions": []},
        "reminderSettings": {"silenceSeconds": 900, "revision": 1, "updatedAt": instant(0, 0)},
        "consoleSession": {"id": SYNTHETIC_SESSION_ID},
        "configuration": configuration,
        "buddies": buddies,
        **concurrency_and_cooling_views(state),
        "harnesses": harnesses,
        "unavailableBuddyCount": sum(1 for buddy in buddies if not buddy["available"]),
        **policy_views(state), "decisions": [],
        "maintenance": {"pendingCount": 3, "runs": [{
            "maintenanceRunId": "preview-maintenance-1", "triggerType": "manual",
            "buddy": buddy_view(CFG_FLASH, state),
            "buddyId": "dsh:deepseek-official:deepseek-flash:max",
            "taskId": "preview-run-maintenance-1", "state": "completed", "reason": None,
            "startedAt": instant(6, 30), "finishedAt": instant(6, 32),
            "usage": {"attempts": [{"attemptId": "preview-maintenance-attempt-1",
                                    "elapsedMs": 120000, "toolCalls": 0,
                                    "tokenUsage": {"inputTokens": 5200,
                                                   "cachedInputTokens": 1200,
                                                   "outputTokens": 800,
                                                   "source": "synthetic-preview", "scope": "attempt",
                                                   "inputBasis": "includes-cached"}}]},
        }, {
            "maintenanceRunId": "preview-maintenance-0", "triggerType": "interval",
            "buddy": buddy_view(CFG_FLASH, state),
            "buddyId": "dsh:deepseek-official:deepseek-flash:max", "taskId": "preview-run-maintenance-0",
            "state": "failed", "reason": reason("maintenance-answer-invalid", errors=["summary-citation-outside-batch"]),
            "startedAt": instant(5, 30), "finishedAt": instant(5, 32),
            "usage": {"attempts": [{"attemptId": "preview-maintenance-attempt-0", "elapsedMs": 120000,
                                    "toolCalls": 0, "tokenUsage": None}]},
        }]},
        "domainNodes": domains,
        "kindEvaluations": evaluations,
        "routingHealth": {"windowSize": 20, "sampleCount": 6, "failureCount": 1,
                          "consecutiveFailures": 0, "abstentionCount": 1, "cancelledCount": 1,
                          "notRespondingCount": 0, "boundsRejectedCount": 1, "inputChangedCount": 0,
                          "lastSuccessAt": instant(6, 5), "lastSuccessDecisionId": ROUTING_A1["decisionId"],
                          "available": True, "reason": None, "currentRouterBuddyId": current_router,
                          "routers": routers,
                          "recentFailures": [{"decisionId": ROUTING_A2["decisionId"], "runId": "preview-run-a2", "macroTaskId": MACRO_A,
                                              "title": "合成预览任务 A2",
                                              "at": instant(8, 36), "code": "router-out-of-bounds"}]},
        "tasks": {"pendingCount": pending_root_count(state)},
        "capabilities": {"selection": True,
                         "decisionAdapter": True, "decisionAdapterReason": None,
                         "modelCatalogDiscovery": False, "taskControl": False,
                         "consoleAssets": assets_ready, "previewSynthetic": True},
    }


def decision_view(router: dict, state: PreviewState | None = None) -> dict:
    """One compact decision record from this exact internal router row."""
    routing = routing_view(router["routing"], state)
    return {"decisionId": router["decisionId"], "requestId": router["requestId"],
            "status": routing["status"], "task": router["task"], "runId": router["runId"],
            "buddyId": None, "selectedBuddy": routing["selectedBuddy"],
            "decisionModel": {"requested": ROUTER_BUDDY, "resolved": None},
            "reason": routing["reason"], "note": routing["note"], "evidence": [],
            "constraints": routing["constraints"], "requiredCapabilities": [], "routingBasis": routing.get("routingBasis"),
            "routerCalled": True,
            **{key: routing[key] for key in ("domainNodeId", "domainNodeName", "taskType") if key in routing},
            **{key: routing[key] for key in ROUTING_FACT_KEYS},
            "policyCheck": routing["policyCheck"], "usage": routing["usage"],
            "nativeIdentity": None, "stopEvidence": decision_result(routing)["stopEvidence"],
            "inputVerification": None, "routerTrials": [],
            "createdAt": router["createdAt"], "updatedAt": router["updatedAt"]}


def selection_get(params: dict, state: PreviewState | None = None) -> dict:
    unknown = sorted(set(params) - {"decisionId", "includeAudit"})
    if unknown:
        raise PreviewError("INVALID_ARGUMENT", f"Unknown parameter: {unknown[0]}")
    decision_id = params.get("decisionId")
    if not isinstance(decision_id, str) or not decision_id:
        raise PreviewError("INVALID_ARGUMENT", "decisionId is required")
    if decision_id == ROUTING_A4["decisionId"]:
        return {"decision": {**ROUTING_A4, "runId": "preview-run-a4", "task": None,
                             "routerCalled": False, "output": None, "input": None,
                             "createdAt": instant(9, 43), "updatedAt": instant(9, 44)}}
    router = next((item for item in FIXTURES["runs"].values()
                   if item["kind"] == "decision" and item.get("decisionId") == decision_id
                   and (state is None or item["runId"] not in state.removed_runs)), None)
    if router is None:
        raise PreviewError("NOT_FOUND", "Unknown decisionId")
    view = decision_view(router, state)
    if params.get("includeAudit"):
        routing = router["routing"]
        view.update({"attemptId": None, "generation": 1,
                                          "requested": {"constraints": routing["constraints"]}, "input": None,
                     "inputSha256": None, "output": decision_result(routing),
                     "requestedBuddy": ROUTER_BUDDY, "resolvedBuddy": None})
    return {"decision": view}


def audit_view(entry: dict, state: PreviewState | None = None) -> dict:
    """What only the audit read carries: each turn's full result, the Host's continuation inputs, every request."""
    return {
        "cancellations": [entry["cancellation"]] if entry["cancellation"] else [],
        "cancellationsTruncated": False,
        "turns": [{**turn_view(entry, item, state), "summary": turn_summary(item),
                   "needed": (entry["activeRequest"]["summary"] if entry["activeRequest"] and item.get("disposition") == "attention" else None)}
                  for item in entry["attempts"]],
        "requests": [{**record, "turnId": None, "attemptId": None,
                      "resolution": PREVIEW_RESOLUTIONS.get(record["requestId"]), "payload": {}}
                     for record in request_records(entry)],
        "continuations": entry["continuations"],
        "reservations": [], "suggestions": [],
        "microTaskFingerprint": digest(f"{entry['runId']}-micro-task"),
    }


def message_list(params: dict, state: PreviewState | None = None) -> dict:
    """The inquiries of one run, newest first, as ``message_list`` returns them."""
    unknown = sorted(set(params) - {"runId", "state", "limit"})
    if unknown:
        raise PreviewError("INVALID_ARGUMENT", f"Unknown parameter: {unknown[0]}")
    run_id = params.get("runId")
    limit = params.get("limit", 50)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
        raise PreviewError("INVALID_ARGUMENT", "limit must be an integer from 1 to 200")
    if not isinstance(run_id, str):
        raise PreviewError("NOT_FOUND", "Unknown runId or requestId")
    entry = fixture_run(run_id, state)
    messages = sorted(entry["messages"], key=lambda item: item["createdAt"], reverse=True)
    return {"messages": messages[:limit], "cursor": state.cursor if state is not None else FIXTURES["head"]}


def workflow_get(params: dict, state: PreviewState | None = None) -> dict:
    unknown = sorted(set(params) - {"runId", "includeAudit", "routingHistory"})
    if unknown:
        raise PreviewError("INVALID_ARGUMENT", f"Unknown parameter: {unknown[0]}")
    run_id = params.get("runId")
    if not isinstance(run_id, str) or not run_id:
        raise PreviewError("INVALID_ARGUMENT", "runId is required")
    if "includeAudit" in params and not isinstance(params["includeAudit"], bool):
        raise PreviewError("INVALID_ARGUMENT", "includeAudit must be a boolean")
    entry = fixture_run(run_id, state)
    if entry["kind"] == "decision":
        view = {"runId": run_id, "task": task_view(entry, state)}
        if params.get("routingHistory") is not None:
            view["routingHistory"] = {"entries": [], "nextCursor": None, "total": 0}
        return view
    view = workflow_view(projected_run(entry, state), state)
    if params.get("includeAudit"):
        view["audit"] = audit_view(entry, state)
    history = params.get("routingHistory")
    if history is not None:
        if not isinstance(history, dict):
            raise PreviewError("INVALID_ARGUMENT", "routingHistory must be an object")
        records = sorted((router for router in FIXTURES["runs"].values()
                          if router["kind"] == "decision" and router["parentRunId"] == run_id),
                         key=lambda router: (router["createdAt"], router["decisionId"]), reverse=True)
        entries = []
        for router in records:
            routing = routing_view(router["routing"], state)
            entries.append({"status": routing["status"], "decisionId": routing["decisionId"],
                     "taskId": routing["taskId"],
                     "selectedBuddy": routing["selectedBuddy"], "reason": routing["reason"], "note": routing["note"],
                     "createdAt": router["createdAt"],
                     **{key: routing[key] for key in ROUTING_FACT_KEYS},
                     **{key: routing[key] for key in ("domainNodeId", "domainNodeName", "taskType") if key in routing},
                     "source": "model-selection",
                     "current": routing["decisionId"] == entry["routing"]["decisionId"]})
        if entry["routing"] and entry["routing"]["source"] == "no-candidate":
            entries.append({**routing_view(entry["routing"], state), "createdAt": entry["createdAt"], "current": True})
        view["routingHistory"] = {"entries": entries, "nextCursor": None, "total": len(entries)}
    return view


def work_control_reply(operation: str, params: dict, state: PreviewState | None) -> dict:
    """Project control effects over invented records without executing work."""
    unknown = sorted(set(params) - {"macroTaskId", "commandId", "note"})
    if unknown:
        raise PreviewError("INVALID_ARGUMENT", f"Unknown parameter: {unknown[0]}")
    group, command_id, note = params.get("macroTaskId"), params.get("commandId"), params.get("note")
    if not isinstance(group, str) or not MACRO_TASK_ID.fullmatch(group):
        raise PreviewError("INVALID_ARGUMENT", "macroTaskId must be a macro task or run:<rootRunId> identifier")
    if not isinstance(command_id, str) or not command_id.strip() or len(command_id) > 128:
        raise PreviewError("INVALID_ARGUMENT", "commandId must be a nonempty string of at most 128 characters")
    if note is not None and (not isinstance(note, str) or len(note.encode("utf-8")) > 10000):
        raise PreviewError("INVALID_ARGUMENT", "note must be text of at most 10000 UTF-8 bytes")
    if state is None:
        raise PreviewError("INVALID_ARGUMENT", "a server instance is required")
    request = {"macroTaskId": group, "note": note}
    previous = state.work_control_receipts.get(command_id)
    if previous is not None:
        if previous[:2] != (operation, request):
            raise PreviewError("CONFLICT", "commandId belongs to a different request")
        return {**previous[2], "duplicate": True}
    if group not in FIXTURES["groups"] or group in state.deleted:
        raise PreviewError("NOT_FOUND", "Unknown macroTaskId")
    if operation == "macro_task_pause":
        state.paused_groups.add(group)
    elif operation == "macro_task_resume":
        state.paused_groups.discard(group)
    else:
        state.paused_groups.discard(group)
        for run_id in FIXTURES["groups"][group]:
            entry = FIXTURES["runs"][run_id]
            if entry["state"] in ("accepted", "cancelled", "delivered"):
                continue
            # Synthetic unknown stop and Host race remain visible in the rows.
            if group == MACRO_B and run_id == "preview-run-b6":
                state.delivered_runs.add(run_id)
                continue
            if group == MACRO_B and run_id == "preview-run-b8":
                continue
            shutdown = shutdown_view(entry)
            if shutdown["selfConfirmed"] and shutdown["descendantsConfirmed"]:
                state.ended_runs.add(run_id)
    reply = {"macroTaskId": group, "duplicate": False}
    state.work_control_receipts[command_id] = (operation, request, reply)
    return reply


def preview_policy_db(state):
    if state.policy_db is None:
        state.policy_db = fixture_evaluation_db(preview_domains(), multinode=state.multinode, mesh_topology=state.mesh_topology)
    return state.policy_db


def preview_group_command(operation, params, state):
    from hey_my_buddy.blackboard.evaluation import user_policy
    from hey_my_buddy.blackboard.routing.cooling import clear_cooling
    from hey_my_buddy.protocol.requests import dump_request, parse_request

    params = dump_request(parse_request(operation, params, audience="service"))
    key = operation, params.pop("requestId")
    previous = state.quota_receipts.get(key)
    if previous is not None:
        request, reply = previous
        if request != params:
            raise BoardError("CONFLICT", "requestId already belongs to a different group change")
        return {**reply, "duplicate": True}
    connection = preview_policy_db(state)
    with connection:
        if operation == "cooling_clear":
            reply = clear_cooling(connection, params.get("harness"), params.get("provider"),
                                  model=params.get("model"), group_id=params.get("groupId"),
                                  node_id=params.get("nodeId"))
        else:
            reply = getattr(user_policy, operation)(connection, params)
    state.quota_receipts[key] = (params, reply)
    return {**reply, "duplicate": False}


def preview_node_command(operation, params, state):
    from hey_my_buddy.blackboard.evaluation.user_policy import _rename_nodes
    from hey_my_buddy.protocol.requests import dump_request, parse_request

    if operation == "node_pair" and "token" in params:
        params = {key: value for key, value in params.items() if key != "token"} | {"nodeToken": params["token"]}
    params = dump_request(parse_request(operation, params, audience="service"))
    if operation == "node_list":
        return {"nodes": execution_nodes(state), "boardId": PREVIEW_BOARD_ID, "bridges": bridge_views(state)}
    node_id = params["nodeId"]
    connection = preview_policy_db(state)
    previous = next((node for node in execution_nodes(state) if node["nodeId"] == node_id), None)
    if operation != "node_pair" and previous is None:
        raise BoardError("NOT_FOUND", "Unknown execution node")
    if operation != "node_rename" and operation != "node_account_scope" and node_id == EXECUTION_NODE_ID:
        raise BoardError("FORBIDDEN", "This action is for remote execution nodes")
    now = instant(0, state.node_changes % 60)
    if operation == "node_account_scope":
        from hey_my_buddy.blackboard.catalog import catalog_store
        if node_id == EXECUTION_NODE_ID and params["accountScope"] == "separate":
            raise BoardError("INVALID_ARGUMENT", "The local execution node must keep a shared account scope",
                             nodeId=node_id)
        affected = catalog_store.account_scope_affected_members(connection, node_id)
        if params.get("preview", False):
            return {"nodeId": node_id, "accountScope": params["accountScope"],
                    "currentAccountScope": previous["accountScope"], "preview": True,
                    "splitExisting": bool(params.get("splitExisting", False)),
                    "affectedMembers": affected}
        with connection:
            connection.execute("UPDATE execution_nodes SET account_scope=?,updated_at=? WHERE node_id=?",
                               (params["accountScope"], now, node_id))
            split = []
            if params["accountScope"] == "separate" and params.get("splitExisting", False):
                for member in affected:
                    group_id = catalog_store.default_concurrency_group(
                        connection, node_id, member["harness"], member["provider"], member["model"], now)
                    if member["currentLimit"] is not None:
                        connection.execute(
                            "UPDATE concurrency_groups SET concurrency_limit=?,updated_at=? WHERE group_id=?",
                            (member["currentLimit"], now, group_id))
                    connection.execute(
                        "UPDATE model_services SET concurrency_group_id=? WHERE node_id=? AND harness=?"
                        " AND provider=? AND model=?",
                        (group_id, node_id, member["harness"], member["provider"], member["model"]))
                    split.append({key: member[key] for key in ("harness", "provider", "model")}
                                 | {"groupId": group_id})
        state.node_changes += 1
        return {"nodeId": node_id, "accountScope": params["accountScope"],
                "currentAccountScope": previous["accountScope"], "preview": False,
                "splitExisting": bool(params.get("splitExisting", False)),
                "affectedMembers": affected, "splitMembers": split}
    with connection:
        if operation == "node_pair":
            if not state.mesh_bridges:
                raise BoardError("C4_UNAVAILABLE", "Board networking is unconfigured")
            bridge_id = params.get('bridgeId')
            if bridge_id is None:
                if len(state.mesh_bridges) != 1:
                    raise BoardError('INVALID_ARGUMENT', 'bridgeId is required')
                bridge_id = state.mesh_bridges[0]['bridgeId']
            name = schemas.normalize_node_alias(params["nodeName"], is_local=False)
            account_scope = params.get("accountScope", previous["accountScope"] if previous is not None else "shared")
            peer_board_id = params.get("peerBoardId", previous["peerBoardId"] if previous is not None else None)
            connection.execute(
                "INSERT INTO execution_nodes(node_id,node_name,platform,arch,relay_route,created_at,updated_at,"
                " account_scope,peer_board_id,bridge_id)"
                " VALUES(?,?,'Windows','AMD64',?,?,?,?,?,?) ON CONFLICT(node_id) DO UPDATE"
                " SET node_name=excluded.node_name,trust_state='active',relay_route=excluded.relay_route,"
                " updated_at=excluded.updated_at,account_scope=excluded.account_scope,peer_board_id=excluded.peer_board_id,bridge_id=excluded.bridge_id",
                (node_id, name, params["relayRoute"], now, now, account_scope, peer_board_id, bridge_id))
        if operation in ("node_pair", "node_rename") and "nodeAlias" in params:
            _rename_nodes(connection, [{"nodeId": node_id, "alias": params["nodeAlias"]}], now)
        elif operation == "node_revoke":
            from hey_my_buddy.blackboard.store.store import _purge_revoked_node_state
            _purge_revoked_node_state(connection, node_id, now)
            for board_id, peer in list(state.inbound_peers.items()):
                if peer.get("peerNodeId") == node_id or (previous.get("peerBoardId") and board_id == previous["peerBoardId"]):
                    active = [attempt for attempt in state.inbound_executions.values()
                              if attempt["boardId"] == board_id and (not attempt["stopped"] or attempt["status"] == "sealing")]
                    for attempt in active:
                        attempt.update(cancelRequested=True, stopInitiator="node-owner", terminationReason="node-owner-stop")
                    if active:
                        peer["state"] = "draining-revoked"
                    else:
                        state.inbound_peers.pop(board_id, None)
            state.node_changes += 1
            return {**previous, "trustState": "revoked", "userAlias": None, "alias": previous["nodeName"],
                    "relayRoute": None, "peerBoardId": None, "bridgeId": None, "updatedAt": now}
    state.node_changes += 1
    return next(node for node in execution_nodes(state) if node["nodeId"] == node_id)


def preview_mesh_command(operation: str, params: dict, state: PreviewState) -> dict:
    from hey_my_buddy.protocol.mesh_link import decode_link, encode_link
    from hey_my_buddy.protocol.requests import dump_request, parse_request

    fields = dump_request(parse_request(operation, params, audience="service"))

    def status(bridge_id=None):
        return {"boardId": PREVIEW_BOARD_ID, "bridges": bridge_views(state),
                **({"bridgeId": bridge_id} if bridge_id else {})}

    def select(bridge_id=None):
        if bridge_id is None:
            if not state.mesh_bridges:
                raise BoardError("C4_UNAVAILABLE", "No bridge is configured")
            if len(state.mesh_bridges) != 1:
                raise BoardError("INVALID_ARGUMENT", "bridgeId is required")
            return state.mesh_bridges[0]
        for item in state.mesh_bridges:
            if item["bridgeId"] == bridge_id:
                return item
        raise BoardError("NOT_FOUND", "Unknown bridge")

    def paired(peer: dict, bridge_id: str) -> None:
        connection = preview_policy_db(state)
        with connection:
            connection.execute(
                "INSERT INTO execution_nodes(node_id,node_name,platform,arch,relay_route,created_at,updated_at,peer_board_id,bridge_id)"
                " VALUES(:nodeId,:nodeName,:platform,:arch,:relayRoute,:now,:now,:boardId,:bridgeId)"
                " ON CONFLICT(node_id) DO UPDATE SET trust_state='active',updated_at=excluded.updated_at,bridge_id=excluded.bridge_id",
                {**peer, "now": instant(9, 13), "bridgeId": bridge_id})
        state.discovery_paired |= peer["nodeId"] == TICKET_NODE_ID
        state.node_changes += 1

    if operation == "mesh_configure":
        action = fields.get("action", "status")
        if action in ("add", "update"):
            if "bridgeLink" in fields:
                try:
                    network = {k: v for k, v in decode_link(fields["bridgeLink"], "hmb-bridge").items() if k != "v"}
                except ValueError as error:
                    raise BoardError("INVALID_ARGUMENT", "Invalid bridge link") from error
            else:
                network = dict(fields["network"])
            if action == "add":
                item = {'bridgeId': str(uuid.uuid4()), 'clusterSecret': 'f' * 64, 'seeds': [PREVIEW_SEED], **network}
                state.mesh_bridges.append(item)
            else:
                item = select(fields['bridgeId'])
                if any(name in network and network[name] != item.get(name) for name in ('bridge', 'clusterSecret')):
                    raise BoardError('INVALID_ARGUMENT', 'Bridge identity cannot change')
                item.update(network)
            state.node_changes += 1
            return status(item['bridgeId'])
        if action == 'rename':
            item = select(fields['bridgeId'])
            if fields.get('label') is None:
                item.pop('label', None)
            else:
                item['label'] = fields['label']
            state.node_changes += 1
            return status(item['bridgeId'])
        if action == 'remove':
            item = select(fields['bridgeId'])
            if any(node.get('bridgeId') == item['bridgeId'] and node['trustState'] == 'active'
                   for node in execution_nodes(state)):
                raise BoardError('BRIDGE_IN_USE', 'Bridge has active nodes')
            state.mesh_bridges.remove(item)
            state.node_changes += 1
        elif action == 'force-leave':
            select(fields.get('bridgeId'))
        return status(fields.get('bridgeId'))
    if operation == "mesh_invite":
        item = select(fields.get('bridgeId'))
        invite_id = str(uuid.uuid4())
        direction = fields.get('direction', 'one-way')
        fact = {"v": 1, "nodeId": EXECUTION_NODE_ID, "boardId": PREVIEW_BOARD_ID, "nodeName": LOCAL_NODE["nodeName"],
                "pairRoute": f"hmb-pair-{EXECUTION_NODE_ID}", "seedUrl": PREVIEW_SEED,
                "inviteId": invite_id, "inviteSecret": "e" * 64, "direction": direction}
        if item.get('bridge') and item.get('bridgeToken') and item.get('clusterSecret'):
            fact['mesh'] = {"v": 1, "bridge": item['bridge'], "bridgeToken": item['bridgeToken'],
                            "clusterSecret": item['clusterSecret'], "seeds": [PREVIEW_SEED]}
        state.active_invites = {key: invite for key, invite in state.active_invites.items()
                                if invite['bridgeId'] != item['bridgeId'] and invite['expiresAt'] > time.time()}
        invite = {"inviteId": invite_id, "bridgeId": item['bridgeId'], "direction": direction,
                  "expiresAt": int(time.time()) + 600}
        state.active_invites[invite_id] = invite
        return {"link": encode_link("hmb-pair", fact), **invite}
    if operation == "mesh_invite_revoke":
        invite = state.active_invites.pop(fields['inviteId'], None)
        return {"revoked": invite is not None and invite['expiresAt'] > time.time(), "inviteId": fields['inviteId']}
    if operation == "mesh_pair":
        try:
            ticket = decode_link(fields['target'], 'hmb-pair')
        except ValueError as error:
            raise BoardError('INVALID_ARGUMENT', 'Invalid invitation') from error
        if ticket['nodeId'] != TICKET_NODE_ID or ticket['boardId'] != TICKET_PEER['boardId']:
            raise BoardError('PAIRING_NOT_FOUND', 'Unknown synthetic peer')
        mesh = ticket.get('mesh')
        if mesh is None:
            match = next((item for item in state.mesh_bridges if not item.get('bridge')
                          and ticket['seedUrl'] in item.get('seeds', [])), None)
        else:
            match = next((item for item in state.mesh_bridges if item.get('bridge') == mesh['bridge']
                          and item.get('clusterSecret') == mesh['clusterSecret']), None)
        existing = next((node for node in execution_nodes(state) if node['nodeId'] == ticket['nodeId']
                         and node['trustState'] == 'active'), None)
        if existing is not None and (match is None or existing['bridgeId'] != match['bridgeId']):
            raise BoardError('PAIRING_CONFLICT', 'Peer belongs to another bridge')
        if mesh is not None and match is not None and match.get('bridgeToken') != mesh['bridgeToken']:
            raise BoardError('BRIDGE_TOKEN_MISMATCH', 'Bridge token differs')
        if match is None:
            match = ({'bridgeId': str(uuid.uuid4()), 'seeds': [ticket['seedUrl']]} if mesh is None else
                     {'bridgeId': str(uuid.uuid4()), **{k: v for k, v in mesh.items() if k != 'v'}})
            state.mesh_bridges.append(match)
        if ticket['direction'] == 'bidirectional':
            paired(TICKET_PEER, match['bridgeId'])
        state.inbound_peers[ticket['boardId']] = {"boardId": ticket['boardId'], "peerNodeId": ticket['nodeId'],
            "peerNodeName": ticket['nodeName'], "pairedAt": instant(9, 13), "state": "active", "activeCount": 0,
            "bridgeId": match['bridgeId']}
        return {"requestId": str(uuid.uuid4()), "status": "complete", "peer": TICKET_PEER}
    if operation == "inbound_list":
        return {"attempts": list(state.inbound_executions.values())}
    if operation == "inbound_stop":
        attempt = state.inbound_executions.get(fields["attemptId"])
        if attempt is None or any(attempt[key] != value for key, value in fields.items()):
            raise BoardError("NOT_FOUND", "Unknown synthetic inbound execution")
        attempt.update(cancelRequested=True, stopInitiator="node-owner", terminationReason="node-owner-stop")
        return {"accepted": True, "status": attempt["status"], "stopped": False}
    if operation == "inbound_revoke":
        peer = state.inbound_peers.get(fields["boardId"])
        if peer is None:
            raise BoardError("NOT_FOUND", "Unknown synthetic inbound peer")
        active = [attempt for attempt in state.inbound_executions.values()
                  if attempt["boardId"] == fields["boardId"] and (not attempt["stopped"] or attempt["status"] == "sealing")]
        for attempt in active:
            attempt.update(cancelRequested=True, stopInitiator="node-owner", terminationReason="node-owner-stop")
        if active:
            peer["state"] = "draining-revoked"
            state_label = "draining-revoked"
        else:
            state.inbound_peers.pop(fields["boardId"], None)
            state_label = "revoked"
        return {"boardId": peer["boardId"], "peerNodeId": peer["peerNodeId"], "state": state_label}
    raise AssertionError(operation)


def publish_preview_policy(params: dict, state: PreviewState) -> dict:
    from hey_my_buddy.blackboard.evaluation import user_policy

    schemas.reject_unknown(params, {"commandId", *user_policy.PATCH_FIELDS}, "user_policy.publish")
    command_id = schemas.required_string(params, "commandId", max_length=128)
    patch = encode_json({key: value for key, value in params.items() if key != "commandId"})
    previous = state.policy_receipts.get(command_id)
    if previous is not None:
        stored, result = previous
        if stored != patch:
            raise BoardError("CONFLICT", "commandId already belongs to a different publication")
        return {**result, "duplicate": True}

    connection = state.policy_db or fixture_evaluation_db(preview_domains(), multinode=state.multinode, mesh_topology=state.mesh_topology)
    now = (datetime.fromisoformat(OBSERVED_AT) + timedelta(seconds=len(state.policy_receipts) + 1))
    try:
        with connection:
            published = user_policy.publish(None, connection, now=now.isoformat().replace("+00:00", "Z"), params=params)
    except BaseException:
        if state.policy_db is None:
            connection.close()
        raise
    result = {"published": True, "counts": published["counts"], "duplicate": False}
    state.policy_db = connection
    state.policy_receipts[command_id] = (patch, result)
    return result


def command_result(scenario: str, operation: str, params: Any, state: PreviewState | None = None) -> dict:
    """Serve synthetic facts, replies and deletion; never invoke product operations."""
    if not isinstance(params, dict):
        raise PreviewError("INVALID_ARGUMENT", "params must be an object")
    if operation in REMOVED_OPERATIONS:
        raise PreviewError("METHOD_NOT_FOUND",
                           f"Operation {operation!r} is not available through the console")
    if operation not in ALLOWED_OPERATIONS:
        raise PreviewError("METHOD_NOT_FOUND",
                           f"Operation {operation!r} is not available through the console")
    if operation in ("storage_plan", "storage_apply", "node_workspace_root"):
        assert state is not None, "storage commands require an instance's PreviewState"
        if scenario == "error":
            raise PreviewError("SERVICE_UNAVAILABLE", ERROR_SCENARIO_MESSAGE)
        from hey_my_buddy.protocol.requests import dump_request, parse_request
        try:
            fields = dump_request(parse_request(operation, params, audience="service"))
        except BoardError as error:
            raise PreviewError(error.code, error.message, **error.details) from error
        if operation == "storage_plan":
            return preview_storage_plan(fields, state)
        if operation == "storage_apply":
            return preview_storage_apply(fields, state)
        if "path" in fields:
            root = fields["path"]
            if root and "unsafe" in Path(root).parts:
                raise PreviewError("WORKSPACE_UNSAFE", "Synthetic ownership refusal")
            if root and "unavailable" in Path(root).parts:
                raise PreviewError("WORKSPACE_UNAVAILABLE", "Synthetic external directory is unavailable")
            state.workspace_root = root
        return workspace_root_view(state.workspace_root)
    if operation == "user_policy_publish":
        if state is None:
            raise PreviewError("INVALID_ARGUMENT", "a server instance is required")
        if scenario == "error":
            raise PreviewError("SERVICE_UNAVAILABLE", ERROR_SCENARIO_MESSAGE)
        try:
            return publish_preview_policy(params, state)
        except BoardError as error:
            raise PreviewError(error.code, error.message, **error.details) from error
    if operation == "profile_start":
        if set(params) != {"modelId"} or not isinstance(params["modelId"], str):
            raise PreviewError("INVALID_ARGUMENT", "modelId is required")
        if params["modelId"] not in MODEL_IDS.values():
            raise PreviewError("NOT_FOUND", "Unknown modelId")
        return {"status": "unavailable", "reason": PROFILE_UNAVAILABLE_REASON}
    if operation.startswith(("concurrency_group_", "cooling_", "node_", "mesh_", "inbound_")) or operation == "harness_set":
        if state is None:
            raise PreviewError("INVALID_ARGUMENT", "a server instance is required")
        if scenario == "error":
            raise PreviewError("SERVICE_UNAVAILABLE", ERROR_SCENARIO_MESSAGE)
        try:
            if operation.startswith(("concurrency_group_", "cooling_")):
                return preview_group_command(operation, params, state)
            if operation.startswith("node_"):
                return preview_node_command(operation, params, state)
            if operation.startswith(("mesh_", "inbound_")):
                return preview_mesh_command(operation, params, state)
            from hey_my_buddy.protocol.requests import dump_request, parse_request
            fields = dump_request(parse_request(operation, params, audience="service"))
            node_id = fields.get("nodeId", EXECUTION_NODE_ID)
            if node_id != EXECUTION_NODE_ID:
                raise BoardError("REMOTE_HARNESS_PATH_FORBIDDEN",
                                 "Executable paths can only be configured on the local execution node",
                                 nodeId=node_id, harness=fields["harness"])
            path_key = node_id, fields["harness"]
            row = next((row for row in harness_rows(state, node_id) if row["harness"] == fields["harness"]), None)
            if row is None or not any(node["nodeId"] == node_id and node["trustState"] == "active" for node in execution_nodes(state)):
                raise BoardError("NOT_FOUND", "Unknown harness on this execution node")
            state.harness_paths[path_key] = fields["path"]
            state.node_changes += 1
            return {"harness": next(row for row in harness_rows(state, node_id) if row["harness"] == fields["harness"])}
        except BoardError as error:
            raise PreviewError(error.code, error.message, **error.details) from error
    if operation in ("macro_task_deletion_preview", "macro_task_delete"):
        fields = {"macroTaskId"} | ({"microTaskCount", "confirm"} if operation == "macro_task_delete" else set())
        unknown = sorted(set(params) - fields)
        if unknown:
            raise PreviewError("INVALID_ARGUMENT", f"Unknown parameter: {unknown[0]}")
        group = params.get("macroTaskId")
        if not isinstance(group, str) or not MACRO_TASK_ID.fullmatch(group):
            raise PreviewError("INVALID_ARGUMENT", "macroTaskId must be a macro task or run:<rootRunId> identifier")
        if operation == "macro_task_delete":
            if params.get("confirm") is not True:
                raise PreviewError("INVALID_ARGUMENT", "confirm must be true")
            count = params.get("microTaskCount")
            if type(count) is not int or count < 0:
                raise PreviewError("INVALID_ARGUMENT", "microTaskCount must be a nonnegative integer")
        if scenario == "error" or operation == "macro_task_deletion_preview":
            preview = deletion_preview(group, state)
            if scenario == "error":
                raise PreviewError("SERVICE_UNAVAILABLE", ERROR_SCENARIO_MESSAGE)
            return preview
        assert state is not None, "a synthetic deletion requires an instance's PreviewState"
        return delete_macro_task(params, state)
    if operation in ("macro_task_pause", "macro_task_resume", "macro_task_end"):
        return work_control_reply(operation, params, state)
    # A check of the harnesses changes nothing here: it answers synthetic rows, and nothing is probed.
    checking = operation == "capabilities"
    if checking:
        unknown = sorted(set(params) - {"refresh", "harness", "nodeId"})
        if unknown:
            raise PreviewError("INVALID_ARGUMENT", f"Unknown parameter: {unknown[0]}")
    if operation not in PREVIEW_READ_OPERATIONS and not checking:
        raise PreviewError("FORBIDDEN", "This operation is unavailable in the synthetic preview")
    if operation == "workflow_get":
        result = workflow_get(params, state)
    elif operation == "message_list":
        result = message_list(params, state)
    elif operation == "selection_get":
        result = selection_get(params, state)
    elif operation == "selection_list":
        decisions = [decision_view(item, state) for item in FIXTURES["runs"].values()
                     if item["kind"] == "decision" and (state is None or item["runId"] not in state.removed_runs)]
        result = {"decisions": decisions, "nextCursor": None, "total": len(decisions)}
    elif operation == "capabilities":
        node_id = params.get("nodeId", EXECUTION_NODE_ID)
        if not any(node["nodeId"] == node_id and node["trustState"] == "active" for node in execution_nodes(state)):
            raise PreviewError("NOT_FOUND", "Unknown active execution node")
        rows = [row for row in harness_rows(state, node_id) if params.get("harness") in (None, row["harness"])]
        if not rows:
            raise PreviewError("INVALID_ARGUMENT", "harness names no harness of the preview")
        result = {"harnesses": rows}
    elif operation == "buddy_list":
        buddies = [buddy for buddy in buddy_views(state) if params.get("nodeId") in (None, buddy["nodeId"])]
        result = {"buddies": buddies, **policy_views(state), "nextCursor": None}
    if scenario == "error":
        # Validate first, then simulate the read failure: a missing or unknown
        # identifier still answers 400/404 instead of being masked by the 503.
        raise PreviewError("SERVICE_UNAVAILABLE", ERROR_SCENARIO_MESSAGE)
    return result


# --------------------------------------------------------------------------- #
# HTTP                                                                          #
# --------------------------------------------------------------------------- #
def endpoint_lines(port: int) -> tuple[str, ...]:
    base = f"http://127.0.0.1:{port}"
    return (
        f"GET  {base}/api/console",
        f"GET  {base}/api/nodes/live",
        f"GET  {base}/api/macro-tasks",
        f"GET  {base}/api/macro-tasks/{MACRO_A}/timeline",
        f"GET  {base}/api/macro-tasks/{urllib.parse.quote(STANDALONE_GROUP, safe='')}/timeline",
        f"GET  {base}/api/tasks/preview-run-a1",
        f"GET  {base}/api/tasks/{SESSION_LONG[0]}/attempts/{SESSION_LONG[1]}/session",
        f"GET  {base}/api/tasks/{SESSION_RUNNING[0]}/attempts/{SESSION_RUNNING[1]}/session",
        f"GET  {base}/api/tasks/{SESSION_ROUTER[0]}/attempts/{SESSION_ROUTER[1]}/session",
        f"GET  {base}/api/tasks/{SESSION_ROUTER_REVIEW[0]}/attempts/{SESSION_ROUTER_REVIEW[1]}/session",
        f"GET  {base}/api/tasks/{SESSION_CLAUDE[0]}/attempts/{SESSION_CLAUDE[1]}/session",
        f"GET  {base}/api/tasks/{SESSION_ZCODE[0]}/attempts/{SESSION_ZCODE[1]}/session",
        f"GET  {base}/api/tasks/{SESSION_ZCODE_OLD[0]}/attempts/{SESSION_ZCODE_OLD[1]}/session",
        f"GET  {base}/api/tasks/{SESSION_DSH[0]}/attempts/{SESSION_DSH[1]}/session",
        f"GET  {base}/api/runtime-version",
        f"GET  {base}/api/autostart",
        f"POST {base}/api/command  workflow_get · message_list · selection_get · selection_list · "
        f"buddy_list · user_policy_publish · profile_start · macro_task_deletion_preview · macro_task_delete "
        f"(policy and deletion use synthetic state; profile unavailable)",
    )


class PreviewHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    # Parallel browsers reactivate several read panels together. Use the OS
    # listen capacity instead of TCPServer's five-connection pending queue.
    request_queue_size = socket.SOMAXCONN
    server_version = "hey-my-buddy-console-preview"
    sys_version = ""

    def __init__(self, address, *, assets: Path, scenario: str, verbose: bool):
        self.assets = assets
        self.scenario = scenario
        self.state = PreviewState(multinode=scenario == "nodes")
        self.case_states: dict[str, PreviewState] = {}
        self.case_states_lock = threading.Lock()
        self.verbose = verbose
        super().__init__(address, PreviewHandler)

    def state_for_case(self, case: str | None) -> PreviewState:
        if case is None:
            return self.state
        with self.case_states_lock:
            if case not in self.case_states:
                rich_mesh = case.startswith("mesh-")
                self.case_states[case] = PreviewState(multinode=rich_mesh or self.scenario == "nodes" or case.startswith("nodes-"),
                                                      mesh_topology=rich_mesh)
            return self.case_states[case]

    def server_bind(self):
        # HTTPServer.server_bind resolves the bound host through socket.getfqdn,
        # a reverse lookup that stalls for tens of seconds on machines whose
        # resolver cannot answer it (the product's console server skips it for
        # that reason). Nothing in the preview reads server_name.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address


class PreviewHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30

    def parse_request(self) -> bool:
        self._body_handled = False
        return super().parse_request()

    @property
    def state(self) -> PreviewState:
        return self.server.state_for_case(self.headers.get("X-HMB-Preview-Case"))

    def date_time_string(self, timestamp=None):  # noqa: D401 - BaseHTTPRequestHandler API
        """Keep the synthetic clock fixed, independent of server age or shard order.

        Manual previews also hold open spans at this instant. Browser checks of
        elapsed time explicitly advance the response clock for that scenario.
        """
        observed = datetime.fromisoformat(OBSERVED_AT.replace("Z", "+00:00"))
        return format_datetime(observed, usegmt=True)

    def log_message(self, format, *args):  # noqa: A002 - BaseHTTPRequestHandler API
        if self.server.verbose:
            sys.stderr.write("preview %s\n" % (format % args))

    # -- responses ---------------------------------------------------------
    def _send(self, status: int, body: bytes, content_type: str, *, cache: str = "no-store") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header(PREVIEW_HEADER, PREVIEW_VALUE)
        self.send_header("X-Hey-My-Buddy-Preview-Scenario", self.server.scenario)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, value: Any) -> None:
        self._send(status, json.dumps(value, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _error(self, status: int, code: str, message: str, **details: Any) -> None:
        self.close_connection = True
        self._json(status, error_envelope(code, message, **details))
        self.wfile.flush()
        if not self._body_handled:
            self._discard_body()

    def _discard_body(self) -> None:
        """Keep a refused bounded body from resetting its response on close."""
        self._body_handled = True
        lengths = self.headers.get_all("Content-Length", [])
        if "Transfer-Encoding" in self.headers or len(lengths) != 1:
            return
        raw = lengths[0].strip(" \t")
        if not raw.isascii() or not raw.isdecimal():
            return
        try:
            length = int(raw)
        except ValueError:
            return
        if 0 < length <= MAX_BODY_BYTES:
            self.rfile.read(length)

    def _preview_error(self, error: PreviewError) -> None:
        self._error(STATUS_BY_CODE.get(error.code, 400), error.code, error.message, **error.details)

    def _path(self) -> str:
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        parts = path.split("/")
        # Only the real console layout /console/<24-hex id>/<24-hex session>/ may be
        # stripped, so an asset path like /console/assets/x.js is never rewritten.
        if (len(parts) >= 4 and parts[1] == "console" and CONSOLE_ID.match(parts[2])
                and CONSOLE_ID.match(parts[3])):
            relative = "/" + "/".join(parts[4:])
            if relative in ("/", "") or relative.startswith(("/api/", "/assets/")):
                return relative
        return path

    def _trusted_host(self) -> bool:
        name, _, port = (self.headers.get("Host") or "").rpartition(":")
        if name not in ("127.0.0.1", "localhost") or port != str(self.server.server_address[1]):
            self._error(403, "FORBIDDEN", "Host is not the loopback preview origin")
            return False
        return True

    # -- read routes -------------------------------------------------------
    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
        with self.state.lock:
            self._read()

    def do_HEAD(self):  # noqa: N802 - BaseHTTPRequestHandler API
        with self.state.lock:
            self._read()

    def _autostart(self) -> dict:
        enabled = self.state.autostart_enabled
        return {"supported": True, "enabled": enabled, "upToDate": enabled, "mechanism": "launchd",
                "location": "~/Library/LaunchAgents/io.hey-my-buddy.service.plist", "reason": None}

    def _read(self) -> None:
        if not self._trusted_host():
            return
        path = self._path()
        query = urllib.parse.urlsplit(self.path).query
        try:
            if path in ("", "/"):
                return self._page()
            if path == "/api/console":
                return self._json(200, console_snapshot(self.server.scenario, self._assets_ready(), self.state))
            if path == "/api/nodes/live":
                return self._json(200, nodes_live(self.state))
            if path == "/api/macro-tasks":
                params = parse_query(query, frozenset({"limit", "query", "filter", "sort", "group", "before"}))
                return self._json(200, macro_task_page(params, self.state))
            if path == "/api/runtime-version":
                return self._json(200, runtime_version_report())
            if path == "/api/autostart":
                with self.state.lock:
                    result = self._autostart()
                return self._json(200, result)
            session_match = re.fullmatch(r"/api/tasks/([A-Za-z0-9._:-]{1,128})/attempts/"
                                         r"([A-Za-z0-9._:-]{1,128})/session", path)
            if session_match:
                params = session_query(query)
                with self.state.lock:
                    page = session_read(*session_match.groups(), params, self.state)
                return self._json(200, page)
            if path.startswith("/api/macro-tasks/") and path.endswith("/goals"):
                identifier = path[len("/api/macro-tasks/"):-len("/goals")]
                parse_query(query, frozenset())
                if identifier not in MACRO_TASKS or identifier in self.state.deleted:
                    return self._error(404, "NOT_FOUND", "Not found")
                goal = MACRO_TASKS[identifier]["goal"]
                return self._json(200, {"macroTaskId": identifier, "goals": [] if goal is None else [goal]})
            if path.startswith("/api/macro-tasks/") and path.endswith("/timeline"):
                identifier = path[len("/api/macro-tasks/"):-len("/timeline")]
                if not MACRO_TASK_ID.match(identifier) or identifier not in FIXTURES["groups"] or identifier in self.state.deleted:
                    return self._error(404, "NOT_FOUND", "Not found")
                params = parse_query(query, frozenset({"limit", "query", "filter"}))
                params["macroTaskId"] = identifier
                if self.server.scenario == "error":
                    # A known group read fails; an unknown group or a bad parameter
                    # above still answers 404/400 instead of being masked by the 503.
                    return self._error(503, "SERVICE_UNAVAILABLE", ERROR_SCENARIO_MESSAGE)
                return self._json(200, macro_task_timeline(params, self.server.scenario, self.state))
            if path.startswith("/api/tasks/"):
                run_id = path[len("/api/tasks/"):]
                if not RUN_ID.match(run_id) or run_id not in FIXTURES["runs"]:
                    return self._error(404, "NOT_FOUND", "Not found")
                return self._json(200, task_view(projected_run(fixture_run(run_id, self.state), self.state), self.state))
            if path.startswith("/api/"):
                return self._error(404, "NOT_FOUND", "Not found")
            return self._asset(path)
        except PreviewError as error:
            return self._preview_error(error)
        except Exception:  # noqa: BLE001 - no traceback crosses the boundary
            return self._error(500, "INTERNAL_ERROR", "The synthetic preview could not answer this read")

    # -- synthetic command route ------------------------------------------
    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler API
        if not self._trusted_host():
            return
        if self._path() != "/api/command":
            return self._error(404, "NOT_FOUND", "Not found")
        if (self.headers.get("X-Hey-My-Buddy-CSRF") or "") != SYNTHETIC_CSRF:
            return self._error(403, "FORBIDDEN", "The preview accepts only its fixed synthetic CSRF header")
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"http://{self.headers.get('Host')}":
            return self._error(403, "FORBIDDEN", "Origin is not the preview origin")
        body = self._read_body()
        if body is None:
            return
        try:
            value = json.loads(body)
        except ValueError:
            return self._error(400, "INVALID_ARGUMENT", "The request body is not valid JSON")
        if not isinstance(value, dict):
            return self._error(400, "INVALID_ARGUMENT", "The request body must be a JSON object")
        unknown = sorted(set(value) - {"operation", "params"})
        if unknown:
            return self._error(400, "INVALID_ARGUMENT", f"Unknown command field: {unknown[0]}")
        operation = value.get("operation")
        if not isinstance(operation, str) or not operation:
            return self._error(400, "INVALID_ARGUMENT", "operation is required")
        try:
            with self.state.lock:
                params = value.get("params", {})
                if operation == "autostart_set":
                    if not isinstance(params, dict) or set(params) != {"enabled"} or type(params["enabled"]) is not bool:
                        raise PreviewError("INVALID_ARGUMENT", "autostart_set requires only a boolean enabled field")
                    self.state.autostart_enabled = params["enabled"]
                    result = self._autostart()
                else:
                    result = command_result(self.server.scenario, operation, params, self.state)
        except PreviewError as error:
            return self._preview_error(error)
        except Exception:  # noqa: BLE001 - no traceback crosses the boundary
            return self._error(500, "INTERNAL_ERROR", "The command failed inside the preview")
        return self._json(200, {"ok": True, "result": result})

    def do_PUT(self):  # noqa: N802 - BaseHTTPRequestHandler API
        self._error(405, "METHOD_NOT_FOUND", "Method not allowed")

    do_DELETE = do_PUT
    do_OPTIONS = do_PUT

    def _read_body(self) -> bytes | None:
        self._body_handled = True
        if (self.headers.get("Transfer-Encoding") or "").strip():
            self._error(411, "INVALID_ARGUMENT", "A bounded Content-Length body is required")
            return None
        try:
            length = int(self.headers.get("Content-Length") or -1)
        except ValueError:
            length = -1
        if length < 0:
            self._error(411, "INVALID_ARGUMENT", "A bounded Content-Length body is required")
            return None
        if length == 0 or length > MAX_BODY_BYTES:
            self._error(413, "MESSAGE_TOO_LARGE", f"The request body must be 1..{MAX_BODY_BYTES} bytes")
            return None
        return self.rfile.read(length)

    # -- static assets -----------------------------------------------------
    def _assets_ready(self) -> bool:
        return (self.server.assets / "index.html").is_file()

    def _page(self) -> None:
        index = self.server.assets / "index.html"
        if not index.is_file():
            body = SETUP_PAGE.format(assets=self.server.assets,
                                     endpoints="\n".join(endpoint_lines(self.server.server_address[1])))
            return self._send(503, body.encode("utf-8"), "text/html; charset=utf-8")
        try:
            body = index.read_bytes()
        except OSError:
            return self._error(500, "INTERNAL_ERROR", "The preview page could not be read")
        self._send(200, body, "text/html; charset=utf-8", cache="no-cache")

    def _asset(self, relative: str) -> None:
        target = resolve_asset(self.server.assets, relative)
        if target is None:
            first = Path(relative.lstrip("/")).parts[0] if relative.strip("/") else ""
            if (not relative.endswith("/") and "." not in Path(relative).name
                    and first not in ("assets", "api")):
                return self._page()
            return self._error(404, "NOT_FOUND", "Not found")
        try:
            body = target.read_bytes()
        except OSError:
            return self._error(500, "INTERNAL_ERROR", "The console asset could not be read")
        content_type = ASSET_TYPES[target.suffix.lower()]
        self._send(200, body, content_type)


def resolve_asset(root: Path, relative: str) -> Path | None:
    value = relative.lstrip("/")
    if not value or "\0" in value or "\\" in value:
        return None
    parts = value.split("/")
    if any(part in ("", ".", "..") or not SAFE_SEGMENT.match(part) for part in parts):
        return None
    if Path(parts[-1]).suffix.lower() not in ASSET_TYPES:
        return None
    base = root.resolve()
    try:
        resolved = base.joinpath(*parts).resolve()
        resolved.relative_to(base)
    except (OSError, ValueError):
        return None
    if not resolved.is_file():
        return None
    try:
        return resolved if resolved.stat().st_size <= MAX_ASSET_BYTES else None
    except OSError:
        return None


# --------------------------------------------------------------------------- #
# Self checks                                                                   #
# --------------------------------------------------------------------------- #
REQUIRED_KEYS = {
    "MacroTaskPage": {"groups", "totals", "cursor", "changed", "defaults"},
    "MacroTaskGroup": {"id", "project", "total", "macroTasks", "nextCursor"},
    "MacroTaskSummary": {"macroTaskId", "kind", "title", "titleSource", "project",
                         "createdAt", "lastActivityAt", "lastActivitySeq",
                         "state", "paused", "counts", "matchingRuns", "rootRunIds"},
    "MacroTaskCounts": {"roots", "accepted", "failed", "active", "host", "review", "ended",
                        "unfinished", "delivered"},
    "TimelineSpan": {"spanId", "runId", "kind", "startAt", "endAt", "state", "attemptId", "turnId",
                     "turnIndex", "requestId", "buddy", "shutdownConfirmed", "uncertain",
                     "clockSkew", "expectedSeconds", "reminders", "inquiries"},
    "TimelineRow": {"runId", "rootRunId", "rootLeadRunId", "leadOwnership", "delegationAuthority",
                    "title", "titleSource", "taskSummary",
                    "createdAt", "state", "status", "conclusionStatus", "category", "shutdownConfirmed", "kind",
                    "buddy", "acceptedAt", "reviewRejectedAt", "reviewRejectionNote"},
    "TimelineEvent": {"seq", "runId", "kind", "at", "verdict", "state", "strategy", "note", "actor", "attemptId",
                      "requestId", "artifactId"},
    "MacroTaskTimeline": {"macroTask", "remoteWorkspaces", "observedAt", "cursor", "rows", "spans", "events", "totals",
                          "truncated", "filtered", "scopeComplete"},
    "Message": {"messageId", "taskId", "attemptId", "inquiryId", "direction", "author", "question",
                "questionBytes", "questionSha256", "state", "reason", "delivery", "answer",
                "createdAt", "updatedAt", "revision"},
}


def occupied_intervals(group: str) -> list[tuple[datetime, datetime]]:
    """Fixture occupancy, mirroring the layout's readSpan/marker rules."""
    observed = datetime.fromisoformat(OBSERVED_AT.replace("Z", "+00:00"))
    open_states = {"queued", "admitted", "pending", "starting", "executing", "finalizing", "uncertain",
                   "running", "active", "open", "in-progress", "waiting", "waiting-host", "awaiting-host",
                   "cancelling", "reconciliation-needed"}
    parse = lambda value: datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    intervals: list[tuple[datetime, datetime]] = []
    for run_id in FIXTURES["groups"][group]:
        entry = FIXTURES["runs"][run_id]
        for item in entry["spans"]:
            start, end = parse(item["startAt"]), parse(item["endAt"])
            if start is None:
                continue
            if item["uncertain"] and item["shutdownConfirmed"] is not True:
                end = observed
            if end is None:
                if item["shutdownConfirmed"] is True or not (item["uncertain"] or
                                                             item["state"].lower() in open_states):
                    continue
                end = observed
            intervals.append((start, end))
        for item in entry["markers"]:
            at = parse(item["at"])
            intervals.append((at - timedelta(minutes=1), at + timedelta(minutes=1)))
    merged: list[tuple[datetime, datetime]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def idle_gaps(group: str) -> list[tuple[datetime, datetime]]:
    merged = occupied_intervals(group)
    return [(merged[index][1], merged[index + 1][0])
            for index in range(len(merged) - 1) if merged[index + 1][0] > merged[index][1]]


def token_usage_problems(label: str, value: Any) -> list[str]:
    """ADR-018 per-attempt usage: ``null``, or a complete object scoped to one attempt."""
    if value is None:
        return []
    if not isinstance(value, dict):
        return [f"{label}: tokenUsage must be null or an object"]
    problems: list[str] = []
    if set(value) != TOKEN_USAGE_KEYS:
        problems.append(f"{label}: tokenUsage keys are {sorted(value)}")
    if value.get("scope") != "attempt":
        problems.append(f'{label}: tokenUsage.scope must be "attempt"')
    if not isinstance(value.get("source"), str) or not value.get("source"):
        problems.append(f"{label}: tokenUsage.source must be a nonempty string")
    for key in ("inputTokens", "cachedInputTokens", "outputTokens"):
        item = value.get(key, "absent")
        if item is not None and (type(item) is not int or item < 0):
            problems.append(f"{label}: tokenUsage.{key} must be a nonnegative integer or null")
    if isinstance(value.get("inputTokens"), int) and isinstance(value.get("cachedInputTokens"), int) \
            and value["cachedInputTokens"] > value["inputTokens"]:
        problems.append(f"{label}: cachedInputTokens must stay a subset of inputTokens")
    return problems


def reason_problems(value: Any, registry: dict, path: str = "reply") -> list[str]:
    """Check program causes against the current registry, leaving human preferences intact."""
    problems = []
    if isinstance(value, list):
        for index, item in enumerate(value):
            problems.extend(reason_problems(item, registry, f"{path}[{index}]"))
    elif isinstance(value, dict):
        for key, item in value.items():
            field = f"{path}.{key}"
            if key in ("reason", "releaseReason", "unavailableReason", "catalogReason",
                       "decisionAdapterReason", "profileUnavailableReason") and item is not None:
                if (not isinstance(item, dict) or set(item) != {"code", "params"}
                        or item.get("code") not in registry or not isinstance(item.get("params"), dict)
                        or set(item["params"]) - set(registry[item["code"]])):
                    problems.append(f"{field}: program reason must use the current code/params shape")
            problems.extend(reason_problems(item, registry, field))
    return problems


def validate_fixtures() -> list[str]:
    """Shape drift, determinism and the idle-gap invariants of the fixtures."""
    problems: list[str] = []
    observed_statuses, observed_row_states = set(), set()
    page = macro_task_page({})
    listed = [item for group in page["groups"] for item in group["macroTasks"]]
    timeline = macro_task_timeline({"macroTaskId": MACRO_A}, "normal")
    configuration = console_snapshot("normal", True)["configuration"]
    if not {"routerBuddyIds", "routerRetryIntervalSeconds", "defaultRoutingMode",
            "modelResponseWaitSeconds"} <= set(configuration) or "decisionBuddyId" in configuration:
        problems.append("snapshot must use the ADR-021 ordered Router configuration")
    for name, value, keys in (
            ("MacroTaskPage", page, REQUIRED_KEYS["MacroTaskPage"]),
            ("MacroTaskGroup", page["groups"][0], REQUIRED_KEYS["MacroTaskGroup"]),
            ("MacroTaskSummary", listed[0], REQUIRED_KEYS["MacroTaskSummary"]),
            ("MacroTaskCounts", listed[0]["counts"], REQUIRED_KEYS["MacroTaskCounts"]),
            ("MacroTaskTimeline", timeline, REQUIRED_KEYS["MacroTaskTimeline"]),
            ("TimelineRow", timeline["rows"][0], REQUIRED_KEYS["TimelineRow"]),
            ("TimelineSpan", timeline["spans"][0], REQUIRED_KEYS["TimelineSpan"]),
            ("TimelineEvent", timeline["events"][0], REQUIRED_KEYS["TimelineEvent"])):
        present = set(value)
        problems += [f"{name}: missing {key}" for key in sorted(keys - present)]
    for _run_id, event in FIXTURES["markers"]:
        if (REQUIRED_KEYS["TimelineEvent"] - set(event) or {"label", "summary"} & set(event)
                or any(event[key] is not None and not isinstance(event[key], str)
                       for key in ("verdict", "state", "strategy", "note"))):
            problems.append("TimelineEvent must carry facts and notes without localized labels or summaries")
        actor = event["actor"]
        if actor is not None and (not isinstance(actor, dict) or actor.get("role") not in {"host", "lead", "console"}
                                  or set(actor) != ({"role"} if actor["role"] == "host" else {"role", "id"})
                                  or "id" in actor and (not isinstance(actor["id"], str) or not actor["id"])):
            problems.append("TimelineEvent.actor must be a structured role with an id only when applicable")
    owned = FIXTURES["runs"]["preview-run-b2"]
    if (owned["lineage"]["leadOwnership"]["leadRunId"] != "preview-run-b1"
            or owned["markers"][0]["actor"] != {"role": "lead", "id": "preview-run-b1"}):
        problems.append("Lead-owned preview run must keep its explicit Lead actor")
    for group in FIXTURES["groups"]:
        group_timeline = macro_task_timeline({"macroTaskId": group}, "normal")
        for row in group_timeline["rows"]:
            observed_row_states.add(row["state"])
            observed_statuses.add(row["conclusionStatus"])
            if row["state"] == "concluded" or row["conclusionStatus"] not in (None, "failed", "interrupted", "delivered"):
                problems.append(f"{row['runId']}: retired or unknown timeline state")
            lineage = FIXTURES["runs"][row["runId"]]["lineage"]
            missing = REQUIRED_KEYS["TimelineRow"] - set(row)
            if missing:
                problems.append(f"{row['runId']}: TimelineRow missing {sorted(missing)}")
            for key in ("rootLeadRunId", "leadOwnership", "delegationAuthority"):
                if key not in row or row[key] != lineage[key]:
                    problems.append(f"{row['runId']}: timeline {key} differs from task lineage")
            if type(row["delegationAuthority"]) is not bool:
                problems.append(f"{row['runId']}: delegationAuthority must be a boolean")
            if row["titleSource"] == "none" and row["title"] is not None:
                problems.append(f"{row['runId']}: absent author title must stay null")
        for span in group_timeline["spans"]:
            if REQUIRED_KEYS["TimelineSpan"] - set(span):
                problems.append(f"{span['spanId']}: timeline span missing F2 facts")
            if span["kind"] != "execution":
                if any(span[key] is not None for key in ("expectedSeconds", "reminders", "inquiries")):
                    problems.append(f"{span['spanId']}: non-execution span carries turn facts")
            elif span["expectedSeconds"] is None or span["expectedSeconds"] <= 0 or span["inquiries"] is None:
                problems.append(f"{span['spanId']}: execution span lacks turn facts")
            if span["kind"] == "execution" and span["buddy"] is not None and span["buddy"]["effort"] is not None:
                problems.append(f"{span['spanId']}: execution buddy must not invent an unrecorded effort")
    live = next(span for span in timeline["spans"] if span["spanId"] == "execution:att-a3-1")
    if (live["expectedSeconds"] != 600 or live["reminders"] is None
            or not live["reminders"]["possiblyStuck"]
            or [item["inquiryId"] for item in live["inquiries"]] != ["inq-a3-1"]):
        problems.append("preview-run-a3 must show the expected duration, silence reminder and Host inquiry")
    if "测试跑了很久还没有结束" in json.dumps(live, ensure_ascii=False):
        problems.append("timeline inquiry must omit question body")
    historic = next(span for span in timeline["spans"] if span["spanId"] == "execution:att-a1-2")
    if historic["expectedSeconds"] != 900 or historic["reminders"] is not None:
        problems.append("preview second turn must retain its own duration without live reminders")
    fixes = {row["runId"]: row for row in timeline["rows"]}
    if (fixes["preview-run-a2"].get("fixes") != "preview-run-a1"
            or fixes["preview-run-a3"].get("fixes") != "preview-run-a1"
            or fixes["preview-run-a2"].get("fixesTitle") != FIXTURES["runs"]["preview-run-a1"]["title"]
            or fixes["preview-run-a2"].get("fixesTitleSource") != "title"
            or fixes["preview-run-a1"].get("fixedBy") != ["preview-run-a2", "preview-run-a3"]):
        problems.append("preview must show two fixes of the same accepted micro task")
    for run_id, fixed_run_id in PREVIEW_FIXES.items():
        target = FIXTURES["runs"][fixed_run_id]
        if target["state"] != "accepted" or target["acceptedAt"] > FIXTURES["runs"][run_id]["createdAt"]:
            problems.append(f"{run_id}: a fix must follow the target's acceptance")
    lead = workflow_get({"runId": "preview-run-b3"})
    waiting = workflow_get({"runId": "preview-run-b4"})
    active = workflow_get({"runId": "preview-run-b5"})
    turn = lead["currentTurn"]
    dispatch_turn = lead["turns"][-1]
    if (lead["state"] != "waiting-owned" or lead["status"] != "completed"
            or not lead["task"]["lineage"]["delegationAuthority"]
            or lead["task"]["activeAttemptId"] is not None
            or lead["task"]["queueReason"] != "awaiting-owned" or lead["queueReason"] != "awaiting-owned"
            or turn["state"] != "returned" or turn["disposition"] != "waiting" or turn["turnIndex"] != 2
            or lead["continuationCount"] != 1 or len(lead["turns"]) != 2
            or not dispatch_turn["updatedAt"] < waiting["updatedAt"] < turn["createdAt"]
            or not lead["shutdown"]["selfConfirmed"]
            or lead["finalAttemptId"] is not None or lead["finalArtifactId"] is not None):
        problems.append("preview-run-b3 must be a stopped, returned waiting Lead without a final delivery")
    for view in (waiting, active):
        lineage = view["task"]["lineage"]
        ownership = lineage["leadOwnership"]
        if (lineage["rootLeadRunId"] != lead["runId"] or ownership["leadRunId"] != lead["runId"]
                or ownership["leadTurnId"] != dispatch_turn["turnId"]
                or lineage["actor"] != {"role": "lead", "id": lead["runId"]}
                or lineage["parentRunId"] is not None or lineage["rootRunId"] != view["runId"]
                or not dispatch_turn["createdAt"] <= ownership["createdAt"] <= dispatch_turn["updatedAt"]
                or view["updatedAt"] >= turn["createdAt"]):
            problems.append(f"{view['runId']}: owned work must retain its creation turn and predate the parked Lead's input")
    if (waiting["state"] != "awaiting-host" or not waiting["awaitingHost"]
            or waiting["activeRequest"] != LEAD_REQUEST
            or waiting["currentTurn"]["disposition"] != "assistance"
            or not waiting["shutdown"]["selfConfirmed"]):
        problems.append("preview-run-b4 must keep its open assistance request waiting for Lead")
    if (active["state"] != "executing" or active["status"] != "queued"
            or active["task"]["activeAttemptId"] is not None or active["currentTurn"] is not None
            or active["task"]["selectedAttemptId"] is not None or active["task"]["resultAvailable"]):
        problems.append("preview-run-b5 must keep the unclaimed owned micro task that allows the Lead to wait")
    beta_rows = macro_task_timeline({"macroTaskId": MACRO_B}, "normal")["rows"]
    if sum(row["rootLeadRunId"] == "preview-run-b3" for row in beta_rows) != 4:
        problems.append("preview-run-b3 must own four independent micro tasks")
    if not any(not row["delegationAuthority"] and row["rootLeadRunId"] is None and row["kind"] == "micro-task"
               for row in beta_rows):
        problems.append("Lead lanes must include an ordinary independent micro task")
    no_children = timeline_row(FIXTURES["runs"]["preview-run-d1"])
    if not no_children["delegationAuthority"] or any(entry["leadOwner"] and entry["leadOwner"][0] == no_children["runId"]
                                                    for entry in FIXTURES["runs"].values()):
        problems.append("a Lead without owned micro tasks must retain its explicit authority")
    if set(page) != REQUIRED_KEYS["MacroTaskPage"]:
        problems.append(f"MacroTaskPage: keys {sorted(set(page))}")
    expected_totals = {name: len(preview_list_rows({"filter": name}, None))
                       for name in ("all", "active", "host", "review")}
    if page["totals"] != expected_totals or macro_task_page({"filter": "host"})["totals"] != expected_totals:
        problems.append("macro task totals must count each category across the same scope regardless of selected filter")
    if json.dumps(macro_task_page({}), sort_keys=True) != json.dumps(macro_task_page({}), sort_keys=True):
        problems.append("macro task list is not stable across reads")
    if json.dumps(macro_task_timeline({"macroTaskId": MACRO_B}, "normal"), sort_keys=True) != json.dumps(
            macro_task_timeline({"macroTaskId": MACRO_B}, "normal"), sort_keys=True):
        problems.append("macro task timeline is not stable across reads")
    if any(end - start > timedelta(minutes=30) for start, end in idle_gaps(MACRO_A)):
        problems.append("macro task A's unconfirmed tail must prevent false idle folding")
    biggest = max((gap[1] - gap[0] for gap in idle_gaps(MACRO_B)), default=timedelta())
    if biggest <= timedelta(minutes=30):
        problems.append("macro task B has no strictly-greater-than-30-minute idle gap")
    if not any(gap[1] - gap[0] == timedelta(minutes=30) for gap in idle_gaps(MACRO_B)):
        problems.append("macro task B does not carry the exact 30-minute non-folding boundary")
    if not macro_task_timeline({"macroTaskId": MACRO_A}, "normal")["scopeComplete"]:
        problems.append("normal scope must be complete")
    if not macro_task_timeline({"macroTaskId": MACRO_A}, "truncated")["truncated"]["rows"]:
        problems.append("truncated scenario must report row truncation")
    summary_a = macro_task_timeline({"macroTaskId": MACRO_A}, "normal")["macroTask"]
    if (not summary_a["goal"] or not summary_a["goal"]["body"]
            or summary_a["goal"]["revision"] != 1
            or summary_a["goal"]["createdAt"] != MACRO_TASKS[MACRO_A]["createdAt"]):
        problems.append("macro task A must carry a bounded initial goal")
    if any("goal" in item for item in listed):
        problems.append("list summaries must not carry goal text")
    if macro_task_timeline({"macroTaskId": STANDALONE_GROUP}, "normal")["macroTask"]["goal"] is not None:
        problems.append("standalone groups must not carry a goal")
    if not all(isinstance(item["counts"][key], int) for item in listed
               for key in ("accepted", "failed")):
        problems.append("root outcome counts must be present on every summary")
    accepted_a = sum(1 for run_id in FIXTURES["groups"][MACRO_A]
                     if FIXTURES["runs"][run_id]["acceptedAt"] is not None)
    for item in listed:
        if item["counts"]["accepted"] > item["counts"]["roots"]:
            problems.append(f"{item['macroTaskId']}: accepted exceeds roots")
        if item["macroTaskId"] not in FIXTURES["groups"]:
            continue
        expected_unfinished = sum(FIXTURES["runs"][run_id]["state"] not in ("accepted", "cancelled", "delivered")
                                  for run_id in FIXTURES["groups"][item["macroTaskId"]])
        if item["counts"]["unfinished"] != expected_unfinished:
            problems.append(f"{item['macroTaskId']}: unfinished does not match end scope")
        expected_failed = sum(1 for run_id in FIXTURES["groups"][item["macroTaskId"]]
                              if (FIXTURES["runs"][run_id]["cancellation"] or {}).get("executionStatus") == "failed")
        if item["counts"]["failed"] != expected_failed:
            problems.append(f"{item['macroTaskId']}: failed does not match failed root turns")
    if summary_a["counts"]["accepted"] != accepted_a:
        problems.append("counts.accepted does not match the accepted members")
    if page["defaults"] != {"firstLimit": LIST_FIRST_LIMIT, "groupLimit": LIST_GROUP_LIMIT}:
        problems.append("macro task page defaults differ from the service limits")
    empty = macro_task_timeline({"macroTaskId": MACRO_EMPTY}, "normal")
    if (empty["macroTask"]["state"] != "empty" or empty["macroTask"]["matchingRuns"] != 0
            or empty["macroTask"]["counts"]["roots"] != 0 or not empty["macroTask"]["goal"]["body"]
            or any(empty[key] for key in ("rows", "spans", "events"))):
        problems.append("empty macro task must show its goal and zero members without execution markers")
    if MACRO_EMPTY not in {item["macroTaskId"] for item in preview_list_rows({}, None)}:
        problems.append("all list must include the empty macro task")
    if MACRO_EMPTY not in {item["macroTaskId"] for item in preview_list_rows({"query": "梳理归档"}, None)}:
        problems.append("text search must find the empty macro task")
    for filtered in ("active", "host", "review"):
        if MACRO_EMPTY in {item["macroTaskId"] for item in preview_list_rows({"filter": filtered}, None)}:
            problems.append(f"{filtered} filter must not include the empty macro task")
    if deletion_preview(MACRO_EMPTY)["microTaskCount"] != 0 or deletion_preview(MACRO_EMPTY)["blockerTotal"] != 0:
        problems.append("empty macro task must have a zero-member deletion preview")
    for run_id, access in (("preview-run-none-read", "read"), ("preview-run-none-write", "write")):
        view = workflow_get({"runId": run_id})
        result = next((item for item in view["artifacts"] if item["kind"] == "result"), None)
        if (view["checkout"] != "none" or view["project"]["kind"] != "folder"
                or view["workspace"]["kind"] != "none" or view["access"] != access
                or view.get("unsealedChanges", False) != (access == "write")
                or result is None or result["contentForm"] != "result-reference"
                or result["resultFile"]["path"] !=
                f"<state>/attempts/{run_id}/att-none-{access}-1/result-receipt.json"
                or any(key in result for key in ("outputCommit", "diffPath", "cumulativePatch"))
                or view["state"] != "delivered" or view["integrations"]):
            problems.append(f"{run_id}: none result must stay separate from Git delivery")
    for source, strategy in (("commits", "three-way"), ("patch", "three-way-adjusted")):
        view = workflow_get({"runId": f"preview-run-git-{source}"})
        output = next((item for item in view["artifacts"] if item["kind"] == "output"), None)
        integration_record = view["integrations"][0]
        verification = integration_record["verification"]
        if (output is None or output["integrationSource"]["kind"] != source
                or not output["sealedEvidence"]["snapshotSha256"]
                or integration_record["strategy"] != strategy or verification["version"] != 2
                or bool(verification["adjustments"]) != (source == "patch")
                or bool(verification["conflictingPaths"]) != (source == "patch")):
            problems.append(f"preview-run-git-{source}: integration source and verification drifted")
    alpha_id = f"project:{PROJECTS['alpha']['id']}"
    alpha = next(group for group in page["groups"] if group["id"] == alpha_id)
    if alpha["total"] != 10 or len(alpha["macroTasks"]) != LIST_FIRST_LIMIT or alpha["nextCursor"] is None:
        problems.append("alpha group must expose its first five rows and a continuation")
    if macro_task_page({"group": alpha_id})["groups"][0]["total"] != 10 or len(macro_task_page({"group": alpha_id})["groups"][0]["macroTasks"]) != 10:
        problems.append("group read must default to twenty rows")
    second = macro_task_page({"group": alpha_id, "before": alpha["nextCursor"]})["groups"][0]
    if len(second["macroTasks"]) != 5 or second["nextCursor"] is not None:
        problems.append("group cursor must page within its group")
    if macro_task_page({"group": alpha_id, "query": "no-such-macro-task"})["groups"] != [
            {"id": alpha_id, "project": None, "total": 0, "macroTasks": [], "nextCursor": None}]:
        problems.append("a known empty group must keep its response container")
    if not all(row["taskSummary"] == task_first_line(FIXTURES["runs"][row["runId"]]["task"])
               for row in timeline["rows"]):
        problems.append("taskSummary must be the first nonempty task line")
    standalone_rows = macro_task_timeline({"macroTaskId": STANDALONE_GROUP}, "normal")["rows"]
    if not any(row["taskSummary"] is None for row in standalone_rows):
        problems.append("the untitled Lead-owned micro task must keep a null taskSummary")
    categories = {entry["category"] for entry in FIXTURES["runs"].values() if entry["kind"] == "micro-task"}
    if categories != {"host", "active", "review", "ended"}:
        problems.append(f"fixture categories are {sorted(categories)}")
    kinds = {item["kind"] for _run_id, item in FIXTURES["markers"]}
    if set(MARKER_EVENTS) - kinds:
        problems.append(f"missing marker kinds: {sorted(set(MARKER_EVENTS) - kinds)}")
    routing_spans = [item for item in timeline["spans"] if item["kind"] == "routing"]
    statuses: set[str] = set()
    for item in routing_spans:
        decision = selection_get({"decisionId": item["decisionId"], "includeAudit": True})["decision"]
        statuses.add(decision["status"])
        router = FIXTURES["runs"][item["decisionTaskId"]]
        if router["parentRunId"] != item["runId"] or router["decisionId"] != item["decisionId"]:
            problems.append(f"{item['spanId']}: routing decision attributed to another run")
        projection = item["routing"]
        if projection.get("routingMode") not in {"fast", "review"} or {"requestedRoutingMode", "fallback"} & projection.keys():
            problems.append(f"{item['spanId']}: routing mode must follow the current frozen Router facts")
        if any(projection[key] != decision[key] for key in projection):
            problems.append(f"{item['spanId']}: decision detail differs from span projection")
        expected_result = {"completed": "ok", "failed": "failed", "cancelled": "cancelled", "needs-host": "ok"}
        if item.get("resultStatus") != expected_result[decision["status"]]:
            problems.append(f"{item['spanId']}: routing result status is inconsistent")
        if decision["reason"] == reason("router-abstained") and (item.get("error") or item.get("disposition") != "abstention"):
            problems.append("routing abstention must not project as a failure")
        policy = projection["policyCheck"]
        if set(policy) != {"hardConstraints", "userPreference"}:
            problems.append(f"{item['spanId']}: policyCheck differs from Python selection policy shape")
        if any(value is not None and (type(value) is not int or value < 0)
               for value in projection["usage"].values()):
            problems.append(f"{item['spanId']}: synthetic usage must be nonnegative")
        if projection["routingMode"] == "fast" and projection["usage"]["toolCalls"] != 0:
            problems.append(f"{item['spanId']}: fast routing must have zero tool calls")
        entries = workflow_get({"runId": item["runId"], "routingHistory": {}})["routingHistory"]["entries"]
        if not any(entry["decisionId"] == item["decisionId"] and entry["status"] == decision["status"]
                   for entry in entries):
            problems.append(f"{item['spanId']}: precise decision missing from owner routing history")
    if len(routing_spans) != 4 or statuses != {"completed", "failed", "cancelled", "needs-host"}:
        problems.append(f"routing fixtures must cover four outcomes: {sorted(statuses)}")
    history_a2 = workflow_get({"runId": "preview-run-a2", "routingHistory": {}})["routingHistory"]
    if history_a2["total"] != 2 or sum(entry["current"] for entry in history_a2["entries"]) != 1:
        problems.append("rerouting history must preserve both decisions with one current decision")
    if json.dumps(FIXTURES, sort_keys=True) != json.dumps(build_runs(), sort_keys=True):
        problems.append("routing fixture construction is not deterministic")
    snapshot = console_snapshot("normal", False)
    registry = json.loads((Path(__file__).resolve().parents[2] / "src/hey_my_buddy/protocol/reason-codes.json").read_text(encoding="utf-8"))
    problems.extend(reason_problems(snapshot, registry))
    if {"limitations"} & snapshot["capabilities"].keys():
        problems.append("capabilities must not carry the retired fixed limitations text")
    for entry in FIXTURES["runs"].values():
        view = workflow_get({"runId": entry["runId"], "includeAudit": True, "routingHistory": {}})
        problems.extend(reason_problems(view, registry))
        inquiries = message_list({"runId": entry["runId"]})
        problems.extend(reason_problems(inquiries, registry))
        for inquiry in inquiries["messages"]:
            # Match store._message_view, including its structured actor and the
            # removal of recipient, attempts and authored notes in schema 28.
            if set(inquiry) != REQUIRED_KEYS["Message"]:
                problems.append(f"{inquiry['messageId']}: message view keys drifted")
            author = inquiry.get("author")
            if (not isinstance(author, dict) or author.get("role") != "host" or set(author) != {"role"}):
                problems.append(f"{inquiry['messageId']}: message author must be a structured actor")
        if "waitReason" in view:
            problems.append(f"{entry['runId']}: retired waitReason must be absent")
        if entry["kind"] == "decision":
            problems.extend(reason_problems(decision_view(entry), registry))
    for harness, provider, model, efforts, _enabled in CATALOG:
        for buddy in snapshot["buddies"]:
            if (buddy["harness"], buddy["provider"], buddy["model"]) == (harness, provider, model) \
                    and buddy["effortRank"] != efforts.index(buddy["effort"]):
                problems.append(f"{buddy['buddyId']}: effortRank differs from the model catalog order")
    for group in FIXTURES["groups"]:
        preview = deletion_preview(group)
        problems.extend(reason_problems(preview, registry))
        values = [*preview["scope"]["artifacts"].values(), *preview["scope"]["sessions"].values(),
                  preview["scope"]["checkouts"], preview["scope"]["gitRefs"]]
        if any(value is not None and (type(value) is not int or value < 0) for value in values):
            problems.append(f"{group}: deletion scope must carry nonnegative integers or null")
        if preview["blockers"] != sorted(preview["blockers"], key=lambda item: (item["taskId"], item["reason"]["code"])):
            problems.append(f"{group}: deletion blocker ordering drifted")
        for blocker in preview["blockers"]:
            if blocker["titleSource"] == "none" and blocker["title"] is not None:
                problems.append(f"{group}: an untitled blocker must carry null")
    if not {"cancelled", "interrupted"} <= observed_row_states:
        problems.append("timelines must use cancelled and interrupted row states")
    if observed_statuses != {None, "failed", "interrupted", "delivered"}:
        problems.append(f"timeline conclusionStatus values drifted: {sorted(observed_statuses, key=str)}")
    health = snapshot["routingHealth"]
    for status, field in (("failed", "failureCount"), ("cancelled", "cancelledCount"), ("needs-host", "abstentionCount")):
        if health[field] != sum(selection_get({"decisionId": item["decisionId"]})["decision"]["status"] == status
                                for item in routing_spans):
            problems.append(f"routingHealth.{field} differs from synthetic decisions")
    if any(not isinstance(health.get(key), int) or health[key] < 0 for key in
           ("notRespondingCount", "boundsRejectedCount", "inputChangedCount")):
        problems.append("routing health must expose nonnegative synthetic wait/bounds/input statistics")

    # -- ADR-018 schema-15 fixture data ------------------------------------- #
    conclusions, partials, patched, host_paths_seen = 0, 0, False, False
    usage_sources: set[str] = set()
    unknown_usage = False
    for entry in FIXTURES["runs"].values():
        if entry["kind"] == "decision":
            continue
        view = workflow_get({"runId": entry["runId"]})
        if "cancellation" not in view or "interruption" not in view:
            problems.append(f"{entry['runId']}: micro task view must carry cancellation and interruption")
        cancellation = view.get("cancellation")
        if cancellation is not None:
            conclusions += 1
            if not isinstance(cancellation, dict) or set(cancellation) != CANCELLATION_KEYS:
                problems.append(f"{entry['runId']}: cancellation keys drifted")
            elif cancellation["executionStatus"] not in ("failed", "interrupted", "awaiting-host", "delivered"):
                problems.append(f"{entry['runId']}: cancellation must record a stopped execution outcome")
        interruption = view.get("interruption")
        if interruption is not None and (not isinstance(interruption, dict) or set(interruption) != INTERRUPTION_KEYS
                                         or not isinstance(interruption.get("eventId"), int)):
            problems.append(f"{entry['runId']}: interruption keys drifted")
        if entry["interruption"] is not None:
            timeline = macro_task_timeline({"macroTaskId": entry["group"]}, "normal") if entry["group"] in FIXTURES["groups"] else None
            if timeline is not None and not any(event["seq"] == entry["interruption"]["eventId"] and event["kind"] == "interrupt"
                                                for event in timeline["events"]):
                problems.append(f"{entry['runId']}: interruption eventId must name its interrupt event")
        turns = view["turns"]
        if len(turns) != len(entry["attempts"]):
            problems.append(f"{entry['runId']}: every attempt must keep its own turn entry")
        for item, recorded in zip(turns, reversed(entry["attempts"])):
            if item.get("tokenUsage") != recorded["usage"]:
                problems.append(f"{entry['runId']}: turn {item['turnId']} usage differs from its attempt")
            problems += token_usage_problems(f"{entry['runId']} turn {item['turnId']}",
                                             item.get("tokenUsage"))
            value = item.get("tokenUsage")
            if isinstance(value, dict) and isinstance(value.get("source"), str):
                usage_sources.add(value["source"])
            if recorded["state"] == "finished" and recorded["usage"] is None:
                unknown_usage = True
        if turns:
            problems += token_usage_problems(f"{entry['runId']} currentTurn",
                                             view["currentTurn"].get("tokenUsage"))
        problems += token_usage_problems(f"{entry['runId']} task", view["task"].get("tokenUsage"))
        selected = view["task"].get("selectedAttempt") or {}
        if turns and selected.get("tokenUsage") != view["currentTurn"].get("tokenUsage"):
            problems.append(f"{entry['runId']}: selectedAttempt usage differs from currentTurn")
        for item in view["artifacts"]:
            if item["kind"] not in ("output", "resolved-output", "partial-output"):
                continue
            if "outputCommit" in item:
                problems.append(f"{entry['runId']}: a file output exposes the retired outputCommit")
            if item["kind"] == "partial-output":
                partials += 1
                if (item["partial"], item["verified"], item["final"]) != (True, False, False):
                    problems.append(f"{entry['runId']}: {item['artifactId']} must be unverified and non-final")
                if view["finalArtifactId"] == item["artifactId"]:
                    problems.append(f"{entry['runId']}: a partial output must never be the final artifact")
            patch = item.get("cumulativePatch")
            if patch is None:
                continue
            if not isinstance(patch, dict) or set(patch) != {"baseCommit", "path", "sha256",
                                                             "changedPaths"}:
                problems.append(f"{entry['runId']}: {item['artifactId']} cumulativePatch shape drifted")
            elif patch["baseCommit"] != view["workspace"]["inputCommit"]:
                problems.append(f"{entry['runId']}: {item['artifactId']} patch base is not the workspace input")
            elif patch["changedPaths"] != item["changedPaths"] or not patch["path"] or not patch["sha256"]:
                problems.append(f"{entry['runId']}: {item['artifactId']} patch disagrees with the artifact")
            elif item["kind"] != "partial-output":
                patched = True
        for item in view["integrations"]:
            if "sourceCommit" in item:
                problems.append(f"{entry['runId']}: an integration exposes the retired sourceCommit")
            if item["strategy"] == "not-required":
                continue
            paths = item["verification"].get("hostPaths")
            if not isinstance(paths, list) or not all(isinstance(path, str) and path for path in paths):
                problems.append(f"{entry['runId']}: integration verification.hostPaths must be a string list")
            elif paths:
                host_paths_seen = True
    for label, covered in (("a terminal cancellation", conclusions),
                           ("a sealed partial output", partials), ("a patched final artifact", patched),
                           ("a non-empty verification.hostPaths", host_paths_seen),
                           ("a finished attempt with unknown usage", unknown_usage)):
        if not covered:
            problems.append(f"the fixtures must cover {label}")
    if not {"dsh-native", "codex-native", "zcode-native"} <= usage_sources:
        problems.append(f"token usage sources are {sorted(usage_sources)}")
    for run_id, expected in (("preview-run-b1-h1", "interrupted"), ("preview-run-b2", "failed")):
        cancellation = workflow_get({"runId": run_id})["cancellation"]
        if not cancellation or cancellation["executionStatus"] != expected:
            problems.append(f"{run_id}: missing the {expected} terminal cancellation")
    quota_failed = workflow_get({"runId": "preview-run-b2"})
    attempt_record = quota_failed["task"].get("selectedAttempt") or {}
    if quota_failed["status"] != "cancelled" or QUOTA_ERROR not in (attempt_record.get("error") or ""):
        problems.append("preview-run-b2 must be terminally cancelled and record the synthetic quota exhaustion")
    if not any(item["kind"] == "partial-output" for item in quota_failed["artifacts"]):
        problems.append("preview-run-b2 must carry its sealed partial output")
    if quota_failed["task"].get("providerRejection", {}).get("rejectionPhase") != "during-model":
        problems.append("preview-run-b2 must retain the midturn quota failure phase")
    rerouted = workflow_get({"runId": "preview-run-b9"})
    if ([turn["state"] for turn in rerouted["turns"]] != ["returned", "rejected"]
            or rerouted["state"] != "accepted" or rerouted["task"].get("providerRejection") is not None):
        problems.append("preview-run-b9 must preserve a rejected turn before its accepted success")
    cooled = workflow_get({"runId": "preview-run-a4"})["routing"]
    if (cooled["reason"] != reason("all-candidates-cooling", retryAt=COOLING_UNTIL)
            or len(cooled["routingBasis"]["coolingBuddies"]) != 2):
        problems.append("preview-run-a4 must freeze every cooling candidate and the earliest retry")
    multi_turn = workflow_get({"runId": "preview-run-a1"})
    if len({json.dumps(turn["tokenUsage"], sort_keys=True) for turn in multi_turn["turns"]}) != len(
            multi_turn["turns"]):
        problems.append("each turn must keep its own usage, never one session-cumulative number")

    # -- console snapshot harness rows -------------------------------------- #
    preview_snapshot = console_snapshot("normal", False)
    harnesses = preview_snapshot.get("harnesses")
    if not any(row.get("previousGroups") for row in preview_snapshot["kindEvaluations"]):
        problems.append("kind evaluations must retain a sampled earlier model group")
    if not isinstance(harnesses, list) or [row.get("harness") for row in harnesses] != ["dsh", "zcode",
                                                                                        "codex", "claude"]:
        problems.append("harnesses must list dsh, zcode, codex and claude in that order")
        harnesses = []
    for row in harnesses:
        if row.get("manualPath", "absent") is not None:
            problems.append(f"harness {row.get('harness')}: manualPath must be null")
        if type(row.get("revision")) is not int or row["revision"] < 0:
            problems.append(f"harness {row.get('harness')}: revision must be a nonnegative integer")
        if set(row) & {"quota", "quotaRouting"}:
            problems.append(f"harness {row.get('harness')}: retired quota fields remain")
        if not isinstance(row.get("providers"), list):
            problems.append(f"harness {row.get('harness')}: providers must be a list")
            continue
        for provider in row["providers"]:
            if (not isinstance(provider.get("provider"), str)
                    or type(provider.get("consecutiveRejections")) is not int
                    or provider["consecutiveRejections"] < 1
                    or provider.get("coolingUntil") is not None
                    and not isinstance(provider["coolingUntil"], str)):
                problems.append(f"harness {row.get('harness')}: malformed provider cooling")
    if len(harnesses[0]["providers"]) != 2 or harnesses[0]["providers"][0]["coolingUntil"] is None \
            or harnesses[0]["providers"][1]["coolingUntil"] is not None:
        problems.append("DSH must show one cooling and one cleared provider")
    if not harnesses[1]["providers"][0]["coolingUntil"] < OBSERVED_AT:
        problems.append("ZCode must show an expired provider cooling row")

    # -- the emitted fixture tree -------------------------------------------- #
    plan = emit_fixture_files()
    payloads = fixture_payloads()
    if payloads != fixture_payloads():
        problems.append("the emitted fixture tree is not byte-identical across builds")
    for scenario in EMIT_SCENARIOS + ("incompatible",):
        written = tuple(item["path"].split("/", 1)[1] for item in plan if item["scenario"] == scenario)
        if written != EMIT_LAYOUT[scenario]:
            problems.append(f"emitted {scenario} files are {written}")
    manifest = json.loads(payloads["manifest.json"])
    if set(manifest) != {"fixtureVersion", "source", "scenarios", "files"} \
            or manifest["fixtureVersion"] != 1 or manifest["source"] != EMIT_SOURCE \
            or manifest["scenarios"] != list(EMIT_SCENARIOS) or len(manifest["files"]) != len(plan):
        problems.append("manifest.json header differs from the documented shape")
    rejected = {item["path"]: "INVALID_RESPONSE" for item in plan if item["scenario"] == "incompatible"
                and item["manifest"]["expected"] == "rejected"}
    rejected["error/timeline-macro-a.json"] = "SERVICE_UNAVAILABLE"
    rejected["error/workflow-preview-run-a1.json"] = "SERVICE_UNAVAILABLE"
    for entry in manifest["files"]:
        code = rejected.get(entry["path"])
        if code is not None:
            if entry["expected"] != "rejected" or entry.get("expectedCode") != code:
                problems.append(f"{entry['path']}: must be rejected with {code}")
        elif entry["expected"] != "accepted" or "expectedCode" in entry:
            problems.append(f"{entry['path']}: must be an accepted fixture")
        if (entry["httpStatus"] == 503) != (entry.get("expectedCode") == "SERVICE_UNAVAILABLE"):
            problems.append(f"{entry['path']}: HTTP status and expected ApiError code disagree")
        if entry["scenario"] == "incompatible" and not entry.get("mutation"):
            problems.append(f"{entry['path']}: an incompatible fixture must document its mutation")
        request = entry.get("request")
        if not isinstance(request, dict):
            problems.append(f"{entry['path']}: every manifest entry must name its request")
        elif entry["kind"] == "macro-task-timeline":
            want = ({"macroTaskId": STANDALONE_GROUP}
                    if entry["path"].endswith("timeline-standalone.json") else
                    {"macroTaskId": {"timeline-macro-b.json": MACRO_B, "timeline-macro-c.json": MACRO_C,
                                    "timeline-macro-delivery.json": MACRO_DELIVERY,
                                    "timeline-macro-empty.json": MACRO_EMPTY,
                                    "timeline-macro-folder.json": MACRO_FOLDER, "timeline-macro-remote.json": MACRO_REMOTE,
                                    "timeline-macro-input.json": MACRO_INPUT}.get(
                        entry["path"].split("/", 1)[1], MACRO_A)})
            if request != want:
                problems.append(f"{entry['path']}: request must be {want}")
        elif entry["kind"] == "workflow-get":
            if set(request) != {"runId"} or not isinstance(request.get("runId"), str):
                problems.append(f"{entry['path']}: a workflow-get request must name exactly one runId")
            elif entry["scenario"] == "incompatible":
                if request["runId"] != "preview-run-a1":
                    problems.append(f"{entry['path']}: the mutated workflow view is preview-run-a1")
            elif f"workflow-{request['runId']}.json" != entry["path"].split("/", 1)[1]:
                problems.append(f"{entry['path']}: request runId differs from the file name")
        elif entry["kind"] in ("workflow-audit", "message-list"):
            prefix = "workflow-audit" if entry["kind"] == "workflow-audit" else "messages"
            if set(request) != {"runId"} or f"{prefix}-{request.get('runId')}.json" != entry["path"].split("/", 1)[1]:
                problems.append(f"{entry['path']}: a {entry['kind']} request must name the runId of its file")
        elif request != {}:
            problems.append(f"{entry['path']}: {entry['kind']} takes no request parameters")
    if not json.loads(payloads["truncated/timeline-macro-a.json"])["truncated"]["rows"]:
        problems.append("the emitted truncated timeline must report its truncation flags")
    if payloads["normal/console.json"] != encode_json(console_snapshot("normal", assets_ready=False)):
        problems.append("emitted console.json must be the exact console_snapshot body")
    if payloads["normal/workflow-preview-run-a1.json"] != encode_json(workflow_get({"runId": "preview-run-a1"})):
        problems.append("an emitted workflow payload must be the exact workflow_get result")
    return problems


# --------------------------------------------------------------------------- #
# Emitted fixture tree (--emit-fixtures)                                        #
# --------------------------------------------------------------------------- #
def clone(value: Any) -> Any:
    """A JSON round-trip copy, so an incompatible mutation never touches the source fixture."""
    return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))


def encode_json(value: Any) -> bytes:
    """The one emitted byte shape: UTF-8, sorted keys, two-space indent, trailing newline."""
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def emit_fixture_files() -> list[dict]:
    """Every emitted file in manifest order: scenario, path, payload and manifest row."""
    files: list[dict] = []

    def add(scenario: str, name: str, kind: str, endpoint: str, status: int, expected: str,
            value: Any, *, request: dict, expected_code: str | None = None,
            mutation: str | None = None, note: str | None = None) -> None:
        row: dict[str, Any] = {"scenario": scenario, "path": f"{scenario}/{name}", "kind": kind,
                               "endpoint": endpoint, "request": request, "httpStatus": status,
                               "expected": expected}
        if expected_code is not None:
            row["expectedCode"] = expected_code
        if mutation is not None:
            row["mutation"] = mutation
        if note is not None:
            row["note"] = note
        files.append({"scenario": scenario, "path": row["path"], "value": value, "manifest": row})

    failure = error_envelope("SERVICE_UNAVAILABLE", ERROR_SCENARIO_MESSAGE)
    timeline_endpoint = "GET /api/macro-tasks/<macroTaskId>/timeline"
    workflow_endpoint = "POST /api/command workflow_get"
    workflows = {"normal": ("preview-run-a1", "preview-run-a2", "preview-run-a4", "preview-run-b1", "preview-run-b1-h1",
                            "preview-run-b2", "preview-run-b3", "preview-run-b4", "preview-run-b5",
                            "preview-run-b6", "preview-run-b7", "preview-run-b8", "preview-run-b9", "preview-run-b10",
                            "preview-run-d1", "preview-run-d2", "preview-run-d3", "preview-run-d4",
                            "preview-run-d5", "preview-run-d5-h1", "preview-run-d5-h2", "preview-run-d6",
                            "preview-run-input-native", "preview-run-input-preflight",
                            "preview-run-none-read", "preview-run-none-write",
                            "preview-run-git-commits", "preview-run-git-patch", *REMOTE_RUNS),
                 "truncated": ("preview-run-a1",),
                 "error": ("preview-run-a1",)}
    for scenario in EMIT_SCENARIOS:
        add(scenario, "console.json", "console-snapshot", "GET /api/console", 200, "accepted",
            console_snapshot(scenario, assets_ready=False), request={})
        if scenario == "normal":
            add(scenario, "nodes-live.json", "nodes-live", "GET /api/nodes/live", 200, "accepted", nodes_live(), request={})
            add(scenario, "nodes-live-mesh.json", "nodes-live", "GET /api/nodes/live", 200, "accepted",
                nodes_live(PreviewState(multinode=True, mesh_topology=True)), request={})
            # Settings reads version facts separately from the slim snapshot.
            add(scenario, "runtime-version.json", "runtime-version", "GET /api/runtime-version",
                200, "accepted", runtime_version_report(), request={})
            # Task views let the parser check that timeline lineage matches its
            # full task records. This is internal evidence, not an HTTP route.
            records = [task_view(entry) for entry in FIXTURES["runs"].values()]
            add(scenario, "tasks.json", "lineage-records", "fixture:lineage-records",
                200, "accepted", {"runs": records, "total": len(records),
                                   "cursor": FIXTURES["head"], "nextCursor": None}, request={})
        add(scenario, "macro-tasks.json", "macro-tasks-page", "GET /api/macro-tasks", 200, "accepted",
            macro_task_page({}), request={})
        if scenario == "error":
            add(scenario, "timeline-macro-a.json", "macro-task-timeline", timeline_endpoint, 503, "rejected",
                failure, request={"macroTaskId": MACRO_A}, expected_code="SERVICE_UNAVAILABLE")
        else:
            add(scenario, "timeline-macro-a.json", "macro-task-timeline", timeline_endpoint, 200, "accepted",
                macro_task_timeline({"macroTaskId": MACRO_A}, scenario), request={"macroTaskId": MACRO_A})
        if scenario == "normal":
            add(scenario, "timeline-macro-b.json", "macro-task-timeline", timeline_endpoint, 200,
                "accepted", macro_task_timeline({"macroTaskId": MACRO_B}, scenario),
                request={"macroTaskId": MACRO_B})
            add(scenario, "timeline-macro-c.json", "macro-task-timeline", timeline_endpoint, 200,
                "accepted", macro_task_timeline({"macroTaskId": MACRO_C}, scenario),
                request={"macroTaskId": MACRO_C},
                note="Every row requires delegationAuthority, including a Lead without owned micro tasks")
            add(scenario, "timeline-macro-input.json", "macro-task-timeline", timeline_endpoint, 200,
                "accepted", macro_task_timeline({"macroTaskId": MACRO_INPUT}, scenario),
                request={"macroTaskId": MACRO_INPUT})
            for name, macro_id in (("empty", MACRO_EMPTY), ("folder", MACRO_FOLDER),
                                   ("delivery", MACRO_DELIVERY), ("remote", MACRO_REMOTE)):
                add(scenario, f"timeline-macro-{name}.json", "macro-task-timeline", timeline_endpoint, 200,
                    "accepted", macro_task_timeline({"macroTaskId": macro_id}, scenario),
                    request={"macroTaskId": macro_id})
            add(scenario, "timeline-standalone.json", "macro-task-timeline", timeline_endpoint, 200,
                "accepted", macro_task_timeline({"macroTaskId": STANDALONE_GROUP}, scenario),
                request={"macroTaskId": STANDALONE_GROUP})
        if scenario == "normal":
            # The audit read and the inquiries are read separately from the compact record.
            for run_id in ("preview-run-a1", "preview-run-a2"):
                add(scenario, f"workflow-audit-{run_id}.json", "workflow-audit",
                    "POST /api/command workflow_get includeAudit", 200, "accepted",
                    workflow_get({"runId": run_id, "includeAudit": True, "routingHistory": {"limit": 100}}),
                    request={"runId": run_id})
            for run_id in ("preview-run-a1", "preview-run-a3", "preview-run-b8", "preview-run-b9"):
                add(scenario, f"messages-{run_id}.json", "message-list", "POST /api/command message_list",
                    200, "accepted", message_list({"runId": run_id, "limit": 200}), request={"runId": run_id})
        for run_id in workflows[scenario]:
            name = f"workflow-{run_id}.json"
            if scenario == "error":
                add(scenario, name, "workflow-get", workflow_endpoint, 503, "rejected", failure,
                    request={"runId": run_id}, expected_code="SERVICE_UNAVAILABLE")
            else:
                add(scenario, name, "workflow-get", workflow_endpoint, 200, "accepted",
                    workflow_get({"runId": run_id}), request={"runId": run_id})

    # Deliberately wrong shapes for the strict frontend parser.
    normal = console_snapshot("normal", assets_ready=False)
    legacy = clone(normal)
    for key in ("routerBuddyIds", "routerRetryIntervalSeconds", "defaultRoutingMode"):
        legacy["configuration"].pop(key, None)
    legacy["configuration"]["decisionBuddyId"] = buddy_views()[0]["buddyId"]
    add("incompatible", "snapshot-legacy-single-router.json", "console-snapshot", "GET /api/console", 200,
        "rejected", legacy, request={}, expected_code="INVALID_RESPONSE",
        mutation="configuration reverted to the retired schema-13 single-Router shape: decisionBuddyId "
                 "added while routerBuddyIds, routerRetryIntervalSeconds and defaultRoutingMode were removed")
    missing_session = clone(normal)
    missing_session.pop("consoleSession", None)
    add("incompatible", "snapshot-missing-session.json", "console-snapshot", "GET /api/console", 200,
        "rejected", missing_session, request={}, expected_code="INVALID_RESPONSE",
        mutation="consoleSession removed, so the snapshot cannot describe the console session")
    missing_tasks = clone(normal)
    missing_tasks.pop("tasks", None)
    add("incompatible", "snapshot-missing-tasks.json", "console-snapshot", "GET /api/console", 200,
        "rejected", missing_tasks, request={}, expected_code="INVALID_RESPONSE",
        mutation="tasks removed, leaving the slim snapshot without the server's board-wide pending count")
    missing_state = clone(workflow_get({"runId": "preview-run-a1"}))
    missing_state.pop("state", None)
    add("incompatible", "workflow-missing-state.json", "workflow-get", workflow_endpoint, 200,
        "rejected", missing_state, request={"runId": "preview-run-a1"}, expected_code="INVALID_RESPONSE",
        mutation="state removed from the micro task workflow view")

    order = {scenario: index for index, scenario in enumerate(EMIT_SCENARIOS + ("incompatible",))}
    files.sort(key=lambda item: (order[item["scenario"]], item["path"]))
    return files


def fixture_payloads() -> dict[str, bytes]:
    """The complete emitted tree as relative path -> exact bytes, ``manifest.json`` included."""
    files = emit_fixture_files()
    payloads = {item["path"]: encode_json(item["value"]) for item in files}
    payloads["manifest.json"] = encode_json({"fixtureVersion": 1, "source": EMIT_SOURCE,
                                             "scenarios": list(EMIT_SCENARIOS),
                                             "files": [item["manifest"] for item in files]})
    return payloads


def emit_fixtures(directory: Path) -> int:
    """Write the deterministic fixture tree; nonzero only on an OS error."""
    root = Path(directory)
    payloads = fixture_payloads()
    try:
        for name, body in payloads.items():
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
    except OSError as error:
        print(f"cannot write the fixture tree under {root}: {error}", file=sys.stderr)
        return 1
    print(f"emitted {len(payloads)} fixture files under {root}")
    return 0


# --------------------------------------------------------------------------- #
# Modes                                                                         #
# --------------------------------------------------------------------------- #
def print_banner(server: PreviewHTTPServer, assets: Path) -> None:
    print("=" * 78)
    print("SYNTHETIC PREVIEW ONLY — not a hey-my-buddy board; no daemon, Worker, model call or")
    print("production connection. Every /api/ response is fixture data labelled by the")
    print(f"{PREVIEW_HEADER}: {PREVIEW_VALUE} response header.")
    print("=" * 78)
    print(f"scenario:  {server.scenario}")
    print(f"assets:    {assets} (index.html: {'found' if (assets / 'index.html').is_file() else 'MISSING'})")
    print(f"base URL:  http://127.0.0.1:{server.server_address[1]}/")
    print("endpoints:")
    for line in endpoint_lines(server.server_address[1]):
        print(f"  {line}")
    print("fixture groups:")
    for group in FIXTURES["groups"]:
        summary = macro_task_summary(group, set(FIXTURES["groups"][group]))
        members = summary["counts"]["roots"]
        print(f"  {group}  state={summary['state']} members={members} project={summary['project']['label']}")
    print("session fixtures (taskId / attemptId):")
    for label, pair in (("Codex, ended, >100 events", SESSION_LONG),
                        ("Claude Code, running, later after polls append", SESSION_RUNNING),
                        ("DSH Router decision", SESSION_ROUTER),
                        ("Codex review Router abstention", SESSION_ROUTER_REVIEW),
                        ("Claude Code read and search", SESSION_CLAUDE),
                        ("ZCode with inputs", SESSION_ZCODE),
                        ("ZCode old turn without inputs", SESSION_ZCODE_OLD),
                        ("DSH question and answer", SESSION_DSH)):
        print(f"  {pair[0]} / {pair[1]}  {label}")
    for pair, (_status, code, _reason, _message) in SESSION_ERRORS.items():
        print(f"  {pair[0]} / {pair[1]}  {code}")
    print("deletion and cooldown clearing change synthetic memory only; other writes are refused; Ctrl-C stops the preview.")


def run_server(assets: Path, scenario: str, port: int, verbose: bool) -> int:
    try:
        server = PreviewHTTPServer(("127.0.0.1", port), assets=assets, scenario=scenario,
                                   verbose=verbose)
    except OSError as error:
        print(f"cannot bind 127.0.0.1:{port}: {error}", file=sys.stderr)
        return 1
    print_banner(server, assets)

    def stop(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\npreview stopped by interrupt (Ctrl-C/SIGTERM)")
    finally:
        server.shutdown()
        server.server_close()
    print(f"preview stopped; 127.0.0.1:{server.server_address[1]} released")
    return 0


def smoke(assets: Path, scenario: str) -> int:
    """Start on an ephemeral port, read the surface back with stdlib urllib, stop."""
    server = PreviewHTTPServer(("127.0.0.1", 0), assets=assets, scenario=scenario, verbose=False)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    failures: list[str] = []
    smoke_run = FIXTURES["groups"][MACRO_A][0]

    def call(method: str, path: str, *, payload: dict | None = None) -> tuple[int, dict, dict]:
        headers = {"X-Hey-My-Buddy-CSRF": SYNTHETIC_CSRF, "Origin": base, "Content-Type": "application/json"}
        request = urllib.request.Request(base + path, method=method, headers=headers)
        if payload is not None:
            request.data = json.dumps(payload).encode()
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                raw, status, response_headers = response.read(), response.status, dict(response.headers)
        except urllib.error.HTTPError as error:
            raw, status, response_headers = error.read(), error.code, dict(error.headers)
        try:
            return status, json.loads(raw), response_headers
        except ValueError:
            return status, {}, response_headers

    def check(name: str, condition: bool, detail: str = "") -> None:
        print(f"  {'PASS' if condition else 'FAIL'}  {name}{'' if condition else ' · ' + detail}")
        if not condition:
            failures.append(name)

    try:
        status, _body, headers = call("GET", "/")
        check("GET / serves an index or labeled setup page", status in (200, 503), f"status={status}")
        check("synthetic label header", headers.get(PREVIEW_HEADER) == PREVIEW_VALUE)
        status, snapshot, _headers = call("GET", "/api/console")
        check("GET /api/console", status == 200 and snapshot.get("csrfToken") == SYNTHETIC_CSRF
              and snapshot["consoleSession"]["id"] == SYNTHETIC_SESSION_ID, f"status={status}")
        check("slim snapshot carries the board-wide pending count",
              snapshot.get("tasks") == {"pendingCount": pending_root_count()},
              str(snapshot.get("tasks")))
        status, _records, _headers = call("GET", "/api/tasks")
        check("removed GET /api/tasks returns 404", status == 404, f"status={status}")
        status, version, _headers = call("GET", "/api/runtime-version")
        check("GET /api/runtime-version serves the version facts", status == 200
              and version.get("running", {}).get("mode") == "runtime"
              and version.get("installed", {}).get("softwareVersion") == "0.0.0", f"status={status}")
        status, page, _headers = call("GET", "/api/macro-tasks")
        # Expected groups come from the same rows the server pages, so each
        # scenario's own fixtures decide the shape, not one scenario's numbers.
        expected_totals: dict[str, int] = {}
        for row in preview_list_rows({}, None):
            identity = f"project:{row['project']['id']}"
            expected_totals[identity] = expected_totals.get(identity, 0) + 1
        served_totals = {group["id"]: group["total"] for group in page.get("groups", [])}
        check("GET /api/macro-tasks", status == 200 and served_totals == expected_totals
              and page["cursor"] == FIXTURES["head"] and page["changed"] is False,
              f"status={status} served={served_totals} expected={expected_totals}")
        status, timeline, _headers = call("GET", f"/api/macro-tasks/{MACRO_A}/timeline")
        if scenario == "error":
            check("timeline fails closed in error scenario", status == 503
                  and timeline.get("error", {}).get("code") == "SERVICE_UNAVAILABLE", f"status={status}")
        else:
            check("GET /api/macro-tasks/<id>/timeline", status == 200 and timeline["observedAt"] == OBSERVED_AT,
                  f"status={status}")
            check("truncated scenario reports truncation",
                  (scenario == "truncated") == bool(timeline["truncated"]["rows"]),
                  str(timeline["truncated"]))
        biggest = max((gap[1] - gap[0] for gap in idle_gaps(MACRO_A if scenario == "readme" else MACRO_B)), default=timedelta())
        minimum_idle = timedelta(minutes=20 if scenario == "readme" else 30)
        check("truly idle gap exceeds scenario minimum", biggest > minimum_idle, f"biggest={biggest}")
        status, task, _headers = call("GET", f"/api/tasks/{smoke_run}")
        check("GET /api/tasks/<id>", status == 200 and task.get("runId") == smoke_run,
              f"status={status}")
        encoded_group = MACRO_A if scenario == "readme" else STANDALONE_GROUP
        status, _, _headers = call(
            "GET", f"/api/macro-tasks/{urllib.parse.quote(encoded_group, safe='')}/timeline")
        expected = 503 if scenario == "error" else 200
        check("encoded timeline identifier", status == expected, f"status={status}")
        status, result, _headers = call("POST", "/api/command", payload={"operation": "workflow_get",
                                                               "params": {"runId": smoke_run}})
        if scenario == "error":
            check("workflow_get fails closed", status == 503, f"status={status}")
        else:
            check("POST workflow_get is read-only", status == 200 and result["result"]["microTask"]["task"] == FIXTURES["runs"][smoke_run]["task"],
                  f"status={status}")
        status, denied, _headers = call("POST", "/api/command", payload={"operation": "workflow_cancel",
                                                               "params": {"runId": smoke_run}})
        check("removed Host operation is METHOD_NOT_FOUND", status == 404
              and denied["error"]["code"] == "METHOD_NOT_FOUND", f"status={status}")
        for action in ("pause", "resume", "end"):
            operation = "macro_task_" + action
            params = {"macroTaskId": MACRO_A, "commandId": "synthetic-" + action}
            status, envelope, _headers = call("POST", "/api/command", payload={"operation": operation, "params": params})
            reply = envelope.get("result", {})
            expected_keys = {"macroTaskId", "duplicate"}
            check(operation + " returns a synthetic control reply", status == 200
                  and set(reply) == expected_keys
                  and reply["macroTaskId"] == MACRO_A and reply["duplicate"] is False, f"status={status}")
            status, envelope, _headers = call("POST", "/api/command", payload={"operation": operation, "params": params})
            check(operation + " replays its receipt", status == 200
                  and envelope.get("result") == {**reply, "duplicate": True}, f"status={status}")
            status, _, _headers = call("POST", "/api/command", payload={
                "operation": operation, "params": {**params, "macroTaskId": "invalid"}})
            check(operation + " validates its identifiers", status == 400, f"status={status}")
        if scenario != "error":
            check("timeline rows carry the 0.15.1 taskSummary", any(
                row.get("taskSummary") for row in timeline.get("rows", [])))
        status, unknown, _headers = call("POST", "/api/command", payload={"operation": "nope", "params": {}})
        check("unknown operation is METHOD_NOT_FOUND", status == 404
              and unknown["error"]["code"] == "METHOD_NOT_FOUND", f"status={status}")
        status, _missing, _headers = call(
            "GET", "/api/macro-tasks/macro-ffffffff-ffff-4fff-8fff-ffffffffffff/timeline")
        check("unknown macro task is 404", status == 404, f"status={status}")
    finally:
        server.shutdown()
        server.server_close()
    print(f"preview smoke: {len(failures)} failure(s) with scenario={scenario}")
    return 1 if failures else 0


def prepare_assets(value: str | None) -> Path:
    if not value:
        raise SystemExit("--assets ABS_PATH is required (for example src/hey_my_buddy/console/assets)")
    assets = Path(value).resolve()
    if not assets.is_dir():
        raise SystemExit(f"assets directory does not exist: {assets}")
    return assets


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", line_buffering=True)  # the banner must reach a log immediately
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(
        description="Deterministic synthetic preview server for the work-macro-task timeline UI.",
        epilog="All data is synthetic; no board, daemon, Worker, model call or production connection is used.")
    parser.add_argument("--assets", help="absolute path of the built console assets directory")
    parser.add_argument("--scenario", choices=SCENARIOS, default="normal")
    parser.add_argument("--language", choices=("en", "zh"), default="en",
                        help="language of authored data in the readme scenario")
    parser.add_argument("--port", type=int, default=0, help="0 binds an ephemeral loopback port (default)")
    parser.add_argument("--palette", action="store_true", help="add a macro task with twelve synthetic buddies for colour review")
    parser.add_argument("--verbose", action="store_true", help="enable access logging (off by default)")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="run the fixture self-checks and exit")
    modes.add_argument("--smoke", action="store_true", help="start, read back with urllib, and exit")
    modes.add_argument("--emit-fixtures", metavar="DIR",
                       help="write the deterministic fixture tree under DIR and exit (no --assets needed)")
    args = parser.parse_args(argv)

    if args.check:
        problems = validate_fixtures()
        for problem in problems:
            print(f"CHECK FAIL  {problem}")
        if problems:
            return 1
        biggest = max((gap[1] - gap[0] for gap in idle_gaps(MACRO_B)), default=timedelta())
        print(f"CHECK OK  shapes stable · idle gap {biggest} · fixtures deterministic · "
              f"{len(FIXTURES['runs'])} runs / {len(FIXTURES['groups'])} groups · "
              f"{len(harness_rows())} harnesses")
        return 0

    if args.emit_fixtures is not None:
        if not args.emit_fixtures.strip():
            print("--emit-fixtures requires a nonempty DIR", file=sys.stderr)
            return 2
        return emit_fixtures(Path(args.emit_fixtures))

    if args.scenario == "readme":
        from readme_console_scene import configure
        configure(sys.modules[__name__], args.language)

    assets = prepare_assets(args.assets)
    if args.smoke:
        return smoke(assets, args.scenario)
    return run_server(assets, args.scenario, args.port, args.verbose)


if __name__ == "__main__":
    sys.exit(main())
