"""Verify a remote Git result in an isolated object store before Board publication."""
from contextlib import contextmanager
import hashlib
import os
import re

from ... import workspace
from ...errors import BoardError
from ...json_codec import decode_strict_json
from ...private_dirs import ensure_private_dir, make_temporary_dir, remove_tree
from ...private_files import open_read
from ...protocol.node_control import MAX_CONTROL_BYTES
from ...protocol.workspace_manifest import record_reference


_SEAL = "portable-git-seal.v1"
_DIGEST = re.compile(r"[0-9a-f]{64}")


@contextmanager
def _verified_seal(state, manifest, binding, retained, reference, *, partial):
    """Keep all received objects isolated until the caller authorizes publication."""
    if (not isinstance(reference, dict) or reference.keys() != {"kind", "sha256"}
            or reference["kind"] != _SEAL):
        raise BoardError("PORTABLE_SEAL_INVALID", "Remote Git result requires a portable seal")
    with open_read(retained / "seal.json") as stream:
        raw = stream.read(8 * MAX_CONTROL_BYTES + 1)
    if len(raw) > 8 * MAX_CONTROL_BYTES or hashlib.sha256(raw).hexdigest() != reference["sha256"]:
        raise BoardError("PORTABLE_SEAL_INVALID", "Portable seal digest does not match its receipt")
    seal = decode_strict_json(raw)
    if not isinstance(seal, dict):
        raise BoardError("PORTABLE_SEAL_INVALID", "Portable seal must be an object")
    expected = {"kind": _SEAL, "partial": partial, "workspaceId": manifest["workspaceId"],
                "taskId": binding["taskId"], "attemptId": binding["attemptId"],
                "baseCommit": manifest["baseCommit"], "inputCommit": manifest["inputCommit"]}
    for field, value in expected.items():
        if seal.get(field) != value:
            raise BoardError("PORTABLE_SEAL_INVALID", "Portable seal does not bind its turn", field=field)
    before, after = manifest["inputCommit"], seal.get("outputCommit")
    unchanged = before == after
    fields = {"outputCommit", "outputTree", "commitKind", "changedFiles", "excludedChanges",
              "patchSha256", "includedUntracked", "indexSha256", "observationSha256", "scopeViolations",
              "noChanges" if unchanged else "bundleSha256"}
    if (seal.keys() != expected.keys() | fields or type(seal["partial"]) is not bool
            or seal["commitKind"] not in ("evidence", "worker")
            or unchanged and (seal["noChanges"] is not True or seal["commitKind"] != "evidence")):
        raise BoardError("PORTABLE_SEAL_INVALID", "Portable seal has an invalid output form")
    for field in ("outputCommit", "outputTree"):
        if not isinstance(seal[field], str) or not re.fullmatch(r"[0-9a-f]{%d}" % len(before), seal[field]):
            raise BoardError("PORTABLE_SEAL_INVALID", "Portable seal has an invalid Git object name", field=field)
    for field in fields & {"patchSha256", "bundleSha256", "indexSha256", "observationSha256"}:
        if not isinstance(seal[field], str) or not _DIGEST.fullmatch(seal[field]):
            raise BoardError("PORTABLE_SEAL_INVALID", "Portable seal has an invalid digest", field=field)
    for field in ("changedFiles", "excludedChanges", "includedUntracked", "scopeViolations"):
        paths = seal[field]
        if not isinstance(paths, list) or any(not isinstance(path, str) or not path or "\0" in path for path in paths):
            raise BoardError("PORTABLE_SEAL_INVALID", "Portable seal has an invalid path list", field=field)
        if paths != sorted(set(paths)):
            raise BoardError("PORTABLE_SEAL_INVALID", "Portable seal paths are not normalized", field=field)
    repository = workspace._repository(manifest)
    temp = make_temporary_dir(prefix="portable-result-", directory=state)
    try:
        isolated = temp / "verify.git"
        object_format = workspace._line(repository, "rev-parse", "--show-object-format")
        workspace._git(temp, "init", "--bare", "--object-format=" + object_format, str(isolated))
        objects = workspace._line(repository, "rev-parse", "--path-format=absolute", "--git-path", "objects")
        if "\n" in objects:
            raise BoardError("WORKSPACE_INVALID", "Object store path cannot be written as a Git alternate")
        workspace._write_once(isolated / "objects" / "info" / "alternates", os.fsencode(objects) + b"\n")
        if not unchanged:
            bundle = retained / "result.bundle"
            with open_read(bundle) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != seal["bundleSha256"]:
                    raise BoardError("PORTABLE_SEAL_INVALID", "Portable result bundle digest changed")
            workspace._git(isolated, "bundle", "verify", str(bundle))
            workspace._git(isolated, "bundle", "unbundle", str(bundle))
        # An exit status of one is a negative ancestry result. Any other
        # nonzero return is a failed Git operation and also refuses import.
        if workspace._line(isolated, "cat-file", "-t", after) != "commit":
            raise BoardError("PORTABLE_SEAL_INVALID", "Portable result does not name a Git commit")
        workspace._git(isolated, "merge-base", "--is-ancestor", before, after)
        tree = workspace._line(isolated, "rev-parse", after + "^{tree}")
        if tree != seal["outputTree"]:
            raise BoardError("PORTABLE_SEAL_INVALID", "Portable seal output tree differs from the commit")
        patch = workspace._diff(isolated, before, after, portable=True)
        with open_read(retained / "output.patch") as stream:
            received_patch = hashlib.file_digest(stream, "sha256").hexdigest()
        if hashlib.sha256(patch).hexdigest() != seal["patchSha256"] or received_patch != seal["patchSha256"]:
            raise BoardError("PORTABLE_SEAL_INVALID", "Portable output patch differs from the verified commits")
        changes = workspace._tree_changes(isolated, manifest["inputTree"], tree)
        if sorted(changes) != seal["changedFiles"] or not set(seal["includedUntracked"]) <= changes.keys():
            raise BoardError("PORTABLE_SEAL_INVALID", "Portable seal paths differ from the verified tree delta")
        paths = sorted(path for path in changes.keys() | set(seal["excludedChanges"]) | set(seal["scopeViolations"])
                       if not workspace._in_scope(path, manifest["writeScope"]))
        yield repository, isolated, seal, patch, paths
    finally:
        remove_tree(temp)


def import_seal(state, manifest, binding, retained, reference, *, partial, original_commit):
    output_dir = _output_directory(state, manifest, binding)
    with _verified_seal(state, manifest, binding, retained, reference, partial=partial) as (
            repository, isolated, seal, patch, paths):
        if paths:
            _record_conflict(output_dir, manifest, binding, seal, paths)
            raise BoardError("WORKSPACE_SCOPE_VIOLATION", "Portable output exceeds its write scope", paths=paths)
        after = seal["outputCommit"]
        cumulative = workspace._diff(isolated, original_commit, after, portable=True)
        output = _output_record(output_dir, manifest, seal)
        workspace._validate_output_record(manifest, output)
        workspace._verify_output_git(isolated, output)
        ensure_private_dir(output_dir)
        with workspace._lock(output_dir.parent.parent, recover_checkout=False):
            _import_commit(repository, isolated, after, seal["inputCommit"])
            workspace._pin(repository, f"refs/hey-my-buddy/workspaces/{manifest['workspaceId']}/retained/output-{output_dir.name}", after)
            workspace._write_once(output_dir / "output.patch", patch)
            workspace._write_once(output_dir / f"cumulative-{original_commit}.patch", cumulative)
            workspace._finish_output(repository, output, output_dir, manifest=manifest, fresh=True)
    return record_reference(state, output)


def project_report(state, manifest, binding, retained, report, *, original_commit):
    """Bind an imported seal to the report or settle it as a workspace failure."""
    result = dict(report.get("result") or {})
    full = "workspaceSeal" in result
    partial = "partialWorkspaceSeal" in result
    field = "workspaceSeal" if full else "partialWorkspaceSeal"
    try:
        if full and partial or report["status"] == "ok" and not full:
            raise BoardError("PORTABLE_SEAL_INVALID", "Successful remote Git execution requires one verified seal")
        if full or partial:
            result[field] = import_seal(
                state, manifest, binding, retained, result[field], partial=partial,
                original_commit=original_commit)
        return {**report, "result": result}
    except (BoardError, OSError, ValueError, KeyError) as error:
        result.pop("workspaceSeal", None)
        result.pop("partialWorkspaceSeal", None)
        code = error.code if isinstance(error, BoardError) else "PORTABLE_SEAL_INVALID"
        message = error.message if isinstance(error, BoardError) else "Portable seal could not be read"
        result["workspaceSealError"] = f"{code}: {message}"
        if code != "WORKSPACE_SCOPE_VIOLATION":
            result["microTaskError"] = {"code": code, "message": message}
        if report["status"] == "ok":
            return {**report, "status": "failed", "result": result, "artifacts": [],
                    "error": result["workspaceSealError"], "terminationReason": "workspace-error"}
        return {**report, "result": result}


def _output_directory(state, manifest, binding):
    return state / "workspaces" / manifest["workspaceId"] / "outputs" / workspace._sha(
        workspace._json([binding["taskId"], binding["attemptId"]]))


def _import_commit(repository, isolated, commit, initial):
    if commit != initial:
        workspace._git(repository, "fetch", "--no-tags", "--no-write-fetch-head", str(isolated), commit)


def _record_conflict(directory, manifest, binding, seal, paths):
    ensure_private_dir(directory)
    evidence = {"version": 1, "workspaceId": manifest["workspaceId"],
                "manifestSha256": manifest["manifestSha256"], "writeScope": manifest["writeScope"],
                "observedFingerprint": workspace._sha(workspace._json(seal)), "blockingPaths": paths,
                "partial": seal["partial"],
                "changedPaths": seal["changedFiles"], "entries": []}
    workspace._record_scope_evidence(directory, evidence, binding["taskId"], binding["attemptId"])


def _output_record(directory, manifest, seal):
    facts = {"version": 2, "commitKind": seal["commitKind"], "workspaceId": seal["workspaceId"],
             "taskId": seal["taskId"], "attemptId": seal["attemptId"], "manifestSha256": manifest["manifestSha256"],
             "baseCommit": seal["baseCommit"], "inputCommit": seal["inputCommit"], "commit": seal["outputCommit"],
             "tree": seal["outputTree"], "changedPaths": seal["changedFiles"], "diffSha256": seal["patchSha256"],
             "includedUntracked": seal["includedUntracked"]}
    snapshot = {**facts, "headCommit": seal["outputCommit"], "indexSha256": seal["indexSha256"],
                "observationSha256": seal["observationSha256"], "excludedChangedPaths": seal["excludedChanges"]}
    return {**facts, "snapshot": snapshot, "snapshotSha256": workspace._sha(workspace._json(snapshot)),
            "ref": f"refs/hey-my-buddy/workspaces/{manifest['workspaceId']}/outputs/{directory.name}",
            "diffPath": str(directory / "output.patch")}


def resolve_conflict(state, manifest, binding, evidence, *, action, paths, resolved_paths,
                     observed_fingerprint, actor, note, admission_check):
    """Settle a portable conflict from retained Git objects and the Host's authorization."""
    directory = _output_directory(state, manifest, binding)
    retained = state / "attempts" / binding["taskId"] / binding["attemptId"] / "node-result"
    original = evidence["observedFingerprint"]
    reference = {"kind": _SEAL, "sha256": original}
    with workspace._lock(directory.parent.parent, recover_checkout=False):
        admission_check()
        with _verified_seal(state, manifest, binding, retained, reference, partial=evidence["partial"]) as (
                repository, isolated, seal, _patch, blocking):
            if blocking != evidence["blockingPaths"]:
                raise BoardError("WORKSPACE_CHANGED", "Portable conflict paths changed")
            remaining_before = set(blocking) - set(resolved_paths)
            fingerprint = original if not resolved_paths else workspace._sha(
                workspace._json([original, sorted(remaining_before)]))
            if observed_fingerprint != fingerprint:
                raise BoardError("WORKSPACE_CHANGED", "Portable conflict was resolved after it was observed",
                                 currentFingerprint=fingerprint)
            selected = set(paths) if paths else remaining_before
            if not selected <= remaining_before:
                raise BoardError("INVALID_WORKSPACE", "Selected paths have no remaining conflict",
                                 paths=sorted(selected - remaining_before))
            restored = set(resolved_paths) | selected if action == "restore" else set(resolved_paths)
            remaining = set(blocking) - restored
            if action == "restore" and remaining:
                next_fingerprint = workspace._sha(workspace._json([original, sorted(remaining)]))
                return workspace._resolution_result(action, "open", None, restored, [], remaining,
                                                    fingerprint, next_fingerprint)
            before = seal["inputCommit"]
            entries = workspace._entries(isolated, seal["outputCommit"])
            initial = workspace._entries(isolated, before)
            for path in restored:
                if path in initial:
                    entries[path] = initial[path]
                else:
                    entries.pop(path, None)
            tree = workspace._tree(isolated, entries, state_dir=state)
            label = f"portable {action} {directory.name}"
            commit = before if tree == manifest["inputTree"] else workspace._commit_tree(isolated, tree, before, label)
            patch = workspace._diff(isolated, before, commit, portable=True)
            abandoned = action == "abandon"
            name = "abandoned" if abandoned else f"resolve-{action}"
            ref_kind = "abandoned" if abandoned else "resolutions"
            ref_name = directory.name if abandoned else f"{directory.name}-{action}"
            prefix = f"refs/hey-my-buddy/workspaces/{manifest['workspaceId']}"
            changed = sorted(workspace._tree_changes(isolated, manifest["inputTree"], tree))
            result_fingerprint = workspace._sha(workspace._json([fingerprint, action, commit]))
            snapshot = {"version": 1, "workspaceId": seal["workspaceId"], **binding,
                        "manifestSha256": manifest["manifestSha256"], "baseCommit": seal["baseCommit"],
                        "inputCommit": before, "commit": commit, "tree": tree, "changedPaths": changed,
                        "includedUntracked": sorted(set(seal["includedUntracked"]) & set(changed)),
                        "headCommit": before, "indexSha256": seal["indexSha256"],
                        "observationSha256": result_fingerprint, "excludedChangedPaths": [],
                        "diffSha256": workspace._sha(patch)}
            adopted = sorted(remaining) if action == "adopt" else []
            if not abandoned:
                snapshot["adoptedPaths"] = adopted
            record = {**{key: snapshot[key] for key in workspace._RECORD_BINDINGS}, "version": 4,
                      "kind": "abandoned-site" if abandoned else "resolution", "action": action,
                      "actor": actor, "note": note, "conflictFingerprint": original,
                      "tree": tree, "changedPaths": changed, "snapshot": snapshot,
                      "snapshotSha256": workspace._sha(workspace._json(snapshot)),
                      "ref": f"{prefix}/{ref_kind}/{ref_name}", "diffPath": str(directory / f"{name}.patch")}
            if not abandoned:
                record["adoptedPaths"] = adopted
            workspace._validate_resolution_record_schema(record)
            workspace._verify_output_git(isolated, record)
            _import_commit(repository, isolated, commit, before)
            retained_name = f"abandoned-{ref_name}" if abandoned else f"resolution-{ref_name}"
            workspace._pin(repository, f"{prefix}/retained/{retained_name}", commit)
            workspace._write_once(directory / f"{name}.patch", patch)
            workspace._finish_record(repository, record, directory, ref_name=ref_name, ref_kind=ref_kind,
                                     record_name=f"{name}.json", patch_name=f"{name}.patch",
                                     bindings=workspace._RECORD_BINDINGS)
            return workspace._resolution_result(
                action, {"adopt": "adopted", "restore": "restored", "abandon": "abandoned"}[action],
                record, blocking, [], [], fingerprint, result_fingerprint)
