"""Relational workspace identity and the single owner of location facts."""

import hashlib
import json

from ...protocol.checkout import uses_remote_managed_directory
from ...protocol.remote_redaction import RemotePathRedactor
from ...protocol.workspace_manifest import artifact_manifest, resolve_manifest, turn_manifest


MANIFEST_OWNERS_CTE = """
SELECT workspace_id, input_manifest_sha256 AS manifest_sha256,
       workspace_kind, checkout_root, repository_path, input_commit, staged_commit, run_id AS owner_run_id
FROM workflow_artifacts WHERE kind='input' AND workspace_facts_role='owner'
UNION ALL
SELECT workspace_id, workspace_manifest_sha256,
       workspace_kind, checkout_root, repository_path, input_commit, staged_commit, run_id
FROM workflow_continuations WHERE workspace_facts_role='owner'
"""


def repository_reference(owner) -> dict:
    """Use SQL owner facts for the locator's project and retained input proof."""
    return {"version": 4, "workspaceId": owner["workspace_id"], "kind": owner["workspace_kind"],
            "checkoutRoot": owner["checkout_root"], "projectId": owner["project_id"],
            "inputCommit": owner["input_commit"], "snapshot": {"repositoryPath": owner["repository_path"]}}


def output_record_id(run_id, attempt_id):
    """The physical output directory identity, independent of stored refs."""
    return hashlib.sha256(json.dumps([run_id, attempt_id], sort_keys=True,
                                     separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()


def output_references(artifact):
    """Return an output's published and retained Git names from SQL facts."""
    identifier = artifact['output_workspace_id']
    record_id = output_record_id(artifact['run_id'], artifact['attempt_id'])
    kind = artifact['kind']
    if kind in ('output', 'partial-output'):
        suffix = record_id + ('-host' if artifact['output_origin'] == 'host' else '')
        published, retained = 'outputs/' + suffix, 'retained/output-' + suffix
    elif kind == 'resolved-output':
        suffix = record_id + '-' + artifact['output_action']
        published, retained = 'resolutions/' + suffix, 'retained/resolution-' + suffix
    elif kind == 'abandoned-site':
        published, retained = 'abandoned/' + record_id, 'retained/abandoned-' + record_id
    else:
        raise ValueError(f'Artifact kind has no output references: {kind}')
    prefix = f'refs/hey-my-buddy/workspaces/{identifier}/'
    return prefix + published, prefix + retained

# The terminal binding is frozen history. A run that never began a turn uses its
# initial input; the current slot is reserved for runs that can still continue.
RUN_BINDINGS_CTE = """
SELECT r.run_id,
 CASE WHEN r.state NOT IN ('accepted','cancelled') THEN r.workspace_id
      WHEN EXISTS(SELECT 1 FROM workflow_turns t WHERE t.run_id=r.run_id)
      THEN (SELECT t.workspace_id FROM workflow_turns t WHERE t.run_id=r.run_id ORDER BY t.turn_index DESC LIMIT 1)
      ELSE (SELECT a.workspace_id FROM workflow_artifacts a WHERE a.run_id=r.run_id AND a.kind='input' ORDER BY a.rowid LIMIT 1) END AS workspace_id,
 CASE WHEN r.state NOT IN ('accepted','cancelled') THEN r.workspace_manifest_sha256
      WHEN EXISTS(SELECT 1 FROM workflow_turns t WHERE t.run_id=r.run_id)
      THEN (SELECT t.workspace_manifest_sha256 FROM workflow_turns t WHERE t.run_id=r.run_id ORDER BY t.turn_index DESC LIMIT 1)
      ELSE (SELECT a.input_manifest_sha256 FROM workflow_artifacts a WHERE a.run_id=r.run_id AND a.kind='input' ORDER BY a.rowid LIMIT 1) END AS manifest_sha256
FROM workflow_runs r
WHERE r.checkout IN ('existing','worktree')
"""


def historical_remote_cwd(connection, run_id: str) -> str | None:
    """The old remote none root is usable only as redaction evidence."""
    row = connection.execute(
        "SELECT t.cwd FROM workflow_runs r JOIN tasks t ON t.task_id=r.run_id"
        " JOIN execution_nodes n ON n.node_id=r.target_node_id"
        " WHERE r.checkout='none' AND n.is_local=0 AND r.run_id=COALESCE(("
        " SELECT route.run_id FROM router_dispatches d JOIN workflow_routes route USING(decision_id)"
        " WHERE d.task_id=?),?)", (run_id, run_id),
    ).fetchone()
    return row[0] if row is not None else None


def project_historical_paths(connection, run_id: str, value):
    cwd = historical_remote_cwd(connection, run_id)
    return RemotePathRedactor(checkout_root=cwd).redact_value(value) if cwd is not None else value


def effective_manifest(state_dir, connection, run_row):
    """Read Git evidence or the recorded context of a fixed-result turn."""
    if uses_remote_managed_directory(run_row["checkout"]):
        choice = json.loads(run_row["execution_workspace_json"])
        return {key: choice[key] for key in ("kind", "access", "integrator", "accessNote") if key in choice} | {
            "workspaceId": run_row["workspace_id"],
        }
    if run_row['checkout'] == 'none':
        choice = json.loads(run_row['execution_workspace_json'])
        return {'kind': 'none', 'path': '.' if historical_remote_cwd(connection, run_row['run_id']) else choice['cwd'],
                'projectId': choice['projectId'],
                'projectKind': run_row['project_kind'], 'access': choice['access'],
                'integrator': choice['integrator'],
                **({'accessNote': choice['accessNote']} if choice['access'] == 'full' else {})}
    if run_row["state"] not in ("accepted", "cancelled"):
        return resolve_manifest(state_dir, {
            "workspaceId": run_row["workspace_id"],
            "manifestSha256": run_row["workspace_manifest_sha256"],
        })
    turn = connection.execute(
        "SELECT input_json FROM workflow_turns WHERE run_id=? ORDER BY turn_index DESC LIMIT 1",
        (run_row["run_id"],),
    ).fetchone()
    if turn is not None:
        return turn_manifest(state_dir, json.loads(turn["input_json"]))
    initial = connection.execute(
        "SELECT * FROM workflow_artifacts WHERE run_id=? AND kind='input' ORDER BY rowid LIMIT 1",
        (run_row["run_id"],),
    ).fetchone()
    return artifact_manifest(state_dir, initial)


def workspace_facts(connection, manifest):
    """Register one owner at publication; replayed files do not imply SQL ownership."""
    existing = connection.execute(
        f"WITH manifest_owners AS ({MANIFEST_OWNERS_CTE}) SELECT 1 FROM manifest_owners"
        " WHERE workspace_id=? AND manifest_sha256=?",
        (manifest["workspaceId"], manifest["manifestSha256"]),
    ).fetchone()
    if existing is not None:
        return "reference", None, None, None, None, None
    return ("owner", manifest["kind"], manifest["checkoutRoot"], manifest["snapshot"]["repositoryPath"],
            manifest["inputCommit"], manifest["snapshot"]["stagedCommit"])


def owned_manifest(state_dir, connection, workspace_id, manifest_sha256):
    """Read the declared owner of one selected output's exact input pair."""
    pair = workspace_id, manifest_sha256
    artifact = connection.execute(
        "SELECT * FROM workflow_artifacts WHERE kind='input' AND workspace_facts_role='owner'"
        " AND workspace_id=? AND input_manifest_sha256=?", pair).fetchone()
    if artifact is not None:
        return artifact_manifest(state_dir, artifact)
    continuation = connection.execute(
        "SELECT workspace_id,workspace_manifest_sha256 FROM workflow_continuations"
        " WHERE workspace_facts_role='owner' AND workspace_id=? AND workspace_manifest_sha256=?",
        pair).fetchone()
    return resolve_manifest(state_dir, {"workspaceId": continuation["workspace_id"],
                                        "manifestSha256": continuation["workspace_manifest_sha256"]})


def retained_manifests(state_dir, connection, run_id):
    """Allocation evidence in publication order, using each record's stated form."""
    manifests = {}
    for row in connection.execute(
            "SELECT * FROM workflow_artifacts WHERE run_id=? AND kind='input' ORDER BY rowid", (run_id,)):
        document = artifact_manifest(state_dir, row)
        manifests[(row["workspace_id"], row["input_manifest_sha256"])] = document
    for row in connection.execute(
            "SELECT * FROM workflow_turns WHERE run_id=? AND workspace_manifest_sha256 IS NOT NULL ORDER BY turn_index", (run_id,)):
        pair = row["workspace_id"], row["workspace_manifest_sha256"]
        if pair not in manifests:
            manifests[pair] = turn_manifest(state_dir, json.loads(row["input_json"]))
    for row in connection.execute(
            f"WITH manifest_owners AS ({MANIFEST_OWNERS_CTE})"
            " SELECT c.workspace_id,c.workspace_manifest_sha256,o.workspace_kind"
            " FROM workflow_continuations c JOIN manifest_owners o"
            " ON o.workspace_id=c.workspace_id AND o.manifest_sha256=c.workspace_manifest_sha256"
            " WHERE c.run_id=? AND c.workspace_manifest_sha256 IS NOT NULL ORDER BY c.rowid", (run_id,)):
        pair = row["workspace_id"], row["workspace_manifest_sha256"]
        # An unused existing continuation owns no checkout. Its SQL binding is
        # retained for reference scans; it needs no manifest body for deletion.
        if pair not in manifests and row["workspace_kind"] == "worktree":
            manifests[pair] = resolve_manifest(state_dir, {"workspaceId": pair[0], "manifestSha256": pair[1]})
    return list(manifests.values())
