"""Synthetic native answers and a one-shot lost reply in real execution processes."""
import os

if os.environ.get("HMB_TEST_NODE_FEEDBACK") and os.environ.get("HMB_NODE_EXECUTION"):
    import json
    from pathlib import Path

    from c_two.error import ResourceClosed
    from hey_my_buddy.buddy.harnesses.registry import run_seam
    from hey_my_buddy.buddy.harnesses.run_contract import (
        NativeIdentity, RunEnd, RunResult, RunValue, StopEvidence, StopLayer,
    )
    from hey_my_buddy.buddy.node.sink_client import ExecutionSinkClient
    from hey_my_buddy.buddy.roles.router import DecisionAdapter
    from hey_my_buddy.protocol import maintenance
    from blackboard.routing.fixtures.router_tool_receipt import claim_tool_receipt
    from blackboard.routing.fixtures.snapshot_coverage import read_sections

    credential = json.loads(Path(os.environ["HMB_NODE_EXECUTION"]).read_text())
    startup = json.loads((Path(credential["directory"]) / "execution-input.json").read_text())
    state = Path(startup["stateDir"])
    claim = startup["claim"]
    original = ExecutionSinkClient._call

    def lost_reply(self, method, facts):
        result = original(self, method, facts)
        if method in ("maintenance_answer", "profile_answer") and "feedback" in result:
            marker = state / (method + ".lost")
            try:
                marker.touch(exist_ok=False)
            except FileExistsError:
                (state / (method + ".replayed")).touch()
            else:
                raise ResourceClosed("Test dropped the synchronous reply after the Blackboard committed it")
        return result

    def run(request, *, observer, services, cancelled):
        document = claim["decisionInput"]
        refs = []
        if "maintenanceRunId" in document:
            packet = maintenance.read(state, document["maintenanceRunId"], document["snapshot"]["reference"])
            answer = {
                "newNodes": [{"id": "software", "name": "Software", "definition": "Software work", "parentId": None}],
                "merges": [],
                "classifications": [{"runId": run_id, "domainNodeId": "software", "taskType": "debug"}
                                    for run_id in packet["classificationRunIds"]],
                "summaries": [{"kindId": kind["kindId"], "text": "Parser repair", "citations": kind["citationRunIds"][:1]}
                              for kind in packet["kinds"]],
            }
            queries = [({"runIds": [item["runId"]]}, True) for item in packet["microTasks"]]

            def finish(index, count):
                if index == len(queries) - 1:
                    response = observer({"settled": True, "rawAnswer": json.dumps(answer), "toolCalls": count,
                                         "sessionToolCalls": count, "toolMarkerFrames": 0, "deniedInteractions": 0})
                    assert response.action == "continue", response

            native, tool_evidence, refs = read_sections(
                claim, state, queries, mount=request.snapshot_query, after_query=finish)
        else:
            answer = {"positioning": "Synthetic profile", "claims": [{"polarity": "strength",
                      "claim": "Handles code tasks", "sourceUrl": "https://example.invalid/profile",
                      "sourceDate": "2026-01-01", "sourceKind": "vendor"}], "correspondences": []}
            native = {"sessionId": "fake-profile-native"}
            tool_evidence = claim_tool_receipt(claim, state_dir=state, native_identity=native)["toolEvidence"]
        return RunResult(identity=request.identity, harness=request.harness, end=RunEnd(status="ok", native_exit_code=0),
                         model_responded=True, native_identity=NativeIdentity(session_id=native["sessionId"]),
                         evidence_refs=refs, value=RunValue(schema_status="valid", raw=json.dumps(answer)),
                         tool_evidence=tool_evidence, stop_evidence=StopEvidence(native=StopLayer(group_state="gone")))

    ExecutionSinkClient._call = lost_reply
    DecisionAdapter.available = lambda self: (True, None)
    module = run_seam("dsh")
    module.run = run
    module.check_preparation = lambda *args, **kwargs: None
    module.native_evidence = lambda *args, **kwargs: {}
