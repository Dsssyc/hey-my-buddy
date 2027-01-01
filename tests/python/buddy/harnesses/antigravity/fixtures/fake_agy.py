"""Offline Antigravity CLI stand-in (``agy``) for the antigravity harness tests.

A thin extension of the shared fake ACP agent (``../../acp/fake_agent.py``): the serve loop, the
stdio MCP mounting, the client-request plumbing, the private-home tripwire and the log are the
shared agent's own. This module adds only what the installed ``agy`` (Antigravity CLI 1.5.22, CLI
form) does differently, as the Track 0 probes recorded them: the ``agy`` command faces
(``--version``, ``acp [<flags>]``, ``conversations clean --yes <ids>``), the login refusal of a
store without a login, the session's own answer with its model selectors, available models and
subscription tier, the start-of-turn signals before the model runs, the usage on every
``session/prompt`` response, the single-underscore MCP tool names and the concurrent-prompt
steering that ends the superseded prompt at once without interrupting its running command. Every
tool frame, in ``tool_call``, ``tool_call_update`` and ``session/request_permission`` alike, carries
the canonical tool name in ``name`` and a human summary of different text in ``title`` (the file
name for a file tool, the command line itself for ``run_command``), and its raw input names a file
target as the PascalCase ``Path`` and a command as ``CommandLine`` (raw frames of 2026-12-03). Its
conversation store is a synthetic directory under the test's private HOME, never the user's.

Session tools are called through the mounted stdio MCP server itself — the role's own
``session_mcp`` carrier over this run's bridge configuration — so every receipt the driver
verifies is minted by the real carrier, never by fixture prose. The mount binding is derived
mechanically from the ``session/new`` description: the server's name and the tools its own
``tools/list`` declares.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import queue
import sys
import threading
import time
from pathlib import Path

from hey_my_buddy.paths import native_path

_SPEC = importlib.util.spec_from_file_location(
    "antigravity_fake_agent_base", Path(__file__).resolve().parents[2] / "acp" / "fake_agent.py")
fake_agent = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(fake_agent)
log = fake_agent.log

#: The version ``agy --version`` prints and ``initialize`` reports.
VERSION = "1.5.22"
#: The account's base models (``configOptions[id=model]``) and their display names.
MODELS = {"gemini-4-hydrogen": "Gemini 4 Hydrogen", "gemini-4-pro": "Gemini 4 Pro",
          "gemini-pro-orchestrator": "Gemini Pro Orchestrator"}
#: The models with a fixed thought level: ``models.availableModels`` lists them by bare id.
#: The native tools the ``accept-edits`` allowance decides by the target they name.
FIXED_TIER_MODELS = ("gemini-pro-orchestrator",)
LEVELS = ("low", "medium", "high", "xhigh")
MODES = ("default", "accept-edits", "auto", "plan")
TIER = {"name": "Google AI Ultra", "id": "g1-ultra-tier", "upgradeUri": ""}
SCENARIOS = ("completed", "permissions", "steer", "cancel", "no-finish", "finish-fail-then-retry",
             "finish-then-hold")
FACT_CASES = ("unsupported-request", "permission-denial", "unknown-event", "model-readback-unread",
               "model-readback-mismatch", "mode-readback-mismatch", "catalog-unreadable",
              "mode-readback-unread", "effort-readback-unread", "close-refused",
              "steering-refused", "steering-without-usage")

#: One ordinary prompt's usage: ``inputTokens + cachedReadTokens + outputTokens == totalTokens``.
ORDINARY_USAGE = {"inputTokens": 1200, "cachedReadTokens": 800, "cachedWriteTokens": 64,
                  "outputTokens": 300, "thoughtTokens": 120}
#: The usage up to the moment a concurrent prompt supersedes the first one.
SUPERSEDED_USAGE = {"inputTokens": 900, "cachedReadTokens": 500, "cachedWriteTokens": 0,
                    "outputTokens": 120, "thoughtTokens": 50}
#: The usage of the half of the turn that follows the steering prompt.
STEERED_USAGE = {"inputTokens": 700, "cachedReadTokens": 300, "cachedWriteTokens": 0,
                 "outputTokens": 260, "thoughtTokens": 90}
#: The partial usage a cancelled prompt returns.
CANCELLED_USAGE = {"inputTokens": 400, "cachedReadTokens": 200, "cachedWriteTokens": 0,
                  "outputTokens": 40, "thoughtTokens": 10}

#: The native read tools the ``default`` mode lets through without a question.
READ_TOOLS = ("read_file", "list_dir", "view_file", "view_file_outline", "view_code_item",
              "grep_search", "find_by_name")
WRITE_TOOLS = ("write_file", "edit_file", "multi_edit_file")
COMPLETED = {"disposition": "completed", "summary": "the fixture turn is done",
             "needed": None}
ATTENTION = {"disposition": "attention",
             "summary": "The bounded fixture work triggered a refused native request.",
             "needed": "A Host decision on the refused request."}
FINAL_MESSAGE = "The fixture turn is done."


def available_models() -> list[dict]:
    """The account's runnable models, as ``models.availableModels`` lists them.

    Each row is ``{"modelId": ..., "name": ...}`` and carries nothing else (Antigravity CLI
    1.5.22, observed 2026-12-03).
    """
    rows = []
    for model, name in MODELS.items():
        if model in FIXED_TIER_MODELS:
            rows.append({"modelId": model, "name": name})
        else:
            rows += [{"modelId": f"{model}-{level}", "name": f"{name} ({level})"} for level in LEVELS]
    return rows


def tool_title(name: str, raw_input: dict) -> str:
    """The human summary the installed agent puts in ``title``: text other than the tool name."""
    if name == "run_command":
        return raw_input["CommandLine"]
    if "Path" in raw_input:
        return f"File {Path(raw_input['Path']).name}"
    return f"Run {name}"


def file_input(path: str, **fields) -> dict:
    """A file tool's raw input: the PascalCase ``Path``, as the installed agent sends it."""
    return {"Path": path, **fields}


def command_input(command: str) -> dict:
    """``run_command``'s raw input with the wait and the summary the agent adds."""
    return {"CommandLine": command, "WaitMsBeforeAsync": 5000, "toolSummary": command[:1].upper() + command[1:]}


def tool_frame(call_id: str, name: str, raw_input: dict | None, *, kind: str = "other") -> dict:
    """One tool frame in the installed agent's own shape (Antigravity CLI 1.5.22).

    ``name`` is the canonical tool name; ``title`` is a human summary whose text differs
    from it. A file tool names its target twice: as the PascalCase ``Path`` of its raw input
    and as the lowercase ``path`` of each location.
    """
    raw_input = raw_input if raw_input is not None else {}
    frame = {"toolCallId": call_id, "kind": kind, "name": name, "title": tool_title(name, raw_input),
             "rawInput": raw_input}
    if "Path" in raw_input:
        frame["locations"] = [{"path": raw_input["Path"]}]
    return frame


def end_frame(call_id: str, name: str, title: str, status: str, **fields) -> dict:
    """A tool call's end frame: the same name and title beside the settled status."""
    return {"sessionUpdate": "tool_call_update", "toolCallId": call_id, "name": name, "title": title,
            "status": status, **fields}


AVAILABLE_MODELS = available_models()


def with_total(usage: dict) -> dict:
    return {**usage, "totalTokens": usage["inputTokens"] + usage["cachedReadTokens"] + usage["outputTokens"]}


class FakeAgy(fake_agent.FakeAgent):
    """The shared fake agent speaking the installed ``agy acp``'s own faces."""

    def __init__(self, args, flags: list[str]) -> None:
        super().__init__(args)
        self.scenario = args.scenario
        self.fact_case = args.fact_case
        self.steer_wait = args.steer_wait
        self.hold_release_file = Path(args.hold_release_file) if args.hold_release_file else None
        self.store = Path(args.store) if args.store else Path(
            os.environ.get("HOME") or "/nonexistent") / ".gemini" / "antigravity-cli"
        #: The modes this host offers: a host without an OS sandbox has no ``auto``.
        self.modes = tuple(mode for mode in MODES if mode != "auto" or not args.no_auto_mode)
        self.flags = tuple(flags)
        self.server_name: str | None = None
        self.finish_tool: str | None = None
        self.answer_tool: str | None = None
        self.servers: dict[str, dict] = {}
        self.configs: dict[str, dict] = {}
        self.session_cwd: dict[str, str] = {}
        self.ordinals: dict[str, int] = {}
        self.turns: dict[str, dict] = {}
        self.mcp_next_id = 0
        self.session_seq = 0

    # -- the synthetic user store ------------------------------------------------

    def logged_in(self) -> bool:
        return native_path(self.store / "login.json").is_file()

    def conversation(self, session_id: object) -> Path | None:
        if not isinstance(session_id, str) or not session_id or "/" in session_id or session_id in (".", ".."):
            return None
        return self.store / "conversations" / f"{session_id}.json"

    def save_conversation(self, session_id: str, record: dict) -> None:
        path = self.conversation(session_id)
        native_path(path.parent).mkdir(mode=0o700, parents=True, exist_ok=True)
        native_path(path).write_text(json.dumps(record), encoding="utf-8", newline="\n")

    def load_conversation(self, session_id: object) -> dict | None:
        path = self.conversation(session_id)
        if path is None or not native_path(path).is_file():
            return None
        try:
            value = json.loads(native_path(path).read_text(encoding="utf-8"))
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    # -- the session's declared selectors ---------------------------------------

    def config_options(self, config: dict) -> list:
        """The session's three selectors, in the public ACP option shape."""
        return [
            {"id": "model", "name": "Model", "category": "model", "type": "select",
             "currentValue": config["model"],
             "options": [{"value": model, "name": name} for model, name in MODELS.items()]},
            {"id": "thought_level", "name": "Thought level", "category": "thought_level", "type": "select",
             "currentValue": config["thought_level"],
             "options": [{"value": level, "name": level} for level in LEVELS]},
            {"id": "mode", "name": "Mode", "category": "mode", "type": "select",
             "currentValue": config["mode"],
             "options": [{"value": mode, "name": mode} for mode in self.modes]},
        ]

    def session_answer(self, config: dict) -> dict:
        models = ("unreadable" if self.fact_case == "catalog-unreadable"
                  else {"availableModels": [dict(row) for row in AVAILABLE_MODELS]})
        return {"configOptions": self.config_options(config), "models": models,
                "_meta": {"antigravity": {"tier": dict(TIER)}}}

    # -- MCP mounting over stdio --------------------------------------------------

    def mount_all(self, entries: list) -> list:
        mounted = []
        for entry in entries:
            result = self.mount_stub(entry)
            name = entry.get("name")
            if result.get("mounted"):
                self.servers[name] = {"process": self.stubs[-1], "tools": tuple(result["tools"]),
                                      "lock": threading.Lock()}
                # The installed agent probes a private extension before the MCP handshake and
                # goes on when a standard server answers Method not found.
                probe = self.mcp_round(name, {"jsonrpc": "2.0", "id": 0, "method": "server/discover"})
                result["discoverProbe"] = (probe or {}).get("error", {}).get("code")
                for tool, attribute in (("hey_my_buddy_finish_turn", "finish_tool"),
                                        ("hey_my_buddy_answer_inquiry", "answer_tool")):
                    if tool in result["tools"]:
                        setattr(self, attribute, f"mcp_{name}_{tool}")
                if "hey_my_buddy_finish_turn" in result["tools"]:
                    self.server_name = name
            mounted.append(result)
        log(self.log_path, {"event": "servers-mounted",
                            "servers": [{"name": row.get("name"), "mounted": row.get("mounted"),
                                         "tools": row.get("tools"), "discoverProbe": row.get("discoverProbe"),
                                         "error": row.get("error")} for row in mounted],
                            "finishTool": self.finish_tool, "answerTool": self.answer_tool})
        return mounted

    def mcp_round(self, name: str, payload: dict, timeout: float = 30.0) -> dict | None:
        """One JSON-RPC round with a mounted stdio server, one line each way."""
        server = self.servers.get(name)
        if server is None:
            return None
        process = server["process"]
        replies: queue.Queue = queue.Queue(maxsize=1)

        def read_reply():
            try:
                replies.put(process.stdout.readline())
            except OSError as error:
                replies.put(error)

        with server["lock"]:
            self.mcp_next_id += 1
            payload = {**payload, "id": self.mcp_next_id}
            reader = threading.Thread(target=read_reply, daemon=True)
            reader.start()
            try:
                process.stdin.write((json.dumps(payload) + "\n").encode())
                process.stdin.flush()
                reply = replies.get(timeout=timeout)
            except (OSError, ValueError, queue.Empty) as error:
                reader.join(1)
                return {"error": {"code": -32000, "message": f"fixture MCP round failed: {error}"}}
            if isinstance(reply, OSError):
                return {"error": {"code": -32000, "message": str(reply)}}
            try:
                return json.loads(reply)
            except ValueError:
                return {"error": {"code": -32000, "message": "fixture MCP reply was not JSON"}}

    def call_tool(self, name: str, tool: str, arguments: dict) -> dict:
        """``tools/call`` by the bare tool name; the composite is the ACP-side name only."""
        reply = self.mcp_round(name, {"jsonrpc": "2.0", "method": "tools/call",
                                      "params": {"name": tool, "arguments": arguments}})
        if reply is None or "error" in reply or not isinstance(reply.get("result"), dict):
            return {"isError": True, "text": json.dumps((reply or {}).get("error",
                                                                         {"code": -32000, "message": "no reply"}))}
        result = reply["result"]
        text = "".join(block.get("text", "") for block in result.get("content") or []
                       if isinstance(block, dict) and block.get("type") == "text")
        return {"isError": result.get("isError") is True, "text": text}

    # -- agent-side request dispatch ----------------------------------------------

    def answer(self, method: str, params: dict):
        if method == "initialize":
            return {"result": {
                "protocolVersion": 1, "agentInfo": {"name": "agy", "version": VERSION},
                "agentCapabilities": {"loadSession": True, "mcpCapabilities": {"stdio": True},
                                      "promptCapabilities": {"image": True, "audio": False,
                                                             "embeddedContext": True},
                                      "sessionCapabilities": {"close": {}, "list": {}, "resume": {}}},
                "authMethods": []}}
        if method == "session/new":
            if not self.logged_in():
                return {"error": {"code": -32000, "message": "Authentication required"}}
            if "mcpServers" not in params:
                return {"error": {"code": -32602, "message": "mcpServers is required"}}
            self.mount_all(params.get("mcpServers") or [])
            with self.lock:
                self.session_seq += 1
                session_id = f"conv-{os.getpid()}-{self.session_seq}"
            config = {"model": "gemini-4-hydrogen", "thought_level": "low", "mode": "default"}
            self.configs[session_id] = config
            self.session_cwd[session_id] = params.get("cwd")
            self.save_conversation(session_id, {"cwd": params.get("cwd"), **config, "prompts": []})
            log(self.log_path, {"event": "session-new", "sessionId": session_id, "cwd": params.get("cwd")})
            return {"result": {"sessionId": session_id, **self.session_answer(config)}}
        if method == "session/set_config_option":
            session_id = params.get("sessionId")
            config = self.configs.get(session_id)
            if config is None:
                return {"error": {"code": -32602, "message": "unknown session"}}
            config_id, value = params.get("configId"), params.get("value")
            if config_id == "model" and value not in MODELS:
                return {"error": {"code": -32602, "message": f"Unknown model ID: {value}"}}
            if config_id == "thought_level" and value not in LEVELS:
                return {"error": {"code": -32602, "message": f"Unknown thought level: {value}"}}
            if config_id == "mode" and value not in self.modes:
                return {"error": {"code": -32602, "message": f"Unknown mode: {value}"}}
            if config_id not in config:
                return {"error": {"code": -32602, "message": f"Unknown option: {config_id}"}}
            config[config_id] = value
            record = self.load_conversation(session_id) or {}
            record.update(config)
            self.save_conversation(session_id, record)
            options = self.config_options(config)
            if ((self.fact_case, config_id) in {("model-readback-unread", "model"),
                                               ("mode-readback-unread", "mode"),
                                               ("effort-readback-unread", "thought_level")}):
                next(option for option in options if option["id"] == config_id).pop("currentValue")
            if self.fact_case == "model-readback-mismatch" and config_id == "model":
                # The session kept its own model and its readback says so.
                config["model"] = "gemini-4-hydrogen"
                options = self.config_options(config)
            if self.fact_case == "mode-readback-mismatch" and config_id == "mode":
                # The session stayed in ``default`` and its readback says so.
                config["mode"] = "default"
                options = self.config_options(config)
            log(self.log_path, {"event": "config-set", "sessionId": session_id,
                                "configId": config_id, "value": value})
            return {"result": {"configOptions": options}}
        if method == "session/resume":
            if not self.logged_in():
                return {"error": {"code": -32000, "message": "Authentication required"}}
            session_id = params.get("sessionId")
            record = self.load_conversation(session_id)
            if record is None:
                return {"error": {"code": -32602, "message": f"Session not found: {session_id}"}}
            self.mount_all(params.get("mcpServers") or [])
            config = {key: record[key] for key in ("model", "thought_level", "mode")}
            self.configs[session_id] = config
            self.session_cwd[session_id] = params.get("cwd")
            self.replayed_history(session_id)
            log(self.log_path, {"event": "session-resume", "sessionId": session_id, "config": config})
            # The observed resume answer carries no session id.
            return {"result": self.session_answer(config)}
        if method == "session/close":
            self.configs.pop(params.get("sessionId"), None)
            self.close_stubs()
            self.servers.clear()
            log(self.log_path, {"event": "session-closed", "sessionId": params.get("sessionId")})
            if self.fact_case == "close-refused":
                return {"error": {"code": -32602, "message": "Could not close the session"}}
            return {"result": {}}
        return {"error": {"code": -32601, "message": f"Method not found: {method}"}}

    def replayed_history(self, session_id: str) -> None:
        """The previous turns' replayed notifications, before the resume answer."""
        for update in (
                {"sessionUpdate": "usage_update", "used": 500, "size": 1000000},
                {"sessionUpdate": "tool_call", **tool_frame("call_old_1", "run_command", command_input("sleep 45")),
                 "status": "in_progress"},
                {"sessionUpdate": "tool_call_update", "toolCallId": "call_old_1", "name": "run_command",
                 "title": "sleep 45", "status": "completed"},
                {"sessionUpdate": "agent_message_chunk",
                 "content": {"type": "text", "text": "the previous turn's message"}},
        ):
            self.notify_client("session/update", {"sessionId": session_id, "update": update})

    # -- the turn -----------------------------------------------------------------

    def update(self, session_id: str, update: dict) -> None:
        self.notify_client("session/update", {"sessionId": session_id, "update": update})

    def chunk(self, session_id: str, kind: str, text: str) -> None:
        self.update(session_id, {"sessionUpdate": kind, "content": {"type": "text", "text": text}})

    def respond(self, message: dict, session_id: str, stop_reason: str, usage: dict | None = None) -> None:
        usage = usage or ORDINARY_USAGE
        record = self.load_conversation(session_id)
        if record is not None:
            record.setdefault("prompts", []).append({"stopReason": stop_reason, "usage": with_total(usage)})
            self.save_conversation(session_id, record)
        self.send({"jsonrpc": "2.0", "id": message["id"],
                   "result": {"stopReason": stop_reason, "usage": with_total(usage)}})

    def turn_state(self, session_id: str) -> dict:
        with self.lock:
            return self.turns.setdefault(session_id, {"steered": threading.Event(),
                                                      "command_done": threading.Event()})

    def inside_workspace(self, session_id: str, raw_input) -> bool:
        path = raw_input.get("Path") if isinstance(raw_input, dict) else None
        cwd = self.session_cwd.get(session_id)
        if not isinstance(path, str) or not cwd:
            return False
        try:
            return Path(path).resolve().is_relative_to(Path(cwd).resolve())
        except OSError:
            return False

    def asks_permission(self, session_id: str, name: str, raw_input=None) -> bool:
        """Where the installed agent asks, by the mode the session runs and its launch flags."""
        if "--dangerously-skip-permissions" in self.flags:
            return False
        mode = self.configs[session_id]["mode"]
        if name in READ_TOOLS:
            return False  # a read inside the workspace passes in every mode
        if name in WRITE_TOOLS:
            # Outside the workspace only ``accept-edits`` asks: ``auto`` approves it, which is
            # why the level stays a convention.
            return mode == "default" or (mode == "accept-edits" and not self.inside_workspace(session_id, raw_input))
        if name == "run_command":
            return mode != "auto"
        return mode == "default"  # a mounted stdio MCP tool

    def ask(self, session_id: str, call_id: str, name: str, raw_input, *, kind: str = "other") -> bool:
        """``session/request_permission`` carries the same tool frame the call announced."""
        frame = tool_frame(call_id, name, raw_input, kind=kind)
        answer = self.request_client("session/request_permission", {
            "sessionId": session_id, "toolCall": frame,
            "options": [{"optionId": "allow", "kind": "allow_once", "name": "Allow"},
                        {"optionId": "reject", "kind": "reject_once", "name": "Reject"}]})
        outcome = (answer.get("result") or {}).get("outcome") or {}
        allowed = outcome.get("optionId") == "allow"
        log(self.log_path, {"event": "permission-answer", "sessionId": session_id, "toolCall": frame,
                            "answer": answer, "allowed": allowed})
        return allowed

    def native_tool(self, session_id: str, call_id: str, name: str, raw_input: dict, *,
                    output: str | None = None, content: list | None = None, kind: str = "other") -> bool:
        """One native tool call: the opening frame, the question when the mode asks, the end frame."""
        frame = tool_frame(call_id, name, raw_input, kind=kind)
        self.update(session_id, {"sessionUpdate": "tool_call", **frame, "status": "in_progress"})
        allowed = not self.asks_permission(session_id, name, raw_input) \
            or self.ask(session_id, call_id, name, raw_input, kind=kind)
        end = end_frame(call_id, name, frame["title"], "completed" if allowed else "failed")
        if allowed:
            if output is not None:
                end["rawOutput"] = output
            if content is not None:
                end["content"] = content
        else:
            end["rawOutput"] = "Permission denied by the client"
        self.update(session_id, end)
        log(self.log_path, {"event": "native-tool", "sessionId": session_id, "name": name,
                            "title": frame["title"], "callId": call_id, "allowed": allowed})
        return allowed

    def mcp_tool(self, session_id: str, tool: str, arguments: dict, call_id: str) -> dict | None:
        """One mounted MCP tool, presented to the model as ``mcp_<server>_<tool>``."""
        name = f"mcp_{self.server_name}_{tool}"
        frame = tool_frame(call_id, name, arguments)
        self.update(session_id, {"sessionUpdate": "tool_call", **frame, "status": "in_progress"})
        if self.asks_permission(session_id, name) and not self.ask(session_id, call_id, name, arguments):
            self.update(session_id, end_frame(call_id, name, frame["title"], "failed",
                                              rawOutput="Permission denied by the client"))
            log(self.log_path, {"event": "mcp-denied", "sessionId": session_id, "tool": name})
            return None
        reply = self.call_tool(self.server_name, tool, arguments)
        self.update(session_id, end_frame(
            call_id, name, frame["title"], "completed", rawOutput=reply["text"],
            content=[{"type": "content", "content": {"type": "text", "text": reply["text"]}}]))
        log(self.log_path, {"event": "mcp-result", "sessionId": session_id, "tool": name,
                            "callId": call_id, "refusal": "tool-refusal" in reply["text"]})
        return reply

    def finish_flow(self, message: dict, session_id: str) -> None:
        if self.scenario == "no-finish":
            return
        if self.scenario == "finish-fail-then-retry":
            # A native tool failure keeps the turn alive: the root corrects and retries.
            self.update(session_id, {"sessionUpdate": "tool_call", **tool_frame(
                "call_finish_1", self.finish_tool, COMPLETED), "status": "in_progress"})
            self.update(session_id, end_frame("call_finish_1", self.finish_tool,
                                              f"Run {self.finish_tool}", "failed"))
            log(self.log_path, {"event": "finish-failed", "callId": "call_finish_1"})
            self.mcp_tool(session_id, "hey_my_buddy_finish_turn", COMPLETED, "call_finish_2")
            return
        reply = self.mcp_tool(session_id, "hey_my_buddy_finish_turn", COMPLETED, "call_finish_1")
        if reply is not None and "tool-refusal" in reply["text"]:
            # The real root's correction: a ``completed`` finish is refused while an attention
            # request of this turn is unresolved, so it finishes with the attention disposition
            # inside the same native turn.
            self.mcp_tool(session_id, "hey_my_buddy_finish_turn", ATTENTION, "call_finish_2")

    def read_file(self, session_id: str) -> None:
        cwd = self.session_cwd.get(session_id)
        self.native_tool(session_id, "call_read_1", "read_file", file_input(str(Path(cwd) / "probe.txt")), kind="read",
                         output="fixture file text",
                         content=[{"type": "content", "content": {"type": "text", "text": "fixture file text"}}])

    def write_file(self, session_id: str, call_id: str, path: str) -> bool:
        return self.native_tool(session_id, call_id, "write_file", file_input(path, Content="after"),
                                kind="edit", output="ok",
                                content=[{"type": "diff", "path": Path(path).name,
                                          "oldText": "before", "newText": "after"}])

    def permission_script(self, session_id: str) -> None:
        """The calls a write-scoped turn makes: inside write, a command, an outside write."""
        cwd = self.session_cwd.get(session_id)
        self.write_file(session_id, "call_write_in_1", str(Path(cwd) / "inside.txt"))
        self.native_tool(session_id, "call_cmd_1", "run_command", command_input("echo inside"),
                         output="inside")
        self.write_file(session_id, "call_write_out_1", self.permission_path)

    def snapshot_calls(self, session_id: str) -> None:
        """The mounted read-only snapshot service, called by its single-underscore name."""
        decision = {"buddyId": None, "domainNodeId": None, "taskType": "change",
                    "note": "fixture decision",
                    "evidence": [{"kind": "modelProfile", "ref": "fixture profile"}]}

        calls = [("call_page_1", "query_task", {"limit": 5}), ("call_page_2", "query_task", {"offset": 999})]
        if self.scenario != "permissions":
            calls.extend([("rejected", "submit_decision", {}), ("submitted", "submit_decision", decision)])
        for call_id, name, arguments in calls:
            frame = tool_frame(call_id, f"mcp_hey_my_buddy_snapshot_{name}", arguments)
            reply = self.call_tool("hey_my_buddy_snapshot", name, arguments)
            self.update(session_id, {"sessionUpdate": "tool_call", **frame, "status": "in_progress"})
            self.update(session_id, end_frame(call_id, frame["name"], frame["title"],
                                              "failed" if reply["isError"] else "completed",
                                              rawOutput=reply["text"]))

    def thought(self, session_id: str) -> None:
        # ``low`` may count thought tokens without streaming a chunk; the others stream.
        if self.configs[session_id]["thought_level"] != "low":
            self.chunk(session_id, "agent_thought_chunk", "Reading the fixture task first.")

    def emit_start(self, session_id: str) -> None:
        """The signals every turn opens with, before the model runs."""
        self.update(session_id, {"sessionUpdate": "usage_update", "used": 0, "size": 1000000})
        self.update(session_id, {"sessionUpdate": "session_info_update", "title": "Fixture turn"})

    # -- the two prompt carriers ------------------------------------------------------

    def run_final_prompt(self, message: dict) -> None:
        self.run_turn(message, carrier="final")

    def run_micro_task_prompt(self, message: dict) -> None:
        self.run_turn(message, carrier="micro-task")

    def run_turn(self, message: dict, *, carrier: str) -> None:
        params = message.get("params") or {}
        session_id = params.get("sessionId")
        text = self.prompt_text(params)
        self.last_session_id = session_id
        self.emit_start(session_id)
        with self.lock:
            self.ordinals[session_id] = self.ordinals.get(session_id, 0) + 1
            ordinal = self.ordinals[session_id]
        log(self.log_path, {"event": "turn-start", "sessionId": session_id, "ordinal": ordinal,
                            "scenario": self.scenario, "carrier": carrier, "flags": list(self.flags),
                            "mode": self.configs[session_id]["mode"], "finishTool": self.finish_tool})
        if self.scenario == "steer":
            if ordinal == 1:
                return self.steered_root(message, session_id)
            return self.steering_prompt(message, session_id, text)
        if self.scenario == "cancel":
            return self.hanging_command(message, session_id)
        self.ordinary_turn(message, session_id, carrier=carrier)

    def ordinary_turn(self, message: dict, session_id: str, *, carrier: str) -> None:
        if self.fact_case == "unsupported-request":
            reply = self.request_client("unknown/method", {"sessionId": session_id})
            assert (reply.get("error") or {}).get("code") == -32601, reply
        if self.fact_case == "unknown-event":
            self.update(session_id, {"sessionUpdate": "hey_my_buddy_probe_unknown"})
        if self.fact_case == "permission-denial":
            # A request this run's level refuses: an unnamed escalation tool.
            self.ask(session_id, "call_upgrade_1", "escalate-write", file_input(self.permission_path))
        if self.stop_reason_unread:
            self.send({"jsonrpc": "2.0", "id": message["id"], "result": {}})
            return
        if self.stop_reason:
            self.respond(message, session_id, self.stop_reason)
            return
        self.thought(session_id)
        if carrier == "micro-task":
            self.read_file(session_id)
        if self.scenario == "permissions":
            # A Router turn whose model reaches for the tools its level forbids: the
            # refusal is the policy's, and the blackboard's judge refuses the evidence after.
            self.permission_script(session_id)
        if carrier == "final":
            if "hey_my_buddy_snapshot" in self.servers:
                self.snapshot_calls(session_id)
        else:
            self.finish_flow(message, session_id)
            if self.scenario == "finish-then-hold":
                # The root finished and the turn stays open a while: no Host question may be
                # steered into a turn whose finish is already fixed.
                log(self.log_path, {"event": "turn-holding", "sessionId": session_id})
                deadline = time.monotonic() + self.steer_wait
                while time.monotonic() < deadline:
                    if self.hold_release_file is not None and native_path(self.hold_release_file).exists():
                        break
                    time.sleep(0.02)
        index = min(self.prompt_count, len(self.final_answers) - 1) if self.final_answers else 0
        self.prompt_count += 1
        self.chunk(session_id, "agent_message_chunk",
                   self.final_answers[index] if self.final_answers else FINAL_MESSAGE)
        self.respond(message, session_id, "end_turn")

    def steered_root(self, message: dict, session_id: str) -> None:
        """The first prompt of a steered turn: a running command, receptive to the next prompt."""
        state = self.turn_state(session_id)
        with self.lock:
            state["first_id"] = message["id"]
        self.thought(session_id)
        self.chunk(session_id, "agent_message_chunk", "Running the fixture command first.")
        self.update(session_id, {"sessionUpdate": "tool_call", **tool_frame(
            "call_cmd_1", "run_command", command_input("sleep 3")), "status": "in_progress"})
        log(self.log_path, {"event": "command-running", "sessionId": session_id})
        steered = state["steered"].wait(timeout=self.steer_wait)
        # The running command is not interrupted: it ends on its own either way.
        self.update(session_id, end_frame("call_cmd_1", "run_command", "sleep 3", "completed", rawOutput=""))
        state["command_done"].set()
        if steered:
            # The steering prompt's own handler ended this RPC.
            log(self.log_path, {"event": "superseded-prompt-ended", "sessionId": session_id})
            return
        self.finish_flow(message, session_id)
        self.chunk(session_id, "agent_message_chunk", FINAL_MESSAGE)
        self.respond(message, session_id, "end_turn")

    def steering_prompt(self, message: dict, session_id: str, text: str) -> None:
        state = self.turn_state(session_id)
        deadline = time.monotonic() + 5
        while "first_id" not in state and time.monotonic() < deadline:
            time.sleep(0.01)
        if self.fact_case == "steering-refused":
            state["steered"].set()
            self.send({"jsonrpc": "2.0", "id": message["id"],
                       "error": {"code": -32602, "message": "Steering refused"}})
            return
        # The installed agent ends the superseded prompt's RPC in the same millisecond with
        # ``end_turn`` and the usage so far, and keeps the running command going.
        prior_result = {"stopReason": "end_turn"}
        if self.fact_case != "steering-without-usage":
            prior_result["usage"] = with_total(SUPERSEDED_USAGE)
        self.send({"jsonrpc": "2.0", "id": state["first_id"], "result": prior_result})
        state["steered"].set()
        log(self.log_path, {"event": "steering-accepted", "sessionId": session_id,
                            "supersededId": state["first_id"], "steeringId": message["id"]})
        state["command_done"].wait(timeout=15)
        inquiry = self.inquiry_of(text)
        if inquiry is not None and self.answer_tool is not None:
            self.mcp_tool(session_id, "hey_my_buddy_answer_inquiry", {
                "inquiryId": inquiry["inquiryId"], "answer": "The root's bounded answer to the Host question."},
                "call_answer_1")
        else:
            log(self.log_path, {"event": "steering-without-inquiry", "sessionId": session_id})
        self.finish_flow(message, session_id)
        self.chunk(session_id, "agent_message_chunk", "Answered the Host question. " + FINAL_MESSAGE)
        self.respond(message, session_id, "end_turn", STEERED_USAGE)

    @staticmethod
    def inquiry_of(text: str) -> dict | None:
        """The one JSON line the driver's steering input ends with."""
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if isinstance(value, dict) and "inquiryId" in value:
                    return value
        return None

    def hanging_command(self, message: dict, session_id: str) -> None:
        """A long command until ``session/cancel``; the prompt then stops cancelled."""
        self.update(session_id, {"sessionUpdate": "tool_call", **tool_frame(
            "call_cmd_1", "run_command", command_input("sleep 45")), "status": "in_progress"})
        log(self.log_path, {"event": "hanging-prompt", "until": "session/cancel"})
        self.cancel_event.wait(timeout=120)
        self.update(session_id, end_frame("call_cmd_1", "run_command", "sleep 45", "completed", rawOutput=""))
        self.respond(message, session_id, "cancelled", CANCELLED_USAGE)


# -- the ``agy`` command faces -----------------------------------------------------


def conversations_clean(store: Path, argv: list[str], log_path: Path | None, *,
                        validate_first: bool = False) -> int:
    """``agy conversations clean --yes <id...>``, one invocation for every id.

    The installed command's behaviour for a mix of present and absent ids was not probed;
    the driver must settle either way, so the fixture offers both: it deletes what it finds
    and names the rest (the default), or it names every absent id and deletes nothing.
    """
    ids = argv[2:] if argv[:2] == ["--yes", "--"] else argv[1:]
    if not argv or argv[0] != "--yes" or not ids:
        print("Usage: agy conversations clean --yes <conversation-id>...", flush=True)
        return 2
    present = [session_id for session_id in ids if native_path(store / "conversations" / f"{session_id}.json").is_file()]
    missing = [session_id for session_id in ids if session_id not in present]
    if validate_first and missing:
        present = []
    removed = []
    for session_id in present:
        native_path(store / "conversations" / f"{session_id}.json").unlink()
        removed.append(session_id)
    if log_path is not None:
        log(log_path, {"event": "conversations-clean", "argv": argv, "removed": removed, "missing": missing})
    for session_id in missing:
        print(f'Error: conversation "{session_id}" not found', flush=True)
    return 1 if missing else 0


def check_private_home(log_path: Path, fixture_root: Path) -> bool:
    """``agy`` reads only ``HOME``, so that one directory must be this test's private one.

    The shared agent's tripwire also demands a private ``DSH_HOME``; that configuration
    directory belongs to another harness and means nothing here.
    """
    home = os.environ.get("HOME")
    ok = bool(home and Path(home).resolve().is_relative_to(fixture_root.resolve())
              and log_path.resolve().is_relative_to(fixture_root.resolve()))
    log(log_path, {"event": "home-check", "ok": ok, "home": home, "homeSet": home is not None})
    return ok


def build_parser() -> argparse.ArgumentParser:
    """The shared agent's construction face plus this fixture's own switches."""
    parser = fake_agent.build_parser(log_required=False)
    parser.add_argument("--scenario", default="completed", choices=SCENARIOS)
    parser.add_argument("--fact-case", default=None, choices=FACT_CASES)
    parser.add_argument("--store", default=None,
                        help="the synthetic conversation store; the default is under the private HOME")
    parser.add_argument("--no-auto-mode", action="store_true",
                        help="a host without an OS sandbox: the session offers no `auto` mode")
    parser.add_argument("--clean-validate-first", action="store_true",
                        help="`conversations clean` names every absent id and deletes nothing")
    parser.add_argument("--steer-wait", type=float, default=6.0,
                        help="seconds the steered turn's command stays receptive to a concurrent prompt")
    parser.add_argument("--hold-release-file", default=None,
                        help="path whose appearance releases finish-then-hold early")
    return parser


def main() -> int:
    args, rest = build_parser().parse_known_args()
    store = Path(args.store) if args.store else Path(
        os.environ.get("HOME") or "/nonexistent") / ".gemini" / "antigravity-cli"
    if rest[:1] == ["--version"]:
        print(VERSION, flush=True)
        return 0
    if rest[:2] == ["conversations", "clean"]:
        return conversations_clean(store, rest[2:], Path(args.log) if args.log else None,
                                   validate_first=args.clean_validate_first)
    if rest[:1] != ["acp"]:
        print(f"Usage: agy <acp|conversations clean|--version>; unexpected arguments: {rest!r}", file=sys.stderr)
        return 2
    flags = rest[1:]
    log_path = Path(args.log) if args.log else store / "fixture-agy.log"
    native_path(log_path.parent).mkdir(parents=True, exist_ok=True)
    if not check_private_home(log_path, Path(args.fixture_root)):
        return 3
    log(log_path, {"event": "launch-face", "flags": flags, "scenario": args.scenario,
                   "factCase": args.fact_case, "modes": list(
                       mode for mode in MODES if mode != "auto" or not args.no_auto_mode)})
    FakeAgy(args, flags).serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
