"""Runtime cutovers preserve historical workspace files."""
from contextlib import closing, ExitStack
import json
import os
from pathlib import Path
import shutil
import sqlite3
from unittest import mock

from hey_my_buddy.protocol.contracts import CONTRACT_VERSION
from support import BoardTestCase, write_runtime_entries
from blackboard.store.upgrade_fixture import (
    FIXTURE, complete_fixture_cleanup, load_fixture, load_helper_retirement_stock,
    upgrade_fixture_board_to_41,
)
from hey_my_buddy.blackboard.store import backup, schema_30_31
from hey_my_buddy.blackboard.store.db import SCHEMA_VERSION
from hey_my_buddy.blackboard.store.upgrade import UPGRADE_FLOOR_SCHEMA, upgrade_state
from hey_my_buddy.blackboard.store.store import BoardStore
from hey_my_buddy.blackboard.tasks.session_content import identity
from hey_my_buddy.console.session_content import read as read_session
from hey_my_buddy.errors import BoardError
from hey_my_buddy.install import upgrade
from hey_my_buddy.paths import native_path
from hey_my_buddy.private_dirs import session_record_path


class UpgradeCutoverTests(BoardTestCase):
    def setUp(self):
        super().setUp()
        self.state = self.directory / "state"
        self.fixture = fixture = load_fixture(self.state)
        with closing(sqlite3.connect(self.state / 'board.sqlite3')) as connection:
            complete_fixture_cleanup(connection)
        self.private_files = {relative: native_path(self.state / relative).read_bytes()
                              for relative in fixture['resourceFiles']}
        native_path(self.state / "console-settings.json").write_text('{"theme":"dark"}', encoding="utf-8", newline="\n")
        store = BoardStore(self.state)
        store.db.close()
        old_backup = Path(backup.create(self.state, runtime_identity=None, plugin_commit=None, contract_version=CONTRACT_VERSION)["path"])
        self.retained_archive = self.state / "archives" / "previous"
        shutil.copytree(native_path(old_backup), native_path(self.retained_archive))
        self.archive_bytes = {path.relative_to(native_path(self.retained_archive)): path.read_bytes()
                              for path in native_path(self.retained_archive).rglob("*") if path.is_file()}
        self.assertEqual(backup.verify(self.retained_archive)["schema"], UPGRADE_FLOOR_SCHEMA)
        self.evidence = self.state / "attempts" / "fixture-run" / "fixture-attempt" / "result.json"
        native_path(self.evidence.parent).mkdir(parents=True, exist_ok=True)
        native_path(self.evidence).write_text('{"retained":"evidence"}', encoding="utf-8", newline="\n")
        self.expected_evidence = native_path(self.evidence).read_text(encoding="utf-8")
        self.start_log = self.state / "upgrade-start.log"
        native_path(self.start_log).write_text("retained startup log\n", encoding="utf-8", newline="\n")
        self.expected_start_log = native_path(self.start_log).read_text(encoding="utf-8")
        self.original_board = native_path(self.state / "board.sqlite3").read_bytes()
        self.before = upgrade.idle_snapshot(self.state)
        self.history = {path.relative_to(native_path(self.state)): path.read_bytes()
                        for path in native_path(self.state / "workspaces").rglob("*") if path.is_file()}
        self.assertTrue(self.history)
        self.original_history = dict(self.history)
        self.runtime_root = self.directory / "runtimes"
        self.previous = self.runtime_root / ("a" * 32)
        write_runtime_entries(self.previous, legacy=True)
        self.started_runtimes = []

    def cutover(self, previous: Path, target: Path, *, fail_target=False,
                fail_backup=False, fail_migration=False, interrupt_target=False):
        write_runtime_entries(target, legacy=True)
        endpoint = {"runtimeIdentity": "runtime:" + previous.name,
                    "serviceId": "private-old", "pid": 123, "contractVersion": "fixture-contract"}
        native_path(self.state / "control.json").write_text(json.dumps(endpoint), encoding="utf-8", newline="\n")
        health = {**endpoint, "runtimeContentId": previous.name, "runtimeStable": True,
                  "maxConcurrent": 2, "waitCapacity": 4}

        def start(_state, path):
            self.started_runtimes.append(path)
            if (fail_target or interrupt_target) and path == target:
                # Model writes by a failed replacement after the archive was
                # sealed: rollback replays board/settings, not these records.
                with closing(sqlite3.connect(native_path(self.state / "board.sqlite3"))) as connection, connection:
                    connection.execute("INSERT INTO meta(key,value) VALUES('injected-after-backup','changed')")
                native_path(self.state / "console-settings.json").write_text('{"theme":"light"}', encoding="utf-8", newline="\n")
                self.expected_evidence = '{"retained":"later evidence"}'
                native_path(self.evidence).write_text(self.expected_evidence, encoding="utf-8", newline="\n")
                relative = next(iter(self.history))
                self.history[relative] = b"later checkout content"
                native_path(self.state / relative).write_bytes(self.history[relative])
                self.expected_start_log += "replacement attempted\n"
                native_path(self.start_log).write_text(self.expected_start_log, encoding="utf-8", newline="\n")
            if interrupt_target and path == target:
                raise KeyboardInterrupt("interrupted after backup")
            if fail_target and path == target:
                raise BoardError("INJECTED_START", "new runtime did not start")
            with closing(sqlite3.connect(native_path(self.state / "board.sqlite3"))) as connection:
                schema = int(connection.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0])
            return {**health, "runtimeContentId": path.name, "schemaVersion": schema}

        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, {"HMB_RUNTIME_ROOT": str(self.runtime_root)}))
            for name, options in (
                ("runtime.is_ready", {"return_value": True}),
                ("runtime.read_ready", {"return_value": {"sourceCommit": "fixture-commit"}}),
                ("runtime.materialize", {"return_value": {"runtimeDir": str(target)}}),
                ("probe", {"return_value": health}),
                ("detach", {"return_value": None}),
                ("start", {"side_effect": start}),
            ):
                stack.enter_context(mock.patch("hey_my_buddy.install.upgrade." + name, **options))
            stack.enter_context(mock.patch("hey_my_buddy.install.upgrade.write_active_runtime"))
            stack.enter_context(mock.patch("hey_my_buddy.blackboard.tasks.storage.prune_old_runtimes",
                                           return_value={"complete": True}))
            if fail_backup:
                stack.enter_context(mock.patch.object(
                    backup, "create", side_effect=BoardError("BACKUP_INVALID", "injected backup failure")))
            if fail_migration:
                def failed_migration(state):
                    upgrade_state(state)
                    raise BoardError("INJECTED_MIGRATION", "failed after the schema upgrade")

                stack.enter_context(mock.patch.object(upgrade, "upgrade_state", side_effect=failed_migration))
            if interrupt_target:
                with self.assertRaises(KeyboardInterrupt):
                    upgrade.upgrade(self.state)
                journal = json.loads(native_path(self.state / "upgrade.json").read_text(encoding="utf-8"))
                self.assertEqual(journal["phase"], "prepared")
                return upgrade.recover(self.state, self.runtime_root)
            return upgrade.upgrade(self.state)

    def assert_history_preserved(self, *, migrated=False):
        if migrated:
            with closing(sqlite3.connect(native_path(self.state / 'board.sqlite3'))) as connection:
                self.assertEqual(connection.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0],
                                 str(SCHEMA_VERSION))
            self.assertEqual(upgrade.idle_snapshot(self.state)['schema'], SCHEMA_VERSION)
        else:
            self.assertEqual(native_path(self.state / 'board.sqlite3').read_bytes(), self.original_board)
        self.assertEqual(native_path(self.state / 'console-settings.json').read_text(encoding='utf-8'), '{"theme":"dark"}')
        self.assertEqual(native_path(self.evidence).read_text(encoding='utf-8'), self.expected_evidence)
        self.assertEqual(native_path(self.start_log).read_text(encoding='utf-8'), self.expected_start_log)
        self.assertEqual({path: native_path(self.state / path).read_bytes() for path in self.history}, self.history)
        if self.expected_evidence != '{"retained":"evidence"}':
            self.assertNotEqual(self.history, self.original_history)
        self.assertEqual({path.relative_to(native_path(self.retained_archive)): path.read_bytes()
                          for path in native_path(self.retained_archive).rglob('*') if path.is_file()}, self.archive_bytes)
        for relative, content in self.private_files.items():
            self.assertEqual(native_path(self.state / relative).read_bytes(), self.history.get(Path(relative), content), relative)
        if not migrated:
            self.assertEqual(upgrade.idle_snapshot(self.state), self.before)

    def test_schema_upgrade_then_same_schema_cutover_keep_history(self):
        first, second = (self.runtime_root / (letter * 32) for letter in ('b', 'c'))
        for previous, target, migrated in ((self.previous, first, True), (first, second, False)):
            result = self.cutover(previous, target)
            self.assertTrue(result['upgraded'], result)
            self.assertEqual(backup.verify(Path(result['backup']['path']))['schema'],
                             UPGRADE_FLOOR_SCHEMA if migrated else SCHEMA_VERSION)
            self.assert_history_preserved(migrated=migrated)
            self.original_board = native_path(self.state / 'board.sqlite3').read_bytes()
            self.before = upgrade.idle_snapshot(self.state)
        self.assertEqual(self.started_runtimes, [first, second])

    def prepare_schema31(self):
        with closing(sqlite3.connect(self.state / 'board.sqlite3')) as connection:
            connection.row_factory = sqlite3.Row
            with connection:
                schema_30_31.upgrade(connection)
                for statement in (FIXTURE / 'schema-31-stock.sql').read_text(encoding='utf-8').split(';'):
                    if statement.strip():
                        connection.execute(statement)
        self.original_board = native_path(self.state / 'board.sqlite3').read_bytes()
        self.before = upgrade.idle_snapshot(self.state)
        self.assertEqual(self.before['schema'], 31)

    def test_schema31_install_runs_its_remaining_step_and_preserves_history(self):
        self.prepare_schema31()
        target = self.runtime_root / ('b' * 32)
        result = self.cutover(self.previous, target)
        self.assertTrue(result['upgraded'], result)
        self.assertEqual(backup.verify(Path(result['backup']['path']))['schema'], 31)
        self.assertEqual(self.started_runtimes, [target])
        self.assert_history_preserved(migrated=True)
        with closing(sqlite3.connect(self.state / 'board.sqlite3')) as connection:
            self.assertEqual(connection.execute("SELECT json_extract(spec_json,'$.routerBudgetSeconds')"
                " FROM tasks WHERE task_id='schema31-maintenance-task'").fetchone()[0], 310)

    def test_schema41_install_keeps_split_run_session_at_its_original_path(self):
        fixture = self.fixture
        upgrade_fixture_board_to_41(fixture)
        load_helper_retirement_stock(fixture)
        split = fixture["helperRetirementStock"]["scenarios"]["proxyFamily"]
        old_group = "run:" + split["parentRunId"]
        run_id = split["childRunId"]
        with closing(sqlite3.connect(native_path(self.state / "board.sqlite3"))) as connection:
            attempts = connection.execute(
                "SELECT attempt_id FROM attempts WHERE task_id=?", (run_id,)
            ).fetchall()
        sessions = {
            attempt: native_path(session_record_path(self.state, old_group, attempt)).read_bytes()
            for (attempt,) in attempts
        }
        self.assertTrue(sessions)
        self.before = upgrade.idle_snapshot(self.state)
        target = self.runtime_root / ("b" * 32)
        result = self.cutover(self.previous, target)
        self.assertTrue(result["upgraded"], result)
        self.assertEqual(backup.verify(Path(result["backup"]["path"]))["schema"], 41)
        store = BoardStore(self.state)
        self.addCleanup(store.db.close)
        for attempt, raw in sessions.items():
            with self.subTest(attempt=attempt):
                owner = identity(store, run_id, attempt)
                self.assertEqual(owner["group_id"], "run:" + run_id)
                self.assertEqual(owner["session_group_id"], old_group)
                self.assertEqual(native_path(session_record_path(self.state, old_group, attempt)).read_bytes(), raw)
                self.assertFalse(native_path(session_record_path(self.state, "run:" + run_id, attempt)).exists())
                self.assertTrue(read_session(store, run_id, attempt, {})["events"])

    def test_schema31_install_failure_restores_that_schema_and_previous_runtime(self):
        self.prepare_schema31()
        target = self.runtime_root / ('b' * 32)
        result = self.cutover(self.previous, target, fail_migration=True)
        self.assertFalse(result['upgraded'], result)
        self.assertEqual(result['error']['details']['reason']['code'], 'INJECTED_MIGRATION')
        self.assertEqual(backup.verify(Path(result['backup']['path']))['schema'], 31)
        self.assertEqual(self.started_runtimes, [self.previous])
        self.assert_history_preserved()

    def test_verified_recovery_keeps_history(self):
        upgrade_state(self.state)
        self.original_board = native_path(self.state / 'board.sqlite3').read_bytes()
        self.before = upgrade.idle_snapshot(self.state)
        target = self.runtime_root / ('b' * 32)
        write_runtime_entries(target, legacy=True)
        journal = {'phase': 'verified', 'contractChanged': True,
                   'previous': str(self.previous), 'target': str(target),
                   'before': self.before, 'expected': self.before,
                   'backup': {'path': str(self.state / 'backups/current')}}
        upgrade.write_journal(self.state / 'upgrade.json', journal)
        health = {'runtimeContentId': target.name, 'runtimeStable': True, 'schemaVersion': SCHEMA_VERSION}
        with mock.patch.object(upgrade.runtime, 'is_ready', return_value=True), \
             mock.patch.object(upgrade, 'probe', side_effect=lambda _state, runtime: health if runtime == target else None), \
             mock.patch.object(upgrade, 'write_active_runtime'), \
             mock.patch.object(upgrade, 'retain_runtimes', return_value={'complete': True}), \
             mock.patch.object(upgrade, 'start', side_effect=AssertionError('unexpected restart')):
            result = upgrade.recover(self.state, self.runtime_root)
        self.assertTrue(result['upgraded'], result)
        self.assertTrue(result['recoveredJournal'])
        self.assertFalse(native_path(self.state / 'upgrade.json').exists())
        self.assert_history_preserved()


    def test_failed_new_runtime_returns_to_previous_runtime_with_history(self):
        target = self.runtime_root / ("b" * 32)
        result = self.cutover(self.previous, target, fail_target=True)
        self.assertFalse(result["upgraded"], result)
        self.assertEqual(result["error"]["details"]["reason"]["code"], "INJECTED_START")
        self.assertEqual(result["error"]["message"], "Installation failed; the previous runtime and backup were restored")
        self.assertEqual(result["rollback"]["runtimeContentId"], self.previous.name)
        self.assertEqual(self.started_runtimes, [target, self.previous])
        self.assert_history_preserved()

    def test_failed_schema_migration_restores_base_board_and_archive(self):
        target = self.runtime_root / ("b" * 32)
        result = self.cutover(self.previous, target, fail_migration=True)
        self.assertFalse(result["upgraded"], result)
        self.assertEqual(result["error"]["details"]["reason"]["code"], "INJECTED_MIGRATION")
        self.assertEqual(result["rollback"]["runtimeContentId"], self.previous.name)
        self.assertEqual(self.started_runtimes, [self.previous])
        self.assertEqual(backup.verify(Path(result['backup']['path']))['schema'], UPGRADE_FLOOR_SCHEMA)
        self.assert_history_preserved()


    def test_retention_defect_after_verification_does_not_restore_over_new_work(self):
        target = self.runtime_root / ('b' * 32)

        def failed_retention(*_args):
            self.assertFalse(native_path(self.state / 'upgrade.json').exists())
            native_path(self.state / 'console-settings.json').write_text('{"theme":"after-verification"}', encoding='utf-8')
            raise TypeError('retention defect')

        with mock.patch.object(upgrade, 'retain_runtimes', side_effect=failed_retention), self.assertRaises(TypeError):
            self.cutover(self.previous, target)
        self.assertEqual(self.started_runtimes, [target])
        self.assertEqual(native_path(self.state / 'console-settings.json').read_text(encoding='utf-8'), '{"theme":"after-verification"}')
        self.assertEqual(json.loads(native_path(self.state / 'upgrade-last.json').read_text(encoding='utf-8'))['phase'], 'verified')

    def test_verified_history_write_failure_leaves_the_recoverable_new_generation(self):
        target = self.runtime_root / ('b' * 32)
        write = upgrade.write_journal

        def refuse_history(path, journal):
            if path == self.state / 'upgrade-last.json' and journal['phase'] == 'verified':
                raise PermissionError('history write denied')
            return write(path, journal)

        with mock.patch.object(upgrade, 'write_journal', side_effect=refuse_history), self.assertRaises(PermissionError):
            self.cutover(self.previous, target)
        self.assertEqual(self.started_runtimes, [target])
        self.assertEqual(json.loads(native_path(self.state / 'upgrade.json').read_text(encoding='utf-8'))['phase'], 'verified')

    def test_failed_backup_returns_to_previous_runtime_with_history(self):
        target = self.runtime_root / ("b" * 32)
        result = self.cutover(self.previous, target, fail_backup=True)
        self.assertFalse(result["upgraded"], result)
        self.assertEqual(result["error"]["details"]["reason"]["code"], "BACKUP_INVALID")
        self.assertEqual(result["error"]["message"], "Installation failed; the previous runtime was restored")
        self.assertNotIn("backup", result)
        self.assertEqual(result["rollback"]["runtimeContentId"], self.previous.name)
        self.assertEqual(self.started_runtimes, [self.previous])
        self.assert_history_preserved()

    def test_interrupted_install_journal_recovers_with_history(self):
        target = self.runtime_root / ("b" * 32)
        result = self.cutover(self.previous, target, interrupt_target=True)
        self.assertFalse(result["upgraded"], result)
        self.assertTrue(result["recoveredJournal"])
        self.assertEqual(result["rollback"]["runtimeContentId"], self.previous.name)
        self.assertFalse(native_path(self.state / "upgrade.json").exists())
        self.assertEqual(self.started_runtimes, [target, self.previous])
        self.assert_history_preserved()

    def test_cutover_checkpoints_leftover_wal_from_overlapped_readonly_close(self):
        # Reproduce SQLite skipping close-time checkpoint when a read-only reader
        # overlaps the last RW close, leaving a non-empty WAL on a stopped board.
        board_path = self.state / "board.sqlite3"
        wal_path = self.state / "board.sqlite3-wal"
        writer = sqlite3.connect(board_path, isolation_level=None)
        writer.execute("PRAGMA journal_mode=WAL")
        reader = sqlite3.connect(board_path.as_uri() + "?mode=ro", uri=True)
        reader.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        writer.execute("INSERT INTO meta(key,value) VALUES('wal-test','1')")
        writer.execute("DELETE FROM meta WHERE key='wal-test'")
        writer.close()
        reader.close()
        self.assertTrue(wal_path.exists() and wal_path.stat().st_size > 0)
        target = self.runtime_root / ("b" * 32)
        result = self.cutover(self.previous, target)
        self.assertTrue(result["upgraded"], result)
        self.assertTrue(result["backup"]["verified"])
        self.assertFalse(wal_path.exists() and wal_path.stat().st_size > 0)
