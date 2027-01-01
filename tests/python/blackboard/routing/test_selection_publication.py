"""Current selected-buddy bounds through real claim and publication transactions."""
from admission import admit_execution
import json
from unittest.mock import patch

from blackboard.quota_support import seed_model_service
from blackboard.routing.fixtures.selection import assert_frozen_dispatch, frozen_input
from hey_my_buddy.errors import BoardError

from blackboard.routing.test_router_dispatch import RouterDispatchTestCase, A, B, C
import blackboard.routing.test_router_failover_integration as _failover
from blackboard.routing.test_decision import DecisionTestCase, BUDDY_ID
from blackboard.routing.test_single_router_claims import stopped_answer


class SelectionPublicationTests(RouterDispatchTestCase):
    start = _failover.FailoverTests.start
    answer = _failover.FailoverTests.answer
    report = _failover.FailoverTests.report
    current_task = _failover.FailoverTests.current_task
    next_claim = _failover.FailoverTests.next_claim

    def claim(self, suffix="1", *, task_id=None):
        result = super().claim(suffix, task_id=task_id)
        if result["claim"]:
            from blackboard.routing.test_router_dispatch import NONCE
            result["claim"]["nonce"] = NONCE + suffix
        return result

    def invalidate(self, buddy, kind):
        if kind == "excluded":
            self.board_.console_call("user_policy_publish", {
                "commandId": "exclude-" + buddy,
                "preferenceChanges": [{"buddyId": buddy, "mode": "exclude", "note": "User exclusion"}],
            })
        elif kind == "quota":
            from hey_my_buddy.blackboard.routing import cooling
            with self.board_.store.db.write() as db:
                cooling.record_rejection(db, "dsh", "fixture-b", {
                    "code": "quota-exceeded", "nativeCode": "fixture-denied",
                    "source": "synthetic/selection", "observedAt": self.clock.value,
                    "resetsAt": None, "rejectionPhase": "before-model"}, now=self.clock.value)
        else:
            with self.board_.store.db.write() as db:
                if kind == "capability":
                    db.execute("UPDATE model_services SET input_modalities_json='[]' WHERE (harness,provider,model)=(SELECT harness,provider,model FROM buddies WHERE buddy_id=?)", (buddy,))
                else:
                    field = "enabled" if kind == "disabled" else "retired"
                    db.execute(f"UPDATE buddies SET {field}=? WHERE buddy_id=?", (0 if kind == "disabled" else 1, buddy))

    def assert_retry(self, kind, reason):
        if kind == "quota":
            with self.board_.store.db.write() as db:
                seed_model_service(db, 'dsh', 'fixture-b', 'bravo')
                db.execute("UPDATE buddies SET provider='fixture-b' WHERE buddy_id=?", (B,))
                from hey_my_buddy.blackboard.evaluation.models import ensure_model_service
                ensure_model_service(db, "dsh", "fixture-b", "bravo", self.board_.store.now())
        request, first = self.start(three=True, micro_task=True, required_capabilities=("input:image",) if kind == "capability" else ())
        old_dispatch = self.dispatch_of(first["task"]["taskId"])
        with self.board_.store.db.read() as db:
            from hey_my_buddy.blackboard.routing import router_sequence
            original_snapshot = router_sequence.request_snapshot(db, request["decisionId"], 1)
        self.invalidate(B, kind)
        response = self.report(first, self.answer(first, buddy_id=B))
        self.assertIn("outcome", response["decision"], response["decision"])
        self.assertEqual(response["decision"]["outcome"], "rerouted", response)
        self.assertEqual(response["decision"]["status"], "queued")
        self.assertEqual(self.dispatch_of(first["task"]["taskId"]), old_dispatch)
        with self.board_.store.db.read() as db:
            self.assertEqual(router_sequence.request_snapshot(db, request["decisionId"], 1), original_snapshot)
            self.assertEqual(router_sequence.dispatch(db, first["task"]["taskId"])["round"], 1)
            current_snapshot = router_sequence.request_snapshot(db, request["decisionId"], 2)
            self.assertEqual(current_snapshot["baseInput"]["task"],
                             original_snapshot["baseInput"]["task"])
            requested = json.loads(db.execute("SELECT requested_json FROM decision_requests WHERE decision_id=?",
                                             (request["decisionId"],)).fetchone()[0])
            for key in ("routerBuddyIds", "routerIdentities", "routerBuddyId", "routingMode",
                        "routerRetryIntervalSeconds", "modelResponseWaitSeconds",
                        "selectionRetryInspections", "routerCalled"):
                self.assertNotIn(key, requested)
            self.assertEqual(current_snapshot["facts"]["modelResponseWaitSeconds"],
                             current_snapshot["baseInput"]["modelResponseWaitSeconds"])
        second = self.next_claim(request)
        self.assertEqual([p["buddyId"] for p in frozen_input(self.board_, second["decisionInput"])["buddies"]], [A, C])
        self.assertNotEqual(second["task"]["taskId"], first["task"]["taskId"])
        with self.board_.store.db.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM workflow_runs").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT state FROM workflow_routes").fetchone()[0], "pending")
            events = [json.loads(r[0]) for r in db.execute("SELECT payload_json FROM events WHERE kind='decision.selection_rerouted'")]
            self.assertEqual(len(events), 1)
            self.assertNotIn("reason", events[0])
        self.report(second, self.answer(second, buddy_id=C))
        self.assertEqual(self.decision_row(request["decisionId"])["status"], "completed")
        self.assertEqual(self.decision_row(request["decisionId"])["buddyId"], C)

    def test_disabled_selected_buddy_reroutes_once(self):
        self.assert_retry("disabled", "disabled")

    def test_unavailable_selected_buddy_reroutes_once(self):
        self.assert_retry("unavailable", "unavailable")

    def test_excluded_selected_buddy_reroutes_once(self):
        self.assert_retry("excluded", "excluded by the user")

    def test_capability_loss_reroutes_once(self):
        self.assert_retry("capability", "missing a required task capability")

    def test_cooling_provider_reroutes_without_adopting_its_buddy(self):
        self.assert_retry("quota", "quota limits")

    def test_invalid_selection_with_unconfirmed_outer_stop_does_not_reroute(self):
        request, first = self.start(three=True, micro_task=True)
        self.invalidate(B, "disabled")
        response = self.report(first, self.answer(first, buddy_id=B), shutdown=False)
        self.assertFalse(response["committed"])
        self.assertEqual(response["attempt"]["executionState"], "finalizing")
        self.assertEqual(self.decision_row(request["decisionId"])["status"], "running")
        self.assertEqual(self.current_task(request["decisionId"]), first["task"]["taskId"])
        with self.board_.store.db.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM router_dispatches").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE kind='decision.selection_rerouted'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT shutdown_confirmed FROM attempts WHERE attempt_id=?",
                                        (first["attempt"]["attemptId"],)).fetchone()[0], 0)

    def test_second_invalid_selection_reaches_host_with_reason(self):
        request, first = self.start(three=True, micro_task=True)
        self.invalidate(B, "disabled")
        response = self.report(first, self.answer(first, buddy_id=B))
        self.assertIn("outcome", response["decision"], response["decision"])
        second = self.next_claim(request)
        self.invalidate(C, "excluded")
        response = self.report(second, self.answer(second, buddy_id=C))
        self.assertEqual(response["decision"]["status"], "needs-host", response)
        view = self.decision_row(request["decisionId"])
        self.assertEqual(view["reason"], {"code": "router-out-of-bounds", "params": {"bound": "excluded"}})
        self.assertEqual(view["routingBoundary"]["kind"], "routing-changed")
        self.assertEqual(view["routingBoundary"]["reason"], view["reason"])
        self.assertEqual([p["buddyId"] for p in view["routingBoundary"]["candidates"]], [A, C])
        self.assertEqual([t["taskId"] for t in view["routerTrials"] if t["attemptId"]], [second["task"]["taskId"]])
        with self.board_.store.db.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM router_dispatches").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT state FROM workflow_runs").fetchone()[0], "awaiting-host")

    def test_legal_answer_publishes_without_rerouting(self):
        request, first = self.start(three=True)
        self.report(first, self.answer(first, buddy_id=B))
        view = self.decision_row(request["decisionId"])
        self.assertEqual((view["status"], view["buddyId"]), ("completed", B))
        self.assertEqual(len(self.tasks()), 1)

    def test_empty_retry_keeps_the_triggering_bound_and_health_classification(self):
        request, first = self.start(three=True, micro_task=True)
        for buddy in (A, B, C):
            self.invalidate(buddy, "disabled")
        response = self.report(first, self.answer(first, buddy_id=B))
        self.assertTrue(response["committed"])
        view = self.board_.call("selection_get", {"decisionId": request["decisionId"], "includeAudit": True})["decision"]
        self.assertEqual(view["reason"], {"code":"router-out-of-bounds", "params":{"bound":"disabled"}})
        self.assertEqual(view["output"]["code"], "router-out-of-bounds")
        health = self.board_.store.decisions.health_summary()
        self.assertEqual(health["boundsRejectedCount"], 1)
        self.assertEqual(health["failureCount"], 0)

    def test_sole_candidate_after_retry_does_not_attribute_old_router_answer(self):
        request, first = self.start(three=True)
        self.invalidate(B, "disabled")
        self.invalidate(C, "disabled")
        response = self.report(first, self.answer(first, buddy_id=B))
        self.assertEqual(response["decision"]["status"], "completed")
        view = self.decision_row(request["decisionId"])
        self.assertEqual(view["buddyId"], A)
        self.assertIsNone(view["runId"])
        self.assertFalse(view["routerCalled"])
        self.assertIsNone(self.board_.store.decisions.health_summary()["lastSuccessDecisionId"])
        with self.board_.store.db.read() as db:
            attempt = db.execute("SELECT result_json,shutdown_confirmed FROM attempts WHERE attempt_id=?", (first["attempt"]["attemptId"],)).fetchone()
            self.assertEqual(json.loads(attempt[0])["result"]["decision"]["buddyId"], B)
            self.assertEqual(attempt[1], 1)

    def test_router_list_and_mode_change_during_call_apply_to_next_route(self):
        request, first = self.start(three=True)
        self.set_settings(ids=[C], mode="review", wait=90)
        self.report(first, self.answer(first, buddy_id=B))
        view = self.decision_row(request["decisionId"])
        self.assertEqual(view["status"], "completed")
        self.assertEqual(view["routerBuddyIds"], [A, B, C])
        self.assertEqual(view["routingMode"], "fast")

    def test_reroute_preflight_failure_clears_previous_round_dispatch_pointer(self):
        request, first = self.start(three=True, micro_task=True)
        # Invalidate B so publication triggers a reroute with 2 remaining candidates (A, C),
        # while removing all Routers from the configured list so round 2 preflight yields no buddy.
        self.invalidate(B, "disabled")
        self.set_settings(ids=[], mode="fast", wait=60)
        response = self.report(first, self.answer(first, buddy_id=B))
        self.assertEqual(response["decision"]["status"], "needs-host")
        view = self.board_.call("selection_get", {"decisionId": request["decisionId"], "includeAudit": True})["decision"]
        self.assertIsNone(view["runId"])
        self.assertEqual(view["routerTrials"], [])
        self.assertEqual(view["routerBuddyIds"], [])

    def test_router_out_of_bounds_preserves_not_an_active_domain_reason(self):
        self.set_settings(ids=[A], mode="fast", wait=60)
        request, first = self.start(three=False, micro_task=True)
        failed = {**self.answer(first, buddy_id=B), "status": "error",
                  "code": "router-out-of-bounds", "bound": "not-an-active-domain"}
        failed.pop("decision", None)
        response = self.report(first, failed)
        self.assertEqual(response["decision"]["status"], "needs-host")
        view = self.board_.call("selection_get", {"decisionId": request["decisionId"], "includeAudit": True})["decision"]
        self.assertEqual(view["reason"], {"code": "router-out-of-bounds", "params": {"bound": "not-an-active-domain"}})

    def _assert_forbidden_tool_checked(self, bad_code, *, succeeded):
        from blackboard.routing.fixtures.router_tool_receipt import claim_tool_receipt

        self.set_settings(ids=[A], mode="fast", wait=60)
        request, first = self.start(three=False, micro_task=True)
        forbidden = claim_tool_receipt(first, tool_calls=1, state_dir=self.board_.directory,
                                       decision_submission=False)
        payload = {
            **self.answer(first, buddy_id=B),
            **forbidden,
            "usage": {"elapsedMs": 100, "toolCalls": 1},
        }
        payload.pop("decisionCallId", None)
        if not succeeded:
            payload["status"] = "error"
            payload.pop("decision", None)
            if bad_code is None:
                payload.pop("code", None)
            else:
                payload["code"] = bad_code
        response = self.report(first, payload)
        self.assertEqual(response["decision"]["status"], "needs-host")
        view = self.board_.call("selection_get", {"decisionId": request["decisionId"], "includeAudit": True})["decision"]
        self.assertEqual(view["reason"]["code"], "router-tools-forbidden")

    def test_missing_failure_code_still_checks_tool_evidence(self):
        self._assert_forbidden_tool_checked(None, succeeded=False)

    def test_blank_failure_code_still_checks_tool_evidence(self):
        self._assert_forbidden_tool_checked("   ", succeeded=False)

    def test_missing_decision_call_id_preserves_forbidden_tool_priority(self):
        self._assert_forbidden_tool_checked(None, succeeded=True)


class CatalogAndPreferencePublicationTests(DecisionTestCase):
    def begin(self, board):
        self.seed(board)
        request = self.request(board)
        pass  # Admission is owned by the service.
        claim = admit_execution(board.client(), "n" * 32, task_id=request["runId"])["claim"]
        self.assertIsNotNone(claim)
        return request, claim

    def finish(self, board, request, claim):
        board.call('execution_result', {'attemptId': claim['attempt']['attemptId'], 'generation': claim['attempt']['generation'], 'nonce': 'n' * 32, 'status': 'ok', 'shutdownConfirmed': True, 'result': stopped_answer(claim, state_dir=board.directory)})
        view = self.decision(board, request["decisionId"])
        self.assertEqual((view["status"], view["buddyId"]), ("completed", BUDDY_ID))
        assert_frozen_dispatch(self, board, claim["decisionInput"], view["input"])

    def test_catalog_refresh_during_call_keeps_frozen_input_and_publishes(self):
        board = self.board()
        request, claim = self.begin(board)
        board.call("model_catalog_refresh", {})
        self.finish(board, request, claim)

    def test_unrelated_preference_during_call_keeps_frozen_input_and_publishes(self):
        board = self.board()
        request, claim = self.begin(board)
        self.publish_user_patch(board, request_id="prefer", command_id="prefer",
            preferenceChanges=[{"buddyId": BUDDY_ID, "mode": "prefer", "note": "Soft preference"}])
        self.finish(board, request, claim)
