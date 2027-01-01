"""Freeze remote launch facts and package them on the target's reconciliation loop."""
import hashlib
import tarfile

from ... import workspace
from ...json_codec import canonical_json, decode_strict_json
from ...private_dirs import ensure_private_dir, make_temporary_dir, remove_tree
from ...private_files import open_read, publish_bytes, read_bytes
from ...protocol.node_client import dispatch_input_path, publish_node_artifact
from ...protocol.node_control import dispatch_request_digest
from ...protocol.turn_input import MANAGED_TURN_INPUT_VERSION
from ...protocol.workspace_manifest import turn_manifest
from ..store.db import board_id
from ..tasks.projects import label


def freeze_preparation(store, connection, claim, session_group_id):
    attempt = claim["attempt"]
    binding = {"boardId": board_id(connection), "nodeId": attempt["nodeId"],
               "taskId": attempt["taskId"], "attemptId": attempt["attemptId"], "generation": attempt["generation"]}
    harness = connection.execute("SELECT manual_path FROM harness_health WHERE node_id=? AND harness=?",
                                 (binding["nodeId"], claim["task"]["adapter"])).fetchone()
    material = {"remote": True, "binding": binding,
                "claim": {key: value for key, value in claim.items() if key != "sessionRecordPath"}}
    # Session paths belong to the node. The private group identity is shared.
    material["sessionGroupId"] = session_group_id
    if harness is not None and harness["manual_path"] is not None:
        material["harnessPath"] = harness["manual_path"]
    # Do not mutate the claim returned to the admission caller.
    material["claim"] = {**material["claim"], "task": {**claim["task"], "spec": dict(claim["task"]["spec"])},
                         "turn": {**claim["turn"], "priorSessions": [
                             {key: value for key, value in item.items() if key != "recordPath"}
                             for item in claim["turn"]["priorSessions"]]}}
    claim = material["claim"]
    turn = claim["turn"]["input"]
    if turn["version"] not in (4, MANAGED_TURN_INPUT_VERSION):
        raise ValueError("Remote execution requires a managed workspace")
    claim["task"].pop("cwd")
    claim["task"]["spec"].pop("cwd")
    display = connection.execute(
        "SELECT p.project_id,p.path,CASE WHEN r.checkout='macro' THEN m.title ELSE r.title END AS title"
        " FROM workflow_runs r LEFT JOIN macro_tasks m USING(macro_task_id)"
        " JOIN projects p ON p.project_id=COALESCE(m.project_id,r.standalone_project_id) WHERE r.run_id=?",
        (binding["taskId"],),
    ).fetchone()
    material["workspaceDisplay"] = {"projectLabel": label(display["path"], None, display["project_id"]),
                                    "title": display["title"]}
    path = dispatch_input_path(store.directory / "dispatch-inputs", binding, portable=True)
    ensure_private_dir(path.parent)
    publish_bytes(path.with_name("preparation.json"), canonical_json(material).encode(), immutable=True)
    store.insert_attempt_dispatch(connection, attempt["attemptId"], None, None)


def package(store, client, binding):
    path = dispatch_input_path(store.directory / "dispatch-inputs", binding, portable=True)
    material = decode_strict_json(read_bytes(path.with_name("preparation.json")))
    turn = material["claim"]["turn"]["input"]
    manifest = turn_manifest(store.directory, turn) if turn["version"] == 4 else None
    allocation_id = manifest["portable"]["allocationId"] if manifest else turn["executionWorkspace"]["workspaceId"]
    # A crash after publishing the package and before its SQL transition
    # reuses the exact bytes, including the negotiated prerequisites.
    try:
        with open_read(path) as archive:
            digest = hashlib.file_digest(archive, "sha256").hexdigest()
            size = path.stat().st_size
    except FileNotFoundError:
        temporary = make_temporary_dir(prefix="dispatch-", directory=store.directory)
        try:
            with tarfile.open(temporary / "input.tar", "w") as archive:
                if manifest is not None:
                    bundle = temporary / "workspace.bundle"
                    material["workspaceBundle"] = _bundle(client, binding, manifest, bundle, material.pop("workspaceDisplay"))
                    archive.add(bundle, arcname=bundle.name)
                startup = temporary / "execution-input.json"
                publish_bytes(startup, canonical_json(material).encode())
                archive.add(startup, arcname=startup.name)
            with open_read(temporary / "input.tar") as archive:
                saved = publish_node_artifact(archive, path)
            digest, size = saved["sha256"], path.stat().st_size
        finally:
            remove_tree(temporary)
    launch = {"allocationId": allocation_id, "executionInput": {"sizeBytes": size, "sha256": digest}, "graceSeconds": 8.0}
    return dispatch_request_digest(binding | launch), launch


def _bundle(client, binding, manifest, destination, display):
    repository = workspace._repository(manifest)
    snapshot = manifest["snapshot"]
    project = {"boardId": binding["boardId"], "nodeId": binding["nodeId"], "projectId": manifest["projectId"]}
    allocation_id = manifest["portable"]["allocationId"]
    offer = client.call("repo_refs", project | {"allocationId": allocation_id})
    offered = offer["commits"]
    objects = workspace._line(repository, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                              data="".join(sha + "\n" for sha in offered).encode("ascii"))
    excluded = "".join("^" + line.split()[0] + "\n"
                       for line in objects.splitlines() if line.endswith(" commit")).encode("ascii")
    wants = {snapshot["inputRef"]: manifest["inputCommit"], snapshot["stagedRef"]: snapshot["stagedCommit"]}
    needed = [ref for ref, commit in wants.items() if workspace._line(
        repository, "rev-list", "--max-count=1", commit, "--stdin", data=excluded)]
    if needed:
        workspace._git(repository, "bundle", "create", str(destination), *needed, "--stdin", data=excluded)
    else:
        # Git bundle create refuses an empty object set. Send a bundle whose
        # prerequisites and advertised tips are the commits the cache has.
        object_format = workspace._line(repository, "rev-parse", "--show-object-format")
        header = "# v3 git bundle\n@object-format=" + object_format + "\n"
        prerequisites = "".join(f"-{commit} cached input\n" for commit in sorted(set(wants.values())))
        tips = "".join(f"{commit} {ref}\n" for ref, commit in wants.items())
        pack = workspace._git(repository, "pack-objects", "--stdout", data=b"")
        publish_bytes(destination, (header + prerequisites + tips + "\n").encode("ascii") + pack)
    with open_read(destination) as bundle:
        sha = hashlib.file_digest(bundle, "sha256").hexdigest()
    return {"kind": "portable-git-input.v1", "sha256": sha, "projectId": manifest["projectId"],
            "cacheId": offer["cacheId"], **display,
            "workspaceId": manifest["workspaceId"], "baseCommit": manifest["baseCommit"],
            "inputCommit": manifest["inputCommit"], "inputTree": manifest["inputTree"],
            "stagedCommit": snapshot["stagedCommit"], "stagedTree": snapshot["stagedTree"],
            "writeScope": manifest["writeScope"], "access": manifest["access"],
            "integrator": manifest["integrator"], "targetRef": manifest["targetRef"],
            "cwd": manifest["portable"]["cwd"], "allocationId": manifest["portable"]["allocationId"]}
