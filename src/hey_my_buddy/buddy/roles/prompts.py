"""Fixed runtime role text before every part of the Host's input."""
from __future__ import annotations

from ...install.runtime import resource_path
from ...json_codec import canonical_json
from ...protocol.input_limit import PROMPT_PARTS, PromptParts


class PromptText(str):
    """The assembled text and its construction-time source partitions.

    Only the string crosses the native seam. The fragments stay in memory until
    the initial request is checked, never in a request file or success receipt.
    """

    def __new__(cls, fragments: tuple[tuple[str, str], ...]):
        prompt = super().__new__(cls, "".join(text for _part, text in fragments))
        prompt.fragments = fragments
        grouped = {part: [] for part in PROMPT_PARTS}
        for source, text in fragments:
            grouped[source].append(text)
        texts = {part: "".join(pieces) for part, pieces in grouped.items()}
        prompt.parts = PromptParts(role=texts["role"], task=texts["task"],
                                   host_input=texts["hostInput"], context=texts["context"],
                                   delivery=texts["delivery"], format=texts["format"])
        return prompt

    def appended(self, part: str, text: str) -> PromptText:
        return PromptText((*self.fragments, (part, text)))


def _role_text(resource: str) -> str:
    return resource_path(resource).read_text(encoding="utf-8")


def _role_prompt(role: str, sections: tuple[tuple[tuple[str, str], ...], ...]) -> PromptText:
    fragments = [("role", role + "\n")]
    for index, section in enumerate(sections):
        if index:
            fragments.append((section[0][0], "\n\n"))
        fragments.extend(section)
    return PromptText(tuple(fragments))


def _canonical_member_span(document: dict, path: tuple[str, ...]) -> tuple[int, int] | None:
    """Locate a source member by the canonical codec's ordered construction.

    Offsets come from encoding preceding members and keys, never from searching
    the final text for a value which might also occur in another source part.
    The member owns its leading comma, key, colon and escaped value; enclosing
    braces belong to the context which contains it.
    """
    offset, current = 0, document
    for index, key in enumerate(path):
        if key not in current:
            return None
        preceding = {name: value for name, value in current.items() if name < key}
        start = offset + len(canonical_json(preceding)) - 1
        member = canonical_json({key: current[key]})[1:-1]
        if index == len(path) - 1:
            return start, start + bool(preceding) + len(member)
        offset = start + bool(preceding) + len(canonical_json(key)) + 1
        current = current[key]


def _turn_fragments(document: dict) -> tuple[tuple[str, str], ...]:
    text = canonical_json(document)
    # These fields carry the Host's continuation text.
    paths = (("context", "continuation", "input"), ("context", "continuation", "note"))
    spans = sorted(span for path in paths if (span := _canonical_member_span(document, path)) is not None)
    fragments, offset = [], 0
    for start, end in spans:
        fragments.extend((("context", text[offset:start]), ("hostInput", text[start:end])))
        offset = end
    fragments.append(("context", text[offset:]))
    return tuple(fragments)


def _present(source: dict, keys: tuple[str, ...]) -> dict:
    return {key: source[key] for key in keys if source.get(key)}


def _prompt_turn_input(turn_input: dict) -> dict:
    """Project the resolved workspace and the facts that guide this Worker turn."""
    source = turn_input["executionWorkspace"]
    workspace = _present(source, ("kind", "projectKind", "path", "access", "accessNote",
                                  "relativeBase", "inputCommit", "baseCommit"))
    if source.get("checkoutRoot") and source["checkoutRoot"] != source.get("path"):
        workspace["checkoutRoot"] = source["checkoutRoot"]
    if isinstance(source.get("writeScope"), list) and source["writeScope"]:
        workspace["writeScope"] = source["writeScope"]

    source = turn_input["context"]
    mode = turn_input.get("resumeMode")
    context = _present(source, ("partialOutput", "previousArtifacts", "retainedArtifacts"))
    for key, members in (
        ("continuation", ("kind", "trigger", "input", "note")),
        ("interruptedTurn", ("terminationReason", "evidence", "partialOutput")),
        ("lastCheckpoint", ("disposition", "summary", "remaining")),
        ("latestHandoff", ("kind", "artifactId", "snapshotSha256", "commit", "tree")),
    ):
        if value := _present(source.get(key) or {}, members):
            context[key] = value
    if mode != "native-session":
        context.update(_present(source, ("lastAssistantMessage",)))
    if mode != "native-session" or source.get("interruptedTurn"):
        context.update(_present(source, ("previousEvidenceNotice",)))
    if source.get("microTaskInputCommit") != workspace.get("inputCommit"):
        context.update(_present(source, ("microTaskInputCommit",)))
    if source.get("delegationAuthority") is True:
        context.update(_present(source, ("ownedMicroTasks",)))
        if (source.get("ownedMicroTasksTotal") or 0) > 0:
            context["ownedMicroTasksTotal"] = source["ownedMicroTasksTotal"]
    document = {}
    if workspace:
        document["executionWorkspace"] = workspace
    if context:
        document["context"] = context
    return document


def _workspace_guidance(workspace: dict) -> str:
    if workspace.get("access") == "read":
        return "This workspace is read-only. Do not modify files."
    if workspace.get("kind") == "worktree":
        return ("Do not use git stash or create, switch, move or delete branches or tags. "
                "Leave changes in the worktree or commit on the current detached HEAD.")
    # An existing checkout comes from a Git manifest, whose kind already
    # identifies it as Git even without the projectKind of a none workspace.
    if workspace.get("kind") == "existing" and workspace.get("projectKind", "git") == "git":
        return ("Work in the specified checkout. Do not use git stash or create, switch, move or "
                "delete branches or tags. Leave changes in the checkout or commit on the current HEAD.")
    return ""


def worker_prompt(task_text: str, turn_input: dict, *, delivery: tuple[str, ...],
                  credential_file: str | None = None, wrap_up: bool = False,
                  previous_message_guidance: str = "") -> PromptText:
    """Shared Worker assembly; delivery describes its native completion channel."""
    if wrap_up:
        workspace = _present(turn_input["executionWorkspace"], ("kind", "path", "access"))
        return _role_prompt(wrap_up_prompt(), (*((("delivery", line),) for line in delivery),
                            _turn_fragments({"executionWorkspace": workspace})))

    document = _prompt_turn_input(turn_input)
    if turn_input.get("resumeMode") == "native-session":
        task_text = "Continue the original task using the updated workspace and continuation input below."
    role = _role_text("roles.worker")
    if turn_input.get("context", {}).get("delegationAuthority") is True:
        role += "\n" + _role_text("roles.lead")
        if credential_file is not None:
            delivery = (f"Credential file path: {canonical_json(credential_file)}", *delivery)
    else:
        role += "\nDo not delegate through the blackboard. Native subagents may assist within scope.\n"
    if previous_message_guidance and "lastAssistantMessage" in document.get("context", {}):
        delivery += (previous_message_guidance,)
    workspace_guidance = _workspace_guidance(document.get("executionWorkspace", {}))
    if workspace_guidance:
        delivery += (workspace_guidance,)
    return _role_prompt(role, (*((("delivery", text),) for text in delivery if text),
                              (("task", task_text),), _turn_fragments(document)))


def router_prompt(call_text: str, *, resources: tuple[str, ...] = (),
                  guidance: tuple[str, ...] = ()) -> PromptText:
    """Place only the selected Router instructions before the task data."""
    role = [_role_text(resource) for resource in ("roles.router", *resources)]
    return _role_prompt("\n".join((*role, *guidance)), ((("task", call_text),),))


def wrap_up_prompt() -> str:
    """One short continuation of the interrupted Worker session."""
    return _role_text("roles.wrap_up")
