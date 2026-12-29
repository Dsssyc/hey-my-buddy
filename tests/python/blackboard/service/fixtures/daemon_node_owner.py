"""Real unified daemon with narrow, file-gated node-owner race cutpoints."""
import os
from pathlib import Path
import time

from blackboard.service.fixtures import daemon_with_catalog
from hey_my_buddy.buddy.node import daemon as node_daemon, supervisor


root = Path(os.environ["HMB_STATE_DIR"]).resolve()
node_root = root / "local-node"
prepare = supervisor.Supervisor._prepare_launch_input
submit = node_daemon._ExecutionSink.submit_result


def gate(name):
    marker = node_root / name
    if not marker.exists():
        return
    (node_root / (name + "-entered")).touch()
    deadline = time.monotonic() + 40
    while marker.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError(name)
        time.sleep(0.02)


def prepared(self, key, reference, download, startup_path, cancel):
    result = prepare(self, key, reference, download, startup_path, cancel)
    gate("hold-prepared-input")
    return result


def submitted(self, request):
    result = submit(self, request)
    gate("hold-result-return")
    return result


supervisor.Supervisor._prepare_launch_input = prepared
node_daemon._ExecutionSink.submit_result = submitted


if __name__ == "__main__":
    raise SystemExit(daemon_with_catalog.main())
