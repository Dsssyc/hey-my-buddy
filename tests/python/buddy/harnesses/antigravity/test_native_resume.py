"""Interrupted turns, native resume and the binding that makes it eligible.

A cancelled turn is acknowledged as ``interrupted``; a later attempt resumes the exact
session across processes with this attempt's own mounts (``session/resume``, Antigravity CLI
1.5.22), and a session the user deleted, or a missing or foreign binding, ends the turn
honestly without a new-session fallback.
"""
from __future__ import annotations

import hashlib
import json
import threading
import unittest
from pathlib import Path
from unittest import mock

from buddy.harnesses.antigravity.support import AntigravityRunCase
from hey_my_buddy.buddy.harnesses.acp import AcpClient
from hey_my_buddy.buddy.harnesses.antigravity import native_run
from hey_my_buddy.buddy.harnesses.run_contract import RunContinuation
from hey_my_buddy.paths import native_path
from hey_my_buddy.private_dirs import attempt_root
from hey_my_buddy.buddy.roles.run_observers import worker_observer


def read(path: Path):
    return json.loads(native_path(path).read_text(encoding="utf-8"))


class NativeResumeTests(AntigravityRunCase):
    def setUp(self):
        super().setUp()
        self.login()

    def binding_path(self, request, session_id):
        return Path(request.private_state.native_root) / (hashlib.sha256(session_id.encode()).hexdigest() + ".json")

    def checkpoint(self, request):
        return read(attempt_root(Path(request.private_state.state_dir), "antigravity", "task",
                                 request.identity.attempt_id) / "native-checkpoint.json")

    def cancel(self):
        """Run a hanging command, cancel it through the owner's flag, and return the result."""
        self.scenario = "cancel"
        request, bound, _mount = self.worker_request()
        stop = threading.Event()
        results: list = []
        thread = threading.Thread(target=lambda: results.append(native_run.run(
            request, observer=worker_observer, services=bound.services, cancelled=stop.is_set)))
        thread.start()
        self.assertIsNotNone(self.wait_for(lambda: self.agent_events("hanging-prompt")), "the command never ran")
        stop.set()
        thread.join(timeout=90)
        self.assertFalse(thread.is_alive(), "the cancelled turn did not settle")
        return request, results[0]

    def resume(self, previous, **kwargs):
        self.scenario = "completed"
        return self.worker_request(continuation=RunContinuation(mode="native-session", previous_session_id=previous),
                                   **kwargs)

    def test_a_cancelled_turn_is_acknowledged_and_keeps_its_session_resumable(self):
        request, result = self.cancel()
        self.assertEqual((result.end.status, result.end.reason_code), ("cancelled", "native-cancelled"))
        self.assertIs(result.model_responded, True)
        self.assertIs(result.native_request_sent, True)
        self.assertIsNone(result.value)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")
        self.assertEqual(result.stop_evidence.interrupt.requested, True)
        self.assertEqual(result.stop_evidence.interrupt.basis, "session-cancel-notification")
        # The cancel notification went out once and the session was closed afterwards.
        self.assertEqual(len(self.agent_events("cancel-received")), 1)
        self.assertEqual(self.methods()[-1], "session/close")
        session_id = result.native_identity.session_id
        checkpoint = self.checkpoint(request)
        self.assertEqual((checkpoint["sessionId"], checkpoint["nativeTurnStatus"], checkpoint["bindingSaved"],
                          checkpoint["nativeTurnStarted"]), (session_id, "interrupted", True, True))
        self.assertEqual(read(self.binding_path(request, session_id)), {
            "taskId": "task", "sessionId": session_id, "cwd": str(self.cwd),
            "buddy": {"provider": "antigravity", "model": "gemini-4-pro", "effort": "high"}})
        self.assertIs(result.continuation.resumable, True)
        # The partial usage of the cancelled prompt is kept and marked partial.
        self.assertEqual(result.usage.value["nativeRecords"], 1)
        self.assertEqual(result.usage.value["completeness"], "partial")
        facts = native_run.session_facts(Path(request.private_state.native_root), session_id)
        self.assertEqual((facts["storageOwner"], facts["bindingPresent"]), ("harness-user-store", True))
        self.assertEqual(native_run.session_facts(Path(request.private_state.native_root), "never-bound")["bindingPresent"],
                         False)

    def test_a_later_process_resumes_the_cancelled_session_with_its_own_mounts(self):
        first_request, first = self.cancel()
        session_id = first.native_identity.session_id
        request, bound, mount = self.resume(session_id)
        result = native_run.run(request, observer=worker_observer, services=bound.services,
                                cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.native_identity.session_id, session_id)
        self.assertEqual(self.methods(), [
            "initialize", "session/resume", "session/set_config_option", "session/set_config_option",
            "session/set_config_option", "session/prompt", "session/close"])
        # The resume answer carries no session id: the requested identity is the root.
        resumed = [entry for entry in self.agent_log() if entry.get("dir") == "out" and "result" in entry.get("raw", {})
                   and entry["raw"]["id"] == 2]
        self.assertNotIn("sessionId", resumed[0]["raw"]["result"])
        # This attempt's mount, not the previous attempt's, delivered the finish.
        self.assertEqual([(row["tool"], row["refusal"]) for row in self.agent_events("mcp-result")],
                         [(mount.finish_tool, False)])
        # The history replayed before the resume answer is bootstrap, not this turn's facts.
        replayed = [entry["raw"]["params"]["update"] for entry in self.agent_log() if entry.get("dir") == "out"
                    and (entry.get("raw") or {}).get("method") == "session/update"
                    and (entry["raw"]["params"].get("update") or {}).get("sessionUpdate") == "agent_message_chunk"]
        self.assertIn("the previous turn's message", [update["content"]["text"] for update in replayed])
        self.assertNotIn("the previous turn's message",
                         native_path(request.session_record_path).read_text(encoding="utf-8"))
        self.assertNotIn("call_old_1", json.dumps(result.tool_evidence.value))
        self.assertEqual(result.tool_evidence.value["toolCalls"], 1)
        self.assertEqual(result.usage.value["nativeRecords"], 1)
        # The binding is the same micro task binding; the checkpoint is this attempt's.
        self.assertEqual(read(self.binding_path(request, session_id)), read(self.binding_path(first_request, session_id)))
        checkpoint = self.checkpoint(request)
        self.assertEqual((checkpoint["sessionId"], checkpoint["nativeTurnStatus"], checkpoint["attemptId"]),
                         (session_id, "completed", request.identity.attempt_id))
        self.assertIs(result.continuation.resumable, True)
        provenance = json.loads(native_path(Path(next(
            ref for ref in result.evidence_refs if ref.kind == "turn-provenance").location)).read_text(encoding="utf-8"))
        record = {"sessionId": session_id, "resumeMode": "native-session", "previousSessionId": session_id,
                  "provenance": provenance}
        self.assertIsNone(native_run.validate_turn_provenance(record))
        self.assertIsNotNone(native_run.validate_turn_provenance({**record, "resumeMode": "initial"}))

    def test_resume_rejects_present_invalid_session_ids(self):
        _request, first = self.cancel()
        session_id = first.native_identity.session_id
        resume = AcpClient.resume_session

        for echoed in (None, "", 7, "another-session"):
            with self.subTest(echoed=echoed):
                request, bound, _mount = self.resume(session_id, timeout=None)

                def reply(client, *args, **kwargs):
                    self.assertEqual(kwargs["timeout"], native_run.SESSION_TIMEOUT)
                    self.assertFalse(kwargs["cancel"]())
                    return {**resume(client, *args, **kwargs), "sessionId": echoed}

                with mock.patch.object(AcpClient, "resume_session", reply):
                    result = native_run.run(request, observer=worker_observer, services=bound.services,
                                            cancelled=lambda: False)
                self.assertEqual(result.end.reason_code, "wrong-native-session")
                self.assertEqual(self.methods(), ["initialize", "session/resume"])

    def test_resumed_auto_session_needs_mode_readback_before_a_read_prompt(self):
        _request, first = self.cancel()
        request, bound, _mount = self.resume(first.native_identity.session_id, level="read")
        self.extra_agent_args = ["--fact-case", "mode-readback-unread"]
        result = native_run.run(request, observer=worker_observer, services=bound.services,
                                cancelled=lambda: False)
        self.assertEqual(self.agent_events("session-resume")[0]["config"]["mode"], "auto")
        self.assertEqual(result.end.reason_code, "configuration-mismatch")
        self.assertNotIn("session/prompt", self.methods())
        self.assertFalse(result.continuation.resumable)

    def test_a_deleted_session_ends_native_resume_unavailable_without_a_new_session(self):
        _request, first = self.cancel()
        session_id = first.native_identity.session_id
        native_path(self.store / "conversations" / f"{session_id}.json").unlink()
        request, bound, _mount = self.resume(session_id)
        result = native_run.run(request, observer=worker_observer, services=bound.services,
                                cancelled=lambda: False)
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "native-resume-unavailable")
        self.assertNotIn("session/new", self.methods())
        self.assertNotIn("session/prompt", self.methods())
        self.assertIs(result.model_responded, False)
        self.assertIs(result.native_request_sent, False)
        # No session was opened, so there is no continuation to speak of.
        self.assertIsNone(result.continuation)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_a_missing_or_foreign_binding_refuses_before_any_process_starts(self):
        _request, first = self.cancel()
        session_id = first.native_identity.session_id
        binding = {"taskId": "task", "sessionId": session_id, "cwd": str(self.cwd),
                   "buddy": {"provider": "antigravity", "model": "gemini-4-pro", "effort": "high"}}
        path = Path(self.root) / (hashlib.sha256(session_id.encode()).hexdigest() + ".json")
        foreign = {
            "buddy": {**binding, "buddy": {"provider": "antigravity", "model": "gemini-4-hydrogen", "effort": "high"}},
            "cwd": {**binding, "cwd": "/another/checkout"},
            "task": {**binding, "taskId": "another-task"},
        }
        for name in (None, *foreign):
            with self.subTest(binding=name):
                if name is None:
                    native_path(path).unlink(missing_ok=True)
                else:
                    native_path(path).write_text(json.dumps(foreign[name]), encoding="utf-8")
                launches = len(self.launches)
                request, bound, _mount = self.resume(session_id)
                result = native_run.run(request, observer=worker_observer, services=bound.services,
                                        cancelled=lambda: False)
                self.assertEqual(result.end.reason_code, "native-resume-unavailable")
                self.assertEqual(len(self.launches), launches, "no process is started for an unbound resume")
                self.assertIs(result.model_responded, False)
                self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_a_session_whose_turn_never_delivered_still_leaves_its_binding(self):
        self.scenario = "no-finish"
        request, bound, _mount = self.worker_request()
        result = native_run.run(request, observer=worker_observer, services=bound.services,
                                cancelled=lambda: False)
        self.assertEqual(result.end.reason_code, "missing-finish")
        session_id = result.native_identity.session_id
        self.assertTrue(native_path(self.binding_path(request, session_id)).is_file())
        self.assertEqual(self.checkpoint(request)["nativeTurnStatus"], "failed")
        self.assertIs(result.continuation.resumable, False)


if __name__ == "__main__":
    unittest.main()
