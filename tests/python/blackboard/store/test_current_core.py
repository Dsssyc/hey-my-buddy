"""Only the current schema and named RPC surface are accepted; archives stay intact."""
from admission import admit_execution
import ast
import contextlib
import importlib.util
import io
import json
import os
import re
from pathlib import Path
import sqlite3
import stat
import sys
from unittest.mock import patch

from support import BoardTestCase
from private_acl import assert_private_path
from hey_my_buddy.cli import main as cli
from hey_my_buddy.blackboard.service import daemon
from hey_my_buddy.protocol import schemas, transport
from hey_my_buddy.protocol.contracts import CONTRACT_VERSION, BuddyControl
from hey_my_buddy.protocol.requests import dump_request, parse_request
from hey_my_buddy.blackboard.store.db import Corruption, Database, SCHEMA_VERSION, SECRET_KEY
from hey_my_buddy.errors import BoardError
from hey_my_buddy.blackboard.service.service import CONTROL_OPERATIONS
from hey_my_buddy.blackboard.store.store import BoardStore


def frozen_schema_imports(source: Path):
    frozen_module = re.compile(r"^schema_\d+_\d+$")
    for path in source.rglob("*.py"):
        if path == source / "blackboard" / "store" / "upgrade.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            modules = [alias.name for alias in node.names]
            if isinstance(node, ast.ImportFrom) and node.module:
                modules.append(node.module)
            for module in modules:
                if any(frozen_module.fullmatch(part) for part in module.split(".")):
                    yield path, node.lineno, module


class CurrentCoreTests(BoardTestCase):
    def test_current_modules_do_not_import_frozen_schema_steps(self):
        source = Path(__file__).resolve().parents[4] / "src" / "hey_my_buddy"
        self.assertEqual(list(frozen_schema_imports(source)), [])

    def test_frozen_imports_through_packages_and_relative_paths_are_detected(self):
        source = self.directory / "source"
        imports = (
            "import hey_my_buddy.blackboard.store.schema_37_38 as step\n"
            "from .schema_37_38 import upgrade\n"
            "from . import schema_37_38 as step\n"
            "from hey_my_buddy.blackboard.store import db, schema_37_38\n"
        )
        installer = source / "install" / "upgrade.py"
        store_upgrade = source / "blackboard" / "store" / "upgrade.py"
        for path in (installer, store_upgrade):
            path.parent.mkdir(parents=True)
            path.write_text(imports, encoding="utf-8")
        (source / "current.py").write_text(
            "import sqlite3 as schema_37_38\n"
            "from . import schema\n"
            "from hey_my_buddy.blackboard.store import db\n",
            encoding="utf-8",
        )
        self.assertEqual(list(frozen_schema_imports(source)), [
            (installer, 1, "hey_my_buddy.blackboard.store.schema_37_38"),
            (installer, 2, "schema_37_38"),
            (installer, 3, "schema_37_38"),
            (installer, 4, "schema_37_38"),
        ])

    def test_frozen_schema_steps_import_only_the_standard_library(self):
        source = Path(__file__).resolve().parents[4] / "src" / "hey_my_buddy" / "blackboard" / "store"
        for name in ("schema_30_31.py", "schema_31_32.py", "schema_32_33.py", "schema_33_34.py",
                     "schema_34_35.py", "schema_35_36.py", "schema_36_37.py", "schema_37_38.py",
                     "schema_38_39.py", "schema_39_40.py", "schema_40_41.py", "schema_41_42.py",
                     "schema_42_43.py", "schema_43_44.py", "schema_44_45.py", "schema_45_46.py", "schema_46_47.py",
                     "schema_47_48.py", "schema_48_49.py"):
            tree = ast.parse((source / name).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    self.assertEqual(node.level, 0, (name, node.lineno))
                    modules = [node.module]
                else:
                    continue
                for module in modules:
                    self.assertIn(module.split(".")[0], sys.stdlib_module_names, (name, node.lineno, module))

    def test_fresh_database_creates_private_file_without_changing_directory_mode(self):
        directory = self.directory / "database-mode"
        directory.mkdir(mode=0o750)
        if os.name != 'nt':
            directory.chmod(0o750)
        database = Database(directory)
        database.initialize()
        self.addCleanup(database.close)
        with database.read() as connection:
            meta = dict(connection.execute("SELECT key, value FROM meta"))
        self.assertEqual(meta['schema_version'], str(SCHEMA_VERSION))
        self.assertEqual(bytes.fromhex(meta[SECRET_KEY]), database.secret)
        if os.name != 'nt':
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o750)
        assert_private_path(self, database.path, 0o600)

    def test_existing_database_without_secret_is_corruption(self):
        directory = self.directory / "missing-secret"
        database = Database(directory)
        database.initialize()
        database.close()
        with contextlib.closing(sqlite3.connect(directory / 'board.sqlite3')) as connection, connection:
            connection.execute("DELETE FROM meta WHERE key=?", (SECRET_KEY,))
        reopened = Database(directory)
        self.addCleanup(reopened.close)
        with self.assertRaisesRegex(Corruption, "no capability secret"):
            reopened.initialize()
        with contextlib.closing(sqlite3.connect(directory / 'board.sqlite3')) as connection:
            self.assertIsNone(connection.execute("SELECT value FROM meta WHERE key=?", (SECRET_KEY,)).fetchone())

    def test_event_actor_roles_are_closed_to_production_roles(self):
        board = self.board()
        with board.store.db.write() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO events(kind,payload_json,actor_role,actor_id,created_at) "
                                   "VALUES('fixture','{}','worker','one','2026-01-01T00:00:00Z')")
            connection.execute("INSERT INTO events(kind,payload_json,actor_role,actor_id,created_at) "
                               "VALUES('fixture','{}','service','service','2026-01-01T00:00:00Z')")

    def old_database(self, directory, version, *, has_meta=True):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "board.sqlite3"
        with contextlib.closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE TABLE archived_records(id TEXT PRIMARY KEY, value TEXT)")
            connection.execute("INSERT INTO archived_records VALUES('kept', 'unchanged')")
            if has_meta:
                connection.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                if version is not None:
                    connection.execute("INSERT INTO meta VALUES('schema_version', ?)", (version,))
        return path

    def test_fresh_schema_has_only_current_fields_and_survives_reopen(self):
        signature = json.loads((Path(__file__).resolve().parents[2] / "protocol" / "contract_signatures.json").read_text(encoding="utf-8"))
        self.assertEqual(CONTRACT_VERSION, signature["contractVersion"])
        self.assertEqual(SCHEMA_VERSION, 53)
        board = self.board()
        with board.store.db.read() as connection:
            self.assertEqual(connection.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], str(SCHEMA_VERSION))
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(tasks)")}
            attempt_columns = {row["name"] for row in connection.execute("PRAGMA table_info(attempts)")}
        self.assertTrue({"input_fingerprint", "fingerprint_version", "selected_attempt_id"}.issubset(columns))
        self.assertNotIn("result_command_id", attempt_columns)
        self.assertFalse(any(name.startswith("legacy") for name in columns))
        request = {"requestId": "same-current-input", "task": "current task", "cwd": str(self.workdir()),
                   "adapter": "command", "argv": ["/bin/true"], "expectedSeconds": 1800}
        first = board.submit_execution(**request)
        reopened = BoardStore(self.directory)
        self.addCleanup(reopened.db.close)
        reopened.initialize()
        replay = reopened.task_submit(request)
        self.assertTrue(replay["duplicate"])
        self.assertEqual(first["task"]["runId"], replay["task"]["runId"])
        self.assertNotIn("legacy", replay["task"])
        self.assertEqual(replay["task"]["fingerprintVersion"], schemas.FINGERPRINT_VERSION_CURRENT)

    def test_host_task_identity_and_state_have_one_name(self):
        board = self.board()
        task = board.submit_execution(requestId="one-name", task="work", cwd=str(self.workdir()),
                                      adapter="command", argv=["true"], expectedSeconds=1800)["task"]
        self.assertNotIn("taskId", task)
        self.assertNotIn("status", task)
        self.assertEqual(task["state"], "queued")
        self.assertEqual(board.call("task_get", {"requestId": "one-name"})["task"]["runId"], task["runId"])
        with self.assertRaises(BoardError) as caught:
            board.call("task_get", {"taskId": task["runId"]})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_pairing_sets_a_unique_default_alias_and_preserves_peer_identity(self):
        store = self.board().store
        local, = store.list_nodes()
        name = "l" * 64
        store.rename_node(local["nodeId"], name)
        peer = "12340000-0000-4000-8000-000000000001"
        another = "12340000-0000-4000-8000-000000000002"
        board_id = "a1b20000-0000-4000-8000-000000000001"
        info = {"nodeName": name.upper(), "platform": "linux", "arch": "arm64", "ledgerId": peer}

        def pairing(node_id, **fields):
            request = {"nodeId": node_id, "nodeName": name.upper(), "relayRoute": f"hmb-node-{node_id}",
                       "token": "a" * 64, "bridgeId": "00000000-0000-4000-8000-0000000000bb", **fields}
            return dump_request(parse_request("node-pair", request, audience="operations"))

        with self.assertRaises(BoardError) as failure:
            store.pair_node(pairing(peer, nodeAlias=name), info)
        self.assertEqual(failure.exception.code, "ALIAS_CONFLICT")
        with self.assertRaises(BoardError) as invalid:
            pairing(peer, accountScope="other")
        self.assertEqual(invalid.exception.code, "INVALID_ARGUMENT")

        paired = store.pair_node(pairing(peer, accountScope="separate", peerBoardId=board_id), info)
        self.assertEqual(paired["alias"], name.upper()[:-5] + "-1234")
        self.assertEqual(paired["accountScope"], "separate")
        self.assertEqual(paired["peerBoardId"], board_id)
        other = store.pair_node(pairing(another), info | {"ledgerId": another})
        self.assertEqual(other["alias"], name.upper()[:-7] + "-1234-2")
        self.assertEqual(other["accountScope"], "shared")
        self.assertIsNone(other["peerBoardId"])
        self.assertEqual(store.pair_node(pairing(peer), info)["accountScope"], "separate")
        self.assertEqual({node["nodeId"]: node["peerBoardId"] for node in store.list_nodes()}[peer], board_id)

    def test_meta_writers_are_only_the_two_board_singletons(self):
        source = Path(__file__).resolve().parents[4] / "src" / "hey_my_buddy"
        writes = []
        for path in source.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if re.search(r"\b(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|UPDATE|DELETE\s+FROM)\s+meta\b",
                                 node.value, re.IGNORECASE):
                        writes.append((path.relative_to(source).as_posix(), node.value))
        self.assertEqual(sorted(writes), sorted([
            ("blackboard/store/db.py", "INSERT INTO meta(key, value) VALUES('schema_version', ?)"),
            ("blackboard/store/db.py", "INSERT INTO meta(key, value) VALUES(?, ?)"),
            ("blackboard/store/schema_30_31.py", "UPDATE meta SET value='31' WHERE key='schema_version'"),
            ("blackboard/store/schema_31_32.py", "UPDATE meta SET value='32' WHERE key='schema_version'"),
            ("blackboard/store/schema_32_33.py", "UPDATE meta SET value='33' WHERE key='schema_version'"),
            ("blackboard/store/schema_33_34.py", "UPDATE meta SET value='34' WHERE key='schema_version'"),
            ("blackboard/store/schema_34_35.py", "UPDATE meta SET value='35' WHERE key='schema_version'"),
            ("blackboard/store/schema_35_36.py", "UPDATE meta SET value='36' WHERE key='schema_version'"),
            ("blackboard/store/schema_36_37.py", "UPDATE meta SET value='37' WHERE key='schema_version'"),
            ("blackboard/store/schema_37_38.py", "UPDATE meta SET value='38' WHERE key='schema_version'"),
            ("blackboard/store/schema_38_39.py", "UPDATE meta SET value='39' WHERE key='schema_version'"),
            ("blackboard/store/schema_39_40.py", "UPDATE meta SET value='40' WHERE key='schema_version'"),
            ("blackboard/store/schema_40_41.py", "UPDATE meta SET value='41' WHERE key='schema_version'"),
            ("blackboard/store/schema_41_42.py", "UPDATE meta SET value='42' WHERE key='schema_version'"),
            ("blackboard/store/schema_42_43.py", "UPDATE meta SET value='43' WHERE key='schema_version'"),
            ("blackboard/store/schema_43_44.py", "UPDATE meta SET value='44' WHERE key='schema_version'"),
            ("blackboard/store/schema_44_45.py", "UPDATE meta SET value='45' WHERE key='schema_version'"),
            ("blackboard/store/schema_45_46.py", "UPDATE meta SET value='46' WHERE key='schema_version'"),
            ("blackboard/store/schema_46_47.py", "UPDATE meta SET value='47' WHERE key='schema_version'"),
            ("blackboard/store/schema_47_48.py", "UPDATE meta SET value='48' WHERE key='schema_version'"),
            ("blackboard/store/schema_48_49.py", "UPDATE meta SET value='49' WHERE key='schema_version'"),
            ("blackboard/store/schema_49_50.py", "UPDATE meta SET value='50' WHERE key='schema_version'"),
            ("blackboard/store/schema_50_51.py", "UPDATE meta SET value='51' WHERE key='schema_version'"),
            ("blackboard/store/schema_51_52.py", "UPDATE meta SET value='52' WHERE key='schema_version'"),
            ("blackboard/store/schema_52_53.py", "UPDATE meta SET value='53' WHERE key='schema_version'"),
        ]))
        board = self.board()
        with board.store.db.read() as connection:
            self.assertEqual({row[0] for row in connection.execute("SELECT key FROM meta")},
                             {"schema_version", "capability_secret"})
        self.assertFalse(hasattr(Database, "meta"))
        self.assertFalse(hasattr(Database, "set_meta"))

    def test_unsupported_schema_is_rejected_without_rewriting_archive(self):
        # Schema 18 is now as unsupported as every older board form.
        for version in ("5", "6", "7", "8", "9", "10", "11", "12", "13", "14", "15", "16", "17", "18", "24", "25", "26", "27", "28", "30", "999", None, "unrecognized"):
            with self.subTest(version=version):
                directory = self.directory / str(version)
                path = self.old_database(directory, version)
                if os.name != 'nt':
                    directory.chmod(0o750)
                before = path.read_bytes()
                before_entries = sorted(item.name for item in directory.iterdir())
                with self.assertRaises(Corruption) as caught:
                    Database(directory).initialize()
                self.assertIn("Retain other unsupported state as an archive", str(caught.exception))
                self.assertIn(f"only schema {SCHEMA_VERSION}", str(caught.exception))
                self.assertNotIn("schema 18 requires an explicit idle upgrade", str(caught.exception))
                self.assertNotIn("migrate", str(caught.exception))
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(sorted(item.name for item in directory.iterdir()), before_entries)
                assert_private_path(self, directory, 0o750)

    def test_unversioned_or_non_sqlite_files_are_not_adopted(self):
        directory = self.directory / "unversioned"
        path = self.old_database(directory, None, has_meta=False)
        before = path.read_bytes()
        with self.assertRaisesRegex(Corruption, "Retain other unsupported state as an archive"):
            Database(directory).initialize()
        self.assertEqual(path.read_bytes(), before)
        other = self.directory / "non-sqlite"
        other.mkdir()
        file = other / "board.sqlite3"
        file.write_bytes(b"not a supported board format")
        with self.assertRaisesRegex(Corruption, "Retain other unsupported state as an archive"):
            Database(other).initialize()
        self.assertEqual(file.read_bytes(), b"not a supported board format")

    def test_default_current_state_is_a_new_child_directory(self):
        home = self.directory / "home"
        archive = home / ("AppData/Local" if os.name == "nt" else ".local/share") / "hey-my-buddy"
        old_file = self.old_database(archive, "7")
        before = old_file.read_bytes()
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, "home", return_value=home):
            from hey_my_buddy import state_root
            current = state_root.get_state_dir()
            self.assertEqual(current, (archive / "state").resolve())
            database = Database(current)
            self.addCleanup(database.close)
            database.initialize()
        self.assertEqual(old_file.read_bytes(), before)
        self.assertTrue((current / "board.sqlite3").is_file())

    def test_removed_entrypoints_are_absent_on_each_current_surface(self):
        board = self.board()
        for method, operation in (("legacy-import", "legacy_import"), ("dashboard", "dashboard"), ("migrate", "migrate")):
            with self.subTest(method=method):
                self.assertNotIn(method, cli.METHODS)
                self.assertNotIn(method, transport.METHOD_MAP)
                self.assertNotIn(method, transport.METHOD_MAP)
                self.assertNotIn(operation, CONTROL_OPERATIONS)
                self.assertFalse(hasattr(BuddyControl, operation))
                self.assertFalse(hasattr(board.service, operation))
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                    cli.main([method, "{}"])
                self.assertEqual(caught.exception.code, 2)
        self.assertFalse(hasattr(daemon, "LegacySocketGuard"))
        for module in ("hey_my_buddy.legacy", "hey_my_buddy.migrate", "hey_my_buddy.dashboard"):
            self.assertIsNone(importlib.util.find_spec(module))
        self.assertFalse(hasattr(schemas, "FINGERPRINT_VERSION_LEGACY"))
        self.assertFalse(hasattr(schemas, "legacy_fingerprint"))
        for operation in ("execution_progress", 'execution_result', "task_get", "console"):
            self.assertIn(operation, CONTROL_OPERATIONS)
        self.assertNotIn("task_submit", CONTROL_OPERATIONS)
        self.assertFalse(hasattr(BuddyControl, "task_submit"))
        self.assertFalse(hasattr(board.service, "task_submit"))
        self.assertNotIn("execution-submit", cli.METHODS)
        self.assertNotIn(("control", "task_submit"), transport.METHOD_MAP.values())
        for operation in ("mesh_link", "mesh_join", "mesh_discover", "mesh_requests",
                          "mesh_approve", "mesh_reject", "mesh_complete"):
            with self.subTest(retired_mesh=operation):
                self.assertNotIn(operation, CONTROL_OPERATIONS)
                self.assertFalse(hasattr(BuddyControl, operation))
                self.assertFalse(hasattr(board.service, operation))
                command = operation.replace("_", "-")
                self.assertNotIn(command, cli.METHODS)
                self.assertNotIn(command, transport.METHOD_MAP)
        from hey_my_buddy.protocol.node_control import NodePairing
        for operation in ("request_pair", "poll_pair", "complete_pair"):
            self.assertFalse(hasattr(NodePairing, operation))
        with self.assertRaises(BoardError) as caught:
            board.call("workflow_get", {"runId": "current-run", "taskId": "silently-ignored-target"})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_result_settles_only_its_unanswered_questions_and_replay_adds_no_events(self):
        for status, confirmed in (("ok", True), ("failed", True), ("cancelled", True)):
            with self.subTest(status=status, shutdownConfirmed=confirmed):
                board = self.board()
                client = board.client()
                task = board.submit_execution(requestId=f"inquiry-end-{status}-{confirmed}", task="return data",
                    cwd=str(self.workdir(f"{status}-{confirmed}")), adapter="command", argv=["true"],
                                              expectedSeconds=1800)["task"]
                claim = admit_execution(client, "n" * 32, task_id=task["runId"])["claim"]
                attempt = claim["attempt"]
                other = board.submit_execution(requestId=f"other-{status}-{confirmed}", task="still running",
                    cwd=str(self.workdir(f"other-{status}-{confirmed}")), adapter="command", argv=["true"],
                                               expectedSeconds=1800)["task"]
                other_attempt = admit_execution(client, "o" * 32, task_id=other["runId"])["claim"]["attempt"]
                board.store._message_post(other["runId"], "q-other", "Still there?")
                for inquiry_id in ("q-pending", "q-delivered", "q-answered"):
                    board.store._message_post(task["runId"], inquiry_id, "Status?")
                board.store._message_update(task["runId"], "q-delivered", actor="bridge", state="delivered")
                board.store._message_update(task["runId"], "q-answered", actor="bridge", answer={
                    "text": "Still working", "bytes": 13, "via": None, "toolCallId": None,
                    "at": None, "truncated": False, "source": "bridge-journal",
                })
                report = {"status": status, "shutdownConfirmed": confirmed}
                client.submit_result(attempt["attemptId"], attempt["generation"], "n" * 32, report)
                pending = client.get_message("q-pending", runId=task["runId"])
                self.assertEqual(pending["state"], "unavailable")
                self.assertEqual(pending["reason"], {"code": "inquiry-queued-at-attempt-end", "params": {}})
                delivered = client.get_message("q-delivered", runId=task["runId"])
                self.assertEqual(delivered["state"], "unavailable")
                self.assertEqual(delivered["reason"], {"code": "inquiry-delivered-at-attempt-end", "params": {}})
                self.assertEqual(client.get_message("q-answered", runId=task["runId"])["answer"]["text"], "Still working")
                events = client.read_events(runId=task["runId"])
                unavailable = [e for e in events["events"] if e["kind"] == "message.updated"
                               and e["payload"].get("state") == "unavailable"]
                self.assertEqual(len(unavailable), 2)
                self.assertEqual(unavailable[0]["attemptId"], attempt["attemptId"])
                head = board.store.head()
                with self.assertRaises(BoardError) as caught:
                    client.submit_result(attempt["attemptId"], attempt["generation"], "n" * 32, report)
                self.assertEqual(caught.exception.code, "ATTEMPT_FINISHED")
                self.assertEqual(board.store.head(), head)
                self.assertEqual(client.get_message("q-other", runId=other["runId"])["state"], "queued")
                client.submit_result(other_attempt["attemptId"], other_attempt["generation"], "o" * 32,
                                     {"status": "ok", "shutdownConfirmed": True})

    def test_current_receipt_keeps_result_opaque(self):
        board = self.board()
        client = board.client()
        task = board.submit_execution(requestId="opaque-current-result", task="return data", cwd=str(self.workdir()), adapter="command", argv=["/bin/true"],
                                      expectedSeconds=1800)["task"]
        pass  # Admission is owned by the service.
        claim = admit_execution(client, "n" * 32, task_id=task["runId"])["claim"]
        attempt = claim["attempt"]
        data = {"status": "arbitrary-data", "result": {"turn": {"outcome": {"disposition": "attention"}}}}
        client.submit_result(attempt["attemptId"], attempt["generation"], "n" * 32, {"status": "ok", "result": data, "shutdownConfirmed": True})
        result = client.result(runId=task["runId"])
        self.assertEqual(result["result"], data)
        self.assertEqual(result["resultMeta"]["status"], "ok")
        self.assertNotIn("workflow", result)
