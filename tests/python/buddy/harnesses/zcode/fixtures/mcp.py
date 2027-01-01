"""Exercise the private carrier's stdio handshake in the offline ZCode fixtures."""

import json
import os
import subprocess


def list_private_tools(servers):
    for server in servers:
        env = {**os.environ, **{item["name"]: item["value"] for item in server.get("env", [])}}
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        result = subprocess.run(
            [server["command"], *server["args"]], env=env,
            input=json.dumps(request) + "\n", stdout=subprocess.PIPE,
            encoding="utf-8", timeout=5, check=True)
        assert json.loads(result.stdout)["result"]["tools"]
