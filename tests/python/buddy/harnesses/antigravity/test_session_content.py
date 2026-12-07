"""ACP display projection for antigravity: the pure projector, the fixture and the run.

``agy acp`` text chunks carry no item id, so consecutive chunks of one kind share a display
item scoped by the session and the prompt. A tool frame names its tool in ``name`` and carries
a human summary in ``title``: the first decides the kind and the second is the display text.
The fixture is a transcription of the shapes the Track 0 note records and the raw frames of
2026-12-03 confirm for Antigravity CLI 1.5.22, not a raw frame capture; the probe re-records.
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest import mock

from buddy.harnesses.antigravity.support import AntigravityRunCase
from hey_my_buddy.buddy.harnesses import run_contract
from hey_my_buddy.buddy.harnesses.antigravity import native_run
from hey_my_buddy.buddy.harnesses.antigravity.session_content import AntigravitySessionProjector
from hey_my_buddy.buddy.harnesses.registry import session_coverage
from hey_my_buddy.protocol.session_coverage import Evidenced, Unverified


class MemoryRecord:
    def __init__(self):
        self.events = []
        self.closed = False

    def append(self, event):
        self.events.append(event.model_dump(by_alias=True, exclude_none=True))

    def close(self):
        self.closed = True


class ProjectorTests(unittest.TestCase):
    def setUp(self):
        self.record = MemoryRecord()
        self.projector = AntigravitySessionProjector(self.record)
        self.projector.start_prompt("root", "prompt 中文", "run-1/prompt-1")

    def emit(self, update_kind, *, session="root", **fields):
        self.projector.observe_notification({"method": "session/update", "params": {
            "sessionId": session, "update": {"sessionUpdate": update_kind, **fields}}})

    def text(self, kind, text, **fields):
        self.emit(kind, content={"type": "text", "text": text}, **fields)

    def content(self, value):
        return [{"type": "content", "content": {"type": "text", "text": value}}]

    def test_the_sessions_bookkeeping_and_usage_are_never_display_content(self):
        self.emit("usage_update", used=0, size=1000000)
        self.emit("session_info_update", title="Fixture turn")
        self.emit("config_option_update", id="mode", value="default")
        self.emit("available_commands_update", availableCommands=[])
        self.emit("current_mode_update", currentModeId="default")
        self.emit("future-update", private="not display")
        self.assertEqual(self.record.events, [])

    def test_content_chunks_and_tool_kinds_project_and_consecutive_segments_share_an_item(self):
        self.text("agent_thought_chunk", "推理一")
        self.text("agent_thought_chunk", "推理二")
        self.text("agent_message_chunk", "answer ")
        self.text("agent_message_chunk", "continued")
        self.emit("tool_call", toolCallId="c1", name="read_file", title="File a", kind="read",
                  rawInput={"Path": "a"}, locations=[{"path": "a"}], status="in_progress")
        self.emit("tool_call_update", toolCallId="c1", status="completed", rawOutput="ok",
                  content=self.content("file text"))
        self.emit("plan", entries=[{"content": "finish", "status": "pending", "priority": "high"}])
        # The sent input is written once, when the model first supplies display content; a
        # result frame's status and its content are two events.
        self.assertEqual([event["sessionUpdate"] for event in self.record.events], [
            "user_message_chunk", "agent_thought_chunk", "agent_thought_chunk", "agent_message_chunk",
            "agent_message_chunk", "tool_call", "tool_call_update", "tool_call_update", "plan"])
        self.assertEqual(self.record.events[0]["content"]["text"], "prompt 中文")
        thoughts = [event for event in self.record.events if event["sessionUpdate"] == "agent_thought_chunk"]
        self.assertEqual("".join(event["content"]["text"] for event in thoughts), "推理一推理二")
        self.assertEqual(thoughts[0]["_meta"], thoughts[1]["_meta"])
        self.assertEqual(thoughts[0]["_meta"]["reasoning"], "text")
        messages = [event for event in self.record.events if event["sessionUpdate"] == "agent_message_chunk"]
        self.assertEqual(messages[0]["_meta"]["nativeItemId"], messages[1]["_meta"]["nativeItemId"])
        self.assertNotEqual(thoughts[0]["_meta"]["nativeItemId"], messages[0]["_meta"]["nativeItemId"])

    def test_an_earlier_segment_ends_at_a_tool_call_and_a_new_one_opens_after_it(self):
        self.text("agent_message_chunk", "before")
        self.emit("tool_call", toolCallId="c1", name="run_command", title="echo a", status="in_progress")
        self.text("agent_message_chunk", "after")
        messages = [event for event in self.record.events if event["sessionUpdate"] == "agent_message_chunk"]
        self.assertEqual([event["content"]["text"] for event in messages], ["before", "after"])
        self.assertNotEqual(messages[0]["_meta"]["nativeItemId"], messages[1]["_meta"]["nativeItemId"])

    def test_the_sent_input_is_written_once_when_the_model_first_supplies_content(self):
        self.text("user_message_chunk", "prompt ")
        self.text("user_message_chunk", "中文")
        self.assertEqual(self.record.events, [])
        self.text("agent_message_chunk", "started")
        self.assertEqual([event["sessionUpdate"] for event in self.record.events],
                         ["user_message_chunk", "agent_message_chunk"])
        self.assertEqual(self.record.events[0]["content"]["text"], "prompt 中文")
        # A native follow-up the agent itself supplied is kept as its own message.
        self.text("user_message_chunk", "native supplied context")
        self.assertEqual(self.record.events[-1]["content"]["text"], "native supplied context")

    def test_the_kind_follows_the_name_and_the_title_is_display_text(self):
        self.assertEqual(self.record.events, [])
        # A summary that spells another tool's name changes neither the kind nor the match.
        self.emit("tool_call", toolCallId="read", name="read_file", title="write_file", kind="edit")
        self.emit("tool_call", toolCallId="command", name="run_command", title="echo a && echo b")
        self.emit("tool_call", toolCallId="untitled", name="grep_search")
        self.assertEqual([(event["toolCallId"], event["title"], event["kind"])
                          for event in self.record.events if event["sessionUpdate"] == "tool_call"],
                         [("read", "write_file", "read"), ("command", "echo a && echo b", "execute"),
                          ("untitled", "grep_search", "search")])
        # A later frame of the same call may repeat the name; the kind is written once.
        self.emit("tool_call_update", toolCallId="read", name="read_file", title="File a", status="completed")
        self.assertEqual({key: value for key, value in self.record.events[-1].items()
                          if key in ("title", "kind", "status")},
                         {"title": "File a", "status": "completed"})

    def test_tool_kinds_use_the_shared_native_name_table(self):
        for index, (name, category) in enumerate((
                ("read_file", "read"), ("list_dir", "read"), ("grep_search", "search"),
                ("run_command", "execute"), ("send_command_input", "execute"), ("search_web", "fetch"),
                ("write_file", "edit"), ("multi_edit_file", "edit"),
                ("mcp_hey_my_buddy_x_hey_my_buddy_finish_turn", "other"), ("Task", "other"),
                ("mcp__server__tool", "other"), ("unknown-" * 1000, "other"))):
            # The agent's own summary differs from the name; the native ``kind`` field is not read.
            self.emit("tool_call", toolCallId=str(index), name=name, title=f"Run {name}", kind="edit")
            self.assertEqual(self.record.events[-1]["kind"], category, name)
            self.assertEqual(self.record.events[-1]["title"], f"Run {name}")

    def test_a_frame_without_a_name_is_an_unidentified_call(self):
        # The summary alone never names a tool, and the call's later frames stay unidentified too.
        self.emit("tool_call", toolCallId="c1", title="read_file", status="in_progress")
        self.emit("tool_call_update", toolCallId="c1", status="completed", rawOutput="ok")
        self.emit("tool_call", toolCallId=[], name="read_file", status="in_progress")
        self.assertEqual([event["content"]["text"] for event in self.record.events
                          if event["sessionUpdate"] == "agent_message_chunk"],
                         ["[unidentified-tool-call]"] * 3)
        self.assertEqual(self.projector.tools, {})

    def test_snapshot_revisions_removals_and_the_file_diff(self):
        self.emit("tool_call", toolCallId="c", name="read_file", title="File c", content=self.content("ab"))
        self.emit("tool_call_update", toolCallId="c", content=self.content("abc"))
        self.emit("tool_call_update", toolCallId="c", status="completed", content=self.content("abc"))
        completed = len(self.record.events)
        self.emit("tool_call_update", toolCallId="c", status="completed", content=self.content("abc"))
        self.assertEqual(len(self.record.events), completed)
        self.emit("tool_call_update", toolCallId="c", content=self.content("revised"))
        self.assertTrue(self.record.events[-1]["_meta"]["replace"])
        self.emit("tool_call_update", toolCallId="c", content=[])
        self.assertEqual(self.record.events[-1]["content"][0]["content"]["text"], "")
        chunks = [event["content"][0]["content"]["text"] for event in self.record.events
                  if isinstance(event.get("content"), list)]
        self.assertEqual(chunks[:4], ["ab", "c", "revised", ""])
        self.emit("tool_call", toolCallId="diff", name="write_file", title="File src/app.py")
        self.emit("tool_call_update", toolCallId="diff", status="completed",
                  content=[{"type": "diff", "path": "src/app.py", "oldText": "before", "newText": "after"}])
        rendered = self.record.events[-1]["content"][0]["content"]["text"]
        self.assertTrue(self.record.events[-1]["_meta"]["replace"])
        self.assertEqual(rendered, "--- src/app.py\nbefore\n+++ src/app.py\nafter")
        self.emit("tool_call", toolCallId="new", name="write_file", title="File new.py")
        self.emit("tool_call_update", toolCallId="new", content=[
            {"type": "diff", "path": "new.py", "newText": "new file"}])
        self.assertEqual(self.record.events[-1]["content"][0]["content"]["text"],
                         "--- new.py\n\n+++ new.py\nnew file")

    def test_foreign_unbound_and_unreadable_frames_write_no_display_content(self):
        self.text("agent_message_chunk", "foreign", session="other")
        self.emit([], content={"text": "x"})
        self.emit("agent_message_chunk", content={"type": "image", "data": "secret"})
        self.emit("tool_call", toolCallId=[], name={}, title={})
        self.emit("plan", entries=[{"status": [], "priority": {}}])
        serialized = json.dumps(self.record.events)
        self.assertIn("[image]", serialized)
        self.assertIn("unidentified-tool-call", serialized)
        self.assertIn("[plan]", serialized)
        self.assertNotIn("secret", serialized)
        self.assertNotIn("foreign", serialized)

    def test_each_prompt_of_one_session_keeps_its_own_items(self):
        self.text("agent_message_chunk", "one")
        first = self.record.events[-1]["_meta"]
        self.projector.start_prompt("root", "the steering question", "run-1/prompt-2")
        self.text("agent_message_chunk", "two")
        self.assertNotEqual(first["contentSegment"], self.record.events[-1]["_meta"]["contentSegment"])

    def test_the_transcribed_track0_turn_projects_messages_thought_tools_and_the_diff(self):
        fixture = json.loads((Path(__file__).with_name("fixtures") /
                              "session-content-antigravity-cli-1.5.22.json").read_text(encoding="utf-8"))
        self.assertIn("Antigravity CLI 1.5.22", fixture["recordedFrom"])
        self.assertIn("Not a raw frame capture", fixture["note"])
        record = MemoryRecord()
        projector = AntigravitySessionProjector(record)
        projector.start_prompt(fixture["nativeSessionId"], "fixture prompt", "recorded-run/prompt-1")
        for notification in fixture["acpNotifications"]:
            projector.observe_notification(notification)
        projector.close()
        events = record.events
        kinds = [event["sessionUpdate"] for event in events]
        self.assertEqual(kinds, [
            "user_message_chunk", "agent_thought_chunk", "agent_thought_chunk", "agent_message_chunk",
            "tool_call", "tool_call_update", "tool_call_update", "agent_message_chunk",
            "tool_call", "tool_call_update", "tool_call_update", "agent_message_chunk"])
        self.assertNotIn("usage_update", kinds)
        self.assertNotIn("session_info_update", kinds)
        thoughts = "".join(event["content"]["text"] for event in events
                           if event["sessionUpdate"] == "agent_thought_chunk")
        self.assertEqual(thoughts, "Reasoning stage 0. Reasoning stage 1. ")
        calls = [event for event in events if event["sessionUpdate"] == "tool_call"]
        self.assertEqual([(call["toolCallId"], call["title"], call["kind"]) for call in calls],
                         [("call_probe_0", "File probe.txt", "read"), ("call_probe_1", "File src/app.py", "edit")])
        self.assertEqual((calls[0]["rawInput"], calls[0]["locations"]),
                         ({"Path": "probe.txt"}, [{"path": "probe.txt"}]))
        self.assertEqual((calls[1]["rawInput"], calls[1]["locations"]),
                         ({"Content": "after", "Path": "src/app.py"}, [{"path": "src/app.py"}]))
        outputs = [event["content"][0]["content"]["text"] for event in events
                   if event["sessionUpdate"] == "tool_call_update" and event.get("content")]
        self.assertEqual(outputs, ["probe text", "--- src/app.py\nbefore\n+++ src/app.py\nafter"])
        sequence = [event["toolCallId"] if event["sessionUpdate"] == "tool_call" else event["content"]["text"]
                    for event in events if event["sessionUpdate"] in ("tool_call", "agent_message_chunk")]
        self.assertEqual(sequence, ["Before first tool. ", "call_probe_0", "Between the tools. ",
                                    "call_probe_1", "The fixture answer."])
        self.assertTrue(record.closed)


class CoverageDeclarationTests(unittest.TestCase):
    def test_recorded_kinds_name_the_form_and_version_and_the_plan_is_unverified(self):
        coverage = session_coverage("antigravity")
        for kind in ("messages", "reasoning", "tool-input", "tool-output"):
            declaration = coverage[kind]
            self.assertIsInstance(declaration, Evidenced, kind)
            self.assertEqual(declaration.version, "Antigravity CLI 1.5.22")
            self.assertIn("docs/research/2026-12-02-antigravity-acp-track0-probes.md#看到的事实", declaration.source)
            self.assertIn("tests/probes/antigravity_acp_probe.py", declaration.source)
            self.assertIn("fixtures/session-content-antigravity-cli-1.5.22.json", declaration.source)
        # No plan notification appeared in the recorded turns; its absence is not proven.
        self.assertIsInstance(coverage["plan"], Unverified)


class SessionRunTests(AntigravityRunCase):
    def setUp(self):
        super().setUp()
        self.login()
        self.prompt_mode = "final"
        self.extra_agent_args = ["--final-answer", '{"choice":"a"}']

    def test_projection_failures_preserve_the_completed_native_facts(self):
        for method in ("__init__", "start_prompt", "observe_notification", "close"):
            with self.subTest(method=method):
                with mock.patch.object(AntigravitySessionProjector, method, side_effect=KeyError("display projection")):
                    result = native_run.run(self.fast_request("prompt", scope="none"),
                                            observer=lambda _facts: run_contract.FEEDBACK_CONTINUE,
                                            services=None, cancelled=lambda: False)
                self.assertEqual(result.end.status, "ok", result.end.message)
                self.assertEqual(result.session_record_failure.params.category, "KeyError")
                self.assertIsNotNone(result.value)
                self.assertTrue(result.evidence_refs)
                self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_no_record_path_skips_projection_and_keeps_the_result(self):
        request = self.fast_request("prompt", scope="none").model_copy(update={"session_record_path": None})
        result = native_run.run(request, observer=lambda _facts: run_contract.FEEDBACK_CONTINUE,
                                services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertIsNone(result.session_record_failure)
        self.assertEqual(result.value.raw, '{"choice":"a"}')
        self.assertFalse((self.base / "session.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
