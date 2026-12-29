"""The node's physical allocations, ownership evidence and disk operations."""
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
from threading import RLock
import time
import uuid

from ... import workspace
from ...checkout_processes import removal_sibling, require_idle_checkout
from ...errors import BoardError
from ...json_codec import decode_strict_json
from ...paths import native_path
from ...private_dirs import directory_chain, ensure_private_dir, linked, remove_tree
from ...private_files import publish_bytes, read_bytes, sync_directory
from ...protocol.node_client import private_node_path
from ...protocol.node_control import GIT_OBJECT_PATTERN, UUID_PATTERN
from ...protocol.workspace_manifest import resolve_manifest

_MAX_MEASURE_ENTRIES = 200_000
_MEASURE_SECONDS = 2


def _now():
    return datetime.now(timezone.utc).isoformat()


def _owner_version(board_id, allocation_id, kind, project_label, title, created_at):
    return {"version": 1, "boardId": board_id, "allocationId": allocation_id, "kind": kind,
            "projectLabel": project_label, "title": title, "createdAt": created_at}


def _label(value):
    return re.sub(r"[^A-Za-z0-9]+", "-", value)[:14].strip("-").lower()


def _write_owner(path, record):
    data = workspace._json(record)
    workspace._write_once(path, data)
    return hashlib.sha256(data).hexdigest()


def _verify_owner(path, sha256):
    data = read_bytes(path)
    if hashlib.sha256(data).hexdigest() != sha256:
        raise BoardError("WORKSPACE_UNSAFE", "The registered owner record changed")
    return decode_strict_json(data)


def _require_directory(path):
    if not directory_chain(path):
        raise BoardError("WORKSPACE_UNAVAILABLE", "The registered directory is unavailable")


def _utf16(path):
    return len(str(path).encode("utf-16-le")) // 2


def _directory_identity(path):
    metadata = native_path(path).lstat()
    return f"{metadata.st_ino}:{getattr(metadata, 'st_birthtime', '')}"


class ManagedWorkspaces:
    def __init__(self, root, ledger, configuration, *, board_state=None):
        self.root = root
        self.board_state = board_state
        self.ledger = ledger
        self.configuration = configuration
        self.lock = RLock()

    def _container_record(self):
        return {"version": 1, "ledgerId": self.ledger.ledger_id}

    def _container_state(self, container):
        if container is None:
            return "present"
        container = Path(container)
        if not directory_chain(container):
            return "unmounted"
        try:
            record = decode_strict_json(read_bytes(container / "container.json"))
        except (FileNotFoundError, ValueError):
            return "unknown"
        return "present" if record == self._container_record() else "unknown"

    def configure_root(self, config, path):
        if path is None:
            config.pop("workspaceRoot", None)
            return
        root = Path(path)
        if not root.is_absolute() or ".." in root.parts:
            raise BoardError("INVALID_ARGUMENT", "Workspace root requires a native absolute path")
        real_root = root.resolve()
        if self.board_state is not None:
            state = self.board_state.resolve()
            if real_root.is_relative_to(state) or state.is_relative_to(real_root):
                raise BoardError("WORKSPACE_UNSAFE", "Workspace root overlaps the local blackboard state")
        container = root / "hmb"
        if _utf16(container / ("w-" + "a" * 14 + "-" + "f" * 6) / "work.removing") >= 260:
            raise BoardError("INVALID_ARGUMENT", "Workspace root leaves no room for a managed removal path")
        # The node never takes ownership of the user-selected parent.
        with self.ledger.connection() as db:
            paths = db.execute("SELECT path FROM managed_workspaces WHERE path IS NOT NULL"
                               " UNION SELECT path FROM managed_caches").fetchall()
        registered = [Path(row["path"]).resolve() for row in paths]
        if any(real_root.is_relative_to(path) for path in registered):
            raise BoardError("WORKSPACE_UNSAFE", "Workspace root lies inside a registered allocation")
        exists = directory_chain(container)
        if not exists:
            if config.get("workspaceRoot") == str(root) or any(
                    path.is_relative_to(real_root / "hmb") for path in registered):
                raise BoardError("WORKSPACE_UNAVAILABLE", "The previously registered workspace container is unavailable")
            native_path(root).mkdir(parents=True, exist_ok=True)
            native_path(container).mkdir(mode=0o700)
            publish_bytes(container / "container.json", workspace._json(self._container_record()), immutable=True)
            sync_directory(root)
        elif self._container_state(container) != "present":
            raise BoardError("WORKSPACE_UNSAFE", "The hmb directory has no owner record for this node ledger")
        config["workspaceRoot"] = str(root)

    def root_view(self, config, board_id):
        configured = config.get("workspaceRoot")
        state = self.root / "boards" / board_id
        base = Path(configured) / "hmb" if configured else state / "workspaces"
        units = _utf16(base / ("w-" + "a" * 14 + "-" + "f" * 6) / "work.removing")
        warnings = []
        if units > 120:
            warnings.append("The managed removal path exceeds the recommended 120 Windows UTF-16 units.")
        if configured and (not configured.isascii() or any(c.isspace() for c in configured)):
            warnings.append("Spaces or non-ASCII characters in the workspace root may affect scientific computing tools.")
        return {"workspaceRoot": configured, "defaultRoot": str(state / "workspaces"),
                "defaultCacheRoot": str(state / "r"), "windowsUtf16Units": units,
                "windowsRemainingUnits": 259 - units, "warnings": warnings}

    def _roots(self, state):
        root = self.configuration().get("workspaceRoot")
        container = Path(root) / "hmb" if root else None
        return (container, container, container / "r") if container else (None, state / "workspaces", state / "r")

    def _require_container(self, container):
        if self._container_state(container) != "present":
            raise BoardError("WORKSPACE_UNAVAILABLE", "Managed workspace container ownership cannot be established")

    def _workspace_presence(self, row):
        return self._workspace_location(row)[0]

    def _workspace_location(self, row):
        container = self._container_state(row["container"])
        if container != "present":
            return container, None
        parent, work = Path(row["path"]), Path(row["work_dir"])
        if not directory_chain(parent):
            return "missing", None
        if _directory_identity(parent) != row["path_identity"]:
            return "unknown", None
        try:
            owner = _verify_owner(parent / "owner.json", row["owner_sha256"])
        except FileNotFoundError:
            # A crash between unlinking the owner and removing the empty
            # parent leaves the recorded directory identity as the proof.
            if row["state"] == "clearing" and not any(native_path(parent).iterdir()):
                return "missing", None
            raise
        if (set(owner) != {"version", "boardId", "allocationId", "kind", "projectLabel", "title", "createdAt"}
                or owner != _owner_version(row["board_id"], row["allocation_id"], row["kind"],
                                           owner["projectLabel"], owner["title"], row["created_at"])
                or type(owner["version"]) is not int
                or not all(isinstance(owner[field], str) for field in ("projectLabel", "title"))):
            return "unknown", None
        present, removing = directory_chain(work), directory_chain(removal_sibling(work))
        if present and removing or removing and row["state"] != "clearing":
            return "unknown", None
        if not present and not removing:
            return "missing", None
        physical = work if present else removal_sibling(work)
        if row["work_identity"] is not None and _directory_identity(physical) != row["work_identity"]:
            return "unknown", None
        return "present", physical

    def _register_workspace(self, db, board_id, allocation_id, kind, parent, work, container, cache,
                            project_label, title, created_at, *, work_identity):
        sha = _write_owner(parent / "owner.json",
                           _owner_version(board_id, allocation_id, kind, project_label, title, created_at))
        db.execute("INSERT INTO managed_workspaces VALUES (?,?,?,?,?,?,?,?, 'active',?,NULL,?,?)",
                   (board_id, allocation_id, kind, str(parent), str(work), str(container) if container else None,
                    cache, sha, created_at, _directory_identity(parent), work_identity))

    def _allocate(self, state, board_id, allocation_id, kind, project_label, title, cache_id):
        container, base, _ = self._roots(state)
        self._require_container(container)
        if container is None and not directory_chain(base):
            ensure_private_dir(base)
        prefix = {"worktree": "w", "scratch": "s", "macro": "m"}[kind]
        name = _label(project_label)
        prefix = prefix + "-" + (name + "-" if name else "")
        while True:
            parent = base / (prefix + secrets.token_hex(3))
            try:
                native_path(parent).mkdir(mode=0o700)
                break
            except FileExistsError:
                continue
        sync_directory(base)
        work = parent / "work"
        if kind != "worktree":
            native_path(work).mkdir(mode=0o700)
        with self.ledger.write() as db:
            self._register_workspace(db, board_id, allocation_id, kind, parent, work, container,
                                     cache_id, project_label, title, _now(),
                                     work_identity=_directory_identity(work) if kind != "worktree" else None)
        return work

    @staticmethod
    def has_legacy_request(state, allocation_id):
        return workspace._path_present(state / "workspaces" / allocation_id / "request.json")

    def allocation(self, state, board_id, allocation_id, kind, project_label, title, *, cache_id=None):
        with self.lock:
            row = self.ledger.managed_workspace(board_id, allocation_id)
            if row is None:
                # An unproved legacy request is evidence to retain, never authorization
                # to create a replacement checkout under the same allocation identity.
                if self.has_legacy_request(state, allocation_id):
                    raise BoardError("WORKSPACE_UNSAFE", "The previous workspace ownership could not be imported")
                return self._allocate(state, board_id, allocation_id, kind, project_label, title, cache_id)
            if row["state"] != "active" or row["kind"] != kind or row["cache_id"] != cache_id:
                raise BoardError("WORKSPACE_CONFLICT", "The allocation has another state, kind or repository cache")
            if not directory_chain(Path(row["path"])):
                raise BoardError("WORKSPACE_UNAVAILABLE", "The original allocation directory is unavailable")
            presence = self._workspace_presence(row)
            if presence != "present" and not (kind == "worktree" and row["work_identity"] is None and presence == "missing"):
                raise BoardError("WORKSPACE_UNAVAILABLE", "The original workspace ownership cannot be established")
            return Path(row["work_dir"])

    def cache_path(self, state, board_id, project_id):
        container, _, base = self._roots(state)
        suffix = (hashlib.sha256(workspace._json([board_id, project_id])).hexdigest()[:16]
                  if container else project_id[:24])
        return container, base / suffix

    def cache(self, board_id, cache_id):
        with self.ledger.connection() as db:
            return db.execute("SELECT * FROM managed_caches WHERE board_id=? AND cache_id=?",
                              (board_id, cache_id)).fetchone()

    def _cache_at(self, board_id, project_id, path):
        with self.ledger.connection() as db:
            return db.execute("SELECT * FROM managed_caches WHERE board_id=? AND project_id=? AND path=?",
                              (board_id, project_id, str(path))).fetchone()

    def _verified_cache(self, row):
        if row is None:
            raise BoardError("WORKSPACE_UNAVAILABLE", "The negotiated repository cache is unavailable")
        self._require_container(row["container"])
        repository = Path(row["path"])
        _require_directory(repository)
        if _directory_identity(repository) != row["path_identity"]:
            raise BoardError("WORKSPACE_UNSAFE", "The registered repository cache directory changed")
        owner = _verify_owner(repository / "owner.json", row["owner_sha256"])
        if owner != self._cache_owner(row["board_id"], row["project_id"], row["cache_id"], row["created_at"]):
            raise BoardError("WORKSPACE_UNSAFE", "The repository cache owner record changed")
        if row["initialized"] and workspace.read_project_id(repository) != row["project_id"]:
            raise BoardError("WORKSPACE_UNSAFE", "The repository cache's Git identity changed")
        return repository

    @staticmethod
    def _cache_owner(board_id, project_id, cache_id, created_at):
        return {"version": 1, "boardId": board_id, "projectId": project_id, "cacheId": cache_id,
                "createdAt": created_at}

    def _register_cache(self, db, board_id, project_id, repository, container, created_at, *, initialized):
        marker = repository / "owner.json"
        # An interrupted legacy import may already have published its marker.
        if workspace._path_present(marker):
            owner = decode_strict_json(read_bytes(marker))
            cache_id = owner["cacheId"]
            if (not re.fullmatch(UUID_PATTERN, cache_id)
                    or owner != self._cache_owner(board_id, project_id, cache_id, owner["createdAt"])):
                raise BoardError("WORKSPACE_UNSAFE", "The repository cache has a different owner")
            created_at = owner["createdAt"]
        else:
            cache_id = str(uuid.uuid4())
        sha = _write_owner(marker, self._cache_owner(board_id, project_id, cache_id, created_at))
        db.execute("INSERT INTO managed_caches VALUES (?,?,?,?,?,?,?,?,?)",
                   (board_id, project_id, cache_id, str(repository), str(container) if container else None,
                    sha, created_at, _directory_identity(repository), initialized))
        return cache_id

    def git_cache(self, state, board_id, project_id, allocation_id, offered_id, *, create_for=None):
        allocation = self.ledger.managed_workspace(board_id, allocation_id) if allocation_id else None
        if allocation is not None:
            if allocation["state"] != "active" or allocation["kind"] != "worktree":
                raise BoardError("WORKSPACE_CONFLICT", "The original worktree allocation is unavailable")
            cache_id = allocation["cache_id"]
            if offered_id is not None and offered_id != cache_id:
                raise BoardError("WORKSPACE_CONFLICT", "Negotiated cache differs from the allocation's original cache")
            row = self.cache(board_id, cache_id)
        elif offered_id is not None:
            row = self.cache(board_id, offered_id)
            if row is None:
                raise BoardError("WORKSPACE_UNAVAILABLE", "The negotiated repository cache is unavailable")
        else:
            container, repository = self.cache_path(state, board_id, project_id)
            self._require_container(container)
            row = self._cache_at(board_id, project_id, repository)
            if row is None and create_for is not None:
                if not directory_chain(repository.parent):
                    ensure_private_dir(repository.parent)
                native_path(repository).mkdir(mode=0o700)
                sync_directory(repository.parent)
                with self.ledger.write() as db:
                    cache_id = self._register_cache(db, board_id, project_id, repository, container, _now(),
                                                    initialized=False)
                row = self.cache(board_id, cache_id)
        if row is None:
            return None, None
        if row["project_id"] != project_id:
            raise BoardError("WORKSPACE_CONFLICT", "The repository cache belongs to another project")
        repository = self._verified_cache(row)
        if not row["initialized"]:
            if create_for is None:
                return None, None
            workspace._git(repository.parent, "init", "--bare",
                           "--object-format=" + ("sha256" if len(create_for) == 64 else "sha1"),
                           str(repository))
            if workspace.ensure_project_id(repository, preferred=project_id) != project_id:
                raise BoardError("WORKSPACE_UNSAFE", "The initialized repository cache has another Git identity")
            with self.ledger.write() as db:
                db.execute("UPDATE managed_caches SET initialized=1 WHERE cache_id=?", (row["cache_id"],))
        return row["cache_id"], repository

    def bind_turn(self, board_id, workspace_id, allocation_id, input_commit):
        with self.ledger.write() as db:
            self._bind_turn(db, board_id, workspace_id, allocation_id, input_commit)

    @staticmethod
    def _bind_turn(db, board_id, workspace_id, allocation_id, input_commit):
        saved = db.execute("SELECT allocation_id,input_commit FROM managed_workspace_turns"
                           " WHERE board_id=? AND workspace_id=?", (board_id, workspace_id)).fetchone()
        if saved is None:
            db.execute("INSERT INTO managed_workspace_turns VALUES (?,?,?,?)",
                       (board_id, workspace_id, allocation_id, input_commit))
        elif tuple(saved) != (allocation_id, input_commit):
            raise BoardError("WORKSPACE_CONFLICT", "Frozen Git turn has a different workspace binding")

    def mark_ready(self, board_id, allocation_id, work):
        with self.ledger.write() as db:
            db.execute("UPDATE managed_workspaces SET work_identity=? WHERE board_id=? AND allocation_id=?"
                       " AND work_identity IS NULL", (_directory_identity(work), board_id, allocation_id))

    def import_legacy(self):
        """Bind only legacy Git allocations with a frozen manifest and matching Git ownership."""
        with self.ledger.connection() as db:
            if db.execute("SELECT 1 FROM managed_workspace_import").fetchone():
                return
        boards = self.root / "boards"
        if directory_chain(boards):
            for state in boards.iterdir():
                if re.fullmatch(UUID_PATTERN, state.name) and not linked(state) and state.is_dir():
                    self._import_board(state)
        with self.ledger.write() as db:
            db.execute("INSERT INTO managed_workspace_import VALUES (1)")

    def _import_board(self, state):
        from .archive import attempt_material
        from .ledger import Attempt

        with self.ledger.connection() as db:
            dispatches = db.execute("SELECT * FROM dispatches WHERE board_id=? AND launch IS NOT NULL",
                                    (state.name,)).fetchall()
        imports = defaultdict(list)
        for row in dispatches:
            attempt = Attempt.from_row(row)
            try:
                material = attempt_material(self.root, attempt)
                if material is not None and material["binding"] == attempt.fact():
                    identifier = (material.get("executionWorkspace") or {}).get("workspaceId")
                    if identifier is not None:
                        imports[identifier].append(row)
            except (OSError, BoardError, KeyError, TypeError, ValueError):
                continue
        caches = state / "r"
        if directory_chain(caches):
            for repository in caches.iterdir():
                if not re.fullmatch(r"[0-9a-f]{24}", repository.name) or linked(repository) or not repository.is_dir():
                    continue
                try:
                    project = workspace.read_project_id(repository)
                    if not project or project[:24] != repository.name:
                        continue
                    if self._cache_at(state.name, project, repository) is None:
                        with self.ledger.write() as db:
                            self._register_cache(db, state.name, project, repository, None, _now(), initialized=True)
                except (OSError, BoardError, ValueError, KeyError, TypeError):
                    continue
        base = state / "workspaces"
        if not directory_chain(base):
            return
        for directory in base.iterdir():
            if not workspace._workspace_identifier(directory.name) or linked(directory) or not directory.is_dir():
                continue
            try:
                request = decode_strict_json(read_bytes(directory / "request.json"))
                allocation, project = request["allocationId"], request["projectId"]
                if (request["workspaceId"] != directory.name or not workspace._workspace_identifier(allocation)
                        or not re.fullmatch(r"[0-9a-f]{64}", project)
                        or not re.fullmatch(GIT_OBJECT_PATTERN, request["inputCommit"])):
                    continue
            except (OSError, BoardError, ValueError, KeyError, TypeError):
                continue
            cache = self._cache_at(state.name, project, state / "r" / project[:24])
            if cache is None:
                continue
            try:
                imported = self._import_turn(state, directory, request, cache, imports[directory.name])
            except (OSError, BoardError, ValueError, KeyError, TypeError):
                imported = False
            if not imported:
                # Its cache may still be the only copy of objects used by this
                # checkout, even when the old Git registration was damaged.
                with self.ledger.write() as db:
                    db.execute("INSERT OR IGNORE INTO unproven_legacy_cache_uses VALUES (?,?)",
                               (cache["cache_id"], directory.name))

    def _import_turn(self, state, directory, request, cache, dispatches):
        allocation, project = request["allocationId"], request["projectId"]
        workspace_id, board_id = directory.name, state.name
        parent = state / "workspaces" / allocation
        work, repository = parent / "checkout", state / "r" / project[:24]
        self._verified_cache(cache)
        _require_directory(parent)
        raw = decode_strict_json(read_bytes(directory / "manifest.json"))
        manifest = resolve_manifest(state, {"workspaceId": workspace_id, "manifestSha256": raw["manifestSha256"]})
        if (manifest["kind"] != "worktree" or manifest["projectId"] != project
                or Path(manifest["checkoutRoot"]) != work or Path(manifest["snapshot"]["repositoryPath"]) != repository
                or manifest["inputCommit"] != request["inputCommit"]):
            return
        sibling = removal_sibling(work)
        present, removing = directory_chain(work), directory_chain(sibling)
        if present and removing:
            return False
        record, _ = workspace._cleanup_registration(repository, work, manifest)
        if not record or record.get("locked") != "hey-my-buddy:" + allocation or "detached" not in record:
            return
        with self.ledger.write() as db:
            previous = self.ledger.managed_workspace(board_id, allocation)
            if previous is None:
                marker = parent / "owner.json"
                # Old requests did not freeze a creation time. The earliest recorded
                # admission is usable evidence; absent that, use a conservative epoch.
                created = (decode_strict_json(read_bytes(marker))["createdAt"] if workspace._path_present(marker)
                           else min((row["accepted_at"] for row in dispatches if row["accepted_at"]),
                                    default="1970-01-01T00:00:00+00:00"))
                self._register_workspace(db, board_id, allocation, "worktree", parent, work, None,
                                         cache["cache_id"], project[:8], "", created,
                                         work_identity=_directory_identity(work if present else sibling)
                                         if present or removing else "legacy-absent")
            self._bind_turn(db, board_id, workspace_id, allocation, request["inputCommit"])
            db.executemany("UPDATE dispatches SET workspace_id=? WHERE board_id=? AND node_id=? AND task_id=?"
                           " AND attempt_id=? AND generation=? AND workspace_id IS NULL",
                           ((allocation, board_id, entry["node_id"], entry["task_id"], entry["attempt_id"],
                             entry["generation"]) for entry in dispatches))
            db.execute("DELETE FROM unproven_legacy_cache_uses WHERE cache_id=? AND workspace_id=?",
                       (cache["cache_id"], workspace_id))
        return True

    def old_caches(self, board_id=None):
        with self.ledger.connection() as db:
            rows = db.execute(
                "SELECT * FROM managed_caches c WHERE (? IS NULL OR c.board_id=?)"
                " AND NOT EXISTS (SELECT 1 FROM managed_workspaces w WHERE w.cache_id=c.cache_id AND w.state!='retired')"
                " AND NOT EXISTS (SELECT 1 FROM unproven_legacy_cache_uses u WHERE u.cache_id=c.cache_id)",
                (board_id, board_id),
            ).fetchall()
        return [row for row in rows if self.cache_path(self.root / "boards" / row["board_id"],
                                                       row["board_id"], row["project_id"])[1] != Path(row["path"])]

    def remove_old_cache(self, board_id, cache_id):
        with self.lock:
            row = next((item for item in self.old_caches(board_id) if item["cache_id"] == cache_id), None)
            if row is None:
                return False
            repository = self._verified_cache(row)
            with workspace._lock(repository.parent):
                if row["initialized"] and any("bare" not in record for record in workspace._worktree_records(repository)):
                    return False
                with self.ledger.connection() as db:
                    pending = db.execute(
                        "SELECT 1 FROM dispatches d WHERE d.board_id=? AND d.workspace_id IS NOT NULL"
                        " AND d.stopped=0 AND NOT EXISTS (SELECT 1 FROM managed_workspaces w"
                        " WHERE w.board_id=d.board_id AND w.allocation_id=d.workspace_id) LIMIT 1", (board_id,)
                    ).fetchone()
                if pending is not None:
                    return False
                remove_tree(repository)
                with self.ledger.write() as db:
                    db.execute("DELETE FROM managed_caches WHERE cache_id=?", (cache_id,))
        return True

    def leftover_path(self, row):
        try:
            if row["work_identity"] is None:
                return None
            return self._workspace_location(row)[1]
        except (OSError, BoardError, ValueError):
            return None

    def inspect(self, board_id, allocation_ids):
        deadline = time.monotonic() + _MEASURE_SECONDS
        results = []
        for allocation_id in allocation_ids:
            row = self.ledger.managed_workspace(board_id, allocation_id)
            retired = row is None and self.ledger.unmaterialized_workspace_retired(board_id, allocation_id)
            unmaterialized = (
                row is None and not retired
                and self.ledger.has_dispatched_workspace(board_id, allocation_id)
                and not self.has_legacy_request(self.root / "boards" / board_id, allocation_id)
                and not self.ledger.active_count_for_workspace(board_id, allocation_id)
            )
            results.append(self.measure(row, allocation_id, deadline, retired=retired,
                                        unmaterialized=unmaterialized))
        return results

    def measure(self, row, allocation_id, deadline, *, retired=False, unmaterialized=False):
        view = {"allocationId": allocation_id, "state": "unknown", "bytes": None,
                "fingerprint": None, "measuredAt": _now(), "missingAtPath": False}
        if retired or (row is not None and row["state"] == "retired"):
            return view | {"state": "missing", "missingAtPath": True}
        if unmaterialized:
            return view | {"state": "missing", "missingAtPath": True, "bytes": 0}
        if row is None:
            return view
        try:
            presence = self._workspace_presence(row)
            if presence != "present":
                return view | {"state": presence, "missingAtPath": presence == "missing"}
            if row["state"] == "clearing":
                return view | {"state": "present"}
        except (OSError, BoardError, ValueError):
            return view
        try:
            size, digest = _measure_tree(Path(row["work_dir"]), row["work_identity"], deadline)
        except TimeoutError:
            return view | {"state": "present", "measuredAt": _now()}
        except (OSError, BoardError):
            return view
        return view | {"state": "present", "bytes": size, "fingerprint": digest, "measuredAt": _now()}

    def remove(self, row, *, check_idle):
        presence = self._workspace_presence(row)
        if presence not in ("present", "missing"):
            raise BoardError("WORKSPACE_UNAVAILABLE", "Managed workspace ownership cannot be established")
        work = Path(row["work_dir"])
        sibling = removal_sibling(work)
        if presence == "present" and check_idle and os.name != "nt":
            require_idle_checkout(work, allocated_at=datetime.fromisoformat(row["created_at"]).timestamp())
        windows_sibling = sibling if os.name == "nt" else None
        if row["kind"] == "worktree":
            if not self._remove_git_workspace(row, work, windows_sibling, presence):
                return False
        elif presence == "present":
            workspace.remove_owned_directory(work, windows_sibling)
        parent = Path(row["path"])
        if directory_chain(parent) and _directory_identity(parent) == row["path_identity"]:
            owner = parent / "owner.json"
            entries = {entry.name for entry in native_path(parent).iterdir()}
            if entries == {"owner.json"}:
                _verify_owner(owner, row["owner_sha256"])
                native_path(owner).unlink()
                entries.clear()
            if not entries:
                native_path(parent).rmdir()
                sync_directory(parent.parent)
        return True

    def _remove_git_workspace(self, row, work, windows_sibling, presence):
        board_id = row["board_id"]
        with self.lock:
            cache = self.cache(board_id, row["cache_id"])
            repository = self._verified_cache(cache)
            with workspace._lock(repository.parent):
                with self.ledger.connection() as db:
                    turns = db.execute("SELECT workspace_id,input_commit FROM managed_workspace_turns"
                                       " WHERE board_id=? AND allocation_id=?",
                                       (board_id, row["allocation_id"])).fetchall()
                if not turns:
                    return presence == "missing"
                reasons = workspace.deletion_remove_checkout(
                    repository, work, workspace_id=row["allocation_id"], project_id=cache["project_id"],
                    input_commit=turns[0]["input_commit"], removal_sibling=windows_sibling)
                if reasons == ["checkout-in-use"]:
                    raise BoardError("NOT_READY", "The checkout is in use by another process", reasons=reasons)
                if reasons:
                    return False
                for turn in turns:
                    workspace_id = turn["workspace_id"]
                    for prefix in (f"refs/hey-my-buddy/inputs/{workspace_id}/",
                                   f"refs/hey-my-buddy/workspaces/{workspace_id}/"):
                        for ref in workspace._line(repository, "for-each-ref", "--format=%(refname)", prefix).splitlines():
                            workspace._git(repository, "update-ref", "-d", ref)
                    path = private_node_path(self.root, str(Path("boards", board_id, "workspaces", workspace_id)))
                    if path == Path(row["path"]):
                        # Imported Git allocations can share their parent with
                        # the first turn. Remove only that turn's private facts.
                        for name in ("request.json", "manifest.json"):
                            leaf = path / name
                            if linked(leaf):
                                raise BoardError("WORKSPACE_UNSAFE", "The private workspace fact is linked")
                            native_path(leaf).unlink(missing_ok=True)
                    else:
                        remove_tree(path)
        return True

    def redaction_paths(self, board_id):
        with self.ledger.connection() as db:
            containers = db.execute("SELECT container FROM managed_workspaces WHERE board_id=? AND container IS NOT NULL"
                                    " UNION SELECT container FROM managed_caches WHERE board_id=? AND container IS NOT NULL",
                                    (board_id, board_id)).fetchall()
            caches = db.execute("SELECT path FROM managed_caches WHERE board_id=?", (board_id,)).fetchall()
        root = self.configuration().get("workspaceRoot")
        state = self.root / "boards" / board_id
        return {"roots": sorted(({root} if root else set()) | {str(state / "workspaces"), str(state / "r")}
                                 | {str(Path(row["container"]).parent) for row in containers}),
                "caches": [row["path"] for row in caches]}


def _measure_tree(root, identity, deadline):
    if _directory_identity(root) != identity:
        raise BoardError("WORKSPACE_UNSAFE", "Workspace changed during measurement")
    pending = [root]
    size, entries = 0, 0
    fingerprint = hashlib.sha256()
    while pending:
        directory = pending.pop()
        if time.monotonic() > deadline:
            raise TimeoutError("Workspace measurement exceeded its bound")
        _require_directory(directory)
        with os.scandir(native_path(directory)) as scan:
            records = []
            for entry in scan:
                entries += 1
                if entries > _MAX_MEASURE_ENTRIES or time.monotonic() > deadline:
                    raise TimeoutError("Workspace measurement exceeded its bound")
                metadata = entry.stat(follow_symlinks=False)
                records.append((entry.name, metadata))
        for name, metadata in sorted(records):
            path = directory / name
            mode = metadata.st_mode
            fingerprint.update(workspace._json([path.relative_to(root).as_posix(), mode, metadata.st_ino,
                                                 metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns]))
            if stat.S_ISDIR(mode) and not getattr(metadata, "st_file_attributes", 0) & 0x400:
                pending.append(path)
            elif stat.S_ISREG(mode):
                size += metadata.st_size
    if _directory_identity(root) != identity:
        raise BoardError("WORKSPACE_UNSAFE", "Workspace changed during measurement")
    return size, fingerprint.hexdigest()
