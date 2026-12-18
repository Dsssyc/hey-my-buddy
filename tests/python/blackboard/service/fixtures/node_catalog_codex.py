"""A model-free Codex CLI used through the execution node's native probes."""
import json
import sys


if "--version" in sys.argv:
    print("codex-cli 0.157.0")
elif sys.argv[1:] == ["login", "status"]:
    print("Logged in using ChatGPT")
else:
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            continue
        method = message["method"]
        result = {}
        if method == "account/read":
            result = {"account": {"type": "chatgpt", "planType": "plus"}}
        elif method == "model/list":
            result = {"data": [{"model": "fixture-model", "displayName": "Fixture",
                                "supportedReasoningEfforts": [{"reasoningEffort": "low"}]}], "nextCursor": None}
        elif method == "config/read":
            result = {"config": {}}
        elif method == "thread/delete":
            if message["params"]["threadId"] != "owned-session":
                raise AssertionError("Node forwarded deletion of an unowned session")
        elif method not in ("initialize", "config/read"):
            raise AssertionError(f"Unexpected Codex operation: {method}")
        print(json.dumps({"id": message["id"], "result": result}), flush=True)
