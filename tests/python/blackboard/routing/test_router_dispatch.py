"""Router request freeze and claim dispatch through the real coordinator and store.

Every test runs the production store, decision coordinator and claim transaction
over a private board; no model is called and no process starts. Admission freezes
the complete actor-free packet — even with no usable Router — and each item gets
its own immutable internal task. Pre-claim preparation advances a model-前
unavailable item after recording its real preflight no-answer, queues behind
retries and capacity, and a
claim freezes the actual model service, tool policy and Router binding onto the
attempt inside one transaction. Old dispatch documents, hashes and receipts are
never rewritten by a later dispatch of the same request.
"""
from admission import admit_board, admit_execution, admit_store
import json
import unittest
from unittest.mock import patch

from blackboard.routing.fixtures.selection import assert_frozen_dispatch
from support import FIXTURE_NODE_ID
from support import BoardTestCase, FakeClock, seed_buddy
from hey_my_buddy.blackboard.catalog import catalog
from hey_my_buddy.blackboard.catalog import buddy_state
from hey_my_buddy.blackboard.evaluation.models import ensure_model_service
from hey_my_buddy.blackboard.routing import router, router_history, router_sequence
from hey_my_buddy.buddy.runtime.execution import validate_claim_turn
from hey_my_buddy.json_codec import canonical_json

A = "dsh:fixture:alpha:max"
B = "dsh:fixture:bravo:max"
C = "dsh:fixture:charlie:max"
T0 = "2026-01-01T00:00:00.000Z"
NONCE = "n" * 32


class RouterDispatchTestCase(BoardTestCase):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock(T0)
        self.board_ = self.board(clock=self.clock)
        self.add_buddy(A, model="alpha")
        self.add_buddy(B, model="bravo")
        self.set_settings(ids=[A, B])
        client = self.board_.client()
        pass  # Admission is owned by the service.
        self.client = client

    # -- fixtures ------------------------------------------------------------
    def add_buddy(self, buddy_id, *, model=None, available=1, enabled=1):
        with self.board_.store.db.write() as db:
            model = model or buddy_id
            seed_buddy(db, buddy_id=buddy_id, harness="dsh", provider="fixture",
                       model=model, effort="max", available=available, enabled=enabled,
                       now=self.board_.store.now())

    def set_settings(self, *, ids=None, mode=None, wait=None, interval=None):
        with self.board_.store.db.write() as db:
            merged = {**router.configuration(db)}
            if ids is not None:
                merged["routerBuddyIds"] = list(ids)
            if mode is not None:
                merged["defaultRoutingMode"] = mode
            if wait is not None:
                merged["modelResponseWaitSeconds"] = wait
            if interval is not None:
                merged["routerRetryIntervalSeconds"] = interval
            router._write_settings(db, merged)

    def request(self, *, request_id="pick-1", task="fix the parser"):
        return self.board_.store.decisions.request_select({"requestId": request_id, "task": task,
                                                           "expectedSeconds": 1800})

    def decision_row(self, decision_id):
        return self.board_.call("selection_get", {"decisionId": decision_id})["decision"]

    def claim(self, suffix="1", *, task_id=None):
        claimed = admit_execution(self.client, NONCE + suffix, task_id=task_id)
        if claimed.get("claim") is not None:
            validate_claim_turn(claimed["claim"])
        return claimed

    def snapshot_of(self, decision_id):
        with self.board_.store.db.read() as db:
            return router_sequence.request_snapshot(db, decision_id)

    def dispatch_of(self, task_id):
        with self.board_.store.db.read() as db:
            return router_sequence.dispatch(db, task_id)

    def router_events(self, *kinds):
        markers = ",".join(f"'{kind}'" for kind in kinds)
        with self.board_.store.db.read() as db:
            rows = db.execute(f"SELECT kind,payload_json FROM events WHERE kind IN ({markers})").fetchall()
        return [(row[0], json.loads(row[1])) for row in rows]

    def tasks(self, *, state=None):
        with self.board_.store.db.read() as db:
            if state is None:
                return db.execute("SELECT task_id,state,adapter FROM tasks WHERE adapter='decision'").fetchall()
            return db.execute("SELECT task_id,state,adapter FROM tasks WHERE adapter='decision' AND state=?",
                              (state,)).fetchall()

    def attempts(self):
        with self.board_.store.db.read() as db:
            return db.execute("SELECT * FROM attempts").fetchall()

class AdmissionTests(RouterDispatchTestCase):
    def test_duplicate_request_replays_without_a_second_task(self):
        first = self.request()
        self.assertEqual(first["status"], "queued")
        self.assertTrue(first["runId"])
        before = len(self.tasks())
        duplicate = self.request()
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["decisionId"], first["decisionId"])
        self.assertEqual(duplicate["runId"], first["runId"])
        self.assertEqual(len(self.tasks()), before)
        # The claim receipt replays the same attempt rather than minting a second one.
        committed = self.claim("dup")
        self.assertIsNotNone(committed["claim"])
        replayed = admit_board(self.board_, {'workerId': 'w-route', 'claimRequestId': 'claim-dup', 'nonce': NONCE + 'dup'})
        self.assertIsNone(replayed["claim"])
        self.assertEqual(len(self.attempts()), 1)

    def test_no_usable_router_still_freezes_the_complete_packet(self):
        self.set_settings(ids=[])
        result = self.request()
        self.assertEqual(result["status"], "needs-host")
        snapshot = self.snapshot_of(result["decisionId"])
        self.assertIsNotNone(snapshot)
        base = snapshot["baseInput"]
        # The Host keeps the full frozen packet, never only a reason.
        self.assertEqual([item["buddyId"] for item in base["buddies"]], [A, B])
        self.assertIn("policyFacts", base)
        self.assertNotIn("outputSchema", base)
        self.assertNotIn("buddy", base)
        self.assertNotIn("routerBuddyId", base)
        self.assertEqual(snapshot["facts"]["routerBuddyIds"], [])
        self.assertEqual(self.tasks(), [])
        # An all-unavailable list freezes the same complete packet: the Router
        # buddies are separate disabled buddies, so the candidate set survives.
        self.add_buddy("dsh:fixture:router-one:max", model="router-one", enabled=0)
        self.add_buddy("dsh:fixture:router-two:max", model="router-two", enabled=0)
        self.set_settings(ids=["dsh:fixture:router-one:max", "dsh:fixture:router-two:max"])
        unavailable = self.request(request_id="pick-2")
        self.assertEqual(unavailable["status"], "needs-host")
        second = self.snapshot_of(unavailable["decisionId"])
        self.assertEqual([item["buddyId"] for item in second["baseInput"]["buddies"]], [A, B])
        self.assertEqual([entry["code"] for entry in second["inspections"]],
                         ["router-disabled", "router-disabled"])
        self.assertEqual(self.tasks(), [])

    def test_sole_candidate_takes_the_direct_path_without_a_router_task(self):
        with self.board_.store.db.write() as db:
            db.execute("DELETE FROM buddies WHERE buddy_id=?", (B,))
        result = self.request()
        self.assertEqual(result["status"], "completed")
        decision = self.decision_row(result["decisionId"])
        self.assertEqual(decision["buddyId"], A)
        self.assertFalse(decision["routerCalled"])
        self.assertEqual(self.snapshot_of(result["decisionId"])["baseInput"]["task"], "fix the parser")
        self.assertEqual(self.tasks(), [])
        self.assertEqual(self.attempts(), [])
        self.assertEqual(self.router_events("router.no_answer", "router.claimed"), [])

    def test_admission_records_real_preflight_failures_but_never_skip_windows(self):
        # A's earlier no-answer (another request) opens its skip window; B is fine.
        # A third candidate keeps the Router path alive even when A drops out.
        self.add_buddy(C, model="charlie")
        with self.board_.store.db.write() as db:
            router_history.record_outcome(db, buddy_id=A, request_id="route-earlier",
                                          task_id=None, attempt_id=None, outcome="no_answer",
                                          code="timeout", phase="runtime", facts={"routerIndex": 0}, now=T0)
        skipped = self.request(request_id="pick-skip")
        self.assertEqual(skipped["status"], "queued")
        snapshot = self.snapshot_of(skipped["decisionId"])
        self.assertEqual(snapshot["inspections"][0]["code"], "router-skip-window")
        self.assertEqual(self.dispatch_of(skipped["runId"])["buddyId"], B)
        events = self.router_events("router.no_answer")
        # The skip-window observation added no fact for A and extended nothing.
        self.assertEqual([payload["requestId"] for _, payload in events], ["route-earlier"])
        # Once the window expires, a genuinely ineligible first item records its
        # real preflight no-answer.
        self.clock.advance(601)
        with self.board_.store.db.write() as db:
            db.execute("UPDATE buddies SET enabled=0 WHERE buddy_id=?", (A,))
        ineligible = self.request(request_id="pick-disabled")
        self.assertEqual(ineligible["status"], "queued")
        self.assertEqual(self.dispatch_of(ineligible["runId"])["buddyId"], B)
        events = self.router_events("router.no_answer")
        recorded = [payload for _, payload in events if payload["requestId"] == "pick-disabled"]
        self.assertEqual(recorded, [{"requestId": "pick-disabled", "routerIndex": 0,
                                     "buddyId": A, "phase": "preflight", "taskId": None, "attemptId": None,
                                     "outcome": "no_answer", "code": "router-disabled"}])
        # Replaying the same request adds no second fact.
        self.request(request_id="pick-disabled")
        self.assertEqual(len(self.router_events("router.no_answer")), 2)

    def test_frozen_request_keeps_its_list_against_later_settings_changes(self):
        result = self.request()
        self.set_settings(ids=[B, A], interval=30)
        snapshot = self.snapshot_of(result["decisionId"])
        self.assertEqual(snapshot["facts"]["routerBuddyIds"], [A, B])
        self.assertEqual(snapshot["facts"]["routerRetryIntervalSeconds"], 600)


class PreclaimAdvanceTests(RouterDispatchTestCase):
    def test_model_preflight_loss_advances_once_and_keeps_the_old_dispatch(self):
        result = self.request()
        first_task = result["runId"]
        with self.board_.store.db.write() as db:
            db.execute("UPDATE buddies SET enabled=0 WHERE buddy_id=?", (A,))
        advanced = self.claim("adv")
        self.assertIsNone(advanced["claim"])
        self.assertEqual(advanced["reason"], "decision-dispatch-advanced")
        # The old queued task closed honestly without any fabricated attempt.
        self.assertEqual([row["state"] for row in self.tasks() if row["task_id"] == first_task], ["cancelled"])
        self.assertEqual(self.attempts(), [])
        events = self.router_events("router.no_answer")
        self.assertEqual([payload["requestId"] for _, payload in events], ["pick-1"])
        self.assertEqual(events[0][1]["phase"], "preflight")
        self.assertEqual(events[0][1]["buddyId"], A)
        # The next item has its own internal task and immutable dispatch.
        queued = self.tasks(state="queued")
        self.assertEqual(len(queued), 1)
        second_task = queued[0]["task_id"]
        second = self.dispatch_of(second_task)
        self.assertEqual(second["buddyId"], B)
        self.assertEqual(second["routerIndex"], 1)
        first = self.dispatch_of(first_task)
        self.assertEqual(first["buddyId"], A)
        self.assertNotEqual(first["document"], second["document"])
        # Only the actor graft differs between the two dispatch documents.
        actor_keys = ("buddy", "routerBuddyId", "routerBuddy", "routerIndex")

        def without_actor(document):
            return {key: value for key, value in document.items() if key not in actor_keys}

        self.assertEqual(without_actor(first["document"]), without_actor(second["document"]))
        # The request points at the current dispatch and keeps its original ask.
        with self.board_.store.db.read() as db:
            row = db.execute("SELECT task_id,requested_json FROM decision_requests"
                             " WHERE decision_id=?", (result["decisionId"],)).fetchone()
        self.assertEqual(row["task_id"], second_task)
        self.assertEqual(json.loads(row["requested_json"])["task"], "fix the parser")
        self.assertEqual(len(self.tasks(state="queued")), 1)

    def test_changed_settings_keep_the_frozen_router_dispatch(self):
        result = self.request()
        frozen = self.dispatch_of(result["runId"])
        self.set_settings(ids=[B, A])
        claimed = self.claim("settings-edited")
        self.assertIsNotNone(claimed["claim"])
        assert_frozen_dispatch(self, self.board_, claimed["claim"]["decisionInput"], frozen["document"])
        self.assertEqual(len(self.tasks()), 1)
        self.assertEqual(self.router_events("router.no_answer"), [])

    def test_router_identity_edit_keeps_the_frozen_dispatch(self):
        result = self.request()
        frozen = self.dispatch_of(result["runId"])
        with self.board_.store.db.write() as db:
            db.execute("INSERT OR IGNORE INTO model_services(node_id,harness,provider,model) VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),'dsh','fixture','replaced')")
            db.execute("UPDATE buddies SET model='replaced' WHERE buddy_id=?", (A,))
            ensure_model_service(db, "dsh", "fixture", "replaced", self.board_.store.now())
        claimed = self.claim("identity-edited")
        self.assertIsNotNone(claimed["claim"])
        assert_frozen_dispatch(self, self.board_, claimed["claim"]["decisionInput"], frozen["document"])
        self.assertEqual(len(self.tasks()), 1)
        self.assertEqual(self.router_events("router.no_answer"), [])



    def test_model_service_capacity_only_queues_without_a_bypass_task(self):
        result = self.request()
        # Two active attempts on an unrelated model service fill the machine-wide
        # ceiling (max_concurrent=2): the dispatch only queues behind it.
        with self.board_.store.db.write() as db:
            for index in (1, 2):
                db.execute(
                    "INSERT INTO tasks(task_id,request_id,spec_json,input_fingerprint,fingerprint_version,adapter,cwd,state,revision,created_at,updated_at) VALUES(?,?,json_set(?,'$.expectedSeconds',60),'digest',1,'dsh','/work','running',1,?,?)",
                    (f"busy-{index}", f"busy-{index}", "{}", T0, T0))
                db.execute("INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,adapter,model_harness,model_provider,model_model,started_at,created_at,updated_at) VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),?,?,1,'nonce','executing','dsh','dsh','other',?,?,?,?)", (f'att-busy-{index}', f'busy-{index}', f'model-{index}', T0, T0, T0))
        blocked = self.claim("cap")
        self.assertIsNone(blocked["claim"])
        self.assertEqual(blocked["reason"], "capacity")
        self.assertEqual(self.decision_row(result["decisionId"])["status"], "queued")
        self.assertEqual(len(self.tasks()), 1)
        self.assertEqual([row["state"] for row in self.tasks()], ["queued"])
        self.assertEqual(self.router_events("router.no_answer"), [])

    def test_retry_in_progress_queues_behind_the_single_active_retry(self):
        result = self.request()
        # The dispatched item owes an answer and one retry execution is active
        # elsewhere: this request queues without switching or recording anything.
        with self.board_.store.db.write() as db:
            router_history.record_outcome(db, buddy_id=A, request_id="route-elsewhere",
                                          task_id=None, attempt_id=None, outcome="no_answer",
                                          code="timeout", phase="runtime", facts={"routerIndex": 0}, now=T0)
            db.execute(
                "INSERT INTO tasks(task_id,request_id,spec_json,input_fingerprint,fingerprint_version,adapter,cwd,state,revision,created_at,updated_at) VALUES('retry-1','retry',json_set('{}','$.expectedSeconds',60),'digest',1,'dsh','/work','running',1,?,?)",
                (T0, T0))
            db.execute("INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,adapter,model_harness,model_provider,model_model,started_at,created_at,updated_at) VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),'att-retry','retry-1',1,'nonce','executing','dsh','dsh','fixture','alpha',?,?,?)", (T0, T0, T0))
            db.execute("INSERT INTO evaluation_decisions(decision_id,status,created_at)"
                       " VALUES('dec-retry','queued',?)", (T0,))
            db.execute("INSERT INTO decision_requests(decision_id,request_id,input_fingerprint,requested_json,updated_at)"
                       " VALUES('dec-retry','route-retry','digest','{}',?)", (T0,))
            router_sequence.freeze_request(db, "dec-retry", snapshot={"facts": {}, "baseInput": {"task": "task"}, "inspections": []}, now=T0)
            buddy = db.execute("SELECT * FROM buddies WHERE buddy_id=?", (A,)).fetchone()
            router_sequence.reserve_dispatch(db, decision_id="dec-retry", task_id="retry-1", router_index=0,
                                             buddy={"buddyId": A, **{key: buddy[key] for key in
                                                   ("harness", "provider", "model", "effort")}},
                                             now=T0)
            router_sequence.record_claim(db, task_id="retry-1", attempt_id="att-retry", generation=1, now=T0)
        self.clock.advance(601)
        blocked = self.claim("retry")
        self.assertIsNone(blocked["claim"])
        self.assertEqual(blocked["reason"], "router-retry-in-progress")
        self.assertEqual(self.decision_row(result["decisionId"])["status"], "queued")
        self.assertEqual([row["state"] for row in self.tasks()], ["queued"])
        self.assertEqual([row["task_id"] for row in self.tasks()], [result["runId"]])
        # No attempt of this request's dispatch was minted and nothing was
        # recorded against its Router while the single retry stays in flight.
        with self.board_.store.db.read() as db:
            mine = db.execute("SELECT COUNT(*) AS count FROM attempts WHERE task_id=?",
                              (result["runId"],)).fetchone()["count"]
        self.assertEqual(int(mine), 0)
        facts = [payload for kind, payload in self.router_events("router.no_answer", "router.claimed")
                 if payload.get("requestId") == "pick-1"]
        self.assertEqual(facts, [])


        with self.board_.store.db.write() as db:
            router_history.record_outcome(
                db, buddy_id=A, request_id="route-other", task_id=None, attempt_id=None,
                outcome="no_answer", code="answer-shape", phase="runtime",
                facts={"routerIndex": 0}, now=self.clock.value)
        advanced = self.claim("after-window-refresh", task_id=result["runId"])
        self.assertIsNone(advanced["claim"])
        self.assertEqual(advanced["reason"], "decision-dispatch-advanced")
        self.assertCountEqual([row["state"] for row in self.tasks()], ["cancelled", "queued"])

    def test_late_superseded_task_never_claims(self):
        result = self.request()
        first_task = result["runId"]
        with self.board_.store.db.write() as db:
            db.execute("UPDATE buddies SET enabled=0 WHERE buddy_id=?", (A,))
        self.claim("adv")
        second_task = self.tasks(state="queued")[0]["task_id"]
        # A stray re-queued shell of the superseded dispatch is refused and closed.
        with self.board_.store.db.write() as db:
            db.execute("UPDATE tasks SET state='queued' WHERE task_id=?", (first_task,))
        late = self.claim("late", task_id=first_task)
        self.assertIsNone(late["claim"])
        self.assertEqual(late["reason"], "decision-dispatch-superseded")
        with self.board_.store.db.read() as db:
            state = db.execute("SELECT state FROM tasks WHERE task_id=?", (first_task,)).fetchone()[0]
        self.assertEqual(state, "cancelled")
        # The current dispatch is untouched and still claimable.
        committed = self.claim("current", task_id=second_task)
        self.assertIsNotNone(committed["claim"])
        self.assertEqual(committed["claim"]["decisionInput"]["routerBuddyId"], B)


class ClaimTests(RouterDispatchTestCase):
    def test_claim_freezes_the_actual_model_service_policy_and_binding(self):
        result = self.request()
        committed = self.claim("ok")
        self.assertIsNotNone(committed["claim"])
        attempt = committed["claim"]["attempt"]
        document = committed["claim"]["decisionInput"]
        self.assertEqual(document["routerBuddyId"], A)
        self.assertEqual(document["routerIndex"], 0)
        self.assertEqual(document["buddy"], {"nodeId": FIXTURE_NODE_ID, "harness": "dsh", "provider": "fixture",
                                               "model": "alpha", "effort": "max"})
        # The claim froze the tool policy for this attempt.
        with self.board_.store.db.read() as db:
            binding = router_sequence.claim(db, attempt["attemptId"])
        self.assertEqual(binding, {"taskId": result["runId"], "attemptId": attempt["attemptId"],
                                   "generation": attempt["generation"], "decisionId": result["decisionId"],
                                   "routerIndex": 0, "buddyId": A})
        claimed = [payload for kind, payload in self.router_events("router.claimed")]
        self.assertEqual(claimed, [{"buddyId": A, "requestId": "pick-1",
                                    "routerIndex": 0, "taskId": result["runId"],
                                    "attemptId": attempt["attemptId"], "generation": attempt["generation"]}])
        # The decision is running and its current input is the dispatch document.
        self.assertEqual(self.decision_row(result["decisionId"])["status"], "running")
        with self.board_.store.db.read() as db:
            self.assertEqual(router_sequence.dispatch(db, result["runId"])["document"],
                             self.dispatch_of(result["runId"])["document"])

    def test_selector_model_service_reads_the_current_dispatch(self):
        result = self.request()
        with self.board_.store.db.write() as db:
            db.execute("UPDATE buddies SET enabled=0 WHERE buddy_id=?", (A,))
            decision_row = self.board_.store.decisions._row(db, result["decisionId"])
            resolution = router.current_router(db, frozen=self.snapshot_of(result["decisionId"])["facts"],
                                               after_index=0, now=self.clock.value)
            self.board_.store.decisions._queue_router_dispatch(db, decision_row, resolution=resolution,
                                                               now=self.clock.value)
        with self.board_.store.db.read() as db:
            spec = json.loads(db.execute("SELECT spec_json FROM tasks t JOIN decision_requests r"
                                         " ON r.task_id=t.task_id WHERE r.decision_id=?",
                                         (result["decisionId"],)).fetchone()[0])
            model_service = self.board_.store.decisions.selector_model_service(db, spec)
        self.assertEqual(model_service, ("dsh", "fixture", "bravo"))


class WorkflowWiringTests(RouterDispatchTestCase):
    def route_micro_task(self, run_id="run-1", *, required_capabilities=()):
        """One micro task admitted through the coordinator's workflow entry."""
        from mock_workspace import MockWorkspace
        workspace = MockWorkspace(self.board_.directory)
        manifest = workspace.prepare(self.board_.directory, f"routing-{run_id}",
                                     {"kind": "existing", "cwd": str(self.workdir()), "access": "write"})
        with self.board_.store.db.write() as db:
            db.execute("INSERT OR IGNORE INTO projects(project_id,kind,path) VALUES(?,'git',?)",
                       (manifest["projectId"], manifest["snapshot"]["repositoryPath"]))
            db.execute(
                "INSERT INTO tasks(task_id,request_id,spec_json,input_fingerprint,fingerprint_version,adapter,cwd,state,queue_reason,revision,created_at,updated_at) VALUES(?,?,json_set(?,'$.expectedSeconds',60),'digest',1,'unresolved','/work','queued','awaiting-model-selection',1,?,?)",
                (run_id, run_id, canonical_json({"task": "do the thing"}), T0, T0))
            db.execute(
                "INSERT INTO workflow_runs(target_node_id,run_id,execution_workspace_json,workspace_id,"
                "workspace_manifest_sha256,standalone_project_id,project_kind,checkout,state,created_at,updated_at)"
                " VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),?,?,?,?,?,'git','existing',?,?,?)",
                (run_id, canonical_json({"kind": "existing"}), manifest["workspaceId"],
                 manifest["manifestSha256"], manifest["projectId"], "executing", T0, T0))
            response = self.board_.store.decisions.route_workflow(
                db, run_id=run_id, sequence=1, target_node_id=FIXTURE_NODE_ID, spec={"task": "do the thing", "requiredCapabilities": list(required_capabilities), "expectedSeconds": 60}, manifest=manifest)
        return response

    def attach_pending_link(self, decision_id, run_id="run-1"):
        """The Micro task's owning transaction inserts its pending route link."""
        with self.board_.store.db.write() as db:
            db.execute(
                "INSERT INTO workflow_routes(decision_id,run_id,state,exploration,created_at)"
                " VALUES(?,?,'pending','counted',?)",
                (decision_id, run_id, T0))
            db.execute("UPDATE workflow_runs SET current_routing_id=? WHERE run_id=?", (decision_id, run_id))

    def test_first_dispatch_needs_no_link_and_the_pending_route_follows_the_pointer(self):
        response = self.route_micro_task()
        decision_id = response["decisionId"]
        first_task = response["runId"]
        # The first dispatch queued before the route link existed; nothing was
        # fabricated for it and the Micro task keeps waiting for routing.
        with self.board_.store.db.read() as db:
            links = db.execute("SELECT * FROM workflow_routes WHERE decision_id=?", (decision_id,)).fetchall()
            micro_task = db.execute("SELECT state,adapter FROM tasks WHERE task_id='run-1'").fetchone()
        self.assertEqual(links, [])
        self.assertEqual((micro_task["state"], micro_task["adapter"]), ("queued", "unresolved"))
        self.assertIsNotNone(self.dispatch_of(first_task))
        self.attach_pending_link(decision_id)
        # An advance re-points the internal task; the parent business task
        # still waits for routing.
        with self.board_.store.db.write() as db:
            db.execute("UPDATE buddies SET enabled=0 WHERE buddy_id=?", (A,))
        advanced = self.claim("wf", task_id=first_task)
        self.assertIsNone(advanced["claim"])
        self.assertEqual(advanced["reason"], "decision-dispatch-advanced")
        with self.board_.store.db.read() as db:
            link = db.execute("SELECT state FROM workflow_routes WHERE decision_id=?",
                              (decision_id,)).fetchone()
            current = db.execute("SELECT task_id FROM decision_requests WHERE decision_id=?",
                                 (decision_id,)).fetchone()["task_id"]
            reason = db.execute("SELECT queue_reason FROM tasks WHERE task_id='run-1'").fetchone()["queue_reason"]
        self.assertEqual(link["state"], "pending")
        self.assertNotEqual(current, first_task)
        self.assertEqual(reason, "awaiting-model-selection")
        committed = self.claim("wf2", task_id=current)
        self.assertIsNotNone(committed["claim"])
        self.assertEqual(committed["claim"]["decisionInput"]["routerBuddyId"], B)

    def test_resolved_and_fenced_routes_are_not_touched_by_a_dispatch(self):
        response = self.route_micro_task()
        decision_id = response["decisionId"]
        self.attach_pending_link(decision_id)
        with self.board_.store.db.write() as db:
            db.execute("UPDATE workflow_routes SET state='fenced' WHERE decision_id=?",
                       (decision_id,))
        with self.board_.store.db.write() as db:
            db.execute("UPDATE buddies SET enabled=0 WHERE buddy_id=?", (A,))
            row = self.board_.store.decisions._row(db, decision_id)
            resolution = router.current_router(db, frozen=self.snapshot_of(decision_id)["facts"],
                                               after_index=0, now=self.clock.value)
            self.board_.store.decisions._queue_router_dispatch(db, row, resolution=resolution,
                                                               now=self.clock.value)
        with self.board_.store.db.read() as db:
            link = db.execute("SELECT state FROM workflow_routes WHERE decision_id=?",
                              (decision_id,)).fetchone()
        self.assertEqual(link["state"], "fenced")


class HostReviewRegressionTests(RouterDispatchTestCase):
    def test_new_catalog_reason_does_not_rewrite_sent_dispatch_bytes(self):
        frozen = self.request()
        with self.board_.store.db.read() as db:
            original = router_sequence.dispatch(db, frozen['runId'])
        with self.board_.store.db.write() as db:
            db.execute('UPDATE model_services SET unavailable_code=?,unavailable_params_json=?,unavailable_content=? WHERE harness=? AND provider=? AND model=?',
                       ('catalog.native-unavailable', '{}', '  native text\n', 'dsh', 'fixture', 'bravo'))
            current_input = self.board_.store.decisions._buddy_input(
                buddy_state.get(db, B))
        self.assertEqual(current_input['unavailableReason'],
                         {'code': 'catalog.native-unavailable', 'params': {}})
        self.assertEqual(current_input['unavailableContent'], '  native text\n')
        with self.board_.store.db.read() as db:
            after = router_sequence.dispatch(db, frozen['runId'])
        self.assertEqual(after, original)

    def catalog_read(self, *, changed=False):
        return self.board_.evaluation.record_catalog(catalog.canonical_payload({
            'source': 'routing-reread-fixture',
            'discoveries': [{'harness': 'dsh', 'status': 'complete', 'accountStatus': 'confirmed'}],
            'providers': [{'harness': 'dsh', 'provider': 'fixture', 'models': [
                {'id': model, 'efforts': ['max'], 'description': 'changed' if changed else ''}
                for model in ('alpha', 'bravo')]}]}))

    def test_noop_catalog_read_preserves_frozen_dispatch(self):
        self.catalog_read()
        frozen = self.request()
        original = self.dispatch_of(frozen['runId'])
        self.clock.advance(21601)
        self.catalog_read()
        committed = self.claim('catalog-noop')
        self.assertIsNotNone(committed['claim'])
        assert_frozen_dispatch(self, self.board_, committed['claim']['decisionInput'], original['document'])

    def test_changed_catalog_description_does_not_stop_frozen_dispatch(self):
        self.catalog_read()
        frozen = self.request()
        original = self.dispatch_of(frozen['runId'])
        self.catalog_read(changed=True)
        committed = self.claim('catalog-changed')
        self.assertIsNotNone(committed['claim'])
        assert_frozen_dispatch(self, self.board_, committed['claim']['decisionInput'], original['document'])
        self.assertEqual(self.router_events('router.no_answer'), [])

    def test_actor_graft_is_reconstructed_without_a_packet_ceiling(self):
        first = self.request(request_id="pick-1")
        second = self.request(request_id="pick-2")
        self.assertEqual(second["status"], "queued")
        self.assertEqual(len(self.tasks()), 2)
        self.assertEqual(self.dispatch_of(second["runId"])["document"]["task"],
                         self.snapshot_of(second["decisionId"])["baseInput"]["task"])

    def test_next_actor_keeps_the_original_task_and_input(self):
        with self.board_.store.db.write() as db:
            db.execute("INSERT OR IGNORE INTO model_services(node_id,harness,provider,model) VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),'dsh','fixture',?)", ("b" * 40,))
            db.execute("UPDATE buddies SET model=? WHERE buddy_id=?", ("b" * 40, B))
            ensure_model_service(db, "dsh", "fixture", "b" * 40, self.board_.store.now())
        first = self.request()
        original = self.dispatch_of(first["runId"])
        with self.board_.store.db.write() as db:
            db.execute("UPDATE buddies SET enabled=0 WHERE buddy_id=?", (A,))
        response = self.claim("next-actor")
        self.assertIsNone(response["claim"])
        self.assertEqual(self.decision_row(first["decisionId"])["status"], "queued")
        self.assertEqual(self.dispatch_of(first["runId"]), original)
        self.assertEqual(len(self.tasks()), 2)
        self.assertEqual([event[1]["buddyId"] for event in self.router_events("router.no_answer")], [A])

    def test_unhealthy_router_records_preflight_failure_without_an_attempt(self):
        first = self.request()
        with self.board_.store.db.write() as db:
            db.execute("UPDATE harness_health SET status='unhealthy',record_json=json_set(record_json,'$.reason',json(?)) WHERE harness='dsh'",
                       ('{"code":"harness.probe-failed","params":{"operation":"probe"}}',))
        response = self.claim("changed")
        self.assertIsNone(response["claim"])
        self.assertEqual(self.decision_row(first["decisionId"])["status"], "needs-host")
        self.assertEqual(len(self.tasks()), 1)
        self.assertEqual(self.attempts(), [])

    def test_request_snapshot_and_dispatch_preserve_the_response_wait(self):
        self.set_settings(mode="review")
        with patch.dict('hey_my_buddy.protocol.capabilities.PERMISSION_LEVELS', {'dsh': {'none': 'enforced', 'read': 'enforced', 'write': 'enforced', 'full': 'enforced'}}):
            response = self.board_.store.decisions.request_select({"requestId": "deadline", "task": "choose",
                                                                   "expectedSeconds": 1800})
        with self.board_.store.db.read() as db:
            requested = json.loads(self.board_.store.decisions._row(db, response["decisionId"])["requested_json"])
        snapshot = self.snapshot_of(response["decisionId"])
        dispatch = self.dispatch_of(response["runId"])
        self.assertNotIn("modelResponseWaitSeconds", requested)
        self.assertEqual(dispatch["document"]["modelResponseWaitSeconds"], snapshot["facts"]["modelResponseWaitSeconds"])
        self.assertEqual(snapshot["facts"]["modelResponseWaitSeconds"], 60)


if __name__ == "__main__":
    unittest.main()
