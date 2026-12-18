"""Fault injection around real Blackboard transactions and the real Node transport."""
import os
import json
from pathlib import Path
import shutil
import time

from c_two.error import ResourceClosed

from hey_my_buddy.cli import daemon
from hey_my_buddy.protocol.execution import fsync_json
from hey_my_buddy.blackboard.service.execution_scheduler import ExecutionScheduler


def install_cutpoints(state):
    dispatch = ExecutionScheduler._dispatch
    call = daemon.LocalNode.call
    query = daemon.LocalNode.query_attempt
    pull = daemon.LocalNode.pull_archive

    def wait_before_dispatch(self, row, binding):
        if (state / "hold-dispatch").exists():
            (state / "admitted-before-dispatch").touch()
            until = time.monotonic() + 25
            while (state / "hold-dispatch").exists():
                if time.monotonic() > until:
                    raise TimeoutError("Test did not release dispatch")
                time.sleep(0.02)
        return dispatch(self, row, binding)

    def lose_cleanup_reply(self, method, fact=None, **kwargs):
        reply = call(self, method, fact, **kwargs)
        if method == "cleanup_archive" and (state / "lose-cleanup-reply").exists():
            (state / "cleanup-reply-lost").touch()
            raise ResourceClosed("Test discarded an already committed cleanup reply")
        return reply

    def stale_query(self, fact):
        reply = query(self, fact)
        old = state / "replay-old-archive.json"
        if fact['generation'] == 2 and reply['status'] == 'archived' and old.exists():
            return reply | json.loads(old.read_text())
        return reply

    def stale_pull(self, fact, destination, **kwargs):
        capture = state / "copy-old-archive"
        if fact["generation"] == 1 and capture.exists():
            result = pull(self, fact, destination, **kwargs)
            reply = query(self, fact)
            shutil.copyfile(destination, state / "old-archive.tar")
            fsync_json(state / "replay-old-archive.json",
                       {name: reply[name] for name in ("archiveSha256", "receiptSha256")})
            return result
        old = state / "replay-old-archive.json"
        if fact['generation'] == 2 and old.exists():
            # The recorded old archive was pulled and hashed over the real Node
            # transport. Present its matching advertised digests to exercise the
            # independent generation and dispatch fence in the live Blackboard.
            shutil.copyfile(state / "old-archive.tar", destination)
            return destination
        return pull(self, fact, destination, **kwargs)

    ExecutionScheduler._dispatch = wait_before_dispatch
    daemon.LocalNode.call = lose_cleanup_reply
    daemon.LocalNode.query_attempt = stale_query
    daemon.LocalNode.pull_archive = stale_pull


if __name__ == "__main__":
    install_cutpoints(Path(os.environ["HMB_STATE_DIR"]))
    if capacity := os.environ.get("HMB_TEST_NODE_CAPACITY"):
        start_node = daemon.start_node
        def start_with_shared_capacity(service, board_id, local):
            node = start_node(service, board_id, local)
            node.runtime.node_identity["capacity"] = int(capacity)
            return node
        daemon.start_node = start_with_shared_capacity
    raise SystemExit(daemon.main())
