"""B08/B09: selective reuse over real, fictional SQL relationships."""
from __future__ import annotations
from hey_my_buddy.paths import native_path

import json
import copy
import importlib.util
import shutil
import sqlite3
import threading
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from support import private_state_dir, macro_summaries
from blackboard.tasks.test_console_macro_task_fixture import fixture_module, SOURCE
from hey_my_buddy.blackboard.tasks import macro_tasks, macro_task_summary_cache as memo, micro_task


class HistorySqlProjectionTests(unittest.TestCase):
    def test_projection_modules_reject_missing_or_repeated_sql_fragments_at_import(self):
        source = micro_task.TASK_HISTORY_SQL
        for module, fragment in ((memo, "t.*,"), (macro_tasks, "t.*,"),
                                 (macro_tasks, "FROM tasks t\n")):
            for count, changed in ((0, source.replace(fragment, "")), (2, source + fragment)):
                with self.subTest(module=module.__name__, fragment=fragment, count=count):
                    spec = importlib.util.spec_from_file_location(
                        module.__name__ + "_projection_probe", module.__file__,
                    )
                    probe = importlib.util.module_from_spec(spec)
                    with patch.object(micro_task, "TASK_HISTORY_SQL", changed):
                        with self.assertRaisesRegex(ValueError, f"found {count}"):
                            spec.loader.exec_module(probe)


class MacroTaskSummaryCacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Generate the admitted relationships once, then restore a private DB
        # and fresh Python fixture for every case. Keep fixed artifact bindings
        # to the seed's immutable evidence instead of rewriting signed JSON.
        cls.seed_root = cls.enterClassContext(private_state_dir("macro-task-summary-seed-"))
        with fixture_module.SyntheticBoard(
            cls.seed_root / "state", cls.seed_root / "runtime", SOURCE,
            recipe=fixture_module.Recipe.smoke(), seed=613,
        ) as seed:
            cls.snapshot = sqlite3.connect(":memory:")
            cls.addClassCleanup(cls.snapshot.close)
            with seed.board.store.db.read() as connection:
                connection.backup(cls.snapshot)
            cls.fixture_values = copy.deepcopy({name: getattr(seed, name) for name in (
                "macros", "roots", "completed_attempts", "plain", "operations",
            )})
            cls.clock_value = seed.clock.value
            cls.workspace_values = copy.deepcopy(vars(seed.workspace))

    def restore_seed(self, fixture):
        with closing(sqlite3.connect(fixture.board.store.db.path)) as connection:
            self.snapshot.backup(connection)
        shutil.copytree(native_path(self.seed_root / "state"), native_path(fixture.state), dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("board.sqlite3", "board.sqlite3-wal", "board.sqlite3-shm"))
        for name, value in copy.deepcopy(self.fixture_values).items():
            setattr(fixture, name, value)
        fixture.clock.value = self.clock_value
        vars(fixture.workspace).update(copy.deepcopy(self.workspace_values))
        fixture.workspace.root = fixture.state

    def setUp(self):
        self.root = self.enterContext(private_state_dir("macro-task-summary-cache-"))
        with patch.object(fixture_module.SyntheticBoard, "generate", autospec=True, side_effect=self.restore_seed):
            self.fixture = self.enterContext(fixture_module.SyntheticBoard(
                self.root / "state", self.root / "runtime", SOURCE,
                recipe=fixture_module.Recipe.smoke(), seed=613,
            ))
        self.store = self.fixture.board.store

    def read(self, **params):
        return macro_tasks.macro_task_list(self.store, params)

    def rows(self, **params):
        return {row["macroTaskId"]: row for row in macro_summaries(self.read(**params))}

    def sql(self, statement, params=()):
        with self.store.db.write() as connection:
            connection.execute(statement, params)

    def root_for(self, group):
        with self.store.db.read() as connection:
            return connection.execute("SELECT run_id FROM workflow_runs WHERE macro_task_id=? ORDER BY created_at,rowid LIMIT 1", (group,)).fetchone()[0]

    def assert_recomputed(self, counter, groups):
        self.assertCountEqual([call.args[1] for call in counter.call_args_list], groups)
        counter.reset_mock()

    def test_page_member_matching_and_failure_queries_do_not_grow_with_groups(self):
        for limit in (1, len(self.fixture.macros)):
            with self.subTest(limit=limit):
                self.store._macro_task_summary_cache = memo.SummaryCache()
                statements = []
                with self.store.db.read() as connection:
                    connection.set_trace_callback(statements.append)
                try:
                    page = self.read(limit=limit)
                finally:
                    with self.store.db.read() as connection:
                        connection.set_trace_callback(None)
                self.assertEqual(len(macro_summaries(page)), limit)
                # Count actual SQL, including any separate matching scan of
                # the member relation; patching the loader alone misses that.
                markers = [sql for sql in statements if "FROM history ORDER BY task_id" in sql]
                members = [sql for sql in statements if "AS summary_matching" in sql]
                failures = [sql for sql in statements if "execution_status='failed'" in sql]
                self.assertEqual(len(markers), 1)
                self.assertEqual(len(members), 1)
                self.assertEqual(len(failures), 1)
                self.assertEqual(sum(row["matchingRuns"] for row in macro_summaries(page)),
                                 sum(row["counts"]["roots"]
                                     for row in macro_summaries(page)))
                with self.store.db.read() as connection:
                    for summary in macro_summaries(page):
                        members = macro_tasks._members(connection, summary["macroTaskId"])
                        self.assertEqual(summary["rootRunIds"], [row["task_id"] for row in members
                                         if row["micro_task_run_id"] is not None])

    def test_changed_group_batches_only_its_missing_inputs(self):
        with patch.object(macro_tasks, "_summary_inputs", wraps=macro_tasks._summary_inputs) as derive:
            self.read()
            self.assertEqual(derive.call_count, 1)
            self.assertCountEqual(derive.call_args.args[1], self.fixture.macros)
            derive.reset_mock()
            self.read()
            derive.assert_not_called()
            group = self.fixture.macros[0]
            self.sql("UPDATE macro_tasks SET title=title||' corrected' WHERE macro_task_id=?", (group,))
            self.read()
            self.assertEqual(derive.call_count, 1)
            self.assertEqual(derive.call_args.args[1], [group])

    def test_warm_list_cache_recomputes_pause_and_resume(self):
        group = self.fixture.macros[0]
        self.assertIsNone(self.rows()[group]["paused"])
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            self.sql("INSERT INTO work_pauses(macro_task_id,paused_at) VALUES(?,?)",
                     (group, "2026-11-11T00:00:00Z"))
            self.assertEqual(self.rows()[group]["paused"],
                             {"pausedAt": "2026-11-11T00:00:00Z", "shutdownConfirmed": True})
            self.assert_recomputed(counter, [group])
            self.sql("DELETE FROM work_pauses WHERE macro_task_id=?", (group,))
            self.assertIsNone(self.rows()[group]["paused"])
            self.assert_recomputed(counter, [group])

    def test_warm_list_cache_tracks_router_attempt_stop_proof(self):
        with self.store.db.read() as connection:
            router = connection.execute(
                "SELECT route.run_id,run.macro_task_id,dispatch.task_id,attempt.attempt_id"
                " FROM router_dispatches dispatch"
                " JOIN workflow_routes route ON route.decision_id=dispatch.decision_id"
                " JOIN workflow_runs run ON run.run_id=route.run_id"
                " JOIN attempts attempt ON attempt.task_id=dispatch.task_id"
                " WHERE run.macro_task_id IS NOT NULL AND attempt.execution_state='finished'"
                " AND attempt.shutdown_confirmed=1 LIMIT 1"
            ).fetchone()
        self.assertIsNotNone(router)
        group, attempt = router["macro_task_id"], router["attempt_id"]
        self.sql("INSERT INTO work_pauses(macro_task_id,paused_at) VALUES(?,?)",
                 (group, "2026-11-11T00:00:00Z"))
        self.assertTrue(self.rows()[group]["paused"]["shutdownConfirmed"])
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            self.sql("UPDATE attempts SET shutdown_confirmed=0 WHERE attempt_id=?", (attempt,))
            self.assertFalse(self.rows()[group]["paused"]["shutdownConfirmed"])
            self.assert_recomputed(counter, [group])
            self.sql("UPDATE attempts SET shutdown_confirmed=1 WHERE attempt_id=?", (attempt,))
            self.assertTrue(self.rows()[group]["paused"]["shutdownConfirmed"])
            self.assert_recomputed(counter, [group])

    def test_warm_standalone_list_cache_recomputes_pause(self):
        root = self.root_for(self.fixture.macros[0])
        self.sql("UPDATE workflow_runs SET standalone_project_id=(SELECT project_id FROM macro_tasks"
                 " WHERE macro_task_id=workflow_runs.macro_task_id),macro_task_id=NULL WHERE run_id=?", (root,))
        group = "run:" + root
        self.assertIsNone(self.rows()[group]["paused"])
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            self.sql("INSERT INTO work_pauses(run_id,paused_at) VALUES(?,?)",
                     (root, "2026-11-11T00:00:00Z"))
            self.assertEqual(self.rows()[group]["paused"]["pausedAt"], "2026-11-11T00:00:00Z")
            self.assert_recomputed(counter, [group])

    def test_timeline_derives_summary_members_and_matches_together(self):
        with patch.object(macro_tasks, "_summary_inputs", wraps=macro_tasks._summary_inputs) as derive, \
                patch.object(macro_tasks, "_members", side_effect=AssertionError("repeated history read")):
            result = macro_tasks.macro_task_timeline(self.store, {"macroTaskId": self.fixture.macros[0],
                                                                 "query": "Fictional"})
            self.assertEqual(derive.call_count, 1)
            self.assertEqual(result["macroTask"]["matchingRuns"], result["totals"]["rows"])

    def test_unrelated_raw_sql_commits_reuse_every_summary(self):
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            expected = self.read()
            self.assert_recomputed(counter, self.fixture.macros)
            for statement, params in (
                ("INSERT INTO meta(key,value) VALUES('unrelated-counter','1')", ()),
                ("UPDATE tasks SET revision=revision+1 WHERE task_id=?", (self.fixture.plain[0],)),
                ("UPDATE attempts SET result_json=json_set(result_json,'$.privateSyntheticInjection.padding',?) WHERE attempt_id=?", ("changed fictional private padding", self.fixture.completed_attempts[0])),
            ):
                self.sql(statement, params)
                self.assertEqual(self.read(), expected)
                self.assert_recomputed(counter, [])

    def test_pinned_repository_location_corrections_invalidate_only_its_group(self):
        group = self.fixture.macros[0]
        root = self.root_for(group)
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            self.read()
            self.assert_recomputed(counter, self.fixture.macros)
            for path, label in (("/fictional/input-repository/.git/", "input-repository"),
                                ("/fictional/corrected-repository/.git", "corrected-repository"),
                                ("/fictional/bare-repository", "bare-repository")):
                with self.subTest(path=path):
                    self.sql("UPDATE macro_tasks SET repository_path=? WHERE macro_task_id=?",(path,group))
                    self.sql("UPDATE workflow_artifacts SET repository_path=?"
                             " WHERE run_id=? AND kind='input' AND workspace_facts_role='owner'", (path, root))
                    summary = self.rows()[group]
                    self.assertEqual(summary["project"]["label"], label)
                    self.assert_recomputed(counter, [group])
                    task = self.fixture.board.call("task_get", {"runId": root})["task"]
                    self.assertEqual(task["lineage"]["project"]["label"], label)
                    self.assertEqual(task["lineage"]["project"]["id"], summary["project"]["id"])
            # A run holds only a binding; its project location is the owner fact.
            self.assertEqual(self.rows()[group]["project"]["label"], "bare-repository")
            self.assert_recomputed(counter, [])

    def test_prepared_continuation_keeps_the_macro_project_at_its_original_input(self):
        with self.store.db.read() as connection:
            row = connection.execute(
                "SELECT run_id,macro_task_id,workspace_id,workspace_manifest_sha256"
                " FROM workflow_runs WHERE state='delivered' AND macro_task_id IS NOT NULL"
                " ORDER BY rowid LIMIT 1",
            ).fetchone()
        self.assertIsNotNone(row)
        run_id, group = row["run_id"], row["macro_task_id"]
        original_pair = (row["workspace_id"], row["workspace_manifest_sha256"])
        original = self.rows()[group]["project"]
        original_run_project = self.fixture.call("task_get", {"runId": run_id})["task"]["lineage"]["project"]
        view = self.fixture.call("workflow_get", {"runId": run_id})
        self.store.workflow.continue_run({
            "runId": run_id, "artifactId": view["finalArtifactId"],
            "input": "Continue fictional work",
        }, console_authority={"sessionId": "private-cache-test"})
        self.store.workflow.prepare_continuation_workspace({"runId": run_id})
        with self.store.db.read() as connection:
            current = connection.execute(
                "SELECT workspace_id,workspace_manifest_sha256 FROM workflow_runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
        self.assertNotEqual(tuple(current), original_pair)
        self.assertEqual(self.rows()[group]["project"], original)
        self.assertEqual(self.fixture.call("task_get", {"runId": run_id})["task"]["lineage"]["project"], original_run_project)

    def test_root_and_router_stop_changes_are_selective(self):
        group = self.fixture.macros[0]
        parent = self.root_for(group)
        with self.store.db.read() as connection:
            route = connection.execute("SELECT d.task_id FROM workflow_routes r JOIN decision_requests d USING(decision_id) WHERE r.run_id=?", (parent,)).fetchone()[0]
        # Make the owner a delivered terminal result, so its descendant stops
        # decide review_ready. No event or revision increment accompanies writes.
        self.sql("UPDATE workflow_runs SET state='delivered' WHERE run_id=?", (parent,))
        self.sql("UPDATE tasks SET state='completed' WHERE task_id=?", (parent,))
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            initial = self.rows()[group]
            self.assert_recomputed(counter, self.fixture.macros)
            for task in (parent, route):
                with self.subTest(task=task):
                    self.sql("UPDATE attempts SET shutdown_confirmed=0 WHERE task_id=?", (task,))
                    changed = self.rows()[group]
                    self.assert_recomputed(counter, [group])
                    self.assertLess(changed["counts"]["review"], initial["counts"]["review"])
                    self.sql("UPDATE attempts SET shutdown_confirmed=1 WHERE task_id=?", (task,))
                    self.assertEqual(self.rows()[group], initial)
                    self.assert_recomputed(counter, [group])
            self.sql("UPDATE workflow_runs SET title='fictional-new-title' WHERE run_id=?", (parent,))
            self.assertEqual(self.rows(query="fictional-new-title")[group]["matchingRuns"], 1)
            self.assert_recomputed(counter, [group])
            self.sql("UPDATE workflow_runs SET state='accepted',workspace_id=NULL,workspace_manifest_sha256=NULL WHERE run_id=?", (parent,))
            self.sql("UPDATE tasks SET accepted_at='2026-01-01T00:00:00Z' WHERE task_id=?", (parent,))
            self.assertGreater(self.rows()[group]["counts"]["accepted"], initial["counts"]["accepted"])
            self.assert_recomputed(counter, [group])

    def test_raw_task_state_attempt_selection_execution_and_receipt_presence(self):
        group=self.fixture.macros[1]
        root=self.root_for(group)
        with self.store.db.read() as connection:
            task=connection.execute("SELECT selected_attempt_id FROM tasks WHERE task_id=?",(root,)).fetchone()
            selected=task[0]
            result=connection.execute("SELECT result_json FROM attempts WHERE attempt_id=?",(selected,)).fetchone()[0]
            root_reason=connection.execute("SELECT queue_reason FROM tasks WHERE task_id=?",(root,)).fetchone()[0]
        self.sql("UPDATE workflow_runs SET state='delivered' WHERE run_id=?",(root,))
        self.sql("UPDATE tasks SET state='completed',accepted_at=NULL,active_attempt_id=NULL WHERE task_id=?",(root,))
        initial=self.rows()[group]
        with patch.object(macro_tasks,"_summary",wraps=macro_tasks._summary) as counter:
            self.sql("UPDATE tasks SET state='running' WHERE task_id=?",(root,))
            changed=self.rows()[group]
            self.assertGreater(changed["counts"]["active"],initial["counts"]["active"])
            self.assert_recomputed(counter,[group])
            self.sql("UPDATE tasks SET state='completed' WHERE task_id=?",(root,))
            self.rows(); counter.reset_mock()
            for statement,params,restore,restore_params in (
                ("UPDATE tasks SET active_attempt_id='fictional-dangling-active',queue_reason=NULL WHERE task_id=?",(root,),"UPDATE tasks SET active_attempt_id=NULL,queue_reason=? WHERE task_id=?",(root_reason,root)),
                ("UPDATE tasks SET selected_attempt_id='fictional-dangling-selected' WHERE task_id=?",(root,),"UPDATE tasks SET selected_attempt_id=? WHERE task_id=?",(selected,root)),
                ("UPDATE attempts SET execution_state='uncertain' WHERE attempt_id=?",(selected,),"UPDATE attempts SET execution_state='finished' WHERE attempt_id=?",(selected,)),
                ("UPDATE attempts SET result_json=NULL,result_form=NULL WHERE attempt_id=?",(selected,),"UPDATE attempts SET result_json=?,result_form='current-report-v2' WHERE attempt_id=?",(result,selected)),
            ):
                with self.subTest(statement=statement):
                    self.sql(statement,params)
                    self.assertLess(self.rows()[group]["counts"]["review"],initial["counts"]["review"])
                    self.assert_recomputed(counter,[group])
                    self.sql(restore,restore_params)
                    self.assertEqual(self.rows()[group],initial)
                    self.assert_recomputed(counter,[group])

    def test_request_and_turn_identity_facts_conservatively_invalidate_one_group(self):
        group=self.fixture.macros[0]
        root=self.root_for(group)
        self.read()
        with patch.object(macro_tasks,"_summary",wraps=macro_tasks._summary) as counter:
            self.sql("UPDATE workflow_requests SET state='superseded' WHERE run_id=?",(root,))
            self.read()
            self.assert_recomputed(counter,[group])
            self.sql(
                "UPDATE attempts SET result_json=json_set(result_json,"
                "'$.result.turn.outcome.disposition','attention') WHERE attempt_id=("
                "SELECT attempt_id FROM workflow_turns WHERE run_id=? ORDER BY turn_index DESC LIMIT 1)",
                (root,),
            )
            self.read()
            self.assert_recomputed(counter,[group])

    def test_host_conclusion_execution_status_invalidates_failed_count(self):
        group = self.fixture.macros[0]
        root = self.root_for(group)
        self.sql("UPDATE workflow_runs SET state='concluded',workspace_id=NULL,workspace_manifest_sha256=NULL WHERE run_id=?", (root,))
        self.sql(
            "INSERT INTO workflow_host_conclusions("
            "conclusion_id,run_id,execution_status,note,"
            "actor_role,actor_id,created_at) VALUES(?,?,'failed','reviewed',"
            "'host',NULL,'2026-01-01T00:00:00Z')",
            ('fictional-conclusion', root),
        )
        self.assertEqual(self.rows()[group]['counts']['failed'], 1)
        with patch.object(macro_tasks, '_summary', wraps=macro_tasks._summary) as counter:
            self.sql("UPDATE workflow_host_conclusions SET execution_status='delivered' WHERE run_id=?", (root,))
            self.assertEqual(self.rows()[group]['counts']['failed'], 0)
            self.assert_recomputed(counter, [group])
            self.sql("UPDATE workflow_host_conclusions SET execution_status='failed' WHERE run_id=?", (root,))
            self.assertEqual(self.rows()[group]['counts']['failed'], 1)
            self.assert_recomputed(counter, [group])

    def test_attempt_execution_fact_alone_recomputes_only_its_macro(self):
        """C2: the attempt marker must work even with frozen review_ready."""
        group = self.fixture.macros[1]
        root = self.root_for(group)
        with self.store.db.read() as connection:
            selected = connection.execute(
                "SELECT selected_attempt_id FROM tasks WHERE task_id=?", (root,),
            ).fetchone()[0]
        # Both finished/unconfirmed and uncertain/unconfirmed are unresolved
        # stops. Prime before caching so review_ready cannot be the invalidator.
        self.sql("UPDATE attempts SET shutdown_confirmed=0 WHERE attempt_id=?", (selected,))
        original_dependencies = memo.dependencies
        captures = []

        def capture(connection, members):
            markers, reusable = original_dependencies(connection, members)
            membership = {identifier: [tuple(row[column] for column in (*memo.MEMBER_COLUMNS, "matching"))
                                       for row in rows] for identifier, rows in members.items()}
            captures.append((membership, copy.deepcopy(markers), reusable.copy()))
            return markers, reusable

        def facts():
            with self.store.db.read() as connection:
                tables = [row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
                other = {table: [tuple(row) for row in connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                         for table in tables if table != "attempts"}
                attempts = [dict(row) for row in connection.execute("SELECT * FROM attempts ORDER BY rowid")]
                return other, attempts

        with patch.object(memo, "dependencies", side_effect=capture), \
                patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            initial = self.read()
            self.assert_recomputed(counter, self.fixture.macros)
            self.assertEqual(self.read(), initial)
            self.assert_recomputed(counter, [])
            before_other, before_attempts = facts()
            self.sql("UPDATE attempts SET execution_state='uncertain' WHERE attempt_id=?", (selected,))
            after_other, after_attempts = facts()
            self.assertEqual(after_other, before_other)  # Includes task/run revisions and all JSON/events.
            expected_attempts = copy.deepcopy(before_attempts)
            target = next(row for row in expected_attempts if row["attempt_id"] == selected)
            self.assertEqual(target["execution_state"], "finished")
            self.assertEqual(target["shutdown_confirmed"], 0)
            target["execution_state"] = "uncertain"
            self.assertEqual(after_attempts, expected_attempts)

            changed = self.read()
            self.assertEqual(changed, initial)
            before_members, before_markers, before_reusable = captures[1]
            after_members, after_markers, after_reusable = captures[2]
            self.assertEqual(after_members, before_members)  # Includes review_ready and matching.
            self.assertEqual(after_reusable, before_reusable)
            without_attempts = lambda markers: {identifier: [row for row in rows if row[0] != "attempt"]
                                                for identifier, rows in markers.items()}
            self.assertEqual(without_attempts(after_markers), without_attempts(before_markers))
            self.assert_recomputed(counter, [group])  # C2 behavior assertion; unrelated macros reuse.
            expected_markers = copy.deepcopy(before_markers)
            for index, row in enumerate(expected_markers[group]):
                if row[0] == "attempt" and row[2] == selected:
                    self.assertEqual(row[4], "finished")
                    expected_markers[group][index] = (*row[:4], "uncertain", *row[5:])
                    break
            else:
                self.fail("Selected attempt must have its own dependency marker")
            self.assertEqual(after_markers, expected_markers)
            self.assertEqual(self.read(), initial)
            self.assert_recomputed(counter, [])

    def test_project_id_and_raw_source_event_correction_affect_query_membership(self):
        group = self.fixture.macros[1]
        root = self.root_for(group)
        project = "fictional-corrected-project"
        self.assertEqual(self.read(group="project:" + project)["groups"][0]["total"], 0)
        self.read()
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            self.sql("INSERT INTO projects(project_id,kind,path) VALUES(?,'git','/fictional/corrected-project')",
                     (project,))
            self.sql("UPDATE macro_tasks SET project_id=? WHERE macro_task_id=?", (project, group))
            self.assertEqual(self.rows()[group]["project"]["id"], project)
            self.assert_recomputed(counter, [group])
            self.assertEqual(self.rows(group="project:" + project)[group]["matchingRuns"], 4)
            self.assert_recomputed(counter, [])
            self.sql("UPDATE events SET payload_json=json_set(payload_json,'$.microTask.title','fictional-corrected-title') WHERE task_id=? AND kind='task.submitted'", (root,))
            self.assertNotIn(group, self.rows(query="fictional-corrected-title"))
            self.sql("UPDATE workflow_runs SET title='fictional-corrected-title' WHERE run_id=?", (root,))
            self.assertEqual(self.rows(query="fictional-corrected-title")[group]["matchingRuns"], 1)
            self.assert_recomputed(counter, [group])

    def test_macro_task_metadata_and_goal_raw_corrections(self):
        group = self.fixture.macros[0]
        first = self.root_for(group)
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            self.read()
            counter.reset_mock()
            self.sql("UPDATE macro_tasks SET title='Fictional revised title',created_at='2020-01-01T00:00:00Z' WHERE macro_task_id=?", (group,))
            self.sql("UPDATE macro_tasks SET project_cwd='/fictional/revised' WHERE macro_task_id=?", (group,))
            row = self.rows()[group]
            self.assertEqual(row["title"], "Fictional revised title")
            self.assertEqual(row["project"]["path"], "/fictional/revised")
            self.assertEqual(row["createdAt"], "2020-01-01T00:00:00Z")
            self.assert_recomputed(counter, [group])
            expected = self.read()
            self.assertNotIn("goal", self.rows()[group])
            self.sql("UPDATE macro_task_goals SET body='Fictional corrected goal' WHERE macro_task_id=? AND revision=1", (group,))
            self.assertEqual(self.read(), expected)
            self.assert_recomputed(counter, [])
            self.assertEqual(macro_tasks.macro_task_timeline(self.store, {"macroTaskId": group})["macroTask"]["goal"]["body"],
                             "Fictional corrected goal")

    def test_root_creation_order_preserves_the_independent_macro_project(self):
        group = self.fixture.macros[0]
        first = self.root_for(group)
        with self.store.db.read() as connection:
            second = connection.execute("SELECT run_id FROM workflow_runs WHERE macro_task_id=? AND run_id<>? ORDER BY created_at,rowid LIMIT 1", (group,first)).fetchone()[0]
        self.sql("UPDATE tasks SET spec_json=json_set(spec_json,'$.cwd','/fictional/second-root') WHERE task_id=?", (second,))
        original_project = self.rows()[group]["project"]
        self.sql("UPDATE workflow_runs SET created_at='2000-01-01T00:00:00Z' WHERE run_id=?", (second,))
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            project = self.rows()[group]["project"]
            self.assertEqual(project, original_project)
            self.assert_recomputed(counter, [group])

    def test_goal_revision_changes_detail_without_recomputing_list(self):
        group = self.fixture.macros[0]
        expected = self.read()
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            self.sql("INSERT INTO macro_task_goals(macro_task_id,revision,body,created_at) VALUES(?,?,?,?)",
                     (group, 2, "Fictional revised goal", "2020-02-03T04:05:06Z"))
            self.assertEqual(self.read(), expected)
            self.assert_recomputed(counter, [])
            self.assertEqual(macro_tasks.macro_task_timeline(self.store, {"macroTaskId": group})["macroTask"]["goal"],
                             {"body": "Fictional revised goal", "revision": 2,
                              "createdAt": "2020-02-03T04:05:06Z"})

    def test_unconsumed_event_fields_and_unrelated_meta_changes_keep_reuse(self):
        group = self.fixture.macros[0]
        root = self.root_for(group)
        self.sql("UPDATE events SET payload_json=json_set(payload_json,'$.fixtureNoise','two') WHERE kind='task.submitted' AND task_id=?", (root,))
        expected = self.read()
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            self.sql("UPDATE events SET payload_json=json_set(payload_json,'$.fixtureNoise','new') WHERE kind='task.submitted' AND task_id=?", (root,))
            self.sql("INSERT INTO meta(key,value) VALUES('fictional-unrelated-commit','1')")
            self.assertEqual(self.read(), expected)
            self.assert_recomputed(counter, [])

    def test_list_never_reads_or_copies_large_goal_body(self):
        group = self.fixture.macros[0]
        body = "fictional-large-goal-" * 40000
        self.sql("UPDATE macro_task_goals SET body=? WHERE macro_task_id=? AND revision=1", (body, group))
        statements = []
        with self.store.db.read() as connection:
            connection.set_trace_callback(statements.append)
        try:
            page = self.read()
        finally:
            with self.store.db.read() as connection:
                connection.set_trace_callback(None)
        self.assertFalse(any("macro_task_goals" in statement.lower() for statement in statements))
        self.assertTrue(all("goal" not in row for row in macro_summaries(page)))
        self.assertNotIn("fictional-large-goal-", json.dumps(page))
        cache = memo.for_store(self.store)
        encoded = json.dumps(list(cache.entries.values()))
        self.assertNotIn("fictional-large-goal-", encoded)
        self.assertLess(len(encoded), 100000)
        self.assertEqual(macro_tasks.macro_task_timeline(self.store, {"macroTaskId": group})["macroTask"]["goal"]["body"], body)

    def test_huge_unrelated_event_fields_are_not_copied_into_marker(self):
        group = self.fixture.macros[0]
        root = self.root_for(group)
        padding = "fictional-unconsumed-padding-" * 80000
        self.sql("UPDATE events SET payload_json=json_set(payload_json,'$.fixturePadding',?) WHERE kind='task.submitted' AND task_id=?", (padding, root))
        expected = self.read()
        encoded = json.dumps(list(memo.for_store(self.store).entries.values()))
        self.assertNotIn("fictional-unconsumed-padding", encoded)
        self.assertLess(len(encoded), 100000)
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            self.sql("UPDATE events SET payload_json=json_set(payload_json,'$.fixturePadding',?) WHERE kind='task.submitted' AND task_id=?", (padding.replace("padding-", "padding!"), root))
            self.assertEqual(self.read(), expected)
            self.assert_recomputed(counter, [])

    def test_standalone_title_and_task_invalidate_without_report_dependencies(self):
        root = self.root_for(self.fixture.macros[1])
        self.sql("UPDATE workflow_runs SET standalone_project_id=(SELECT project_id FROM macro_tasks WHERE macro_task_id=workflow_runs.macro_task_id),macro_task_id=NULL,title='Fictional standalone title' WHERE run_id=?", (root,))
        group = "run:" + root
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            self.rows()
            counter.reset_mock()
            self.sql("UPDATE workflow_runs SET title=NULL WHERE run_id=?", (root,))
            self.sql("UPDATE tasks SET spec_json=json_set(spec_json,'$.task',?) WHERE task_id=?",
                     ("Fictional task fallback\nmore", root))
            self.assertEqual(self.rows()[group]["title"], "Fictional task fallback")
            self.assert_recomputed(counter, [group])
            for report in ("  ", "A complete report\nsecond line", "long report " * 1000):
                self.sql(
                    "UPDATE attempts SET result_json=json_set(result_json,'$.result.turn.outcome.summary',?)"
                    " WHERE attempt_id=(SELECT attempt_id FROM workflow_turns WHERE run_id=?"
                    " ORDER BY turn_index DESC LIMIT 1)", (report, root),
                )
                self.assertNotIn("summary", self.rows()[group])
                self.assert_recomputed(counter, [])

    def test_standalone_repository_owner_correction_invalidates_the_cached_label(self):
        root = self.root_for(self.fixture.macros[1])
        self.sql(
            "UPDATE workflow_runs SET standalone_project_id=(SELECT project_id FROM macro_tasks"
            " WHERE macro_task_id=workflow_runs.macro_task_id),macro_task_id=NULL WHERE run_id=?", (root,),
        )
        group = "run:" + root
        self.rows()
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            self.sql("UPDATE workflow_artifacts SET repository_path='/fictional/corrected-standalone/.git'"
                     " WHERE run_id=? AND kind='input' AND workspace_facts_role='owner'", (root,))
            self.assertEqual(self.rows()[group]["project"]["label"], "corrected-standalone")
            self.assert_recomputed(counter, [group])

    def test_standalone_project_reassignment_invalidates_its_summary(self):
        root = self.root_for(self.fixture.macros[1])
        self.sql(
            "UPDATE workflow_runs SET standalone_project_id=(SELECT project_id FROM macro_tasks"
            " WHERE macro_task_id=workflow_runs.macro_task_id),macro_task_id=NULL WHERE run_id=?", (root,),
        )
        group = "run:" + root
        old = "project:" + self.rows()[group]["project"]["id"]
        self.sql("INSERT INTO projects(project_id,kind,path) VALUES('relocated','git','/fictional/relocated')")
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            self.sql("UPDATE workflow_runs SET standalone_project_id='relocated' WHERE run_id=?", (root,))
            self.sql("UPDATE tasks SET spec_json=json_set(spec_json,'$.cwd','/fictional/relocated') WHERE task_id=?",
                     (root,))
            moved = self.read(group="project:relocated")["groups"][0]
            self.assertEqual(moved["total"], 1)
            self.assertEqual(moved["project"], moved["macroTasks"][0]["project"])
            self.assertEqual((moved["project"]["id"], moved["project"]["path"]),
                             ("relocated", "/fictional/relocated"))
            self.assert_recomputed(counter, [group])
            self.assertNotIn(group, self.rows(group=old))

    def test_route_move_only_recomputes_old_and_new_groups(self):
        old, new = self.fixture.macros[:2]
        self.read()
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            self.sql("UPDATE workflow_routes SET run_id=?", (self.root_for(new),))
            self.read()
            self.assert_recomputed(counter, [old,new])

    def test_filters_query_matches_page_order_addition_and_removal(self):
        group = self.fixture.macros[0]
        root = self.root_for(group)
        project_group = "project:" + self.rows()[group]["project"]["id"]
        first = self.read(group=project_group, limit=1)
        self.assertEqual(first["totals"]["all"], 3)
        second = self.read(group=project_group, limit=1,before=first["groups"][0]["nextCursor"])
        self.assertNotEqual(macro_summaries(first)[0]["macroTaskId"], macro_summaries(second)[0]["macroTaskId"])
        self.assertEqual(self.read(query="needle-fictional")["totals"]["all"],0)
        self.sql("UPDATE tasks SET spec_json=json_set(spec_json,'$.task','needle-fictional') WHERE task_id=?", (root,))
        self.assertEqual(macro_summaries(self.read(query="needle-fictional"))[0]["matchingRuns"],1)
        self.sql("UPDATE tasks SET spec_json=json_set(spec_json,'$.task','other-fictional') WHERE task_id=?", (root,))
        self.assertEqual(self.read(query="needle-fictional")["totals"]["all"],0)
        self.sql("UPDATE macro_tasks SET activity_seq=999999 WHERE macro_task_id=?", (group,))
        self.assertEqual(macro_summaries(self.read(limit=1))[0]["macroTaskId"],group)
        self.assertTrue(self.read(group=project_group, limit=1,before=first["groups"][0]["nextCursor"])["changed"])
        self.sql("UPDATE workflow_runs SET standalone_project_id=(SELECT project_id FROM macro_tasks WHERE macro_task_id=workflow_runs.macro_task_id),macro_task_id=NULL WHERE macro_task_id=?", (group,))
        after = self.read()
        self.assertEqual(next(row for row in macro_summaries(after) if row["macroTaskId"]==group)["counts"]["roots"],0)
        self.assertGreater(after["totals"]["all"],3)
        self.assertTrue(self.read(filter="host")["totals"]["host"])
        self.assertTrue(self.read(filter="review")["totals"]["review"])

    def test_totals_count_distinct_groups_for_every_filter_in_one_scope(self):
        group = self.fixture.macros[0]
        summary = self.rows()[group]
        scopes = ({}, {"query": "needle-fictional"},
                  {"group": "project:" + summary["project"]["id"]})
        for scope in scopes:
            with self.subTest(scope=scope):
                totals = self.read(**scope)["totals"]
                for filter_name in ("all", "active", "host", "review"):
                    page = self.read(**scope, filter=filter_name, limit=100)
                    self.assertEqual(page["totals"], totals)
                    self.assertEqual(len(macro_summaries(page)), totals[filter_name])
                    self.assertNotIn("total", page)

    def test_matching_count_changes_in_cached_group_and_metadata_queries(self):
        group = self.fixture.macros[1]
        root = self.root_for(group)
        self.sql("UPDATE tasks SET spec_json=json_set(spec_json,'$.task','fictional-count-needle') WHERE task_id IN (SELECT run_id FROM workflow_runs WHERE macro_task_id=?)", (group,))
        initial = self.rows(query="fictional-count-needle")[group]["matchingRuns"]
        with patch.object(macro_tasks, "_summary", wraps=macro_tasks._summary) as counter:
            self.sql("UPDATE tasks SET spec_json=json_set(spec_json,'$.task','fictional-other') WHERE task_id=?", (root,))
            self.assertEqual(self.rows(query="fictional-count-needle")[group]["matchingRuns"], initial-1)
            self.assert_recomputed(counter,[group])
            self.sql("UPDATE workflow_runs SET buddy_json=json_set(buddy_json,'$.model','fictional-model') WHERE run_id=?", (root,))
            self.assertEqual(self.rows(query="fictional-model")[group]["matchingRuns"],1)
            self.assert_recomputed(counter,[group])
            self.sql("UPDATE workflow_runs SET title='fictional-new-title' WHERE run_id=?", (root,))
            self.assertEqual(self.rows(query="fictional-new-title")[group]["matchingRuns"],1)
            self.assert_recomputed(counter,[group])

    def test_concurrent_reads_share_one_computation_and_writer_cannot_poison_snapshot(self):
        original = macro_tasks._summary
        started, committed = threading.Event(), threading.Event()
        group = self.fixture.macros[0]
        results = []

        def compute(connection, identifier, *args):
            if identifier == group and not started.is_set():
                started.set()
                self.assertTrue(committed.wait(10))
            return original(connection,identifier,*args)

        def write():
            self.assertTrue(started.wait(10))
            self.sql("UPDATE macro_tasks SET title='Fictional concurrent title' WHERE macro_task_id=?", (group,))
            committed.set()

        with patch.object(macro_tasks,"_summary",side_effect=compute) as counter:
            with ThreadPoolExecutor(max_workers=3) as executor:
                writer=executor.submit(write)
                reader=executor.submit(self.rows)
                results.append(reader.result(timeout=15))
                writer.result(timeout=15)
            self.assertEqual(results[0][group]["title"],"Fictional macro 000")
            self.assertEqual(self.rows()[group]["title"],"Fictional concurrent title")
            self.assert_recomputed(counter,[*self.fixture.macros,group])
            self.store._macro_task_summary_cache=memo.SummaryCache()
            with ThreadPoolExecutor(max_workers=4) as executor:
                simultaneous=list(executor.map(lambda _:self.read(),range(8)))
            self.assertTrue(all(value==simultaneous[0] for value in simultaneous))
            self.assert_recomputed(counter,self.fixture.macros)

    def test_board_filter_cache_isolation_and_mutation_of_returned_values(self):
        initial=self.rows()
        initial[self.fixture.macros[0]]["counts"]["roots"]=-500
        self.assertGreater(self.rows()[self.fixture.macros[0]]["counts"]["roots"],0)
        hit = self.rows()[self.fixture.macros[0]]
        expected = copy.deepcopy(hit)
        hit["counts"]["roots"] = -500
        hit["rootRunIds"].append("fictional-poisoned-run")
        self.assertEqual(self.rows()[self.fixture.macros[0]], expected)
        with patch.object(macro_tasks,"_summary",wraps=macro_tasks._summary) as counter:
            self.read(query="macro-000")
            self.assert_recomputed(counter,[self.fixture.macros[0]])
            self.read()
            self.assert_recomputed(counter,[])
            with fixture_module.SyntheticBoard(self.root/"second-state",self.root/"second-runtime",SOURCE,recipe=fixture_module.Recipe.smoke(),seed=613) as other:
                self.assertEqual(other.macros,self.fixture.macros)
                counter.reset_mock()  # Generation independently reads its newly created empty macros.
                macro_tasks.macro_task_list(other.board.store,{})
                self.assert_recomputed(counter,other.macros)
                self.assertIsNot(memo.for_store(other.board.store),memo.for_store(self.store))

    def test_entries_bytes_and_time_boundaries(self):
        now=[0]
        self.store._macro_task_summary_cache=memo.SummaryCache(max_entries=2,max_bytes=100000,clock=lambda:now[0])
        cache=memo.for_store(self.store)
        self.read()
        self.assertLessEqual(len(cache.entries),2)
        self.assertLessEqual(cache.bytes,cache.max_bytes)
        # One group's query remains cached until the conservative expiry.
        self.read(query="macro-000")
        with patch.object(macro_tasks,"_summary",wraps=macro_tasks._summary) as counter:
            self.read(query="macro-000")
            self.assert_recomputed(counter,[])
            now[0]=memo.MAX_AGE_SECONDS
            self.read(query="macro-000")
            self.assert_recomputed(counter,[self.fixture.macros[0]])
        cache=memo.SummaryCache(max_bytes=10)
        self.store._macro_task_summary_cache=cache
        self.read()
        self.assertEqual(len(cache.entries),0)
        self.assertEqual(cache.bytes,0)

    def test_restored_cases_isolate_database_clock_cache_and_python_fixture(self):
        """E: restoring a case must discard every mutable fixture layer."""
        expected_fixture_values = copy.deepcopy(self.fixture_values)
        expected_clock_value = self.clock_value
        expected_workspace_values = copy.deepcopy(self.workspace_values)
        expected_database = list(self.snapshot.iterdump())
        initial = self.read()
        self.sql("INSERT INTO meta(key,value) VALUES('fictional-case-only','changed')")
        self.fixture.clock.advance(600)
        self.fixture.macros.append("fictional-case-only")
        self.fixture.operations = -500
        self.fixture.workspace.dirty = True
        self.fixture.workspace.manifests.clear()
        self.fixture.initial_facts["counts"]["tasks"] = -500
        memo.for_store(self.store).clock = lambda: -500
        self.assertEqual(self.fixture_values, expected_fixture_values,
                         "E1: mutating a case must not contaminate the class seed")
        self.assertEqual(self.clock_value, expected_clock_value)
        self.assertEqual(self.workspace_values, expected_workspace_values)
        self.assertEqual(list(self.snapshot.iterdump()), expected_database)

        with patch.object(fixture_module.SyntheticBoard, "generate", autospec=True, side_effect=self.restore_seed):
            with fixture_module.SyntheticBoard(
                self.root / "restored-state", self.root / "restored-runtime", SOURCE,
                recipe=fixture_module.Recipe.smoke(), seed=613,
            ) as restored:
                self.assertNotEqual(restored.board.store.db.path, self.store.db.path)
                with restored.board.store.db.read() as connection:
                    self.assertEqual(list(connection.iterdump()), expected_database)
                for name, value in expected_fixture_values.items():
                    self.assertEqual(getattr(restored, name), value)
                self.assertEqual(restored.clock.value, expected_clock_value)
                self.assertIsNot(restored.clock, self.fixture.clock)
                expected_workspace = copy.deepcopy(expected_workspace_values)
                expected_workspace["root"] = restored.state
                self.assertEqual(vars(restored.workspace), expected_workspace)
                self.assertGreater(restored.initial_facts["counts"]["tasks"], 0)
                self.assertEqual(memo.for_store(restored.board.store).entries, {})
                self.assertEqual(restored.board.console.read_cache._entries, {})
                self.assertEqual(restored.launch_guard.call_count, 0)
                self.assertEqual(macro_tasks.macro_task_list(restored.board.store, {}), initial)

    def test_marker_never_copies_large_result_or_outcome_documents(self):
        root=self.root_for(self.fixture.macros[1])
        self.sql("UPDATE workflow_runs SET standalone_project_id=(SELECT project_id FROM macro_tasks WHERE macro_task_id=workflow_runs.macro_task_id),macro_task_id=NULL WHERE run_id=?",(root,))
        self.read()
        with patch.object(macro_tasks,"_summary",wraps=macro_tasks._summary) as counter:
            self.sql(
                "UPDATE attempts SET result_json=json_set(result_json,"
                "'$.result.turn.outcome.privatePadding',?) WHERE attempt_id=("
                "SELECT attempt_id FROM workflow_turns WHERE run_id=? AND state='returned'"
                " ORDER BY turn_index DESC LIMIT 1)",
                ("fictional-padding-"*120000,root),
            )
            self.read()
            self.assert_recomputed(counter,[])
        cache=memo.for_store(self.store)
        encoded=json.dumps(list(cache.entries.values()))
        self.assertNotIn("privateSyntheticInjection",encoded)
        self.assertNotIn("fictional-padding-",encoded)
        self.assertLess(len(encoded),100000)
        # Reports do not enter either the index value or its cache marker.
        self.sql(
            "UPDATE attempts SET result_json=json_set(result_json,'$.result.turn.outcome.summary',?)"
            " WHERE attempt_id=(SELECT attempt_id FROM workflow_turns WHERE run_id=?"
            " AND state='returned' ORDER BY turn_index DESC LIMIT 1)",
            (" "*5000+"fictional-visible",root),
        )
        with patch.object(macro_tasks,"_summary",wraps=macro_tasks._summary) as counter:
            self.assertNotIn("summary", self.rows()["run:"+root])
            self.assert_recomputed(counter,[])


class SummaryCacheReturnTests(unittest.TestCase):
    def test_cache_hits_own_nested_list_and_dict_values(self):
        """C1: mutate the actual hit return, beyond the cold-write copy."""
        cache = memo.SummaryCache()
        expected = {"counts": {"roots": 3}, "hosts": [{"id": "fictional-host"}]}
        # A compute spy proves both later calls really take the hit path.
        compute = Mock(return_value=copy.deepcopy(expected))
        self.assertEqual(cache.get("group", ("fixed",), compute), expected)
        hit = cache.get("group", ("fixed",), compute)
        hit["counts"]["roots"] = -500
        hit["hosts"][0]["id"] = "fictional-poisoned-host"
        hit["hosts"].append({"id": "fictional-added-host"})
        self.assertEqual(cache.get("group", ("fixed",), compute), expected,
                         "C1: mutating a cache-hit return must not poison the next hit")
        compute.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
