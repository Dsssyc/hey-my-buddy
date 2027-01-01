#!/usr/bin/env python3
"""Generate schema-30 upgrade-floor stock using the frozen released floor source.

No product installation, daemon, native harness or model is started. The base
named service operations and current store writers run in process; native
discovery, execution receipts and absent-process evidence are synthetic. All work directories are retained. The export includes
fixed Git objects, workspace sidecars and the hash preimages needed for private
path binding. Tests restore that text stock; they never execute this generator.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import importlib.util
import importlib.metadata
import itertools
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import uuid

FLOOR_COMMIT = "4de1dd9478980e924a4a86b2c50aaca33e33b79d"
FLOOR_VERSION = "0.54.1"
FLOOR_SCHEMA = 30
# An existing five-file repository commit keeps workspace capture bounded.
# This is the workspace input, never the source used to create the database.
WORKSPACE_INPUT = "122ec20edcdeb97cc655ae3993c402c2c9c966a3"
SCHEMA33_WRITER_COMMIT = "e3459d8a3b03c06d2af192382a788e051ced9a64"
SCHEMA36_STATISTICS_COMMIT = "de833698f8a59e6ff0cba6b01c4a98ee8bd20594"
SCHEMA36_STATISTICS_PATH = "src/hey_my_buddy/blackboard/routing/statistics.py"
SCHEMA36_MAINTENANCE_PATH = "src/hey_my_buddy/blackboard/routing/maintenance_data.py"
# The historical writer of every helper-retirement stock row: the last Schema 41
# mainline commit (0.69.11). No row in these supplements is hand-written SQL.
HELPER_WRITER_COMMIT = "64cf3f323918407a67746ea8ccda69c0fdd6a91c"
HELPER_WRITER_VERSION = "0.69.11"
HELPER_STOCK_SCHEMA = 41
HELPER_AT = "2026-02-01T00:00:00.000Z"
HELPER_NONCE = "fixture-helper-writer-nonce-00000000"
HELPER_BUDDY = "codex / openai / fixture-alpha / high"
AT = "2026-01-01T00:00:00.000Z"
PROFILES = ["codex:openai:fixture-alpha:high", "codex:openai:fixture-beta:high"]
THIRD_CANDIDATE = "codex:openai:fixture-gamma:high"
FIXTURE_ROOT_TOKEN = "__hmb_fixture_root_6e21f754c8724c12a88250e88a0dd503__"


def json_text(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def run(argv, **kwargs):
    subprocess.run(argv, check=True, **kwargs)


def private_environment(work):
    # Drop every inherited product binding, plus provider/harness credentials.
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("HMB_", "BUDDY_", "OPENAI_", "ANTHROPIC_", "DEEPSEEK_", "ZAI_", "CODEX_", "CLAUDE_", "C2_", "GIT_"))
           and key not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "PYTHONPATH"}}
    env.update(HMB_STATE_DIR=str(work / "state"), HMB_RUNTIME_ROOT=str(work / "runtime"),
               HMB_DEV_SOURCE="1", HMB_DEBUG="1", UV_CACHE_DIR=str(work.parent / "uv-cache"),
               UV_PYTHON_DOWNLOADS="never", PYTHONDONTWRITEBYTECODE="1", TMPDIR=str(work / "scratch"))
    return env


def generate(args):
    root = Path(__file__).resolve().parents[1]
    retained = args.work_dir.resolve()
    if not retained.is_relative_to(root / "tmp"):
        raise ValueError("work-dir must be a new directory inside this checkout's ignored tmp/")
    if retained.exists():
        raise ValueError("work-dir must not already exist")
    retained.parent.mkdir(parents=True, exist_ok=True)
    # Frozen writers include source paths in IDs, refs and Git commit messages.
    # Generate at one private canonical path, then retain the whole work tree
    # at the caller's fresh destination. Each run still starts from empty stock.
    work = retained.parent / ".upgrade-fixture-generation-active"
    work.mkdir(exist_ok=False)
    try:
        generate_in_canonical_slot(args, root, work)
    finally:
        work.rename(retained)


def generate_in_canonical_slot(args, root, work):
    (work / "scratch").mkdir()
    (work / "home").mkdir(mode=0o700)
    source = work / "base"
    source.mkdir()
    archive = work / "base.tar"
    with archive.open("wb") as stream:
        run(["git", "archive", FLOOR_COMMIT], cwd=root, stdout=stream)
    with tarfile.open(archive) as stream:
        stream.extractall(source, filter="data")
    env = private_environment(work)
    env.update(HOME=str(work / "home"), CODEX_HOME=str(work / "home/codex"),
               CLAUDE_CONFIG_DIR=str(work / "home/claude"), DSH_HOME=str(work / "home/dsh"),
               ZCODE_DATA_BASE_DIR=str(work / "home/zcode"), XDG_CONFIG_HOME=str(work / "home/config"),
               XDG_DATA_HOME=str(work / "home/data"), XDG_CACHE_HOME=str(work / "home/cache"))
    if args.python is None:
        run(["uv", "sync", "--frozen", "--no-install-project", "--link-mode", "copy",
             *(["--offline"] if args.offline else []), "--project", str(source)], cwd=root, env=env)
    # Import an existing commit into a private detached repository. No branch
    # or tag is created/moved; the allocated repository is read only.
    repo = work / "repository"
    run(["git", "init", "--quiet", str(repo)], env=env)
    run(["git", "-C", str(repo), "fetch", "--quiet", "--no-tags", str(root), WORKSPACE_INPUT], env=env)
    (repo / ".git/HEAD").write_bytes((WORKSPACE_INPUT + "\n").encode("utf-8"))
    run(["git", "-C", str(repo), "read-tree", WORKSPACE_INPUT], env=env)
    run(["git", "-C", str(repo), "checkout-index", "--all"], env=env)
    for label in ("delivered", "accepted", "failed", "cancelled",
                  "partial-failed", "partial-interrupted", "rejected-turn", "rejected-seal"):
        run(["git", "-C", str(repo), "worktree", "add", "--quiet", "--detach",
             str(work / "workspaces" / label), WORKSPACE_INPUT], env=env)
    env["PYTHONPATH"] = str(source / "src")
    interpreter = [str(args.python.absolute())] if args.python else ["uv", "run", "--no-sync", "--project", str(source), "python"]
    run([*interpreter, str(Path(__file__).resolve()),
         "--populate", "--work-dir", str(work), "--output-dir", str(args.output_dir.resolve()),
         *(["--python", str(args.python.absolute())] if args.python else []),
         *(["--cleanup-stock-for", str(args.cleanup_stock_for.resolve())] if args.cleanup_stock_for else []),
         *(["--reservation-stock-for", str(args.reservation_stock_for.resolve())] if args.reservation_stock_for else []),
         *(["--delivered-stock-for", str(args.delivered_stock_for.resolve())] if args.delivered_stock_for else []),
         *(["--workspace-growth-stock-for", str(args.workspace_growth_stock_for.resolve())]
           if args.workspace_growth_stock_for else [])], cwd=root, env=env)
    if args.workspace_growth_stock_for:
        # The released writer has finished and its base export is closed. Run
        # only the three frozen historical steps in this private generated board.
        from hey_my_buddy.blackboard.store import schema_30_31, schema_31_32, schema_32_33
        with sqlite3.connect(work / "state/board.sqlite3") as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=OFF")
            for step in (schema_30_31.upgrade, schema_31_32.upgrade, schema_32_33.upgrade):
                step(connection)
            if connection.execute("PRAGMA foreign_key_check").fetchall():
                raise ValueError("Generated schema-33 board has broken foreign keys")
        archived = work / "schema33-source"
        archived.mkdir()
        with (work / "schema33.tar").open("wb") as stream:
            run(["git", "archive", SCHEMA33_WRITER_COMMIT], cwd=root, stdout=stream)
        with tarfile.open(work / "schema33.tar") as stream:
            stream.extractall(archived, filter="data")
        schema33_env = dict(env, PYTHONPATH=str(archived / "src"))
        run([*interpreter, str(Path(__file__).resolve()), "--populate-schema33",
             "--work-dir", str(work), "--output-dir", str(args.output_dir.resolve()),
             "--workspace-growth-stock-for", str(args.workspace_growth_stock_for.resolve())],
            cwd=root, env=schema33_env)


def bind_floor_stock(fixed_sql, written_sql, stock):
    """Derive supplemental identities from the corresponding fixed floor rows."""
    with ExitStack() as stack:
        fixed = sqlite3.connect(':memory:')
        written = sqlite3.connect(':memory:')
        stack.callback(fixed.close)
        stack.callback(written.close)
        fixed.row_factory = written.row_factory = sqlite3.Row
        fixed.executescript(fixed_sql)
        written.executescript(written_sql)
        bindings = {}
        def compare(old, new):
            if isinstance(old, dict) and isinstance(new, dict):
                for key in old.keys() & new.keys():
                    compare(old[key], new[key])
            elif isinstance(old, list) and isinstance(new, list):
                for before, after in zip(old, new):
                    compare(before, after)
            elif isinstance(old, str) and isinstance(new, str) and old != new:
                if new in bindings and bindings[new] != old:
                    raise ValueError('Ambiguous floor identity binding')
                bindings[new] = old
        for (table,) in fixed.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
            before = list(fixed.execute(f'SELECT rowid,* FROM "{table}" ORDER BY rowid'))
            after = list(written.execute(f'SELECT rowid,* FROM "{table}" ORDER BY rowid'))
            if len(before) != len(after):
                raise ValueError('Floor writer changed stock row counts')
            for old, new in zip(before, after):
                for name in old.keys():
                    left, right = old[name], new[name]
                    if name.endswith('_json') and isinstance(left, str) and isinstance(right, str):
                        compare(json.loads(left), json.loads(right))
                    else:
                        compare(left, right)
        def bind(value):
            if isinstance(value, dict):
                return {key: bind(item) for key, item in value.items()}
            if isinstance(value, list):
                return [bind(item) for item in value]
            if isinstance(value, str):
                if value in bindings:
                    return bindings[value]
                return re.sub(r'ws-[0-9a-f]{32}|[0-9a-f]{64}', lambda match: bindings.get(match[0], match[0]), value)
            return value
        return {table: [{name: json_text(bind(json.loads(value)))
                        if name.endswith('_json') and isinstance(value, str) else bind(value)
                        for name, value in row.items()} for row in rows]
                for table, rows in stock.items()}


def insert_stock(connection, stock):
    statements = []
    for table, rows in stock.items():
        for row in rows:
            columns = ','.join('"' + name + '"' for name in row)
            values = ','.join(connection.execute('SELECT quote(?)', (value,)).fetchone()[0] for value in row.values())
            statements.append(f'INSERT INTO "{table}"({columns}) VALUES({values});')
    return '\n'.join(statements) + '\n'


def bind_cleanup_stock(fixed_sql, written_sql, journal):
    stock = bind_floor_stock(fixed_sql, written_sql, {'workspace_cleanup_plans': [journal]})
    with sqlite3.connect(':memory:') as connection:
        return ('-- Interrupted journal from the 0.54.1 floor writers; identities rebound to the fixed floor stock.\n'
                '-- This scenario precedes the independent in-progress macro deletion. Sealed content stays untouched.\n'
                'DELETE FROM macro_task_deletions;\n' + insert_stock(connection, stock))


def populate(args):
    # Import the frozen base package explicitly, never the changing checkout.
    work = args.work_dir.resolve()
    source = work / "base"
    package = importlib.util.spec_from_file_location("hey_my_buddy", source / "src/hey_my_buddy/__init__.py",
                submodule_search_locations=[str(source / "src/hey_my_buddy")])
    module = importlib.util.module_from_spec(package)
    sys.modules["hey_my_buddy"] = module
    package.loader.exec_module(module)
    from unittest.mock import patch
    from hey_my_buddy.blackboard.store import db as db_module
    from hey_my_buddy.blackboard.service import harness_health as health_module
    from hey_my_buddy.buddy.harnesses.codex.adapter import CodexAdapter
    from hey_my_buddy.buddy.harnesses import inquiry_bridge
    from hey_my_buddy.buddy.harnesses.inquiry_bridge import InquiryBridge
    from hey_my_buddy.blackboard.service.service import BoardService, call_operation
    from hey_my_buddy.blackboard.service.live_registry import LiveRegistry
    from hey_my_buddy.blackboard.store.store import BoardStore
    from hey_my_buddy.blackboard.catalog import catalog_store, catalog as catalog_module
    from hey_my_buddy.blackboard.routing import quota_routing
    from hey_my_buddy.blackboard.tasks import workspace, workspace_identity, macro_task_deletion, reminders
    from hey_my_buddy.protocol.execution import (RECEIPT, execution_directory, fsync_json,
                                                 read_execution_receipt, receipt_reference)
    from hey_my_buddy.private_dirs import ensure_private_dir
    from hey_my_buddy.protocol.tool_evidence import ToolEventEvidence
    from hey_my_buddy.buddy.harnesses.session_record import SessionRecord
    from hey_my_buddy.protocol.session_content import MessageChunk, TextContent
    from hey_my_buddy.errors import BoardError

    assert Path(db_module.__file__).resolve() == source / "src/hey_my_buddy/blackboard/store/db.py"
    assert db_module.SCHEMA_VERSION == FLOOR_SCHEMA
    # Historical source label: keep the released stock bytes unchanged.
    catalog = {"source": "fixture:upgrade-base", "harnessVersion": "fixture-only",
               "providerVersion": "fixture-provider-version",
               "discoveredAt": AT, "discoveries": [{"harness": "codex", "status": "complete", "accountStatus": "confirmed"}],
               "providers": [{"harness": "codex", "provider": "openai", "efforts": ["high"],
                              "models": [{"id": "fixture-alpha", "efforts": ["high"]},
                                         {"id": "fixture-beta", "efforts": ["high"]},
                                         {"id": "fixture-gamma", "efforts": ["high"]}]}]}
    catalog_file = work / "catalog.json"
    catalog_file.write_bytes((json_text(catalog) + "\n").encode("utf-8"))
    os.environ["HMB_MODEL_CATALOG_FILE"] = str(catalog_file)
    operations = []
    ids = {}
    task_only_stock = {}
    inquiry_stock = {}
    counter = itertools.count(1)
    preimages = {}
    native_sha256 = hashlib.sha256

    def recorded_sha256(data=b"", **kwargs):
        # Observe the real base digest; do not alter any hash or its validation.
        result = native_sha256(data, **kwargs)
        caller = sys._getframe(1)
        ascii_json = caller.f_globals.get("__name__") in {"hey_my_buddy.blackboard.tasks.workspace", "hey_my_buddy.blackboard.tasks.workspace_identity"}
        preimages[result.hexdigest()] = (bytes(data).decode("utf-8"), ascii_json)
        return result

    def fixture_identity(path):
        # The released identity includes the directory inode. Use a fixed
        # synthetic inode while generating stock; load_fixture rebinds every
        # identity to the restored directory's real path and inode.
        directory = Path(path).resolve(strict=True)
        fixture_path = str(directory).replace(str(work), FIXTURE_ROOT_TOKEN)
        payload = json.dumps([fixture_path, 0], sort_keys=True,
                             separators=(",", ":"), ensure_ascii=True).encode()
        return hashlib.sha256(payload).hexdigest()

    @contextmanager
    def retained_directory(*, prefix="tmp", suffix="", dir=None, **kwargs):
        yield tempfile.mkdtemp(prefix=prefix, suffix=suffix, dir=dir or work / "scratch")

    with ExitStack() as stack:
        # Base workspace operations allocate private indexes. Retain them as the
        # task requires; no temporary-directory cleanup is performed.
        stack.enter_context(patch("tempfile.TemporaryDirectory", retained_directory))
        hashing = stack.enter_context(ExitStack())
        hashing.enter_context(patch.object(hashlib, "sha256", recorded_sha256))
        stack.enter_context(patch.object(workspace_identity, "stable_identity", fixture_identity))
        # Stable fake secrets and IDs are inputs to the base public operations.
        stack.enter_context(patch("uuid.uuid4", side_effect=lambda: uuid.UUID(int=next(counter))))
        stack.enter_context(patch("secrets.token_hex", side_effect=lambda n=32: "ab" * n))
        stack.enter_context(patch.object(db_module, "utc_now", return_value=AT))
        stack.enter_context(patch.object(health_module, "utc_now", return_value=AT))
        stack.enter_context(patch.object(health_module, "_later", return_value="2026-01-01T01:00:00.000Z"))
        stack.enter_context(patch.object(inquiry_bridge, "_now", return_value=AT))
        # Replace external native discovery only. The base health/catalog writers,
        # validators and certificate lookup remain the real implementations.
        stack.enter_context(patch.object(health_module, "_snapshot", side_effect=lambda name, manual, environment:
            {"harness": name, "manualPath": None, "managerRecords": [], "candidates": [], "fixture": True}))
        stack.enter_context(patch.object(health_module, "_discover", side_effect=lambda name, manual, environment, *, state_dir:
            {"harness": name, "status": "ready", "available": True, "version": "0.157.0",
             "command": ["fixture-" + name], "accountStatus": "confirmed", "fixture": True}))
        stack.enter_context(patch.object(CodexAdapter, "discover_models", return_value=catalog))
        stack.enter_context(patch("hey_my_buddy.buddy.harnesses.codex.account_probe.read", return_value=None))
        clock = [AT]
        store = BoardStore(work / "state", clock=lambda: clock[0])
        store.initialize()
        service = BoardService(store, token="fixture-service-token", control={},
                               on_stop=lambda p: p, on_restart=lambda p: p, live_registry=LiveRegistry())
        service.register_console_authority("fixture-console", "f" * 24)

        def call(name, params, *, human=False):
            print("operation:", name, params.get("requestId", params.get("runId", "")), flush=True)
            authority = {"consoleAuthority": {"sessionId": "fixture-console"}} if human else {}
            result = call_operation(service, name, {**params, **authority})
            operations.append({"operation": name, "params": params, "response": result})
            return result

        def internal_call(name, params):
            result = getattr(store.workflow, name)(params)
            operations.append({"operation": "workflow." + name, "params": params, "response": result})
            return result

        def publish(**changes):
            label = "publish-" + str(len(operations))
            return call("user_policy_publish", {"commandId": label, **changes}, human=True)

        def admit(nonce, task_id):
            response = service.admit_execution(nonce, task_id=task_id)
            assert response.get("claim") is not None, response
            operations.append({"operation": "service.admit_execution", "params": {"nonce": nonce, "taskId": task_id},
                               "response": {"reason": response.get("reason")}})
            return response["claim"]

        def report(claim, nonce, *, status, result, error=None, signal=None, log_paths=None):
            attempt = claim["attempt"]
            if claim.get("turn") is not None:
                result = {"workspaceManifest": claim["turn"]["input"]["executionWorkspace"], **result}
            directory = execution_directory(claim, work / "state")
            ensure_private_dir(directory)
            for path in (log_paths or {}).values():
                Path(path).write_text("Synthetic execution log; no native execution.\n", encoding="utf-8")
            fsync_json(directory / RECEIPT, {"taskId": claim["task"]["taskId"],
                "attemptId": attempt["attemptId"], "generation": attempt["generation"], "createdAt": AT,
                "report": {"status": status, "shutdownConfirmed": True,
                           "exitCode": 0 if status == "ok" else 1, "result": result,
                           **({"signal": signal} if signal is not None else {}),
                           **({"logPaths": log_paths} if log_paths is not None else {}),
                           **({"error": error} if error is not None else {})}})
            if claim["sessionRecordPath"] is not None:
                record = SessionRecord(Path(claim["sessionRecordPath"]), attempt["attemptId"])
                record.append(MessageChunk(session_update="agent_message_chunk",
                    content=TextContent(text="Synthetic fixture display record; no native execution.")))
                record.close()
                assert record.failure is None, record.failure
            recorded_sha256((directory / RECEIPT).read_bytes())
            call("execution_result", {"attemptId": attempt["attemptId"],
                "generation": attempt["generation"], "nonce": nonce, "receipt": receipt_reference(directory)})
            # The base first receives the file, then imports it after the
            # execution boundary is confirmed stopped. This fixture starts no
            # execution, so supply synthetic stop evidence to its real finalizer.
            receipt = read_execution_receipt(directory)
            settled = store.finalize_execution_receipt(attempt["attemptId"], receipt,
                {"kind": "process-reaped", "native": "receipt"})
            operations.append({"operation": "store.finalize_execution_receipt",
                "params": {"attemptId": attempt["attemptId"], "stopEvidence": {"kind": "process-reaped", "native": "receipt"}},
                "response": settled})
            return settled

        def completed_record(claim, label):
            attempt, turn = claim["attempt"], claim["turn"]
            record = {"version": 1, "taskId": claim["task"]["taskId"], "attemptId": attempt["attemptId"],
                    "generation": attempt["generation"], "turnId": turn["turnId"], "resumeMode": turn["resumeMode"],
                    "previousSessionId": turn["input"]["previousSessionId"], "sessionId": "fixture-session-" + label,
                    "promptSha256": "a" * 64, "inputSha256": turn["inputSha256"],
                    "outcome": {"disposition": "completed", "summary": "模拟结果：无模型执行。", "remaining": [],
                                "decisions": [], "artifacts": [], "request": None},
                    "provenance": {"harness": "codex", "turnEnd": "completed", "outputSchemaValidated": True,
                                   "finalMessageCompleted": True, "nativeTurnStarted": True, "nativeTurnCompleted": True,
                                   "nativeThreadId": "fixture-session-" + label, "nativeTurnId": "fixture-turn-" + label,
                                   "finalItemId": "fixture-item", "eventSeq": 2}}
            return record

        def answer_router(claim, outcome, *, selected_buddy=PROFILES[0]):
            document = claim["decisionInput"]
            identity = {"sessionId": "fixture-router-" + outcome}
            binding = {"harness": "codex", "taskId": claim["task"]["taskId"],
                       "attemptId": claim["attempt"]["attemptId"], "generation": claim["attempt"]["generation"]}
            result = {"status": "ok", "operation": "select", "nativeIdentity": identity,
                      "toolEvidence": ToolEventEvidence(binding, state_dir=work / "state").finish([identity], True),
                      "usage": {"elapsedMs": 100, "toolCalls": 0},
                      "stopEvidence": {"shutdownConfirmed": True, "native": {"shutdownConfirmed": True}},
                      "inputVerification": {"unchanged": True, "snapshotSha256": "fixture-digest",
                          "manifestSha256": (document.get("executionWorkspace") or {}).get("manifestSha256")},
                      "decision": {"buddyId": selected_buddy, "note": "fixture routing answer", "evidence": []}}
            if outcome == "no_answer":
                result.update(status="error", code="fixture-router-no-answer")
            report(claim, nonce, status="ok" if outcome == "answered" else "failed", result=result)

        call("harness_set", {"harness": "codex", "path": None})
        call("model_catalog_refresh", {"requestId": "fixture-catalog"})
        publish(buddySettings=[{"buddyId": profile, "enabled": True} for profile in [*PROFILES, THIRD_CANDIDATE]])
        publish(preferenceChanges=[{"buddyId": PROFILES[0], "mode": "prefer", "note": "fixture preference"},
                                   {"buddyId": PROFILES[1], "mode": "exclude", "note": "fixture exclusion"}],
                modelServiceConcurrency=[{"harness": "codex", "provider": "openai", "model": "fixture-alpha", "limit": 3}])
        publish(configuration={"routerBuddyIds": PROFILES,
                                        "routerRetryIntervalSeconds": 47,
                                        "defaultRoutingMode": "review", "routingBudget": "deep"},
                modelServiceNoteChanges=[{"harness": "codex", "provider": "openai", "model": "fixture-alpha",
                                          "text": "升级夹具的模型备注；应保留。"}])
        # Both candidates must be legal to exercise the Router rather than the
        # sole-candidate shortcut. One Router keeps a no-answer terminal.
        publish(preferenceChanges=[{"buddyId": PROFILES[1], "mode": None}],
                configuration={"routerBuddyIds": [PROFILES[0]]})
        nonce = "fixture-nonce-00000000000000000000"
        for outcome in ("answered", "no_answer"):
            selected = call("selection_request", {"requestId": "fixture-routing-" + outcome,
                                                 "task": "fixture routing " + outcome})
            claim = admit(nonce, selected["runId"])
            answer_router(claim, outcome)
        # The first Router answer becomes ineligible while its admitted call is
        # running. Two legal coding candidates remain, so the released writer
        # records a second, genuinely dispatched Router round for this decision.
        clock[0] = "2026-01-01T00:00:48.000Z"  # Let the prior no-answer's 47-second skip window expire.
        selected = call("selection_request", {"requestId": "fixture-routing-retry",
                                             "task": "fixture routing retry"})
        first_claim = admit(nonce, selected["runId"])
        publish(preferenceChanges=[{"buddyId": PROFILES[0], "mode": "exclude", "note": "fixture changed bound"}],
                configuration={"routerBuddyIds": [PROFILES[1]]})
        answer_router(first_claim, "answered")
        with store.db.read() as connection:
            retry = connection.execute("SELECT task_id,requested_json FROM decision_requests WHERE request_id=?",
                                       ("fixture-routing-retry",)).fetchone()
            assert json.loads(retry["requested_json"])["selectionRetry"] is True
            assert retry["task_id"] != selected["runId"]
        second_claim = admit(nonce, retry["task_id"])
        answer_router(second_claim, "answered", selected_buddy=PROFILES[1])
        # The base records a frozen round even when program selection needs
        # no Router task for zero or one legal candidate.
        publish(preferenceChanges=[{"buddyId": PROFILES[0], "mode": "exclude", "note": "fixture initial zero"},
                                   {"buddyId": PROFILES[1], "mode": "exclude", "note": "fixture initial zero"},
                                   {"buddyId": THIRD_CANDIDATE, "mode": "exclude", "note": "fixture initial zero"}])
        initial_zero = call("selection_request", {"requestId": "fixture-initial-zero",
                                                  "task": "fixture initial zero candidates"})
        assert initial_zero["status"] == "needs-host" and initial_zero["runId"] is None
        task_only_stock["initialZero"] = initial_zero["decisionId"]
        publish(preferenceChanges=[{"buddyId": PROFILES[0], "mode": None}])
        initial_sole = call("selection_request", {"requestId": "fixture-initial-sole",
                                                  "task": "fixture initial sole candidate"})
        assert initial_sole["status"] == "completed" and initial_sole["runId"] is None
        task_only_stock["initialSole"] = initial_sole["decisionId"]

        # A selected answer can become stale while its Router call is running.
        # With zero or one newly legal candidate the released retry writer
        # records selectionRetry, but dispatches no second Router task.
        for label, excluded in (("retryZero", [*PROFILES, THIRD_CANDIDATE]),
                                ("retrySole", [*PROFILES])):
            publish(preferenceChanges=[{"buddyId": buddy_id, "mode": None}
                                       for buddy_id in [*PROFILES, THIRD_CANDIDATE]])
            request_id = "fixture-" + label.lower()
            selected = call("selection_request", {"requestId": request_id,
                                                 "task": "fixture " + label})
            first_claim = admit(nonce, selected["runId"])
            publish(preferenceChanges=[{"buddyId": buddy_id, "mode": "exclude",
                                        "note": "fixture " + label} for buddy_id in excluded])
            answer_router(first_claim, "answered")
            with store.db.read() as connection:
                row = connection.execute("SELECT task_id,requested_json FROM decision_requests WHERE decision_id=?",
                                         (selected["decisionId"],)).fetchone()
                assert json.loads(row["requested_json"])["selectionRetry"] is True
                assert row["task_id"] == (None if label == "retrySole" else selected["runId"])
                assert connection.execute("SELECT COUNT(*) FROM router_dispatches WHERE decision_id=?",
                                          (selected["decisionId"],)).fetchone()[0] == 1
            task_only_stock[label] = selected["decisionId"]

        publish(preferenceChanges=[{"buddyId": PROFILES[0], "mode": "prefer", "note": "fixture preference"}],
                configuration={"routerBuddyIds": PROFILES})
        publish(preferenceChanges=[{"buddyId": PROFILES[1], "mode": "exclude", "note": "fixture exclusion"}],
                configuration={"routerBuddyIds": PROFILES})
        for label in ("delivered", "accepted", "failed", "cancelled"):
            submitted = call("workflow_submit", {"requestId": "fixture-" + label, "hostId": "fixture-host",
                "submissionToken": "fixture-submission-token-" + label, "task": "fixture " + label,
                "harness": "codex", "provider": "openai", "model": "fixture-alpha", "effort": "high",
                "cwd": str(work / "workspaces" / label), "executionWorkspace": {"kind": "existing", "access": "full", "accessNote": "Isolated fixture stock generation", "writeScope": ["fixture.txt"]}
                    if label in ("delivered", "failed") else {"kind": "existing", "access": "read"},
                **({"macroTask": {"title": "Worker 权限档位升级夹具"}} if not ids else {"macroTaskOf": ids["delivered"]})})
            run_id = submitted["runId"]
            ids[label] = run_id
            control = submitted["control"]
            if label == "cancelled":
                call("workflow_cancel", {"runId": run_id, "commandId": "cancel-fixture", "note": "fixture only", **control})
                continue
            claim = admit(nonce, run_id)
            attempt, turn = claim["attempt"], claim["turn"]
            if label == "failed":
                # Exercise the complete current scope-failure record as well as
                # the native quota refusal. Restore the site after recording it.
                root = work / "workspaces" / label
                forbidden = root / "outside.txt"
                forbidden.write_bytes(b"fixture unauthorized change\n")
                try:
                    workspace.seal(work / "state", turn["input"]["executionWorkspace"], run_id, attempt["attemptId"])
                except BoardError as error:
                    assert error.code == "WORKSPACE_SCOPE_VIOLATION", error
                else:
                    raise AssertionError("Expected a scope failure")
                report(claim, nonce, status="failed", result={"status": "error", "code": "fixture-failed",
                                                              "modelStarted": True,
                                                              "tokenUsage": {"inputTokens": 100, "cachedInputTokens": 20,
                                                                  "outputTokens": 3, "inputBasis": "includes-cached",
                                                                  "source": "fixture/native-usage", "scope": "attempt",
                                                                  "completeness": "complete", "nativeRecords": 1},
                                                              "providerRejection": {"code": "quota-exceeded", "nativeCode": "usageLimitExceeded",
                                                                  "source": "fixture/turn-error", "observedAt": AT,
                                                                  "resetsAt": None, "rejectionPhase": "during-model"},
                                                              "stopEvidence": {"shutdownConfirmed": True}})
                view = call("workflow_get", {"runId": run_id})
                assert view["state"] == "awaiting-host", view
                conflict = view["workspaceConflicts"][0]
                call("workflow_workspace_resolve", {"runId": run_id, "commandId": "restore-fixture",
                     "expectedRevision": view["revision"], "conflictId": conflict["conflictId"],
                     "observedFingerprint": conflict["observedFingerprint"], "action": "restore",
                     "paths": ["outside.txt"], **control})
                call("workflow_cancel", {"runId": run_id, "commandId": "close-failed-fixture",
                     "note": "Close the resolved fixture Host boundary", **control})
                call("workflow_conclude", {"runId": run_id, "note": "Fixture Host concluded failed work", **control})
                continue
            manifest = turn["input"]["executionWorkspace"]
            if label == "delivered":
                (work / "workspaces" / label / "fixture.txt").write_bytes(b"fixture sealed change\n")
            sealed = workspace.seal(work / "state", manifest, run_id, attempt["attemptId"])
            record = completed_record(claim, label)
            turn_path = None
            if label == "delivered":
                turn_path = execution_directory(claim, work / "state") / "turn-result.json"
                # Synthetic native output: avoid the base atomic file writer's
                # temporary UUID, which would renumber all existing stock IDs.
                ensure_private_dir(turn_path.parent)
                turn_path.write_bytes(json_text(record).encode("utf-8"))
                turn_path.chmod(0o600)
            report(claim, nonce, status="ok", result={"status": "ok", "turn": record, "workspaceSeal": sealed,
                **({"turnResultPath": str(turn_path)} if turn_path is not None else {}),
                "processState": {"shutdownConfirmed": True}, "fixture": True})
            view = call("workflow_get", {"runId": run_id})
            assert view["state"] == "delivered", view
            if label == "accepted":
                call("workflow_accept", {"runId": run_id, "artifactId": view["finalArtifactId"],
                    "note": "fixture accepted", "notRequired": "Read-only fixture has no separate target",
                    "keepCheckout": True, **control})
            elif label == "delivered":
                call("workflow_conclude", {"runId": run_id, "note": "Fixture Host concluded the delivered work", **control})

        # Preserve this original unavailable question as the first message row.
        # The console authority authors it: a current-form author pair on the
        # oldest row, beside the service-authored stock below.
        original = call("inquiry_observe", {"runId": ids["delivered"], "inquiryId": "fixture-inquiry",
                     "question": "fixture question after the execution ended"}, human=True)
        with store.db.read() as connection:
            first_message = connection.execute(
                "SELECT message_id,attempt_id FROM messages WHERE inquiry_id='fixture-inquiry'").fetchone()
        inquiry_stock["existingUnavailable"] = {"taskId": ids["delivered"],
            "attemptId": first_message["attempt_id"], "inquiryId": "fixture-inquiry",
            "messageId": first_message["message_id"]}

        # Additional base-writer stock for the three forms absent from the first
        # four runs. These IDs are deliberately separate from stableIds.
        stock_ids = {}

        # A delegation-authority run is the current form for lead-owned work. Its
        # attempt credential authors one inquiry while the attempt is live, which
        # settles with the attempt like every other question.
        lead = call("workflow_submit", {"requestId": "fixture-lead", "hostId": "fixture-host",
            "submissionToken": "fixture-submission-token-lead", "task": "fixture lead-authored inquiry",
            "harness": "codex", "provider": "openai", "model": "fixture-alpha", "effort": "high",
            "cwd": str(work / "workspaces" / "cancelled"),
            "executionWorkspace": {"kind": "existing", "access": "full",
                                   "accessNote": "Fixture lead stock generation"},
            "delegationAuthority": True, "macroTaskOf": ids["delivered"]})
        stock_ids["lead"] = lead["runId"]
        lead_claim = admit(nonce, lead["runId"])
        owned = call("workflow_submit", {"requestId": "fixture-lead-owned",
            "submissionToken": "fixture-submission-token-owned", "task": "fixture Lead-admitted work",
            "harness": "codex", "provider": "openai", "model": "fixture-alpha", "effort": "high",
            "cwd": str(work / "workspaces" / "accepted"),
            "executionWorkspace": {"kind": "existing", "access": "read"},
            "credential": lead_claim["agentCredential"]})
        stock_ids["leadOwned"] = owned["runId"]
        call("workflow_cancel", {"runId": owned["runId"], "note": "Settle the Lead-admitted stock",
             "credential": lead_claim["agentCredential"]})
        call("workflow_conclude", {"runId": owned["runId"], "note": "Lead concludes cancelled fixture work",
             "credential": lead_claim["agentCredential"]})
        call("inquiry_observe", {"runId": lead["runId"], "inquiryId": "fixture-lead-inquiry",
             "question": "fixture lead question", "credential": lead_claim["agentCredential"]})
        with store.db.read() as connection:
            lead_message = connection.execute(
                "SELECT message_id FROM messages WHERE inquiry_id='fixture-lead-inquiry'").fetchone()
        inquiry_stock["leadAuthored"] = {"taskId": lead["runId"],
            "attemptId": lead_claim["attempt"]["attemptId"], "inquiryId": "fixture-lead-inquiry",
            "messageId": lead_message["message_id"]}
        lead_manifest = lead_claim["turn"]["input"]["executionWorkspace"]
        lead_seal = workspace.seal(work / "state", lead_manifest, lead["runId"],
                                   lead_claim["attempt"]["attemptId"])
        report(lead_claim, nonce, status="ok", result={"status": "ok",
            "turn": completed_record(lead_claim, "lead"), "workspaceSeal": lead_seal,
            "processState": {"shutdownConfirmed": True}})
        lead_view = call("workflow_get", {"runId": lead["runId"]})
        call("workflow_accept", {"runId": lead["runId"], "artifactId": lead_view["finalArtifactId"],
            "note": "fixture lead accepted", "notRequired": "Full-access fixture has no separate target",
            "keepCheckout": True, **lead["control"]})
        adopted = call("workflow_submit", {"requestId": "fixture-adopted", "hostId": "fixture-host",
            "submissionToken": "fixture-submission-token-adopted", "task": "fixture adopted scope site",
            "harness": "codex", "provider": "openai", "model": "fixture-alpha", "effort": "high",
            "cwd": str(work / "repository"),
            "executionWorkspace": {"kind": "worktree", "access": "write", "writeScope": ["README.md"]},
            "macroTaskOf": ids["delivered"]})
        stock_ids["adopted"] = adopted["runId"]
        adopted_claim = admit(nonce, adopted["runId"])
        adopted_manifest = adopted_claim["turn"]["input"]["executionWorkspace"]
        adopted_checkout = Path(adopted_manifest["path"])
        (adopted_checkout / "README.md").write_bytes(b"fixture authorized change\n")
        (adopted_checkout / "outside.txt").write_bytes(b"fixture adopted change\n")
        try:
            workspace.seal(work / "state", adopted_manifest, adopted["runId"], adopted_claim["attempt"]["attemptId"])
        except BoardError as error:
            assert error.code == "WORKSPACE_SCOPE_VIOLATION", error
        else:
            raise AssertionError("Expected an adoptable scope failure")
        seal_error = "WORKSPACE_SCOPE_VIOLATION: managed changes outside the declared write scope"
        report(adopted_claim, nonce, status="failed", error=seal_error, result={
            "status": "failed", "workspaceSealError": seal_error,
            "turn": completed_record(adopted_claim, "adopted"), "processState": {"shutdownConfirmed": True}})
        adopted_view = call("workflow_get", {"runId": adopted["runId"]})
        adopted_conflict = adopted_view["workspaceConflicts"][0]
        resolved = call("workflow_workspace_resolve", {"runId": adopted["runId"],
            "commandId": "adopt-fixture", "expectedRevision": adopted_view["revision"],
            "conflictId": adopted_conflict["conflictId"],
            "observedFingerprint": adopted_conflict["observedFingerprint"], "action": "adopt",
            "note": "Fixture Host adopts the observed site", **adopted["control"]})
        assert resolved["delivered"] and resolved["delivery"]["resolvedFingerprint"]
        adopted_view = call("workflow_get", {"runId": adopted["runId"]})
        adopted_accepted = call("workflow_accept", {"runId": adopted["runId"],
            "artifactId": adopted_view["finalArtifactId"], "note": "fixture adopted acceptance",
            "notRequired": "Adopted fixture site needs no separate target", "keepCheckout": True,
            **adopted["control"]})
        adopted_plan = internal_call("cleanup_plan", {"runId": adopted["runId"],
            "commandId": "plan-adopted-fixture", "expectedRevision": adopted_accepted["revision"],
            **adopted["control"]})
        assert adopted_plan["plan"]["state"] == "planned"

        verified = call("workflow_submit", {"requestId": "fixture-verified", "hostId": "fixture-host",
            "submissionToken": "fixture-submission-token-verified", "task": "fixture verified integration",
            "harness": "codex", "provider": "openai", "model": "fixture-alpha", "effort": "high",
            "cwd": str(work / "repository"),
            "executionWorkspace": {"kind": "worktree", "access": "write", "writeScope": ["README.md"]},
            "macroTaskOf": ids["delivered"]})
        stock_ids["verified"] = verified["runId"]
        verified_claim = admit(nonce, verified["runId"])
        verified_manifest = verified_claim["turn"]["input"]["executionWorkspace"]
        (Path(verified_manifest["path"]) / "README.md").write_bytes(b"fixture verified integration\n")
        verified_seal = workspace.seal(work / "state", verified_manifest, verified["runId"],
                                         verified_claim["attempt"]["attemptId"])
        report(verified_claim, nonce, status="ok", result={"status": "ok",
            "turn": completed_record(verified_claim, "verified"), "workspaceSeal": verified_seal,
            "processState": {"shutdownConfirmed": True}})
        verified_view = call("workflow_get", {"runId": verified["runId"]})
        assert verified_view["state"] == "delivered"
        artifact = next(item for item in verified_view["artifacts"] if item["kind"] == "output")
        target = work / "workspaces" / "cancelled"
        before = subprocess.check_output(["git", "-C", str(target), "rev-parse", "HEAD"],
                                         text=True, encoding="utf-8").strip()
        run(["git", "-C", str(target), "apply", "--binary", artifact["diffPath"]])
        (target / "README.md").write_bytes(b"fixture adjusted integration\n")
        (target / "fixture-host.txt").write_bytes(b"fixture Host-owned target path\n")
        run(["git", "-C", str(target), "add", "README.md", "fixture-host.txt"])
        commit_env = {**os.environ, "GIT_AUTHOR_DATE": "2026-01-01T00:00:00 +0000",
                      "GIT_COMMITTER_DATE": "2026-01-01T00:00:00 +0000"}
        run(["git", "-C", str(target), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "commit", "--quiet", "-m", "Fixture integration"], env=commit_env)
        after = subprocess.check_output(["git", "-C", str(target), "rev-parse", "HEAD"],
                                        text=True, encoding="utf-8").strip()
        run(["git", "-C", str(work / "repository"), "update-ref", "refs/hey-my-buddy/fixture-target", after])
        verified_accepted = call("workflow_accept", {"runId": verified["runId"],
            "artifactId": artifact["artifactId"], "note": "Fixture Host adjusted the output in the target",
            "target": {"path": str(target), "ref": "HEAD"}, "beforeCommit": before,
            "adjusted": True, "hostPaths": ["fixture-host.txt"], "keepCheckout": True,
            **verified["control"]})
        assert verified_accepted["integration"]["state"] == "verified"
        assert [item["path"] for item in verified_accepted["integration"]["verification"]["differingPaths"]] == ["README.md"]
        assert verified_accepted["integration"]["verification"]["hostPaths"] == ["fixture-host.txt"]
        verified_plan = internal_call("cleanup_plan", {"runId": verified["runId"],
            "commandId": "plan-verified-fixture", "expectedRevision": verified_accepted["revision"],
            **verified["control"]})
        assert verified_plan["plan"]["state"] == "planned"
        verified_applied = internal_call("cleanup_apply", {"runId": verified["runId"],
            "planId": verified_plan["plan"]["planId"], "commandId": "apply-verified-fixture",
            "expectedRevision": verified_plan["targetRevision"],
            "confirmPath": verified_plan["plan"]["path"], **verified["control"]})
        assert verified_applied["plan"]["state"] == "applied"
        # Ask for assistance through a base Worker turn, then approve one real
        # helper. They use separate existing read-only fixture checkouts so
        # native execution and workspace mutation are not needed for this stock.
        helper_parent = call("workflow_submit", {"requestId": "fixture-helper-parent",
            "hostId": "fixture-host", "submissionToken": "fixture-submission-token-helper-parent",
            "task": "fixture parent requesting bounded help", "harness": "codex",
            "provider": "openai", "model": "fixture-alpha", "effort": "high",
            "cwd": str(work / "workspaces" / "cancelled"),
            "executionWorkspace": {"kind": "existing", "access": "read"},
            "macroTaskOf": ids["delivered"]})
        stock_ids["helperParent"] = helper_parent["runId"]
        parent_claim = admit(nonce, helper_parent["runId"])
        parent_task = helper_parent["runId"]
        parent_attempt = parent_claim["attempt"]
        parent_journal = (work / "state" / "attempts" / parent_task /
                          parent_attempt["attemptId"] / "inquiry.results.jsonl")
        parent_journal.parent.mkdir(parents=True, exist_ok=True)
        identity = {"taskId": parent_task, "attemptId": parent_attempt["attemptId"],
                    "generation": parent_attempt["generation"], "turnId": parent_claim["turn"]["turnId"]}
        bridge = InquiryBridge(identity=identity, journal_path=str(parent_journal),
                               error_factory=lambda code, message: BoardError(code, message),
                               event_metadata=lambda event: {"kind": "fixture"})
        bridge.start()
        bridge.activate("fixture-inquiry-session")

        def stock_question(case, *, state=None, reason=None):
            inquiry_id = "fixture-" + case.replace("_", "-")
            question = "Fixture " + case + "?"
            posted = store._message_post(parent_task, inquiry_id, question)["message"]
            operations.append({"operation": "store._message_post", "params": {
                "taskId": parent_task, "inquiryId": inquiry_id, "question": question}, "response": posted})
            if state is not None:
                delivery = {"deliveredAt": AT, "via": "native:in-turn"} if state == "delivered" else None
                updated = store._message_update(parent_task, inquiry_id, actor="fixture-base-writer",
                    state=state, reason=reason, delivery=delivery)["message"]
                operations.append({"operation": "store._message_update", "params": {
                    "taskId": parent_task, "inquiryId": inquiry_id, "state": state,
                    "reason": reason, "delivery": delivery}, "response": updated})
            inquiry_stock[case] = {"taskId": parent_task, "attemptId": parent_attempt["attemptId"],
                                   "inquiryId": inquiry_id, "messageId": posted["messageId"],
                                   "journal": str(parent_journal.relative_to(work / "state"))}
            return inquiry_id, question

        def journal_question(case, *, deliver=False, answer=None, state=None):
            inquiry_id, question = stock_question(case, state=state)
            assert bridge._ask({"inquiryId": inquiry_id, "question": question},
                               inquiry_bridge._owner_response)["ok"]
            if deliver:
                bridge.deliver_native(inquiry_id, {"nativeItemId": "fixture-" + case})
            if answer is not None:
                assert bridge.answer_native(inquiry_id, answer, "fixture-tool-" + case) is None

        journal_question("journalAnsweredEarlier", deliver=True, answer="Fixture durable answer")
        journal_question("journalAnsweredQueued", deliver=True, answer="Fixture queued answer")
        journal_question("journalAnsweredDelivered", deliver=True, answer="Fixture delivered answer", state="delivered")
        journal_question("journalDeliveredOnly", deliver=True)
        stock_question("journalNoEntry")
        stock_question("dbDeliveredNoEntry", state="delivered")
        mismatch_id, mismatch_question = stock_question("journalBindingMismatch")
        foreign = InquiryBridge(identity={**identity, "taskId": "fixture-foreign-task"},
            journal_path=str(parent_journal), error_factory=lambda code, message: BoardError(code, message),
            event_metadata=lambda event: {"kind": "fixture"})
        foreign.start()
        foreign.activate("fixture-foreign-session")
        assert foreign._ask({"inquiryId": mismatch_id, "question": mismatch_question},
                            inquiry_bridge._owner_response)["ok"]
        journal_question("journalAnsweredClaimed", deliver=True, answer="Fixture claimed answer", state="claimed")
        other_id, other_question = stock_question("unavailableOtherReason", state="unavailable",
                       reason={"code": "inquiry-observe-only", "params": {}})
        assert bridge._ask({"inquiryId": other_id, "question": other_question},
                           inquiry_bridge._owner_response)["ok"]
        bridge.deliver_native(other_id, {"nativeItemId": "fixture-unavailable-other"})
        assert bridge.answer_native(other_id, "Answer that must not replace the refusal",
                                    "fixture-unavailable-other-tool") is None
        parent_manifest = parent_claim["turn"]["input"]["executionWorkspace"]
        parent_seal = workspace.seal(work / "state", parent_manifest,
                                     helper_parent["runId"], parent_claim["attempt"]["attemptId"])
        parent_record = completed_record(parent_claim, "helper-parent")
        parent_record["outcome"] = {"disposition": "assistance", "summary": "Need bounded help",
            "remaining": ["Review the fixture task"], "decisions": [], "artifacts": [],
            "request": {"summary": "Approve a bounded helper", "attempted": "Reviewed the input",
                        "neededWork": ["Review the fixture task"], "expectedArtifacts": ["Helper result"],
                        "acceptance": "Helper result recorded"}}
        report(parent_claim, nonce, status="ok", result={"status": "ok", "turn": parent_record,
            "workspaceSeal": parent_seal, "processState": {"shutdownConfirmed": True}})
        parent_view = call("workflow_get", {"runId": helper_parent["runId"]})
        assert parent_view["state"] == "awaiting-host" and parent_view["activeRequest"]
        approved = call("workflow_decide", {"runId": helper_parent["runId"],
            "requestId": parent_view["activeRequest"]["requestId"],
            "commandId": "approve-fixture-helper", "expectedRevision": parent_view["revision"],
            "decision": "approve", "autoContinue": False,
            "helpers": [{"requestId": "fixture-helper-task", "task": "Review the fixture task",
                "harness": "codex", "provider": "openai", "model": "fixture-alpha", "effort": "high",
                "cwd": str(work / "workspaces" / "failed"),
                "executionWorkspace": {"kind": "existing", "access": "read"}, "expectedSeconds": 60}],
            **helper_parent["control"]})
        helper_id = approved["children"][0]["taskId"]
        stock_ids["helper"] = helper_id
        helper_claim = admit(nonce, helper_id)
        missing_id = "fixture-missing-journal"
        missing_question = "Fixture missing journal?"
        missing_posted = store._message_post(helper_id, missing_id, missing_question)["message"]
        operations.append({"operation": "store._message_post", "params": {"taskId": helper_id,
            "inquiryId": missing_id, "question": missing_question}, "response": missing_posted})
        missing_updated = store._message_update(helper_id, missing_id, actor="fixture-base-writer",
            state="delivered", delivery={"deliveredAt": AT, "via": "native:in-turn"})["message"]
        operations.append({"operation": "store._message_update", "params": {"taskId": helper_id,
            "inquiryId": missing_id, "state": "delivered"}, "response": missing_updated})
        missing_path = (work / "state" / "attempts" / helper_id /
                        helper_claim["attempt"]["attemptId"] / "inquiry.results.jsonl")
        assert not missing_path.exists()
        inquiry_stock["missingJournal"] = {"taskId": helper_id,
            "attemptId": helper_claim["attempt"]["attemptId"], "inquiryId": missing_id,
            "messageId": missing_posted["messageId"], "journal": str(missing_path.relative_to(work / "state"))}
        # Current writers produce both suggestion identities, monotone native
        # activity and both reminder forms while this attempt is active.
        activity = {"phase": "tool-running", "observedAt": AT, "eventSeq": 3,
                    "lastNativeActivityAt": AT, "toolName": "fixture-tool"}
        call("execution_progress", {"attemptId": helper_claim["attempt"]["attemptId"],
            "generation": helper_claim["attempt"]["generation"], "nonce": nonce,
            "data": {"activity": activity}})
        suggestion = {"runId": helper_id, "body": "Fixture Worker suggestion"}
        response = store.workflow.suggest(suggestion, scope={"attemptId": helper_claim["attempt"]["attemptId"]})
        operations.append({"operation": "workflow.suggest", "params": suggestion, "response": response})
        call("workflow_suggest", {"runId": helper_parent["runId"], "body": "Fixture agent suggestion"})
        call("reminder_settings_set", {"silenceSeconds": 60}, human=True)
        clock[0] = "2026-01-01T00:02:00.000Z"
        response = reminders.collect(store)
        operations.append({"operation": "reminders.collect", "params": {"now": clock[0]}, "response": response})
        helper_manifest = helper_claim["turn"]["input"]["executionWorkspace"]
        helper_seal = workspace.seal(work / "state", helper_manifest,
                                     helper_id, helper_claim["attempt"]["attemptId"])
        report(helper_claim, nonce, status="ok", result={"status": "ok",
            "turn": completed_record(helper_claim, "helper"), "workspaceSeal": helper_seal,
            "processState": {"shutdownConfirmed": True}})
        helper_view = call("workflow_get", {"runId": helper_id})
        call("workflow_accept", {"runId": helper_parent["runId"], "targetRunId": helper_id,
            "artifactId": helper_view["finalArtifactId"], "note": "Fixture Host accepts helper result",
            "notRequired": "Read-only helper has no integration target", "keepCheckout": True,
            **helper_parent["control"]})
        call("quota_redetect", {"requestId": "fixture-quota-redetect", "harness": "codex", "provider": "openai"})
        # A real continuation requests routing, consumes its input, then uses
        # the recovery writer with synthetic proof that no execution exists.
        # No process is started or signalled.
        publish(preferenceChanges=[{"buddyId": PROFILES[1], "mode": None}],
                configuration={"routerBuddyIds": [PROFILES[1]]})
        parent_view = call("workflow_get", {"runId": helper_parent["runId"]})
        continued = call("workflow_continue", {"runId": helper_parent["runId"],
            "commandId": "continue-fixture-parent", "expectedRevision": parent_view["revision"],
            "input": "Continue with the accepted helper result", "reroute": True,
            **helper_parent["control"]})
        route_claim = admit(nonce, continued["routing"]["taskId"])
        answer_router(route_claim, "answered")
        store.workflow.prepare_continuation_workspace({"runId": helper_parent["runId"]})
        resumed = admit(nonce, helper_parent["runId"])
        identity = {"bootId": "macos:00000000-0000-0000-0000-000000000000", "pid": 2147483647,
                    "startedAt": 1, "processGroupId": 2147483647, "jobName": None}
        response = store.recover_executions(resumed["attempt"]["attemptId"], process_identity=identity,
                                           stopped_evidence={"kind": "identity-absent"})
        assert response and response[0]["attempt"]["shutdownConfirmed"], response
        operations.append({"operation": "store.recover_executions", "params": {"attemptId": resumed["attempt"]["attemptId"],
            "processIdentity": identity, "stoppedEvidence": {"kind": "identity-absent"}}, "response": response})
        publish(preferenceChanges=[{"buddyId": PROFILES[1], "mode": "exclude", "note": "fixture exclusion"}],
                configuration={"routerBuddyIds": PROFILES})
        call("workflow_cancel", {"runId": helper_parent["runId"],
            "commandId": "close-helper-parent-fixture", "note": "Fixture helper stock is settled",
            **helper_parent["control"]})
        call("workflow_conclude", {"runId": helper_parent["runId"],
            "note": "Fixture Host concluded helper parent", **helper_parent["control"]})
        # Stock the base writer's propagation of a scope reason to its owner.
        # This independent cancelled chain keeps the original helper's accepted
        # result intact and retains more than 32 refused paths in full evidence.
        scope_parent = call("workflow_submit", {"requestId": "fixture-scope-parent",
            "hostId": "fixture-host", "submissionToken": "fixture-submission-token-scope-parent",
            "task": "fixture parent of a scoped helper", "harness": "codex", "provider": "openai",
            "model": "fixture-alpha", "effort": "high", "cwd": str(work / "workspaces" / "cancelled"),
            "executionWorkspace": {"kind": "existing", "access": "read"}, "macroTaskOf": ids["delivered"]})
        stock_ids["scopeParent"] = scope_parent["runId"]
        scope_parent_claim = admit(nonce, scope_parent["runId"])
        scope_parent_seal = workspace.seal(work / "state", scope_parent_claim["turn"]["input"]["executionWorkspace"],
                                          scope_parent["runId"], scope_parent_claim["attempt"]["attemptId"])
        scope_parent_record = completed_record(scope_parent_claim, "scope-parent")
        scope_parent_record["outcome"] = parent_record["outcome"]
        report(scope_parent_claim, nonce, status="ok", result={"status": "ok", "turn": scope_parent_record,
            "workspaceSeal": scope_parent_seal, "processState": {"shutdownConfirmed": True}})
        scope_parent_view = call("workflow_get", {"runId": scope_parent["runId"]})
        scope_approved = call("workflow_decide", {"runId": scope_parent["runId"],
            "requestId": scope_parent_view["activeRequest"]["requestId"], "commandId": "approve-scope-helper",
            "expectedRevision": scope_parent_view["revision"], "decision": "approve", "autoContinue": False,
            "helpers": [{"requestId": "fixture-scope-helper", "task": "fixture scoped helper",
                "harness": "codex", "provider": "openai", "model": "fixture-alpha", "effort": "high",
                "cwd": str(work / "repository"),
                "executionWorkspace": {"kind": "worktree", "access": "write", "writeScope": ["README.md"]}}],
            **scope_parent["control"]})
        scope_helper_id = scope_approved["children"][0]["taskId"]
        stock_ids["scopeHelper"] = scope_helper_id
        scope_claim = admit(nonce, scope_helper_id)
        scope_manifest = scope_claim["turn"]["input"]["executionWorkspace"]
        for index in range(40):
            (Path(scope_manifest["path"]) / f"outside-{index:02d}.txt").write_bytes(b"fixture helper scope stock\n")
        try:
            workspace.seal(work / "state", scope_manifest, scope_helper_id, scope_claim["attempt"]["attemptId"])
        except BoardError as error:
            assert error.code == "WORKSPACE_SCOPE_VIOLATION", error
        else:
            raise AssertionError("Expected a helper scope failure")
        report(scope_claim, nonce, status="failed", error=seal_error, result={
            "status": "failed", "workspaceSealError": seal_error, "processState": {"shutdownConfirmed": True}})
        scope_helper_view = call("workflow_get", {"runId": scope_helper_id})
        scope_parent_view = call("workflow_get", {"runId": scope_parent["runId"]})
        assert scope_parent_view["activeRequest"]["reason"] == scope_helper_view["activeRequest"]["reason"]
        assert "paths" not in scope_parent_view["activeRequest"]["reason"]["params"]
        call("workflow_cancel", {"runId": scope_parent["runId"], "commandId": "cancel-scope-parent",
            "note": "Fixture closes the propagated scope boundary", **scope_parent["control"]})
        # A successful routed call ended the earlier refusal sequence. Retain a
        # fresh synthetic refusal through the base's transaction writer, then
        # exercise the named re-detection operation on it.
        with store.db.write() as connection:
            quota_routing.record_rejection(connection, "codex", "openai", {"code": "quota-exceeded"}, now=clock[0])
        operations.append({"operation": "quota_routing.record_rejection",
                           "params": {"harness": "codex", "provider": "openai", "failure": {"code": "quota-exceeded"}},
                           "response": "recorded"})
        call("quota_redetect", {"requestId": "fixture-final-quota-redetect", "harness": "codex", "provider": "openai"})
        deleted = call("workflow_submit", {"requestId": "fixture-deleted", "hostId": "fixture-host",
            "submissionToken": "fixture-submission-token-deleted", "task": "fixture deleted macro task",
            "harness": "codex", "provider": "openai", "model": "fixture-alpha", "effort": "high",
            "cwd": str(work / "repository"), "executionWorkspace": {"kind": "existing", "access": "read"},
            "macroTask": {"title": "待删除的升级夹具"}})
        call("workflow_cancel", {"runId": deleted["runId"], "commandId": "cancel-deleted-fixture",
                                 "note": "fixture deletion", **deleted["control"]})
        call("macro_task_delete", {"macroTaskId": deleted["macroTaskId"], "confirm": True, "microTaskCount": 1}, human=True)
        # A trusted missing-model reading starts the base's pending absence row.
        missing_catalog = catalog_module.discovery_payload({**catalog, "source": "fixture:missing-beta", "providerVersion": None,
            "providers": [{**catalog["providers"][0], "models": [catalog["providers"][0]["models"][0]]}]})
        catalog_store.record(store.evaluation, missing_catalog)
        operations.append({"operation": "catalog_store.record", "params": missing_catalog, "response": "missing-model-pending"})
        catalog_module.coordinate_catalog_reread(store.directory, "codex", reader=lambda: None, wait=True)
        operations.append({"operation": "coordinate_catalog_reread", "params": {"adapter": "codex"}, "response": "window-written"})
        publish(buddySettings=[{"buddyId": PROFILES[1], "enabled": False}],
                preferenceChanges=[{"buddyId": PROFILES[0], "mode": "pin", "note": "fixture pinned buddy"}])
        # A physical-phase failure leaves the current deletion fence, task rows and
        # command receipts intact. No native deletion or directory removal runs.
        with store.db.read() as connection:
            pending_target = connection.execute("SELECT macro_task_id FROM workflow_runs WHERE run_id=?",
                                                (ids["cancelled"],)).fetchone()[0]
        with patch.object(macro_task_deletion, "_delete_sessions",
                          side_effect=BoardError("FIXTURE_STOP", "Retain in-progress deletion stock")):
            pending = call("macro_task_delete", {"macroTaskId": pending_target,
                           "confirm": True, "microTaskCount": 12}, human=True)
        assert pending["state"] == "deleting"
        # Cover default reason-only health and a native result whose JSON status
        # becomes stale after the base writer invalidates it. Codex stays ready
        # for the fixture's already recorded execution history.
        service.harnesses.initialize()
        operations.append({"operation": "harnesses.initialize", "params": {}, "response": "defaults-written"})
        with patch.object(service.harnesses, "catalog_refresh", None):
            zcode_ready = service.harnesses.refresh("zcode", force=True)
        operations.append({"operation": "harnesses.refresh", "params": {"harness": "zcode", "force": True},
                           "response": zcode_ready})
        zcode_stale = service.harnesses.invalidate("zcode", zcode_ready["revision"])
        operations.append({"operation": "harnesses.invalidate",
                           "params": {"harness": "zcode", "revision": zcode_ready["revision"]},
                           "response": zcode_stale})
        # Retain one begun observation as well as completed receipts. Its
        # completion time and response are legitimately NULL in the base form.
        pending_observation = catalog_store.begin(store.evaluation, "fixture-pending-observation")
        operations.append({"operation": "catalog_store.begin",
                           "params": {"requestId": "fixture-pending-observation"},
                           "response": pending_observation})
        # Add base-writer evidence for failed and recovered partial seals, plus a
        # successful native receipt whose turn the base importer rejects. These
        # runs follow the original stock so its stable IDs and facts do not move.
        edge_stock = {}
        edge_parent = None
        for label in ("partial-failed", "partial-interrupted", "rejected-turn", "rejected-seal"):
            submitted = call("workflow_submit", {"requestId": "fixture-" + label, "hostId": "fixture-host",
                "submissionToken": "fixture-submission-token-" + label, "task": "fixture " + label,
                "harness": "codex", "provider": "openai", "model": "fixture-alpha", "effort": "high",
                "cwd": str(work / "workspaces" / label),
                "executionWorkspace": {"kind": "existing", "access": "full",
                                       "accessNote": "Isolated fixture stock generation",
                                       "writeScope": ["fixture.txt"]},
                **({"macroTask": {"title": "Base writer edge stock"}} if edge_parent is None
                   else {"macroTaskOf": edge_parent})})
            if edge_parent is None:
                edge_parent = submitted["runId"]
            claim = admit(nonce, submitted["runId"])
            attempt = claim["attempt"]
            turn = claim["turn"]
            if label in ("partial-failed", "partial-interrupted"):
                (work / "workspaces" / label / "fixture.txt").write_bytes(
                    ("fixture " + label + " change\n").encode("utf-8"))
            edge_stock[label] = {"runId": submitted["runId"], "attemptId": attempt["attemptId"],
                                 "turnId": turn["turnId"]}
            if label == "partial-interrupted":
                identity = {"bootId": "macos:00000000-0000-0000-0000-000000000000",
                            "pid": 2147483646, "startedAt": 1, "processGroupId": 2147483646,
                            "jobName": None}
                recovered = store.recover_executions(attempt["attemptId"], process_identity=identity,
                    stopped_evidence={"kind": "identity-absent"})
                assert recovered and recovered[0]["attempt"]["shutdownConfirmed"], recovered
                operations.append({"operation": "store.recover_executions",
                    "params": {"attemptId": attempt["attemptId"], "processIdentity": identity,
                               "stoppedEvidence": {"kind": "identity-absent"}}, "response": recovered})
                continue
            if label == "partial-failed":
                seal = workspace.seal(work / "state", turn["input"]["executionWorkspace"],
                                      submitted["runId"], attempt["attemptId"])
                report(claim, nonce, status="failed", result={"status": "error",
                    "partialWorkspaceSeal": seal, "processState": {"shutdownConfirmed": True}})
            elif label == "rejected-turn":
                record = completed_record(claim, label)
                record["inputSha256"] = "b" * 64
                report(claim, nonce, status="ok", result={"status": "ok", "turn": record,
                    "providerRejection": {"code": "rate-limited", "nativeCode": "rateLimitExceeded",
                        "source": "fixture/turn-error", "observedAt": AT, "resetsAt": None,
                        "rejectionPhase": "during-model"},
                    "processState": {"shutdownConfirmed": True}})
            else:
                record = completed_record(claim, label)
                report(claim, nonce, status="ok", signal="SIGTERM", log_paths={"stderr": str(
                    execution_directory(claim, work / "state") / "fixture-stderr.log")}, result={"status": "ok", "turn": record,
                    "workspaceSeal": {"manifestSha256": "not-a-hash"},
                    "processState": {"shutdownConfirmed": True}})
            with store.db.read() as connection:
                attempt_row = connection.execute("SELECT result_json FROM attempts WHERE attempt_id=?",
                                                 (attempt["attemptId"],)).fetchone()
                turn_row = connection.execute("SELECT state FROM workflow_turns WHERE turn_id=?",
                                              (turn["turnId"],)).fetchone()
                stored_result = json.loads(attempt_row["result_json"])
                if label == "rejected-turn":
                    assert stored_result["result"]["microTaskError"]["code"] == "TURN_INVALID"
                elif label == "rejected-seal":
                    assert turn_row["state"] == "failed"
                    assert stored_result["result"]["workspaceSeal"] == {"manifestSha256": "not-a-hash"}
                else:
                    assert turn_row["state"] == "failed"
                    assert stored_result["result"]["partialWorkspaceSeal"] == seal
        # The floor writer records fixes only after the accepted standalone
        # delivery exists. Two correction submissions deliberately name the
        # same accepted target so the next schema can prove it counts that
        # target once while every workflow_fixes row still comes from submit.
        fix_stock = {}
        fix_target = call("workflow_submit", {"requestId": "fixture-fix-target",
            "hostId": "fixture-host", "submissionToken": "fixture-submission-token-fix-target",
            "task": "fixture accepted delivery named for correction", "harness": "codex",
            "provider": "openai", "model": "fixture-alpha", "effort": "high",
            "cwd": str(work / "workspaces" / "accepted"),
            "executionWorkspace": {"kind": "existing", "access": "read"}})
        fix_stock["target"] = fix_target["runId"]
        fix_claim = admit(nonce, fix_target["runId"])
        fix_manifest = fix_claim["turn"]["input"]["executionWorkspace"]
        fix_seal = workspace.seal(work / "state", fix_manifest, fix_target["runId"],
                                  fix_claim["attempt"]["attemptId"])
        report(fix_claim, nonce, status="ok", result={"status": "ok",
            "turn": completed_record(fix_claim, "fix-target"), "workspaceSeal": fix_seal,
            "processState": {"shutdownConfirmed": True}, "fixture": True})
        fix_view = call("workflow_get", {"runId": fix_target["runId"]})
        assert fix_view["state"] == "delivered", fix_view
        call("workflow_accept", {"runId": fix_target["runId"], "artifactId": fix_view["finalArtifactId"],
            "note": "fixture accepted target for fix stock",
            "notRequired": "Read-only fixture has no separate target", "keepCheckout": True,
            **fix_target["control"]})
        for label in ("first", "second"):
            correction = call("workflow_submit", {"requestId": "fixture-fix-" + label,
                "hostId": "fixture-host", "submissionToken": "fixture-submission-token-fix-" + label,
                "task": "fixture correction " + label, "harness": "codex", "provider": "openai",
                "model": "fixture-alpha", "effort": "high",
                "cwd": str(work / "workspaces" / "accepted"),
                "executionWorkspace": {"kind": "existing", "access": "read"},
                "fixes": fix_target["runId"]})
            fix_stock[label] = correction["runId"]
            call("workflow_cancel", {"runId": correction["runId"],
                "commandId": "cancel-fixture-fix-" + label,
                "note": "Keep the base-writer correction relationship without pending execution",
                **correction["control"]})
        hashing.close()
        # Base operations created these rows. Export templates keep
        # their original digests; restoration explicitly rebinds the dependency
        # graph before the data-preservation baseline is taken.
        with store.db.read() as connection:
            raw_sql = "\n".join(connection.iterdump()) + "\n"
            assert connection.execute("SELECT COUNT(*) FROM catalog_pending").fetchone()[0] > 0
            source_schema = list(connection.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"))
            row_counts = {row[1]: connection.execute(f'SELECT COUNT(*) FROM "{row[1]}"').fetchone()[0]
                          for row in source_schema if row[0] == "table" and row[1] != "sqlite_sequence"}
        (work / "raw.sql").write_bytes(raw_sql.encode("utf-8"))
        redactions = [(str(work), FIXTURE_ROOT_TOKEN)]
        sql = raw_sql
        for old, new in redactions:
            sql = sql.replace(old, new)
        # Historical SQL header, retained with the original stock and its digest.
        header = f"-- Upgrade base: source {FLOOR_COMMIT}; {FLOOR_VERSION} / schema {FLOOR_SCHEMA}\n-- Generated by packaging/generate-upgrade-fixture.py; native facts/results are synthetic.\n-- Path template: restore with tests/python/blackboard/store/upgrade_fixture.py before use.\n"
        output = args.output_dir.resolve()
        output.mkdir(parents=True, exist_ok=True)
        sql_path = output / "board.sql"
        sql_path.write_bytes((header + sql).encode("utf-8"))
        (output / "catalog.json").write_bytes((json_text(catalog) + "\n").encode("utf-8"))
        operations_text = json_text(operations).replace(str(work), FIXTURE_ROOT_TOKEN)
        (output / "operations.json").write_bytes((operations_text + "\n").encode("utf-8"))
        resources = export_resources(work, workspace, preimages)
        (output / "workspace-resources.json").write_bytes(
            (json.dumps(resources, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))
        metadata = {"format": 2, "sourceCommit": FLOOR_COMMIT, "sourceVersion": FLOOR_VERSION, "schemaVersion": FLOOR_SCHEMA,
            "sourceTree": subprocess.check_output(["git", "rev-parse", FLOOR_COMMIT + "^{tree}"],
                                                  text=True, encoding="utf-8").strip(),
            "workspaceInputCommit": WORKSPACE_INPUT,
            "generationCommand": "python packaging/generate-upgrade-fixture.py" +
                (" --python <prepared-python>" if args.python else " --offline" if args.offline else "") +
                " --work-dir <new-private-tmp-dir>" +
                " --output-dir tests/fixtures/upgrade-floor",
            "dependencyMode": "prepared-read-only-interpreter" if args.python else "base-frozen-uv-environment",
            "dependencyVersions": {name: importlib.metadata.version(name) for name in ("c-two", "pydantic", "zstandard", "portalocker")},
            "sourceFiles": {str(p.relative_to(source)): digest(p.read_bytes()) for p in
                            [*sorted((source / "src/hey_my_buddy").rglob("*.py")), source / "pyproject.toml",
                             source / "uv.lock", source / "packaging/runtime-assets.json"]},
            "stableIds": ids, "stockIds": stock_ids, "fixStock": fix_stock,
            "taskOnlyStock": task_only_stock,
            "edgeStock": edge_stock,
            "inquiryStock": inquiry_stock,
            "tableRowCounts": row_counts,
            "routerBuddyIds": PROFILES, "fixedTimestamp": AT,
            "secret": "ab" * 32, "serviceToken": "fixture-service-token",
            "boundary": "Base BoardService operations, message writers and InquiryBridge journal writers in process; synthetic native discovery, execution results and absent-process evidence; no daemon/IPC/model/account read. All stored rows come from base writers without SQL seeds or historical-form patches. Generation uses a canonical private path and synthetic inode; text templates retain source digests. load_fixture binds private paths, stable path/inode identities and dependent hashes before acceptance; this preparation is not migration or new native execution.",
            "pythonVersion": sys.version.split()[0],
            "pythonInterpreter": FIXTURE_ROOT_TOKEN + "/base/.venv/bin/python" if args.python is None else "<prepared-python>",
            "restoreInterface": f"load_fixture(state: Path) -> dict; empty private state directory; returns source metadata plus state, fixtureRoot, operations and bindings; schema stays {FLOOR_SCHEMA}; baseline only after return",
            "schemaSha256": digest(json_text([list(row) for row in source_schema]).encode("utf-8")),
            "sqlSha256": digest(sql_path.read_bytes()), "operationsSha256": digest((output / "operations.json").read_bytes()),
            "catalogSha256": digest((output / "catalog.json").read_bytes()),
            "resourcesSha256": digest((output / "workspace-resources.json").read_bytes())}
        metadata["loadedSourceModules"] = sorted(str(Path(module.__file__).resolve().relative_to(source))
            for name, module in sys.modules.items() if name.startswith("hey_my_buddy.") and getattr(module, "__file__", None))
        metadata["generatorSha256"] = digest(Path(__file__).read_bytes())
        (output / "metadata.json").write_bytes(
            (json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))
        # Export an interrupted journal through the same released writers,
        # after the immutable floor stock above has already been captured.
        # This supplementary scenario precedes the retained deletion mark.
        # The original exported board still contains that independent stock.
        with store.db.write() as connection:
            connection.execute("DELETE FROM macro_task_deletions")
        future = "2026-01-03T00:00:00.000Z"
        with patch.object(store.workflow, "now", return_value=future):
            current_adopted = call("workflow_get", {"runId": adopted["runId"]})
            started_plan = internal_call("cleanup_plan", {
                "runId": adopted["runId"], "commandId": "supplement-started-plan",
                "expectedRevision": current_adopted["revision"], **adopted["control"]})
            with patch.object(workspace, "cleanup_remove", side_effect=RuntimeError("fixture interrupted before removal")):
                try:
                    internal_call("cleanup_apply", {
                        "runId": adopted["runId"], "commandId": "supplement-started-apply",
                        "expectedRevision": started_plan["targetRevision"],
                        "planId": started_plan["plan"]["planId"], "confirmPath": started_plan["plan"]["path"],
                        **adopted["control"]})
                except RuntimeError as error:
                    assert str(error) == "fixture interrupted before removal"
                else:
                    raise AssertionError("The floor writer did not enter its interrupted removal")
        with store.db.read() as connection:
            journal = connection.execute("SELECT * FROM workspace_cleanup_plans WHERE plan_id=?",
                                         (started_plan["plan"]["planId"],)).fetchone()
            assert journal["state"] == "applying"
            columns = ",".join('"' + name + '"' for name in journal.keys())
            values = ",".join(connection.execute("SELECT quote(?)", (value,)).fetchone()[0] for value in journal)
        supplement = ("-- Interrupted cleanup row written by 0.54.1 cleanup_plan and cleanup_apply.\n"
                      "-- Original floor stock stays unchanged; load this row for 31 -> 32 preservation checks.\n"
                      "DELETE FROM macro_task_deletions;\n"
                      f"INSERT INTO workspace_cleanup_plans({columns}) VALUES({values});\n")
        (output / "schema-31-cleanup-stock.sql").write_text(
            supplement.replace(str(work), FIXTURE_ROOT_TOKEN), encoding="utf-8", newline="\n")
        if args.cleanup_stock_for:
            fixed = args.cleanup_stock_for.resolve()
            row = {name: value.replace(str(work), FIXTURE_ROOT_TOKEN) if isinstance(value, str) else value
                   for name, value in dict(journal).items()}
            stock = bind_cleanup_stock((fixed / "board.sql").read_text(encoding="utf-8"),
                                       sql_path.read_text(encoding="utf-8"), row)
            (fixed / "schema-31-cleanup-stock.sql").write_text(stock, encoding="utf-8", newline="\n")
            fixed_metadata = json.loads((fixed / "metadata.json").read_text(encoding="utf-8"))
            fixed_metadata["cleanupStockGeneratorSha256"] = digest(Path(__file__).read_bytes())
            fixed_metadata["cleanupStockSha256"] = digest(stock.encode("utf-8"))
            fixed_metadata["cleanupStockBaseSha256"] = digest((fixed / "board.sql").read_bytes())
            fixed_metadata["cleanupStockGenerationCommand"] = (
                "python packaging/generate-upgrade-fixture.py" +
                (" --python <prepared-python>" if args.python else " --offline" if args.offline else "") +
                " --work-dir <new-private-tmp-dir> --output-dir <new-generated-stock-dir>"
                " --cleanup-stock-for tests/fixtures/upgrade-floor")
            (fixed / "metadata.json").write_text(
                json.dumps(fixed_metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        # Keep the frozen base export and its oracle intact. Generate an
        # independent read-only conclusion with the released buggy writer and
        # export only its new rows; no existing floor row is patched into shape.
        with store.db.read() as connection:
            tables = [row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
            before = {table: {row['rowid']: dict(row) for row in
                       connection.execute(f'SELECT rowid AS rowid,* FROM "{table}"')}
                      for table in tables}
        previous_time = clock[0]
        clock[0] = "2026-01-04T00:00:00.000Z"
        # The released submit writer accepts a cwd inside an existing checkout.
        # Its reservation stored that cwd, while its sealed manifest stored the
        # checkout root. Keep this distinct row shape in the supplement.
        reader_cwd = work / "workspaces" / "accepted" / "fixture-subdirectory"
        reader_cwd.mkdir()
        reader = call("workflow_submit", {
            "requestId": "fixture-concluded-reader", "hostId": "fixture-host",
            "submissionToken": "fixture-submission-token-concluded-reader", "task": "fixture read-only conclusion",
            "harness": "codex", "provider": "openai", "model": "fixture-alpha", "effort": "high",
            "cwd": str(reader_cwd),
            "executionWorkspace": {"kind": "existing", "access": "read"},
            "macroTask": {"title": "Read-only conclusion reservation stock"},
        })
        reader_claim = admit(nonce, reader['runId'])
        report(reader_claim, nonce, status="failed", result={"status": "failed"})
        clock[0] = "2026-01-04T00:01:00.000Z"
        ended_reader = call("workflow_conclude", {
            "runId": reader['runId'], "note": "Fixture Host ends the read-only inspection", **reader['control'],
        })
        with store.db.read() as connection:
            reservation = connection.execute("SELECT state,released_at,path FROM workspace_reservations WHERE holder_task_id=?",
                                             (reader['runId'],)).fetchone()
            assert tuple(reservation) == ('held', None, str(reader_cwd)), tuple(reservation)
            stock = {}
            for table in tables:
                rows = [dict(row) for row in connection.execute(f'SELECT rowid AS rowid,* FROM "{table}" ORDER BY rowid')]
                assert all(row == before[table][row['rowid']] for row in rows if row['rowid'] in before[table]), table
                added = [row for row in rows if row['rowid'] not in before[table]]
                if added:
                    stock[table] = added
        clock[0] = previous_time
        stock = {table: [{name: value.replace(str(work), FIXTURE_ROOT_TOKEN) if isinstance(value, str) else value
                          for name, value in row.items()} for row in rows] for table, rows in stock.items()}
        if args.reservation_stock_for:
            fixed = args.reservation_stock_for.resolve()
            stock = bind_floor_stock((fixed / "board.sql").read_text(encoding="utf-8"),
                                     sql_path.read_text(encoding="utf-8"), stock)
        header = ("-- Read-only existing conclusion written by the 0.54.1 floor writers.\n"
                  "-- The held reservation is the writer defect; load before the upgrade chain.\n")
        with sqlite3.connect(':memory:') as connection:
            supplement = header + insert_stock(connection, stock)
        (output / 'schema-30-reservation-stock.sql').write_text(supplement, encoding='utf-8', newline='\n')
        if args.reservation_stock_for:
            (fixed / 'schema-30-reservation-stock.sql').write_text(supplement, encoding='utf-8', newline='\n')
            fixed_metadata = json.loads((fixed / 'metadata.json').read_text(encoding='utf-8'))
            fixed_metadata.update(
                reservationStockGeneratorSha256=digest(Path(__file__).read_bytes()),
                reservationStockSha256=digest(supplement.encode('utf-8')),
                reservationStockBaseSha256=digest((fixed / 'board.sql').read_bytes()),
                reservationStockRunId=reader['runId'],
                reservationStockConcludedAt=ended_reader['hostConclusion']['createdAt'],
                reservationStockGenerationCommand=(
                    "python packaging/generate-upgrade-fixture.py" +
                    (" --python <prepared-python>" if args.python else " --offline" if args.offline else "") +
                    " --work-dir <new-private-tmp-dir>"
                    " --output-dir <new-generated-stock-dir> --reservation-stock-for tests/fixtures/upgrade-floor"),
            )
            (fixed / 'metadata.json').write_text(
                json.dumps(fixed_metadata, ensure_ascii=False, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        if args.delivered_stock_for:
            # Reopen only the digest observer. The fixture's fixed base export
            # was already closed, and this independent run gets its own stock.
            hashing.enter_context(patch.object(hashlib, 'sha256', recorded_sha256))
            before_resources = export_resources(work, workspace, preimages)
            with store.db.read() as connection:
                tables = [row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
                before = {table: {row['rowid']: dict(row) for row in
                           connection.execute(f'SELECT rowid AS rowid,* FROM "{table}"')}
                          for table in tables}
            clock[0] = '2026-01-05T00:00:00.000Z'
            delivered = call('workflow_submit', {
                'requestId': 'fixture-schema33-delivered', 'hostId': 'fixture-host',
                'submissionToken': 'fixture-submission-token-schema33-delivered',
                'task': 'Inspect the accepted checkout after upgrade',
                'harness': 'codex', 'provider': 'openai', 'model': 'fixture-alpha', 'effort': 'high',
                'cwd': str(work / 'workspaces' / 'accepted'),
                'executionWorkspace': {'kind': 'existing', 'access': 'read'},
                'macroTask': {'title': 'Schema 33 delivered v3 stock',
                              'description': '  Goal from the 0.54.1 writer.\nPreserve this line.  '},
            })
            delivered_claim = admit(nonce, delivered['runId'])
            delivered_manifest = delivered_claim['turn']['input']['executionWorkspace']
            delivered_seal = workspace.seal(work / 'state', delivered_manifest, delivered['runId'],
                                            delivered_claim['attempt']['attemptId'])
            report(delivered_claim, nonce, status='ok', result={
                'status': 'ok', 'turn': completed_record(delivered_claim, 'schema33-delivered'),
                'workspaceSeal': delivered_seal, 'processState': {'shutdownConfirmed': True}, 'fixture': True,
            })
            delivered_view = call('workflow_get', {'runId': delivered['runId']})
            assert delivered_view['state'] == 'delivered', delivered_view
            with store.db.read() as connection:
                stock = {}
                for table in tables:
                    rows = [dict(row) for row in connection.execute(f'SELECT rowid AS rowid,* FROM "{table}" ORDER BY rowid')]
                    assert all(row == before[table][row['rowid']] for row in rows if row['rowid'] in before[table]), table
                    added = [row for row in rows if row['rowid'] not in before[table]]
                    if added:
                        stock[table] = added
            stock = {table: [{name: value.replace(str(work), FIXTURE_ROOT_TOKEN) if isinstance(value, str) else value
                              for name, value in row.items()} for row in rows] for table, rows in stock.items()}
            fixed = args.delivered_stock_for.resolve()
            stock = bind_floor_stock((fixed / 'board.sql').read_text(encoding='utf-8'),
                                     sql_path.read_text(encoding='utf-8'), stock)
            with sqlite3.connect(':memory:') as connection:
                supplement = ('-- Delivered v3 run from the 0.54.1 floor writers; load with its physical resources.\n'
                              + insert_stock(connection, stock))
            after_resources = export_resources(work, workspace, preimages)
            before_objects = {item['oid'] for item in before_resources['gitObjects']}
            before_hashes = {item['oldSha256'] for item in before_resources['hashBindings']}
            assert all(after_resources['files'].get(key) == value
                       for key, value in before_resources['files'].items())
            assert all(after_resources['refs'].get(key) == value
                       for key, value in before_resources['refs'].items())
            delta = {
                'format': 1,
                'gitObjects': [item for item in after_resources['gitObjects'] if item['oid'] not in before_objects],
                'hashBindings': [item for item in after_resources['hashBindings']
                                 if item['oldSha256'] not in before_hashes],
                'files': {key: value for key, value in after_resources['files'].items()
                          if key not in before_resources['files']},
                'refs': {key: value for key, value in after_resources['refs'].items()
                         if key not in before_resources['refs']},
            }
            resources_text = json.dumps(delta, ensure_ascii=False, indent=2, sort_keys=True) + '\n'
            for target in (output, fixed):
                (target / 'schema-30-delivered-stock.sql').write_text(supplement, encoding='utf-8', newline='\n')
                (target / 'schema-30-delivered-resources.json').write_text(resources_text, encoding='utf-8', newline='\n')
            fixed_metadata = json.loads((fixed / 'metadata.json').read_text(encoding='utf-8'))
            fixed_metadata.update(
                deliveredStockGeneratorSha256=digest(Path(__file__).read_bytes()),
                deliveredStockBaseSha256=digest((fixed / 'board.sql').read_bytes()),
                deliveredStockSqlSha256=digest(supplement.encode('utf-8')),
                deliveredStockResourcesSha256=digest(resources_text.encode('utf-8')),
                deliveredStockRunId=delivered['runId'],
                deliveredStockControl=delivered['control'],
                deliveredStockArtifactId=delivered_view['finalArtifactId'],
                deliveredStockGenerationCommand=(
                    'python packaging/generate-upgrade-fixture.py'
                    + (' --python <prepared-python>' if args.python else ' --offline' if args.offline else '')
                    + ' --work-dir <new-private-tmp-dir> --output-dir <new-generated-stock-dir>'
                    + ' --delivered-stock-for tests/fixtures/upgrade-floor'),
            )
            (fixed / 'metadata.json').write_text(
                json.dumps(fixed_metadata, ensure_ascii=False, indent=2, sort_keys=True) + '\n', encoding='utf-8')
            hashing.close()
        if args.workspace_growth_stock_for:
            # This pending continuation is produced entirely by released
            # submit/result/continue writers, after the frozen base export.
            hashing.enter_context(patch.object(hashlib, 'sha256', recorded_sha256))
            before_resources = export_resources(work, workspace, preimages)
            with store.db.read() as connection:
                tables = [row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
                before = {table: {row['rowid']: dict(row) for row in connection.execute(
                    f'SELECT rowid AS rowid,* FROM "{table}"')} for table in tables}
            clock[0] = '2026-01-05T01:00:00.000Z'
            pending = call('workflow_submit', {
                'requestId': 'fixture-growth-floor-pending', 'hostId': 'fixture-host',
                'submissionToken': 'fixture-growth-floor-token',
                'task': 'Continue a released-writer workspace',
                'harness': 'codex', 'provider': 'openai', 'model': 'fixture-alpha', 'effort': 'high',
                'requiredCapabilities': ['workspace'],
                'exclusiveResources': ['fixture:exclusive'],
                'cwd': str(work / 'workspaces/accepted'),
                'executionWorkspace': {'kind': 'existing', 'access': 'read',
                                       'base': {'kind': 'commit', 'ref': WORKSPACE_INPUT},
                                       'targetRef': 'refs/heads/fixture-recorded-target'},
                'macroTask': {'title': 'Released floor continuation stock'},
            })
            pending_claim = admit(nonce, pending['runId'])
            pending_manifest = pending_claim['turn']['input']['executionWorkspace']
            pending_seal = workspace.seal(work / 'state', pending_manifest, pending['runId'],
                                          pending_claim['attempt']['attemptId'])
            report(pending_claim, nonce, status='ok', result={
                'status': 'ok', 'turn': completed_record(pending_claim, 'growth-floor-pending'),
                'workspaceSeal': pending_seal, 'processState': {'shutdownConfirmed': True},
            })
            pending_view = call('workflow_get', {'runId': pending['runId']})
            assert pending_view['state'] == 'delivered'
            call('workflow_continue', {
                'runId': pending['runId'], 'commandId': 'fixture-growth-floor-continue',
                'expectedRevision': pending_view['revision'], 'input': 'Prepared later by the upgraded writer',
                **pending['control'],
            })
            abandoned = call('workflow_submit', {
                'requestId': 'fixture-growth-floor-abandoned', 'hostId': 'fixture-host',
                'submissionToken': 'fixture-growth-floor-abandoned-token',
                'task': 'Preserve an abandoned out-of-scope site',
                'harness': 'codex', 'provider': 'openai', 'model': 'fixture-alpha', 'effort': 'high',
                'cwd': str(work / 'workspaces/failed'),
                'executionWorkspace': {'kind': 'existing', 'access': 'full',
                                       'accessNote': 'Fixture abandoned site',
                                       'writeScope': ['fixture.txt']},
                'macroTask': {'title': 'Released abandoned-site stock'},
            })
            abandoned_claim = admit(nonce, abandoned['runId'])
            abandoned_path = work / 'workspaces/failed/abandoned-edge.txt'
            abandoned_path.write_bytes(b'fixture abandoned site\n')
            try:
                workspace.seal(work / 'state', abandoned_claim['turn']['input']['executionWorkspace'],
                               abandoned['runId'], abandoned_claim['attempt']['attemptId'])
            except BoardError as error:
                assert error.code == 'WORKSPACE_SCOPE_VIOLATION', error
            else:
                raise AssertionError('Expected a scope conflict for abandoned-site stock')
            report(abandoned_claim, nonce, status='failed', result={
                'status': 'failed', 'workspaceSealError': seal_error,
                'processState': {'shutdownConfirmed': True},
            })
            abandoned_view = call('workflow_get', {'runId': abandoned['runId']})
            conflict = abandoned_view['workspaceConflicts'][0]
            call('workflow_workspace_resolve', {
                'runId': abandoned['runId'], 'commandId': 'fixture-growth-floor-abandon',
                'expectedRevision': abandoned_view['revision'], 'conflictId': conflict['conflictId'],
                'observedFingerprint': conflict['observedFingerprint'], 'action': 'abandon',
                'note': 'Preserve the full out-of-scope site as fixture evidence',
                **abandoned['control'],
            })
            # An actual private Git stash makes the released shared-refs writer
            # retain a nonempty observation and a recoverable refs/stash object.
            stash_path = work / 'workspaces/delivered/stash-marker.txt'
            stash_path.write_bytes(b'fixture shared stash stock\n')
            run(['git', '-C', str(work / 'workspaces/delivered'), 'stash', 'push', '-u',
                 '-m', 'fixture-growth-stash', '--', 'stash-marker.txt'])
            stash_ids = {}
            for label in ('observed', 'unknown'):
                submitted = call('workflow_submit', {
                    'requestId': 'fixture-growth-floor-stash-' + label, 'hostId': 'fixture-host',
                    'submissionToken': 'fixture-growth-floor-stash-token-' + label,
                    'task': 'Inspect shared stash ' + label,
                    'harness': 'codex', 'provider': 'openai', 'model': 'fixture-alpha', 'effort': 'high',
                    'cwd': str(work / 'workspaces/accepted'),
                    'executionWorkspace': {'kind': 'existing', 'access': 'read'},
                    'macroTask': {'title': 'Released shared-stash ' + label + ' stock'},
                })
                stash_ids[label] = submitted['runId']
                observation = (patch.object(workspace, 'shared_stash_inventory',
                                            side_effect=BoardError('FIXTURE_STASH_UNKNOWN', 'Synthetic Git read failure'))
                               if label == 'unknown' else ExitStack())
                with observation:
                    claimed = admit(nonce, submitted['runId'])
                    report(claimed, nonce, status='failed', result={
                        'status': 'failed', 'processState': {'shutdownConfirmed': True},
                    })
            # The released standalone writer freezes the repository path in
            # its first input. Use a nested cwd so the later project-path
            # conversion cannot accidentally reuse the submitted cwd.
            standalone = call('workflow_submit', {
                'requestId': 'fixture-growth-floor-standalone', 'hostId': 'fixture-host',
                'submissionToken': 'fixture-growth-floor-standalone-token',
                'task': 'Inspect the repository from a nested checkout directory',
                'harness': 'codex', 'provider': 'openai', 'model': 'fixture-alpha', 'effort': 'high',
                'cwd': str(reader_cwd),
                'executionWorkspace': {'kind': 'existing', 'access': 'read'},
            })
            standalone_claim = admit(nonce, standalone['runId'])
            report(standalone_claim, nonce, status='failed', result={
                'status': 'failed', 'processState': {'shutdownConfirmed': True},
            })
            # Declining assistance with autoContinue writes a helper
            # continuation even though no child was admitted.
            declined = call('workflow_submit', {
                'requestId': 'fixture-growth-floor-declined', 'hostId': 'fixture-host',
                'submissionToken': 'fixture-growth-floor-declined-token',
                'task': 'Ask for assistance and continue after a decline',
                'harness': 'codex', 'provider': 'openai', 'model': 'fixture-alpha', 'effort': 'high',
                'cwd': str(work / 'workspaces/cancelled'),
                'executionWorkspace': {'kind': 'existing', 'access': 'read'},
                'macroTask': {'title': 'Released declined-assistance stock'},
            })
            declined_claim = admit(nonce, declined['runId'])
            declined_manifest = declined_claim['turn']['input']['executionWorkspace']
            declined_seal = workspace.seal(work / 'state', declined_manifest, declined['runId'],
                                           declined_claim['attempt']['attemptId'])
            declined_record = completed_record(declined_claim, 'growth-floor-declined')
            declined_record['outcome'] = {
                'disposition': 'assistance', 'summary': 'Request optional assistance',
                'remaining': [], 'decisions': [], 'artifacts': [],
                'request': {'summary': 'Optional fixture assistance', 'attempted': 'Inspected the input',
                            'neededWork': ['One review'], 'expectedArtifacts': ['One review'],
                            'acceptance': 'Record the Host decision'},
            }
            report(declined_claim, nonce, status='ok', result={
                'status': 'ok', 'turn': declined_record, 'workspaceSeal': declined_seal,
                'processState': {'shutdownConfirmed': True},
            })
            declined_view = call('workflow_get', {'runId': declined['runId']})
            assert declined_view['state'] == 'awaiting-host' and declined_view['activeRequest']
            call('workflow_decide', {
                'runId': declined['runId'], 'requestId': declined_view['activeRequest']['requestId'],
                'commandId': 'fixture-growth-floor-decline', 'expectedRevision': declined_view['revision'],
                'decision': 'decline', 'autoContinue': True, 'note': 'Continue without a helper',
                **declined['control'],
            })
            # Retired command receipts must come from the released floor's own
            # writers. This plain task has no workflow governance and no process
            # is launched; its result uses the same synthetic receipt path above.
            plain_cwd = work / 'plain-command'
            plain_cwd.mkdir()
            plain = store.task_submit({
                'requestId': 'fixture-retired-command-receipts', 'adapter': 'command',
                'argv': ['fixture-never-executed'], 'cwd': str(plain_cwd),
                'task': 'Retained receipts of retired task operations', 'expectedSeconds': 60,
            })['task']
            store.task_cancel({'runId': plain['runId'], 'note': 'Prepare stopped retry stock'})
            store.task_retry({'runId': plain['runId'], 'note': 'Released retry receipt'},
                             command_id='fixture-retired-task-retry')
            plain_claim = admit(nonce, plain['runId'])
            report(plain_claim, nonce, status='ok', result={'status': 'ok'})
            store.task_acknowledge({'runId': plain['runId'], 'note': 'Released acknowledgement receipt'},
                                   command_id='fixture-retired-task-acknowledge')
            with store.db.read() as connection:
                stock = {}
                for table in tables:
                    rows = [dict(row) for row in connection.execute(f'SELECT rowid AS rowid,* FROM "{table}" ORDER BY rowid')]
                    if any(row != before[table][row['rowid']] for row in rows if row['rowid'] in before[table]):
                        raise ValueError(f'Released growth stock changed an existing {table} row')
                    added = [row for row in rows if row['rowid'] not in before[table]]
                    if added:
                        stock[table] = added
            stock = {table: [{name: value.replace(str(work), FIXTURE_ROOT_TOKEN)
                              if isinstance(value, str) else value for name, value in row.items()}
                             for row in rows] for table, rows in stock.items()}
            fixed = args.workspace_growth_stock_for.resolve()
            stock = bind_floor_stock((fixed / 'board.sql').read_text(encoding='utf-8'),
                                     sql_path.read_text(encoding='utf-8'), stock)
            with sqlite3.connect(':memory:') as connection:
                sql = ('-- Pending continuation from released 0.54.1 writers.\n'
                       + insert_stock(connection, stock))
            after_resources = export_resources(work, workspace, preimages)
            if any(after_resources['files'].get(key) != value
                   for key, value in before_resources['files'].items()):
                raise ValueError('Released growth stock changed an existing physical file')
            before_objects = {item['oid'] for item in before_resources['gitObjects']}
            before_hashes = {item['oldSha256'] for item in before_resources['hashBindings']}
            delta = {'format': 1,
                     'gitObjects': [item for item in after_resources['gitObjects'] if item['oid'] not in before_objects],
                     'hashBindings': [item for item in after_resources['hashBindings']
                                      if item['oldSha256'] not in before_hashes],
                     'files': {key: value for key, value in after_resources['files'].items()
                               if key not in before_resources['files']},
                     'refs': {key: value for key, value in after_resources['refs'].items()
                              if key not in before_resources['refs']}}
            resources = json.dumps(delta, ensure_ascii=False, indent=2, sort_keys=True) + '\n'
            for target in (output, fixed):
                (target / 'schema-30-workspace-growth-stock.sql').write_text(sql, encoding='utf-8', newline='\n')
                (target / 'schema-30-workspace-growth-resources.json').write_text(resources, encoding='utf-8', newline='\n')
            fixed_metadata = json.loads((fixed / 'metadata.json').read_text(encoding='utf-8'))
            fixed_metadata.update(growth30WriterCommit=FLOOR_COMMIT,
                                  growth30BaseSha256=digest((fixed / 'board.sql').read_bytes()),
                                  growth30SqlSha256=digest(sql.encode()),
                                  growth30ResourcesSha256=digest(resources.encode()),
                                  growth30GeneratorSha256=digest(Path(__file__).read_bytes()),
                                  growth30RunId=pending['runId'],
                                  growth30StandaloneRunId=standalone['runId'],
                                  growth30DeclinedRunId=declined['runId'],
                                  growth30AbandonedRunId=abandoned['runId'],
                                  growth30StashRunIds=stash_ids)
            (fixed / 'metadata.json').write_text(
                json.dumps(fixed_metadata, ensure_ascii=False, indent=2, sort_keys=True) + '\n', encoding='utf-8')
            hashing.close()
    print(json.dumps(verify(output, work / "restored.sqlite3"), ensure_ascii=False))


def populate_schema33(args):
    """Append only schema-33 writer facts after the frozen floor upgrade chain."""
    from unittest.mock import patch
    from hey_my_buddy.blackboard.service.service import BoardService, call_operation
    from hey_my_buddy.blackboard.service.live_registry import LiveRegistry
    from hey_my_buddy.blackboard.store.store import BoardStore
    from hey_my_buddy.blackboard.tasks import workspace

    work = args.work_dir.resolve()
    source = work / "schema33-source"
    import hey_my_buddy
    if Path(hey_my_buddy.__file__).resolve() != source / "src/hey_my_buddy/__init__.py":
        raise ValueError("Schema-33 stock must run from its archived source")
    with sqlite3.connect(work / "state/board.sqlite3") as connection:
        if connection.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] != "33":
            raise ValueError("Schema-33 writer requires the privately upgraded floor")

    preimages = {}
    native_sha256 = hashlib.sha256

    def recorded_sha256(data=b"", **kwargs):
        result = native_sha256(data, **kwargs)
        caller = sys._getframe(1)
        ascii_json = caller.f_globals.get("__name__") in {
            "hey_my_buddy.blackboard.tasks.workspace", "hey_my_buddy.blackboard.tasks.workspace_identity"}
        preimages[result.hexdigest()] = (bytes(data).decode("utf-8"), ascii_json)
        return result

    def rows(connection):
        return {table: {row["rowid"]: dict(row) for row in connection.execute(
                    f'SELECT rowid AS rowid,* FROM "{table}"')}
                for (table,) in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")}

    with ExitStack() as stack:
        stack.enter_context(patch.object(hashlib, "sha256", recorded_sha256))
        stack.enter_context(patch("uuid.uuid4", side_effect=(uuid.UUID(int=n) for n in itertools.count(10000))))
        before_resources = export_resources(work, workspace, preimages)
        with sqlite3.connect(work / "state/board.sqlite3") as connection:
            connection.row_factory = sqlite3.Row
            before = rows(connection)
        store = BoardStore(work / "state", clock=lambda: "2026-01-06T00:00:00.000Z")
        service = BoardService(store, token="fixture-service-token", control={},
                               on_stop=lambda p: p, on_restart=lambda p: p, live_registry=LiveRegistry())
        requests = (
            ("macro", {"macroTask": {"title": "Schema 33 workspace reference stock",
                                      "goal": "Inspect the archived schema 33 workspace manifest."}}),
            ("standalone", {}),
        )
        produced = {}
        cleanup_plans = {}
        for label, presentation in requests:
            result = call_operation(service, "workflow_submit", {
                "requestId": "fixture-growth-33-" + label,
                "hostId": "fixture-host",
                "submissionToken": "fixture-growth-33-token-" + label,
                "task": "Inspect a schema 33 workspace manifest",
                "harness": "codex", "provider": "openai", "model": "fixture-alpha", "effort": "high",
                "cwd": str(work / "workspaces/delivered"),
                "executionWorkspace": {"kind": "existing", "access": "read"},
                **presentation,
            })
            produced[label] = result["runId"]
            if label == "standalone":
                # The schema-33 writers copy the conclusion's retired control
                # facts into cleanup evidence. Read-only queued work can be
                # cancelled and concluded without a native execution or seal.
                call_operation(service, "workflow_cancel", {
                    "runId": result["runId"], **result["control"],
                    "commandId": "fixture-growth-33-cancel", "note": "Fixture cleanup conclusion",
                })
                call_operation(service, "workflow_conclude", {
                    "runId": result["runId"], **result["control"],
                    "note": "Fixture cleanup conclusion",
                })
            plan = store.workflow.cleanup_plan({"runId": result["runId"]})["plan"]
            assert plan["state"] == "blocked" and plan["evidence"]["ownerGeneration"] == 1
            conclusion = plan["evidence"]["hostConclusion"]
            if label == "standalone":
                assert conclusion["ownerGeneration"] == 1 and conclusion["runRevision"] > 0
            else:
                assert conclusion is None
            cleanup_plans[label] = plan["planId"]
        with sqlite3.connect(work / "state/board.sqlite3") as connection:
            connection.row_factory = sqlite3.Row
            after = rows(connection)
        stock = {}
        for table, current in after.items():
            if any(row != before[table][rowid] for rowid, row in current.items() if rowid in before[table]):
                raise ValueError(f"Schema-33 stock unexpectedly changed existing {table} rows")
            added = [row for rowid, row in sorted(current.items()) if rowid not in before[table]]
            if added:
                stock[table] = added
        stock = {table: [{name: value.replace(str(work), FIXTURE_ROOT_TOKEN)
                          if isinstance(value, str) else value for name, value in row.items()}
                         for row in table_rows] for table, table_rows in stock.items()}
        fixed = args.workspace_growth_stock_for.resolve()
        stock = bind_floor_stock((fixed / "board.sql").read_text(encoding="utf-8"),
                                 (args.output_dir / "board.sql").read_text(encoding="utf-8"), stock)
        with sqlite3.connect(":memory:") as connection:
            sql = ("-- Schema-33 rows from archived e3459d8 after the frozen floor upgrade chain.\n"
                   + insert_stock(connection, stock))
        after_resources = export_resources(work, workspace, preimages)
        before_objects = {item["oid"] for item in before_resources["gitObjects"]}
        before_hashes = {item["oldSha256"] for item in before_resources["hashBindings"]}
        for field in ("files", "refs"):
            if any(after_resources[field].get(key) != value
                   for key, value in before_resources[field].items()):
                raise ValueError(f"Schema-33 stock changed a pre-existing {field} entry")
        delta = {"format": 1,
                 "gitObjects": [item for item in after_resources["gitObjects"] if item["oid"] not in before_objects],
                 "hashBindings": [item for item in after_resources["hashBindings"]
                                  if item["oldSha256"] not in before_hashes],
                 "files": {key: value for key, value in after_resources["files"].items()
                           if key not in before_resources["files"]},
                 "refs": {key: value for key, value in after_resources["refs"].items()
                          if key not in before_resources["refs"]}}
        resources = json.dumps(delta, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        sql_name = "schema-33-workspace-growth-stock.sql"
        resource_name = "schema-33-workspace-growth-resources.json"
        for target in (args.output_dir, fixed):
            (target / sql_name).write_text(sql, encoding="utf-8", newline="\n")
            (target / resource_name).write_text(resources, encoding="utf-8", newline="\n")
        metadata = json.loads((fixed / "metadata.json").read_text(encoding="utf-8"))
        metadata.update(growth33WriterCommit=SCHEMA33_WRITER_COMMIT,
                        growth33BaseSha256=digest((fixed / "board.sql").read_bytes()),
                        growth33SqlSha256=digest(sql.encode()),
                        growth33ResourcesSha256=digest(resources.encode()),
                        growth33GeneratorSha256=digest(Path(__file__).read_bytes()),
                        growth33RunIds=produced,
                        growth33CleanupPlans=cleanup_plans)
        (fixed / "metadata.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def export_resources(work, workspace, preimages):
    def template(text):
        return text.replace(str(work), FIXTURE_ROOT_TOKEN)

    identities, checkouts = {}, {}
    for label in ("delivered", "accepted", "failed", "cancelled", "adopted",
                  "partial-failed", "partial-interrupted", "rejected-turn", "rejected-seal"):
        checkout = ((work / "state" / "workspaces") if label == "adopted" else (work / "workspaces"))
        if label == "adopted":
            checkout = next(path / "checkout" for path in checkout.iterdir()
                            if path.is_dir() and (path / "checkout").exists()
                            and (path / "checkout" / "outside.txt").exists())
        else:
            checkout /= label
        actual = workspace.inspect(str(checkout))
        checkouts[label] = template(actual["checkoutRoot"])
        for role, path in (("checkoutId", actual["gitDir"]), ("repositoryId", actual["repositoryPath"])):
            if role in actual:
                identities[actual[role]] = template(path)
    repository = work / "repository"
    # Git refs, object IDs and types here use ASCII syntax, within UTF-8.
    refs = dict(line.split(" ") for line in subprocess.check_output(
        ["git", "-C", str(repository), "for-each-ref", "--format=%(refname) %(objectname)",
         "refs/hey-my-buddy/", "refs/stash"],
        text=True, encoding="utf-8").splitlines())
    # The fixed input is a root commit: its complete reachable object closure is
    # tiny. Export raw object bytes as hex so no generating repository is needed.
    oids = sorted({line.split(" ")[0] for line in subprocess.check_output(
        ["git", "-C", str(repository), "rev-list", "--objects", WORKSPACE_INPUT, *refs.values()],
        text=True, encoding="utf-8").splitlines()})
    objects = []
    for oid in oids:
        kind = subprocess.check_output(["git", "-C", str(repository), "cat-file", "-t", oid],
                                       text=True, encoding="utf-8").strip()
        data = subprocess.check_output(["git", "-C", str(repository), "cat-file", kind, oid])
        objects.append({"oid": oid, "type": kind, "hex": data.hex()})
    files = {str(path.relative_to(work / "state")): template(path.read_text(encoding="utf-8"))
             for folder in ("workspaces", "harnesses", "sessions", "attempts")
             for path in sorted((work / "state" / folder).rglob("*"))
             if path.is_file() and path.suffix in {".json", ".jsonl", ".patch"}}
    # Emit only path/identity-dependent hashes, in dependency order. Immutable
    # Git and path-free native/history facts need no rebinding.
    selected = dict.fromkeys(identities)
    recipes = []
    pending = {key: value for key, value in preimages.items() if key not in identities}
    while True:
        ready = [(key, value) for key, value in pending.items()
                 if str(work) in value[0] or any(old in value[0] for old in selected)]
        if not ready:
            break
        for key, (payload, ascii_json) in ready:
            selected[key] = None
            recipes.append({"oldSha256": key, "template": template(payload), "asciiJson": ascii_json})
            pending.pop(key)
    # Sorting by actual dependencies avoids assuming the first observation of
    # a repeated digest came before all of its dependencies were observed.
    by_hash = {recipe["oldSha256"]: recipe for recipe in recipes}
    ordered, visited = [], set(identities)

    def visit(key):
        if key in visited:
            return
        recipe = by_hash[key]
        for other in re.findall(r"[0-9a-f]{64}", recipe["template"]):
            if other in by_hash:
                visit(other)
        visited.add(key)
        ordered.append(recipe)

    for key in by_hash:
        visit(key)
    return {"format": 1, "workspaceInputCommit": WORKSPACE_INPUT, "checkouts": checkouts,
            "identities": identities, "gitObjects": objects, "refs": refs, "files": files,
            "hashBindings": ordered}


def verify(output, restored):
    metadata = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
    assert digest((output / "board.sql").read_bytes()) == metadata["sqlSha256"]
    assert digest((output / "operations.json").read_bytes()) == metadata["operationsSha256"]
    assert digest((output / "catalog.json").read_bytes()) == metadata["catalogSha256"]
    assert digest((output / "workspace-resources.json").read_bytes()) == metadata["resourcesSha256"]
    if restored.exists():
        raise ValueError("restore destination must not exist")
    with sqlite3.connect(restored) as connection:
        connection.executescript((output / "board.sql").read_text(encoding="utf-8"))
        connection.execute("PRAGMA foreign_keys=ON")
        assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert dict(connection.execute("SELECT key,value FROM meta"))["schema_version"] == str(FLOOR_SCHEMA)
        assert connection.execute("SELECT COUNT(*) FROM events WHERE kind='attempt.activity'").fetchone()[0] > 0
        assert connection.execute("SELECT COUNT(*) FROM events WHERE kind='router.claimed'").fetchone()[0] > 0
        retry = connection.execute("SELECT decision_id,task_id,requested_json FROM decision_requests "
                                   "WHERE request_id='fixture-routing-retry'").fetchone()
        assert json.loads(retry[2])["selectionRetry"] is True
        dispatches = connection.execute("SELECT d.task_id,t.request_id FROM router_dispatches d "
                                        "JOIN tasks t ON t.task_id=d.task_id WHERE d.decision_id=? "
                                        "ORDER BY t.request_id", (retry[0],)).fetchall()
        assert [row[1] for row in dispatches] == ["decision:fixture-routing-retry:0:0",
                                                     "decision:fixture-routing-retry:1:0"]
        assert retry[1] == dispatches[1][0]
        for label, decision_id in metadata["taskOnlyStock"].items():
            row = connection.execute(
                "SELECT d.status,r.requested_json,r.task_id FROM evaluation_decisions d"
                " JOIN decision_requests r ON r.decision_id=d.decision_id WHERE d.decision_id=?",
                (decision_id,)).fetchone()
            assert row is not None and json.loads(row[1])["task"]
            assert connection.execute("SELECT COUNT(*) FROM router_requests WHERE decision_id=?",
                                      (decision_id,)).fetchone()[0] == (1 if label.startswith("initial") else 2)
            assert connection.execute("SELECT COUNT(*) FROM router_dispatches WHERE decision_id=?",
                                      (decision_id,)).fetchone()[0] == (0 if label.startswith("initial") else 1)
            assert json.loads(row[1])["routingBasis"]["candidateCount"] == (1 if label.endswith("Sole") else 0)
            assert bool(json.loads(row[1]).get("selectionRetry")) == label.startswith("retry")
            if label == "retryZero":
                assert row[0] == "needs-host" and row[2] is not None
            elif label == "retrySole":
                assert row[0] == "completed" and row[2] is None
            else:
                assert row[2] is None
        assert connection.execute("SELECT COUNT(*) FROM macro_tasks").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM provider_cooling").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM macro_task_deletions").fetchone()[0] == 1
        for table in ("attempt_interruptions", "attempt_process_identities", "attempt_shutdown_evidence",
                      "workflow_suggestions", "attempt_activity", "attempt_reminders", "workflow_routes",
                      "workflow_continuations", "workflow_workspace_conflicts", "workflow_integrations",
                      "workspace_cleanup_plans", "agent_credentials", "model_service_concurrency",
                      "evaluation_catalog", "catalog_current", "catalog_pending", "catalog_observations"):
            assert connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] > 0, table
        assert set(connection.execute("SELECT kind FROM attempt_reminders")) == {
            ("expected-duration",), ("native-silence",)}
        assert set(connection.execute("SELECT attempt_id IS NULL FROM workflow_suggestions")) == {(0,), (1,)}
        assert set(connection.execute("SELECT state FROM workspace_cleanup_plans")) == {("planned",), ("applied",), ("blocked",)}
        assert connection.execute("SELECT COUNT(*) FROM workflow_continuations WHERE state='consumed'").fetchone()[0] == 1
        scope_requests = connection.execute("SELECT child_task_id,reason_params_json FROM workflow_requests"
                                            " WHERE reason_code='workspace-scope-violation'").fetchall()
        assert any(row[0] is not None for row in scope_requests)
        assert scope_requests and all("paths" not in json.loads(row[1]) for row in scope_requests)
        assert any(len(json.loads(row[0])["blockingPaths"]) == 40 for row in connection.execute(
            "SELECT evidence_json FROM workflow_workspace_conflicts"))
        assert connection.execute("SELECT COUNT(*) FROM attempt_interruptions WHERE state='settled'").fetchone()[0] == 2
        for label in ("delivered", "accepted"):
            row = connection.execute("SELECT w.state,a.result_json FROM workflow_turns w"
                                     " JOIN attempts a ON a.attempt_id=w.attempt_id WHERE w.run_id=?",
                                     (metadata["stableIds"][label],)).fetchone()
            assert row[0] == "returned"
            assert json.loads(row[1])["result"]["turn"]["outcome"]["disposition"] == "completed"
        for label, expected_state in (("partial-failed", "failed"),
                                      ("partial-interrupted", "interrupted"),
                                      ("rejected-turn", "failed"),
                                      ("rejected-seal", "failed")):
            stock = metadata["edgeStock"][label]
            row = connection.execute("SELECT w.state,a.result_json"
                                     " FROM workflow_turns w JOIN attempts a ON a.attempt_id=w.attempt_id"
                                     " WHERE w.run_id=? AND w.turn_id=? AND a.attempt_id=?",
                                     (stock["runId"], stock["turnId"], stock["attemptId"])).fetchone()
            assert row is not None and row[0] == expected_state
            result = json.loads(row[1])
            assert result["status"] == "failed"
            if label == "rejected-turn":
                assert result["result"]["microTaskError"]["code"] == "TURN_INVALID"
                assert result["result"]["turn"]["inputSha256"] == "b" * 64
            elif label == "rejected-seal":
                assert result["result"]["workspaceSeal"] == {"manifestSha256": "not-a-hash"}
                assert connection.execute("SELECT COUNT(*) FROM workflow_artifacts"
                    " WHERE turn_id=? AND kind='output'", (stock["turnId"],)).fetchone()[0] == 0
            else:
                assert result["result"]["partialWorkspaceSeal"]["changedPaths"] == ["fixture.txt"]
                if label == "partial-interrupted":
                    assert result["terminationReason"] == "interrupted"
                assert connection.execute("SELECT COUNT(*) FROM workflow_artifacts WHERE turn_id=?"
                                          " AND kind='partial-output'", (stock["turnId"],)).fetchone()[0] == 1
        assert set(dict(connection.execute("SELECT key,value FROM meta"))) == {"schema_version", "capability_secret"}
        messages = connection.execute(
            "SELECT message_id,attempt_id,inquiry_id,author_role,author_id,state,reason_code "
            "FROM messages ORDER BY rowid").fetchall()
        assert messages[0][2:] == ("fixture-inquiry", "console", "f" * 24,
                                   "unavailable", "inquiry-root-turn-ended")
        assert {row[3] for row in messages} == {None, "console", "lead"}
        assert {row[5] for row in messages} == {"answered", "unavailable"}
        assert any(row[5] == "unavailable" and row[6] == "inquiry-delivered-at-attempt-end" for row in messages)
        assert {row[0] for row in messages} == {
            item["messageId"] for item in metadata["inquiryStock"].values()}
        by_id = {row[0]: row for row in messages}
        resource_files = json.loads((output / "workspace-resources.json").read_text(encoding="utf-8"))["files"]
        for case, item in metadata["inquiryStock"].items():
            row = by_id[item["messageId"]]
            assert (row[1], row[2]) == (item["attemptId"], item["inquiryId"])
            if item.get("journal"):
                if case == "missingJournal":
                    assert item["journal"] not in resource_files
                else:
                    assert item["journal"] in resource_files
        states = dict(connection.execute("SELECT run_id,state FROM workflow_runs"))
        assert states == {**{metadata["stableIds"][key]: value for key, value in
                            (("delivered", "concluded"), ("accepted", "accepted"), ("failed", "concluded"), ("cancelled", "cancelled"))},
                          **{metadata["stockIds"][key]: "accepted" for key in ("adopted", "verified", "helper", "lead")},
                          metadata["fixStock"]["target"]: "accepted",
                          **{metadata["fixStock"][key]: "cancelled" for key in ("first", "second")},
                          metadata["stockIds"]["helperParent"]: "concluded",
                          metadata["stockIds"]["leadOwned"]: "concluded",
                          **{metadata["stockIds"][key]: "cancelled" for key in ("scopeParent", "scopeHelper")},
                          **{metadata["edgeStock"][key]["runId"]: "failed" for key in
                             ("partial-failed", "partial-interrupted", "rejected-turn", "rejected-seal")}}
        fixes = connection.execute("SELECT run_id,fixed_run_id FROM workflow_fixes ORDER BY rowid").fetchall()
        assert [row[0] for row in fixes] == [metadata["fixStock"]["first"], metadata["fixStock"]["second"]]
        assert {row[1] for row in fixes} == {metadata["fixStock"]["target"]}
        schema = [list(row) for row in connection.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")]
        assert digest(json_text(schema).encode("utf-8")) == metadata["schemaSha256"]
        assert FIXTURE_ROOT_TOKEN in (output / "board.sql").read_text(encoding="utf-8")
        assert "/Users/" not in (output / "board.sql").read_text(encoding="utf-8")
        return {"integrity": "ok", "foreignKeyViolations": 0, "schema": FLOOR_SCHEMA, "states": states,
                "tables": sum(row[0] == "table" and row[1] != "sqlite_sequence" for row in schema),
                "events": connection.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                "sourceSchemaMatches": True}



def derive_legacy_stock(args):
    """Derive independent old-form fixture copies from the frozen floor rows.

    This is fixture preparation, not an upgrade or an historical writer run.
    Preserve the base export; rebind the selected input and all dependent seals
    in separate v1/v2 profiles before tests take their preservation baseline.
    """
    root = Path(__file__).resolve().parents[1]
    work, output, fixed = args.work_dir.resolve(), args.output_dir.resolve(), args.legacy_stock_for.resolve()
    if not work.is_relative_to(root / 'tmp') or not output.is_relative_to(root / 'tmp'):
        raise ValueError('Legacy derivation work and output must be under this checkout\'s tmp/')
    work.mkdir(parents=True, exist_ok=False)
    output.mkdir(parents=True, exist_ok=False)
    base_sql = (fixed / 'board.sql').read_bytes()
    base_resources = json.loads((fixed / 'workspace-resources.json').read_text())
    metadata = json.loads((fixed / 'metadata.json').read_text())
    if digest(base_sql) != metadata['sqlSha256']:
        raise ValueError('Legacy derivation requires the unchanged floor export')
    run_id = metadata['stockIds']['helperParent']
    history = {
        'manifest1To2': 'e87ac40ef5475e7fb0768a2b5b47ccd5095292f8',
        'manifest2To3': '8810d564b9b652c02d75b8fa75a50ab1349def51',
        'turnInput1To2': 'd560e1f2b11556beeb555b993ea2f726220794dc',
        'turnInput2To3': '8dc9834a1ab24355694e79b8592f03b039461814',
    }
    with sqlite3.connect(':memory:') as connection:
        connection.row_factory = sqlite3.Row
        connection.executescript(base_sql.decode())
        source_rows = {name: [dict(row) for row in connection.execute(f'SELECT rowid AS rowid,* FROM "{name}" ORDER BY rowid')]
                       for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    run = next(row for row in source_rows['workflow_runs'] if row['run_id'] == run_id)
    if run['state'] != 'concluded':
        raise ValueError('Legacy source must be concluded and have no future physical action')
    source_manifests = [json.loads(row['manifest_json']) for row in source_rows['workflow_artifacts']
                        if row['run_id'] == run_id and row['kind'] == 'input']
    source_manifests += [json.loads(row['workspace_manifest_json']) for row in source_rows['workflow_continuations']
                         if row['run_id'] == run_id and row['workspace_manifest_json'] is not None]
    workspace_ids = {value['workspaceId'] for value in source_manifests}
    if len(workspace_ids) != 2 or any(value['access'] != 'read' or value['version'] != 3 for value in source_manifests):
        raise ValueError('The fixed read-only initial and continuation manifests changed')
    task = next(row for row in source_rows['tasks'] if row['task_id'] == run_id)
    task_text = json.loads(task['spec_json'])['task']
    results = {}
    for version in (1, 2):
        substitutions = {}
        recipes = []

        def transform(value):
            if isinstance(value, list):
                return [transform(item) for item in value]
            if not isinstance(value, dict):
                return value
            updated = {key: transform(item) for key, item in value.items()}
            if (updated.get('workspaceId') in workspace_ids and updated.get('version') == 3
                    and 'checkoutRoot' in updated and 'repositoryId' in updated):
                updated['version'] = version
                if version == 1:
                    updated['integrator'] = updated['integrator']['id']
            if (updated.get('taskId') == run_id and 'executionWorkspace' in updated
                    and 'context' in updated and 'resumeMode' in updated):
                updated['version'] = version
                context = updated['context']
                context.update(task=task_text[:8000], taskTruncated=len(task_text) > 8000)
                if context.get('helperOutcomes'):
                    if len(context['helperOutcomes']) > 8:
                        raise ValueError('Legacy source exceeds the historical helper limit')
                    context['helperOutcomeTotal'] = len(context['helperOutcomes'])
                if context.get('artifacts'):
                    if len(context['artifacts']) > 8:
                        raise ValueError('Legacy source exceeds the historical artifact limit')
                    context['artifactTotal'] = len(context['artifacts'])
                if len(json_text(context).encode()) > 64 * 1024:
                    raise ValueError('Legacy source would enter the historical context truncation path')
            return updated

        def replace_hashes(text):
            return re.sub(r'[0-9a-f]{64}', lambda match: substitutions.get(match[0], match[0]), text)

        def rewrite(text):
            try:
                value = json.loads(text)
            except (ValueError, TypeError):
                return replace_hashes(text)
            changed = transform(value)
            if changed != value:
                # Preserve the actual serializer of every preimage, including
                # fsync_json's spaced, insertion-ordered receipt envelope.
                for ascii_json in (False, True):
                    for sorted_keys in (True, False):
                        for separators in ((',', ':'), (', ', ': ')):
                            options = dict(ensure_ascii=ascii_json, sort_keys=sorted_keys, separators=separators)
                            if json.dumps(value, **options) == text:
                                return replace_hashes(json.dumps(changed, **options))
                raise ValueError('Unrecognized historical JSON serializer in derived stock')
            return replace_hashes(text)

        # The floor export already orders all path-dependent preimages by
        # dependency. Legacy fields add no new edge, so reuse that order.
        for recipe in base_resources['hashBindings']:
            payload = rewrite(recipe['template'])
            if payload != recipe['template']:
                derived_sha = digest(payload.encode())
                substitutions[recipe['oldSha256']] = derived_sha
                recipes.append({**recipe, 'sourceSha256': recipe['oldSha256'],
                                'oldSha256': derived_sha, 'template': payload})
        updates, provenance = [], []
        with sqlite3.connect(':memory:') as quoting:
            def literal(value):
                return quoting.execute('SELECT quote(?)', (value,)).fetchone()[0]
            for table, rows in source_rows.items():
                for row in rows:
                    changed = {}
                    for key, value in row.items():
                        if isinstance(value, str):
                            updated = rewrite(value)
                            if updated != value:
                                changed[key] = updated
                    if changed:
                        updates.append(f'UPDATE "{table}" SET ' + ','.join(f'"{key}"={literal(value)}' for key, value in changed.items())
                                       + f' WHERE rowid={row["rowid"]};')
                        provenance.append({'table': table, 'sourceRowid': row['rowid'], 'columns': sorted(changed)})
        files = {}
        for name, content in base_resources['files'].items():
            updated = rewrite(content)
            if updated != content:
                files[name] = updated
        operation_updates = []
        for index, operation in enumerate(json.loads((fixed / 'operations.json').read_text())):
            updated = json.loads(replace_hashes(json_text(transform(operation))))
            if updated != operation:
                operation_updates.append({'sourceIndex': index, 'value': updated})
        resources = {'format': 1, 'hashBindings': recipes, 'files': files,
                     'sourceRunId': run_id, 'sourceRows': provenance, 'history': history,
                     'operationUpdates': operation_updates,
                     'sourceManifestPairs': [{'workspaceId': value['workspaceId'], 'manifestSha256': value['manifestSha256']}
                                             for value in source_manifests]}
        stem = f'schema-30-legacy-v{version}'
        sql = f'-- Derived retained-form profile v{version}; apply only to a private floor fixture before its baseline.\n' + '\n'.join(updates) + '\n'
        resource_text = json.dumps(resources, ensure_ascii=False, sort_keys=True, indent=2) + '\n'
        for destination in (output, fixed):
            (destination / (stem + '-stock.sql')).write_text(sql, encoding='utf-8', newline='\n')
            (destination / (stem + '-resources.json')).write_text(resource_text, encoding='utf-8', newline='\n')
        results[str(version)] = {'sqlSha256': digest(sql.encode()), 'resourcesSha256': digest(resource_text.encode()),
                                 'updatedRows': len(provenance), 'derivedFiles': len(files), 'derivedHashes': len(recipes)}
    metadata['legacyStock'] = {'baseSha256': digest(base_sql), 'sourceResourcesSha256': metadata['resourcesSha256'],
                               'sourceOperationsSha256': metadata['operationsSha256'],
                               'generatorSha256': digest(Path(__file__).read_bytes()), 'sourceRunId': run_id,
                               'history': history, 'profiles': results,
                               'generationCommand': 'uv run --frozen python packaging/generate-upgrade-fixture.py --work-dir tmp/w3/<new-private-dir> --output-dir tmp/w3/<new-output-dir> --legacy-stock-for tests/fixtures/upgrade-floor'}
    (fixed / 'metadata.json').write_text(json.dumps(metadata, ensure_ascii=False, sort_keys=True, indent=2) + '\n', encoding='utf-8')
    (work / 'derivation.json').write_text(json.dumps(results, indent=2) + '\n', encoding='utf-8')
    print(json_text({'legacyStock': results, 'sourceRunId': run_id}))


def issue_stock_main():
    """Append only issue stock through the floor writers; keep base exports intact."""
    parser = argparse.ArgumentParser()
    parser.add_argument('--issue-stock-for', type=Path, required=True)
    parser.add_argument('--work-dir', type=Path, required=True)
    parser.add_argument('--populate-issues', action='store_true')
    args = parser.parse_args()
    work, fixed = args.work_dir.resolve(), args.issue_stock_for.resolve()
    root = Path(__file__).resolve().parents[1]
    if args.populate_issues:
        from hey_my_buddy.blackboard.store.store import BoardStore
        from hey_my_buddy.errors import BoardError
        store = BoardStore(work / 'state', clock=lambda: AT)
        with store.db.read() as connection:
            attempt = connection.execute("SELECT selected_attempt_id FROM tasks WHERE task_id=?",
                                         (json.loads((fixed / 'metadata.json').read_text())['stableIds']['failed'],)).fetchone()[0]
            before = connection.execute('SELECT COALESCE(MAX(seq),0) FROM events').fetchone()[0]
        for kind in ('execution', 'service'):
            def record(text):
                failure = BoardError('FIXTURE_ISSUE', text)
                if kind == 'execution':
                    store.record_execution_issue(attempt, 'upgrade-stock', failure)
                else:
                    store.record_service_issue('upgrade-stock', failure)
            record('previous occurrence')
            record('previous occurrence updated')
            if kind == 'execution':
                store.clear_execution_issue(attempt, 'upgrade-stock')
            else:
                store.clear_service_issue('upgrade-stock')
            record('current occurrence')
            record('current occurrence updated')
        # Derive the historical leftover from a floor-written row and report.
        # A shutdown confirmation clears connection issues in current writers;
        # leave the row behind to reproduce stock from before that deletion.
        with store.db.write() as connection:
            connection.execute(
                "INSERT INTO execution_issues SELECT attempt_id,'connection',code,message,observed_at"
                " FROM execution_issues WHERE attempt_id=? AND stage='upgrade-stock'", (attempt,))
            connection.execute(
                "INSERT INTO events(task_id,attempt_id,revision,kind,payload_json,actor_role,actor_id,created_at)"
                " SELECT task_id,attempt_id,revision,kind,json_set(payload_json,'$.stage','connection'),"
                " actor_role,actor_id,created_at FROM events WHERE attempt_id=? AND kind='execution.issue'"
                " ORDER BY seq DESC LIMIT 1", (attempt,))
            connection.execute(
                "INSERT INTO events(task_id,attempt_id,kind,payload_json,created_at)"
                " SELECT task_id,attempt_id,'execution.shutdown_confirmed','{}',created_at"
                " FROM events WHERE attempt_id=? AND kind='execution.issue' ORDER BY seq DESC LIMIT 1", (attempt,))
        statements = ['-- Issue stock from the released schema-30 writers; event ids rebased by 9000000.']
        with store.db.read() as connection:
            for table in ('events', 'execution_issues', 'service_issues'):
                rows = connection.execute('SELECT * FROM ' + table + (' WHERE seq>?' if table == 'events' else ''),
                                          (before,) if table == 'events' else ()).fetchall()
                for row in rows:
                    values = dict(row)
                    if table == 'events':
                        values['seq'] += 9000000
                    columns = ','.join('"' + column + '"' for column in values)
                    quoted = ','.join(connection.execute('SELECT quote(?)', (value,)).fetchone()[0] for value in values.values())
                    statements.append(f'INSERT INTO "{table}"({columns}) VALUES({quoted});')
        store.db.close()
        (work / 'issue-stock.sql').write_text('\n'.join(statements) + '\n', encoding='utf-8')
        return
    if not work.is_relative_to(root / 'tmp'):
        raise ValueError('issue work-dir must be a new checkout-private tmp/ directory')
    work.mkdir(parents=True, exist_ok=False)
    (work / 'scratch').mkdir()
    (work / 'home').mkdir(mode=0o700)
    source = work / 'source'
    source.mkdir()
    archive = work / 'floor.tar'
    with archive.open('wb') as stream:
        run(['git', 'archive', FLOOR_COMMIT], cwd=root, stdout=stream)
    with tarfile.open(archive) as stream:
        stream.extractall(source, filter='data')
    env = private_environment(work)
    env.update(HOME=str(work / 'home'), CODEX_HOME=str(work / 'home/codex'),
               CLAUDE_CONFIG_DIR=str(work / 'home/claude'), DSH_HOME=str(work / 'home/dsh'),
               ZCODE_DATA_BASE_DIR=str(work / 'home/zcode'), XDG_CONFIG_HOME=str(work / 'home/config'),
               XDG_DATA_HOME=str(work / 'home/data'), XDG_CACHE_HOME=str(work / 'home/cache'))
    run(['uv', 'sync', '--frozen', '--no-install-project', '--link-mode', 'copy', '--project', str(source)], cwd=root, env=env)
    import runpy
    loader = runpy.run_path(str(root / 'tests/python/blackboard/store/upgrade_fixture.py'))
    loader['load_fixture'](work / 'state')
    env['PYTHONPATH'] = str(source / 'src')
    run(['uv', 'run', '--no-sync', '--project', str(source), 'python', str(Path(__file__).resolve()),
         '--issue-stock-for', str(fixed), '--work-dir', str(work), '--populate-issues'], cwd=root, env=env)
    stock = (work / 'issue-stock.sql').read_bytes()
    (fixed / 'schema-30-issue-stock.sql').write_bytes(stock)
    metadata_path = fixed / 'metadata.json'
    metadata = json.loads(metadata_path.read_text(encoding='utf-8'))
    metadata['issueStock'] = {'writerCommit': FLOOR_COMMIT, 'schemaVersion': FLOOR_SCHEMA,
                             'generatorSha256': digest(Path(__file__).read_bytes()),
                             'baseSha256': digest((fixed / 'board.sql').read_bytes()), 'sha256': digest(stock),
                             'baseGeneratorSha256': metadata['generatorSha256'],
                             'generationCommand': 'uv run --frozen python packaging/generate-upgrade-fixture.py'
                                                  ' --issue-stock-for tests/fixtures/upgrade-floor --work-dir tmp/<new-issue-stock-dir>',
                             'derivation': 'Floor issue writers record, update, clear, reopen and update each kind at one timestamp;'
                                           ' a connection issue and report are copied from the floor-written execution issue,'
                                           ' followed by a shutdown confirmation without deleting the copied row;'
                                           ' event identities are shifted by 9000000 to avoid the independent supplements.'}
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def populate_model_floor(args):
    """Run the released catalog and policy writers on a restored private floor."""
    from copy import deepcopy
    from hey_my_buddy.blackboard.catalog import catalog_store
    from hey_my_buddy.blackboard.evaluation import user_policy
    from hey_my_buddy.blackboard.evaluation.evaluation import EvaluationStore
    from hey_my_buddy.blackboard.store.store import BoardStore

    work, fixed = args.work_dir.resolve(), args.model_stock_for.resolve()
    board = BoardStore(work / "state", clock=lambda: AT)
    evaluation = EvaluationStore(board, clock=lambda: AT)
    with board.db.read() as connection:
        previous = {row[0] for row in connection.execute("SELECT buddy_id FROM buddies")}
        catalog = json.loads(connection.execute(
            "SELECT payload_json FROM evaluation_catalog ORDER BY rowid LIMIT 1").fetchone()[0])
        floor_note = connection.execute(
            "SELECT text FROM model_service_notes WHERE harness='codex' AND provider='openai' "
            "AND model='fixture-alpha'").fetchone()[0]
    original = next(provider for provider in catalog["providers"] if provider["provider"] == "openai")
    for provider_name, model_name in (("mirror", "fixture-alpha"),
                                      ("alternate", "fixture-beta")):
        provider = deepcopy(original)
        provider["provider"] = provider["displayName"] = provider_name
        provider["models"] = [model for model in provider["models"] if model["id"] == model_name]
        catalog["providers"].append(provider)
    observation = catalog_store.begin(evaluation, "schema36-model-floor")
    recorded = catalog_store.record(evaluation, catalog, observation["observationId"])
    assert recorded["appliedHarnesses"] == ["codex"], recorded
    changes = [
        {"harness": "codex", "provider": "mirror", "model": "fixture-alpha", "text": floor_note},
        {"harness": "codex", "provider": "openai", "model": "fixture-beta",
         "text": "提供方 openai 的备注。"},
        {"harness": "codex", "provider": "alternate", "model": "fixture-beta",
         "text": "提供方 alternate 的备注。"},
    ]
    with board.db.write() as connection:
        user_policy.publish(evaluation, connection, now=AT,
                            params={"modelServiceNoteChanges": changes})
    with board.db.read() as connection:
        rows = {
            "evaluation_catalog": [dict(connection.execute(
                "SELECT * FROM evaluation_catalog WHERE discovery_id=?",
                (recorded["discoveryId"],)).fetchone())],
            "buddies": [dict(row) for row in connection.execute("SELECT * FROM buddies ORDER BY rowid")
                        if row["buddy_id"] not in previous],
            "model_service_notes": [dict(row) for row in connection.execute(
                "SELECT * FROM model_service_notes ORDER BY rowid")
                if (row["provider"], row["model"]) in
                   {("mirror", "fixture-alpha"), ("openai", "fixture-beta"),
                    ("alternate", "fixture-beta")}],
        }
    assert len(rows["evaluation_catalog"]) == 1 and len(rows["buddies"]) == 2 \
        and len(rows["model_service_notes"]) == 3, rows
    (work / "model-floor-writer.json").write_text(
        json.dumps({"catalog": catalog, "noteChanges": changes, "rows": rows},
                   ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def populate_model_maintenance(args):
    """Run the pinned schema-36 maintenance writer on the upgraded private board."""
    from hey_my_buddy.blackboard.routing import maintenance_data

    work = args.work_dir.resolve()
    with sqlite3.connect(work / "state/board.sqlite3") as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        packet = maintenance_data.build_packet(connection)
        target = "00000000-0000-0000-0000-000000000044"
        kind = next(item for item in packet["kinds"] if item["harness"] == "codex"
                    and item["model"] == "fixture-alpha" and item["effort"] == "high"
                    and target in item["unreadRunIds"])
        packet["microTasks"] = [item for item in packet["microTasks"] if item["runId"] == target]
        packet["classificationRunIds"] = [target]
        kind["unreadRunIds"] = [target]
        kind["citationRunIds"] = [target]
        packet["kinds"] = [kind]
        answer = {"newNodes": [{"id": "schema36-model-domain", "name": "Fixture model domain",
                                "definition": "Classification for the accepted floor run", "parentId": None}],
                  "merges": [],
                  "classifications": [{"runId": target, "domainNodeId": "schema36-model-domain",
                                       "taskType": "change"}],
                  "summaries": {kind["kindId"]: {"text": "Fixture summary for the accepted floor kind.",
                                                 "citations": [target]}}}
        tables = ("domain_nodes", "micro_task_classifications", "kind_summaries",
                  "kind_summary_evidence", "kind_cell_statistics",
                  "kind_cell_statistics_buckets")
        before = {table: {row[0] for row in connection.execute(f'SELECT rowid FROM "{table}"')}
                  for table in tables}
        result = maintenance_data.apply_answer(connection, packet=packet, answer=answer,
                                               maintenance_run_id="maint-schema31-stock")
        assert not result["errors"] and all(result["written"][key] == 1 for key in
            ("nodes", "classifications", "summaries")), result
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        rows = {table: [{key: value for key, value in dict(row).items() if key != "_source_rowid"}
                        for row in connection.execute(
                            f'SELECT rowid AS _source_rowid,* FROM "{table}" ORDER BY rowid')
                        if row["_source_rowid"] not in before[table]]
                for table in tables}
        assert all(rows.values()), {table: len(items) for table, items in rows.items()}
    (work / "model-maintenance-writer.json").write_text(
        json.dumps({"packet": packet, "answer": answer, "result": result, "rows": rows},
                   ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def derive_schema36_model_stock(args):
    """Regenerate name-keyed stock through the floor and schema-36 writers."""
    from hey_my_buddy.blackboard.store import (
        schema_30_31, schema_31_32, schema_32_33, schema_33_34,
        schema_34_35, schema_35_36,
    )

    fixed = args.model_stock_for.resolve()
    metadata_path = fixed / "metadata.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    base = (fixed / "board.sql").read_bytes()
    if digest(base) != metadata["sqlSha256"]:
        raise ValueError("Fixed floor SQL digest changed")
    import runpy
    root = Path(__file__).resolve().parents[1]
    loader = runpy.run_path(str(root / "tests/python/blackboard/store/upgrade_fixture.py"))
    scratch = args.work_dir.resolve()
    if not scratch.is_relative_to(root / "tmp"):
        raise ValueError("work-dir must be a new directory inside this checkout's ignored tmp/")
    scratch.mkdir(parents=True, exist_ok=False)
    (scratch / "scratch").mkdir()
    (scratch / "home").mkdir(mode=0o700)
    fixture = loader["load_fixture"](scratch / "state")
    env = private_environment(scratch)
    env.update(HOME=str(scratch / "home"), CODEX_HOME=str(scratch / "home/codex"),
               CLAUDE_CONFIG_DIR=str(scratch / "home/claude"),
               XDG_CONFIG_HOME=str(scratch / "home/config"),
               XDG_DATA_HOME=str(scratch / "home/data"),
               XDG_CACHE_HOME=str(scratch / "home/cache"))

    def archived_source(commit, label):
        source = scratch / label
        source.mkdir()
        archive = scratch / f"{label}.tar"
        with archive.open("wb") as stream:
            run(["git", "archive", commit], cwd=root, stdout=stream)
        with tarfile.open(archive) as stream:
            stream.extractall(source, filter="data")
        run(["uv", "sync", "--frozen", "--no-install-project", "--link-mode", "copy",
             "--project", str(source)], cwd=root, env=env)
        return source

    floor_source = archived_source(FLOOR_COMMIT, "floor-source")
    floor_env = dict(env, PYTHONPATH=str(floor_source / "src"))
    run(["uv", "run", "--no-sync", "--project", str(floor_source), "python",
         str(Path(__file__).resolve()), "--populate-model-floor", "--work-dir", str(scratch),
         "--model-stock-for", str(fixed)], cwd=root, env=floor_env)
    floor_record = json.loads((scratch / "model-floor-writer.json").read_text(encoding="utf-8"))
    with sqlite3.connect(fixture["state"] / "board.sqlite3") as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=OFF")
        for step in (schema_30_31, schema_31_32, schema_32_33,
                     schema_33_34, schema_34_35, schema_35_36):
            step.upgrade(connection)
            if step is schema_30_31:
                connection.executescript((fixed / "schema-31-stock.sql").read_text(encoding="utf-8"))
        if connection.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] != "36":
            raise ValueError("Model stock requires schema 36")
        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError("Private schema-36 board has broken foreign keys")
    maintenance_source = archived_source(SCHEMA36_STATISTICS_COMMIT, "schema36-source")
    maintenance_env = dict(env, PYTHONPATH=str(maintenance_source / "src"))
    run(["uv", "run", "--no-sync", "--project", str(maintenance_source), "python",
         str(Path(__file__).resolve()), "--populate-model-maintenance", "--work-dir", str(scratch),
         "--model-stock-for", str(fixed)], cwd=root, env=maintenance_env)
    maintenance_record = json.loads((scratch / "model-maintenance-writer.json").read_text(encoding="utf-8"))
    with sqlite3.connect(":memory:") as connection:
        floor_sql = insert_stock(connection, floor_record["rows"])
        maintenance_sql = insert_stock(connection, maintenance_record["rows"])
    stock = ("-- Schema-30 buddy and note rows from the released catalog and policy writers.\n"
             + floor_sql + "-- Schema-36 domain, classification, summary and cell rows from the pinned maintenance writer.\n"
             + maintenance_sql)
    target = fixed / "schema-36-model-stock.sql"
    target.write_text(stock, encoding="utf-8")
    floor_sources = (
        "src/hey_my_buddy/blackboard/catalog/catalog_store.py",
        "src/hey_my_buddy/blackboard/evaluation/user_policy.py",
    )
    metadata["modelStock"] = {
        "baseSha256": digest(base),
        "schema31StockSha256": digest((fixed / "schema-31-stock.sql").read_bytes()),
        "generatorSha256": digest(Path(__file__).read_bytes()),
        "floorWriterCommit": FLOOR_COMMIT,
        "floorWriterSources": {name: digest((floor_source / name).read_bytes()) for name in floor_sources},
        "floorWriterRecordSha256": digest((scratch / "model-floor-writer.json").read_bytes()),
        "floorStockSha256": digest(floor_sql.encode("utf-8")),
        "writerCommit": SCHEMA36_STATISTICS_COMMIT,
        "writerPath": SCHEMA36_MAINTENANCE_PATH,
        "writerSha256": digest((maintenance_source / SCHEMA36_MAINTENANCE_PATH).read_bytes()),
        "statisticsWriterPath": SCHEMA36_STATISTICS_PATH,
        "statisticsWriterSha256": digest((maintenance_source / SCHEMA36_STATISTICS_PATH).read_bytes()),
        "maintenanceWriterRecordSha256": digest((scratch / "model-maintenance-writer.json").read_bytes()),
        "maintenanceStockSha256": digest(maintenance_sql.encode("utf-8")),
        "generationCommand": "uv run --frozen python packaging/generate-upgrade-fixture.py --work-dir tmp/<new-private-dir> --model-stock-for tests/fixtures/upgrade-floor",
        "sha256": digest(stock.encode("utf-8")),
    }
    metadata.pop("modelStockSha256", None)
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                             encoding="utf-8")


def populate_helper_retirement(args):
    """Run every helper-retirement scenario through the pinned 0.69.11 writers.

    This body runs in the archived Schema 41 source (PYTHONPATH), against the
    private schema-41 copy prepared by ``derive_helper_retirement_stock``. No
    model, daemon or native harness runs: receipts, session display records and
    stop evidence are synthetic inputs to the real service writers, exactly like
    the frozen floor generation. Synthetic failures exercise the original
    rescheduling and dispatch rejection paths.
    """
    import hey_my_buddy
    from unittest.mock import patch

    work = args.work_dir.resolve()
    state = work / "state"
    assert Path(hey_my_buddy.__file__).resolve().is_relative_to(work / "schema41-source"), \
        "The helper writer must be imported from the archived Schema 41 source"
    from hey_my_buddy.blackboard.service.live_registry import LiveRegistry
    from hey_my_buddy.blackboard.service.service import BoardService, call_operation
    from hey_my_buddy.blackboard.store.store import BoardStore
    from hey_my_buddy.blackboard.tasks import workspace
    from hey_my_buddy.blackboard.tasks.workflow import make_reason
    from hey_my_buddy.buddy.harnesses.session_record import SessionRecord
    from hey_my_buddy.errors import BoardError
    from hey_my_buddy.private_dirs import attempt_root, ensure_private_dir
    from hey_my_buddy.protocol.execution import RECEIPT, fsync_json, read_execution_receipt, receipt_reference
    from hey_my_buddy.protocol.session_content import MessageChunk, TextContent
    from hey_my_buddy.protocol.workspace_manifest import record_reference, turn_manifest

    fixture_root = state / "f"
    repository = fixture_root / "repository"
    preimages = {}
    preimage_phase = {}
    phase = ["reject"]
    native_sha256 = hashlib.sha256
    # The floor's own identities came from a counter starting at 1; every
    # supplement id here starts far above that range so the two never collide.
    counter = itertools.count(9_000_000_000_000)

    def recorded_sha256(data=b"", **kwargs):
        result = native_sha256(data, **kwargs)
        caller = sys._getframe(1)
        ascii_json = caller.f_globals.get("__name__") == "hey_my_buddy.blackboard.tasks.workspace"
        preimages[result.hexdigest()] = (bytes(data).decode("utf-8"), ascii_json)
        preimage_phase.setdefault(result.hexdigest(), phase[0])
        return result

    def checkout_dir(label):
        target = fixture_root / "checkouts" / label
        if not target.exists():
            run(["git", "-C", str(repository), "worktree", "add", "--quiet", "--detach",
                 str(target), WORKSPACE_INPUT])
        return target

    store = BoardStore(state, clock=lambda: HELPER_AT)
    service = BoardService(store, token="fixture-service-token", control={},
                           on_stop=lambda p: p, on_restart=lambda p: p, live_registry=LiveRegistry())
    service.register_console_authority("fixture-console", "f" * 24)
    scenario_ids = {}

    def call(name, params, *, human=False):
        authority = {"consoleAuthority": {"sessionId": "fixture-console"}} if human else {}
        return call_operation(service, name, {**params, **authority})

    def view(run_id):
        return call("workflow_get", {"runId": run_id})

    def active_request(run_id):
        current = view(run_id)
        assert current["activeRequest"] is not None, current
        return current, current["activeRequest"]

    def submit(label, *, task=None, title=None, access="read", write_scope=None, checkout="existing",
               inputs=(), buddy=HELPER_BUDDY, macro="standalone", credential=None, cwd=None,
               delegation=False):
        params = {"cwd": str(cwd or checkout_dir(label)),
                  "title": title or ("Helper retirement fixture " + label),
                  "task": task or ("Fixture helper-retirement scenario " + label),
                  "buddy": buddy, "checkout": checkout, "access": access,
                  "expectedSeconds": 600}
        if credential is None:
            params["macroTaskId"] = macro
        if delegation:
            params["delegationAuthority"] = True
        if checkout != "none":
            params["inputs"] = list(inputs)
            if access in ("write", "full"):
                params["writeScope"] = list(write_scope or ["README.md"])
        if access == "full":
            params["accessNote"] = "Fixture helper-retirement full access"
        if credential is not None:
            params["credential"] = credential
        response = call("workflow_submit", params)
        return response["runId"]

    def helper_packet(label, *, access="write", cwd=None, checkout="existing", write_scope=("README.md",)):
        packet = {"title": "Helper retirement helper " + label,
                  "task": "Fixture helper task " + label,
                  "cwd": str(cwd or checkout_dir("helper-" + label)),
                  "buddy": HELPER_BUDDY, "checkout": checkout, "access": access,
                  "expectedSeconds": 600, "inputs": []}
        if access in ("write", "full"):
            packet["writeScope"] = list(write_scope)
        if access == "full":
            packet["accessNote"] = "Fixture helper full access"
        return packet

    def admit(run_id):
        response = service.admit_execution(HELPER_NONCE, task_id=run_id)
        assert response["claim"] is not None, response
        claim = response["claim"]
        if claim.get("sessionRecordPath") is not None:
            record = SessionRecord(Path(claim["sessionRecordPath"]), claim["attempt"]["attemptId"])
            record.append(MessageChunk(session_update="agent_message_chunk",
                                       content=TextContent(text="Synthetic Schema 41 display record; no native execution.")))
            record.close()
            assert record.failure is None, record.failure
        return claim

    def turn_record(claim, disposition, label, *, request=None):
        attempt, turn = claim["attempt"], claim["turn"]
        turn_input = turn.get("input") or {}
        previous = turn_input.get("previousSessionId")
        # A reconstructed continuation must not reuse the previous session id;
        # every other turn gets its own id derived from the service turn.
        session = previous if turn.get("resumeMode") == "native-session" and previous else (
            "fixture-41-" + label + "-" + turn["turnId"])
        if disposition in ("completed", "waiting"):
            outcome = {"disposition": disposition, "summary": "Fixture Schema 41 turn " + label,
                       "remaining": [], "decisions": [], "artifacts": [], "request": None}
        else:
            outcome = {"disposition": disposition, "summary": "Need the Host for " + label,
                       "remaining": ["Finish the " + label + " fixture"], "decisions": [], "artifacts": [],
                       "request": {"summary": "Please review " + label,
                                   "attempted": "Tried the obvious fixture step",
                                   "neededWork": ["Decide the fixture approach"],
                                   "expectedArtifacts": ["A reviewed fixture design"],
                                   "acceptance": "The fixture design is approved",
                                   **(request or {})}}
        return {"version": 1, "taskId": attempt["taskId"], "attemptId": attempt["attemptId"],
                "generation": attempt["generation"], "turnId": turn["turnId"],
                "resumeMode": turn["resumeMode"], "previousSessionId": turn_input.get("previousSessionId"),
                "sessionId": session, "promptSha256": "a" * 64, "inputSha256": turn["inputSha256"],
                "outcome": outcome,
                "provenance": {"harness": "codex", "turnEnd": "completed", "outputSchemaValidated": True,
                               "finalMessageCompleted": True, "nativeTurnStarted": True,
                               "nativeTurnCompleted": True, "nativeThreadId": session,
                               "nativeTurnId": "fixture-41-turn-" + label, "finalItemId": "fixture-41-item-" + label,
                               "eventSeq": 2}}

    def seal(claim):
        manifest = turn_manifest(state, claim["turn"]["input"])
        sealed = workspace.seal(state, manifest, claim["attempt"]["taskId"], claim["attempt"]["attemptId"])
        original = claim["turn"]["input"]["context"]["microTaskInputCommit"]
        workspace.cumulative_patch(manifest, sealed, original)
        return record_reference(state, sealed)

    def report(claim, *, status="ok", result=None, error=None):
        attempt = claim["attempt"]
        with store.db.read() as connection:
            row = connection.execute("SELECT adapter, model_harness FROM attempts WHERE attempt_id=?",
                                     (attempt["attemptId"],)).fetchone()
        directory = attempt_root(state, row["model_harness"] if row["adapter"] == "decision" else row["adapter"],
                                 attempt["taskId"], attempt["attemptId"])
        ensure_private_dir(directory)
        body = {"status": status, "result": result, "shutdownConfirmed": True,
                "exitCode": 0 if status == "ok" else 1}
        if error is not None:
            body["error"] = error
        fsync_json(directory / RECEIPT, {"version": 2, "taskId": attempt["taskId"],
                                         "attemptId": attempt["attemptId"], "generation": attempt["generation"],
                                         "report": body, "createdAt": HELPER_AT})
        recorded_sha256((directory / RECEIPT).read_bytes())
        call("execution_result", {"attemptId": attempt["attemptId"], "generation": attempt["generation"],
                                  "nonce": HELPER_NONCE, "receipt": receipt_reference(directory)})
        receipt = read_execution_receipt(directory)
        settled = store.finalize_execution_receipt(attempt["attemptId"], receipt,
                                                   {"kind": "process-reaped", "native": "receipt"})
        if status == "ok" and settled.get("task", {}).get("state") not in ("queued", "completed", "concluded"):
            stored = one("SELECT result_json FROM attempts WHERE attempt_id=?", attempt["attemptId"])
            raise AssertionError(("unexpected settlement", status, settled.get("task", {}).get("state"),
                                  stored["result_json"][:600] if stored["result_json"] else None))
        store.complete_execution_cleanup(attempt["attemptId"])
        return settled

    def finish_route(run_id, *, selected_buddy_id):
        from hey_my_buddy.protocol.tool_evidence import ToolEventEvidence
        decision_row = one("SELECT decision_id,task_id FROM decision_requests WHERE request_id LIKE ?",
                           "workflow:" + run_id + ":%")
        claim = admit(decision_row["task_id"])
        if "decisionInput" not in claim:
            raise AssertionError(("router claim shape", sorted(claim), claim.get("task", {}).get("spec", {}).get("adapter")))
        document = claim["decisionInput"]
        identity = {"sessionId": "fixture-41-router-" + claim["attempt"]["attemptId"]}
        evidence = ToolEventEvidence({"harness": document["buddy"]["harness"],
                                      "taskId": decision_row["task_id"],
                                      "attemptId": claim["attempt"]["attemptId"],
                                      "generation": claim["attempt"]["generation"]},
                                     state_dir=state).finish([identity], True)
        report(claim, status="ok", result={"status": "ok", "operation": "select",
               "nativeIdentity": [identity], "toolEvidence": evidence,
               "usage": {"elapsedMs": 100, "toolCalls": evidence["toolCalls"]},
               "stopEvidence": {"shutdownConfirmed": True, "native": {"shutdownConfirmed": True}},
               "inputVerification": {"unchanged": True, "snapshotSha256": "fixture-41-snapshot",
                                     "manifestSha256": (document.get("executionWorkspace") or {}).get("manifestSha256")},
               "decision": {"buddyId": selected_buddy_id, "domainNodeId": None, "taskType": "review",
                            "note": "Fixture Router recommendation", "evidence": []}})
        return decision_row, claim["attempt"]["attemptId"]

    def finish_turn(run_id, disposition, label, *, request=None, seal_turn=True, runner_status="ok", edits=None):
        claim = admit(run_id)
        manifest = turn_manifest(state, claim["turn"]["input"])
        if edits:
            checkout = Path(manifest["path"])
            for name, content in edits.items():
                (checkout / name).write_bytes(content)
        result = {"status": runner_status, "turn": turn_record(claim, disposition, label, request=request),
                  "processState": {"shutdownConfirmed": True}}
        if seal_turn and runner_status == "ok" and manifest.get("kind") != "none":
            result["workspaceSeal"] = seal(claim)
        return report(claim, status=runner_status, result=result)

    def accept(run_id, artifact_id=None, *, note, target_run_id=None):
        current = view(run_id if target_run_id is None else target_run_id)
        selected = artifact_id or current["finalArtifactId"]
        if selected is None:
            events = all_rows("SELECT kind,payload_json FROM events WHERE task_id=? ORDER BY seq DESC LIMIT 4",
                              current["runId"])
            raise AssertionError((current["runId"], current["state"], current["currentTurn"]["state"],
                                  [item["kind"] for item in current["artifacts"]],
                                  [(row["kind"], row["payload_json"][:400]) for row in events]))
        params = {"runId": run_id, "artifactId": selected,
                  "note": note, "notRequired": "Fixture helper-retirement stock has no separate target"}
        if target_run_id is not None:
            params["targetRunId"] = target_run_id
        return call("workflow_accept", params)

    def one(sql, *args):
        with store.db.read() as connection:
            return connection.execute(sql, args).fetchone()

    def all_rows(sql, *args):
        with store.db.read() as connection:
            return connection.execute(sql, args).fetchall()

    def continuation_of(run_id, **match):
        rows = [row for row in all_rows("SELECT * FROM workflow_continuations WHERE run_id=?", run_id)
                if all(row[key] == value for key, value in match.items())]
        assert len(rows) == 1, (run_id, match, [dict(row) for row in rows])
        return rows[0]

    def decide(run_id, request_id, *, decision="approve", helpers=None, auto_continue=None, human=False):
        params = {"runId": run_id, "requestId": request_id, "decision": decision}
        if helpers is not None:
            params["helpers"] = helpers
            params["autoContinue"] = auto_continue
        return call("workflow_continue", params, human=human)

    def continue_run(run_id, text, *, request_id=None, artifact_id=None, turn_id=None,
                     helper_policy=None, human=False):
        params = {"runId": run_id, "input": text}
        if request_id is not None:
            params["requestId"] = request_id
        elif artifact_id is not None:
            params["artifactId"] = artifact_id
        elif turn_id is not None:
            params["turnId"] = turn_id
        else:
            current = view(run_id)
            partial = next((item for item in reversed(current.get("artifacts", []))
                            if item["kind"] in ("partial-output", "output")
                            and item.get("turnId") == current["currentTurn"]["turnId"]), None)
            if current.get("activeRequest"):
                params["requestId"] = current["activeRequest"]["requestId"]
            elif current.get("finalArtifactId"):
                params["artifactId"] = current["finalArtifactId"]
            elif partial is not None:
                params["artifactId"] = partial["artifactId"]
            else:
                params["turnId"] = current["currentTurn"]["turnId"]
        if helper_policy is not None:
            params["helperPolicy"] = helper_policy
        return call("workflow_continue", params, human=human)

    def resolve(run_id, request_id, conflict, *, action, paths=None, note=None, input_text=None,
                target_run_id=None):
        params = {"runId": run_id, "requestId": request_id, "resolution": action,
                  "observedFingerprint": conflict["observedFingerprint"]}
        if target_run_id is not None:
            params["targetRunId"] = target_run_id
        if paths is not None:
            params["paths"] = paths
        if note is not None:
            params["note"] = note
        if input_text is not None:
            params["input"] = input_text
        return call("workflow_continue", params)

    def scope_failure(run_id, *, outside, in_scope=None):
        """Fail one turn with recorded out-of-scope changes; return the open conflict request.

        The seal attempt is what records the durable failure-site evidence, so
        the failed report can persist it as the Host's conflict boundary.
        """
        claim = admit(run_id)
        manifest = turn_manifest(state, claim["turn"]["input"])
        checkout = Path(manifest["path"])
        for name, content in (in_scope or {}).items():
            (checkout / name).write_bytes(content)
        for name, content in outside.items():
            (checkout / name).write_bytes(content)
        try:
            workspace.seal(state, manifest, claim["attempt"]["taskId"], claim["attempt"]["attemptId"])
        except BoardError as error:
            assert error.code == "WORKSPACE_SCOPE_VIOLATION", error
        else:
            raise AssertionError("Expected the fixture out-of-scope site to fail the seal")
        report(claim, status="failed", result={"status": "failed"}, error="WORKSPACE_SCOPE_VIOLATION: fixture site")
        current, request = active_request(run_id)
        assert request["reason"]["code"] == "workspace-scope-violation", request
        conflict = next(item for item in current["workspaceConflicts"] if item["state"] == "open")
        return request, conflict

    def conclude(run_id, note, *, artifact_id=None, human=False):
        params = {"runId": run_id, "note": note}
        if artifact_id is not None:
            params["artifactId"] = artifact_id
        return call("workflow_conclude", params, human=human)

    with ExitStack() as stack:
        stack.enter_context(patch.object(hashlib, "sha256", recorded_sha256))
        stack.enter_context(patch("uuid.uuid4", side_effect=lambda: uuid.UUID(int=next(counter))))
        stack.enter_context(patch("secrets.token_hex", side_effect=lambda n=32: "cd" * n))
        import shutil
        board = state / "board.sqlite3"
        with store.db.read() as connection:
            tables = [row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]

        def snapshot():
            with store.db.read() as connection:
                return {table: {row["rowid"]: dict(row) for row in
                                connection.execute(f'SELECT rowid AS rowid,* FROM "{table}"')}
                        for table in tables}

        # Real attempt settlement also advances the frozen aggregate tables the
        # floor already carries; a supplement records those UPDATEs beside its
        # INSERTs so each stock applies standalone to the same preparation.
        updatable = {"kind_statistics", "kind_statistics_buckets", "buddy_infrastructure_failures",
                     "buddies", "evaluation_preferences"}

        def added_rows(before, after, *, label, changes):
            stock = {}
            for table in tables:
                # Admitting work also expires old provider cooling. The
                # supplement retains the floor's unrelated cooling evidence.
                if table != "provider_cooling":
                    assert before[table].keys() <= after[table].keys(), (label, table)
                changed = sorted(key for key in before[table].keys() & after[table].keys()
                                 if before[table][key] != after[table][key])
                if changed:
                    assert table in updatable, (label, table, changed[:4])
                    changes[table] = [(key, {name: after[table][key][name] for name in after[table][key]
                                             if before[table][key][name] != after[table][key][name]})
                                      for key in changed]
                rows = [after[table][key] for key in sorted(after[table].keys() - before[table].keys())]
                if rows:
                    stock[table] = rows
            return stock

        def update_statements(changes):
            statements = []
            with sqlite3.connect(":memory:") as connection:
                for table in sorted(changes):
                    for rowid_value, changed in changes[table]:
                        assignments = []
                        for name, value in changed.items():
                            if isinstance(value, str):
                                value = path_template(value)
                            literal = connection.execute("SELECT quote(?)", (value,)).fetchone()[0]
                            assignments.append(f'"{name}"={literal}')
                        statements.append(f'UPDATE "{table}" SET ' + ",".join(assignments)
                                          + f' WHERE rowid={rowid_value};')
            return "".join(statement + "\n" for statement in statements)

        def reset_board():
            nonlocal store, service
            store.db.close()
            shutil.copyfile(base_board, board)
            for suffix in ("-wal", "-shm"):
                Path(str(board) + suffix).unlink(missing_ok=True)
            store = BoardStore(state, clock=lambda: HELPER_AT)
            service = BoardService(store, token="fixture-service-token", control={},
                                   on_stop=lambda p: p, on_restart=lambda p: p, live_registry=LiveRegistry())
            service.register_console_authority("fixture-console", "f" * 24)

        def approve_one_helper(parent, *, helper_label, auto_continue, access="write", cwd=None):
            current, request = active_request(parent)
            assert request["kind"] == "assistance", request
            decide(parent, request["requestId"], helpers=[helper_packet(helper_label, access=access, cwd=cwd)],
                   auto_continue=auto_continue)
            child = next(item["taskId"] for item in view(parent)["children"])
            return request["requestId"], child

        def parked_lead_wakeup(lead_label, lead_claim, owned):
            """Park the Lead first, then let the owned run's completion ring it.

            The owned run is submitted while the Lead turn is live and carries no
            message boundary of its own, so parking stays quiet; its completed
            turn is the one wake trigger, and only the rescheduling attempt is
            made to fail (the historical code catches it and records the report).
            """
            report(lead_claim, status="ok", result={"status": "ok",
                   "turn": turn_record(lead_claim, "waiting", lead_label),
                   "processState": {"shutdownConfirmed": True}})
            lead_id = lead_claim["attempt"]["taskId"]
            assert one("SELECT state FROM workflow_runs WHERE run_id=?", lead_id)["state"] == "waiting-owned"
            with patch.object(store.workflow, "_requeue",
                              side_effect=BoardError("SHUTDOWN_UNCONFIRMED", "fixture injected rescheduling failure")):
                finish_turn(owned, "completed", lead_label + "-owned")
            current, request = active_request(lead_id)
            assert request["kind"] == "helper-report", request
            assert request["reason"]["code"] == "SHUTDOWN_UNCONFIRMED" and request["helperOutcomes"] == [], request
            return request, continuation_of(lead_id, kind="lead-wakeup", state="recorded")

        def path_template(text):
            return text.replace(str(work), FIXTURE_ROOT_TOKEN)

        def template_stock(stock):
            return {table: [{name: path_template(value) if isinstance(value, str) else value
                             for name, value in row.items()} for row in rows]
                    for table, rows in stock.items()}

        def physical():
            files = {}
            for folder in ("workspaces", "harnesses", "sessions"):
                for path in sorted((state / folder).rglob("*")):
                    if path.is_file() and path.suffix in {".json", ".jsonl", ".patch"}:
                        files[path.relative_to(state).as_posix()] = path.read_text(encoding="utf-8")
            refs = dict(line.split(" ") for line in subprocess.check_output(
                ["git", "-C", str(repository), "for-each-ref", "--format=%(refname) %(objectname)",
                 "refs/hey-my-buddy/"], text=True, encoding="utf-8").splitlines())
            labels = sorted(path.name for path in (fixture_root / "checkouts").iterdir()) \
                if (fixture_root / "checkouts").exists() else []
            return files, refs, labels

        def objects_of(refs):
            if not refs:
                return set()
            return {line.split(" ")[0] for line in subprocess.check_output(
                ["git", "-C", str(repository), "rev-list", "--objects", *refs.values()],
                text=True, encoding="utf-8").splitlines()}

        def checkout_facts(paths):
            facts = {}
            for path in paths:
                head = subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"],
                                               text=True, encoding="utf-8").strip()
                files = {}
                for item in sorted(path.rglob("*")):
                    if item.is_file() and ".git" not in item.relative_to(path).parts:
                        files[item.relative_to(path).as_posix()] = item.read_text(encoding="utf-8")
                facts[path_template(str(path))] = {"commit": head, "files": files}
            return facts

        def hash_recipes(stocks_phase):
            selected = {}
            recipes = []
            pending = {key: value for key, value in preimages.items()
                       if preimage_phase.get(key) == stocks_phase}
            while True:
                ready = [(key, value) for key, value in pending.items()
                         if str(work) in value[0] or any(old in value[0] for old in selected)]
                if not ready:
                    break
                for key, (payload, ascii_json) in ready:
                    selected[key] = None
                    recipes.append({"oldSha256": key, "template": path_template(payload), "asciiJson": ascii_json})
                    pending.pop(key)
            by_hash = {recipe["oldSha256"]: recipe for recipe in recipes}
            ordered, visited = [], set()

            def visit(key):
                if key in visited:
                    return
                recipe = by_hash[key]
                for other in re.findall(r"[0-9a-f]{64}", recipe["template"]):
                    if other in by_hash:
                        visit(other)
                visited.add(key)
                ordered.append(recipe)

            for key in by_hash:
                visit(key)
            return ordered

        def resources_delta(files_before, files_after, refs_before, refs_after, paths, stocks_phase):
            fresh_refs = {key: value for key, value in refs_after.items()
                          if refs_before.get(key) != value}
            objects = []
            for oid in sorted(objects_of(fresh_refs) - base_objects):
                kind = subprocess.check_output(["git", "-C", str(repository), "cat-file", "-t", oid],
                                               text=True, encoding="utf-8").strip()
                data = subprocess.check_output(["git", "-C", str(repository), "cat-file", kind, oid])
                objects.append({"oid": oid, "type": kind, "hex": data.hex()})
            return {"format": 1, "gitObjects": objects, "refs": fresh_refs,
                    "files": {key: path_template(value) for key, value in files_after.items()
                              if key not in files_before},
                    "hashBindings": hash_recipes(stocks_phase), "checkouts": checkout_facts(paths)}

        # ---- independent reject cases, each on the pristine schema-41 base ----
        base_board = work / "board-schema41-base.sqlite3"
        with store.db.read() as connection:
            connection.execute("SELECT 1").fetchone()
        store.db.close()
        shutil.copyfile(board, base_board)
        _, base_refs, _ = physical()
        base_objects = objects_of(base_refs)
        reject_cases = {}
        reject_ids = {}
        reject_resources = {}
        managed_checkouts = []

        def checkout_paths(labels):
            return [fixture_root / "checkouts" / label for label in labels]

        def reject_case(name, *, restore_checkout=False):
            def decorator(scenario):
                reset_board()
                case_changes = {}
                before = snapshot()
                if restore_checkout:
                    phase[0] = name
                    files_before, refs_before, labels_before = physical()
                ids = scenario()
                if restore_checkout:
                    files_after, refs_after, labels_after = physical()
                    paths = checkout_paths(set(labels_after) - set(labels_before))
                    reject_resources[name] = resources_delta(files_before, files_after, refs_before, refs_after,
                                                             [*sorted(paths), *managed_checkouts], name)
                    phase[0] = "reject"
                after = snapshot()
                stock = added_rows(before, after, label=name, changes=case_changes)
                assert stock, name
                with sqlite3.connect(":memory:") as connection:
                    reject_cases[name] = (insert_stock(connection, template_stock(stock))
                                          + update_statements(case_changes))
                reject_ids[name] = ids
            return decorator

        @reject_case("waiting-helpers-children")
        def _():
            parent = submit("reject-waiting")
            finish_turn(parent, "assistance", "reject-waiting")
            current, request = active_request(parent)
            decide(parent, request["requestId"], helpers=[helper_packet("reject-waiting-idle"),
                                                          helper_packet("reject-waiting-done")],
                   auto_continue=True)
            children = view(parent)["children"]
            assert len(children) == 2, children
            idle, done = (children[0]["taskId"], children[1]["taskId"])
            finish_turn(done, "completed", "reject-waiting-done", edits={"README.md": b"fixture reject waiting helper\n"})
            assert one("SELECT state FROM workflow_runs WHERE run_id=?", parent)["state"] == "waiting-helpers"
            assert one("SELECT state FROM workflow_children WHERE child_task_id=?", idle)["state"] == "active"
            assert one("SELECT state FROM workflow_runs WHERE run_id=?", done)["state"] == "delivered"
            pending = continuation_of(parent, kind="helper", state="recorded")
            return {"parentRunId": parent, "activeChildRunId": idle, "deliveredChildRunId": done,
                    "continuationId": pending["continuation_id"]}

        @reject_case("transferred-reservations")
        def _():
            checkout = checkout_dir("reject-transfer")
            parent = submit("reject-transfer", access="write", cwd=checkout)
            finish_turn(parent, "assistance", "reject-transfer")
            _, child = approve_one_helper(parent, helper_label="reject-transfer-helper", auto_continue=False,
                                          cwd=checkout)
            states = {row["state"] for row in all_rows(
                "SELECT state FROM workspace_reservations WHERE holder_task_id IN (?,?)", parent, child)}
            assert states == {"transferred", "held"}, states
            return {"parentRunId": parent, "childRunId": child}

        @reject_case("lead-tree-child")
        def _():
            lead = submit("reject-lead", checkout="none", access="full", delegation=True)
            lead_claim = admit(lead)
            owned = submit("reject-lead-owned", checkout="none", access="read",
                           credential=lead_claim["agentCredential"], cwd=checkout_dir("reject-lead-owned-cwd"))
            finish_turn(owned, "assistance", "reject-lead-owned")
            current, request = active_request(owned)
            decide(owned, request["requestId"], helpers=[helper_packet("reject-lead-helper")],
                   auto_continue=False, human=True)
            child = next(item["taskId"] for item in view(owned)["children"])
            report(lead_claim, status="ok", result={"status": "ok",
                   "turn": turn_record(lead_claim, "waiting", "reject-lead"),
                   "processState": {"shutdownConfirmed": True}})
            assert one("SELECT state FROM workflow_children WHERE child_task_id=?", child)["state"] == "active"
            assert one("SELECT 1 FROM workflow_lead_tasks WHERE owned_run_id=? AND lead_run_id=?",
                       owned, lead) is not None
            return {"leadRunId": lead, "ownedRunId": owned, "childRunId": child}

        @reject_case("terminal-parent-children")
        def _():
            parent = submit("reject-terminal")
            finish_turn(parent, "assistance", "reject-terminal")
            current, request = active_request(parent)
            decide(parent, request["requestId"], helpers=[helper_packet("reject-terminal-failed"),
                                                          helper_packet("reject-terminal-queued")],
                   auto_continue=False)
            failed, cancelled = (item["taskId"] for item in view(parent)["children"])
            claim = admit(failed)
            report(claim, status="failed", result={"status": "failed"}, error="fixture terminal-child failure")
            call("workflow_cancel", {"runId": parent, "note": "Close the fixture tree"})
            conclude(parent, "Conclude the fixture tree over its settled children")
            assert one("SELECT state FROM workflow_runs WHERE run_id=?", parent)["state"] == "concluded"
            assert one("SELECT state FROM workflow_children WHERE child_task_id=?", failed)["state"] == "failed"
            return {"parentRunId": parent, "failedChildRunId": failed, "cancelledChildRunId": cancelled}

        @reject_case("helper-tree-pause")
        def _():
            parent = submit("reject-pause")
            finish_turn(parent, "assistance", "reject-pause")
            _, child = approve_one_helper(parent, helper_label="reject-pause-helper", auto_continue=False)
            call("macro_task_pause", {"macroTaskId": "run:" + parent, "commandId": "fixture-reject-pause",
                                      "note": "Fixture pause over an old helper tree"}, human=True)
            assert one("SELECT run_id FROM work_pauses WHERE run_id=?", parent) is not None
            return {"parentRunId": parent, "childRunId": child}

        @reject_case("open-helper-report")
        def _():
            parent = submit("reject-report")
            finish_turn(parent, "assistance", "reject-report")
            _, child = approve_one_helper(parent, helper_label="reject-report-helper", auto_continue=False)
            finish_turn(child, "completed", "reject-report-helper", edits={"README.md": b"fixture reject report helper\n"})
            current, request = active_request(parent)
            assert request["kind"] == "helper-report" and request["reason"]["code"] == "helpers-settled", request
            return {"parentRunId": parent, "childRunId": child, "requestId": request["requestId"]}

        @reject_case("open-helper-attention")
        def _():
            parent = submit("reject-attention")
            finish_turn(parent, "assistance", "reject-attention")
            _, child = approve_one_helper(parent, helper_label="reject-attention-helper", auto_continue=False)
            finish_turn(child, "attention", "reject-attention-helper")
            _, proxy = active_request(parent)
            assert proxy["kind"] == "helper-attention" and proxy["childTaskId"] == child, proxy
            return {"parentRunId": parent, "childRunId": child, "requestId": proxy["requestId"]}

        @reject_case("unreclaimed-helper-checkout", restore_checkout=True)
        def _():
            parent = submit("reject-unreclaimed")
            finish_turn(parent, "assistance", "reject-unreclaimed")
            _, request = active_request(parent)
            decide(parent, request["requestId"], helpers=[helper_packet("reject-unreclaimed-helper",
                                                                      checkout="worktree")],
                   auto_continue=False)
            child = view(parent)["children"][0]["taskId"]
            finish_turn(child, "completed", "reject-unreclaimed-helper")
            accept(parent, note="Accept the helper before reclaiming its checkout", target_run_id=child)
            continue_run(parent, "Continue once the helper is accepted")
            finish_turn(parent, "completed", "reject-unreclaimed")
            accept(parent, note="Accept the parent while the managed helper checkout is retained")
            turn = one("SELECT input_json FROM workflow_turns WHERE run_id=?", child)
            manifest = turn_manifest(state, json.loads(turn["input_json"]))
            checkout = Path(manifest["checkoutRoot"])
            assert manifest["kind"] == "worktree" and checkout.is_dir(), manifest
            managed_checkouts.append(checkout)
            return {"parentRunId": parent, "childRunId": child, "workspaceId": manifest["workspaceId"]}

        @reject_case("queued-helper-policy")
        def _():
            parent = submit("reject-policy")
            finish_turn(parent, "assistance", "reject-policy")
            _, child = approve_one_helper(parent, helper_label="reject-policy-helper", auto_continue=False)
            continue_run(parent, "Continue the fixture while keeping the helper", helper_policy="keep")
            row = continuation_of(parent, kind="manual", state="queued")
            assert row["helper_policy"] == "keep" and json.loads(row["helper_outcomes_json"])
            return {"parentRunId": parent, "childRunId": child, "continuationId": row["continuation_id"]}

        @reject_case("queued-cross-run")
        def _():
            parent = submit("reject-cross-run")
            finish_turn(parent, "assistance", "reject-cross-run")
            approve_one_helper(parent, helper_label="reject-cross-run-helper", auto_continue=False)
            child = next(item["taskId"] for item in view(parent)["children"])
            request, conflict = scope_failure(child,
                                              outside={"outside-reject.txt": b"fixture reject cross-run\n"})
            current, proxy = active_request(parent)
            assert proxy["kind"] == "helper-attention" and proxy["childTaskId"] == child
            resolve(parent, proxy["requestId"], conflict, action="restore", paths=conflict["blockingPaths"],
                    note="Restore the fixture helper site from the parent",
                    input_text="Continue the fixture helper after the restore", target_run_id=child)
            row = continuation_of(child, kind="manual", state="queued")
            assert row["controlling_run_id"] == parent
            return {"parentRunId": parent, "childRunId": child, "continuationId": row["continuation_id"]}

        @reject_case("queued-helper-outcomes")
        def _():
            parent = submit("reject-outcomes")
            finish_turn(parent, "assistance", "reject-outcomes")
            approve_one_helper(parent, helper_label="reject-outcomes-helper", auto_continue=True)
            child = next(item["taskId"] for item in view(parent)["children"])
            finish_turn(child, "completed", "reject-outcomes-helper", edits={"README.md": b"fixture reject outcomes helper\n"})
            row = continuation_of(parent, kind="helper", state="queued")
            assert json.loads(row["helper_outcomes_json"])
            return {"parentRunId": parent, "childRunId": child, "continuationId": row["continuation_id"]}

        @reject_case("queued-proxy-source")
        def _():
            parent = submit("reject-proxy-source")
            finish_turn(parent, "assistance", "reject-proxy-source")
            approve_one_helper(parent, helper_label="reject-proxy-helper", auto_continue=False)
            child = next(item["taskId"] for item in view(parent)["children"])
            finish_turn(child, "attention", "reject-proxy-helper")
            current, proxy = active_request(parent)
            assert proxy["kind"] == "helper-attention", proxy
            call("workflow_continue", {"runId": parent, "requestId": proxy["requestId"], "targetRunId": child,
                                       "input": "Answer the fixture helper boundary from the parent"})
            row = continuation_of(child, kind="manual", state="queued")
            assert one("SELECT kind FROM workflow_requests WHERE request_id=?",
                       row["request_id"])["kind"] == "helper-attention"
            return {"parentRunId": parent, "childRunId": child, "continuationId": row["continuation_id"]}

        @reject_case("run-with-children-continuation")
        def _():
            parent = submit("reject-children-run")
            finish_turn(parent, "assistance", "reject-children-run")
            _, child = approve_one_helper(parent, helper_label="reject-children-helper", auto_continue=False)
            finish_turn(child, "completed", "reject-children-helper", edits={"README.md": b"fixture reject children helper\n"})
            accept(parent, note="Accept the settled fixture helper", target_run_id=child)
            continue_run(parent, "Continue the fixture parent over its historical children")
            row = continuation_of(parent, kind="manual", state="queued")
            assert one("SELECT COUNT(*) AS count FROM workflow_children WHERE parent_run_id=?", parent)["count"] == 1
            return {"parentRunId": parent, "childRunId": child, "continuationId": row["continuation_id"]}

        @reject_case("cancelled-replayable-continuation")
        def _():
            parent = submit("reject-replay")
            finish_turn(parent, "assistance", "reject-replay")
            approve_one_helper(parent, helper_label="reject-replay-helper", auto_continue=False)
            child = next(item["taskId"] for item in view(parent)["children"])
            request, conflict = scope_failure(child,
                                              outside={"outside-replay.txt": b"fixture reject replay\n"})
            current, proxy = active_request(parent)
            resolve(parent, proxy["requestId"], conflict, action="restore", paths=conflict["blockingPaths"],
                    note="Restore the fixture replay site", input_text="Continue the replayed fixture helper",
                    target_run_id=child)
            row = continuation_of(child, kind="manual", state="queued")
            call("workflow_cancel", {"runId": parent, "targetRunId": child, "note": "Cancel the replayed fixture helper"})
            settled = one("SELECT state,attempt_id FROM workflow_continuations WHERE continuation_id=?",
                          row["continuation_id"])
            assert settled["state"] == "cancelled" and settled["attempt_id"] is None
            return {"parentRunId": parent, "childRunId": child, "continuationId": row["continuation_id"]}

        @reject_case("helper-tree-deletion-mark")
        def _():
            parent = submit("reject-delete")
            finish_turn(parent, "assistance", "reject-delete")
            _, child = approve_one_helper(parent, helper_label="reject-delete-helper", auto_continue=False)
            finish_turn(child, "completed", "reject-delete-helper", edits={"README.md": b"fixture reject delete helper\n"})
            accept(parent, note="Accept the fixture helper before deleting the tree", target_run_id=child)
            continue_run(parent, "Continue the fixture parent before deleting the tree")
            finish_turn(parent, "completed", "reject-delete")
            accept(parent, note="Accept the fixture parent before deleting the tree")
            # A symlinked private root cannot be proven owned, so the real
            # deletion writer records the skipped object and keeps its mark;
            # the mark and its rows are the reject stock, physical state is not.
            micro_root = state / "harnesses" / "codex" / "micro-tasks" / hashlib.sha256(parent.encode()).hexdigest()
            micro_root.rename(str(micro_root) + "-owned")
            micro_root.symlink_to(micro_root.name + "-owned", target_is_directory=True)
            call("macro_task_delete", {"macroTaskId": "run:" + parent, "confirm": True, "microTaskCount": 2},
                 human=True)
            row = one("SELECT * FROM macro_task_deletions WHERE target_kind='micro-task-tree' AND target_id=?",
                      "run:" + parent)
            assert row is not None, "the fixture deletion mark must stay unfinished"
            return {"parentRunId": parent, "childRunId": child, "deletionId": row["deletion_id"]}

        files_mid, refs_mid, labels_mid = physical()

        # ---- stock A: every task idle or stopped for a cross-contract install ----
        phase[0] = "a"
        reset_board()
        stock_a_changes = {}
        before_a = snapshot()

        run_id = submit("restore-partial", access="write")
        request, conflict = scope_failure(run_id,
                                          outside={"outside-a.txt": b"fixture out-of-scope a\n",
                                                   "outside-b.txt": b"fixture out-of-scope b\n"})
        response = resolve(run_id, request["requestId"], conflict, action="restore", paths=["outside-a.txt"],
                           note="Restore only the first fixture path")
        assert response["resolutionState"] == "open", response
        stored = one("SELECT rowid,state,response_kind,response_id,decision_json FROM workflow_requests WHERE request_id=?",
                     request["requestId"])
        decision = json.loads(stored["decision_json"])
        assert (stored["state"], stored["response_kind"], stored["response_id"]) == \
            ("approved", "resolution", conflict["conflictId"]), dict(stored)
        assert decision["result"]["state"] == "open" and decision["result"]["artifactId"] is None, decision
        assert decision["parameters"]["paths"] == ["outside-a.txt"], decision
        scenario_ids["partialRestore"] = {"runId": run_id, "requestId": request["requestId"],
                                          "requestRowid": stored["rowid"], "conflictId": conflict["conflictId"]}
        # An open conflict can never be sealed by a conclusion; the cancelled run
        # with its residual open site is exactly the historical residue form.
        call("workflow_cancel", {"runId": run_id, "note": "Close the partially restored fixture site"})

        checkout = checkout_dir("abandon-blocked")
        (checkout / "cache.bin").write_bytes(b"fixture excluded cache\n")
        run_id = submit("abandon-blocked", access="write", inputs=[])
        claim = admit(run_id)
        (checkout / "cache.bin").write_bytes(b"fixture modified excluded cache\n")
        try:
            workspace.seal(state, turn_manifest(state, claim["turn"]["input"]),
                           claim["attempt"]["taskId"], claim["attempt"]["attemptId"])
        except BoardError as error:
            assert error.code == "WORKSPACE_SCOPE_VIOLATION", error
        else:
            raise AssertionError("Expected the modified excluded cache to fail the seal")
        report(claim, status="failed", result={"status": "failed"}, error="WORKSPACE_SCOPE_VIOLATION: fixture excluded site")
        current, request = active_request(run_id)
        conflict = next(item for item in current["workspaceConflicts"] if item["state"] == "open")
        assert conflict["blockingPaths"] == ["cache.bin"], conflict
        response = resolve(run_id, request["requestId"], conflict, action="abandon",
                           note="Abandon the whole excluded fixture site",
                           input_text="Continue after abandoning the site")
        assert response["resolutionState"] == "open" and response.get("continuationBlocked") is True, response
        stored = one("SELECT rowid,state,response_kind,response_id,decision_json FROM workflow_requests WHERE request_id=?",
                     request["requestId"])
        decision = json.loads(stored["decision_json"])
        assert (stored["state"], stored["response_kind"], stored["response_id"]) == \
            ("approved", "resolution", conflict["conflictId"]), dict(stored)
        assert decision["result"]["state"] == "open" and decision["result"]["artifactId"], decision
        assert decision["parameters"]["input"] == "Continue after abandoning the site", decision
        scenario_ids["abandonBlocked"] = {"runId": run_id, "requestId": request["requestId"],
                                          "requestRowid": stored["rowid"], "conflictId": conflict["conflictId"],
                                          "artifactId": decision["result"]["artifactId"]}
        call("workflow_cancel", {"runId": run_id, "note": "Close the abandoned fixture site"})

        # One standalone family: approve without a note, a helper conflict resolved
        # from the parent with input (the cross-run proxy continuation whose
        # response id is shared by the real request and the ancestor proxy).
        # Route the parent first so the same legacy session group contains
        # executions owned by the parent, the helper, and the Router.
        # The floor pins one buddy, which alone keeps selection program-side;
        # the policy writer pins a second catalog buddy so this submission
        # dispatches a real Router task.
        call("user_policy_publish", {"commandId": "fixture-enable-second-candidate",
                                     "buddySettings": [{"buddyId": "codex:openai:fixture-beta:high",
                                                        "enabled": True}],
                                     "preferenceChanges": [{"buddyId": "codex:openai:fixture-beta:high",
                                                            "mode": "pin",
                                                            "note": "Fixture second routing candidate"}]},
             human=True)
        parent = submit("proxy-family", buddy="route")
        route_decision, route_attempt = finish_route(parent, selected_buddy_id="codex:openai:fixture-alpha:high")

        finish_turn(parent, "assistance", "proxy-family")
        assistance_id, child = approve_one_helper(parent, helper_label="proxy-family-helper", auto_continue=False)
        child_request, conflict = scope_failure(child,
                                                outside={"outside-family.txt": b"fixture family out-of-scope\n"},
                                                in_scope={"README.md": b"fixture family helper change\n"})
        # System boundaries can be open alongside the conflict. Use the
        # stored writer so continuing the conflict supersedes both real rows.
        with store.db.write() as connection:
            extra_request = store.workflow._record_system_request(
                connection, store.workflow._run_row(connection, child),
                make_reason("SHUTDOWN_UNCONFIRMED"), {}, HELPER_AT)
        proxy = next(row for row in all_rows(
            "SELECT request_id FROM workflow_requests WHERE run_id=? AND child_task_id=?"
            " AND state='open' AND reason_code='workspace-scope-violation'", parent, child))
        resolve(parent, proxy["request_id"], conflict, action="restore", paths=conflict["blockingPaths"],
                note="Restore the fixture helper site from the parent",
                input_text="Continue the fixture helper with the restored site", target_run_id=child)
        shared = continuation_of(child, kind="manual", state="queued")
        assert shared["controlling_run_id"] == parent and shared["request_id"] == proxy["request_id"]
        sharers = all_rows("SELECT request_id,run_id,decision_json FROM workflow_requests"
                           " WHERE response_kind='continue' AND response_id=?", shared["continuation_id"])
        assert {row["request_id"] for row in sharers if row["run_id"] == child} == {
            child_request["requestId"], extra_request}, [dict(row) for row in sharers]
        assert any(row["request_id"] == proxy["request_id"] for row in sharers), [dict(row) for row in sharers]
        assert all(json.loads(row["decision_json"])["result"]["conflictId"] == conflict["conflictId"] for row in sharers)
        scenario_ids["proxyFamily"] = {"parentRunId": parent, "childRunId": child,
                                       "assistanceRequestId": assistance_id, "proxyRequestId": proxy["request_id"],
                                       "childRequestId": child_request["requestId"], "siblingRequestId": extra_request,
                                       "conflictId": conflict["conflictId"], "continuationId": shared["continuation_id"],
                                       "routerTaskId": route_decision["task_id"], "routerAttemptId": route_attempt}
        finish_turn(child, "completed", "proxy-family-helper-resumed", edits={"README.md": b"fixture resumed helper change\n"})
        assert one("SELECT state FROM workflow_continuations WHERE continuation_id=?",
                   shared["continuation_id"])["state"] == "consumed"
        accept(parent, note="Accept the resumed fixture helper from the parent", target_run_id=child)
        continue_run(parent, "Continue the fixture parent after the helper was accepted")
        finish_turn(parent, "completed", "proxy-family-parent")
        accept(parent, note="Accept the fixture family parent")

        # The automatic helper continuation cannot be rescheduled; the writer
        # records the failure as a pure helper-report, which the Host answers.
        parent = submit("reported-family")
        finish_turn(parent, "assistance", "reported-family")
        approve_one_helper(parent, helper_label="reported-helper", auto_continue=True)
        child = next(item["taskId"] for item in view(parent)["children"])
        with patch.object(store.workflow, "_requeue",
                          side_effect=BoardError("SHUTDOWN_UNCONFIRMED", "fixture injected rescheduling failure")):
            finish_turn(child, "completed", "reported-helper", edits={"README.md": b"fixture reported helper change\n"})
        current, report_request = active_request(parent)
        assert report_request["kind"] == "helper-report", report_request
        assert report_request["reason"]["code"] == "SHUTDOWN_UNCONFIRMED", report_request
        assert report_request["helperOutcomes"][0]["taskId"] == child, report_request
        invalid = continuation_of(parent, kind="helper", state="recorded")
        continue_run(parent, "Continue the fixture parent from the reported helper outcomes",
                     request_id=report_request["requestId"])
        assert one("SELECT state FROM workflow_continuations WHERE continuation_id=?",
                   invalid["continuation_id"])["state"] == "invalidated"
        answered = continuation_of(parent, kind="manual", state="queued")
        scenario_ids["reportedHelper"] = {"parentRunId": parent, "childRunId": child,
                                          "reportRequestId": report_request["requestId"],
                                          "invalidatedContinuationId": invalid["continuation_id"],
                                          "continuationId": answered["continuation_id"]}
        finish_turn(parent, "completed", "reported-family-parent")
        accept(parent, note="Accept the reported fixture helper", target_run_id=child)
        accept(parent, note="Accept the fixture parent after its reported helper")

        # A consumed kind='helper' auto continuation carrying its outcomes.
        parent = submit("auto-family")
        finish_turn(parent, "assistance", "auto-family")
        approve_one_helper(parent, helper_label="auto-helper", auto_continue=True)
        child = next(item["taskId"] for item in view(parent)["children"])
        finish_turn(child, "completed", "auto-helper", edits={"README.md": b"fixture auto helper change\n"})
        auto = continuation_of(parent, kind="helper", state="queued")
        assert json.loads(auto["helper_outcomes_json"]), dict(auto)
        finish_turn(parent, "completed", "auto-family-parent")
        consumed = one("SELECT state,attempt_id,helper_outcomes_json FROM workflow_continuations WHERE continuation_id=?",
                       auto["continuation_id"])
        assert consumed["state"] == "consumed" and consumed["attempt_id"] and json.loads(consumed["helper_outcomes_json"])
        scenario_ids["autoContinued"] = {"parentRunId": parent, "childRunId": child,
                                         "continuationId": auto["continuation_id"]}
        accept(parent, note="Accept the automatic fixture helper", target_run_id=child)
        accept(parent, note="Accept the fixture parent after its automatic continuation")

        # A manual continuation that cancels its live helper.
        parent = submit("cancel-family")
        finish_turn(parent, "assistance", "cancel-family")
        _, child = approve_one_helper(parent, helper_label="cancelled-helper", auto_continue=False)
        continue_run(parent, "Continue the fixture while cancelling the helper", helper_policy="cancel")
        cancelled = continuation_of(parent, kind="manual", state="queued")
        assert cancelled["helper_policy"] == "cancel", dict(cancelled)
        assert any(item["taskId"] == child for item in json.loads(cancelled["helper_outcomes_json"])), dict(cancelled)
        scenario_ids["cancelPolicy"] = {"parentRunId": parent, "childRunId": child,
                                        "continuationId": cancelled["continuation_id"]}
        finish_turn(parent, "attention", "cancel-family-parent")
        call("workflow_cancel", {"runId": parent, "note": "Stop the fixture parent with its cancelled helper"})

        # A decline without a note whose auto continuation is consumed.
        parent = submit("decline-family")
        finish_turn(parent, "assistance", "decline-family")
        current, request = active_request(parent)
        decide(parent, request["requestId"], decision="decline")
        declined = continuation_of(parent, kind="helper", state="queued")
        assert declined["note"] is None and declined["helper_policy"] is None, dict(declined)
        stored = one("SELECT state,response_kind,response_id,decision_json FROM workflow_requests WHERE request_id=?",
                     request["requestId"])
        assert stored["state"] == "declined" and stored["response_kind"] == "decision", dict(stored)
        assert "note" not in json.loads(stored["decision_json"]), stored["decision_json"]
        scenario_ids["declined"] = {"parentRunId": parent, "requestId": request["requestId"],
                                    "continuationId": declined["continuation_id"]}
        finish_turn(parent, "completed", "decline-family-parent")
        accept(parent, note="Accept the fixture parent after the decline")

        # An old assistance request opened directly with a suggested buddy.
        run_id = submit("suggest-assistance", checkout="none", access="read")
        finish_turn(run_id, "assistance", "suggest-assistance",
                   request={"suggestedBuddyId": "codex:openai:fixture-beta:high"})
        current, request = active_request(run_id)
        assert request["suggestedBuddyId"] == "codex:openai:fixture-beta:high", request
        stored = one("SELECT payload_json FROM workflow_requests WHERE request_id=?", request["requestId"])
        assert json.loads(stored["payload_json"])["suggestedBuddyId"] == "codex:openai:fixture-beta:high"
        scenario_ids["suggestedAssistance"] = {"runId": run_id, "requestId": request["requestId"]}

        # A routing dispatch failure request with both reason and decision fields.
        run_id = submit("routing-refused", checkout="none", access="read", buddy="route")
        decision_row, _ = finish_route(run_id, selected_buddy_id="codex:openai:fixture-alpha:high")
        with patch.object(store.workflow, "_validated_buddy",
                          side_effect=BoardError("CATALOG_UNAVAILABLE", "Fixture catalog drift before dispatch")):
            store.workflow.prepare_dispatch({"runId": run_id})
        _, request = active_request(run_id)
        stored = one("SELECT reason_code,decision_id,payload_json FROM workflow_requests WHERE request_id=?",
                     request["requestId"])
        assert stored["reason_code"] == "dispatch.buddy-rejected", dict(stored)
        assert stored["decision_id"] == decision_row["decision_id"], dict(stored)
        assert json.loads(stored["payload_json"]) == {"source": "routing"}, dict(stored)
        scenario_ids["routingRefused"] = {"runId": run_id, "requestId": request["requestId"],
                                          "decisionId": decision_row["decision_id"],
                                          "decisionTaskId": decision_row["task_id"]}

        # A Lead wakeup rescheduling failure answered by the Host with input.
        lead = submit("lead-family", checkout="none", access="full", delegation=True)
        lead_claim = admit(lead)
        owned = submit("lead-family-owned", checkout="none", access="read",
                       credential=lead_claim["agentCredential"], cwd=checkout_dir("lead-family-owned-cwd"))
        wakeup, pending_wakeup = parked_lead_wakeup("lead-family", lead_claim, owned)
        continue_run(lead, "Answer the fixture Lead wakeup failure with input", request_id=wakeup["requestId"])
        assert one("SELECT state FROM workflow_continuations WHERE continuation_id=?",
                   pending_wakeup["continuation_id"])["state"] == "invalidated"
        answered = continuation_of(lead, kind="manual", state="queued")
        conclude(owned, "Conclude the fixture owned run before the Lead completes",
                 artifact_id=view(owned)["finalArtifactId"], human=True)
        finish_turn(lead, "completed", "lead-family")
        accept(lead, note="Accept the fixture Lead after its answered wakeup")
        scenario_ids["leadWakeupAnswered"] = {"leadRunId": lead, "ownedRunId": owned,
                                              "requestId": wakeup["requestId"],
                                              "wakeupContinuationId": pending_wakeup["continuation_id"],
                                              "continuationId": answered["continuation_id"]}

        after_a = snapshot()
        stock_a_rows = added_rows(before_a, after_a, label="stock-a", changes=stock_a_changes)
        stock_a_updates = update_statements(stock_a_changes)
        files_a, refs_a, labels_a = physical()

        # ---- stock B: idle-check refusals the single-step migration converts ----
        # B is derived from the same pristine base as A, never on top of A, so
        # each stock applies standalone and its aggregates stay self-consistent.
        phase[0] = "b"
        reset_board()
        stock_b_changes = {}
        before_b = snapshot()
        run_id = submit("offline-decline", checkout="none", access="read")
        finish_turn(run_id, "assistance", "offline-decline")
        current, request = active_request(run_id)
        decide(run_id, request["requestId"], decision="decline")
        offline = continuation_of(run_id, kind="helper", state="queued")
        assert offline["note"] is None and offline["helper_policy"] is None, dict(offline)
        stored = one("SELECT decision_json FROM workflow_requests WHERE request_id=?", request["requestId"])
        assert json.loads(stored["decision_json"])["decision"] == "decline", stored["decision_json"]
        scenario_ids["offlineDecline"] = {"runId": run_id, "requestId": request["requestId"],
                                          "continuationId": offline["continuation_id"]}

        run_id = submit("offline-approve", checkout="none", access="read")
        finish_turn(run_id, "assistance", "offline-approve")
        _, request = active_request(run_id)
        decide(run_id, request["requestId"])
        offline = continuation_of(run_id, kind="helper", state="queued")
        assert offline["note"] is None and offline["helper_policy"] is None, dict(offline)
        scenario_ids["offlineApprove"] = {"runId": run_id, "requestId": request["requestId"],
                                         "continuationId": offline["continuation_id"]}

        lead = submit("offline-lead", checkout="none", access="full", delegation=True)
        lead_claim = admit(lead)
        owned = submit("offline-lead-owned", checkout="none", access="read",
                       credential=lead_claim["agentCredential"], cwd=checkout_dir("offline-lead-owned-cwd"))
        wakeup, open_wakeup = parked_lead_wakeup("offline-lead", lead_claim, owned)
        scenario_ids["leadWakeupOpen"] = {"leadRunId": lead, "ownedRunId": owned,
                                          "requestId": wakeup["requestId"],
                                          "wakeupContinuationId": open_wakeup["continuation_id"]}
        after_b = snapshot()
        stock_b_rows = added_rows(before_b, after_b, label="stock-b", changes=stock_b_changes)
        stock_b_updates = update_statements(stock_b_changes)
        files_b, refs_b, labels_b = physical()

        # ---- serialize rows, physical resources and provenance ----
        def serialize(stock):
            with sqlite3.connect(":memory:") as connection:
                return insert_stock(connection, template_stock(stock))

        stock_a_sql = ("-- Installable Schema 41 helper-retirement stock from the pinned 0.69.11 writers.\n"
                       "-- Every task is idle or stopped: no recorded or queued continuation survives and every\n"
                       "-- attempt is finished with confirmed shutdown. Restore with the physical resources file.\n"
                       + serialize(stock_a_rows) + stock_a_updates)
        stock_b_sql = ("-- Offline-only Schema 41 helper-retirement stock from the pinned 0.69.11 writers.\n"
                       "-- The cross-contract installer refuses these idle-check failures; the single-step\n"
                       "-- 41 -> 42 migration converts them. No task has an unstopped execution.\n"
                       + serialize(stock_b_rows) + stock_b_updates)
        resources_a = resources_delta(files_mid, files_a, refs_mid, refs_a,
                                      checkout_paths(label for label in labels_a if label not in labels_mid), "a")
        resources_b = resources_delta(files_a, files_b, refs_a, refs_b,
                                      checkout_paths(label for label in labels_b if label not in labels_a), "b")
        with sqlite3.connect(base_board) as baseline:
            for name, sql in {"retirement": stock_a_sql, "offline": stock_b_sql, **reject_cases}.items():
                with sqlite3.connect(":memory:") as restored:
                    baseline.backup(restored)
                    restored.executescript(sql)
                    violations = restored.execute("PRAGMA foreign_key_check").fetchall()
                    assert not violations, (name, violations)
                    assert restored.execute("PRAGMA integrity_check").fetchone() == ("ok",), name
        produced = work / "helper-stock-out"
        produced.mkdir()
        (produced / "schema-41-helper-retirement-stock.sql").write_text(stock_a_sql, encoding="utf-8")
        (produced / "schema-41-helper-retirement-resources.json").write_text(
            json.dumps(resources_a, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        (produced / "schema-41-helper-offline-stock.sql").write_text(stock_b_sql, encoding="utf-8")
        (produced / "schema-41-helper-offline-resources.json").write_text(
            json.dumps(resources_b, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        (produced / "schema-41-helper-reject-stock.json").write_text(
            json.dumps({"format": 1, "cases": reject_cases, "resources": reject_resources},
                       ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
        derivation = (
            "Derived on a private schema-41 copy of the fixed floor (frozen 30 -> 41 chain, schema-31 maintenance"
            " stock and idle cleanup preparation) by the pinned 0.69.11 writers: workspace resolutions (partial"
            " restore and abandon over a leftover excluded site), a standalone helper family with a parent-side"
            " restore-and-continue (cross-run proxy continuation, shared response id), an injected automatic-"
            "rescheduling failure whose helper-report the Host answers, a consumed helper auto continuation with"
            " outcomes, a cancel-policy manual continuation, note-less approve/decline batches, an open suggested-"
            "buddy assistance request, a routing dispatch rejection with both reason and decision fields, an answered Lead"
            " wakeup failure, offline queued approve and decline continuations plus an open Lead wakeup failure, and"
            " independent reject cases. Synthetic rescheduling and catalog failures mirror the"
            " historical tests; receipts, session display records and"
            " stop evidence are synthetic inputs to the real writers.")
        (produced / "helper-scenarios.json").write_text(
            json.dumps({"ids": {**scenario_ids, "rejectCases": reject_ids}, "derivation": derivation},
                       ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def derive_helper_retirement_stock(args):
    """Generate the Schema 41 helper-retirement stock through the pinned writer.

    The fixed floor export is upgraded on a private copy through the frozen
    30 -> 41 chain (with the schema-31 maintenance stock and the idle cleanup
    preparation), then every supplement row is written by the real 0.69.11
    writers in a subprocess. The base payloads, older supplements and the
    frozen oracle stay untouched; this mode writes only the helper stock files and their provenance.
    """
    import shutil

    scratch = args.work_dir.resolve()
    if not scratch.is_relative_to(Path(__file__).resolve().parents[1] / "tmp"):
        raise ValueError("work-dir must be a new directory inside this checkout's ignored tmp/")
    scratch.mkdir(parents=True, exist_ok=False)
    try:
        _derive_helper_retirement_stock(args.helper_retirement_stock_for.resolve(), scratch)
    finally:
        shutil.rmtree(scratch)


def _derive_helper_retirement_stock(fixed, scratch):
    import runpy
    import shutil

    metadata = json.loads((fixed / "metadata.json").read_text(encoding="utf-8"))
    if digest((fixed / "board.sql").read_bytes()) != metadata["sqlSha256"]:
        raise ValueError("Fixed floor SQL digest changed")
    if digest((fixed / "schema-31-stock.sql").read_bytes()) != metadata["modelStock"]["schema31StockSha256"]:
        raise ValueError("Schema-31 maintenance stock digest changed")
    root = Path(__file__).resolve().parents[1]
    (scratch / "scratch").mkdir()
    (scratch / "home").mkdir(mode=0o700)
    loader = runpy.run_path(str(root / "tests/python/blackboard/store/upgrade_fixture.py"))
    fixture = loader["load_fixture"](scratch / "state", source=fixed)
    loader["upgrade_fixture_board_to_41"](fixture, source=fixed)
    archived = scratch / "schema41-source"
    archived.mkdir()
    with (scratch / "schema41.tar").open("wb") as stream:
        run(["git", "archive", HELPER_WRITER_COMMIT], cwd=root, stdout=stream)
    with tarfile.open(scratch / "schema41.tar") as stream:
        stream.extractall(archived, filter="data")
    # The runtime dependency set of the pinned writer matches this checkout, so
    # the current project environment drives the archived source through
    # PYTHONPATH, exactly like the schema-33 writer before it.
    env = private_environment(scratch)
    env.update(HOME=str(scratch / "home"), CODEX_HOME=str(scratch / "home/codex"),
               CLAUDE_CONFIG_DIR=str(scratch / "home/claude"), DSH_HOME=str(scratch / "home/dsh"),
               ZCODE_DATA_BASE_DIR=str(scratch / "home/zcode"), XDG_CONFIG_HOME=str(scratch / "home/config"),
               XDG_DATA_HOME=str(scratch / "home/data"), XDG_CACHE_HOME=str(scratch / "home/cache"),
               PYTHONPATH=str(archived / "src"))
    run([sys.executable, str(Path(__file__).resolve()), "--populate-helper-retirement",
         "--work-dir", str(scratch)], cwd=root, env=env)
    produced = scratch / "helper-stock-out"
    outputs = {
        "schema-41-helper-retirement-stock.sql": (fixed / "schema-41-helper-retirement-stock.sql"),
        "schema-41-helper-retirement-resources.json": (fixed / "schema-41-helper-retirement-resources.json"),
        "schema-41-helper-offline-stock.sql": (fixed / "schema-41-helper-offline-stock.sql"),
        "schema-41-helper-offline-resources.json": (fixed / "schema-41-helper-offline-resources.json"),
        "schema-41-helper-reject-stock.json": (fixed / "schema-41-helper-reject-stock.json"),
    }
    for name, target in outputs.items():
        shutil.copyfile(produced / name, target)
    scenarios = json.loads((produced / "helper-scenarios.json").read_text(encoding="utf-8"))
    reject_stock = json.loads((fixed / "schema-41-helper-reject-stock.json").read_text(encoding="utf-8"))
    captured_stock = "\n".join(target.read_text(encoding="utf-8") for target in outputs.values())
    metadata["helperRetirementStock"] = {
        "baseBindings": {token: identity for token, identity in fixture["bindings"].items()
                         if identity in captured_stock},
        "baseSha256": digest((fixed / "board.sql").read_bytes()),
        "schema31StockSha256": digest((fixed / "schema-31-stock.sql").read_bytes()),
        "generatorSha256": digest(Path(__file__).read_bytes()),
        "schemaVersion": HELPER_STOCK_SCHEMA,
        "writerCommit": HELPER_WRITER_COMMIT,
        "writerVersion": HELPER_WRITER_VERSION,
        "sqlSha256": digest((fixed / "schema-41-helper-retirement-stock.sql").read_bytes()),
        "resourcesSha256": digest((fixed / "schema-41-helper-retirement-resources.json").read_bytes()),
        "offlineSqlSha256": digest((fixed / "schema-41-helper-offline-stock.sql").read_bytes()),
        "offlineResourcesSha256": digest((fixed / "schema-41-helper-offline-resources.json").read_bytes()),
        "rejectStockSha256": digest((fixed / "schema-41-helper-reject-stock.json").read_bytes()),
        "rejectCases": {name: digest(sql.encode("utf-8"))
                        for name, sql in reject_stock["cases"].items()},
        "scenarios": scenarios["ids"],
        "generationCommand": ("uv run --frozen python packaging/generate-upgrade-fixture.py"
                              " --work-dir tmp/<new-private-dir>"
                              " --helper-retirement-stock-for tests/fixtures/upgrade-floor"),
        "derivation": scenarios["derivation"],
    }
    (fixed / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def generate_worker_request_stock(floor: Path, output: Path) -> None:
    """Derive schema-51 request variants from a floor-written Worker row."""
    base = (floor / "board.sql").read_bytes()
    metadata = json.loads((floor / "metadata.json").read_text(encoding="utf-8"))
    base_sha = digest(base)
    if base_sha != metadata["sqlSha256"]:
        raise ValueError("Fixed floor board digest changed")
    sql = f"""-- Derived on the private schema-51 upgrade of floor board.sql ({base_sha}).
-- The floor already supplies an answered Worker request with a single-action
-- list and system boundaries. Derive an open request with a multi-action list
-- and a request with a string action from a floor-written Worker row.
UPDATE workflow_requests SET
    payload_json=json_set(payload_json,
        '$.neededWork[#]','Ask Host to select scope',
        '$.expectedArtifacts[#]','Review the fixture task'),
    state='open',decided_at=NULL,resolution_json=NULL,response_kind=NULL,response_id=NULL
WHERE request_id=(
    SELECT request_id FROM workflow_requests WHERE summary IS NOT NULL ORDER BY rowid LIMIT 1
);
INSERT INTO workflow_requests(request_id,run_id,summary,payload_json,state,created_at,updated_at)
SELECT 'fixture-schema-51-string-needed',run_id,summary,
       json_set(payload_json,'$.neededWork',json_extract(payload_json,'$.neededWork[0]'),
                '$.trigger',json('{{"kind":"retained-fact"}}')),
       'open',created_at,updated_at
FROM workflow_requests WHERE summary IS NOT NULL ORDER BY rowid LIMIT 1;
"""
    with (output / "schema-51-worker-request-stock.sql").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(sql)


def generate_remote_none_stock(floor: Path, output: Path) -> None:
    """Derive retired schema-52 remote none stock from floor-written work."""
    base_sha = digest((floor / "board.sql").read_bytes())
    metadata = json.loads((floor / "metadata.json").read_text(encoding="utf-8"))
    if base_sha != metadata["sqlSha256"]:
        raise ValueError("Fixed floor board digest changed")
    sql = f"""-- Derived on the private schema-52 upgrade of floor board.sql ({base_sha}).
-- Copy a floor-written cancelled task's adapter, brief and time. Give its
-- derived row the remote none folder, project binding and frozen v5 context
-- that schema 52 accepted. The path belongs to a synthetic Windows node.
INSERT INTO execution_nodes(node_id,node_name,platform,arch,created_at,updated_at)
VALUES('00000000-0000-4000-8000-000000000053','Historical fixture','win32','AMD64','{AT}','{AT}');
INSERT INTO projects(project_id,kind,path)
VALUES('fixture-retired-remote-project','folder','Z:/retired-remote-fixture');
INSERT INTO tasks(task_id,request_id,spec_json,input_fingerprint,fingerprint_version,adapter,cwd,state,
                  revision,selected_attempt_id,created_at,updated_at)
SELECT 'fixture-retired-remote-run','fixture-retired-remote-request',
       json_set(spec_json,'$.cwd','Z:/retired-remote-fixture'),input_fingerprint,fingerprint_version,
       adapter,'Z:/retired-remote-fixture','cancelled',revision,'fixture-retired-remote-attempt',created_at,updated_at
FROM tasks WHERE state='cancelled' AND adapter!='decision' ORDER BY rowid LIMIT 1;
INSERT INTO workflow_runs(target_node_id,run_id,standalone_project_id,project_kind,checkout,title,
                          execution_workspace_json,state,current_turn_id,current_attempt_id,created_at,updated_at)
SELECT '00000000-0000-4000-8000-000000000053',task_id,'fixture-retired-remote-project','folder','none',
       'Historical remote folder',
       json_object('kind','none','cwd',cwd,'projectId','fixture-retired-remote-project',
                   'access','read','integrator',json_object('role','host')),
       'cancelled','fixture-retired-remote-turn','fixture-retired-remote-attempt',created_at,updated_at
FROM tasks WHERE task_id='fixture-retired-remote-run';
INSERT INTO workflow_scope_versions(run_id,scope_version,actor_role,write_scope_json,stopped_evidence_json,created_at)
SELECT task_id,1,'host','[]',json_object('kind','initial'),created_at
FROM tasks WHERE task_id='fixture-retired-remote-run';
INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,adapter,
                     result_json,result_form,shutdown_confirmed,created_at,updated_at)
SELECT '00000000-0000-4000-8000-000000000053',selected_attempt_id,task_id,1,'fixture','finished',adapter,
       json_object('status','failed','terminationReason','harness-error','error',cwd,'result',json_object('diagnostic',cwd)),
       'archived-report-v1',1,created_at,updated_at
FROM tasks WHERE task_id='fixture-retired-remote-run';
INSERT INTO workflow_turns(turn_id,run_id,attempt_id,generation,turn_index,resume_mode,input_json,access,
                           expected_seconds,state,created_at,updated_at)
SELECT 'fixture-retired-remote-turn',task_id,selected_attempt_id,1,1,'initial',
       json_object('version',5,'taskId',task_id,'attemptId',selected_attempt_id,'generation',1,
                   'turnId','fixture-retired-remote-turn','resumeMode','initial','previousSessionId',NULL,
                   'context',json_object('buddy',NULL),
                   'executionWorkspace',json_object('kind','none','path',cwd,'projectId','fixture-retired-remote-project',
                                                    'projectKind','folder','access','read','integrator',json_object('role','host'))),
       'read',json_extract(spec_json,'$.expectedSeconds'),'failed',created_at,updated_at
FROM tasks WHERE task_id='fixture-retired-remote-run';
INSERT INTO events(kind,task_id,attempt_id,payload_json,created_at)
SELECT 'task.submitted',task_id,selected_attempt_id,json_object('cwd',cwd),created_at
FROM tasks WHERE task_id='fixture-retired-remote-run';
"""
    with (output / "schema-52-remote-none-stock.sql").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(sql)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--output-dir", type=Path, help="Full generated stock destination; supplement mode defaults to a work-dir sibling")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--python", type=Path, help="Use an already prepared read-only dependency interpreter")
    parser.add_argument("--cleanup-stock-for", type=Path, help="Derive and update the interrupted journal for this fixed floor; preserve its base stock")
    parser.add_argument("--reservation-stock-for", type=Path, help="Derive a read-only concluded reservation for this fixed floor; preserve its base stock")
    parser.add_argument("--delivered-stock-for", type=Path, help="Derive a delivered v3 run and its physical resources from the floor writers")
    parser.add_argument("--workspace-growth-stock-for", type=Path, help="Generate schema-33 workspace reference stock on an upgraded private floor")
    parser.add_argument("--legacy-stock-for", type=Path, help="Derive retained v1/v2 profiles from the fixed floor; never rewrite the base")
    parser.add_argument("--model-stock-for", type=Path, help="Generate schema-36 model stock through historical catalog, policy and maintenance writers")
    parser.add_argument("--alias-stock-for", type=Path, help="Derive schema-39 alias migration cases from the fixed floor stock")
    parser.add_argument("--helper-retirement-stock-for", type=Path, help="Generate Schema 41 helper-retirement stock through the pinned 0.69.11 writers")
    parser.add_argument("--remote-none-stock-for", type=Path, help="Derive schema-52 remote none stock from the fixed floor")
    parser.add_argument("--worker-request-stock-for", type=Path, help="Derive schema-51 Worker request stock from the fixed floor")
    parser.add_argument("--populate-helper-retirement", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--populate-model-floor", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--populate-model-maintenance", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--populate-schema33", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--populate", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--verify", action="store_true", help="Only restore and validate; no old-source imports")
    args = parser.parse_args()
    if args.worker_request_stock_for or args.remote_none_stock_for:
        floor = args.worker_request_stock_for or args.remote_none_stock_for
        if args.output_dir is None or args.output_dir.resolve() == floor.resolve():
            parser.error("Supplement stock requires an existing output-dir separate from the fixed floor")
        supplement = generate_worker_request_stock if args.worker_request_stock_for else generate_remote_none_stock
        supplement(floor, args.output_dir)
        return
    if args.work_dir is None:
        parser.error("--work-dir is required for this mode")
    if args.output_dir is None:
        args.output_dir = (args.work_dir.with_name(args.work_dir.name + "-generated")
                           if (args.cleanup_stock_for or args.reservation_stock_for or args.delivered_stock_for or args.workspace_growth_stock_for or args.legacy_stock_for or args.alias_stock_for) and not args.verify else Path("tests/fixtures/upgrade-floor"))
    if any(fixed and args.output_dir.resolve() == fixed.resolve()
           for fixed in (args.cleanup_stock_for, args.reservation_stock_for, args.delivered_stock_for, args.workspace_growth_stock_for, args.legacy_stock_for, args.alias_stock_for)):
        parser.error("supplements require a separate output-dir to preserve the fixed floor payloads")
    if args.populate_helper_retirement:
        populate_helper_retirement(args)
    elif args.populate_model_floor:
        populate_model_floor(args)
    elif args.populate_model_maintenance:
        populate_model_maintenance(args)
    elif args.model_stock_for:
        derive_schema36_model_stock(args)
    elif args.helper_retirement_stock_for:
        derive_helper_retirement_stock(args)
    elif args.alias_stock_for:
        floor = args.alias_stock_for
        with sqlite3.connect(':memory:') as connection:
            connection.executescript((floor / 'board.sql').read_text(encoding='utf-8'))
            assert connection.execute('SELECT COUNT(*) FROM buddies WHERE label IS NOT NULL').fetchone()[0] >= 3
            assert connection.execute("SELECT COUNT(*) FROM evaluation_catalog WHERE discovery_id='cat-89b5b236ee44be1428bb5c86'").fetchone()[0] == 1
        sql = """-- Derived on a private schema-39 copy from the three floor-written buddy rows.
-- Alpha retains its proven synthetic description. Beta gets a recorded native
-- description; Gamma loses its current catalog provenance but remains proven
-- by an older payload. An orphan derived from Gamma has no catalog model.
INSERT INTO evaluation_catalog(discovery_id,payload_json)
SELECT 'fixture-native-beta',
       json_set(payload_json, '$.providers[0].models[1].description', 'Native beta description')
FROM evaluation_catalog WHERE discovery_id='cat-89b5b236ee44be1428bb5c86';
UPDATE buddies SET source='catalog:fixture-native-beta',
                   description='Native beta description'
WHERE buddy_id='codex:openai:fixture-beta:high';
UPDATE buddies SET source='catalog:fixture-missing-gamma'
WHERE buddy_id='codex:openai:fixture-gamma:high';
INSERT INTO buddies(buddy_id,label,harness,provider,model,effort,available,
                    enabled,capabilities_json,context_window,description,source,
                    unavailable_code,unavailable_params_json,unavailable_content)
SELECT 'codex:openai:fixture-orphan:high','fixture-orphan · high',harness,
       provider,'fixture-orphan',effort,available,enabled,capabilities_json,
       context_window,'fixture-orphan via openai','catalog:fixture-missing-orphan',
       unavailable_code,unavailable_params_json,unavailable_content
FROM buddies WHERE buddy_id='codex:openai:fixture-gamma:high';
-- The next two efforts derive from Alpha's floor-written identity and columns;
-- the native-unavailable and confirmed-absent models below derive from Gamma.
-- The original floor writer supplied the catalog payload and buddy rows;
-- schema-39 status writers could later overwrite their availability columns.
INSERT INTO buddies(buddy_id,label,harness,provider,model,effort,available,
                    enabled,capabilities_json,context_window,description,source,
                    unavailable_code,unavailable_params_json,unavailable_content)
SELECT 'codex:openai:fixture-alpha:medium','fixture-alpha · medium',harness,
       provider,'fixture-alpha','medium',0,enabled,
       '["execution:codex","effort:medium","input:text"]',context_window,
       description,source,'catalog.effort-retired','{}',NULL
FROM buddies WHERE buddy_id='codex:openai:fixture-alpha:high';
UPDATE buddies SET description='Stale alternate detail',context_window=4096,
                   capabilities_json='["execution:codex","effort:medium","input:image"]',
                   source='catalog:cat-89b5b236ee44be1428bb5c86'
WHERE buddy_id='codex:openai:fixture-alpha:medium';
INSERT INTO buddies(buddy_id,label,harness,provider,model,effort,available,
                    enabled,capabilities_json,context_window,description,source,
                    unavailable_code,unavailable_params_json,unavailable_content)
SELECT 'codex:openai:fixture-alpha:low','fixture-alpha · low',harness,
       provider,'fixture-alpha','low',0,enabled,
       '["execution:codex","effort:low","input:text"]',context_window,
       description,source,'harness.unhealthy','{}',NULL
FROM buddies WHERE buddy_id='codex:openai:fixture-alpha:high';
INSERT INTO buddies(buddy_id,label,harness,provider,model,effort,available,
                    enabled,capabilities_json,context_window,description,source,
                    unavailable_code,unavailable_params_json,unavailable_content)
SELECT 'codex:openai:fixture-native:high','fixture-native · high',harness,
       provider,'fixture-native',effort,0,enabled,capabilities_json,context_window,
       'Native model detail',source,'catalog.native-unavailable','{"detail":"native"}',
       'Native diagnostic'
FROM buddies WHERE buddy_id='codex:openai:fixture-gamma:high';
INSERT INTO buddies(buddy_id,label,harness,provider,model,effort,available,
                    enabled,capabilities_json,context_window,description,source,
                    unavailable_code,unavailable_params_json,unavailable_content)
SELECT 'codex:openai:fixture-absent:high','fixture-absent · high',harness,
       provider,'fixture-absent',effort,0,enabled,capabilities_json,context_window,
       'Remembered absent model',source,'catalog.model-absent','{}',NULL
FROM buddies WHERE buddy_id='codex:openai:fixture-gamma:high';
INSERT INTO model_service_concurrency(harness,provider,model,concurrency_limit)
VALUES('codex','openai','fixture-native',5);
"""
        args.output_dir.mkdir(parents=True, exist_ok=False)
        (args.output_dir / 'schema-39-alias-stock.sql').write_text(sql, encoding='utf-8')
        catalog_sql = """-- Multi-effort catalog stock derived from the floor-written alpha row.
-- The payload copies replace only model metadata in a retained floor payload.
-- Later statements follow the old writers: retirement/health changes a cause;
-- disappearance confirmation changes only rows that are still available.
INSERT INTO evaluation_catalog(discovery_id,payload_json)
SELECT 'catalog-stock-active',json_set(payload_json,'$.providers[0].efforts',json('["high","xhigh"]'),'$.providers[0].models',json('[{"id":"stock-absent-retired","name":"stock-absent-retired","description":"Confirmed model detail","contextWindow":65536,"inputModalities":["text"],"efforts":["high"],"available":true,"unavailableReason":null,"unavailableContent":null},{"id":"stock-pending-retired","name":"stock-pending-retired","description":"Current pending detail","contextWindow":32768,"inputModalities":["text","image"],"efforts":["high"],"available":true,"unavailableReason":null,"unavailableContent":null},{"id":"stock-confirmed-health","name":"stock-confirmed-health","description":"Confirmed health detail","contextWindow":8192,"inputModalities":["text"],"efforts":["high","xhigh"],"available":true,"unavailableReason":null,"unavailableContent":null},{"id":"stock-health-only","name":"stock-health-only","description":"Health masked detail","contextWindow":16384,"inputModalities":["text"],"efforts":["high"],"available":true,"unavailableReason":null,"unavailableContent":null},{"id":"stock-all-retired","name":"stock-all-retired","description":"Old retired detail","contextWindow":2048,"inputModalities":["text"],"efforts":["high","xhigh"],"available":true,"unavailableReason":null,"unavailableContent":null}]'))
FROM evaluation_catalog WHERE discovery_id='cat-89b5b236ee44be1428bb5c86';
INSERT INTO evaluation_catalog(discovery_id,payload_json)
SELECT 'catalog-stock-stale',json_set(payload_json,'$.providers[0].efforts',json('["high","xhigh"]'),'$.providers[0].models',json('[{"id":"stock-absent-retired","name":"stock-absent-retired","description":"Stale retired detail","contextWindow":4096,"inputModalities":["audio"],"efforts":["high","xhigh"],"available":true,"unavailableReason":null,"unavailableContent":null},{"id":"stock-pending-retired","name":"stock-pending-retired","description":"Stale retired detail","contextWindow":4096,"inputModalities":["audio"],"efforts":["high","xhigh"],"available":false,"unavailableReason":{"code":"catalog.native-unavailable","params":{}},"unavailableContent":"Stale native limitation"},{"id":"stock-confirmed-health","name":"stock-confirmed-health","description":"Stale retired detail","contextWindow":4096,"inputModalities":["audio"],"efforts":["high","xhigh"],"available":false,"unavailableReason":{"code":"catalog.native-unavailable","params":{}},"unavailableContent":"Stale native limitation"},{"id":"stock-health-only","name":"stock-health-only","description":"Stale retired detail","contextWindow":4096,"inputModalities":["audio"],"efforts":["high","xhigh"],"available":false,"unavailableReason":{"code":"catalog.native-unavailable","params":{}},"unavailableContent":"Stale native limitation"},{"id":"stock-all-retired","name":"stock-all-retired","description":"Stale retired detail","contextWindow":4096,"inputModalities":["audio"],"efforts":["high","xhigh"],"available":false,"unavailableReason":{"code":"catalog.native-unavailable","params":{}},"unavailableContent":"Stale native limitation"}]'))
FROM evaluation_catalog WHERE discovery_id='cat-89b5b236ee44be1428bb5c86';
INSERT INTO buddies(buddy_id,label,harness,provider,model,effort,available,enabled,
                    capabilities_json,context_window,description,source,
                    unavailable_code,unavailable_params_json,unavailable_content)
SELECT 'codex:openai:stock-absent-retired:high','stock-absent-retired · high','codex',provider,
       'stock-absent-retired','high',1,enabled,'["execution:codex","effort:high","input:text"]',65536,'Confirmed model detail',
       'catalog:catalog-stock-active',NULL,NULL,NULL
FROM buddies WHERE buddy_id='codex:openai:fixture-alpha:high';
INSERT INTO buddies(buddy_id,label,harness,provider,model,effort,available,enabled,
                    capabilities_json,context_window,description,source,
                    unavailable_code,unavailable_params_json,unavailable_content)
SELECT 'codex:openai:stock-absent-retired:xhigh','stock-absent-retired · xhigh','codex',provider,
       'stock-absent-retired','xhigh',0,enabled,'["execution:codex","effort:xhigh","input:audio"]',4096,'Stale retired detail',
       'catalog:catalog-stock-stale','catalog.effort-retired','{}',NULL
FROM buddies WHERE buddy_id='codex:openai:fixture-alpha:high';
UPDATE buddies SET available=0,unavailable_code='catalog.model-absent',
                   unavailable_params_json='{}',unavailable_content=NULL
WHERE harness='codex' AND provider='openai' AND model='stock-absent-retired' AND available=1;
INSERT INTO buddies(buddy_id,label,harness,provider,model,effort,available,enabled,
                    capabilities_json,context_window,description,source,
                    unavailable_code,unavailable_params_json,unavailable_content)
SELECT 'codex:openai:stock-pending-retired:high','stock-pending-retired · high','codex',provider,
       'stock-pending-retired','high',1,enabled,'["execution:codex","effort:high","input:text","input:image"]',32768,'Current pending detail',
       'catalog:catalog-stock-active',NULL,NULL,NULL
FROM buddies WHERE buddy_id='codex:openai:fixture-alpha:high';
INSERT INTO buddies(buddy_id,label,harness,provider,model,effort,available,enabled,
                    capabilities_json,context_window,description,source,
                    unavailable_code,unavailable_params_json,unavailable_content)
SELECT 'codex:openai:stock-pending-retired:xhigh','stock-pending-retired · xhigh','codex',provider,
       'stock-pending-retired','xhigh',0,enabled,'["execution:codex","effort:xhigh","input:audio"]',4096,'Stale retired detail',
       'catalog:catalog-stock-stale','catalog.effort-retired','{}',NULL
FROM buddies WHERE buddy_id='codex:openai:fixture-alpha:high';
INSERT INTO buddies(buddy_id,label,harness,provider,model,effort,available,enabled,
                    capabilities_json,context_window,description,source,
                    unavailable_code,unavailable_params_json,unavailable_content)
SELECT 'codex:openai:stock-confirmed-health:high','stock-confirmed-health · high','codex',provider,
       'stock-confirmed-health','high',1,enabled,'["execution:codex","effort:high","input:text"]',8192,'Confirmed health detail',
       'catalog:catalog-stock-active',NULL,NULL,NULL
FROM buddies WHERE buddy_id='codex:openai:fixture-alpha:high';
INSERT INTO buddies(buddy_id,label,harness,provider,model,effort,available,enabled,
                    capabilities_json,context_window,description,source,
                    unavailable_code,unavailable_params_json,unavailable_content)
SELECT 'codex:openai:stock-confirmed-health:xhigh','stock-confirmed-health · xhigh','codex',provider,
       'stock-confirmed-health','xhigh',0,enabled,'["execution:codex","effort:xhigh","input:audio"]',4096,'Stale retired detail',
       'catalog:catalog-stock-stale','harness.probe-failed','{"operation":"probe"}',NULL
FROM buddies WHERE buddy_id='codex:openai:fixture-alpha:high';
UPDATE buddies SET available=0,unavailable_code='catalog.model-absent',
                   unavailable_params_json='{}',unavailable_content=NULL
WHERE harness='codex' AND provider='openai' AND model='stock-confirmed-health' AND available=1;
INSERT INTO buddies(buddy_id,label,harness,provider,model,effort,available,enabled,
                    capabilities_json,context_window,description,source,
                    unavailable_code,unavailable_params_json,unavailable_content)
SELECT 'codex:openai:stock-health-only:high','stock-health-only · high','codex',provider,
       'stock-health-only','high',0,enabled,'["execution:codex","effort:high","input:text"]',16384,'Health masked detail',
       'catalog:catalog-stock-active','harness.probe-failed','{"operation":"probe"}',NULL
FROM buddies WHERE buddy_id='codex:openai:fixture-alpha:high';
INSERT INTO buddies(buddy_id,label,harness,provider,model,effort,available,enabled,
                    capabilities_json,context_window,description,source,
                    unavailable_code,unavailable_params_json,unavailable_content)
SELECT 'codex:openai:stock-all-retired:high','stock-all-retired · high','codex',provider,
       'stock-all-retired','high',0,enabled,'["execution:codex","effort:high","input:text"]',2048,'Old retired detail',
       'catalog:catalog-stock-active','catalog.effort-retired','{}',NULL
FROM buddies WHERE buddy_id='codex:openai:fixture-alpha:high';
INSERT INTO buddies(buddy_id,label,harness,provider,model,effort,available,enabled,
                    capabilities_json,context_window,description,source,
                    unavailable_code,unavailable_params_json,unavailable_content)
SELECT 'codex:openai:stock-all-retired:xhigh','stock-all-retired · xhigh','codex',provider,
       'stock-all-retired','xhigh',0,enabled,'["execution:codex","effort:xhigh","input:audio"]',1024,'Last retired detail',
       'catalog:catalog-stock-stale','catalog.effort-retired','{}',NULL
FROM buddies WHERE buddy_id='codex:openai:fixture-alpha:high';
INSERT INTO catalog_pending(harness,provider,model,since,efforts_json)
VALUES('codex','openai','stock-pending-retired','2026-01-01T00:02:00.000Z','["high"]');
INSERT INTO events(kind,payload_json,created_at)
VALUES('catalog.model_unavailable',
       '{"harness":"codex","provider":"openai","model":"stock-absent-retired","pendingSince":"2025-12-31T23:01:30.000Z","confirmedAt":"2026-01-01T00:01:30.000Z"}',
       '2026-01-01T00:01:30.000Z');
-- A confirmed cause survives even when its current reading and event are gone.
INSERT INTO buddies(buddy_id,label,harness,provider,model,effort,available,enabled,
                    capabilities_json,context_window,description,source,
                    unavailable_code,unavailable_params_json,unavailable_content)
SELECT 'claude:openai:stock-no-time:high','stock-no-time · high','claude',provider,
       'stock-no-time','high',0,enabled,'["execution:claude","effort:high","input:text"]',8192,'No-time confirmed detail',
       'catalog:catalog-stock-active','catalog.model-absent','{}',NULL
FROM buddies WHERE buddy_id='codex:openai:fixture-alpha:high';
INSERT INTO buddies(buddy_id,label,harness,provider,model,effort,available,enabled,
                    capabilities_json,context_window,description,source,
                    unavailable_code,unavailable_params_json,unavailable_content)
SELECT 'claude:openai:stock-no-time:xhigh','stock-no-time · xhigh','claude',provider,
       'stock-no-time','xhigh',0,enabled,'["execution:claude","effort:xhigh","input:audio"]',4096,'Stale no-time detail',
       'catalog:catalog-stock-active','catalog.effort-retired','{}',NULL
FROM buddies WHERE buddy_id='codex:openai:fixture-alpha:high';
"""
        (args.output_dir / 'schema-39-catalog-stock.sql').write_text(catalog_sql, encoding='utf-8')
    elif args.legacy_stock_for:
        derive_legacy_stock(args)
    elif args.verify:
        args.work_dir.mkdir(parents=True, exist_ok=False)
        print(json.dumps(verify(args.output_dir, args.work_dir / "restored.sqlite3"), ensure_ascii=False))
    elif args.populate:
        populate(args)
    elif args.populate_schema33:
        populate_schema33(args)
    else:
        generate(args)


if __name__ == "__main__":
    if "--issue-stock-for" in sys.argv:
        issue_stock_main()
    else:
        main()
