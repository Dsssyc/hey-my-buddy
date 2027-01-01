"""The stdio wire and direct query path share one verifiable attempt ledger."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, patch

from hey_my_buddy import locking
from hey_my_buddy.buddy.harnesses.snapshot_mount import (
    mounted_micro_task_coverage, mounted_snapshot, prepare_snapshot_mount,
)
from hey_my_buddy.buddy.harnesses.session_receipts import ReceiptError, SNAPSHOT_MCP_SERVER_NAME, verify_snapshot_reply
from hey_my_buddy.buddy.roles import session_mcp
from hey_my_buddy.buddy.roles.snapshot_mcp import SnapshotService, serve
from hey_my_buddy.json_codec import canonical_json, decode_strict_json
from hey_my_buddy.private_files import publish_bytes, publish_snapshot


class McpReadinessPublicationTests(unittest.TestCase):
    def test_both_carriers_publish_once_after_flushing_the_listing(self):
        for carrier in ("snapshot", "session"):
            with self.subTest(carrier=carrier), TemporaryDirectory() as directory:
                root = Path(directory)
                marker = root / "mcp-ready.json"
                source = BytesIO(b"".join(canonical_json(item).encode() + b"\n" for item in (
                    {"jsonrpc": "2.0", "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 4, "method": "ping"},
                )))
                flushed = []

                class Wire(BytesIO):
                    def flush(self):
                        super().flush()
                        reply = decode_strict_json(self.getvalue().splitlines()[-1])
                        published = (marker.read_bytes(), marker.stat()) if marker.exists() else None
                        flushed.append((reply, published))

                wire = Wire()
                if carrier == "snapshot":
                    document = {"task": "fixture", "routingMode": "fast", "domainNodes": [], "buddies": [], "preferences": []}
                    serve(SnapshotService(document, root, {}), source, wire)
                else:
                    config = root / "finish-bridge.json"
                    publish_bytes(config, b'{"toolNames":["hey_my_buddy_finish_turn"]}')
                    with patch("sys.argv", ["session-mcp", "--config", str(config)]), patch.object(
                        session_mcp, "sys", SimpleNamespace(stdin=SimpleNamespace(buffer=source),
                                                            stdout=SimpleNamespace(buffer=wire))
                    ):
                        self.assertEqual(session_mcp.main(), 0)
                self.assertEqual([reply["id"] for reply, _ in flushed], [1, 2, 3, 4])
                self.assertIsNone(flushed[0][1])
                self.assertIsNone(flushed[1][1])
                self.assertTrue(flushed[1][0]["result"]["tools"])
                first, first_stat = flushed[2][1]
                last, last_stat = flushed[3][1]
                self.assertEqual(first, b'{"ready":true}')
                self.assertEqual(last, first)
                self.assertEqual((last_stat.st_ino, last_stat.st_mtime_ns),
                                 (first_stat.st_ino, first_stat.st_mtime_ns))
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(last_stat.st_mode), 0o600)


class SnapshotServiceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="snapshot-service-")))
        self.document = {"task": "冻结正文" * 9000, "routingMode": "fast", "domainNodes": [], "buddies": [], "preferences": []}
        self.configuration = {"identity": {"attemptId": "attempt", "generation": 1},
                              "inputSha256": "a" * 64, "key": "b" * 64}
        self.native = {"threadId": "thread", "turnId": "turn"}
        self.service = SnapshotService(self.document, self.root / "invocation", self.configuration)

    def event(self, result, call_id, args, *, ok=True, direct=True, name="query_task"):
        tool_name = name if direct else f"mcp__{SNAPSHOT_MCP_SERVER_NAME}__{name}"
        return {"nativeIdentity": self.native, "callId": call_id, "toolName": tool_name,
                "arguments": args, "result": result, "started": True, "completed": True, "ok": ok}

    def decision(self, **fields):
        return {"buddyId": None, "domainNodeId": None, "taskType": "debug", "note": "fixture",
                "evidence": [], **fields}

    def submit(self, call_id, args):
        result = self.service.mcp_call("submit_decision", args)
        ok = not result["isError"]
        _, response = verify_snapshot_reply(result, self.configuration, "submit_decision", ok=ok)
        return self.event(result, call_id, args, direct=False, ok=ok, name="submit_decision"), response

    def test_submit_is_atomic_and_later_ledger_rows_cannot_replace_it(self):
        with ThreadPoolExecutor(max_workers=5) as workers:
            calls = list(workers.map(lambda i: self.submit(str(i), self.decision(note=str(i)))[0], range(5)))
        accepted, = [call for call in calls if call["ok"]]
        verified = self.service.verify_calls(reversed(calls), [self.native])
        self.assertEqual(verified.submission.parsed.value, accepted["arguments"])
        self.assertEqual(verified.submission.call_id, accepted["callId"])
        self.assertEqual(verified.submission.correction_count, 0)
        rows = self.service._read_ledger(self.service.ledger)
        self.assertEqual([row.get("errorCode") for row in rows.values()],
                         [None] + ["decision-already-accepted"] * 4)
        self.assertEqual(list(self.service.ledger.parent.iterdir()), [self.service.ledger])

    def test_last_validation_rejection_wins_and_exhaustion_is_a_lock_row(self):
        self.assertEqual(self.service.verify_calls([], [self.native]).submission.schema_status, "unsubmitted")
        calls = []
        for i, args in enumerate(({}, {"note": 2}, self.decision(buddyId="absent"),
                                 self.decision(domainNodeId="unknown"), self.decision())):
            call, response = self.submit(str(i), args)
            calls.append(call)
            self.assertEqual(response["error"]["remainingRetries"], max(0, 3 - i))
        self.assertEqual(response["error"]["code"], "submit-retries-exhausted")
        with self.assertRaises(ReceiptError):
            self.service.verify_calls(calls[:-1], [self.native])
        value = self.service.verify_calls(reversed(calls), [self.native]).submission
        self.assertEqual((value.schema_status, value.correction_count), ("invalid", 3))
        self.assertEqual((value.rejection_code, value.rejection_bound),
                         ("router-out-of-bounds", "not-an-active-domain"))

    def test_rejection_then_acceptance_uses_the_accepted_arguments_and_call_id(self):
        rejected, _ = self.submit("rejected", self.decision(buddyId=[]))
        accepted, _ = self.submit("accepted", self.decision())
        lock, lock_response = self.submit("locked", self.decision(note="another selection"))
        self.assertEqual(lock_response["error"]["code"], "decision-already-accepted")
        self.assertEqual(lock_response["error"]["remainingRetries"], 0)
        value = self.service.verify_calls([lock, accepted, rejected], [self.native]).submission
        self.assertEqual((value.parsed.value, value.call_id, value.correction_count),
                         (self.decision(), "accepted", 1))
        with self.assertRaises(ReceiptError):
            self.service.verify_calls([rejected, {**accepted, "arguments": self.decision(note="forged")}, lock],
                                      [self.native])

    def test_mcp_full_request_and_signed_reply_budgets(self):
        import json
        self.configuration["identity"] = {"taskId": "a" * 36, "attemptId": "b" * 36,
                                          "invocationId": "c" * 32, "generation": 1}
        args = self.decision(note="😀" * 4000, evidence=[{"kind": "modelProfile", "ref": "😀" * 1024}] * 32)
        request = {"jsonrpc": "2.0", "id": "c" * 36, "method": "tools/call",
                   "params": {"name": "submit_decision", "arguments": args}}
        raw = json.dumps(request, ensure_ascii=True).encode() + b"\n"
        self.assertGreater(len(raw), 64 * 1024)
        wire = BytesIO()
        serve(self.service, BytesIO(raw), wire)
        self.assertLess(len(wire.getvalue()), 1024)
        reply = decode_strict_json(wire.getvalue())["result"]
        self.assertFalse(reply["isError"])
        call = self.event(reply, "accepted", args, direct=False, name="submit_decision")
        self.assertEqual(self.service.verify_calls([call], [self.native]).submission.parsed.value, args)
        self.assertLess(self.service.ledger.stat().st_size, 64 * 1024)

    def test_error_budget_keeps_primary_error_and_bounds(self):
        details = [{"field": "\\" * 7000, "message": "😀" * 8000, "samples": 90}] * 8
        from hey_my_buddy.errors import BoardError
        with patch("hey_my_buddy.buddy.roles.snapshot_mcp.router_selection.validate_answer",
                   side_effect=BoardError("router-out-of-bounds", "😀" * 9000,
                                          bound="not-an-active-domain", errors=details)):
            call, response = self.submit("rejected", self.decision())
        self.assertLessEqual(len(canonical_json(call["result"]).encode()), 16 * 1024 - 256)
        error = response["error"]
        self.assertEqual((error["code"], error["bound"], error["remainingRetries"]),
                         ("router-out-of-bounds", "not-an-active-domain", 3))
        self.assertTrue(error["message"].startswith("😀"))
        self.assertEqual(error["errors"][0]["samples"], 90)

    def test_stdio_lists_only_mounted_tools_and_reads_verified_private_file(self):
        reference, _ = publish_snapshot(self.root, "routing", "decision", self.document, round=1)
        config = self.service.ledger.parent / "snapshot-mcp.json"
        publish_bytes(config, canonical_json({**self.configuration, "snapshot": {
            "stateDir": str(self.root), "namespace": "routing", "owner": "decision", "round": 1,
            "reference": reference}}).encode())
        service = SnapshotService.from_file(config)
        requests = ({"id": 1, "method": "initialize"}, {"id": 2, "method": "tools/list"},
                    {"method": "notifications/initialized"}, {"id": 3, "method": "ping"},
                    {"id": 4, "method": "tools/call", "params": {"name": "query_task", "arguments": {"limit": 5}}})
        source = BytesIO(b"".join(canonical_json({"jsonrpc": "2.0", **item}).encode() + b"\n" for item in requests))
        destination = BytesIO()
        serve(service, source, destination)
        init, listing, ping, reply = [decode_strict_json(line)["result"] for line in destination.getvalue().splitlines()]
        self.assertEqual(init["serverInfo"]["name"], SNAPSHOT_MCP_SERVER_NAME)
        self.assertNotIn("query_explore", {item["name"] for item in listing["tools"]})
        self.assertEqual(ping, {})
        self.assertEqual(decode_strict_json(reply["content"][0]["text"])["response"]["data"]["text"],
                         self.document["task"][:5])
        verified = service.verify_calls([self.event(reply, "mcp", {"limit": 5}, direct=False)], [self.native])
        keys = verified.keys
        coverage = verified.coverage
        self.assertEqual(keys, {(canonical_json(self.native), "mcp")})
        self.assertEqual(coverage[0]["ranges"][0]["end"], 5)

    def test_stdio_budget_includes_framing_and_refuses_unbounded_request_ids(self):
        request = {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "query_task", "arguments": {}}}
        source = BytesIO(b"".join(canonical_json({**request, "id": identifier}).encode() + b"\n"
                                  for identifier in ("a" * 300, "b" * 126)))
        destination = BytesIO()
        serve(self.service, source, destination)
        invalid, line = destination.getvalue().splitlines()
        self.assertEqual(decode_strict_json(invalid)["error"]["code"], -32600)
        self.assertLessEqual(len(line), 16 * 1024)
        reply = decode_strict_json(line)["result"]
        self.assertFalse(reply["isError"])
        verified = self.service.verify_calls([self.event(reply, "valid", {}, direct=False)], [self.native])
        coverage = verified.coverage
        self.assertEqual(len(coverage), 1)

    def test_explicit_mcp_prefix_keeps_direct_calls_bound_to_their_native_id(self):
        reply = self.service.direct_call("query_task", {}, native_identity=self.native, call_id="direct")
        event = self.event(reply, "direct", {})
        prefix = f"mcp_{SNAPSHOT_MCP_SERVER_NAME}_"
        verified = self.service.verify_calls([event], [self.native], mcp_prefix=prefix)
        keys = verified.keys
        self.assertEqual(keys, {(canonical_json(self.native), "direct")})
        for tool in (prefix + "query_task", f"mcp__{SNAPSHOT_MCP_SERVER_NAME}__query_task"):
            with self.subTest(tool=tool), self.assertRaises(ReceiptError):
                self.service.verify_calls([{**event, "toolName": tool}], [self.native], mcp_prefix=prefix)

    def test_failed_call_is_attributed_without_coverage_and_masquerade_is_rejected(self):
        good = self.service.direct_call("query_task", {}, native_identity=self.native, call_id="ok")
        args = {"offset": len(self.document["task"]) + 1}
        failed = self.service.direct_call("query_task", args, native_identity=self.native, call_id="error")
        good_call = self.event(good, "ok", {})
        failed_call = self.event(failed, "error", args, ok=False)
        verified = self.service.verify_calls([good_call, failed_call], [self.native])
        keys = verified.keys
        coverage = verified.coverage
        self.assertEqual((len(keys), len(coverage)), (2, 1))
        for bad_calls in ([good_call], [good_call, failed_call, failed_call],
                          [good_call, {**failed_call, "ok": True}],
                          [good_call, {**failed_call, "result": {**failed, "success": True}}],
                          [good_call, {**failed_call, "completed": False}],
                          [good_call, {**failed_call, "callId": "replayed"}],
                          [good_call, {**failed_call, "arguments": {"offset": 0}}],
                          [good_call, {**failed_call, "nativeIdentity": {"threadId": "foreign"}}]):
            with self.subTest(calls=len(bad_calls)), self.assertRaises(ReceiptError):
                self.service.verify_calls(bad_calls, [self.native])

    def test_concurrent_direct_calls_have_unique_sequences_and_bounded_wire_pages(self):
        def invoke(index):
            args = {"offset": index}
            call_id = str(index)
            reply = self.service.direct_call("query_task", args, native_identity=self.native, call_id=call_id)
            return reply, self.event(reply, call_id, args)
        with ThreadPoolExecutor(max_workers=4) as executor:
            replies, calls = zip(*executor.map(invoke, range(8)))
        sequences = set()
        for reply in replies:
            self.assertTrue(reply["success"])
            self.assertLessEqual(len(canonical_json(reply).encode()), 16 * 1024)
            sequences.add(decode_strict_json(reply["contentItems"][0]["text"])["receipt"]["receiptSeq"])
        self.assertEqual(sequences, set(range(1, 9)))
        verified = self.service.verify_calls(calls, [self.native])
        keys = verified.keys
        coverage = verified.coverage
        self.assertEqual((len(keys), len(coverage)), (8, 8))

    def test_running_coverage_reads_only_issued_micro_task_ranges_under_shared_lock(self):
        packet = {
            "domainNodes": [], "classificationRunIds": ["run"], "kinds": [], "comparisonStatistics": [],
            "microTasks": [{"runId": "run", "title": "Task", "task": "Read me",
                            "project": None, "classification": None,
                            "result": {"state": "accepted", "continuationRounds": 0, "turns": []}}],
        }
        reference, _ = publish_snapshot(self.root, "maintenance", "maint", packet)
        mount = prepare_snapshot_mount(
            invocation_root=self.root / "live-invocation", state_dir=self.root,
            identity=self.configuration["identity"], input_sha256=self.configuration["inputSha256"],
            snapshot={"namespace": "maintenance", "owner": "maint", "reference": reference})
        service = mounted_snapshot(mount)
        self.assertEqual(mounted_micro_task_coverage(mount), [])
        self.assertFalse(service.ledger.exists())
        service.mcp_call("query_batch", {})
        service.mcp_call("query_micro_tasks", {"runIds": ["missing"]})
        args = {"runIds": ["run"], "sections": ["task"]}
        reply = service.mcp_call("query_micro_tasks", args)
        data = decode_strict_json(reply["content"][0]["text"])["response"]["data"]
        before = service.ledger.read_bytes()
        with patch.object(locking, "lock", wraps=locking.lock) as lock:
            self.assertEqual(mounted_micro_task_coverage(mount), [
                {"tool": "query_micro_tasks", "ranges": data["coverage"]}])
            lock.assert_called_once_with(ANY, shared=True)
        self.assertEqual(service.ledger.read_bytes(), before)
        # Issued pages are observable before the native root calls match.
        with self.assertRaises(ReceiptError):
            service.verify_calls([], [self.native])
        rows = before.splitlines()
        first = decode_strict_json(rows[0])
        first["receiptSeq"] = 2
        service.ledger.write_bytes(b"\n".join([canonical_json(first).encode(), *rows[1:]]) + b"\n")
        with self.assertRaisesRegex(ValueError, "Invalid snapshot query ledger sequence"):
            mounted_micro_task_coverage(mount)

    def test_stdio_maintenance_pages_long_items_and_32_item_batches_within_signed_limit(self):
        long_run_id = "11111111-2222-3333-4444-555555555555"
        long_task = ("冻结维护证据A1\n\"quoted\"\\slash " * 1400)[:25000]
        small_runs = [f"{index:08x}-aaaa-bbbb-cccc-{index:012x}" for index in range(1, 33)]
        def make_run(run_id, task_text):
            return {
                "runId": run_id, "title": "Task", "project": None, "classification": None,
                "task": task_text,
                "result": {"state": "accepted", "continuationRounds": 0, "turns": [],
                           "continuations": [], "hostBoundaryFacts": []},
            }

        snapshot = {
            "domainNodes": [],
            "classificationRunIds": [long_run_id, *small_runs],
            "kinds": [],
            "comparisonStatistics": [],
            "microTasks": [make_run(long_run_id, long_task),
                           *(make_run(run_id, "ok") for run_id in small_runs)],
        }
        config = {"identity": {"harness": "codex", "taskId": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                               "attemptId": "99999999-8888-7777-6666-555555555555", "generation": 1},
                  "inputSha256": "c" * 64, "key": "d" * 64}
        service = SnapshotService(snapshot, self.root / "maint-invocation", config, plane="maintenance")
        # 1. Page a 25,000-char ASCII+CJK maintenance task section to completion.
        fragments, cursor = [], None
        while True:
            args = {"runIds": [long_run_id], "sections": ["task"]}
            if cursor is not None:
                args["cursor"] = cursor
            reply = service.mcp_call("query_micro_tasks", args)
            self.assertFalse(reply["isError"], reply)
            self.assertLessEqual(len(canonical_json(reply).encode("utf-8")), 16 * 1024 - 256)
            data = decode_strict_json(reply["content"][0]["text"])["response"]["data"]
            self.assertEqual(len(data["items"]), 1)
            fragments.append(data["items"][0]["fragment"]["text"])
            cursor = data["nextCursor"]
            if cursor is None:
                break
        self.assertGreater(len(fragments), 1)
        reassembled = decode_strict_json("".join(fragments))
        self.assertEqual(reassembled["value"]["task"], long_task)

        # 2. Page 32 micro-task sections (16 runs x 2 sections) with production UUIDs.
        seen, cursor, pages = [], None, 0
        while True:
            args = {"runIds": small_runs[:16], "sections": ["task", "turns"], "limit": 32}
            if cursor is not None:
                args["cursor"] = cursor
            reply = service.mcp_call("query_micro_tasks", args)
            self.assertFalse(reply["isError"], reply)
            self.assertLessEqual(len(canonical_json(reply).encode("utf-8")), 16 * 1024 - 256)
            data = decode_strict_json(reply["content"][0]["text"])["response"]["data"]
            pages += 1
            seen.extend((item["runId"], item["section"]) for item in data["items"])
            cursor = data["nextCursor"]
            if cursor is None:
                break
        self.assertEqual(len(seen), 32)
        self.assertEqual(len(set(seen)), 32)
        self.assertGreaterEqual(pages, 1)
