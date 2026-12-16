"""Process cutpoints for real IPC tests. All C-Two calls remain live."""
from contextlib import closing
import signal
import time
from pathlib import Path
import sys

from hey_my_buddy.buddy.node import archive, daemon, supervisor

from buddy.node.fixture_execution import wait_for


class CutpointSupervisor(supervisor.Supervisor):
    def _observe(self, key, identity):
        directory = key.directory(self.root) / "files"
        if (directory / "observe-race").exists():
            (directory / "observe-race").unlink()
            (directory / "observing").touch()
            wait_for(directory / "acknowledged")
            until = time.monotonic() + 5
            while True:
                code, evidence = super()._observe(key, identity)
                if evidence in {"identity-absent", "job-empty"}:
                    return code, evidence
                if time.monotonic() >= until:
                    raise TimeoutError("execution did not exit during the observation")
                time.sleep(0.01)
        return super()._observe(key, identity)


class CutpointArchives(archive.Archives):
    def finish_sealing(self, key):
        if (self.root / "block-seal").exists():
            (self.root / "sealing").touch()
            wait_for(self.root / "release-seal")
        super().finish_sealing(key)


class CutpointControl(daemon._BoardControl):
    def pull_archive(self, request):
        stream = super().pull_archive(request)
        with closing(stream):
            yield next(stream)
            if (self.node.root / "block-stream").exists():
                (self.node.root / "stream-blocked").touch()
                wait_for(self.node.root / "release-stream")
            yield from stream

    def node_info(self, request):
        if (self.node.root / "block-info").exists():
            (self.node.root / "block-info").unlink()
            (self.node.root / "info-blocked").touch()
            wait_for(self.node.root / "release-info")
        return super().node_info(request)


class CutpointDaemon(daemon.NodeDaemon):
    def _supervisor(self):
        return CutpointSupervisor(self.root, self.ledger, self.archives, self.draining)


def main():
    daemon._BoardControl = CutpointControl
    daemon.Archives = CutpointArchives
    root = Path(sys.argv[1])
    real_popen = supervisor.owned_popen
    real_write = supervisor.fsync_json

    def held_write(path, *args, **kwargs):
        if path.name == "spawn.intent" and (root / "block-admission").exists():
            (root / "admitted").touch()
            wait_for(root / "release-admission")
        return real_write(path, *args, **kwargs)

    def held_popen(argv, **kwargs):
        if (root / "block-intent").exists():
            (root / "intent-written").touch()
            wait_for(root / "release-intent")
        if (root / "block-marker").exists():
            stage = """import os, sys
from pathlib import Path
from buddy.node.fixture_execution import wait_for
root = Path(sys.argv[1])
(root / "popen-returned").touch()
wait_for(root / "release-marker")
os.execv(sys.argv[2], sys.argv[2:])
"""
            argv = [sys.executable, "-c", stage, str(root), *argv]
        return real_popen(argv, **kwargs)

    supervisor.owned_popen = held_popen
    supervisor.fsync_json = held_write
    node = CutpointDaemon(root, board_state=root)
    signal.signal(signal.SIGTERM, lambda *_: node.request_stop())
    node.run()


if __name__ == "__main__":
    main()
