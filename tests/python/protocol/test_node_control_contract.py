"""Portable node facts and model-free, private IPC round trips."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest

import c_two as cc
from c_two.error import AdmissionDenied, CallIdConflict
from fastdb4py.payload import Builder, BuildPolicy, CompiledSpec

from hey_my_buddy.protocol import node_control as nc
from hey_my_buddy.errors import BoardError
from hey_my_buddy.protocol.node_client import NodeClient, NodeEndpoint, NodeTarget, unpack_execution_archive


BOARD_ID = "10000000-0000-4000-8000-000000000001"
OTHER_BOARD_ID = "10000000-0000-4000-8000-000000000002"
NODE = {"boardId": BOARD_ID, "nodeId": "20000000-0000-4000-8000-000000000001"}
ATTEMPT = {
    **NODE, "taskId": "30000000-0000-4000-8000-000000000001",
    "attemptId": "40000000-0000-4000-8000-000000000001", "generation": 1,
}
DIGEST = hashlib.sha256(b"sealed bytes").hexdigest()


LEDGER = "50000000-0000-4000-8000-000000000001"
LAUNCH = {**ATTEMPT, "ledgerId": LEDGER, "requestSha256": DIGEST, "command": ["python", ""]}


def _raw_payload(spec, write):
    """Write a FastDB frame directly to exercise the receiving boundary."""
    with CompiledSpec.compile(json.dumps(spec).encode()) as compiled, Builder.create(compiled) as builder:
        write(builder)
        with builder.freeze() as plan:
            return plan.execute(BuildPolicy.ALLOW_STAGING).payload


class NodeWireTests(unittest.TestCase):
    def test_pairing_claim_requires_direction_and_reverse_credential(self):
        fact = {'inviteId': LEDGER, 'inviteSecret': 'a' * 64,
                'initiatorNodeId': NODE['nodeId'], 'initiatorBoardId': BOARD_ID,
                'initiatorNodeName': 'peer', 'initiatorPlatform': 'test', 'initiatorArch': 'test',
                'direction': 'one-way', 'reverseToken': 'b' * 64, 'reverseRelayRoute': 'route',
                'reverseInputRoute': 'input', 'contractVersion': '0.86.0'}
        for direction in ('one-way', 'bidirectional'):
            with nc.encode_envelope(fact | {'direction': direction}) as payload:
                self.assertEqual(nc.decode_pairing_fact('claim_invite', 'request', payload)['direction'], direction)
        for invalid in ({k: v for k, v in fact.items() if k != 'reverseToken'},
                        {k: v for k, v in fact.items() if k != 'direction'},
                        fact | {'direction': 'sideways'}, fact | {'bidirectional': True}):
            with self.subTest(invalid=invalid), nc.encode_envelope(invalid) as payload:
                with self.assertRaises(ValueError):
                    nc.decode_pairing_fact('claim_invite', 'request', payload)
        response = {'ledgerId': LEDGER, 'relayRoute': 'route', 'nodeBoardId': BOARD_ID,
                    'nodeName': 'peer', 'platform': 'test', 'arch': 'test'}
        for value in (response, response | {'token': 'c' * 64}):
            with nc.encode_envelope(value) as payload:
                self.assertEqual(nc.decode_pairing_fact('claim_invite', 'response', payload), value)
        with nc.encode_envelope(response | {'token': 'bad'}) as payload, self.assertRaises(ValueError):
            nc.decode_pairing_fact('claim_invite', 'response', payload)

    def test_remote_discovery_projects_both_candidate_lists(self):
        candidate = {"path": "/private/codex", "source": "path", "status": "ready", "reason": None}
        record = {"harness": "codex", "status": "ready", "version": "1.2.3", "executable": candidate["path"],
                  "command": [candidate["path"]], "manualPath": candidate["path"], "fingerprint": {},
                  "locationFingerprint": "opaque", "scanFingerprint": "opaque", "nodeCandidates": [candidate],
                  "candidates": [candidate], "lastProbe": {"status": "unknown", "candidates": [candidate]}}
        visible = {"source": "path", "status": "ready", "reason": None}
        self.assertEqual(nc.remote_discovery_view(record), {
            "harness": "codex", "status": "ready", "version": "1.2.3",
            "candidates": [visible], "lastProbe": {"status": "unknown", "candidates": [visible]},
        })
        self.assertEqual(record["candidates"], [candidate])

    def test_contracts_export_portable_descriptors_for_every_method(self):
        methods = set()
        for contract in (nc.NodeControl, nc.NodeExecutionSink, nc.BoardInput):
            with self.subTest(contract=contract.__name__):
                self.assertEqual(cc.contract.diagnostics(contract), [])
                descriptor = json.loads(cc.contract.export_descriptor(contract))
                self.assertEqual(descriptor["schema"], "c-two.contract.v2")
                methods.update(method["name"] for method in descriptor["methods"])
                methods.update(topic["name"] for topic in descriptor.get("topics", []))
        self.assertEqual(methods, nc.NODE_FACT_SCHEMAS.keys())

    def test_utf8_envelope_binary_chunks_and_u32_hint(self):
        inquiry = {**ATTEMPT, "inquiryId": f"inq-{DIGEST}", "question": "进度如何？🌏"}
        with nc.encode_envelope(inquiry) as payload:
            self.assertEqual(nc.decode_request("send_inquiry", payload, board_id=BOARD_ID), inquiry)
        for seq, data in enumerate((b"", b"\x00\xff", b"archive")):
            with nc.encode_chunk(seq, data) as payload:
                self.assertEqual(nc.decode_chunk(payload), (seq, data))
        with nc.encode_hint(2**32 - 1) as payload:
            self.assertEqual(nc.decode_hint(payload), 2**32 - 1)
        for seq in (-1, 2**32, True):
            with self.subTest(seq=seq), self.assertRaisesRegex(ValueError, "seq"):
                nc.encode_hint(seq)

    def test_codecs_share_compiled_specs_across_threads(self):
        def round_trip(seq):
            with nc.encode_hint(seq) as payload:
                return nc.decode_hint(payload)

        with ThreadPoolExecutor(max_workers=4) as workers:
            self.assertEqual(list(workers.map(round_trip, range(32))), list(range(32)))

    def test_request_and_response_boundaries(self):
        request = LAUNCH
        for fields, message in (
            ({"generation": 0}, "generation"),
            ({"generation": True}, "generation"),
            ({"taskId": "not-a-uuid"}, "taskId"),
            ({"attemptId": 17}, "attemptId"),
            ({"nodeId": ""}, "nodeId"),
            ({"boardId": OTHER_BOARD_ID}, "authenticated board"),
            ({"requestSha256": "z" * 64}, "requestSha256"),
            ({"requestSha256": DIGEST + "\n"}, "requestSha256"),
            ({"unknown": 1}, "unknown fields"),
        ):
            with self.subTest(fields=fields), nc.encode_envelope({**request, **fields}) as payload:
                with self.assertRaisesRegex(ValueError, message):
                    nc.decode_request("dispatch_attempt", payload, board_id=BOARD_ID)
        with nc.encode_envelope(ATTEMPT) as payload, self.assertRaisesRegex(ValueError, "missing fields"):
            nc.decode_request("dispatch_attempt", payload, board_id=BOARD_ID)
        with nc.encode_envelope({"accepted": True, "unknown": True}) as payload:
            with self.assertRaisesRegex(ValueError, "unknown fields"):
                nc.decode_response("submit_result", payload)
        receipt = {"path": "receipt.json", "sha256": DIGEST, "unknown": 1}
        with nc.encode_envelope({**ATTEMPT, "receipt": receipt}) as payload:
            with self.assertRaisesRegex(ValueError, r"submit_result.request.receipt"):
                nc.decode_request("submit_result", payload, board_id=BOARD_ID)

    def test_launch_and_inquiry_mode_boundaries(self):
        for fact in (
            {**ATTEMPT, "requestSha256": DIGEST},
            {**LAUNCH, "command": []},
            {**LAUNCH, "command": [""]},
            {**LAUNCH, "graceSeconds": True},
            {**LAUNCH, "budgetSeconds": nc.MAX_SECONDS + 1},
        ):
            with self.subTest(fact=fact), nc.encode_envelope(fact) as request:
                with self.assertRaises(ValueError):
                    nc.decode_request("dispatch_attempt", request, board_id=BOARD_ID)
        observe = {**ATTEMPT, "mode": "observe", "observeLimit": 10}
        with nc.encode_envelope(observe) as request:
            self.assertEqual(nc.decode_request("send_inquiry", request, board_id=BOARD_ID), observe)
        with nc.encode_envelope({**ATTEMPT, "mode": "question"}) as request:
            with self.assertRaisesRegex(ValueError, "inquiryId"):
                nc.decode_request("send_inquiry", request, board_id=BOARD_ID)

    def test_workspace_wire_bounds_and_frozen_allocation_binding(self):
        allocation = "ws-" + "a" * 32
        clean = NODE | {"ledgerId": ATTEMPT["attemptId"], "allocationId": allocation}
        with nc.encode_envelope(clean) as payload:
            self.assertEqual(nc.decode_request("cleanup_workspace", payload, board_id=BOARD_ID), clean)
        with nc.encode_envelope(NODE | {"allocationId": allocation}) as payload:
            with self.assertRaisesRegex(ValueError, "ledgerId"):
                nc.decode_request("cleanup_workspace", payload, board_id=BOARD_ID)
        with nc.encode_envelope(NODE | {"allocationIds": [allocation]}) as payload:
            self.assertEqual(nc.decode_request("inspect_workspaces", payload, board_id=BOARD_ID)["allocationIds"],
                             [allocation])
        for ids in ([], [allocation, allocation], [f"ws-{index:032x}" for index in range(nc.MAX_WORKSPACE_INSPECTIONS + 1)]):
            with nc.encode_envelope(NODE | {"allocationIds": ids}) as payload, self.assertRaises(ValueError):
                nc.decode_request("inspect_workspaces", payload, board_id=BOARD_ID)
        launch = ATTEMPT | {"ledgerId": ATTEMPT["attemptId"], "allocationId": allocation,
                            "executionInput": {"sha256": DIGEST, "sizeBytes": 1}}
        launch["requestSha256"] = nc.dispatch_request_digest(launch)
        with nc.encode_envelope(launch | {"allocationId": "ws-" + "b" * 32}) as payload:
            with self.assertRaisesRegex(ValueError, "dispatch digest"):
                nc.decode_request("dispatch_attempt", payload, board_id=BOARD_ID)

    def test_delete_sessions_boundary_bounds_its_cleanup_scope(self):
        base = {**NODE, "sessions": [{"harness": "codex", "sessionId": "native-1"}]}
        with nc.encode_envelope(base) as payload:
            self.assertEqual(nc.decode_request("delete_sessions", payload, board_id=BOARD_ID), base)
        extended = {**base, "privateRoots": [{"harness": "codex", "taskId": ATTEMPT["taskId"]}],
                    "sessionRecords": [{"group": "run:" + ATTEMPT["attemptId"], "attemptId": ATTEMPT["attemptId"]}],
                    "attemptTasks": [ATTEMPT["taskId"]]}
        with nc.encode_envelope(extended) as payload:
            self.assertEqual(nc.decode_request("delete_sessions", payload, board_id=BOARD_ID), extended)
        for fields in ({"privateRoots": [{"harness": "codex", "taskId": "task"}]},
                       {"sessionRecords": [{"group": "run:group", "attemptId": "attempt"}]},
                       {"attemptTasks": ["not-a-uuid"]},
                       {"attemptTasks": "task"},
                       {"privateRoots": [{"harness": "codex"}]},
                       {"sessionRecords": [{"group": "run:group", "attemptId": ATTEMPT["attemptId"], "extra": 1}]}):
            with self.subTest(fields=fields), nc.encode_envelope({**base, **fields}) as payload:
                with self.assertRaises(ValueError):
                    nc.decode_request("delete_sessions", payload, board_id=BOARD_ID)

    def test_keyed_call_id_syntax_and_board_ownership(self):
        nc.validate_call_id(f"{BOARD_ID}_op-1", board_id=BOARD_ID)
        nc.validate_call_id(f"{BOARD_ID}_" + "x" * 91, board_id=BOARD_ID)
        for call_id in ("", f"{BOARD_ID}_", f"{BOARD_ID}-id", f"{BOARD_ID}_x\n",
                        f"{BOARD_ID}_任务", f"{BOARD_ID}_" + "x" * 92, f"{OTHER_BOARD_ID}_op"):
            with self.subTest(call_id=call_id), self.assertRaisesRegex(ValueError, "call_id"):
                nc.validate_call_id(call_id, board_id=BOARD_ID)

    def test_strict_json_and_size_limits_on_send_and_receive(self):
        for raw in (b'[1]', b'{"a":1,"a":2}', b'{"a":1e999}', b'{"a":'):
            with self.subTest(raw=raw), _raw_payload(
                nc.ENVELOPE_SPEC, lambda b: b.entry_begin(0, 1).value_str_bytes(raw),
            ) as payload:
                with self.assertRaises(ValueError):
                    nc.decode_envelope(payload)
        # Fewer than the limit in characters, but too many UTF-8 bytes.
        text = "界" * (nc.MAX_CONTROL_BYTES // 3 + 1)
        with self.assertRaisesRegex(ValueError, "json_utf8 exceeds"):
            nc.encode_envelope({"text": text})
        oversized = json.dumps({"text": text}, ensure_ascii=False).encode()
        with _raw_payload(nc.ENVELOPE_SPEC, lambda b: b.entry_begin(0, 1).value_str_bytes(oversized)) as payload:
            with self.assertRaisesRegex(ValueError, "json_utf8 exceeds"):
                nc.decode_envelope(payload)
        data = b"x" * (nc.MAX_CHUNK_BYTES + 1)
        with self.assertRaisesRegex(ValueError, "data exceeds"):
            nc.encode_chunk(0, data)
        with _raw_payload(
            nc.CHUNK_SPEC, lambda b: b.entry_begin(0, 1).value_u32(0).entry_begin(1, 1).value_bytes(data),
        ) as payload:
            with self.assertRaisesRegex(ValueError, "data exceeds"):
                nc.decode_chunk(payload)


def _incoming(method, request):
    with request:
        return nc.decode_request(method, request, board_id=cc.current_call_context().extension)


class ArchiveUnpackBoundaryTests(unittest.TestCase):
    def write_archive(self, directory, manifest, members=()):
        raw = json.dumps(manifest).encode()
        source = directory / "result.tar"
        with tarfile.open(source, "w") as archive:
            entry = tarfile.TarInfo("manifest.json")
            entry.size = len(raw)
            archive.addfile(entry, io.BytesIO(raw))
            for name, data in members:
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
        return source

    def unpack(self, source, *, receipt_sha256=DIGEST, remote=False):
        destination = source.parent / "members"
        destination.mkdir(exist_ok=True)
        with self.assertRaises(BoardError) as caught:
            unpack_execution_archive(source, destination, binding=ATTEMPT, request_sha256="r" * 64,
                                     receipt_sha256=receipt_sha256, archive_kind="normal", remote=remote)
        return caught.exception.code

    def test_remote_archive_rejects_absolute_and_nonportable_sources(self):
        from hashlib import sha256

        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("HMB_CHECKS_TMPDIR"))))
        receipt = b"fixed receipt"
        artifact = b"evidence"
        digest = sha256(receipt).hexdigest()
        manifest = {"version": 2, "attempt": ATTEMPT, "requestSha256": "r" * 64, "archiveKind": "normal"}
        receipt_entry = {"path": "result-receipt.json", "entry": "receipt", "sha256": digest}
        for original in ("/private/file", r"\server\file", "D:/private/file", "D:relative", r"board\file"):
            with self.subTest(source=original):
                member = {"path": "board/file", "entry": "artifacts/1",
                          "sha256": sha256(artifact).hexdigest(), "source": original}
                source = self.write_archive(root, manifest | {"files": [receipt_entry, member]},
                                            (("receipt", receipt), ("artifacts/1", artifact)))
                self.assertEqual(self.unpack(source, receipt_sha256=digest, remote=True), "NODE_ARCHIVE_FORMAT")

    def test_malformed_manifest_shapes_fail_at_the_boundary_without_type_leaks(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(
            prefix="unpack-", dir=os.environ.get("HMB_CHECKS_TMPDIR"))))
        bound = {"version": 2, "attempt": ATTEMPT, "requestSha256": "r" * 64, "archiveKind": "normal"}
        cases = (
            ([], "NODE_ARCHIVE_FORMAT"),
            ("manifest", "NODE_ARCHIVE_FORMAT"),
            ({**bound, "files": "receipt"}, "NODE_ARCHIVE_FORMAT"),
            ({**bound, "files": [["result-receipt.json", "receipt", DIGEST]]}, "NODE_ARCHIVE_FORMAT"),
            ({**bound, "files": [{"path": "result-receipt.json", "entry": "receipt"}]}, "NODE_ARCHIVE_FORMAT"),
            ({**bound, "files": [{"path": 3, "entry": "receipt", "sha256": DIGEST}]}, "NODE_ARCHIVE_FORMAT"),
            ({**bound, "files": [{"path": "result-receipt.json", "entry": "receipt", "sha256": "a" * 64}]},
             "NODE_ARCHIVE_RECEIPT"),
        )
        for manifest, code in cases:
            files = manifest if not isinstance(manifest, dict) else manifest.get("files")
            with self.subTest(files=files):
                self.assertEqual(self.unpack(self.write_archive(root, manifest)), code)


class _Node:
    def __init__(self):
        self.dispatches = 0
        facts = {"harnesses": [], "catalogCurrent": [], "modelServices": [], "buddies": []}
        self.snapshot = {**facts, "catalogDigest": nc.catalog_snapshot_digest(facts)}

    def node_info(self, request):
        return nc.encode_envelope({**_incoming("node_info", request), "nodeBoardId": OTHER_BOARD_ID,
                                   "nodeName": "测试节点", "capacity": 1, "ledgerId": LEDGER})

    def dispatch_attempt(self, request):
        fact = _incoming("dispatch_attempt", request)
        self.dispatches += 1
        return nc.encode_envelope({**ATTEMPT, "requestSha256": fact["requestSha256"], "status": "accepted"})

    def pull_archive(self, request):
        self.archive_request = _incoming("pull_archive", request)
        yield nc.encode_chunk(0, b"archive")
        yield nc.encode_chunk(1, b"")
        yield nc.encode_chunk(2, b"\x00\xff")

    def _unused(self, request):
        raise AssertionError("unexpected operation")

    query_attempt = cancel_attempt = send_inquiry = _unused
    cleanup_archive = delete_sessions = repo_refs = cleanup_workspace = inspect_workspaces = _unused

    def _empty_snapshot(self):
        facts = {"harnesses": [], "catalogCurrent": [], "modelServices": [], "buddies": []}
        return {**facts, "catalogDigest": nc.catalog_snapshot_digest(facts)}

    def get_catalog_snapshot(self, request):
        fact = _incoming("get_catalog_snapshot", request)
        self.snapshot_request = fact
        raw = json.dumps(self.snapshot).encode()
        for seq, offset in enumerate(range(0, len(raw), nc.MAX_CHUNK_BYTES)):
            yield nc.encode_chunk(seq, raw[offset:offset + nc.MAX_CHUNK_BYTES])

    def refresh_harnesses(self, request):
        fact = _incoming("refresh_harnesses", request)
        self.refresh_request = fact
        raw = json.dumps(self.snapshot).encode()
        for seq, offset in enumerate(range(0, len(raw), nc.MAX_CHUNK_BYTES)):
            yield nc.encode_chunk(seq, raw[offset:offset + nc.MAX_CHUNK_BYTES])

    def set_local_buddy_enabled(self, request):
        fact = _incoming("set_local_buddy_enabled", request)
        self.enabled_request = fact
        results = [{key: item[key] for key in ("harness", "provider", "model", "effort", "enabled")}
                   for item in fact["changes"]]
        return nc.encode_envelope({"results": results,
                                   "catalogDigest": self._empty_snapshot()["catalogDigest"]})


class _ExecutionSink:
    def submit_result(self, request):
        self.result = _incoming("submit_result", request)
        return nc.encode_envelope({"accepted": True})

    def cancel_state(self, request):
        _incoming("cancel_state", request)
        return nc.encode_envelope({"cancelRequested": False})

    def _unused(self, request):
        raise AssertionError("unexpected callback")

    submit_progress = harness_prepare = maintenance_answer = profile_answer = _unused


def _admission(token):
    def admit(context):
        if context.transport != "ipc" or context.metadata.get("token") != token:
            return cc.AdmissionDecision.deny("IPC fixture credential denied")
        if context.call_id is not None:
            try:
                nc.validate_call_id(context.call_id, board_id=BOARD_ID)
            except ValueError as error:
                return cc.AdmissionDecision.deny(str(error))
        return cc.AdmissionDecision.allow(extension=BOARD_ID)

    return admit


class NodeLocalIPCTests(unittest.TestCase):
    def _register(self, contract, resource, token):
        root = self.enterContext(tempfile.TemporaryDirectory(
            prefix="node-ipc-", dir=os.environ.get("HMB_CHECKS_TMPDIR"),
        ))
        runtime = cc.Runtime()
        self.addCleanup(self._shutdown, runtime)
        # Windows uses named pipes scoped to the current user.
        runtime.set_local_endpoint(root=None if os.name == "nt" else str(Path(root).resolve()))
        runtime.set_server(admission_hook=_admission(token), outcome_max_retained_bytes=1024 * 1024)
        registration = runtime.register(contract, resource, name=contract.__name__)
        raw = self.enterContext(runtime.connect(
            contract, name=contract.__name__, address=runtime.server_address(), timeout=5,
        ))
        return registration, cc.with_call_options(raw, timeout=5), cc.with_call_options(
            raw, timeout=5, metadata={"token": token},
        )

    def _shutdown(self, runtime):
        receipt = runtime.shutdown(timeout=5)
        self.assertTrue(receipt["completed"], receipt)

    def test_node_ipc_dispatch_admission_keyed_replay_stream_and_topic(self):
        node = _Node()
        registration, denied, client = self._register(nc.NodeControl, node, "node-control")
        with nc.encode_envelope(NODE) as request:
            with client.node_info(request) as response:
                self.assertEqual(nc.decode_response("node_info", response),
                                 {**NODE, "nodeBoardId": OTHER_BOARD_ID,
                                  "nodeName": "测试节点", "capacity": 1, "ledgerId": LEDGER})

        key = f"{BOARD_ID}_dispatch"
        dispatch = cc.with_call_id(client.dispatch_attempt, key)
        fact = LAUNCH
        with nc.encode_envelope(fact) as request:
            with self.assertRaises(AdmissionDenied) as refused:
                cc.with_call_id(denied.dispatch_attempt, key)(request)
            self.assertEqual(int(refused.exception.code), 724)
            self.assertEqual(refused.exception.transport_phase, "pre_dispatch")
            self.assertEqual(node.dispatches, 0)
            for _ in range(2):
                with dispatch(request) as response:
                    self.assertEqual(nc.decode_response("dispatch_attempt", response), {**ATTEMPT, "requestSha256": DIGEST, "status": "accepted"})
            with self.assertRaises(AdmissionDenied) as refused:
                cc.with_call_id(client.dispatch_attempt, f"{OTHER_BOARD_ID}_dispatch")(request)
            self.assertEqual(refused.exception.transport_phase, "pre_dispatch")
        with nc.encode_envelope({**fact, "generation": 2}) as request:
            with self.assertRaises(CallIdConflict) as conflict:
                dispatch(request)
        self.assertEqual(int(conflict.exception.code), 721)
        self.assertEqual(node.dispatches, 1)

        archive_fact = {**ATTEMPT, "archiveSha256": DIGEST}
        with nc.encode_envelope(archive_fact) as request, client.pull_archive(request) as stream:
            chunks = []
            for chunk in stream:
                with chunk:
                    chunks.append(nc.decode_chunk(chunk))
        self.assertEqual(chunks, [(0, b"archive"), (1, b""), (2, b"\x00\xff")])
        self.assertEqual(node.archive_request, archive_fact)
        with client.node_changed() as subscription:
            with nc.encode_hint(19) as hint:
                registration.publisher("node_changed").publish(hint)
            delivery = next(subscription)
            with delivery.value as hint:
                self.assertEqual(nc.decode_hint(hint), 19)

    def test_execution_sink_round_trips_on_private_ipc(self):
        sink = _ExecutionSink()
        _, uncredentialed, client = self._register(nc.NodeExecutionSink, sink, "execution")
        node_credential = cc.with_call_options(uncredentialed, metadata={"token": "node-control"})
        fact = {**ATTEMPT, "receipt": {"path": "receipt.json", "sha256": DIGEST}}
        with nc.encode_envelope(fact) as request:
            with self.assertRaises(AdmissionDenied):
                node_credential.submit_result(request)
            with client.submit_result(request) as response:
                self.assertEqual(nc.decode_response("submit_result", response), {"accepted": True})
        self.assertEqual(sink.result, fact)
        with nc.encode_envelope(ATTEMPT) as request, client.cancel_state(request) as response:
            self.assertEqual(nc.decode_response("cancel_state", response), {"cancelRequested": False})

    def test_catalog_snapshot_stream_collects_large_snapshots_and_fails_closed(self):
        class CatalogNode(_Node):
            def get_catalog_snapshot(self, request):
                _incoming("get_catalog_snapshot", request)
                for seq, data in enumerate(self.chunks):
                    yield nc.encode_chunk(seq, data)

        resource = CatalogNode()
        root = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ["HMB_CHECKS_TMPDIR"]))
        runtime = cc.Runtime(inherit_env=False)
        self.addCleanup(self._shutdown, runtime)
        ipc_root = None if os.name == 'nt' else str(Path(root).resolve())
        runtime.set_local_endpoint(root=ipc_root)
        runtime.set_server(admission_hook=_admission('catalog'))
        registration = runtime.register(nc.NodeControl, resource, name=nc.NodeControl.__name__)
        endpoint = NodeEndpoint(NODE['nodeId'], runtime.server_address(), ipc_root)
        client = NodeClient(BOARD_ID, {NODE['nodeId']: NodeTarget('catalog', lambda: endpoint)})
        self.addCleanup(client.close)
        facts = {
            "harnesses": [{"harness": "codex", "status": "ready",
                           "reason": {"code": "fixture", "params": {"blob": "星" * nc.MAX_CHUNK_BYTES}}}],
            "catalogCurrent": [], "modelServices": [], "buddies": [],
        }
        large = {**facts, "catalogDigest": nc.catalog_snapshot_digest(facts)}
        raw = json.dumps(large, ensure_ascii=False).encode()
        resource.chunks = [raw[i:i + nc.MAX_CHUNK_BYTES] for i in range(0, len(raw), nc.MAX_CHUNK_BYTES)]
        self.assertEqual(client.get_catalog_snapshot(NODE), large)
        resource.chunks = resource.chunks[:-1]
        with self.assertRaises(BoardError) as broken:
            client.get_catalog_snapshot(NODE)
        self.assertEqual(broken.exception.code, 'NODE_CATALOG_STREAM')
        resource.chunks = [b'x' * nc.MAX_CHUNK_BYTES] * (1 + nc.MAX_SNAPSHOT_BYTES // nc.MAX_CHUNK_BYTES)
        with self.assertRaises(BoardError) as big:
            client.get_catalog_snapshot(NODE)
        self.assertEqual(big.exception.code, 'NODE_CATALOG_TOO_LARGE')
        self.assertEqual(registration.active_subscribers, 1)
