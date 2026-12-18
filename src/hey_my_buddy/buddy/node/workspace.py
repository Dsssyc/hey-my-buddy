"""Materialize a Board's portable inputs in the owning Execution Node."""
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import tarfile

from ... import workspace
from ...checkout_processes import allocation_created_at, require_idle_checkout
from ...errors import BoardError
from ...json_codec import decode_strict_json
from ...paths import native_path
from ...private_dirs import ensure_private_dir, linked, session_record_path
from ...private_files import open_read, read_bytes
from ...protocol.node_client import private_node_path, publish_node_artifact
from ...protocol.node_control import GIT_OBJECT_PATTERN, MAX_CONTROL_BYTES, SESSION_GROUP_PATTERN
from ...protocol.workspace_manifest import manifest_ref


def repository_path(state, project_id):
    if not re.fullmatch(r"[0-9a-f]{64}", project_id):
        raise ValueError("Invalid portable project identity")
    # Keep bare cache GIT_DIR and worktree admin paths under Git for Windows'
    # pre-config MAX_PATH limit; refs/hey-my-buddy/project enforces the full 64-hex id.
    return private_node_path(state, f"r/{project_id[:24]}")


def prepare_input(key, state, download):
    from ...protocol.harness_names import HARNESS_NAMES
    from ...protocol.turn_input import NONE_TURN_INPUT_VERSION, none_execution_workspace

    with tarfile.open(download, "r:") as archive:
        members = {}
        for entry in archive:
            if (entry.name not in {"execution-input.json", "workspace.bundle"}
                    or entry.name in members or not entry.isfile()):
                raise ValueError("Invalid portable input member")
            members[entry.name] = entry
        startup = members.pop("execution-input.json", None)
        if startup is None or startup.size > 8 * MAX_CONTROL_BYTES:
            raise ValueError("Portable launch JSON is missing or exceeds its bound")
        with archive.extractfile(startup) as stream:
            material = decode_strict_json(stream.read())
        if not isinstance(material, dict) or not isinstance(claim := material.get("claim"), dict):
            raise ValueError("Portable input must carry a claim object")
        task, turn_record = claim.get("task"), claim.get("turn")
        if not isinstance(task, dict) or not isinstance(turn_record, dict):
            raise ValueError("Portable claim must carry task and turn objects")
        spec, turn = task.get("spec"), turn_record.get("input")
        if (not isinstance(spec, dict) or not isinstance(turn, dict)
                or material.get("binding") != key.fact() or material.get("remote") is not True
                or {"credentialFile", "agentCredential", "stateDir", "sessionRecordPath",
                    "executionWorkspace"} & material.keys() or "agentCredential" in claim
                or spec.get("adapter") not in HARNESS_NAMES
                or not isinstance(turn.get("context"), dict)
                or turn["context"].get("delegationAuthority") is not False
                or turn.get("version") not in (4, NONE_TURN_INPUT_VERSION)):
            raise ValueError("Portable input does not belong to this Worker attempt")
        prior_sessions = turn_record.get("priorSessions")
        if (not isinstance(prior_sessions, list)
                or any(not isinstance(prior, dict) or not isinstance(prior.get("attemptId"), str)
                       or type(prior.get("recordAvailable")) is not bool
                       or (prior.get("unavailableReason") is not None
                           and not isinstance(prior["unavailableReason"], str))
                       for prior in prior_sessions)):
            raise ValueError("Portable prior sessions are not a bound record list")
        group = material.pop("sessionGroupId")
        if group is not None and (not isinstance(group, str) or not re.fullmatch(SESSION_GROUP_PATTERN, group)):
            raise ValueError("Invalid session group identity")
        if turn["version"] == 4:
            metadata = material.pop("workspaceBundle")
            bundle = members.pop("workspace.bundle", None)
            execution = turn.get("executionWorkspace")
            if (not isinstance(metadata, dict) or not isinstance(execution, dict)
                    or not isinstance(metadata.get("sha256"), str)
                    or re.fullmatch(r"[0-9a-f]{64}", metadata["sha256"]) is None
                    or execution.get("workspaceId") != metadata.get("workspaceId") or bundle is None):
                raise ValueError("Portable workspace does not bind the turn and bundle")
            manifest = _materialize(state, key.attempt_id, metadata, archive, bundle)
            material["executionWorkspace"] = manifest_ref(manifest)
            cwd = manifest["path"]
        else:
            cwd = material.pop("cwd")
            if cwd != none_execution_workspace(turn["executionWorkspace"])["path"]:
                raise ValueError("Portable cwd differs from the frozen turn")
        if members:
            raise ValueError("Unexpected bundle on a folder execution")
    claim["task"]["cwd"] = claim["task"]["spec"]["cwd"] = cwd
    for prior in prior_sessions:
        path = session_record_path(state, group, prior["attemptId"]) if group is not None else None
        available = path is not None and prior["recordAvailable"] and path.is_file()
        prior.update(recordPath=str(path) if available else None, recordAvailable=available)
        if not available and prior.get("unavailableReason") is None:
            prior["unavailableReason"] = "not-recorded"
    record = session_record_path(state, group, key.attempt_id) if group is not None else None
    material.update(stateDir=str(state), sessionRecordPath=str(record) if record else None)
    return material


def _materialize(state, attempt_id, meta, archive, bundle):
    if not isinstance(meta, dict) or not isinstance(meta.get("cwd"), str):
        raise ValueError("Invalid portable workspace identity or cwd")
    workspace_id, allocation_id = meta.get("workspaceId"), meta.get("allocationId")
    relative = PurePosixPath(meta["cwd"])
    if (meta.get("kind") != "portable-git-input.v1" or not workspace._workspace_identifier(workspace_id)
            or not workspace._workspace_identifier(allocation_id) or relative.is_absolute()
            or not isinstance(meta.get("projectId"), str)
            or any(not isinstance(meta.get(name), str) or not re.fullmatch(GIT_OBJECT_PATTERN, meta[name])
                   for name in ("baseCommit", "inputCommit", "inputTree", "stagedCommit", "stagedTree"))
            or not isinstance(meta.get("writeScope"), list)
            or any(not isinstance(path, str) for path in meta["writeScope"])
            or not isinstance(meta.get("integrator"), dict)
            or meta.get("access") not in ("read", "write", "full")
            or (meta.get("targetRef") is not None and not isinstance(meta["targetRef"], str))
            or any(part.lower() in ("..", ".git") for part in relative.parts)
            or os.name == "nt" and ("\\" in meta["cwd"] or ":" in meta["cwd"])):
        raise ValueError("Invalid portable workspace identity or cwd")
    directory = ensure_private_dir(private_node_path(state, f"workspaces/{workspace_id}"))
    checkout = private_node_path(state, f"workspaces/{allocation_id}/checkout")
    repository = repository_path(state, meta["projectId"])
    ensure_private_dir(repository.parent)
    with workspace._lock(repository.parent):
        request = {key: meta[key] for key in ("workspaceId", "allocationId", "projectId", "inputCommit")}
        workspace._write_once(directory / "request.json", workspace._json(request))
        if linked(repository):
            raise BoardError("WORKSPACE_UNSAFE", "Execution node cache is linked")
        if not native_path(repository).is_dir():
            workspace._git(repository.parent, "init", "--bare",
                           "--object-format=" + ("sha256" if len(meta["inputCommit"]) == 64 else "sha1"),
                           str(repository))
        if workspace.ensure_project_id(repository, preferred=meta["projectId"]) != meta["projectId"]:
            raise BoardError("WORKSPACE_CHANGED", "Execution node cache project identity changed")
        temporary = repository.parent / (attempt_id + ".bundle")
        try:
            with archive.extractfile(bundle) as stream:
                publish_node_artifact(stream, temporary, sha256=meta["sha256"])
            workspace._git(repository, "bundle", "verify", str(temporary))
            workspace._git(repository, "bundle", "unbundle", str(temporary))
        finally:
            native_path(temporary).unlink(missing_ok=True)
        for commit, tree in ((meta["inputCommit"], meta["inputTree"]), (meta["stagedCommit"], meta["stagedTree"])):
            if workspace._line(repository, "rev-parse", commit + "^{tree}") != tree:
                raise ValueError("Portable workspace tree does not match its commit")
        input_ref = f"refs/hey-my-buddy/inputs/{workspace_id}/{attempt_id}"
        workspace._pin(repository, input_ref, meta["inputCommit"])
        workspace._pin(repository, input_ref + "-staged", meta["stagedCommit"])
        prefix = f"refs/hey-my-buddy/workspaces/{workspace_id}/"
        for suffix, commit in (("input", meta["inputCommit"]), ("staged", meta["stagedCommit"])):
            workspace._pin(repository, prefix + suffix, commit)
            workspace._pin(repository, prefix + "retained/" + suffix, commit)
        reason = "hey-my-buddy:" + allocation_id
        if native_path(checkout).exists():
            registration = workspace._worktree_record(repository, checkout)
            if not registration or registration.get("locked") != reason or "detached" not in registration:
                raise BoardError("WORKSPACE_CONFLICT", "Execution node does not own the checkout")
            workspace._git(checkout, "checkout", "--detach", "--force", meta["inputCommit"])
            workspace._git(checkout, "clean", "-ffdx")
        else:
            pinned = meta | {"snapshot": {"repositoryPath": str(repository), "stagedCommit": meta["stagedCommit"],
                                          "inputRef": prefix + "input", "stagedRef": prefix + "staged"}}
            workspace._prepare_worktree({"repositoryPath": str(repository)}, checkout, pinned, reason, state_dir=state)
        # Checkout bytes follow inputCommit. Retain the source index as a
        # separate Git snapshot, as for a local isolated worktree.
        cwd = workspace._checkout_cwd(checkout, Path(*relative.parts))
        observed = workspace._observe(checkout, [], state_dir=state)
        manifest = {"version": 6, "workspaceId": workspace_id, "kind": "worktree",
                    "path": str(cwd), "checkoutRoot": str(checkout), "projectId": meta["projectId"],
                    **{field: meta[field] for field in ("access", "baseCommit", "inputCommit", "inputTree",
                                                       "writeScope", "integrator", "targetRef")},
                    "exclusionPolicy": dict(workspace._EXCLUSION_POLICY),
                    "snapshot": {"repositoryPath": str(repository), "stagedCommit": meta["stagedCommit"],
                                 "stagedTree": meta["stagedTree"], "executionFingerprint": observed["fingerprint"],
                                 "inputRef": prefix + "input", "stagedRef": prefix + "staged", "excludedEntries": {}}}
        manifest["manifestSha256"] = workspace._sha(workspace._json(manifest))
        workspace._write_once(directory / "manifest.json", workspace._json(manifest))
    return manifest


def cleanup(state, workspace_id):
    from ...private_dirs import remove_tree

    directory = private_node_path(state, f"workspaces/{workspace_id}")
    if not native_path(directory).exists():
        return True
    request = decode_strict_json(read_bytes(directory / "request.json"))
    if request["workspaceId"] != workspace_id:
        raise BoardError("WORKSPACE_CONFLICT", "The cache request belongs to another workspace")
    repository = repository_path(state, request["projectId"])
    with workspace._lock(repository.parent):
        if not native_path(repository).is_dir():
            if native_path(directory / "checkout").exists():
                raise BoardError("WORKSPACE_CONFLICT", "A checkout exists without its owning repository")
            remove_tree(directory)
            return True
        if request["allocationId"] == workspace_id:
            checkout = directory / "checkout"
            workspace._recover_windows_removal_sibling(checkout)
            if native_path(checkout).is_dir():
                require_idle_checkout(checkout, allocated_at=allocation_created_at(directory))
            reasons = workspace.deletion_remove_checkout(repository, checkout, workspace_id=workspace_id,
                                                         project_id=request["projectId"],
                                                         input_commit=request["inputCommit"])
            if reasons:
                return False
        for prefix in (f"refs/hey-my-buddy/inputs/{workspace_id}/", f"refs/hey-my-buddy/workspaces/{workspace_id}/"):
            for ref in workspace._line(repository, "for-each-ref", "--format=%(refname)", prefix).splitlines():
                workspace._git(repository, "update-ref", "-d", ref)
        remove_tree(directory)
    return True


def portable_seal(manifest, output, *, partial):
    """Use the same path to publish a normal or post-stop Git seal."""
    from ...private_dirs import make_temporary_dir, remove_tree

    directory = Path(output["diffPath"]).parent
    record = {"kind": "portable-git-seal.v1", "workspaceId": output["workspaceId"],
              "taskId": output["taskId"], "attemptId": output["attemptId"],
              "baseCommit": output["baseCommit"], "inputCommit": output["inputCommit"],
              "outputCommit": output["commit"], "outputTree": output["tree"],
              "commitKind": output["commitKind"], "changedFiles": output["changedPaths"],
              "excludedChanges": output["snapshot"]["excludedChangedPaths"], "partial": partial,
              "scopeViolations": output["snapshot"]["scopeViolations"],
              "patchSha256": output["diffSha256"],
              "includedUntracked": output["includedUntracked"],
              "indexSha256": output["snapshot"]["indexSha256"],
              "observationSha256": output["snapshot"]["observationSha256"]}
    repository = Path(manifest["snapshot"]["repositoryPath"])
    if output["commit"] == output["inputCommit"]:
        record["noChanges"] = True
    else:
        destination = directory / "result.bundle"
        try:
            stream = open_read(destination)
        except FileNotFoundError:
            temporary = make_temporary_dir(prefix="bundle-", directory=repository.parent)
            try:
                bundle = temporary / destination.name
                workspace._git(repository, "bundle", "create", str(bundle),
                               "^" + output["inputCommit"], output["ref"])
                with open_read(bundle) as source:
                    publish_node_artifact(source, destination)
            finally:
                remove_tree(temporary)
            stream = open_read(destination)
        with stream:
            record["bundleSha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
    data = workspace._json(record)
    workspace._write_once(directory / ("partial-seal.json" if partial else "seal.json"), data)
    return {"kind": record["kind"], "sha256": hashlib.sha256(data).hexdigest()}


def portable_members(state, workspace_id, task_id, attempt_id, *, partial):
    output_id = workspace._sha(workspace._json([task_id, attempt_id]))
    directory = state / "workspaces" / workspace_id / "outputs" / output_id
    seal = directory / ("partial-seal.json" if partial else "seal.json")
    record = workspace._record(seal)
    members = [(seal, "seal.json"), (directory / "output.patch", "output.patch")]
    if "bundleSha256" in record:
        members.append((directory / "result.bundle", "result.bundle"))
    return members
