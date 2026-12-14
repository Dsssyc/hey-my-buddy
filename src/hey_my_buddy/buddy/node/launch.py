"""Publish the POSIX execution root before replacing the launcher in place."""
import os
from pathlib import Path
import sys

from ...json_codec import decode_strict_json
from ...private_files import read_bytes
from ...protocol.execution import fsync_json, self_process_identity


def main():
    launch_file = Path(sys.argv[1])
    gate = int(sys.argv[2])
    launch = decode_strict_json(read_bytes(launch_file))
    fsync_json(launch_file.with_name("spawn.marker"),
               {"attempt": launch["attempt"], "processIdentity": self_process_identity(None)}, immutable=True)
    os.close(gate)
    command = launch["command"]
    os.execvpe(command[0], command, os.environ)


if __name__ == "__main__":
    main()
