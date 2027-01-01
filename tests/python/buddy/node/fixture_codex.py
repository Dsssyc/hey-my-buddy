"""Native Codex fixture with a portable edit, a hold gate, and session deletion."""
import json
import os
from pathlib import Path
import sys

from buddy.node.fixture_execution import wait_for
from hey_my_buddy.paths import native_path


def main(state):
    fixtures = Path(__file__).parents[1] / "harnesses" / "codex" / "fixtures"
    sys.path.insert(0, str(fixtures))
    import mock_codex as codex

    os.environ["HMB_CODEX_FIXTURE_CASE"] = "portable-workspace"
    os.environ["HMB_CODEX_FIXTURE_STATE"] = str(state / "threads.json")
    session_dir = state / "sessions"
    session_dir.mkdir(exist_ok=True)
    send_native = codex.send
    managed_summary = None

    def send(reply):
        result = reply.get("result", {})
        models = result.get("data", [])
        if models and models[0].get("model") == "fixture-model":
            models.append(models[0] | {"id": "other-model", "model": "other-model", "isDefault": False})
        if "thread" in result and not result["thread"]["turns"]:
            thread = result["thread"]
            (session_dir / f'{thread["id"]}.json').write_text(json.dumps(thread), encoding="utf-8")
        item = reply.get("params", {}).get("item", {})
        if managed_summary and item.get("phase") == "final_answer" and item.get("text"):
            output = json.loads(item["text"])
            output["outcome"]["summary"] = managed_summary
            item["text"] = json.dumps(output)
        send_native(reply)

    def requests(source):
        nonlocal managed_summary
        for raw in source:
            request = json.loads(raw)
            method = request.get("method")
            if method == "thread/delete":
                thread_id = request["params"]["threadId"]
                (session_dir / f"{thread_id}.json").unlink()
                saved = codex.read_state()
                del saved["threads"][thread_id]
                codex.write_state(saved)
                send_native({"id": request["id"], "result": {}})
                continue
            if method == "turn/start":
                params = request["params"]
                prompt = params["input"][0]["text"]
                cwd = Path(params.get("cwd") or codex.read_state()["threads"][params["threadId"]]["cwd"])
                if "MATRIX_MANAGED" in prompt:
                    assert cwd.name == "work"
                    marker = cwd / "folder-input"
                    if "MATRIX_REUSE" in prompt:
                        assert marker.read_text() == "folder evidence"
                    else:
                        assert not marker.exists()
                        marker.write_text("folder evidence", encoding="utf-8")
                    managed_summary = f"Opened {marker} under {cwd.parent.parent.parent}"
                    (state / "managed-cwd").write_text(str(cwd), encoding="utf-8")
                if "MATRIX_EDIT" in prompt:
                    native_path(cwd / "tracked.txt").write_bytes(b"matrix portable edit\n")
                if "MATRIX_HOLD" in prompt:
                    (state / "held").touch()
                    wait_for(state / "release")
                # The shared fixture uses this marker for its read-only folder check.
                params["input"][0]["text"] = "PORTABLE_FOLDER"
                raw = json.dumps(request)
            yield raw

    codex.send = send
    sys.stdin = requests(sys.stdin)
    codex.main()
