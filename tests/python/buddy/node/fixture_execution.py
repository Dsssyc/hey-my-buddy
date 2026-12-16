"""Model-free execution with the real private sink transport."""
import hashlib
import os
from pathlib import Path
import sys
import time

from hey_my_buddy.buddy.node.sink_client import ExecutionSinkClient
from hey_my_buddy.json_codec import canonical_json, decode_strict_json
from hey_my_buddy.private_files import publish_bytes, read_bytes
from hey_my_buddy.protocol.execution import RECEIPT, self_process_identity
from hey_my_buddy.protocol.process_identity import install_native_process_journal, native_process_journal_path


def wait_for(path):
    until = time.monotonic() + 45
    while not path.exists():
        if time.monotonic() >= until:
            raise TimeoutError(path)
        time.sleep(0.02)


def reference(directory, name, data):
    publish_bytes(directory / name, data)
    return {"path": name, "sha256": hashlib.sha256(data).hexdigest()}


def main():
    mode = sys.argv[1]
    assert "HMB_AGENT_CREDENTIAL_FILE" not in os.environ
    assert "C2_RELAY_ANCHOR_ADDRESS" not in os.environ
    client = ExecutionSinkClient.from_environment()
    directory = client.directory
    with (directory / "spawns").open("a", encoding="utf-8") as log:
        log.write(f"{os.getpid()}\n")
        log.flush()
        os.fsync(log.fileno())
    binding = {name: client.binding[name] for name in ("taskId", "attemptId", "generation")}
    if os.name == "nt":
        marker = decode_strict_json(read_bytes(directory.parent / "spawn.marker"))
        identity = self_process_identity(marker["processIdentity"]["jobName"])
    else:
        identity = self_process_identity(None)
        install_native_process_journal(native_process_journal_path(directory, identity), binding)
    process = reference(directory, "process.json", canonical_json(identity).encode())
    assert client.call("submit_progress", processIdentity=process, identityConfirmed=True)["accepted"]
    publish_bytes(directory / "started", b"")
    if mode == "crash":
        os._exit(17)
    if mode in {"wait", "large", "hold", "cancel"}:
        if mode == "cancel":
            until = time.monotonic() + 45
            while not client.call("cancel_state")["cancelRequested"]:
                if time.monotonic() >= until:
                    raise TimeoutError("cancel")
                time.sleep(0.05)
            client.close()
            return
        wait_for(directory / "finish")
    receipt = reference(directory, RECEIPT, canonical_json({
        **binding, "version": 2, "createdAt": "2000-01-01T00:00:00Z",
        "report": {"status": "ok", "shutdownConfirmed": True, "result": {}},
    }).encode())
    if mode == "receipt-only":
        os._exit(18)
    artifacts = []
    if mode == "large":
        artifacts.append(reference(directory, "artifact.bin", os.urandom(16 * 1024 * 1024)))
    assert client.call("submit_result", receipt=receipt, artifacts=artifacts)["accepted"]
    publish_bytes(directory / "acknowledged", b"")
    if mode == "hold":
        wait_for(directory / "exit")
    client.close()


if __name__ == "__main__":
    main()
