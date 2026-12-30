"""Bound native event receipts for private, deterministic Router fixtures."""
from hey_my_buddy.json_codec import canonical_json
from hey_my_buddy.protocol.tool_evidence import ToolEventEvidence, normalize_tool_event


def tool_receipt(binding, tool_calls=0, *, state_dir, native_identity=None, stream_complete=True,
                 tool_name=None, outcomes=None, decision_submission=False):
    identity = native_identity or {"sessionId": "private-fixture-session"}
    names = {"dsh": "read", "codex": "commandExecution", "claude": "Read", "zcode": "Read"}
    submit = "submit_decision" if binding["harness"] == "codex" else "mcp__hey_my_buddy_snapshot__submit_decision"
    collector = ToolEventEvidence(binding, state_dir=state_dir,
                                  session_service_tools=[submit] if decision_submission else ())
    for number in range(tool_calls):
        for phase in ("start", "end"):
            collector.observe(normalize_tool_event(binding["harness"], {
                "nativeIdentity": identity, "callId": f"fixture-call-{number}",
                "toolName": tool_name or names[binding["harness"]], "phase": phase,
                "outcome": outcomes[number] if phase == "end" and outcomes is not None else "unknown",
            }))
    keys = ()
    receipt = {"nativeIdentity": identity}
    if decision_submission:
        call_id = "fixture-submission"
        for phase in ("start", "end"):
            collector.observe(normalize_tool_event(binding["harness"], {
                "nativeIdentity": identity, "callId": call_id, "toolName": submit, "phase": phase,
                "outcome": "success" if phase == "end" else "unknown",
            }))
        keys = ((canonical_json(identity), call_id),)
        receipt["decisionCallId"] = call_id
    receipt["toolEvidence"] = collector.finish([identity], stream_complete, verified_session_calls=keys)
    return receipt


def claim_tool_receipt(claim, tool_calls=0, *, state_dir, **options):
    options.setdefault("decision_submission", claim["decisionInput"].get("protocolVersion") == 21
                       and claim["decisionInput"].get("kind", "select") == "select")
    return tool_receipt({"harness": claim["decisionInput"]["buddy"]["harness"],
                         "taskId": claim["task"]["taskId"],
                         "attemptId": claim["attempt"]["attemptId"],
                         "generation": claim["attempt"]["generation"]}, tool_calls,
                        state_dir=state_dir, **options)
