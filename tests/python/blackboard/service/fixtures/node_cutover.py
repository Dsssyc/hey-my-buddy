"""Fault injection around real Blackboard transactions and the real Node transport."""
import os
import json
from pathlib import Path
import shutil
import time

from c_two.error import ResourceClosed

from hey_my_buddy.blackboard.service.daemon import main
from hey_my_buddy.blackboard.service.execution_scheduler import ExecutionScheduler
from hey_my_buddy.protocol.node_client import NodeClient


def install_cutpoints(state):
    dispatch = ExecutionScheduler._dispatch
    call = NodeClient.call
    query = NodeClient.query_attempt
    pull = NodeClient.pull_archive

    def wait_before_dispatch(self, row, binding):
        if (state / "hold-dispatch").exists():
            (state / "admitted-before-dispatch").touch()
            until = time.monotonic() + 25
            while (state / "hold-dispatch").exists():
                if time.monotonic() > until:
                    raise TimeoutError("Test did not release dispatch")
                time.sleep(0.02)
        return dispatch(self, row, binding)

    def lose_cleanup_reply(self, method, fact, **kwargs):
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
        old = state / "replay-old-archive.json"
        if fact['generation'] == 2 and old.exists():
            # The recorded old archive was pulled and hashed over the real Node
            # transport. Present its matching advertised digests to exercise the
            # independent generation and dispatch fence in the live Blackboard.
            shutil.copyfile(state / "old-archive.tar", destination)
            return destination
        return pull(self, fact, destination, **kwargs)

    ExecutionScheduler._dispatch = wait_before_dispatch
    NodeClient.call = lose_cleanup_reply
    NodeClient.query_attempt = stale_query
    NodeClient.pull_archive = stale_pull


if __name__ == "__main__":
    install_cutpoints(Path(os.environ["HMB_STATE_DIR"]))
    raise SystemExit(main())
