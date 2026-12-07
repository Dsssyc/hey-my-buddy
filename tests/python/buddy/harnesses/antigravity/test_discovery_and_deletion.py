"""Model-free catalog discovery and user-store session deletion over the fake ``agy``.

Discovery is one ``initialize`` + ``session/new`` + ``session/close`` handshake: the session's
own answer carries the account's model selectors, its runnable models and its subscription
tier, so nothing else is read. Deletion is one ``agy conversations clean --yes <id...>``
invocation whose stop evidence the shared bounded probe owns (Antigravity CLI 1.5.22).
"""
from __future__ import annotations

import unittest
from unittest import mock

from buddy.harnesses.antigravity.support import AntigravityRunCase
from hey_my_buddy.buddy.harnesses import discovery
from hey_my_buddy.buddy.harnesses.antigravity import native_run
from hey_my_buddy.buddy.harnesses.antigravity.protocol import NativeError
from hey_my_buddy.blackboard.catalog.catalog import canonical_payload
from hey_my_buddy.paths import native_path
from hey_my_buddy.protocol.owned_process import check_windows_command_line

LEVELS = ["low", "medium", "high", "xhigh"]


def probing(code, output: bytes, stopped: bool):
    """A stand-in for the shared probe that keeps its receipt contract: ``owned[0]``."""
    def probe(_command, _environment, *, deadline=None, cwd=None, owned=None):
        if owned is not None:
            owned[:] = [{"created": True, "shutdown": stopped, "exit_code": None if stopped else 1}]
        return code, output
    return probe


class DiscoveryTests(AntigravityRunCase):
    def setUp(self):
        super().setUp()
        self.discovery_runs = 0

    def discover(self):
        self.discovery_runs += 1
        invocation_root = self.base / f"discovery-{self.discovery_runs}"
        return native_run.run_discovery(cwd=str(self.cwd), invocation_root=invocation_root,
                                        native_root=self.root, timeout_seconds=60, cancelled=lambda: False)

    def test_discovery_is_one_model_free_handshake_over_the_sessions_own_answer(self):
        self.login()
        catalog = self.discover()
        self.assertEqual((catalog["source"], catalog["harness"], catalog["harnessVersion"]),
                         ("antigravity-acp-session-new", "antigravity", "1.5.22"))
        self.assertEqual(len(catalog["providers"]), 1)
        provider = catalog["providers"][0]
        self.assertEqual((provider["provider"], provider["harness"]), ("antigravity", "antigravity"))
        # Each model's efforts are the account's ``{model}-{effort}`` rows; a fixed-tier model
        # is catalogued as ``default`` and no thought level is ever sent for it.
        self.assertEqual({model["id"]: model["efforts"] for model in provider["models"]}, {
            "gemini-4-hydrogen": LEVELS, "gemini-4-pro": LEVELS, "gemini-pro-orchestrator": ["default"]})
        # A row is ``{"modelId", "name"}`` and nothing else: no window or modality is invented.
        orchestrator = next(model for model in provider["models"] if model["id"] == "gemini-pro-orchestrator")
        self.assertEqual((orchestrator["name"], orchestrator["contextWindow"], orchestrator["available"],
                          orchestrator["inputModalities"]), ("Gemini Pro Orchestrator", None, True, []))
        hydrogen = next(model for model in provider["models"] if model["id"] == "gemini-4-hydrogen")
        self.assertEqual(hydrogen["name"], "Gemini 4 Hydrogen")
        self.assertEqual(provider["efforts"], [*LEVELS, "default"])
        # The account's one subscription is the billing label of its one provider.
        self.assertEqual(provider["billing"], {
            "kind": "subscription", "source": "antigravity/acp-session-meta",
            "observedAt": provider["billing"]["observedAt"]})
        self.assertNotIn("billingByProvider", catalog)
        self.assertEqual(catalog["discoveries"], [{"harness": "antigravity", "status": "complete",
                                                   "accountStatus": "confirmed"}])
        self.assertEqual(catalog["warnings"], [])
        self.assertEqual(self.methods(run=0), ["initialize", "session/new", "session/close"])
        self.assertEqual(self.agent_events("launch-face", run=0)[0]["flags"], [])
        self.assertEqual(self.agent_events("turn-start", run=0), [])
        # Discovery cleans up its own ephemeral conversation so refreshes leave no orphans.
        self.assertEqual(len(self.agent_events("conversations-clean", run=-1)), 1)
        self.assertEqual(sorted(path.name for path in (self.store / "conversations").iterdir()), [])
        # The receipt is the shape the catalog admits.
        self.assertEqual(canonical_payload(catalog)["providers"][0]["provider"], "antigravity")

    def test_the_model_rows_are_read_by_their_model_id_alone(self):
        """``models.availableModels`` rows are ``{"modelId": ..., "name": ...}`` (CLI 1.5.22)."""
        snapshot = {"configOptions": [
            {"id": "model", "options": [{"value": "gemini-4-pro", "name": "Gemini 4 Pro"}]},
            {"id": "thought_level", "options": [{"value": level} for level in LEVELS]}],
            "models": {"availableModels": [
                {"modelId": "gemini-4-pro-high", "name": "Gemini 4 Pro (High)"},
                {"modelId": "gemini-4-pro-low", "name": "Gemini 4 Pro (Low)"}]}}
        catalog = native_run._catalog(snapshot, "1.5.22")
        self.assertEqual([(model["id"], model["name"], model["efforts"]) for model in catalog["providers"][0]["models"]],
                         [("gemini-4-pro", "Gemini 4 Pro", ["low", "high"])])
        self.assertEqual(catalog["discoveries"][0]["status"], "complete")
        # The same rows keyed any other way are not a reading of no models: the list stays unknown.
        other = {**snapshot, "models": {"availableModels": [
            {"id": "gemini-4-pro-high", "name": "Gemini 4 Pro (High)"},
            {"id": "gemini-4-pro-low", "name": "Gemini 4 Pro (Low)"}]}}
        unread = native_run._catalog(other, "1.5.22")
        self.assertEqual((unread["providers"], unread["discoveries"][0]["status"],
                          unread["discoveries"][0]["reason"]["code"]),
                         ([], "unknown", "model-list-shape-unreadable"))

    def test_a_model_list_the_session_cannot_read_stays_unknown(self):
        self.login()
        self.extra_agent_args = ["--fact-case", "catalog-unreadable"]
        catalog = self.discover()
        self.assertEqual(catalog["providers"], [])
        self.assertEqual(catalog["discoveries"][0]["status"], "unknown")
        self.assertEqual(catalog["discoveries"][0]["reason"]["code"], "model-list-shape-unreadable")
        self.assertEqual(self.methods(run=0), ["initialize", "session/new", "session/close"])
        self.assertEqual(sorted(path.name for path in (self.store / "conversations").iterdir()), [])

    def test_without_a_login_the_reading_stays_unknown_and_names_the_login(self):
        catalog = self.discover()
        # Nothing is read or invented: no provider, no model, no tier, no account fact.
        self.assertEqual(catalog["providers"], [])
        self.assertEqual(catalog["discoveries"], [{
            "harness": "antigravity", "status": "unknown", "accountStatus": "unknown",
            "reason": {"code": "harness.login-required", "params": {"operation": "discover"}}}])
        # The session was refused with the agent's own authentication error and nothing ran.
        self.assertEqual(self.methods(), ["initialize", "session/new"])
        self.assertEqual(self.agent_events("turn-start"), [])
        # The receipt is the shape the catalog admits.
        admitted = canonical_payload(catalog)["discoveries"][0]
        self.assertEqual((admitted["status"], admitted["reason"]["code"]), ("unknown", "harness.login-required"))

    def test_unmatched_available_model_rows_keep_catalog_unknown(self):
        for options in ([], [{"id": "model", "options": [{"value": "unlisted"}]}]):
            with self.subTest(options=options):
                snapshot = {"configOptions": options, "models": {"availableModels": [{"modelId": "listed"}]}}
                catalog = native_run._catalog(snapshot, "1.5.22")
                self.assertEqual(catalog["providers"], [])
                self.assertEqual(catalog["discoveries"][0]["status"], "unknown")

    def test_close_failure_still_removes_the_discovery_conversation(self):
        self.login()
        self.extra_agent_args = ["--fact-case", "close-refused"]
        with self.assertRaises(NativeError) as caught:
            self.discover()
        self.assertEqual(caught.exception.code, "session-close-unconfirmed")
        self.assertIs(caught.exception.discovery_shutdown_confirmed, True)
        cleanup = self.agent_events("conversations-clean")[0]["argv"]
        self.assertEqual(cleanup, ["--yes", "--", self.agent_events("session-new", run=0)[0]["sessionId"]])
        self.assertEqual(list((self.store / "conversations").iterdir()), [])

    def test_discovery_requires_confirmed_cleanup_stop_but_can_keep_a_valid_read(self):
        self.login()
        real_probe = discovery.probe

        def patch_cleanup(code, stopped):
            cleanup = probing(code, b"", stopped)

            def probe(command, environment, **kwargs):
                if command[-5:-1] == ["conversations", "clean", "--yes", "--"]:
                    return cleanup(command, environment, **kwargs)
                return real_probe(command, environment, **kwargs)

            return mock.patch.object(discovery, "probe", side_effect=probe)

        with patch_cleanup("exit-1", True):
            self.assertEqual(self.discover()["discoveries"][0]["status"], "complete")
        for fact_case, reason in (([], "native-shutdown-failed"),
                                  (["--fact-case", "close-refused"], "session-close-unconfirmed")):
            with self.subTest(reason=reason):
                self.extra_agent_args = fact_case
                with patch_cleanup("shutdown-unverified", False):
                    with self.assertRaises(NativeError) as caught:
                        self.discover()
                self.assertEqual(caught.exception.code, reason)
                self.assertIs(caught.exception.discovery_shutdown_confirmed, False)

    def test_discovery_leaves_stdout_to_the_connection_shutdown(self):
        client = mock.Mock()
        client.initialize.return_value = {}
        client.new_session.return_value = {"sessionId": "conversation"}
        client.shutdown.return_value = {"shutdownConfirmed": True}
        client.process.returncode = 0
        with mock.patch.object(native_run, "_launch_agent", return_value=client), \
                mock.patch.object(native_run, "_clean_ephemeral_session", return_value=True):
            self.discover()
        client.shutdown.assert_called_once()
        client.process.stdout.close.assert_not_called()

    def test_a_missing_command_refuses_before_any_handshake(self):
        self.login()
        with mock.patch.object(native_run, "launch_for", side_effect=discovery.EntryUnavailable("not-found")):
            with self.assertRaises(NativeError) as caught:
                self.discover()
        self.assertEqual(caught.exception.code, "harness-unavailable")


class SessionDeletionTests(AntigravityRunCase):
    def conversations(self, *ids):
        native_path(self.store / "conversations").mkdir(mode=0o700, parents=True, exist_ok=True)
        for session_id in ids:
            native_path(self.store / "conversations" / f"{session_id}.json").write_text("{}\n", encoding="utf-8")

    def delete(self, ids):
        return native_run.run_delete_sessions(session_ids=ids, cwd=str(self.cwd),
                                               invocation_root=self.base / "deletion", native_root=self.root,
                                               timeout_seconds=60, cancelled=lambda: False)

    def cleans(self):
        return [row["argv"] for row in self.agent_events("conversations-clean")]

    def test_every_id_goes_into_one_invocation_with_yes_before_them_all(self):
        self.conversations("conv-a", "conv-b", "-conv-c")
        self.assertEqual(self.delete(["conv-a", "conv-b", "-conv-c"]),
                         {"conv-a": "deleted", "conv-b": "deleted", "-conv-c": "deleted"})
        self.assertEqual(self.cleans(), [["--yes", "--", "conv-a", "conv-b", "-conv-c"]])
        self.assertEqual(sorted(path.name for path in (self.store / "conversations").iterdir()), [])
        # The command prefix is the selected one; the driver appends the subcommand after it.
        self.assertEqual(len(self.launches), 1)
        self.assertNotIn("conversations", self.launches[0]["argv"])
        self.assertNotIn("acp", self.launches[0]["argv"])
        self.assertEqual(self.agent_events("turn-start"), [])

    def test_an_absent_conversation_is_already_gone_and_the_rest_are_settled_one_by_one(self):
        # One invocation for all; a nonzero exit naming the absent id, then one per remaining id.
        # Whichever way the command treats the mix, no receipt claims a deletion it did not see.
        self.conversations("conv-kept")
        self.extra_agent_args = ["--clean-validate-first"]
        self.assertEqual(self.delete(["conv-kept", "conv-gone"]),
                         {"conv-kept": "deleted", "conv-gone": "already-gone"})
        self.assertEqual(self.cleans(), [["--yes", "--", "conv-kept", "conv-gone"], ["--yes", "--", "conv-kept"]])
        self.assertEqual(sorted(path.name for path in (self.store / "conversations").iterdir()), [])
        self.conversations("conv-kept")
        self.extra_agent_args = []
        self.assertEqual(self.delete(["conv-kept", "conv-gone"]),
                         {"conv-kept": "already-gone", "conv-gone": "already-gone"})
        self.assertEqual(self.cleans(), [["--yes", "--", "conv-kept", "conv-gone"], ["--yes", "--", "conv-kept"]])
        self.assertEqual(sorted(path.name for path in (self.store / "conversations").iterdir()), [])

    def test_utf16_argv_batches_keep_a_partial_miss_local_to_its_batch(self):
        ids = ["-missing", *[f"{index}-" + "💡" * 225 for index in range(75)]]
        runs = []

        def clean(argv, _environment, *, deadline, cwd, owned):
            check_windows_command_line(argv, windows=True)
            start = argv.index("conversations")
            self.assertEqual(argv[start:start + 4], ["conversations", "clean", "--yes", "--"])
            targets = argv[start + 4:]
            runs.append(targets)
            owned[:] = [{"shutdown": True}]
            if "-missing" in targets:
                return 1, b'Error: conversation "-missing" not found'
            return None, b""

        with mock.patch.object(discovery, "probe", side_effect=clean):
            result = self.delete(ids)
        self.assertEqual(result, {**dict.fromkeys(ids[1:], "deleted"), "-missing": "already-gone"})
        first, rest = runs[0], runs[-1]
        self.assertGreater(len(rest), 1)
        self.assertEqual(first + rest, ids)
        self.assertEqual(runs[1:-1], [[session_id] for session_id in first[1:]])

    def test_nothing_is_launched_for_an_empty_list_and_an_id_is_listed_once(self):
        self.assertEqual(self.delete([]), {})
        self.assertEqual(self.launches, [])
        self.conversations("conv-x")
        self.assertEqual(self.delete(["conv-x", "conv-x"]), {"conv-x": "deleted"})
        self.assertEqual(self.cleans(), [["--yes", "--", "conv-x"]])

    def test_an_unconfirmed_stop_fails_the_deletion_with_its_evidence(self):
        self.conversations("conv-x")
        with mock.patch.object(discovery, "probe", side_effect=probing("shutdown-unverified", b"", False)):
            with self.assertRaises(NativeError) as caught:
                self.delete(["conv-x"])
        self.assertEqual(caught.exception.code, "native-shutdown-failed")
        self.assertIs(caught.exception.discovery_shutdown_confirmed, False)
        self.assertTrue(native_path(self.store / "conversations" / "conv-x.json").is_file())

    def test_a_failure_that_names_no_conversation_is_not_interpreted_as_a_deletion(self):
        self.conversations("conv-x")
        for code, output, reason in (("probe-failed", b"Error: permission denied\n", "native-rpc-error"),
                                     ("timeout", b"", "deadline"),
                                     ({"code": "harness.command-line-too-long", "params": {}}, b"", "native-rpc-error")):
            with self.subTest(code=code):
                with mock.patch.object(discovery, "probe", side_effect=probing(code, output, True)):
                    with self.assertRaises(NativeError) as caught:
                        self.delete(["conv-x"])
                self.assertEqual(caught.exception.code, reason)
                self.assertIs(caught.exception.discovery_shutdown_confirmed, True)
        self.assertTrue(native_path(self.store / "conversations" / "conv-x.json").is_file())

    def test_a_cancelled_deletion_refuses_before_the_command(self):
        self.conversations("conv-x")
        with self.assertRaises(NativeError) as caught:
            native_run.run_delete_sessions(session_ids=["conv-x"], cwd=str(self.cwd),
                                           invocation_root=self.base / "deletion", native_root=self.root,
                                           timeout_seconds=60, cancelled=lambda: True)
        self.assertEqual(caught.exception.code, "cancelled")
        self.assertIs(caught.exception.discovery_shutdown_confirmed, True)
        self.assertEqual(self.cleans(), [])


if __name__ == "__main__":
    unittest.main()
