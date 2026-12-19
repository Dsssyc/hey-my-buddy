"""Provider cooldown state and transparent pre-model rejection rerouting."""
from datetime import datetime, timedelta
import json
import unittest
from unittest.mock import patch

from hey_my_buddy.blackboard.routing import cooling
from blackboard.quota_support import provider_state, seed_model_service
from hey_my_buddy.errors import BoardError
from support import FIXTURE_NODE_ID, catalog_buddy_id
from support import BoardTestCase, FakeClock, FIXTURE_CATALOG
from blackboard.tasks.test_workflow import WorkflowTestCase, NONCE

T0 = "2026-01-01T00:00:00.000Z"


def moment(seconds):
    value = datetime.fromisoformat(T0.replace("Z", "+00:00")) + timedelta(seconds=seconds)
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def failure(*, phase="before-model", reset=None, code="quota-exceeded"):
    native_code = {"overloaded": "serverOverloaded", "content-policy": "cyberPolicy"}.get(code, "usageLimitExceeded")
    return {"code": code, "nativeCode": native_code, "source": "synthetic/turn-error",
            "observedAt": T0, "resetsAt": reset, "rejectionPhase": phase}


class ProviderCoolingTests(BoardTestCase):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock(T0)
        self.board_ = self.board(clock=self.clock)
        with self.board_.store.db.write() as db:
            seed_model_service(db, "dsh", "fixture", "model")
        self.service = {"scope": "service", "groupId": None, "groupName": None, "model": "model"}

    def reject(self, *, provider="fixture", reset=None):
        with self.board_.store.db.write() as db:
            cooling.record_rejection(db, "dsh", provider, failure(reset=reset), now=self.clock())
            return provider_state(db, "dsh", provider)

    def test_backoff_counts_every_committed_rejection_and_caps_at_one_day(self):
        for count, seconds in enumerate((1800, 3600, 7200, 14400, 28800, 57600, 86400, 86400), 1):
            row = self.reject()
            self.assertEqual(row, {**self.service, "provider": "fixture", "consecutiveRejections": count,
                                   "coolingUntil": moment(seconds)})

    def test_future_reset_caps_cooling_and_past_reset_is_ignored(self):
        self.assertEqual(self.reject(reset=moment(60))["coolingUntil"], moment(60))
        self.assertEqual(self.reject(reset=moment(-1))["coolingUntil"], moment(3600))
        self.assertEqual(self.reject(reset=T0)["coolingUntil"], moment(7200))

    def test_manual_clear_and_expiry_keep_counts_and_allow_repeated_reads(self):
        self.reject()
        with self.board_.store.db.write() as db:
            self.assertEqual(cooling.clear_cooling(db, "dsh", "fixture"),
                             {"harness": "dsh", "provider": "fixture", "cleared": True})
            self.assertFalse(cooling.clear_cooling(db, "dsh", "fixture")["cleared"])
            self.assertEqual(provider_state(db, "dsh", "fixture"),
                             {**self.service, "provider": "fixture", "consecutiveRejections": 1, "coolingUntil": None})
        self.assertEqual(self.reject()["consecutiveRejections"], 2)
        self.clock.advance(3600)
        with self.board_.store.db.read() as db:
            for _ in range(2):
                self.assertIsNone(cooling.cooling(db, {"node_id": FIXTURE_NODE_ID, "harness": "dsh", "provider": "fixture", "model": "model"}, now=self.clock()))
            self.assertEqual(cooling.providers(db, "dsh")[0]["consecutiveRejections"], 2)

    def test_only_success_started_after_latest_rejection_clears_history(self):
        self.reject()
        with self.board_.store.db.write() as db:
            for started in (None, moment(-1), T0):
                cooling.clear_on_success(db, "dsh", "fixture", started_at=started)
                self.assertIsNotNone(provider_state(db, "dsh", "fixture"))
            cooling.clear_on_success(db, "dsh", "fixture", started_at=moment(0.001))
            self.assertIsNone(provider_state(db, "dsh", "fixture"))
        self.assertEqual(self.reject()["consecutiveRejections"], 1)

    def test_provider_selector_clears_group_once_and_standalone_cooling_together(self):
        from hey_my_buddy.blackboard.evaluation.user_policy import cooling_group_create

        with self.board_.store.db.write() as db:
            members = []
            for model in ("shared-a", "shared-b"):
                seed_model_service(db, "dsh", "fixture", model)
                members.append({"nodeId": FIXTURE_NODE_ID, "harness": "dsh", "provider": "fixture", "model": model})
            group_id = cooling_group_create(db, {"name": "Shared quota", "members": members})["groupId"]
            cooling.record_rejection(db, "dsh", "fixture", failure(), now=T0)
            items = cooling.providers(db, "dsh")
            self.assertEqual([(row["scope"], row["model"], row["groupId"]) for row in items],
                             [("service", "model", None), ("group", None, group_id)])
            self.assertEqual([(row["consecutiveRejections"], row["coolingUntil"]) for row in items],
                             [(1, moment(1800)), (1, moment(1800))])

        reply = self.board_.call("cooling_clear", {
            "requestId": "clear-provider", "harness": "dsh", "provider": "fixture",
        })
        self.assertTrue(reply["cleared"])
        with self.board_.store.db.write() as db:
            self.assertEqual([(row["consecutiveRejections"], row["coolingUntil"])
                              for row in cooling.providers(db, "dsh")], [(1, None), (1, None)])
            cooling.clear_on_success(db, "dsh", "fixture", model="shared-b", started_at=moment(1))
            [standalone] = cooling.providers(db, "dsh")
            self.assertEqual((standalone["scope"], standalone["consecutiveRejections"]), ("service", 1))

    def test_cooling_clear_receipt_replay_cannot_clear_a_new_rejection(self):
        self.reject()
        params = {"requestId": "clear-one", "harness": "dsh", "provider": "fixture"}
        first = self.board_.call("cooling_clear", params)
        self.assertEqual(first, {"harness": "dsh", "provider": "fixture", "cleared": True, "duplicate": False})
        self.reject()
        replay = self.board_.call("cooling_clear", params)
        self.assertEqual(replay, {**first, "duplicate": True})
        with self.board_.store.db.read() as db:
            self.assertIsNotNone(cooling.cooling(db, {"node_id": FIXTURE_NODE_ID, "harness": "dsh", "provider": "fixture", "model": "model"}, now=T0))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE kind='cooling.clear'").fetchone()[0], 1)
        with self.assertRaises(BoardError) as conflict:
            self.board_.call("cooling_clear", {**params, "provider": "other"})
        self.assertEqual(conflict.exception.code, "CONFLICT")
        self.assertTrue(self.board_.call("cooling_clear", {**params, "requestId": "clear-two"})["cleared"])

    def test_cooling_clear_absent_or_cleared_provider_and_validation(self):
        params = {"requestId": "clear-absent", "harness": "dsh", "provider": "fixture"}
        self.assertFalse(self.board_.call("cooling_clear", params)["cleared"])
        for invalid, code in (({"provider": ""}, "INVALID_ARGUMENT"),
                              ({"harness": "unknown"}, "INVALID_ARGUMENT"),
                              ({"other": "field"}, "INVALID_ARGUMENT")):
            with self.subTest(invalid=invalid), self.assertRaises(BoardError) as caught:
                self.board_.call("cooling_clear", {**params, **invalid})
            self.assertEqual(caught.exception.code, code)

    def test_console_clear_keeps_its_existing_write_authority(self):
        self.reject()
        params = {"requestId": "console-clear", "harness": "dsh", "provider": "fixture"}
        self.assertTrue(self.board_.console_call("cooling_clear", params)["cleared"])


class CoolingWorkflowTests(WorkflowTestCase):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock(T0)
        self.identities = [{"harness": "dsh", "provider": "cooling-shared" if name in ("a", "b") else "cooling-" + name,
                            "model": "model-" + name, "effort": "off"} for name in ("a", "b", "c")]
        self.ids = [catalog_buddy_id(":".join(item[key] for key in ("harness", "provider", "model", "effort")))
                    for item in self.identities]
        self.catalog_fixture({**FIXTURE_CATALOG, "providers": [
            {"harness": "dsh", "provider": provider, "efforts": ["off"],
             "models": [{"id": item["model"], "name": item["model"]} for item in identities]}
            for provider, identities in (("cooling-shared", self.identities[:2]), ("cooling-c", self.identities[2:]))]})
        self.board_ = self.board(clock=self.clock)
        self.board_.evaluation._clock = self.clock
        self.board_.call("model_catalog_refresh", {})
        self.enable(0)

    def enable(self, index):
        self.board_.console_call("user_policy_publish", {"commandId": "enable-" + str(index),
            "buddySettings": [{"buddyId": self.ids[index], "enabled": True}],
            "configuration": {"routerBuddyIds": [], "defaultRoutingMode": "review"}})

    def routed(self, *, explicit=False):
        return self.submit(self.board_, request_id="routed", task="synthetic quota failover",
                           cwd=str(self.workdir()), kind="existing", access="write",
                           buddy=self.identities[0] if explicit else "route")

    def reject_turn(self, claimed, *, phase="before-model", shutdown=True, code="quota-exceeded"):
        result = {"code": "harness-error", "providerRejection": failure(phase=phase, code=code)}
        attempt = claimed["claim"]["attempt"]
        return self.board_.call("execution_result", {"attemptId": attempt["attemptId"],
            "generation": attempt["generation"], "nonce": NONCE, "status": "failed", "result": result,
            "shutdownConfirmed": shutdown, "exitCode": 1})

    def test_rejected_a_reroutes_to_b_in_same_run_and_success_has_no_old_failure(self):
        run = self.routed()
        first_decision = run["routing"]["decisionId"]
        first = self.claim(self.board_, run_id=run["runId"])
        self.enable(1)
        settled = self.reject_turn(first)
        self.assertTrue(settled["workflow"]["autoContinued"])
        with self.assertRaises(BoardError) as caught:
            self.reject_turn(first)
        self.assertEqual(caught.exception.code, "ATTEMPT_FINISHED")
        with self.board_.store.db.read() as db:
            self.assertEqual(provider_state(db, "dsh", self.identities[0]["provider"])["consecutiveRejections"], 1)
            self.assertEqual(db.execute("SELECT state FROM agent_credentials WHERE attempt_id=?",
                                        (first["claim"]["attempt"]["attemptId"],)).fetchone()[0], "revoked")
        after = self.board_.call("workflow_get", {"runId": run["runId"]})
        self.assertEqual(after["state"], "executing")
        self.assertEqual(after["buddy"], {"nodeId": FIXTURE_NODE_ID, "nodeAlias": "local", **self.identities[1], "alias": None})
        self.assertNotEqual(after["routing"]["decisionId"], first_decision)
        self.assertEqual(after["workspace"], run["workspace"])
        second = self.claim(self.board_, run_id=run["runId"])
        self.assertEqual(second["claim"]["turn"]["resumeMode"], "initial")
        self.assertEqual(second["claim"]["turn"]["turnIndex"], 2)
        self.assertIsNone(second["claim"]["turn"]["input"]["previousSessionId"])
        done = self.finish_turn(self.board_, second)
        self.assertEqual(done["task"]["state"], "completed")
        final = self.board_.call("workflow_get", {"runId": run["runId"], "includeAudit": True})
        self.assertEqual(final["state"], "delivered")
        self.assertNotIn("providerRejection", final)
        self.assertEqual(final["counts"]["turns"], 2)
        self.assertEqual([t["state"] for t in final["audit"]["turns"]], ["rejected", "returned"])
        timeline = self.board_.call("macro_task_timeline", {"macroTaskId": f"run:{run['runId']}"})
        execution_spans = [span for span in timeline["spans"] if span["kind"] == "execution"]
        self.assertEqual(len(execution_spans), 2)
        by_attempt = {span["attemptId"]: span for span in execution_spans}
        first_span = by_attempt[first["claim"]["attempt"]["attemptId"]]
        second_span = by_attempt[second["claim"]["attempt"]["attemptId"]]
        self.assertEqual((first_span["state"], second_span["state"]), ("rejected", "finished"))
        self.assertTrue(all(span["shutdownConfirmed"] and span["endAt"] for span in execution_spans))
        self.assertEqual((first_span["resultStatus"], second_span["resultStatus"]), ("failed", "ok"))
        with self.board_.store.db.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_credentials WHERE state='active'").fetchone()[0], 0)

    def test_multiple_initial_rejections_keep_unique_physical_indices(self):
        run = self.routed()
        first = self.claim(self.board_, run_id=run["runId"])
        self.enable(1)
        self.reject_turn(first)
        second = self.claim(self.board_, run_id=run["runId"])
        self.enable(2)
        self.reject_turn(second)
        third = self.claim(self.board_, run_id=run["runId"])
        self.assertEqual(third["claim"]["turn"]["turnIndex"], 3)
        self.assertEqual(third["claim"]["turn"]["resumeMode"], "initial")
        self.assertEqual(third["claim"]["turn"]["input"]["context"]["buddy"], {"nodeId": FIXTURE_NODE_ID, **self.identities[2]})
        self.finish_turn(self.board_, third)
        with self.board_.store.db.read() as db:
            self.assertEqual([row[0] for row in db.execute("SELECT turn_index FROM workflow_turns ORDER BY rowid")], [1, 2, 3])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM workflow_routes WHERE run_id=?", (run["runId"],)).fetchone()[0], 3)

    def assert_host_failure(self, *, phase="before-model", explicit=False,
                            code="quota-exceeded", shutdown=True, cancel=False):
        run = self.routed(explicit=explicit)
        turn = self.claim(self.board_, run_id=run["runId"])
        if cancel:
            with self.board_.store.db.write() as db:
                db.execute("UPDATE attempts SET cancel_requested_at=? WHERE attempt_id=?",
                           (T0, turn["claim"]["attempt"]["attemptId"]))
        settled = self.reject_turn(turn, phase=phase, code=code, shutdown=shutdown)
        self.assertFalse(settled["workflow"].get("autoContinued", False))
        self.assertEqual(settled["task"]["state"], "failed")
        self.assertEqual(self.board_.call("workflow_get", {"runId": run["runId"]})["state"], "failed")
        with self.board_.store.db.read() as db:
            state = provider_state(db, "dsh", self.identities[0]["provider"])
            self.assertEqual(state is not None, code == "quota-exceeded")
        return run

    def test_during_model_failure_stays_with_host(self):
        self.assert_host_failure(phase="during-model")

    def test_unknown_phase_stays_with_host(self):
        self.assert_host_failure(phase="unknown")

    def test_explicit_buddy_stays_with_host_and_shows_cooling(self):
        run = self.assert_host_failure(explicit=True)
        view = self.board_.call("workflow_get", {"runId": run["runId"]})
        self.assertEqual(view["buddy"], {"nodeId": FIXTURE_NODE_ID, "nodeAlias": "local", **self.identities[0], "alias": None})
        self.assertEqual(view["providerCooling"]["coolingUntil"], moment(1800))

    def test_rate_limit_is_not_a_quota_reroute_or_cooldown(self):
        self.assert_host_failure(code="rate-limited")

    def test_content_policy_stays_with_host_even_with_another_available_buddy(self):
        run = self.routed()
        first = self.claim(self.board_, run_id=run["runId"])
        self.enable(1)
        settled = self.reject_turn(first, code="content-policy")
        self.assertFalse(settled["workflow"].get("autoContinued", False))
        view = self.board_.call("workflow_get", {"runId": run["runId"]})
        self.assertEqual(view["state"], "failed")
        self.assertEqual(view["routing"]["decisionId"], run["routing"]["decisionId"])
        self.assertEqual(view["counts"]["turns"], 1)
        self.assertEqual(view["turns"][0]["providerRejection"], failure(code="content-policy"))

    def test_overload_reroutes_before_model_without_provider_cooling(self):
        run = self.routed()
        first = self.claim(self.board_, run_id=run["runId"])
        self.enable(1)
        settled = self.reject_turn(first, code="overloaded")
        self.assertTrue(settled["workflow"]["autoContinued"])
        current = self.board_.call("workflow_get", {"runId": run["runId"]})
        self.assertEqual(current["buddy"], {"nodeId": FIXTURE_NODE_ID, "nodeAlias": "local", **self.identities[1], "alias": None})
        self.assertEqual(current["workspace"], run["workspace"])
        self.assertEqual(current["turns"][0]["providerRejection"]["code"], "overloaded")
        self.assertEqual(current["routing"]["routingBasis"]["overloadedModelServices"], [{
            "nodeId": FIXTURE_NODE_ID, **{key: self.identities[0][key] for key in ("harness", "provider", "model")}, "nativeCode": "serverOverloaded",
            "turnId": first["claim"]["turn"]["turnId"]}])
        self.assertEqual(current["routing"]["routingBasis"]["excludedBuddies"], [])
        with self.board_.store.db.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM model_service_cooling").fetchone()[0], 0)
            event = json.loads(db.execute("SELECT payload_json FROM events WHERE kind='workflow.auto_continued'").fetchone()[0])
            self.assertEqual(event["reason"], "overloaded")
        second = self.claim(self.board_, run_id=run["runId"])
        self.assertEqual(second["claim"]["turn"]["resumeMode"], "initial")
        self.finish_turn(self.board_, second)
        delivered = self.board_.call("workflow_get", {"runId": run["runId"]})
        self.assertNotIn("providerRejection", delivered)
        pending = self.continue_run(self.board_, delivered, buddy="route")
        self.board_.store.workflow.prepare_continuation_workspace({"runId": pending["runId"]})
        after = self.board_.call("workflow_get", {"runId": run["runId"]})
        self.assertEqual(after["routing"]["routingBasis"]["overloadedModelServices"], [])
        self.assertEqual(after["routing"]["routingBasis"]["candidateCount"], 2)

    def test_all_overloaded_services_reach_host_instead_of_routing_in_a_loop(self):
        run = self.routed()
        for index in range(3):
            turn = self.claim(self.board_, run_id=run["runId"])
            if index < 2:
                self.enable(index + 1)
            self.reject_turn(turn, code="overloaded")
        current = self.board_.call("workflow_get", {"runId": run["runId"]})
        self.assertEqual(current["routing"]["status"], "needs-host")
        basis = current["routing"]["routingBasis"]
        self.assertEqual((basis["candidateCount"], len(basis["overloadedModelServices"]), len(basis["coolingBuddies"])), (0, 3, 0))
        self.assertEqual(basis["excludedBuddies"], [])

    def test_during_model_overload_is_visible_and_manual_reroute_excludes_all_efforts(self):
        run = self.assert_host_failure(phase="during-model", code="overloaded")
        failed = self.board_.call("workflow_get", {"runId": run["runId"]})
        self.assertEqual(failed["providerRejection"]["code"], "overloaded")
        self.assertEqual(failed["providerRejection"]["nativeCode"], "serverOverloaded")
        provider = self.identities[0]["provider"]
        self.catalog_fixture({**FIXTURE_CATALOG, "providers": [{"harness": "dsh", "provider": provider,
            "efforts": ["off", "max"], "models": [{"id": self.identities[0]["model"]}, {"id": "spare"}]}]})
        self.board_.call("model_catalog_refresh", {})
        extra = [catalog_buddy_id(f"dsh:{provider}:{model}:{effort}")
                 for model, effort in ((self.identities[0]["model"], "max"), ("spare", "off"))]
        self.board_.console_call("user_policy_publish", {"commandId": "enable-extra",
            "buddySettings": [{"buddyId": buddy_id, "enabled": True} for buddy_id in extra],
            "preferenceChanges": [{"buddyId": self.ids[0], "mode": "exclude", "note": "also excluded by user"}]})
        pending = self.continue_run(self.board_, failed, buddy="route")
        self.board_.store.workflow.prepare_continuation_workspace({"runId": pending["runId"]})
        current = self.board_.call("workflow_get", {"runId": run["runId"]})
        self.assertEqual(current["buddy"], {"nodeId": FIXTURE_NODE_ID, "nodeAlias": "local", **self.identities[0], "model": "spare", "alias": None})
        basis = current["routing"]["routingBasis"]
        excluded = basis["overloadedModelServices"]
        self.assertEqual(len(excluded), 1)
        self.assertNotIn("effort", excluded[0])
        self.assertEqual(basis["excludedBuddies"], [{"buddyId": self.ids[0], "nodeId": FIXTURE_NODE_ID, **self.identities[0], "note": "also excluded by user"}])
        from hey_my_buddy.blackboard.routing.candidate import candidate_bound
        with self.board_.store.db.read() as db:
            from hey_my_buddy.blackboard.catalog import buddy_state
            other_harness = buddy_state.get(db, self.ids[0])
            other_harness["harness"] = "codex"
            self.assertIsNone(candidate_bound(db, other_harness, {"routingBasis": {"overloadedModelServices": excluded}}, T0,
                                             require_health=False, apply_preferences=False, check_cooling=False))
        # A fresh request has no task-local exclusion, even on the same provider.
        fresh = self.board_.store.decisions.request_select({"requestId": "fresh-request", "task": "choose",
                                                            "expectedSeconds": 1800})
        fresh_basis = self.board_.call("selection_get", {"decisionId": fresh["decisionId"]})["decision"]["routingBasis"]
        self.assertEqual((fresh_basis["candidateCount"], len(fresh_basis["excludedBuddies"])), (2, 1))
        self.assertEqual(fresh_basis["overloadedModelServices"], [])

    def test_overload_does_not_override_explicit_buddy(self):
        self.assert_host_failure(code="overloaded", explicit=True)

    def test_overload_with_unknown_phase_stays_with_host(self):
        self.assert_host_failure(code="overloaded", phase="unknown")

    def test_cancelled_overload_does_not_reroute(self):
        self.assert_host_failure(code="overloaded", cancel=True)

    def test_unconfirmed_stop_retains_the_turn_without_publishing_cooling(self):
        run = self.routed()
        turn = self.claim(self.board_, run_id=run["runId"])
        received = self.reject_turn(turn, shutdown=False)
        self.assertFalse(received["committed"])
        self.assertEqual(received["attempt"]["executionState"], "finalizing")
        self.assertEqual(self.board_.call("workflow_get", {"runId": run["runId"]})["state"], "executing")
        with self.board_.store.db.read() as db:
            self.assertIsNone(provider_state(db, "dsh", self.identities[0]["provider"]))

    def test_cancelled_attempt_does_not_reroute(self):
        self.assert_host_failure(cancel=True)

    def test_continuation_requeues_exact_input_and_workspace(self):
        run = self.routed()
        first = self.claim(self.board_, run_id=run["runId"])
        self.finish_turn(self.board_, first)
        delivered = self.board_.call("workflow_get", {"runId": run["runId"]})
        self.continue_run(self.board_, delivered, input="Continue the exact Host request", note="keep this note")
        rejected = self.claim(self.board_, run_id=run["runId"])
        before_input = rejected["claim"]["turn"]["input"]
        with self.board_.store.db.read() as db:
            before = dict(db.execute("SELECT * FROM workflow_continuations WHERE turn_id=?",
                                    (before_input["turnId"],)).fetchone())
        self.enable(1)
        self.reject_turn(rejected)
        with self.board_.store.db.read() as db:
            queued = dict(db.execute("SELECT * FROM workflow_continuations WHERE continuation_id=?",
                                    (before["continuation_id"],)).fetchone())
            self.assertEqual(queued, {**before, "state": "queued", "attempt_id": None,
                                      "turn_id": None, "consumed_at": None})
            self.assertEqual(db.execute("SELECT continuation_count FROM workflow_runs WHERE run_id=?",
                                        (run["runId"],)).fetchone()[0], 1)
        resumed = self.claim(self.board_, run_id=run["runId"])
        after_input = resumed["claim"]["turn"]["input"]
        self.assertEqual(after_input["executionWorkspace"], before_input["executionWorkspace"])
        self.assertEqual(after_input["context"]["continuation"], before_input["context"]["continuation"])
        self.assertEqual(after_input["context"]["lastCheckpoint"]["turnId"], first["claim"]["turn"]["turnId"])
        self.assertEqual(after_input["previousSessionId"], "sess-1")
        self.assertEqual(after_input["resumeMode"], "reconstructed-new-session")
        self.finish_turn(self.board_, resumed)

    def test_all_cooling_freezes_every_exclusion_and_earliest_time(self):
        self.enable(1)
        self.enable(2)
        with self.board_.store.db.write() as db:
            for index, identity in enumerate(self.identities):
                cooling.record_rejection(db, "dsh", identity["provider"], failure(reset=moment(300 - index * 60)), model=identity["model"], now=T0)
        selected = self.board_.store.decisions.request_select({"requestId": "all-cooling", "task": "choose",
                                                               "expectedSeconds": 1800})
        view = self.board_.call("selection_get", {"decisionId": selected["decisionId"]})["decision"]
        self.assertEqual(view["status"], "needs-host")
        self.assertEqual(view["reason"], {"code": "all-candidates-cooling", "params": {"retryAt": moment(180)}})
        self.assertEqual(len(view["routingBasis"]["coolingBuddies"]), 3)
        self.assertEqual(view["routingBasis"]["coolingBuddies"][0]["coolingUntil"], moment(300))
        self.assertNotIn("quotaRetryBuddyIds", view["routingBasis"])


if __name__ == "__main__":
    unittest.main()
