"""Offline fixtures for the native snapshot query carriers."""
import hashlib
import json
from pathlib import Path

from hey_my_buddy.buddy.harnesses.snapshot_mount import prepare_snapshot_mount
from hey_my_buddy.private_files import publish_snapshot
from hey_my_buddy.protocol.tool_evidence import judge_tool_evidence, read_tool_calls


def mount_snapshot(request):
    state = Path(request.private_state.state_dir)
    reference, _ = publish_snapshot(state, "routing", "fixture", {
        "task": "Frozen fixture input", "routingMode": "fast" if request.permission == "none" else "review", "domainNodes": [], "buddies": [], "preferences": [],
    }, round=1)
    mount = prepare_snapshot_mount(
        invocation_root=Path(request.private_state.invocation_root), state_dir=state,
        identity=request.identity.to_payload(),
        input_sha256=hashlib.sha256(request.input_text.encode()).hexdigest(),
        snapshot={"namespace": "routing", "owner": "fixture", "round": 1, "reference": reference})
    return type(request).from_payload({
        **request.to_payload(), "snapshotQuery": mount.to_payload(), "outputSchema": None,
    })


def decision():
    return {"buddyId": None, "domainNodeId": None, "taskType": "change", "note": "fixture decision",
            "evidence": [{"kind": "modelProfile", "ref": "fixture profile"}]}


def assert_snapshot_run(test, request, result, *, query_calls=2):
    test.assertEqual(result.end.status, "ok", result.end.message)
    test.assertTrue(result.completion_evidence.stream_end)
    test.assertEqual(result.value.parsed.value, decision())
    test.assertIsNone(result.value.raw)
    test.assertEqual(result.value.correction_count, 1)
    test.assertEqual(result.value.schema_status, "valid")
    evidence = result.tool_evidence.value
    state = Path(request.private_state.state_dir)
    test.assertEqual(evidence["version"], 4)
    test.assertEqual(len(evidence["nativeIdentity"]), 1)
    test.assertEqual(evidence["toolCalls"], query_calls + 2)
    test.assertIsNone(judge_tool_evidence(evidence, request.permission, state_dir=state,
                                         decision_call_id=result.value.call_id))
    calls = list(read_tool_calls(evidence, state_dir=state))
    test.assertTrue(all(call["sessionServiceVerified"] for call in calls))
    test.assertTrue(evidence["streamComplete"])
    test.assertEqual({call["outcome"] for call in calls}, {"success", "failure"})
    if query_calls:
        coverage = next(ref for ref in result.evidence_refs if ref.kind == "snapshot-coverage")
        raw = Path(coverage.location).read_bytes()
        test.assertEqual(hashlib.sha256(raw).hexdigest(), coverage.sha256)
        test.assertEqual(len(json.loads(raw)), 1)
