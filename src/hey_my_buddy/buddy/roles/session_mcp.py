"""Session-private stdio MCP carrier for the Worker's shared session tools.

This module is only the native carrier of the Worker role's session tools: it
frames the session's stdio JSON-RPC (``initialize``, ``tools/list``,
``tools/call``, ``ping``) and hands every tool call to
:func:`hey_my_buddy.buddy.roles.worker_services.call_session_tool`, which owns
the three-field finish contract, the turn-ended, attention-outstanding and
inquiry-pending completion refusals, the journal replay and the signed
receipts and refusal envelopes. Nothing here decides an outcome, reads the
board or mutates state, and the journal stays read-only from this process.

The native wrapper may surface an ``isError`` tool response as a *successful*
tool result, so the owning controller imports an outcome only after it
independently verified the signature and correlated the native root tool call
using its native root evidence and shared receipt primitives; the role's
refusal envelope keeps that path recoverable for a corrected same-turn retry.
A success receipt, the native root completion, the session close and the real
shutdown evidence remain the separate facts they were.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ...text import configure_utf8_output
from ...private_files import read_text
from ...json_codec import canonical_json, decode_strict_json
from ...protocol.turn_output import MAX_OUTCOME_BYTES
from . import worker_services
from .snapshot_mcp import publish_mcp_ready


def respond(message: dict, configuration: dict) -> dict | None:
    if "id" not in message:
        return None
    method = message.get("method")
    result: dict = {}
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "hey-my-buddy", "version": "1"}}
    elif method == "tools/list":
        tools = worker_services.session_tools(delegation_authority=configuration.get("delegationAuthority") is True,
            checkpoint="toolNames" not in configuration or "hey_my_buddy_checkpoint" in configuration["toolNames"],
            prior_sessions=bool(configuration.get("priorSessions")))
        if "toolNames" in configuration:
            tools = [tool for tool in tools if tool["name"] in configuration["toolNames"]]
        result = {"tools": tools}
    elif method == "tools/call":
        params = message.get("params") or {}
        result = (worker_services.call_session_tool(params.get("name"), params.get("arguments"), configuration)
                  if "toolNames" not in configuration or params.get("name") in configuration["toolNames"] else None)
        if result is None:
            result = {"isError": True, "content": [{"type": "text", "text": "unknown finish tool"}]}
    elif method != "ping":
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "unknown method"}}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


def main() -> int:
    configure_utf8_output()
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    config_path = Path(args.config)
    configuration = json.loads(read_text(config_path))
    ready = False
    while raw := sys.stdin.buffer.readline(MAX_OUTCOME_BYTES + 16384):
        try:
            message = decode_strict_json(raw)
            if not isinstance(message, dict):
                return 1
            response = respond(message, configuration)
            if response is not None:
                sys.stdout.buffer.write((canonical_json(response) + "\n").encode("utf-8"))
                sys.stdout.buffer.flush()
                if not ready and message.get("method") == "tools/list":
                    publish_mcp_ready(config_path.parent)
                    ready = True
        except (ValueError, TypeError, KeyError, RecursionError):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
