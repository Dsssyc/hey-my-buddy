"""Conditional console reads over real HTTP: 304 and gzip.

R01–R03 of docs/acceptance/console-reads-and-checkouts/console-reads-and-checkouts.md: an unchanged board
answers 304 with an empty body and without re-running the projection, the
serialization or the macro-task summary; every injected change source returns
new content; authentication always precedes the 304 decision; the periodic
snapshot carries no full task rows; gzip and identity negotiate correctly.
Removing the cache or the compression must fail these tests.
"""
from __future__ import annotations

import gzip
import json
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

from support import FIXTURE_NODE_ID, catalog_buddy_id
from console.test_console import Browser, ConsoleTestCase
from blackboard.catalog.test_catalog_trust import reading
from blackboard.tasks.test_workflow import WorkflowTestCase



class ConsoleReadCacheTests(ConsoleTestCase, WorkflowTestCase):
    """The default login-free console: one local session, marker-checked reads."""

    require_login = False

    def setUp(self) -> None:
        super().setUp()
        self.catalog_fixture()

    def count_projection(self, board):
        projection = mock.Mock(wraps=board.console._compose_snapshot)
        board.console._compose_snapshot = projection
        return projection

    def open(self, board, **kwargs):
        _stated, browser = self.open_console(board, **kwargs)
        return browser

    def polls(self, browser, path="/api/console", count=3):
        """One fresh read plus ``count`` conditional re-reads; returns (first, replays)."""
        status, headers, body = browser.get(path)
        assert status == 200, body[:300]
        etag = headers["etag"]
        replays = []
        for _ in range(count):
            status, replay_headers, replay_body = browser.get(path, headers={"If-None-Match": etag})
            replays.append((status, replay_headers, replay_body))
        return (status, headers, body), replays

    # -- R01: unchanged means 304 with no recompute --------------------------
    def test_unchanged_polls_answer_304_without_reprojection(self):
        board = self.board()
        projection = self.count_projection(board)
        browser = self.open(board)
        first, replays = self.polls(browser)
        for status, headers, body in replays:
            self.assertEqual(status, 304)
            self.assertEqual(body, b"")
            self.assertNotIn("content-length", headers)
            self.assertEqual(headers["etag"], first[1]["etag"])
            self.assertEqual(headers["cache-control"], "private, max-age=0, must-revalidate")
            self.assertEqual(headers["vary"], "Accept-Encoding")
        self.assertEqual(projection.call_count, 1)

    def test_every_injected_change_source_returns_new_content(self):
        board = self.board()
        projection = self.count_projection(board)
        browser = self.open(board)
        _first, replays = self.polls(browser, count=1)
        etag = replays[0][1]["etag"]

        def changed(tag):
            status, headers, body = browser.get("/api/console", headers={"If-None-Match": etag})
            self.assertEqual(status, 200, f"{tag}: {body[:200]}")
            self.assertNotEqual(headers["etag"], etag, tag)
            return headers["etag"]

        def recomputed(tag):
            """A change the projection read but whose content stayed identical.

            The marker still invalidates and the projection runs again; because
            the validator is content-addressed, byte-identical output answers
            304. That is the honest answer: nothing to resend.
            """
            before = projection.call_count
            status, _headers, body = browser.get("/api/console", headers={"If-None-Match": etag})
            after = projection.call_count
            self.assertEqual(status, 304, f"{tag}: {body[:200]}")
            self.assertEqual(after, before + 1, tag)
            return etag

        # A raw SQL change with no business event and no visible content: the
        # marker must not miss it, so the projection is recomputed. (A plain
        # task submission no longer appears in the slim snapshot at all.)
        with board.store.db.write() as connection:
            connection.execute("INSERT INTO meta(key,value) VALUES('console-read-test','1')"
                               " ON CONFLICT(key) DO UPDATE SET value=excluded.value")
        etag = recomputed("raw SQL")
        # A raw SQL change that reaches the visible Router setting.
        with board.store.db.write() as connection:
            connection.execute("UPDATE router_settings SET retry_interval_seconds=601 WHERE id=1")
        etag = changed("Router setting")
        # A harness health observation revision.
        with board.store.db.write() as connection:
            connection.execute("UPDATE harness_health SET revision=revision+1, record_json=? WHERE harness='dsh'", (json.dumps({"reason": None}),))
        etag = changed("harness health")
        # Console asset availability is part of the marker.
        (board.console.assets_dir).mkdir(parents=True, exist_ok=True)
        (board.console.assets_dir / "index.html").write_text("<!doctype html><div id=root></div>", encoding="utf-8", newline="\n")
        changed("assets")
        self.assertGreater(projection.call_count, 1)

    def test_authentication_precedes_the_304_decision(self):
        # In login-free mode every loopback request is the local session by
        # design; the 304-never-before-authentication boundary is exercised in
        # login mode by ConsoleReadSessionIsolationTests below.
        board = self.board()
        browser = self.open(board)
        first, _replays = self.polls(browser, count=1)
        status, _headers, body = browser.get("/api/console", headers={"If-None-Match": first[1]["etag"]})
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")

    # -- R02: slim snapshot ----------------------------------------------------
    def test_periodic_snapshot_is_slim(self):
        board = self.board()
        browser = self.open(board)
        first, replays = self.polls(browser, count=2)
        snapshot = json.loads(first[2])
        self.assertNotIn("runs", snapshot["tasks"])
        self.assertEqual(snapshot["tasks"], {"pendingCount": 0})
        for _status, _headers, body in replays:
            self.assertEqual(body, b"")

    def test_buddy_remove_over_http_invalidates_the_cached_snapshot(self):
        board = self.board()
        board.evaluation.record_catalog(reading(efforts=('high', 'max')))
        board.evaluation.record_catalog(reading(efforts=('high',)))
        active, retired = catalog_buddy_id('dsh:fixture:alpha:high'), catalog_buddy_id('dsh:fixture:alpha:max')
        with board.store.db.write() as db:
            db.execute('INSERT INTO router_buddies(position,buddy_id) VALUES(0,?)', (retired,))
        browser = self.open(board)
        configured = browser.bootstrap()
        csrf = configured['csrfToken']
        self.assertEqual(next(buddy['removal'] for buddy in configured['buddies'] if buddy['buddyId'] == retired),
                         {'allowed': False, 'reason': {'code': 'buddy-removal.in-router-list', 'params': {}}})

        for buddy, error_code, reason_code in (
            (active, 'BUDDY_NOT_REMOVABLE', 'buddy-removal.not-retired'),
            (retired, 'BUDDY_IN_USE', 'buddy-removal.in-router-list'),
        ):
            with self.subTest(buddy=buddy):
                status, _headers, body = browser.command(
                    'buddy_remove', {'commandId': 'remove', 'buddyIds': [buddy]}, csrf=csrf)
                self.assertEqual(status, 409, body)
                error = json.loads(body)['error']
                self.assertEqual(error['code'], error_code)
                self.assertEqual(error['details'], {'buddyId': buddy, 'reason': {'code': reason_code, 'params': {}}})

        with board.store.db.write() as db:
            db.execute('DELETE FROM router_buddies WHERE buddy_id=?', (retired,))
        first, replays = self.polls(browser, count=1)
        self.assertEqual(replays[0][0], 304)
        previous = json.loads(first[2])
        self.assertEqual([buddy['buddyId'] for buddy in previous['buddies']], [active])
        self.assertEqual(previous['unavailableBuddyCount'], 1)
        status, _headers, body = browser.command('buddy_list', {'includeUnavailable': True}, csrf=csrf)
        self.assertEqual(status, 200, body)
        buddies = {buddy['buddyId']: buddy for buddy in json.loads(body)['result']['buddies']}
        self.assertEqual(buddies[retired]['removal'], {'allowed': True})

        status, _headers, body = browser.command(
            'buddy_remove', {'commandId': 'remove', 'buddyIds': [retired]}, csrf=csrf)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)['result'], {
            'removedBuddyIds': [retired], 'removedModelServices': [], 'duplicate': False,
        })
        status, headers, body = browser.get('/api/console', headers={'If-None-Match': first[1]['etag']})
        self.assertEqual(status, 200, body)
        self.assertNotEqual(headers['etag'], first[1]['etag'])
        current = json.loads(body)
        self.assertGreater(current['eventCursor'], previous['eventCursor'])
        self.assertEqual([buddy['buddyId'] for buddy in current['buddies']], [active])
        self.assertEqual(current['unavailableBuddyCount'], 0)

    def test_maintenance_and_kind_evidence_reads_are_current_and_linkable(self):
        board = self.board()
        board.call("model_catalog_refresh", {})
        run = self.submit(board, request_id="maintenance-evidence", task="Repair parser",
                          cwd=str(self.workdir("maintenance-evidence")))
        self.finish_turn(board, self.claim(board, run_id=run["runId"]))
        self.accept_run(board, board.call("workflow_get", {"runId": run["runId"]}))
        task_id = board.submit_execution(
            requestId="maintenance-read-task", task="Synthetic maintenance", adapter="command",
            argv=["true"], cwd=str(self.workdir("maintenance-read-task")), expectedSeconds=1800)["task"]["runId"]
        with board.store.db.write() as db:
            now = board.store.now()
            db.execute("INSERT INTO maintenance_runs VALUES('maintenance-read','manual',?,?,'completed',NULL,NULL,?,?)",
                       (catalog_buddy_id("dsh:deepseek-official:deepseek-flash:off"), task_id, now, now))
            db.execute("UPDATE execution_nodes SET alias='mac-main',updated_at=? WHERE is_local=1", (now,))
            db.execute("INSERT INTO domain_nodes VALUES('software','Software','Software tasks',NULL,NULL,'maintenance-read')")
            from hey_my_buddy.blackboard.evaluation.models import current_model
            model_id = current_model(db, 'dsh', 'deepseek-official', 'deepseek-flash')
            db.execute("INSERT INTO kind_summaries VALUES('dsh',?,'off','Careful parser repairs','maintenance-read')", (model_id,))
            db.execute("INSERT INTO kind_summary_evidence VALUES('dsh',?,'off',?,1)", (model_id, run["runId"]))
            db.execute("UPDATE kind_statistics SET samples=2,successes=1,first_passes=1,"
                       "rework_rounds=0,failures=1 WHERE harness='dsh' AND model_id=? AND effort='off'", (model_id,))
            db.execute("INSERT INTO kind_cell_statistics(harness,model_id,effort,domain_node_id,task_type,samples,"
                       "successes,first_passes,rework_rounds,failures)"
                       " VALUES('dsh',?,'off','software','debug',1,1,1,0,0)", (model_id,))
        browser = self.open(board)
        snapshot = browser.bootstrap()
        self.assertEqual(snapshot["maintenance"]["pendingCount"], 1)
        maintenance = snapshot["maintenance"]["runs"][0]
        self.assertEqual((maintenance["triggerType"], maintenance["state"]), ("manual", "completed"))
        self.assertIsNone(maintenance["reason"])
        self.assertEqual(maintenance["buddy"], {"nodeId": FIXTURE_NODE_ID, "nodeAlias": "mac-main",
                                               "harness": "dsh", "provider": "deepseek-official",
                                               "model": "deepseek-flash", "effort": "off"})
        self.assertEqual(maintenance["usage"], {"attempts": []})
        self.assertEqual(snapshot["domainNodes"], [{
            "nodeId": "software", "name": "Software", "definition": "Software tasks",
            "parentId": None, "mergedIntoId": None, "directCount": 0,
        }])
        evaluation = next(item for item in snapshot["kindEvaluations"]
                          if (item["harness"], item["modelId"], item["effort"])
                          == ("dsh", model_id, "off"))
        self.assertEqual(evaluation["summary"], {"text": "Careful parser repairs"})
        self.assertEqual(evaluation["statistics"]["overall"]["samples"], 2)
        self.assertEqual(evaluation["statistics"]["byDomainTaskType"]["software"]["debug"]["samples"], 1)
        with board.store.db.write() as db:
            db.execute("INSERT INTO micro_task_classifications VALUES(?,'software','debug','maintenance-read')",
                       (run["runId"],))
        self.assertEqual(browser.bootstrap()["domainNodes"][0]["directCount"], 1)
        self.assertEqual(browser.bootstrap()["maintenance"]["pendingCount"], 0)
        with board.store.db.write() as db:
            db.execute("INSERT INTO domain_nodes VALUES('other','Other','Another domain',NULL,NULL,'maintenance-read')")
            db.execute("UPDATE domain_nodes SET merged_into_id='other' WHERE node_id='software'")
        domains = {node["nodeId"]: node for node in browser.bootstrap()["domainNodes"]}
        self.assertEqual((domains["software"]["directCount"], domains["other"]["directCount"]), (1, 0))
        with board.store.db.write() as db:
            db.execute("UPDATE maintenance_runs SET state='failed',reason_code='maintenance-answer-invalid',reason_params_json=?"
                       " WHERE maintenance_run_id='maintenance-read'",
                       (json.dumps({"errors": ["citation-outside-batch"]}),))
        failed = browser.bootstrap()["maintenance"]["runs"][0]
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["reason"], {"code": "maintenance-answer-invalid", "params": {"errors": ["citation-outside-batch"]}})

    def test_pending_count_counts_distinct_roots_awaiting_their_host(self):
        board = self.board()
        self.register(board)
        # Root parked on its Host.
        root = self.submit(board, request_id="pending-root", cwd=str(self.workdir("pending-root")))
        first = self.claim(board, claim_request_id="pending-c1")
        self.finish_turn(board, first, outcome={
            "disposition": "attention", "summary": "Need the Host", "remaining": [], "decisions": [], "artifacts": [],
            "request": {"summary": "Review the approach", "attempted": "Proposed a schema",
                        "neededWork": "Decide the schema", "expectedArtifacts": [], "acceptance": "Record the decision"},
        })
        # A second root still queued does not count.
        self.submit(board, request_id="pending-running", cwd=str(self.workdir("pending-running")))
        _, _headers, body = self.open(board).get("/api/console")
        self.assertEqual(json.loads(body)["tasks"], {"pendingCount": 1})
        view = board.call("workflow_get", {"runId": root["runId"]})
        self.assertTrue(view["awaitingHost"])
        self.assertEqual(view["activeRequest"]["neededWork"], ["Decide the schema"])
        for field in ("kind", "childTaskId"):
            self.assertNotIn(field, view["activeRequest"])

    # -- R03: negotiation ------------------------------------------------------
    def test_gzip_identity_and_304_representations(self):
        board = self.board()
        browser = self.open(board)
        status, identity_headers, identity_body = browser.get("/api/console")
        self.assertEqual(status, 200)
        self.assertNotIn("content-encoding", identity_headers)
        self.assertEqual(int(identity_headers["content-length"]), len(identity_body))
        status, gzip_headers, gzip_body = browser.get("/api/console", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(status, 200)
        self.assertEqual(gzip_headers["content-encoding"], "gzip")
        self.assertEqual(int(gzip_headers["content-length"]), len(gzip_body))
        self.assertLess(len(gzip_body), len(identity_body))
        self.assertEqual(gzip.decompress(gzip_body), identity_body)
        self.assertEqual(gzip_headers["vary"], "Accept-Encoding")
        # q=0 withdraws gzip; an explicit identity-only list never gets gzip.
        status, headers, body = browser.get("/api/console", headers={"Accept-Encoding": "gzip;q=0"})
        self.assertEqual(status, 200)
        self.assertNotIn("content-encoding", headers)
        self.assertEqual(body, identity_body)
        # Identity stays acceptable by default even when only other codings are
        # named; withdrawing it explicitly while gzip is unavailable is a 406.
        status, headers, body = browser.get("/api/console", headers={"Accept-Encoding": "br"})
        self.assertEqual(status, 200, body[:200])
        self.assertNotIn("content-encoding", headers)
        self.assertEqual(body, identity_body)
        status, _headers, body = browser.get("/api/console", headers={"Accept-Encoding": "br, identity;q=0"})
        self.assertEqual(status, 406, body[:200])
        # The identity validator answers 304 only for the identity
        # representation: with gzip negotiated the conditional is compared
        # against the gzip representation's own validator, so a borrowed
        # validator returns the negotiated body, not 304.
        status, headers, body = browser.get(
            "/api/console", headers={"If-None-Match": identity_headers["etag"], "Accept-Encoding": "gzip"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-encoding"], "gzip")
        self.assertEqual(gzip.decompress(body), identity_body)
        status, _headers, body = browser.get(
            "/api/console", headers={"If-None-Match": gzip_headers["etag"], "Accept-Encoding": "gzip"}
        )
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")

    def test_each_content_coding_has_its_own_strong_validator(self):
        """RFC 9110 §8.8.3: strong entity-tags differ per content coding.

        Sharing one strong validator between identity and gzip would let a
        client treat a gzip body as byte-identical to identity (and would
        mis-borrow validators across codings in conditional requests). The
        previous implementation shared them; this is the corrected contract.
        """
        board = self.board()
        browser = self.open(board)
        _status, identity_headers, _body = browser.get("/api/console", headers={"Accept-Encoding": "identity"})
        _status, gzip_headers, _gzipped = browser.get("/api/console", headers={"Accept-Encoding": "gzip"})
        for etag in (identity_headers["etag"], gzip_headers["etag"]):
            self.assertTrue(etag.startswith('"'), etag)
            self.assertNotIn("W/", etag)
        self.assertNotEqual(identity_headers["etag"], gzip_headers["etag"])
        # Weak comparison still matches the representation's own validator.
        status, _headers, body = browser.get(
            "/api/console",
            headers={"If-None-Match": "W/" + gzip_headers["etag"], "Accept-Encoding": "gzip"},
        )
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
    def test_nested_discovery_timestamps_do_not_break_snapshot_or_conditional_reads(self):
        board = self.board()
        foreign = {"expiresAt": "tomorrow", "coolingUntil": 123, "skipUntil": {},
                   "retryAt": [], "scanAfter": "2026-10-07T12:00:01Z"}
        with board.store.db.write() as writer:
            writer.execute("UPDATE harness_health SET record_json=json_set(record_json,'$.discovery',json(?)) "
                           "WHERE harness='dsh'", (json.dumps(foreign),))
        projection = self.count_projection(board)
        browser = self.open(board)
        status, headers, body = browser.get("/api/console")
        self.assertEqual(status, 200, body)
        health = next(item for item in json.loads(body)["harnesses"] if item["harness"] == "dsh")
        self.assertEqual(health["discovery"], foreign)
        before = projection.call_count
        status, _, body = browser.get("/api/console", headers={"If-None-Match": headers["etag"]})
        self.assertEqual(status, 304, body)
        self.assertEqual(body, b"")
        self.assertEqual(projection.call_count, before)

    def test_relay_state_changes_expire_the_read_without_a_board_write(self):
        board = self.board()
        browser = self.open(board)
        now = [time.time()]
        board.console._clock = lambda: now[0]
        board.console.read_cache._clock = lambda: now[0]
        bridge = {"bridgeId": "00000000-0000-4000-8000-0000000000bb", "configured": True,
                  "state": "online", "relayId": "network-relay", "peers": []}
        board.service.network = mock.Mock(network_status=lambda: {"boardId": "network-board", "bridges": [bridge]})
        status, headers, body = browser.get("/api/console")
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["bridges"][0]["state"], "online")
        bridge["state"] = "offline"
        now[0] += 11
        status, _, body = browser.get("/api/console", headers={"If-None-Match": headers["etag"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["bridges"][0]["state"], "offline")

    def test_idle_polling_keeps_borrowing_the_health_scan(self):
        """A cache hit must not starve the 180-second harness scan (R01).

        The borrowed scan used to fire only while generating the projection, so
        an unchanged board that kept answering from the cache could delay the
        scan up to the conservative one-hour cache lifetime. Crossing
        ``scanAfter`` re-enters the projection (and kicks the scan) while an
        ordinary short-window hit still does not recompute anything.
        """
        board = self.board()
        projection = self.count_projection(board)
        browser = self.open(board)
        now = [time.time()]
        board.console._clock = lambda: now[0]
        board.console.read_cache._clock = lambda: now[0]

        def stamp(delta):
            return datetime.fromtimestamp(now[0] + delta, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        health = [{"harness": "codex", "status": "ready", "providers": [],
                   "scanAfter": stamp(180), "expiresAt": stamp(3600)}]
        board.service.automatic_discovery = True
        with mock.patch.object(board.service.harnesses, "all", return_value=health), \
                mock.patch.object(board.service.harnesses, "kick") as kick:
            status, headers, _body = browser.get("/api/console")
            self.assertEqual(status, 200)
            self.assertEqual(kick.call_count, 1)
            projections = projection.call_count
            # An ordinary unchanged poll inside the scan window: no kick, no
            # reprojection, still no evidence walk.
            now[0] += 3
            status, _headers, body = browser.get("/api/console", headers={"If-None-Match": headers["etag"]})
            self.assertEqual(status, 304)
            self.assertEqual(body, b"")
            self.assertEqual(kick.call_count, 1)
            self.assertEqual(projection.call_count, projections)
            # The scan window elapses with no database change: the next poll
            # re-enters the projection and borrows the scan again.
            now[0] += 181
            browser.get("/api/console", headers={"If-None-Match": headers["etag"]})
            self.assertGreater(kick.call_count, 1)
            self.assertEqual(
                projection.call_count, projections + 1
            )

    def test_idle_polling_kicks_again_while_health_records_are_unknown(self):
        """The cold case: records without scanAfter still re-borrow the scan.

        A first-time unknown health record carries no ``scanAfter`` boundary,
        so while discovery is automatic the projection caps its own deadline at
        the scan interval; an idle console re-kicks at that cadence instead of
        waiting out the conservative maximum lifetime.
        """
        board = self.board()
        browser = self.open(board)
        now = [time.time()]
        board.console._clock = lambda: now[0]
        board.console.read_cache._clock = lambda: now[0]
        health = [{"harness": "codex", "status": "unknown", "providers": [],
                   "scanAfter": None, "expiresAt": None}]
        board.service.automatic_discovery = True
        with mock.patch.object(board.service.harnesses, "all", return_value=health), \
                mock.patch.object(board.service.harnesses, "kick") as kick:
            status, _headers, _body = browser.get("/api/console")
            self.assertEqual(status, 200)
            self.assertEqual(kick.call_count, 1)
            now[0] += 181
            browser.get("/api/console")
            self.assertGreater(kick.call_count, 1)
        # Without automatic discovery the projection never borrows the scan.
        board.service.automatic_discovery = False
        now[0] += 181
        with mock.patch.object(board.service.harnesses, "kick") as kick:
            browser.get("/api/console")
            self.assertEqual(kick.call_count, 0)

    def test_macro_task_and_timeline_reads_are_conditional(self):
        board = self.board()
        submitted = self.submit(
            board, request_id="cond-1", cwd=str(self.workdir("cond-1")), create_macro={"title": "Conditional", 'goal': "Conditional"}
        )
        browser = self.open(board)
        for path in ("/api/macro-tasks?limit=5",
                     f"/api/macro-tasks/{submitted['macroTaskId']}/timeline",
                     f"/api/macro-tasks/{submitted['macroTaskId']}/goals"):
            with self.subTest(path=path):
                status, headers, body = browser.get(path)
                self.assertEqual(status, 200, body[:300])
                status, replay_headers, replay_body = browser.get(path, headers={"If-None-Match": headers["etag"]})
                self.assertEqual(status, 304, replay_body[:300])
                self.assertEqual(replay_body, b"")
                self.assertEqual(replay_headers["etag"], headers["etag"])
        # A new run changes the board: the conditional reads answer with content.
        self.submit(board, request_id="cond-2", cwd=str(self.workdir("cond-2")))
        for path in ("/api/macro-tasks?limit=5",):
            with self.subTest(path=path):
                status, _headers, _body = browser.get(path, headers={"If-None-Match": "nope"})
                self.assertEqual(status, 200)

    def test_goal_history_http_route_returns_revisions_and_rejects_query(self):
        board = self.board()
        submitted = self.submit(board, request_id="goal-history", create_macro={"title": "Group", "goal": "First"})
        first_goal = board.call("workflow_get", {"macroTaskId": submitted["macroTaskId"]})["goal"]
        board.call("workflow_amend", {"macroTaskId": submitted["macroTaskId"], "goal": "Second"})
        browser = self.open(board)
        path = f"/api/macro-tasks/{submitted['macroTaskId']}/goals"
        status, _headers, body = browser.get(path)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body), {
            "macroTaskId": submitted["macroTaskId"],
            "goals": [
                {"body": "Second", "revision": 2, "createdAt": board.call("workflow_get", {"runId": submitted["runId"]})["goal"]["createdAt"]},
                {"body": "First", "revision": 1, "createdAt": first_goal["createdAt"]},
            ],
        })
        for bad_path, expected in ((path + "?limit=1", 400),
                                   ("/api/macro-tasks/macro-missing/goals", 404),
                                   ("/api/macro-tasks/run:standalone/goals", 400)):
            with self.subTest(path=bad_path):
                response, _headers, _body = browser.get(bad_path)
                self.assertEqual(response, expected)



class ConsoleReadSessionIsolationTests(ConsoleTestCase, WorkflowTestCase):
    """Login mode: cached bodies never cross sessions; revocation beats 304."""

    require_login = True

    def setUp(self) -> None:
        super().setUp()
        self.catalog_fixture()

    def test_sessions_never_share_a_cached_response(self):
        board = self.board()
        projection = mock.Mock(wraps=board.console._compose_snapshot)
        board.console._compose_snapshot = projection
        _stated, first = self.open_console(board)
        # A second independent login gets its own entry and its own etag.
        second = Browser(board.console.start()["url"])
        status_a, headers_a, body_a = first.get("/api/console")
        status_b, headers_b, body_b = second.get("/api/console")
        self.assertEqual((status_a, status_b), (200, 200))
        self.assertNotEqual(headers_a["etag"], headers_b["etag"])
        self.assertNotEqual(json.loads(body_a)["csrfToken"], json.loads(body_b)["csrfToken"])
        # Session B presenting A's validator still gets its own body.
        status, _headers, body = second.get("/api/console", headers={"If-None-Match": headers_a["etag"]})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["csrfToken"], json.loads(body_b)["csrfToken"])
        self.assertEqual(projection.call_count, 2)
        # Authentication precedes the 304 decision: without a cookie no read,
        # and a revoked session is refused before any 304 could leave.
        anonymous = Browser(second.origin + "/")
        status, _headers, body = anonymous.get("/api/console", headers={"If-None-Match": headers_b["etag"]})
        self.assertEqual(status, 401, body[:300])
        status, _headers, _body = first.command(
            "console_session_revoke", {"sessionId": json.loads(body_b)["consoleSession"]["id"]},
            csrf=json.loads(body_a)["csrfToken"],
        )
        self.assertEqual(status, 200, _body[:300])
        status, _headers, body = second.get("/api/console", headers={"If-None-Match": headers_b["etag"]})
        self.assertEqual(status, 401, body[:300])

    def test_a_cached_session_sees_another_session_login_without_a_database_change(self):
        """The sessions file is not SQL; the console marker carries it itself.

        ``ConsoleSessions.create``/``redeem`` write only the sessions JSON, so
        without the session-set fingerprint in the read marker a second login
        leaves the first session's cached snapshot answering 304 with a stale
        session list (the reviewed defect).
        """
        board = self.board()
        _entry, first = self.open_console(board)
        status, headers, body = first.get("/api/console")
        self.assertEqual(status, 200, body[:300])
        self.assertEqual(len(json.loads(body)["consoleAccess"]["sessions"]), 1)
        second = Browser(board.console.start()["url"])
        status, _headers, _body = second.get("/api/console")
        self.assertEqual(status, 200, _body[:300])
        status, _headers, body = first.get("/api/console", headers={"If-None-Match": headers["etag"]})
        self.assertEqual(status, 200, body[:300])
        self.assertEqual(len(json.loads(body)["consoleAccess"]["sessions"]), 2)

    def test_cross_session_revoke_and_logout_refresh_a_cached_snapshot(self):
        board = self.board()
        _entry, first = self.open_console(board)
        # Fixed activity stamp: only set changes (not minute crossings) move
        # the fingerprint, so the final stable-state 304 cannot flake.
        fixed = time.time()
        board.console._sessions.clock = lambda: fixed
        status, headers, body = first.get("/api/console")
        self.assertEqual(status, 200)
        csrf = json.loads(body)["csrfToken"]
        second = Browser(board.console.start()["url"])
        status, _headers, _body = second.get("/api/console")
        self.assertEqual(status, 200, _body[:300])
        status, refreshed, _body = first.get("/api/console", headers={"If-None-Match": headers["etag"]})
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(_body)["consoleAccess"]["sessions"]), 2)
        # A revokes B: A's cached two-session snapshot must not answer 304.
        status, _headers, _body = first.command(
            "console_session_revoke", {"sessionId": json.loads(second.get("/api/console")[2])
                                       ["consoleSession"]["id"]},
            csrf=csrf,
        )
        self.assertEqual(status, 200, _body[:300])
        status, _headers, body = first.get("/api/console", headers={"If-None-Match": refreshed["etag"]})
        self.assertEqual(status, 200, body[:300])
        self.assertEqual(len(json.loads(body)["consoleAccess"]["sessions"]), 1)
        stable = _headers["etag"]
        # B logs back in and out through the normal entry: the login must
        # again invalidate A's cached single-session body, and the logout
        # again returns the display to one session (a fresh body each time;
        # only a state that recurs byte-identically may honestly 304).
        second = Browser(board.console.start()["url"])
        status, _headers, _body = second.get("/api/console")
        self.assertEqual(status, 200, _body[:300])
        second_csrf = json.loads(_body)["csrfToken"]
        status, two_sessions_headers, _body = first.get("/api/console", headers={"If-None-Match": stable})
        self.assertEqual(status, 200, _body[:300])
        self.assertEqual(len(json.loads(_body)["consoleAccess"]["sessions"]), 2)
        status, _headers, _body = second.command("console_logout", {}, csrf=second_csrf)
        self.assertEqual(status, 200, _body[:300])
        status, _headers, body = first.get(
            "/api/console", headers={"If-None-Match": two_sessions_headers["etag"]}
        )
        self.assertEqual(status, 200, body[:300])
        self.assertEqual(len(json.loads(body)["consoleAccess"]["sessions"]), 1)
        # The set is stable again: the same validator now answers 304.
        status, _headers, body = first.get("/api/console", headers={"If-None-Match": _headers["etag"]})
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")

    def test_activity_minute_change_invalidates_a_cached_snapshot(self):
        """A session's own activity minute is displayed; it is a marker source.

        Polls inside one display minute must stay cache hits — a session must
        not reproject every 3-second poll because its own authentication
        touches ``last_seen`` — while activity landing in the next minute
        refreshes every cached snapshot that displays it.
        """
        board = self.board()
        projection = mock.Mock(wraps=board.console._compose_snapshot)
        board.console._compose_snapshot = projection
        _entry, browser = self.open_console(board)
        now = [time.time()]
        board.console._clock = lambda: now[0]
        board.console.read_cache._clock = lambda: now[0]
        board.console._sessions.clock = lambda: now[0]
        status, headers, body = browser.get("/api/console")
        self.assertEqual(status, 200, body[:300])
        displayed = json.loads(body)["consoleAccess"]["sessions"][0]["lastSeen"]
        self.assertEqual(displayed, int(now[0] // 60) * 60)
        # Same-minute re-poll: still a cache hit, no recomputation.
        status, _headers, replay = browser.get("/api/console", headers={"If-None-Match": headers["etag"]})
        self.assertEqual(status, 304)
        self.assertEqual(replay, b"")
        projections = projection.call_count
        # The session's own next activity lands in the next display minute.
        now[0] += 61
        status, _headers, body = browser.get("/api/console", headers={"If-None-Match": headers["etag"]})
        self.assertEqual(status, 200, body[:300])
        self.assertEqual(
            json.loads(body)["consoleAccess"]["sessions"][0]["lastSeen"], int(now[0] // 60) * 60
        )
        self.assertEqual(projection.call_count, projections + 1)

    def test_minute_boundary_bounds_a_login_snapshot_without_activity(self):
        """The next display minute is a deadline even with no activity.

        A login-mode entry never outlives its own display grain: crossing the
        minute boundary re-enters the projection once. With no session activity
        the content is unchanged, so the conditional read honestly answers 304
        — the recomputation, not the status, is the pinned behavior.
        """
        board = self.board()
        projection = mock.Mock(wraps=board.console._compose_snapshot)
        board.console._compose_snapshot = projection
        _entry, browser = self.open_console(board)
        now = [time.time()]
        board.console._clock = lambda: now[0]
        board.console.read_cache._clock = lambda: now[0]
        # A fixed activity stamp behind the console clock: no fingerprint
        # change during the test, so only the minute deadline can fire.
        fixed_stamp = now[0] - 120
        board.console._sessions.clock = lambda: fixed_stamp
        status, headers, _body = browser.get("/api/console")
        self.assertEqual(status, 200)
        projections = projection.call_count
        now[0] += 61
        status, replay_headers, body = browser.get("/api/console", headers={"If-None-Match": headers["etag"]})
        self.assertEqual(status, 304, body[:300])
        self.assertEqual(body, b"")
        self.assertEqual(projection.call_count, projections + 1)
        status, _headers, body = browser.get("/api/console", headers={"If-None-Match": replay_headers["etag"]})
        self.assertEqual(status, 304, body[:300])

    def test_access_setting_changes_invalidate_the_snapshot(self):
        board = self.board()
        _stated, browser = self.open_console(board)
        status, headers, body = browser.get("/api/console")
        self.assertEqual(status, 200)
        csrf = json.loads(body)["csrfToken"]
        status, _headers, _body = browser.command(
            "console_access_set", {"requireLogin": False}, csrf=csrf
        )
        self.assertEqual(status, 200, _body[:300])
        # Login-free mode reads through the local session; the access revision
        # changed, so the old validator must not answer 304.
        status, _headers, replay = browser.get("/api/console", headers={"If-None-Match": headers["etag"]})
        self.assertEqual(status, 200, replay[:300])
        snapshot = json.loads(replay)
        self.assertFalse(snapshot["consoleAccess"]["requireLogin"])
        self.assertNotEqual(headers["etag"], _headers["etag"])

    def test_access_revision_alone_refreshes_the_same_cached_session(self):
        """The access revision is a marker component on its own (R15).

        The settings test above flips ``requireLogin``, so deleting
        ``access_revision`` from the marker would still pass it: the login-mode
        switch and its session replacement move the marker themselves. Here one
        valid logged-in session keeps its identity while the clocks, the
        database, the assets and the session set all stay frozen, and only the
        console access revision moves — a controlled revision fact injected
        under this private fixture, not a real access-settings change. The old
        validator must then answer 200 with the new revision, and only the new
        validator may answer 304.
        """
        board = self.board()
        _entry, browser = self.open_console(board)
        now = [time.time()]
        board.console._clock = lambda: now[0]
        board.console.read_cache._clock = lambda: now[0]
        board.console._sessions.clock = lambda: now[0]
        status, headers, body = browser.get("/api/console")
        self.assertEqual(status, 200, body[:300])
        revision = json.loads(body)["consoleAccess"]["revision"]
        # With every invalidation source frozen, the cached representation is
        # an honest cache hit.
        status, _headers, replay = browser.get("/api/console", headers={"If-None-Match": headers["etag"]})
        self.assertEqual(status, 304, replay[:300])
        self.assertEqual(replay, b"")
        # The injected revision alone must move the marker.
        with board.console._lock:
            board.console.access_revision = revision + 1
        status, refreshed, body = browser.get("/api/console", headers={"If-None-Match": headers["etag"]})
        self.assertEqual(status, 200, body[:300])
        self.assertNotEqual(refreshed["etag"], headers["etag"])
        self.assertEqual(json.loads(body)["consoleAccess"]["revision"], revision + 1)
        status, _headers, replay = browser.get("/api/console", headers={"If-None-Match": refreshed["etag"]})
        self.assertEqual(status, 304, replay[:300])
        self.assertEqual(replay, b"")


if __name__ == "__main__":
    unittest.main()
