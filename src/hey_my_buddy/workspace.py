"""Pinned Git workspaces and immutable artifacts, independent of board state.

The caller owns admission, reservations and process-stop evidence. In particular,
``seal`` may only be called after the Worker has proved that its child stopped.
No operation here changes the source checkout's HEAD, index or working files.
Stability and scope checks cover Git-managed paths and explicit untracked inputs;
ignored environments and caches are excluded unless selected. This is not an OS
sandbox or a claim that every physical file remains unchanged.
"""
from contextlib import ExitStack, contextmanager
from .paths import is_absolute_path, native_path, resolved_path
from . import locking
from . import private_dirs, private_files
from collections import Counter
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import subprocess
import stat
import struct

from .private_dirs import directory_mode
from .errors import BoardError
from .protocol.schemas import normalize_access
from .protocol.service_process import service_creation_flags
from .protocol.owned_process import WINDOWS_COMMAND_LINE_LIMIT
from .protocol.workspace_manifest import project_id as manifest_project_id
from .path_views import _bounded_path_fields

_WINDOWS = os.name == "nt"
_GIT_TIMEOUT_SECONDS = 60


_EXCLUSION_POLICY = {"version": 1, "kind": "git-standard",
                     "managedPaths": "tracked-and-nonignored-untracked", "selectedIgnored": "includeUntracked"}


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def manifest_file_reference(state_dir, manifest: dict) -> dict:
    """Locate the complete frozen input and hash the bytes written by its writer."""
    return {
        "path": str(Path(state_dir) / "workspaces" / manifest["workspaceId"] / "manifest.json"),
        "sha256": _sha(_json(manifest)),
    }


def _sha(value):
    return hashlib.sha256(value).hexdigest()


@contextmanager
def _errors():
    try:
        yield
    except BoardError:
        raise
    except OSError as error:
        raise BoardError("WORKSPACE_IO_ERROR", str(error), preparationCleanup=getattr(error, "preparation_cleanup", None)) from error
    except (KeyError, TypeError, ValueError) as error:
        raise BoardError("INVALID_WORKSPACE", "Malformed workspace argument or recovery record") from error


def _git_command(root, *args, repository_only=False, git_dir=None):
    # Do not inherit a caller's private index, repository, worktree or config
    # override. Read operations must not refresh the source index or run hooks.
    git_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    git_env.update(GIT_OPTIONAL_LOCKS="0", GIT_LITERAL_PATHSPECS="1", GIT_NO_REPLACE_OBJECTS="1",
                   GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    command = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
               "-c", "core.untrackedCache=false", "-c", "core.ignoreStat=false", "-c", "core.splitIndex=false",
               "-c", "core.longpaths=true", "--git-dir" if repository_only else "-C", str(root)]
    if git_dir is not None:
        command.extend(["--git-dir=" + str(git_dir), "--work-tree=" + str(root)])
    command.extend(args)
    return command, git_env


_GIT_DIAGNOSTIC_LIMIT = 2000


def _git_diagnostic(value):
    """Keep the diagnostic tail, including whether its prefix was omitted."""
    if isinstance(value, bytes):
        value = value.decode(errors="replace")
    text = str(value) if value is not None else ""
    return text[-_GIT_DIAGNOSTIC_LIMIT:], len(text) > _GIT_DIAGNOSTIC_LIMIT


def _git_failure(command, operation, *, stdout=None, stderr=None, returncode=None,
                 error=None, message="Git workspace operation failed", **details):
    output, output_truncated = _git_diagnostic(stdout)
    diagnostic, diagnostic_truncated = _git_diagnostic(stderr)
    reason, reason_truncated = _git_diagnostic(diagnostic or error or message)
    return BoardError("WORKSPACE_GIT_ERROR", message, argv=list(command), operation=operation,
                      returncode=returncode, stdout=output, stderr=diagnostic,
                      stdoutTruncated=output_truncated, stderrTruncated=diagnostic_truncated,
                      reason=reason, reasonTruncated=diagnostic_truncated or reason_truncated, **details)


def _git_unknown(command, operation, error, *, stdout=None, stderr=None, returncode=None):
    failure = _git_failure(command, operation, stdout=stdout, stderr=stderr,
                           returncode=returncode, error=error)
    return BoardError("WORKSPACE_GIT_UNKNOWN", "Git did not finish within the workspace wait limit",
                      **failure.details)


def _git_timeout(args):
    # Content, index and directory operations scale with the input. Small
    # metadata/control calls retain the bounded wait.
    unbounded = {"add", "reset", "checkout-index", "restore", "read-tree", "write-tree",
                 "update-index", "ls-files", "ls-tree", "diff", "cat-file", "bundle", "fetch", "checkout", "clean"}
    return None if (args[0] in unbounded or args[:2] == ("worktree", "remove")) else _GIT_TIMEOUT_SECONDS


def _git(root, *args, data=None, env=None, allowed=(0,), git_dir=None):
    command, git_env = _git_command(root, *args, git_dir=git_dir)
    git_env.update(env or {})
    try:
        result = subprocess.run(command, input=data, capture_output=True, env=git_env,
                                timeout=_git_timeout(args), creationflags=service_creation_flags())
    except subprocess.TimeoutExpired as error:
        raise _git_unknown(command, args[0], error, stdout=error.stdout, stderr=error.stderr) from error
    except OSError as error:
        raise _git_failure(command, args[0], stdout=getattr(error, "stdout", None),
                           stderr=getattr(error, "stderr", None), error=error) from error
    if result.returncode not in allowed:
        raise _git_failure(command, args[0], stdout=result.stdout, stderr=result.stderr,
                           returncode=result.returncode)
    return result.stdout


def _line(root, *args, **kwargs):
    return os.fsdecode(_git(root, *args, **kwargs).removesuffix(b"\n"))


def _git_in(git_dir, *args, allowed=(0,)):
    """Run one repository-only Git command against an explicit Git directory.

    ``-C`` into a Git directory makes Git treat the checkout as bare, which
    refuses worktree-requiring commands like ``stash list``. ``--git-dir``
    names the repository exactly; commands that read history and reflogs
    (``rev-parse``, ``reflog show``) need no work tree at all.
    """
    command, git_env = _git_command(git_dir, *args, repository_only=True)
    try:
        result = subprocess.run(command, input=None, capture_output=True, env=git_env,
                                timeout=_git_timeout(args), creationflags=service_creation_flags())
    except subprocess.TimeoutExpired as error:
        raise _git_unknown(command, args[0], error, stdout=error.stdout, stderr=error.stderr) from error
    except OSError as error:
        raise _git_failure(command, args[0], stdout=getattr(error, "stdout", None),
                           stderr=getattr(error, "stderr", None), error=error) from error
    if result.returncode not in allowed:
        raise _git_failure(command, args[0], stdout=result.stdout, stderr=result.stderr,
                           returncode=result.returncode)
    return result.stdout


def _repository_missing(path, *, allow_parent):
    """Prove absence from readable entries after Git rejected the location."""
    with _errors():
        directory = Path(path)
        while True:
            try:
                entries = os.listdir(native_path(directory))
            except OSError:
                # No absence proof: retain the original Git failure for an
                # unreadable location, as for any other failed Git operation.
                return False
            pointer = directory / ".git"
            try:
                facts = native_path(pointer).stat()
            except (FileNotFoundError, NotADirectoryError):
                pass
            else:
                if stat.S_ISDIR(facts.st_mode):
                    if "HEAD" in os.listdir(native_path(pointer)):
                        return False
                    # Git skips an invalid .git directory and can continue up.
                else:
                    content = native_path(pointer).read_bytes()
                    if not content.startswith(b"gitdir: "):
                        return False  # Malformed metadata is not proof of absence.
                    target_text = os.fsdecode(content[len(b"gitdir: "):]).strip()
                    if not target_text:
                        return False
                    target = Path(target_text)
                    if not is_absolute_path(target):
                        target = directory / target
                    try:
                        # Follow filesystem links before '..', as Git does.
                        # Resolve before native_path, which refuses traversal.
                        target = Path(os.path.realpath(target, strict=True))
                        return "HEAD" not in os.listdir(native_path(target))
                    except (FileNotFoundError, NotADirectoryError):
                        return True
            # Explicit Git directories (including bare repositories) have their
            # own metadata here, independently of a possible empty .git child.
            if "HEAD" in entries and ("objects" in entries or "commondir" in entries):
                return False
            if not allow_parent or directory.parent == directory:
                return True
            directory = directory.parent


def repository_at(path, *, allow_parent=False):
    """Find a repository at a known location; other read failures stay failures."""
    try:
        facts = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISDIR(facts.st_mode):
        return None
    try:
        common = _line(path, "rev-parse", "--path-format=absolute", "--git-common-dir",
                       env={} if allow_parent else {"GIT_CEILING_DIRECTORIES": str(Path(path).resolve().parent)})
    except BoardError as error:
        if (error.code == "WORKSPACE_GIT_ERROR" and error.details.get("returncode") == 128
                and _repository_missing(path, allow_parent=allow_parent)):
            return None
        raise
    return str(Path(common).resolve(strict=True))


def _project_refs(repository, workspace_id=None):
    patterns = ["refs/hey-my-buddy/project"]
    if workspace_id is not None:
        patterns.append(f"refs/hey-my-buddy/workspaces/{workspace_id}/")
    refs = {}
    for line in _git(repository, "for-each-ref", "--format=%(refname)%00%(objectname)%00%(objecttype)%00%(symref)",
                     *patterns).splitlines():
        parts = line.split(b"\0")
        if len(parts) != 4:
            raise BoardError("WORKSPACE_GIT_ERROR", "Invalid project reference inventory")
        name, oid, kind, symbolic = (os.fsdecode(part) for part in parts)
        refs[name] = (oid, kind, symbolic)
    marker = refs.get("refs/hey-my-buddy/project")
    if marker is None:
        return None, refs
    oid, kind, symbolic = marker
    if symbolic or kind != "blob":
        raise BoardError("WORKSPACE_CONFLICT", "The project marker must be a direct blob reference",
                         repositoryPath=str(repository))
    data = _git(repository, "cat-file", "blob", oid)
    if re.fullmatch(rb"[0-9a-f]{64}", data) is None:
        raise BoardError("WORKSPACE_CONFLICT", "The project marker contains an invalid project id",
                         repositoryPath=str(repository))
    return data.decode("ascii"), refs


def read_project_id(repository):
    return _project_refs(repository)[0]


def ensure_project_id(repository, *, preferred=None):
    project = read_project_id(repository)
    if project is not None:
        return project
    project = preferred if preferred is not None else secrets.token_hex(32)
    oid = _line(repository, "hash-object", "-t", "blob", "-w", "--stdin", data=project.encode("ascii"))
    try:
        _git(repository, "update-ref", "--no-deref", "refs/hey-my-buddy/project", oid, "0" * len(oid))
    except BoardError as error:
        try:
            winner = read_project_id(repository)
        except BoardError:
            raise error
        if winner is None:
            raise
        return winner
    return project


def locate_repository(manifest, *, cwd=None, candidates=(), repair=True, removal_started=False):
    """Locate this allocation, reconnecting only its own private checkout link."""
    portable = manifest.get("version") == 7
    common = None if portable else repository_at(manifest["checkoutRoot"])
    if common is not None:
        return common if read_project_id(common) == manifest_project_id(manifest) else None
    expected_ref = f"refs/hey-my-buddy/workspaces/{manifest['workspaceId']}/retained/input"
    seen = set()
    locations = [cwd] if cwd is not None else []
    locations.extend(candidates() if callable(candidates) else candidates)
    locations.append(manifest["snapshot"]["repositoryPath"])
    for location in locations:
        repository = repository_at(location, allow_parent=location == cwd)
        if repository is None or repository in seen:
            continue
        seen.add(repository)
        project, refs = _project_refs(repository, manifest["workspaceId"])
        retained = refs.get(expected_ref)
        if (project != manifest_project_id(manifest) or retained is None
                or retained[0] != manifest["inputCommit"] or retained[2]):
            continue
        # Existing checkouts belong to the Host and are never reconnected here.
        # Read-only callers only need objects and refs, not a working gitfile.
        # A vanished or linked checkout and an applying removal at its original
        # repository are judged by the cleanup boundary, not reconstructed here.
        reconnect = (not portable and manifest["kind"] == "worktree" and repair
                     and _path_present(Path(manifest["checkoutRoot"]))
                     and not private_dirs.linked(Path(manifest["checkoutRoot"]))
                     and not (removal_started and repository == manifest["snapshot"]["repositoryPath"]))
        if reconnect and not _reconnect_checkout(Path(repository), manifest):
            continue
        return repository
    return None


def _reconnect_checkout(repository, manifest):
    """Rewrite just the private gitfile after proving this physical allocation."""
    checkout = Path(manifest["checkoutRoot"])
    if private_dirs.linked(checkout) or not checkout.is_dir():
        return False
    pointer = checkout / ".git"
    if private_dirs.linked(pointer) or _path_present(pointer) and not pointer.is_file():
        return False
    registrations = repository / "worktrees"
    if not registrations.is_dir():
        return False
    for git_dir in registrations.iterdir():
        if private_dirs.linked(git_dir) or not git_dir.is_dir():
            continue
        backlink = _read(git_dir / "gitdir")
        if backlink is None:
            continue
        target = Path(os.fsdecode(backlink).strip())
        if not is_absolute_path(target):
            target = git_dir / target
        if target.resolve() != pointer.resolve():
            continue
        if _read(git_dir / "locked") != os.fsencode("hey-my-buddy:" + manifest["workspaceId"] + "\n"):
            return False
        # Both the immutable manifest and this caller's allocation lock bind
        # checkoutRoot to the blackboard's private physical allocation.
        private_files.publish_bytes(pointer, os.fsencode(f"gitdir: {git_dir}\n"))
        return True
    return False


def _repository(manifest):
    repository = locate_repository(manifest, repair=False)
    if repository is None:
        raise BoardError("WORKSPACE_REPOSITORY_NOT_FOUND", "The workspace repository could not be found",
                         checkoutRoot=manifest["checkoutRoot"])
    return Path(repository)


def _commit(root, ref):
    if not isinstance(ref, str) or not ref or "\0" in ref:
        raise BoardError("INVALID_WORKSPACE", "base.ref must be a nonempty Git revision")
    try:
        return _line(root, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    except BoardError as error:
        if error.code == "WORKSPACE_GIT_UNKNOWN":
            raise
        raise BoardError("WORKSPACE_REF_INVALID", "The workspace revision does not resolve to a commit", ref=ref) from error


def inspect(cwd: str, *, checkout=None) -> dict:
    """Read checkout links and the local project marker without creating one."""
    actual = _inspect(cwd, checkout=checkout)
    actual["projectId"] = read_project_id(actual["repositoryPath"])
    return actual


def _inspect(cwd: str, *, checkout=None) -> dict:
    """Read Git links; a recorded checkout must still occupy its exact root."""
    with _errors():
        if not isinstance(cwd, str) or not cwd or "\0" in cwd:
            raise BoardError("INVALID_WORKSPACE", "cwd must be a directory path")
        kind = checkout["kind"] if checkout is not None else None
        missing_code = ("WORKSPACE_CHECKOUT_NOT_FOUND" if kind == "existing"
                        else "WORKSPACE_REPOSITORY_NOT_FOUND")
        location = checkout["checkoutRoot"] if checkout is not None else cwd
        common = repository_at(location, allow_parent=checkout is None)
        if common is None:
            if checkout is not None:
                raise BoardError(missing_code, "The checkout or its Git link is no longer available", checkoutRoot=location)
            raise BoardError("WORKSPACE_UNSUPPORTED", "A non-bare Git checkout is required", cwd=cwd)
        path = Path(cwd).resolve(strict=True)
        if not path.is_dir():
            raise BoardError("INVALID_WORKSPACE", "cwd must be a directory", cwd=str(path))
        try:
            root = Path(_line(path, "rev-parse", "--show-toplevel")).resolve(strict=True)
            git_dir = Path(_line(path, "rev-parse", "--absolute-git-dir")).resolve(strict=True)
        except BoardError as error:
            if error.code == "WORKSPACE_GIT_UNKNOWN":
                raise
            raise BoardError("WORKSPACE_UNSUPPORTED", "A non-bare Git checkout is required", cwd=str(path)) from error
        if checkout is not None and str(root) != checkout["checkoutRoot"]:
            raise BoardError("WORKSPACE_CHANGED", "The execution checkout identity changed", field="checkoutRoot")
        if not path.is_relative_to(root):
            raise BoardError("WORKSPACE_UNSUPPORTED", "cwd is outside the Git checkout root", cwd=str(path))
        return {"path": str(path), "checkoutRoot": str(root), "gitDir": str(git_dir),
                "repositoryPath": common, "headCommit": _commit(root, "HEAD")}


def _relative(value, *, allow_root=False):
    if not isinstance(value, str) or not value or "\0" in value:
        raise BoardError("INVALID_WORKSPACE", "Workspace paths must be relative strings")
    parts = PurePosixPath(value).parts
    if (PurePosixPath(value).is_absolute()
            or (_WINDOWS and ("\\" in value or ":" in value))
            or any(part in ("..", ".git") or part.lower() == ".git" for part in parts)):
        raise BoardError("INVALID_WORKSPACE", "Workspace paths cannot escape the checkout or address Git metadata", path=value)
    normalized = str(PurePosixPath(value))
    if normalized == "." and not allow_root:
        raise BoardError("INVALID_WORKSPACE", "An explicit file or directory path is required", path=value)
    return normalized


def _in_scope(path, scope):
    return any(item == "." or path == item or path.startswith(item + "/") for item in scope)


@contextmanager
def _index(root, *, state_dir, copy=False, git_dir=None):
    """Keep Git's temporary index outside the Worker-writable checkout."""
    with ExitStack() as cleanup:
        directory = private_dirs.make_temporary_dir(prefix="hey-my-buddy-index-",
            directory=private_dirs.ensure_private_dir(Path(state_dir) / "tmp"))
        cleanup.callback(private_dirs.remove_tree, directory)
        index = Path(directory) / "index"
        if copy:
            # The index timestamp is Git's racy-clean watermark. A plain byte
            # copy with a newer timestamp could hide a same-size recent edit.
            source = Path(_line(root, "rev-parse", "--path-format=absolute", "--git-path", "index", git_dir=git_dir))
            if native_path(source).exists():
                with native_path(source).open("rb") as original, native_path(index).open("wb") as copied:
                    info = os.fstat(original.fileno())
                    shutil.copyfileobj(original, copied)
                os.utime(native_path(index), ns=(info.st_atime_ns, info.st_mtime_ns))
        yield {"GIT_INDEX_FILE": str(index)}


def _raw_entry(root, path):
    """The original-byte evidence for a regular file or link, without objects."""
    target = native_path(Path(root) / path)
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        if _WINDOWS:
            # The print name is the link text. os.readlink on Windows returns
            # the substitute name, which can introduce a device-path prefix.
            import win32file
            handle = win32file.CreateFile(str(target), 0, 7, None, 3, 0x02200000, None)
            try:
                raw = win32file.DeviceIoControl(handle, 0x000900A8, None, 16 * 1024)
            finally:
                handle.Close()
            offset, size = struct.unpack_from("<HH", raw, 12)
            text = raw[20 + offset:20 + offset + size].decode("utf-16-le")
        else:
            text = os.readlink(target)
        return ["120000", _sha(os.fsencode(text))]
    if (not stat.S_ISREG(info.st_mode)
            or (_WINDOWS and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)):
        raise BoardError("WORKSPACE_UNSUPPORTED", "Only regular files and symlinks can be observed", path=path)
    digest = hashlib.sha256()
    with target.open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    return ["100755" if info.st_mode & 0o111 else "100644", digest.hexdigest()]


def _entries(root, revision=None, *, env=None, git_dir=None):
    args = ("ls-tree", "-rz", revision) if revision else ("ls-files", "--stage", "-z")
    entries = {}
    for entry in _git(root, *args, env=env, git_dir=git_dir).split(b"\0"):
        if not entry:
            continue
        metadata, path = entry.split(b"\t", 1)
        mode, middle, last = metadata.decode().split()
        name = _relative(os.fsdecode(path))
        if mode not in ("100644", "100755", "120000"):
            raise BoardError("WORKSPACE_UNSUPPORTED", "Submodules and sparse index entries are not supported", path=name)
        if revision:
            oid = last
        else:
            oid = middle
            if last != "0":
                raise BoardError("WORKSPACE_UNMERGED", "Resolve the source index conflicts before preparing a workspace", path=name)
        entries[name] = [mode, oid]
    if not revision and any(entry.startswith(b"S ") for entry in _git(root, "ls-files", "-t", "-z", env=env, git_dir=git_dir).split(b"\0")):
        raise BoardError("WORKSPACE_UNSUPPORTED", "Sparse checkouts require an explicit full checkout")
    return entries


def _git_path_chunks(root, args, paths, *, env=None, git_dir=None):
    """Budget path argv using the command and environment Git will receive."""
    command, environment = _git_command(root, *args, git_dir=git_dir)
    environment.update(env or {})
    if _WINDOWS:
        def size(value):
            return len(subprocess.list2cmdline([value]).encode("utf-16-le", errors="surrogatepass")) // 2 + 1
        # Count Python's Windows quoting, spaces and terminating NUL. Leave
        # MAX_PATH units for CreateProcess's executable-name expansion.
        budget = WINDOWS_COMMAND_LINE_LIMIT - sum(size(value) for value in command) - 260
    else:
        pointer = struct.calcsize("P")
        def size(value):
            return len(os.fsencode(value)) + 1 + pointer
        # exec counts argv/env strings and their pointer tables. POSIX xargs
        # reserves another 2048 bytes for implementation/executable overhead.
        environment_size = sum(size(key + "=" + value) for key, value in environment.items())
        budget = os.sysconf("SC_ARG_MAX") - sum(size(value) for value in command) - environment_size - 2 * pointer - 2048
    chunk = []
    used = 0
    for path in paths:
        cost = size(path)
        if cost > budget:
            raise _git_failure([*command, path], args[0],
                               message="A workspace path does not fit the platform Git command line")
        if used + cost > budget:
            yield chunk
            chunk = []
            used = 0
        chunk.append(path)
        used += cost
    if chunk:
        yield chunk


def _untracked(root, selected, *, env=None, git_dir=None):
    # Git prunes ignored dependency/cache directories before listing files.
    # Keep literal matching in Git; only split its path argv at the OS limit.
    paths = set(_git(root, "ls-files", "--others", "--exclude-standard", "-z", env=env, git_dir=git_dir).split(b"\0"))
    args = ("ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--")
    for chunk in _git_path_chunks(root, args, selected, env=env, git_dir=git_dir):
        paths.update(_git(root, *args, *chunk, env=env, git_dir=git_dir).split(b"\0"))
    result = sorted(_relative(os.fsdecode(path)) for path in paths if path)
    return result


def _exact_untracked(root, paths, index):
    """Fixed file identities from a seal/tree, never Git directory selectors."""
    present = []
    for path in paths:
        if path in index:
            continue
        current = Path(root)
        for part in PurePosixPath(path).parts[:-1]:
            current /= part
            try:
                info = native_path(current).lstat()
            except FileNotFoundError:
                break
            if (not stat.S_ISDIR(info.st_mode)
                    or (_WINDOWS and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)):
                break
        else:
            try:
                info = native_path(Path(root) / path).lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                present.append(path)
    return present


def _observe(root, selectors=(), *, exact=(), recovery_scope=(), require_selected=False, state_dir,
             git_dir=None, capture=(), select_ignored=True):
    # One copy supplies both the recorded index and Git's worktree observation.
    # capture selects content for an output tree without changing the frozen
    # input selectors or the original-byte evidence in its fingerprint.
    head = _line(root, "rev-parse", "--verify", "HEAD^{commit}", git_dir=git_dir)
    with _index(root, state_dir=state_dir, copy=True, git_dir=git_dir) as environment:
        index = _entries(root, env=environment, git_dir=git_dir)
        paths = sorted(set(_untracked(root, selectors if select_ignored else (), env=environment, git_dir=git_dir))
                       | set(_exact_untracked(root, exact, index)))
        if index:
            _git(root, "update-index", "--no-assume-unchanged", "-z", "--stdin",
                 data=b"".join(os.fsencode(path) + b"\0" for path in index), env=environment, git_dir=git_dir)
        _git(root, "add", "-u", env=environment, git_dir=git_dir)
        fixed = set(exact)
        admitted = [path for path in paths if path in fixed or _in_scope(path, [*selectors, *recovery_scope, *capture])]
        if admitted:
            _git(root, "add", "--force", "--pathspec-from-file=-", "--pathspec-file-nul",
                 data=b"".join(os.fsencode(path) + b"\0" for path in admitted), env=environment, git_dir=git_dir)
        entries = _entries(root, env=environment, git_dir=git_dir)
    untracked = {path: _raw_entry(root, path) for path in paths}
    if any(value is None for value in untracked.values()):
        raise BoardError("WORKSPACE_CHANGED", "An untracked file disappeared during observation")
    untracked_entries = {path: entries[path] for path in admitted if path in entries}
    included = {path: entry for path, entry in untracked_entries.items()
                if path in fixed or _in_scope(path, [*selectors, *recovery_scope])}
    if require_selected:
        for path in selectors:
            if not any(_in_scope(candidate, [path]) for candidate in included):
                raise BoardError("INVALID_WORKSPACE", "includeUntracked does not select an untracked file", path=path)
    observation = {"head": head, "index": index,
                   "tracked": {path: entry for path, entry in entries.items() if path in index},
                   "untracked": untracked, "included": included}
    observation["fingerprint"] = _sha(_json(observation))
    observation["untrackedEntries"] = untracked_entries
    return observation


def _tree(root, entries, *, state_dir):
    # Trees already contain Git-normalized objects; no worktree is read here.
    with _index(root, state_dir=state_dir) as environment:
        _git(root, "read-tree", "--empty", env=environment)
        records = b"".join(mode.encode() + b" " + oid.encode() + b"\t" + os.fsencode(path) + b"\0"
                           for path, (mode, oid) in sorted(entries.items()))
        if records:
            _git(root, "update-index", "-z", "--index-info", data=records, env=environment)
        return _line(root, "write-tree", env=environment)


def _commit_tree(root, tree, parent, message):
    # Fixed metadata makes recovery after object creation deterministic; these
    # are snapshot commits, not user-authored history or branch changes.
    # https://git-scm.com/docs/git-commit-tree#_commit_information
    environment = {"GIT_AUTHOR_NAME": "hey-my-buddy snapshot", "GIT_AUTHOR_EMAIL": "hey-my-buddy@localhost",
                   "GIT_COMMITTER_NAME": "hey-my-buddy snapshot", "GIT_COMMITTER_EMAIL": "hey-my-buddy@localhost",
                   "GIT_AUTHOR_DATE": "@946684800 +0000", "GIT_COMMITTER_DATE": "@946684800 +0000"}
    return _line(root, "commit-tree", tree, "-p", parent, "--no-gpg-sign", data=(message + "\n").encode(), env=environment)


def _diff(root, before, after, *, portable=False):
    environment = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                   "GIT_ATTR_NOSYSTEM": "1"} if portable else None
    context = ("--unified=3",) if portable else ()
    return _git(root, "diff", "--binary", "--full-index", "--no-renames", "--no-ext-diff", "--no-textconv",
                "--no-color", "--src-prefix=a/", "--dst-prefix=b/", *context, before, after, "--", env=environment)


def _read(path):
    try:
        with os.fdopen(private_dirs.open_regular_fd(path, os.O_RDONLY), "rb") as stream:
            return stream.read()
    except FileNotFoundError:
        return None


def _record(path):
    data = _read(path)
    if data is None:
        return None
    try:
        return json.loads(data)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise BoardError("WORKSPACE_CONFLICT", "A workspace recovery record is malformed", path=str(path)) from error


def _write_once(path, data):
    try:
        private_files.publish_bytes(path, data, immutable=True)
    except FileExistsError as error:
        raise BoardError("WORKSPACE_CONFLICT", "An immutable workspace artifact already has different contents",
                         path=str(path)) from error


@contextmanager
def _lock(directory, *, create=True, recover_checkout=True):
    flags = os.O_RDWR | (os.O_CREAT if create else 0)
    path = directory / ".lock"
    try:
        descriptor = private_dirs.open_regular_fd(path, flags)
    except FileNotFoundError as error:
        raise BoardError("WORKSPACE_BUSY", "The workspace lock was removed while opening it") from error
    try:
        try:
            locking.lock(descriptor, blocking=False)
        except BlockingIOError as error:
            raise BoardError("WORKSPACE_BUSY", "Another operation is preparing or sealing this workspace") from error
        held = os.fstat(descriptor)
        try:
            current = native_path(path).lstat()
        except FileNotFoundError as error:
            raise BoardError("WORKSPACE_BUSY", "The workspace lock was removed while acquiring it") from error
        if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
            raise BoardError("WORKSPACE_BUSY", "The workspace lock changed while acquiring it")
        if recover_checkout and _workspace_identifier(directory.name):
            # A crashed Windows removal, or a crash between the idle probe's two
            # renames, can have left the checkout under its reserved removal
            # name; every proof under this lock addresses the canonical path,
            # so the boundary restores it first.
            _recover_windows_removal_sibling(directory / "checkout")
        yield
    finally:
        os.close(descriptor)


def _pin(root, ref, commit):
    # Compare-and-create, never move an existing reference to new contents.
    # https://git-scm.com/docs/git-update-ref#_description
    if _line(root, "symbolic-ref", "--quiet", ref, allowed=(0, 1)):
        raise BoardError("WORKSPACE_CONFLICT", "An immutable snapshot reference cannot be symbolic", ref=ref)
    current = _line(root, "rev-parse", "--verify", ref, allowed=(0, 128))
    if current == commit:
        return
    if current:
        raise BoardError("WORKSPACE_CONFLICT", "An immutable Git reference has different contents", ref=ref)
    _git(root, "update-ref", "--no-deref", ref, commit, "0" * len(commit))


def _selection(value):
    if not isinstance(value, dict):
        raise BoardError("INVALID_WORKSPACE", "Invalid execution selection")
    kind = value.get("kind")
    if kind == "selectors" and set(value) == {"kind", "selectors"} and isinstance(value["selectors"], list):
        return {"kind": kind, "selectors": sorted({_relative(path, allow_root=True) for path in value["selectors"]})}
    if kind == "recovery" and set(value) == {"kind"}:
        return dict(value)
    if kind == "seal" and set(value) == {"kind", "seal"}:
        seal = value["seal"]
        if (isinstance(seal, dict) and set(seal) == {"artifactId", "snapshotSha256"}
                and isinstance(seal["artifactId"], str) and seal["artifactId"]
                and isinstance(seal["snapshotSha256"], str) and re.fullmatch("[0-9a-f]{64}", seal["snapshotSha256"])):
            return {"kind": kind, "seal": dict(seal)}
    raise BoardError("INVALID_WORKSPACE", "Invalid execution selection")


def _intent(intent):
    allowed = {"kind", "cwd", "access", "accessNote", "base", "includeUntracked", "executionSelection", "writeScope", "integrator", "targetRef"}
    if not isinstance(intent, dict) or set(intent) - allowed:
        raise BoardError("INVALID_WORKSPACE", "Unknown executionWorkspace fields")
    if intent.get("kind") not in ("existing", "worktree") or intent.get("access") not in ("read", "write", "full"):
        raise BoardError("INVALID_WORKSPACE", "Workspace kind and access must be explicit")
    normalize_access(intent)
    base = intent.get("base")
    if not isinstance(base, dict) or set(base) - {"kind", "ref"} or base.get("kind") not in ("commit", "working-tree"):
        raise BoardError("INVALID_WORKSPACE", "Workspace base must select commit or working-tree")
    integrator = _actor_identity(intent.get("integrator"), "Workspace integrator", ("host", "lead"), role_only_host=True)
    if intent.get("targetRef") is not None and (not isinstance(intent["targetRef"], str) or not intent["targetRef"].strip()):
        raise BoardError("INVALID_WORKSPACE", "targetRef must be an attribution string")
    result = dict(intent, base=dict(base), integrator=integrator)
    if not isinstance(intent.get("cwd"), str) or not intent["cwd"] or "\0" in intent["cwd"]:
        raise BoardError("INVALID_WORKSPACE", "cwd must be a directory path")
    # Resolving a ref belongs to first preparation, not replay normalization.
    result["cwd"] = str(Path(intent["cwd"]).resolve())
    if "executionSelection" in intent:
        if "includeUntracked" in intent or intent["kind"] != "existing" or base["kind"] != "working-tree":
            raise BoardError("INVALID_WORKSPACE", "A continuation selection requires an existing working tree and no new selectors")
        result["executionSelection"] = _selection(intent["executionSelection"])
    for field in (("writeScope",) if "executionSelection" in intent else ("includeUntracked", "writeScope")):
        values = intent.get(field, [])
        if not isinstance(values, list):
            raise BoardError("INVALID_WORKSPACE", field + " must be a list")
        result[field] = sorted({_relative(value, allow_root=True) for value in values})
    result.setdefault("targetRef", None)
    if result["access"] != "read" and not result["writeScope"]:
        raise BoardError("INVALID_WORKSPACE", "Write access requires an explicit writeScope")
    if base["kind"] == "commit" and result.get("includeUntracked"):
        raise BoardError("INVALID_WORKSPACE", "Untracked input requires a working-tree base")
    return result


def _actor_identity(value, label, roles=("host", "lead", "console"), *, role_only_host=False):
    if role_only_host and isinstance(value, dict) and value.get("role") == "host":
        if value != {"role": "host"}:
            raise BoardError("INVALID_WORKSPACE", label + " records only the Host role")
        return dict(value)
    if (not isinstance(value, dict) or set(value) != {"role", "id"}
            or value.get("role") not in roles
            or not isinstance(value.get("id"), str) or not value["id"].strip()):
        raise BoardError("INVALID_WORKSPACE", label + " must have an allowed role and nonempty id")
    return dict(value)


def _mkdir(path):
    native_path(path).mkdir(mode=directory_mode(), exist_ok=True)


def _workspace_directory(state_dir, request_id):
    if not isinstance(request_id, str) or not request_id or "\0" in request_id:
        raise BoardError("INVALID_WORKSPACE", "request_id must be a nonempty stable identity")
    state_dir = Path(state_dir).resolve()
    native_path(state_dir).mkdir(mode=directory_mode(), parents=True, exist_ok=True)
    workspace_id = "ws-" + _sha(_json([str(state_dir), request_id]))[:32]
    _mkdir(state_dir / "workspaces")
    directory = state_dir / "workspaces" / workspace_id
    _mkdir(directory)
    return workspace_id, directory


def _snapshot(source, intent, workspace_id, *, state_dir, handoff=None, portable=False):
    root = Path(source["checkoutRoot"])
    base = _commit(root, intent["base"].get("ref", "HEAD"))
    base_entries = _entries(root, base)
    base_tree = _line(root, "rev-parse", base + "^{tree}")
    snapshot = {"repositoryPath": source["repositoryPath"],
                "sourceHead": source["headCommit"],
                "inputRef": f"refs/hey-my-buddy/workspaces/{workspace_id}/input",
                "stagedRef": f"refs/hey-my-buddy/workspaces/{workspace_id}/staged"}
    if intent["base"]["kind"] == "working-tree":
        selection = intent.get("executionSelection", {"kind": "selectors", "selectors": intent.get("includeUntracked", [])})
        selectors, exact, recovery_scope = [], [], []
        if selection["kind"] == "selectors":
            selectors = selection["selectors"]
        elif selection["kind"] == "seal":
            if (source["checkoutRoot"] != handoff[0]["checkoutRoot"]
                    or source["projectId"] != manifest_project_id(handoff[0])):
                raise BoardError("WORKSPACE_CHANGED", "The handoff belongs to another checkout")
            exact = handoff[1]["includedUntracked"]
        else:
            # Recovery admits only nonignored files in this authorized scope.
            recovery_scope = intent["writeScope"]
        observed = _observe(root, selectors, exact=exact, recovery_scope=recovery_scope,
                            require_selected=True, state_dir=state_dir, select_ignored=not portable)
        if observed["head"] != source["headCommit"]:
            raise BoardError("WORKSPACE_CHANGED", "The source HEAD changed during preparation")
        staged_tree = _tree(root, observed["index"], state_dir=state_dir)
        input_tree = _tree(root, observed["tracked"] | observed["included"], state_dir=state_dir)
        # A later turn may select its previous sealed output without moving the
        # source HEAD. Such a ref is an exact content handoff, not permission to
        # silently absorb unrelated edits made after that turn was sealed.
        if (selection["kind"] == "seal" or base != source["headCommit"]) and input_tree != base_tree:
            paths = sorted(_tree_changes(root, base_tree, input_tree))
            raise BoardError(
                "WORKSPACE_BASE_MISMATCH",
                "The working tree differs from the selected base commit; select the intended input state before submitting. "
                "Compare the working tree with the base commit in Git for the full diff",
                **_bounded_path_fields({"baseCommit": base, "paths": paths}, ("paths",)),
            )
        snapshot.update(excludedEntries={path: value for path, value in observed["untracked"].items() if path not in observed["included"]},
                        sourceFingerprint=observed["fingerprint"])
    else:
        staged_tree = input_tree = base_tree
        snapshot.update(excludedEntries={})
        if intent["kind"] == "existing":
            observed = _observe(root, [], state_dir=state_dir)
            if observed["head"] != base or observed["index"] != base_entries or observed["tracked"] != base_entries or observed["untracked"]:
                raise BoardError("WORKSPACE_BASE_MISMATCH", "The existing checkout does not exactly match the selected commit")
            snapshot["sourceFingerprint"] = observed["fingerprint"]
    staged_commit = base if staged_tree == base_tree else _commit_tree(root, staged_tree, base, workspace_id + " staged input")
    input_commit = base if input_tree == base_tree else _commit_tree(root, input_tree, base, workspace_id + " input")
    snapshot.update(stagedTree=staged_tree, stagedCommit=staged_commit)
    return {"baseCommit": base, "inputCommit": input_commit, "inputTree": input_tree, "snapshot": snapshot}


def _worktree_records(root):
    for record in _git(root, "worktree", "list", "--porcelain", "-z").split(b"\0\0"):
        fields = {}
        for line in record.split(b"\0"):
            key, _, value = line.partition(b" ")
            fields[os.fsdecode(key)] = os.fsdecode(value)
        if "worktree" in fields:
            yield fields


def _worktree_record(root, target):
    canonical = Path(target).resolve()
    return next((fields for fields in _worktree_records(root)
                 if Path(fields["worktree"]).resolve() == canonical), None)


def _require_checkout(root, observation, expected, *, state_dir, paths=None):
    actual = observation["tracked"] | observation["untrackedEntries"]
    selected = set(actual) | set(expected) if paths is None else paths
    mismatched = {path for path in selected if actual.get(path) != expected.get(path)}
    mismatched.update(path for path in observation["untracked"]
                      if (paths is None or path in paths) and path not in observation["untrackedEntries"])
    # add can retain cached aliases even though checkout wrote only one name.
    # For a new checkout, Git also lists every physical name from an empty
    # index; no content is reread. A selected restore needs this only when the
    # retained tree contains case aliases.
    prefixes = {prefix for path in expected for prefix in
                ("/".join(path.split("/")[:count]) for count in range(1, len(path.split("/")) + 1))}
    if paths is None or len({path.casefold() for path in prefixes}) != len(prefixes):
        with _index(root, state_dir=state_dir) as environment:
            names = {os.fsdecode(path) for path in _git(root, "ls-files", "--others", "-z", env=environment).split(b"\0") if path}
        mismatched.update(path for path in selected if path in expected and path not in names)
    if mismatched:
        raise BoardError("WORKSPACE_UNSUPPORTED", "Git cannot reproduce the requested tree on this filesystem",
                         paths=sorted(mismatched), reason="The Git observation after checkout differs from the input tree")


def _checkout_observation(root, expected, *, state_dir, selectors=(), exact=(), capture=(), paths=None, git_error=None):
    observed = _observe(root, selectors, exact=exact, state_dir=state_dir,
                        capture=[*capture, *expected] if git_error is not None else capture)
    try:
        _require_checkout(root, observed, expected, state_dir=state_dir, paths=paths)
    except BoardError as error:
        if git_error is not None:
            error.details["reason"] = git_error.details["reason"]
            raise error from git_error
        raise
    if git_error is not None:
        raise git_error
    return observed


def _checkout_cwd(target, relative):
    """Create the cwd through ordinary directories of this new checkout only."""
    current = target
    for count, part in enumerate(relative.parts, start=1):
        current = current / part
        location = native_path(current)
        try:
            info = location.lstat()
        except FileNotFoundError:
            location.mkdir()
            continue
        if (not stat.S_ISDIR(info.st_mode)
                or (_WINDOWS and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)):
            raise BoardError("WORKSPACE_UNSUPPORTED", "The working directory traverses a link or a non-directory",
                             paths=["/".join(relative.parts[:count])],
                             reason="Every cwd component must be an ordinary directory in the allocated checkout")
    return current


def _prepare_worktree(source, target, pinned, reason, *, state_dir):
    root = Path(source["repositoryPath"])
    entries = _entries(root, pinned["inputCommit"])
    native_target = native_path(target)
    if native_target.exists() or native_target.is_symlink():
        record = _worktree_record(root, target)
        if native_target.is_symlink() or not record or record.get("locked") != reason or "detached" not in record:
            raise BoardError("WORKSPACE_CONFLICT", "The worktree target is not owned by this preparation", path=str(target))
        identity = _inspect(str(target))
        observed = _observe(target, [], state_dir=state_dir)
        if (source["repositoryPath"] != identity["repositoryPath"]
                or observed["head"] != pinned["inputCommit"] or observed["index"] != entries or observed["tracked"] != entries or observed["untracked"]):
            raise BoardError("WORKSPACE_CONFLICT", "The interrupted worktree is incomplete or changed; it was preserved", path=str(target))
        _require_checkout(target, observed, entries, state_dir=state_dir)
        return None, observed, identity["gitDir"]
    # Capture physical ownership before Git writes the checkout.
    identity = None
    try:
        _git(root, "worktree", "add", "--detach", "--no-checkout", "--lock", "--reason", reason,
             str(target), pinned["inputCommit"])
        identity = _new_worktree_identity(target, source)
        write_error = None
        try:
            _git(target, "reset", "--hard", pinned["inputCommit"])
        except BoardError as error:
            if error.code != "WORKSPACE_GIT_ERROR":
                raise
            write_error = error
        observed = _checkout_observation(target, entries, state_dir=state_dir, git_error=write_error)
    except Exception as error:
        if identity is None and _path_present(target) and not native_target.is_symlink():
            try:
                identity = _new_worktree_identity(target, source)
            except Exception as proof_error:
                error.add_note("New allocation identity could not be proved: " + str(proof_error)[:2000])
        if identity is not None:
            _preparation_rollback(error, target, identity, pinned, reason)
        elif _path_present(target):
            _record_preparation_cleanup(error, target, {"removed": False, "path": str(target),
                "inputCommit": pinned["inputCommit"], "repositoryPath": str(root),
                "lock": reason, "reasons": ["allocation-identity-unproven"]})
        raise
    return identity, observed, identity["gitDir"]


def _new_worktree_identity(target, source):
    # Git wrote this regular pointer as part of worktree add. Capture the B1
    # git-dir identity and the physical directory before materialization.
    pointer = _read(target / ".git").decode().strip()
    if not pointer.startswith("gitdir: "):
        raise BoardError("WORKSPACE_UNSAFE", "The new checkout has no Git directory pointer")
    git_dir = Path(pointer[len("gitdir: "):])
    if not is_absolute_path(git_dir):
        git_dir = target / git_dir
    facts = native_path(target).stat()
    return {"gitDir": str(resolved_path(Path(os.path.normpath(git_dir)))), "repositoryPath": source["repositoryPath"],
            "physical": (facts.st_dev, facts.st_ino)}


def _preparation_rollback(error, target, identity, pinned, reason):
    """Revoke only this call's newly created, still physically owned worktree.

    An incomplete materialization has no published input manifest yet. Its local
    creation identity and fixed input record are retained even if removal fails.
    The original preparation error remains the exception the caller receives.
    """
    facts = {"path": str(target), "inputCommit": pinned["inputCommit"],
             "repositoryPath": pinned["snapshot"]["repositoryPath"], "lock": reason}
    try:
        actual = _inspect(str(target))
        native_target = native_path(target)
        physical = native_target.stat()
        if (native_target.is_symlink() or actual["checkoutRoot"] != str(target)
                or (physical.st_dev, physical.st_ino) != identity["physical"]):
            raise BoardError("WORKSPACE_UNSAFE", "The new allocation path changed")
        if identity["repositoryPath"] != actual["repositoryPath"]:
            raise BoardError("WORKSPACE_CHANGED", "The new allocation repository changed")
        root = Path(actual["repositoryPath"])
        record = _worktree_record(root, target)
        if (not record or record.get("locked") != reason or "detached" not in record
                or record.get("HEAD") != pinned["inputCommit"]):
            raise BoardError("WORKSPACE_UNSAFE", "The new allocation registration changed")
        for field, commit in (("inputRef", pinned["inputCommit"]),
                              ("stagedRef", pinned["snapshot"]["stagedCommit"])):
            ref = pinned["snapshot"][field]
            if (_line(root, "symbolic-ref", "--quiet", ref, allowed=(0, 1))
                    or _line(root, "rev-parse", "--verify", ref) != commit):
                raise BoardError("WORKSPACE_CONFLICT", "The new allocation fixed reference changed", ref=ref)
        _git(root, "worktree", "unlock", str(target))
        try:
            _git(root, "worktree", "remove", "--force", str(target))
        except Exception as remove_error:
            if _path_present(target):
                try:
                    _git(root, "worktree", "lock", "--reason", reason, str(target))
                except BoardError as relock_error:
                    if isinstance(remove_error, BoardError):
                        remove_error.details["relockError"] = relock_error.payload()
                    else:
                        remove_error.add_note("Relock failed: " + str(relock_error))
            raise
        facts["removed"] = not _path_present(target)
    except Exception as cleanup_error:
        facts.update(removed=False, cleanupError=(cleanup_error.payload() if isinstance(cleanup_error, BoardError)
                                                 else {"code": type(cleanup_error).__name__, "message": str(cleanup_error)[:2000]}))
    _record_preparation_cleanup(error, target, facts)


def _record_preparation_cleanup(error, target, facts):
    error.preparation_cleanup = facts
    if isinstance(error, BoardError):
        error.details["preparationCleanup"] = facts
    else:
        error.add_note("Preparation cleanup: " + _json(facts).decode())
    try:
        _write_once(target.parent / ("preparation-cleanup-" + _sha(_json(facts))[:16] + ".json"), _json(facts))
    except Exception as record_error:
        error.add_note("Preparation cleanup receipt failed: " + str(record_error)[:2000])


def _validate_manifest(manifest):
    fields = {"version", "workspaceId", "kind", "path", "checkoutRoot", "access",
              "baseCommit", "inputCommit", "inputTree", "writeScope", "integrator", "targetRef", "exclusionPolicy", "snapshot", "manifestSha256"}
    if not isinstance(manifest, dict) or type(manifest.get("version")) is not int or manifest["version"] not in (1, 2, 3, 4, 5, 6, 7):
        raise BoardError("INVALID_WORKSPACE", "Invalid workspace manifest schema")
    fields.update({"projectId"} if manifest["version"] in (4, 5, 6, 7) else {"checkoutId", "repositoryId"})
    if manifest["version"] in (1, 2) and manifest.get("access") == "full":
        fields.add("accessReason")
    portable = manifest["version"] == 7
    if portable:
        fields.add("portable")
    if set(manifest) != fields:
        raise BoardError("INVALID_WORKSPACE", "Invalid workspace manifest schema")
    expected = _sha(_json({key: value for key, value in manifest.items() if key != "manifestSha256"}))
    if expected != manifest["manifestSha256"]:
        raise BoardError("WORKSPACE_MANIFEST_CHANGED", "The workspace manifest hash does not match its contents")
    if manifest["version"] in (2, 3, 4, 5, 6, 7):
        _actor_identity(manifest["integrator"], "Workspace integrator", ("host", "lead"), role_only_host=manifest["version"] >= 6)
    if manifest["exclusionPolicy"] != _EXCLUSION_POLICY:
        raise BoardError("INVALID_WORKSPACE", "Unsupported workspace exclusion policy")
    snapshot_fields = {"repositoryPath", "stagedCommit", "stagedTree", "inputRef", "stagedRef",
                       "executionFingerprint", "excludedEntries"}
    if portable:
        snapshot_fields.remove("executionFingerprint")
    if manifest["version"] < 5:
        snapshot_fields.add("executionSelectors")
    if not isinstance(manifest["snapshot"], dict) or not snapshot_fields <= manifest["snapshot"].keys():
        raise BoardError("INVALID_WORKSPACE", "Invalid workspace snapshot")
    if manifest["kind"] not in ("existing", "worktree") or manifest["access"] not in ("read", "write", "full"):
        raise BoardError("INVALID_WORKSPACE", "Invalid manifest kind or access")
    for value in (manifest["path"], manifest["checkoutRoot"], manifest["snapshot"]["repositoryPath"]):
        if not isinstance(value, str) or not is_absolute_path(value):
            raise BoardError("INVALID_WORKSPACE", "Manifest paths must be absolute")
    snapshot = manifest["snapshot"]
    if manifest["version"] >= 5:
        if {"includeSelectors", "executionSelectors", "includedUntracked", "excludedUntracked"} & snapshot.keys():
            raise BoardError("INVALID_WORKSPACE", "A current snapshot carries a selection rule, not derived path lists")
        if manifest["kind"] == "existing":
            if _selection(snapshot.get("executionSelection")) != snapshot["executionSelection"]:
                raise BoardError("INVALID_WORKSPACE", "Execution selection paths must be normalized")
        elif "executionSelection" in snapshot:
            raise BoardError("INVALID_WORKSPACE", "A materialized worktree has no execution selection")
    selectors = (snapshot["executionSelectors"] if manifest["version"] < 5 else
                 snapshot.get("executionSelection", {}).get("selectors", []))
    for values in (manifest["writeScope"], selectors):
        if not isinstance(values, list) or any(_relative(value, allow_root=True) != value for value in values):
            raise BoardError("INVALID_WORKSPACE", "Manifest paths must be normalized")


def verify(manifest: dict, *, state_dir, require_unchanged: bool = True) -> dict:
    """Validate fixed input objects and actual execution checkout identity.

    Read workspaces always require unchanged managed input, as defined by the
    manifest's exclusionPolicy. Ignored caches may change. For a writable workspace,
    ``require_unchanged=False`` validates identity and immutable objects without
    comparing evolving files to the original execution fingerprint.
    """
    with _errors():
        _validate_manifest(manifest)
        if manifest["version"] == 7:
            _verify_portable_trees(manifest)
            return {"valid": True, "workspaceId": manifest["workspaceId"],
                    "checkoutRoot": manifest["checkoutRoot"], "projectId": manifest["projectId"], "unchanged": None}
        actual, _observation = _verify(manifest, state_dir=state_dir, require_unchanged=require_unchanged)
        return {"valid": True, "workspaceId": manifest["workspaceId"], "checkoutRoot": actual["checkoutRoot"],
                "projectId": actual["projectId"],
                "unchanged": True if require_unchanged or manifest["access"] == "read" else None}


def verify_frozen_input(manifest: dict, *, state_dir) -> None:
    """Prove a Router's pinned contents at its recorded root, without project refs."""
    with _errors():
        _validate_manifest(manifest)
        if manifest["version"] == 7:
            _verify_portable_trees(manifest)
            return
        _inspect(manifest["path"], checkout=manifest)
        _verify_contents(manifest, state_dir=state_dir, require_unchanged=True)


def _verify_portable_trees(manifest):
    repository = _repository(manifest)
    snapshot = manifest["snapshot"]
    for commit, tree in ((manifest["inputCommit"], manifest["inputTree"]),
                         (snapshot["stagedCommit"], snapshot["stagedTree"])):
        if _line(repository, "rev-parse", commit + "^{tree}") != tree:
            raise BoardError("WORKSPACE_MANIFEST_CHANGED", "The pinned input tree is inconsistent")


def _verify(manifest, *, state_dir, require_unchanged):
    """Observe one validated checkout, then verify its pinned contents."""
    actual = inspect(manifest["path"], checkout=manifest)
    if actual["projectId"] != manifest_project_id(manifest):
        raise BoardError("WORKSPACE_CHANGED", "The execution project changed", field="projectId")
    observation = _verify_contents(manifest, state_dir=state_dir, require_unchanged=require_unchanged)
    return actual, observation


def _verify_contents(manifest, *, state_dir, require_unchanged, observation=None):
    root = Path(manifest["checkoutRoot"])
    snapshot = manifest["snapshot"]
    if _line(root, "rev-parse", manifest["inputCommit"] + "^{tree}") != manifest["inputTree"]:
        raise BoardError("WORKSPACE_MANIFEST_CHANGED", "The pinned input tree is inconsistent")
    if manifest["kind"] == "existing" and snapshot["stagedTree"] != manifest["inputTree"]:
        if _line(root, "rev-parse", snapshot["stagedCommit"] + "^{tree}") != snapshot["stagedTree"]:
            raise BoardError("WORKSPACE_MANIFEST_CHANGED", "The pinned staged tree is inconsistent")
    if require_unchanged or manifest["access"] == "read":
        if observation is None:
            observation = _observe(root, **_observation_inputs(manifest), state_dir=state_dir)
        if observation["fingerprint"] != snapshot["executionFingerprint"]:
            raise BoardError("WORKSPACE_CHANGED", "The execution workspace no longer matches its prepared input")
    return observation


def execution_selection(manifest: dict) -> dict | None:
    """The bounded rule, with historical selectors read only by their version."""
    if manifest["version"] < 5:
        return {"kind": "selectors", "selectors": list(manifest["snapshot"]["executionSelectors"])}
    return manifest["snapshot"].get("executionSelection")


def input_untracked_paths(manifest: dict, *, repository=None) -> list[str]:
    """Paths present in the frozen input but absent from its frozen index."""
    root = Path(repository or manifest["checkoutRoot"])
    return sorted(_entries(root, manifest["inputTree"]).keys() - _entries(root, manifest["snapshot"]["stagedTree"]).keys())


def _observation_inputs(manifest, repository=None):
    selection = execution_selection(manifest)
    if selection is None:
        return {"selectors": []}
    if selection["kind"] == "selectors":
        return {"selectors": selection["selectors"]}
    return {"exact": input_untracked_paths(manifest, repository=repository)}


@contextmanager
def submission_preparation(state_dir: Path, request_id: str, intent: dict, *,
                           _preparation=None, before_prepare=None, handoff=None, portable_target=None):
    """Hold the original allocation lock through preparation and admission.

    Both kinds are new allocations when no manifest existed before this
    preparation. An earlier input record or checkout does not decide that fact;
    the revocation plan must prove every record, reference and physical target.
    Replaying an existing manifest never grants permission to revoke it.
    """
    with _errors():
        intent = _intent(intent)
        workspace_id, directory = _workspace_directory(state_dir, request_id)
    prepared = {}
    with ExitStack() as stack:
        stack.enter_context(_lock(directory, recover_checkout=portable_target is None))
        if portable_target is not None and handoff is not None:
            allocation = Path(state_dir) / "workspaces" / handoff[0]["portable"]["allocationId"]
            if allocation != directory:
                stack.enter_context(_lock(allocation, create=False, recover_checkout=False))
        with _errors():
            borrowed = _borrowed_submission_allocation(state_dir, intent) if portable_target is None else None
            if borrowed is not None:
                allocation = borrowed[0]
                if allocation != directory:
                    stack.enter_context(_lock(allocation))
                fresh = _borrowed_submission_allocation(state_dir, intent)
                if fresh != borrowed:
                    raise BoardError("WORKSPACE_CHANGED", "The borrowed allocation changed while its lock was acquired")
            new = _record(directory / "manifest.json") is None
            if new and before_prepare is not None:
                before_prepare(directory)
            if portable_target is not None:
                manifest = _prepare_portable(state_dir, directory, workspace_id, request_id, intent, portable_target,
                                             handoff=handoff)
                if _preparation is not None:
                    _preparation["replayed"] = not new
            elif _preparation is None:
                manifest = _prepare_locked(directory, workspace_id, request_id, intent, state_dir=state_dir, handoff=handoff)
            else:
                manifest = _prepare_locked(directory, workspace_id, request_id, intent, _preparation, state_dir=state_dir, handoff=handoff)
        prepared.update(manifest=manifest, newAllocation=new)
        yield prepared


def submission_revoke_plan(state_dir, manifest):
    """Inspect this new allocation under its preparation lock, outside SQLite.

    Any unproven record, changed content, reference or additional evidence keeps
    the entire allocation. The caller separately proves no board reference in
    a read snapshot before applying this plan with the same lock held.
    """
    with _errors():
        _validate_manifest(manifest)
        state = Path(state_dir).resolve()
        if not _workspace_identifier(manifest["workspaceId"]):
            raise BoardError("WORKSPACE_UNSAFE", "The submission workspace identity is invalid")
        directory = state / "workspaces" / manifest["workspaceId"]
        if private_dirs.linked(directory):
            raise BoardError("WORKSPACE_UNSAFE", "The rejected submission's private directory is linked")
        if _record(directory / "manifest.json") != manifest:
            raise BoardError("WORKSPACE_CONFLICT", "The rejected submission's snapshot changed before removal")
        request = _record(directory / "request.json")
        pinned = _record(directory / "input.json")
        expected_id = "ws-" + _sha(_json([str(state), request["requestId"]]))[:32]
        if (expected_id != manifest["workspaceId"] or (request["intent"]["kind"] != manifest["kind"] and manifest["version"] != 7)
                or pinned["inputCommit"] != manifest["inputCommit"]
                or pinned["inputTree"] != manifest["inputTree"]
                or pinned["snapshot"]["stagedCommit"] != manifest["snapshot"]["stagedCommit"]):
            raise BoardError("WORKSPACE_UNSAFE", "The submission records no longer prove this allocation")
        plan = {"manifest": manifest, "directory": directory, "allocation": None, "reasons": [],
                "repository": pinned["source"]["repositoryPath"]}
        # An interrupted Windows removal renamed this checkout already; the
        # boundary returns it to the canonical name, so the sibling is that
        # removal's own target, never additional evidence and never a second
        # standing path this plan has to accept.
        if manifest["version"] != 7:
            _recover_windows_removal_sibling(directory / "checkout")
        expected = {".lock", "request.json", "input.json", "manifest.json"}
        checkout_present = manifest["version"] != 7 and manifest["kind"] == "worktree" and _path_present(directory / "checkout")
        if checkout_present:
            expected.add("checkout")
        if {path.name for path in directory.iterdir()} != expected:
            plan["reasons"].append("additional-evidence")
            return plan
        actual = _inspect(manifest["checkoutRoot"]) if checkout_present else None
        common = (actual["repositoryPath"] if actual is not None else repository_at(pinned["source"]["path"]))
        if common != pinned["source"]["repositoryPath"]:
            raise BoardError("WORKSPACE_CHANGED", "The rejected submission's repository changed")
        repository = Path(common)
        prefix = f"refs/hey-my-buddy/workspaces/{manifest['workspaceId']}/"
        refs = set(_line(repository, "for-each-ref", "--format=%(refname)", prefix).splitlines())
        if refs != {prefix + suffix for suffix in ("input", "staged", "retained/input", "retained/staged")}:
            plan["reasons"].append("fixed-reference-set-changed")
            return plan
        for suffix, commit in (("input", manifest["inputCommit"]),
                               ("staged", manifest["snapshot"]["stagedCommit"]),
                               ("retained/input", manifest["inputCommit"]),
                               ("retained/staged", manifest["snapshot"]["stagedCommit"])):
            ref = prefix + suffix
            if (_line(repository, "symbolic-ref", "--quiet", ref, allowed=(0, 1))
                    or _line(repository, "rev-parse", "--verify", ref) != commit):
                plan["reasons"].append("fixed-reference-changed")
        if checkout_present:
            proof = _cleanup_inspect(state, manifest, repository=repository)
            plan["allocation"] = proof["allocation"]
            plan["reasons"].extend(proof["reasons"])
            if _git(Path(manifest["checkoutRoot"]), "ls-files", "--others", "--ignored", "--exclude-standard", "-z"):
                plan["reasons"].append("unsealed-changes")
        return plan


def revoke_submission(plan):
    """Remove a proven, unregistered allocation, preserving sweep evidence on failure.

    The original allocation lock is held and retained board uses were checked.
    The worktree goes before its manifest so failed Git removal retains the
    record the orphan sweep needs. All remaining removals follow creation in
    reverse order.
    The caller finishes the lock-file and directory removal under this same
    lock. The caller has persisted the revocation before any removal.
    """
    with _errors():
        manifest, directory = plan["manifest"], plan["directory"]
        repository = Path(plan["repository"])
        if plan["allocation"] is not None:
            _remove_worktree(repository, Path(manifest["checkoutRoot"]), manifest,
                             {"removed": True, "alreadyRemoved": True})
        elif manifest["kind"] == "worktree":
            # A previous attempt can have removed the checkout while its Git
            # registration still needs the same proven deletion.
            cleanup_remove(directory.parent.parent, manifest, repository=repository, check_project=False)
        (directory / "manifest.json").unlink()
        prefix = f"refs/hey-my-buddy/workspaces/{manifest['workspaceId']}/"
        for suffix, commit in (("staged", manifest["snapshot"]["stagedCommit"]), ("input", manifest["inputCommit"])):
            _git(repository, "update-ref", "--no-deref", "-d", prefix + suffix, commit)
        (directory / "input.json").unlink()
        for suffix, commit in (("retained/staged", manifest["snapshot"]["stagedCommit"]),
                               ("retained/input", manifest["inputCommit"])):
            _git(repository, "update-ref", "--no-deref", "-d", prefix + suffix, commit)
        (directory / "request.json").unlink()
        return {"removed": True}


def _borrowed_submission_allocation(state_dir, intent):
    """Prove a borrowed managed checkout before opening its existing lock.

    The new request's allocation lock cannot fence removal of another request's
    physical checkout. Unknown directories do not authorize creating a lock;
    only the original immutable allocation and current B1 identity do.
    """
    state = Path(state_dir).resolve()
    path = Path(intent["cwd"])
    try:
        parts = path.relative_to(state / "workspaces").parts
    except ValueError:
        return None
    if len(parts) < 2 or not _workspace_identifier(parts[0]) or parts[1] != "checkout":
        return None
    directory = state / "workspaces" / parts[0]
    original = _record(directory / "manifest.json")
    if original is None:
        return None
    _validate_manifest(original)
    allocation = _resolve_allocation(state, original)
    if (allocation is None or allocation["workspaceId"] != parts[0]
            or allocation["path"] != str(directory / "checkout")):
        raise BoardError("WORKSPACE_UNSAFE", "The borrowed checkout has no proven original allocation")
    actual, _observation = _verify(original, state_dir=state_dir, require_unchanged=False)
    if original["checkoutRoot"] != allocation["path"]:
        raise BoardError("WORKSPACE_CHANGED", "The borrowed execution checkout identity changed")
    registration = _worktree_record(Path(actual["repositoryPath"]), directory / "checkout")
    if registration is None or registration.get("locked") != "hey-my-buddy:" + parts[0]:
        raise BoardError("WORKSPACE_UNSAFE", "The borrowed checkout lost its original Git allocation lock")
    lock = directory / ".lock"
    facts = lock.stat()
    physical = [directory.stat(), (directory / "checkout").stat()]
    return directory, original, (tuple((item.st_dev, item.st_ino) for item in physical),
                                 facts.st_dev, facts.st_ino, facts.st_mode)


def prepare(state_dir: Path, request_id: str, intent: dict, *, _preparation=None, before_prepare=None,
            handoff=None, portable_target=None) -> dict:
    """Prepare once, then replay the same request's frozen input manifest."""
    with submission_preparation(state_dir, request_id, intent, _preparation=_preparation,
                                before_prepare=before_prepare, handoff=handoff, portable_target=portable_target) as prepared:
        return prepared["manifest"]


def _prepare_portable(state, directory, workspace_id, request_id, intent, target, *, handoff):
    """Freeze Git objects and ownership locally for a checkout on another node."""
    from .portable_workspace import preflight_tree

    manifest_path = directory / "manifest.json"
    portable = {"platform": target["platform"], "arch": target["arch"]}
    request = {"version": 7, "requestId": request_id, "intent": intent, "target": dict(portable)}
    _write_once(directory / "request.json", _json(request))
    stored = _record(manifest_path)
    if stored is not None:
        verify(stored, state_dir=state)
        return stored
    pinned = _record(directory / "input.json")
    if pinned is None:
        if handoff is None:
            source = _inspect(intent["cwd"])
            source["projectId"] = ensure_project_id(source["repositoryPath"])
            captured = _snapshot(source, intent, workspace_id, state_dir=state, portable=True)
            portable["cwd"] = Path(intent["cwd"]).relative_to(source["checkoutRoot"]).as_posix()
            portable["allocationId"] = workspace_id
        else:
            previous, output = handoff
            repository = _repository(previous)
            commit = previous["inputCommit"] if output is None else output["commit"]
            if output is not None:
                verify_sealed_output(previous, previous, output)
            source = {"repositoryPath": str(repository), "path": str(repository), "projectId": previous["projectId"]}
            tree = _line(repository, "rev-parse", commit + "^{tree}")
            captured = {"baseCommit": commit, "inputCommit": commit, "inputTree": tree,
                        "snapshot": {"repositoryPath": str(repository), "stagedCommit": commit, "stagedTree": tree,
                                     "excludedEntries": {}, "inputRef": f"refs/hey-my-buddy/workspaces/{workspace_id}/input",
                                     "stagedRef": f"refs/hey-my-buddy/workspaces/{workspace_id}/staged"}}
            portable.update(cwd=previous["portable"]["cwd"], allocationId=previous["portable"]["allocationId"])
        repository = source["repositoryPath"]
        commits = {"input": captured["inputCommit"], "staged": captured["snapshot"]["stagedCommit"]}
        for commit in dict.fromkeys(commits.values()):
            preflight_tree(repository, commit, portable["platform"], portable["arch"])
        for name, commit in commits.items():
            _pin(repository, f"refs/hey-my-buddy/workspaces/{workspace_id}/retained/{name}", commit)
        pinned = {"source": source, "portable": portable, **captured}
        _write_once(directory / "input.json", _json(pinned))
    source, portable, snapshot = pinned["source"], pinned["portable"], pinned["snapshot"]
    repository = snapshot["repositoryPath"]
    _pin(repository, snapshot["inputRef"], pinned["inputCommit"])
    _pin(repository, snapshot["stagedRef"], snapshot["stagedCommit"])
    checkout = directory.parent / portable["allocationId"] / "checkout"
    manifest = {"version": 7, "workspaceId": workspace_id, "kind": "worktree",
                "path": str(checkout / portable["cwd"]), "checkoutRoot": str(checkout),
                "projectId": source["projectId"], "access": intent["access"], "writeScope": intent["writeScope"],
                "integrator": intent["integrator"], "targetRef": intent["targetRef"],
                "exclusionPolicy": dict(_EXCLUSION_POLICY), "portable": portable, "snapshot": snapshot,
                **{key: pinned[key] for key in ("baseCommit", "inputCommit", "inputTree")}}
    manifest["manifestSha256"] = _sha(_json(manifest))
    _write_once(manifest_path, _json(manifest))
    return manifest


def _prepare_locked(directory, workspace_id, request_id, intent, preparation=None, *, state_dir, handoff=None):
    manifest = _record(directory / "manifest.json")
    request_path = directory / "request.json"
    request = _record(request_path)
    if manifest is None and request is not None and request["version"] != 6:
        raise BoardError("WORKSPACE_CONFLICT", "An unfinished historical request cannot create a new manifest")
    request_version = manifest["version"] if manifest is not None else 6
    expected_request = {"version": request_version, "requestId": request_id, "intent": intent}
    if request_version in (1,2,3,4,5):
        historical_intent = dict(request["intent"])
        if historical_intent["integrator"]["role"] == "host":
            historical_intent["integrator"] = {"role":"host"}
        if {**request,"intent":historical_intent} != expected_request:
            raise BoardError("WORKSPACE_CONFLICT","The historical workspace request differs from this preparation")
    else:
        _write_once(request_path, _json(expected_request))
    if preparation is not None:
        preparation["replayed"] = manifest is not None
    if intent.get("executionSelection", {}).get("kind") == "seal":
        final_input, output = handoff
        if (intent["executionSelection"]["seal"]["snapshotSha256"] != output["snapshotSha256"]
                or intent["base"].get("ref") != output["commit"]
                or not Path(intent["cwd"]).is_relative_to(Path(final_input["checkoutRoot"]))):
            raise BoardError("WORKSPACE_MANIFEST_CHANGED", "The continuation seal does not bind its allocation")
        verify_sealed_output(final_input, final_input, output)
    if manifest is not None:
        verify(manifest, state_dir=state_dir, require_unchanged=False)
        return manifest
    pinned = _record(directory / "input.json")
    fresh_input = pinned is None
    if pinned is None:
        source = _inspect(intent["cwd"])
        source["projectId"] = ensure_project_id(source["repositoryPath"])
        pinned = {"source": source, **_snapshot(source, intent, workspace_id, state_dir=state_dir, handoff=handoff)}
        # Keep newly created objects reachable before a durable record
        # promises they can be recovered, including across Git GC.
        _pin(source["repositoryPath"], f"refs/hey-my-buddy/workspaces/{workspace_id}/retained/input", pinned["inputCommit"])
        _pin(source["repositoryPath"], f"refs/hey-my-buddy/workspaces/{workspace_id}/retained/staged", pinned["snapshot"]["stagedCommit"])
        _write_once(directory / "input.json", _json(pinned))
    source = pinned["source"]
    repository = Path(pinned["snapshot"]["repositoryPath"])
    _pin(repository, pinned["snapshot"]["inputRef"], pinned["inputCommit"])
    _pin(repository, pinned["snapshot"]["stagedRef"], pinned["snapshot"]["stagedCommit"])
    identity = None
    try:
        path = Path(intent["cwd"])
        if intent["kind"] == "worktree":
            target = directory / "checkout"
            identity, prepared, git_dir = _prepare_worktree(source, target, pinned, "hey-my-buddy:" + workspace_id, state_dir=state_dir)
            relative = path.relative_to(source["checkoutRoot"])
            path = _checkout_cwd(target, relative)
        actual = _inspect(str(path))
        if intent["kind"] == "worktree" and (actual["checkoutRoot"] != str(target)
                                                or actual["gitDir"] != git_dir):
            raise BoardError("WORKSPACE_CHANGED", "The cwd does not belong to the allocated checkout",
                             path=str(path), checkoutRoot=str(target))
        if source["repositoryPath"] != actual["repositoryPath"]:
            raise BoardError("WORKSPACE_CHANGED", "The execution repository changed during preparation")
        snapshot = dict(pinned["snapshot"])
        if intent["kind"] == "existing":
            snapshot["executionSelection"] = intent.get("executionSelection", {"kind": "selectors", "selectors": intent.get("includeUntracked", [])})
        if intent["kind"] == "existing" and source["checkoutRoot"] != actual["checkoutRoot"]:
            raise BoardError("WORKSPACE_CHANGED", "The existing checkout changed after its input was frozen")
        if intent["kind"] == "existing" and not fresh_input:
            prepared_input = {**pinned, "version": 6, "kind": intent["kind"], "checkoutRoot": actual["checkoutRoot"], "snapshot": snapshot}
            replay = _observe(Path(actual["checkoutRoot"]), **_observation_inputs(prepared_input), state_dir=state_dir)
            if replay["fingerprint"] != pinned["snapshot"]["sourceFingerprint"]:
                raise BoardError("WORKSPACE_CHANGED", "The existing checkout changed after its input was frozen")
        fingerprint = (pinned["snapshot"]["sourceFingerprint"] if intent["kind"] == "existing" else
                       prepared["fingerprint"])
        snapshot["executionFingerprint"] = fingerprint
        manifest = {"version": 6, "workspaceId": workspace_id, "kind": intent["kind"], "path": str(path),
                    "checkoutRoot": actual["checkoutRoot"], "projectId": source["projectId"], "access": intent["access"],
                    "baseCommit": pinned["baseCommit"], "inputCommit": pinned["inputCommit"], "inputTree": pinned["inputTree"],
                    "writeScope": intent["writeScope"], "integrator": intent["integrator"], "targetRef": intent["targetRef"],
                    "exclusionPolicy": dict(_EXCLUSION_POLICY), "snapshot": snapshot}
        manifest["manifestSha256"] = _sha(_json(manifest))
        _write_once(directory / "manifest.json", _json(manifest))
        return manifest
    except Exception as error:
        if identity is not None:
            _preparation_rollback(error, target, identity, pinned, "hey-my-buddy:" + workspace_id)
        raise


RESOLUTION_ACTIONS = ("restore", "adopt", "abandon")


def _entry_state(entries, path):
    item = entries.get(path)
    return None if item is None else {"mode": item[0], "oid": item[1]}


def _observed_states(root, observation, paths):
    states = {}
    for path in paths:
        item = observation["untracked"].get(path) if path in observation["untracked"] else _raw_entry(root, path)
        if item is None:
            states[path] = None
            continue
        mode = item[0]
        indexed = observation["index"].get(path)
        if _WINDOWS and mode != "120000" and indexed is not None and indexed[0] in ("100644", "100755"):
            # Preserve the mode of this existing evidence format: Windows has
            # no chmod execute bit for a tracked ordinary file.
            mode = indexed[0]
        states[path] = {"mode": mode, "sha256": item[1]}
    return states


def _scope_evidence(root, manifest, observation, violations, changed, index_changes, excluded_changes, initial, initial_index):
    """Complete, content-addressed evidence for one out-of-scope failure site."""
    ordered = sorted(violations)
    entries = []
    states = _observed_states(root, observation, ordered)
    for path in ordered:
        entries.append({
            "path": path,
            "authorized": _entry_state(initial, path),
            "authorizedIndex": _entry_state(initial_index, path),
            "observed": states[path],
            "observedIndex": _entry_state(observation["index"], path),
            "changed": path in changed,
            "indexChanged": path in index_changes,
            "excludedChanged": path in excluded_changes,
        })
    return {
        "version": 1,
        "workspaceId": manifest["workspaceId"],
        "manifestSha256": manifest["manifestSha256"],
        "observedFingerprint": observation["fingerprint"],
        "writeScope": list(manifest["writeScope"]),
        "blockingPaths": ordered,
        "changedPaths": list(changed),
        "entries": entries,
    }


def _output_entries(root, manifest, observation, *, allow_outside_scope=False, allowed_paths=None,
                    allowed_excluded=(), state_dir=None):
    initial = _entries(root, manifest["inputCommit"])
    staged_tree = manifest["snapshot"]["stagedTree"]
    initial_index = (_entries(root, staged_tree)
                     if manifest["kind"] == "existing" and staged_tree != manifest["inputTree"] else initial)
    excluded = manifest["snapshot"]["excludedEntries"] if manifest["kind"] == "existing" else {}
    scope = manifest["writeScope"]
    # Paths an earlier Host decision already promoted (adopt) or a previous Host
    # seal carried stay authorized even though they sit outside the original
    # write scope; anything newly outside is still a violation.
    allowed = set(allowed_paths or ())
    entries = dict(observation["tracked"])
    violations = set()
    adopted = set()
    excluded_changes = set()
    for path, fingerprint in observation["untracked"].items():
        if path in excluded and excluded[path] == fingerprint:
            continue
        if path in excluded:
            excluded_changes.add(path)
        entry = observation["untrackedEntries"].get(path)
        if entry is None:
            violations.add(path)
            continue
        if _in_scope(path, scope) or path in allowed or initial.get(path) == entry:
            entries[path] = entry
        elif allow_outside_scope:
            entries[path] = entry
            adopted.add(path)
        else:
            violations.add(path)
    for path in excluded.keys() - observation["untracked"].keys():
        excluded_changes.add(path)
    changed = sorted(path for path in initial.keys() | entries.keys() if initial.get(path) != entries.get(path))
    index_changes = {path for path in initial_index.keys() | observation["index"].keys()
                     if initial_index.get(path) != observation["index"].get(path)}
    outside = {path for path in set(changed) | index_changes | (excluded_changes - set(allowed_excluded or ()))
               if not _in_scope(path, scope) and path not in allowed}
    if allow_outside_scope:
        # An explicitly adopted site promotes these exact paths; the record keeps
        # them named as adopted so a later reader never mistakes them for authorized.
        adopted |= outside
    else:
        violations |= outside
    if violations:
        evidence = _scope_evidence(root, manifest, observation, violations, changed, index_changes, excluded_changes,
                                   initial, initial_index)
        raise BoardError("WORKSPACE_SCOPE_VIOLATION", "Managed workspace paths contain changes outside the declared write scope",
                         paths=sorted(violations), changedPaths=changed, evidence=evidence)
    return entries, changed, sorted(excluded_changes), sorted(adopted)


def _finish_output(repository, output, directory, *, manifest, fresh=False, portable=False):
    _validate_output_record(manifest, output)
    expected_ref = f"refs/hey-my-buddy/workspaces/{output['workspaceId']}/outputs/{directory.name}"
    if output["ref"] != expected_ref or output["diffPath"] != str(directory / "output.patch"):
        raise BoardError("WORKSPACE_CONFLICT", "The sealed output record is inconsistent")
    patch_path = directory / "output.patch"
    patch_data = _read(patch_path)
    if patch_data is None:
        patch_data = _diff(repository, output["inputCommit"], output["commit"], portable=portable)
    if _sha(patch_data) != output["diffSha256"]:
        raise BoardError("WORKSPACE_CONFLICT", "The immutable output diff changed", path=str(patch_path))
    if not fresh:
        _verify_output_git(repository, output)
    _write_once(patch_path, patch_data)
    _pin(repository, output["ref"], output["commit"])
    _write_once(directory / "output.json", _json(output))
    return output


def seal(state_dir: Path, manifest: dict, task_id: str, attempt_id: str, *, portable=False) -> dict:
    """Seal a stopped attempt's managed output, preserving its fixed Git ref/diff.

    PRECONDITION: the caller has proved process shutdown and still owns the
    workspace reservation. This function neither inspects processes nor proves
    shutdown. The same identity replays its immutable output even after later
    edits or removal of the execution worktree.
    """
    return _seal_output(state_dir, manifest, task_id, attempt_id, suffix="", kind=None, portable=portable)


def host_seal(state_dir: Path, manifest: dict, task_id: str, attempt_id: str, *, allowed_paths=(),
              allowed_excluded=(), admission_check=None) -> dict:
    """Seal the Host's own unsealed managed changes as an independent partial output.

    A Host cancellation must preserve the Worker's earlier fixed partial
    output of the same task/attempt, so this record, its Git ref and its patch
    live beside that output under ``<output id>-host`` and replay independently.
    ``allowed_paths`` names the exact paths an earlier Host decision (an adopted
    conflict site or a previous Host seal) already promoted; they are treated as
    authorized while any newly changed path outside the write scope still fails.
    ``allowed_excluded`` names excluded paths left absent by a settled abandon.
    The caller's ``admission_check`` runs under the workspace lock before any
    output write, sharing the fence used to mark macro task deletion.
    """
    return _seal_output(state_dir, manifest, task_id, attempt_id, suffix="-host", kind="host-output",
                        allowed_paths=tuple(allowed_paths or ()), allowed_excluded=allowed_excluded,
                        admission_check=admission_check)


def _seal_output(state_dir: Path, manifest: dict, task_id: str, attempt_id: str, *,
                 suffix: str, kind: str | None, allowed_paths: tuple = (), allowed_excluded=(),
                 admission_check=None, portable=False) -> dict:
    with _errors():
        _validate_manifest(manifest)
        workspace_id = manifest["workspaceId"]
        workspace_dir = Path(state_dir).resolve() / "workspaces" / workspace_id
        if _record(workspace_dir / "manifest.json") != manifest:
            raise BoardError("WORKSPACE_CONFLICT", "This state directory does not own the supplied workspace manifest")
        with _lock(workspace_dir):
            if admission_check is not None:
                admission_check()
            _mkdir(workspace_dir / "outputs")
            output_id = _sha(_json([task_id, attempt_id]))
            directory = workspace_dir / "outputs" / (output_id + suffix)
            _mkdir(directory)
            output = _record(directory / "output.json") or _record(directory / "pending.json")
            if output is not None:
                if output.get("taskId") != task_id or output.get("attemptId") != attempt_id or output.get("manifestSha256") != manifest["manifestSha256"]:
                    raise BoardError("WORKSPACE_CONFLICT", "This output identity belongs to a different attempt or input")
                # Recovering between pending.json and output.patch must reuse the
                # exact portable diff configuration the record was created with.
                return _finish_output(_repository(manifest), output, directory, manifest=manifest,
                                      portable=bool(portable or "scopeViolations" in output.get("snapshot", {})))
            actual, observation = _verify(manifest, state_dir=state_dir, require_unchanged=False)
            repository = Path(actual["repositoryPath"])
            root = Path(manifest["checkoutRoot"])
            if observation is None:
                observation = _observe(root, **_observation_inputs(manifest), state_dir=state_dir,
                                       capture=["."] if portable else [*manifest["writeScope"], *allowed_paths])
            if manifest["access"] == "read":
                entries, changed, excluded_changes, outside = _entries(root, manifest["inputTree"]), [], [], []
            else:
                try:
                    entries, changed, excluded_changes, outside = _output_entries(
                        root, manifest, observation, allowed_paths=allowed_paths,
                        allow_outside_scope=portable, allowed_excluded=allowed_excluded, state_dir=state_dir)
                except BoardError as error:
                    # The failed site keeps a durable record of exactly
                    # which managed paths diverged and from which authorized state.
                    # It is evidence for a Host decision, never a new baseline.
                    if error.code == "WORKSPACE_SCOPE_VIOLATION" and isinstance(error.details.get("evidence"), dict):
                        evidence_dir = workspace_dir / "outputs" / output_id
                        _mkdir(evidence_dir)
                        _record_scope_evidence(evidence_dir, error.details["evidence"], task_id, attempt_id)
                    raise
            tree = _tree(root, entries, state_dir=state_dir)
            changed = sorted(_tree_changes(root, manifest["inputTree"], tree))
            head = observation["head"]
            worker_commit = (kind is None and head != manifest["inputCommit"]
                             and _line(repository, "rev-parse", head + "^{tree}") == tree
                             and _is_ancestor(repository, manifest["inputCommit"], head))
            commit = (head if worker_commit else manifest["inputCommit"] if tree == manifest["inputTree"]
                      else _commit_tree(root, tree, manifest["inputCommit"], workspace_id + " output " + directory.name))
            commit_kind = "worker" if worker_commit else "evidence"
            patch_data = _diff(repository, manifest["inputCommit"], commit, portable=portable)
            snapshot = {"version": 2, "commitKind": commit_kind, "headCommit": head, "indexSha256": _sha(_json(observation["index"])),
                        "observationSha256": observation["fingerprint"], "tree": tree, "changedPaths": changed,
                        "excludedChangedPaths": excluded_changes, "manifestSha256": manifest["manifestSha256"],
                        "includedUntracked": sorted(entries.keys() & observation["untracked"].keys()),
                        "workspaceId": workspace_id, "taskId": task_id, "attemptId": attempt_id,
                        "baseCommit": manifest["baseCommit"], "inputCommit": manifest["inputCommit"],
                        "commit": commit, "diffSha256": _sha(patch_data)}
            if portable:
                snapshot["scopeViolations"] = outside
            output = {"version": 2, "commitKind": commit_kind, "workspaceId": workspace_id, "taskId": task_id, "attemptId": attempt_id,
                      "manifestSha256": manifest["manifestSha256"], "baseCommit": manifest["baseCommit"],
                      "inputCommit": manifest["inputCommit"], "commit": commit, "tree": tree, "changedPaths": changed,
                      "includedUntracked": snapshot["includedUntracked"],
                      "snapshot": snapshot, "snapshotSha256": _sha(_json(snapshot)),
                      "ref": f"refs/hey-my-buddy/workspaces/{workspace_id}/outputs/{directory.name}",
                      "diffPath": str(directory / "output.patch"), "diffSha256": _sha(patch_data)}
            if kind is not None:
                output["kind"] = kind
            if allowed_paths:
                # The exact previously promoted paths this record relied on; a later
                # cleanup proof re-derives the same allowance from the sealed record.
                output["adoptedPaths"] = sorted(allowed_paths)
                snapshot["adoptedPaths"] = sorted(allowed_paths)
                output["snapshotSha256"] = _sha(_json(snapshot))
            # Retention precedes the recovery record: GC must not discard a
            # chosen output while final reference publication is interrupted.
            _pin(repository, f"refs/hey-my-buddy/workspaces/{workspace_id}/retained/output-{directory.name}", commit)
            _write_once(directory / "pending.json", _json(output))
            _write_once(directory / "output.patch", patch_data)
            return _finish_output(repository, output, directory, manifest=manifest, fresh=True, portable=portable)


def cumulative_patch(manifest: dict, artifact: dict, original_commit: str) -> dict:
    """Freeze a whole-micro-task patch from the seal/resolve in this call chain."""
    with _errors():
        _validate_manifest(manifest)
        if original_commit == manifest["inputCommit"]:
            return {"baseCommit": original_commit, "path": artifact["diffPath"],
                    "sha256": artifact["diffSha256"], "changedPaths": list(artifact["changedPaths"])}
        repository, changed = _artifact_binding(manifest, manifest, artifact)
        base = _commit(repository, original_commit)
        data = _diff(repository, base, artifact["commit"])
        path = Path(artifact["diffPath"]).with_name("cumulative-" + base + ".patch")
        _write_once(path, data)
        return {"baseCommit": base, "path": str(path),
                "sha256": _sha(data),
                "changedPaths": sorted(changed) if base == artifact["inputCommit"] else sorted(_tree_changes(repository, base, artifact["commit"]))}


# -- scope failure evidence and Host-directed recovery ------------------------
def check_scope(state_dir: Path, manifest: dict, task_id: str, attempt_id: str, *,
                allowed_paths=(), admission_check=None) -> None:
    """Check a stopped attempt against its frozen scope before capturing recovery input."""
    with _errors():
        _validate_manifest(manifest)
        workspace_dir = Path(state_dir).resolve() / "workspaces" / manifest["workspaceId"]
        with _lock(workspace_dir):
            if admission_check is not None:
                admission_check()
            if _record(workspace_dir / "manifest.json") != manifest:
                raise BoardError("WORKSPACE_CONFLICT", "This state directory does not own the supplied workspace manifest")
            _verify(manifest, state_dir=state_dir, require_unchanged=False)
            if manifest["access"] == "read":
                return
            root = Path(manifest["checkoutRoot"])
            observation = _observe(root, **_observation_inputs(manifest), state_dir=state_dir,
                                   capture=[*manifest["writeScope"], *allowed_paths])
            try:
                _output_entries(root, manifest, observation, allowed_paths=allowed_paths, state_dir=state_dir)
            except BoardError as error:
                if error.code == "WORKSPACE_SCOPE_VIOLATION" and isinstance(error.details.get("evidence"), dict):
                    directory = workspace_dir / "outputs" / _sha(_json([task_id, attempt_id]))
                    _mkdir(directory.parent)
                    _mkdir(directory)
                    _record_scope_evidence(directory, error.details["evidence"], task_id, attempt_id)
                raise


def _record_scope_evidence(directory, evidence, task_id, attempt_id):
    """Keep one failure-site record per observed workspace fingerprint."""
    record = dict(evidence, taskId=task_id, attemptId=attempt_id)
    folder = directory / "scope-conflicts"
    _mkdir(folder)
    _write_once(folder / f"{record['observedFingerprint']}.json", _json(record))


def _scope_records(workspace_dir, manifest, task_id, attempt_id):
    folder = workspace_dir / "outputs" / _sha(_json([task_id, attempt_id])) / "scope-conflicts"
    if not native_path(folder).exists():
        return []
    if not native_path(folder).is_dir():
        raise BoardError("WORKSPACE_CONFLICT", "The scope evidence path is not a regular directory", path=str(folder))
    records = []
    for entry in sorted(native_path(folder).glob("*.json")):
        path = folder / entry.name
        record = _record(path)
        if not isinstance(record, dict):
            raise BoardError("INVALID_WORKSPACE", "Malformed scope failure evidence", path=str(path))
        if (record.get("taskId") != task_id or record.get("attemptId") != attempt_id
                or record.get("workspaceId") != manifest["workspaceId"]
                or record.get("manifestSha256") != manifest["manifestSha256"]):
            continue
        records.append((native_path(path).stat().st_mtime_ns, path.name, record))
    records.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [record for _, _, record in records]


def scope_conflicts(state_dir, manifest: dict, task_id: str, attempt_id: str) -> list[dict]:
    """The durable out-of-scope failure-site evidence of one stopped attempt.

    Records are read-only evidence; they are never a workspace baseline. The
    caller holds the checkout reservation and rechecks the owner around this call.
    """
    with _errors():
        _validate_manifest(manifest)
        workspace_dir = Path(state_dir).resolve() / "workspaces" / manifest["workspaceId"]
        return _scope_records(workspace_dir, manifest, task_id, attempt_id)


def normalize_scope(values) -> list[str]:
    """Normalize one explicit relative write scope, rejecting escapes."""
    with _errors():
        if not isinstance(values, list):
            raise BoardError("INVALID_WORKSPACE", "writeScope must be a list")
        return sorted({_relative(value, allow_root=True) for value in values})


# -- shared stash observations (facts, never gates) ---------------------------
def _shell_quoted(value: str) -> str:
    """One POSIX single-quoted shell word; nothing inside is ever interpreted."""
    return "'" + str(value).replace("'", "'\\''") + "'"


def _stash_unknown(repository_path, reason) -> dict:
    return stash_observation_unknown(repository_path, reason)


def stash_observation_unknown(repository_path, reason) -> dict:
    """The honest unread observation for one repository: state ``unknown``.

    An unknown is a fact about a failed reading, never an empty list and never
    an error: callers freeze it beside the reason so a Host can tell "there
    were no stash entries" from "the stash list could not be read".
    """
    return {"version": 1, "repositoryPath": str(repository_path), "state": "unknown",
            "reason": str(reason), "entries": None, "truncated": False, "totalCount": None}


def shared_stash_inventory(repository_path) -> dict:
    """One read-only observation of the stash entries a repository shares.

    Managed checkouts are worktrees of the user's repository: ``refs/stash`` and
    its reflog live in the common Git directory, so a stash created or removed in
    any worktree — the user's own checkout included — is visible and removable in
    every other one. Callers pass the snapshot's common Git directory, which
    owns the shared reflog; ``reflog show`` reads it without a work tree. Each
    entry records its commit id and the full
    description Git itself shows (``%gs``, the reflog subject; Git stores
    newline-bearing messages flattened there, while the commit object keeps the
    full text). A repository that cannot be read is an honest ``unknown``
    observation, never an error: a fact that cannot be read must not block or
    fail otherwise ready work.
    """
    path = str(repository_path)
    try:
        if _git_in(path, "rev-parse", "--verify", "--quiet", "refs/stash", allowed=(0, 1)).strip():
            payload = _git_in(path, "reflog", "show", "--format=%H%x00%gs%x00", "refs/stash")
        else:
            # No stash ref at all is a complete, empty observation.
            payload = b""
    except BoardError as error:
        reason = error.details.get("reason") if isinstance(error.details, dict) else None
        return _stash_unknown(path, reason or error.message)
    tokens = payload.split(b"\0")
    entries = []
    for index in range(0, len(tokens) - 1, 2):
        # ``--format`` terminates every entry with a newline, which lands on the
        # next record's hash token; descriptions keep their own bytes verbatim.
        commit = tokens[index][1:] if tokens[index].startswith(b"\n") else tokens[index]
        name = commit.decode()
        # Valid UTF-8 passes through exactly. Undecodable bytes become U+FFFD
        # deterministically: the description is display text, the commit id is
        # the exact recoverable identity, and canonical JSON must stay encodable.
        description = tokens[index + 1].decode("utf-8", "replace")
        if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", name) is None:
            return _stash_unknown(path, "the stash reflog did not parse as commit ids and descriptions")
        entries.append({"commit": name, "description": description})
    return {"version": 1, "repositoryPath": path, "state": "observed",
            "entries": entries, "truncated": False, "totalCount": len(entries)}


def shared_stash_comparison(start, seal) -> dict:
    """Compare two stash observations by complete entries.

    An entry is its commit id together with its description: the same commit
    stashed twice with different descriptions is two entries, an identical
    re-registration of the same pair is not a change, and the stash's stack
    position is not part of its identity because popping one entry shifts every
    index without losing content. ``state`` is ``observed`` when both sides
    were read and ``unknown`` when a side could not be read. This record is
    evidence for a Host; it restores nothing, judges nothing and can never
    fail a seal or a verification.
    """
    def observed(record):
        return (isinstance(record, dict) and record.get("version") == 1 and record.get("state") == "observed"
                and isinstance(record.get("entries"), list)
                and all(isinstance(item, dict) and isinstance(item.get("commit"), str)
                        and isinstance(item.get("description"), str) for item in record["entries"]))

    def counted(record):
        return Counter((item["commit"], item["description"]) for item in record["entries"])

    record = {"version": 1, "state": "unknown", "changed": None,
              "lostEntries": [], "newEntries": [], "lostCount": 0, "newCount": 0, "truncated": False}
    unknown = [side for side, value in (("start", start), ("seal", seal)) if not observed(value)]
    if unknown:
        record["unknownSides"] = unknown
        return record
    lost_entries, new_entries = [], []
    lost = counted(start)
    lost.subtract(counted(seal))
    for (commit, description), count in sorted((item for item in lost.items() if item[1] > 0),
                                                key=lambda item: (-item[1], item[0][0], item[0][1])):
        for _ in range(count):
            lost_entries.append({"commit": commit, "description": description, "cause": "unknown",
                                 "recoverCommand": f"git stash store -m {_shell_quoted(description)} {commit}"})
    new = counted(seal)
    new.subtract(counted(start))
    for (commit, description), count in sorted((item for item in new.items() if item[1] > 0),
                                               key=lambda item: (-item[1], item[0][0], item[0][1])):
        for _ in range(count):
            new_entries.append({"commit": commit, "description": description})
    record.update(
        lostEntries=lost_entries,
        newEntries=new_entries,
        lostCount=len(lost_entries),
        newCount=len(new_entries),
        state="observed",
        changed=bool(lost_entries or new_entries),
    )
    return record


def _conflict_index(records):
    entries = {}
    for record in records:
        for entry in record.get("entries") or []:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                raise BoardError("INVALID_WORKSPACE", "Malformed scope failure evidence")
            entries.setdefault(entry["path"], entry)
    return entries


def _site_conflicts(root, recorded, selected, observation):
    """Compare the Git observation with the recorded or authorized site."""
    states = _observed_states(root, observation, selected)
    current = observation["tracked"] | observation["untrackedEntries"]
    return [path for path in selected
            if (states[path] != recorded[path].get("observed")
                and _entry_state(current, path) != recorded[path].get("authorized"))
            or _entry_state(observation["index"], path) not in
               (recorded[path].get("observedIndex"), recorded[path].get("authorizedIndex"))]


def _update_index(root, before, entries):
    """Update selected entries without replacing other staging flags or stats."""
    changed = {path: entry for path, entry in entries.items() if _entry_state(before, path) != entry}
    if changed:
        records = b"".join(
            (b"0 " + b"0" * len(before[path][1]) if entry is None else
             entry["mode"].encode() + b" " + entry["oid"].encode()) + b"\t" + os.fsencode(path) + b"\0"
            for path, entry in sorted(changed.items()))
        _git(root, "update-index", "-z", "--index-info", data=records)


def _restore_paths(root, observation, worktree, index, *, state_dir, selectors=(), exact=(), capture=()):
    """Git writes the selected worktree paths and the authorized staging state."""
    current = observation["tracked"] | observation["untrackedEntries"]
    desired = dict(current)
    for path, entry in worktree.items():
        if entry is None:
            desired.pop(path, None)
        else:
            desired[path] = [entry["mode"], entry["oid"]]
    tree = _tree(root, desired, state_dir=state_dir)
    selected = sorted(path for path in worktree if path in current or path in desired)
    if selected:
        current_tree = _tree(root, current, state_dir=state_dir)
        with _index(root, state_dir=state_dir) as environment:
            _git(root, "read-tree", current_tree, env=environment)
            try:
                _git(root, "restore", "--source=" + tree, "--worktree", "--pathspec-from-file=-", "--pathspec-file-nul",
                     data=b"".join(os.fsencode(path) + b"\0" for path in selected), env=environment)
            except BoardError as error:
                if error.code != "WORKSPACE_GIT_ERROR":
                    raise
                return _checkout_observation(root, desired, state_dir=state_dir, selectors=selectors, exact=exact,
                                             capture=[*capture, *worktree], paths=worktree, git_error=error)
    _update_index(root, observation["index"], index)
    return _checkout_observation(root, desired, state_dir=state_dir, selectors=selectors, exact=exact,
                                 capture=[*capture, *worktree], paths=worktree)


def _blocking_paths(root, manifest, observation, *, state_dir):
    try:
        _output_entries(root, manifest, observation, state_dir=state_dir)
    except BoardError as error:
        if error.code != "WORKSPACE_SCOPE_VIOLATION":
            raise
        return list(error.details.get("paths") or [])
    return []


def _reset_site(root, manifest, observation, *, state_dir):
    """Return every managed path to the authorized input content and index state."""
    initial = _entries(root, manifest["inputCommit"])
    initial_index = _entries(root, manifest["snapshot"]["stagedTree"] if manifest["kind"] == "existing" else manifest["inputTree"])
    excluded = manifest["snapshot"]["excludedEntries"] if manifest["kind"] == "existing" else {}
    current_index = observation["index"]
    selected = set(observation["tracked"]) | set(initial) | set(current_index) | set(initial_index)
    for path, fingerprint in observation["untracked"].items():
        if path in excluded and excluded[path] == fingerprint:
            continue
        selected.add(path)
    ordered = sorted(selected)
    states = {path: _entry_state(initial, path) for path in ordered}
    after = _restore_paths(root, observation, states,
                           {path: _entry_state(initial_index, path) for path in ordered},
                           state_dir=state_dir, **_observation_inputs(manifest), capture=manifest["writeScope"])
    # An excluded cache was never captured by content, so a modified one cannot be
    # returned mechanically; it is reported instead of being silently accepted.
    remaining = sorted(path for path, fingerprint in excluded.items()
                       if after["untracked"].get(path) != fingerprint)
    return sorted(selected), remaining, after


def _snapshot_record(manifest, observation, tree, entries, changed, excluded_changes, task_id, attempt_id, commit, patch_data):
    return {"version": 1, "headCommit": observation["head"], "indexSha256": _sha(_json(observation["index"])),
            "observationSha256": observation["fingerprint"], "tree": tree, "changedPaths": changed,
            "excludedChangedPaths": excluded_changes, "manifestSha256": manifest["manifestSha256"],
            "includedUntracked": sorted(entries.keys() & observation["untracked"].keys()),
            "workspaceId": manifest["workspaceId"], "taskId": task_id, "attemptId": attempt_id,
            "baseCommit": manifest["baseCommit"], "inputCommit": manifest["inputCommit"],
            "commit": commit, "diffSha256": _sha(patch_data)}


def _finish_record(repository, record, directory, *, ref_name, ref_kind, record_name, patch_name, bindings):
    _verify_output_git(repository, record)
    expected_ref = f"refs/hey-my-buddy/workspaces/{record['workspaceId']}/{ref_kind}/{ref_name}"
    if (_sha(_json(record["snapshot"])) != record["snapshotSha256"]
            or any(record.get(key) != record["snapshot"].get(key) for key in bindings)
            or record["ref"] != expected_ref or record["diffPath"] != str(directory / patch_name)):
        raise BoardError("WORKSPACE_CONFLICT", "The resolved workspace record is inconsistent")
    patch_path = directory / patch_name
    patch_data = _read(patch_path)
    if patch_data is None:
        patch_data = _diff(repository, record["inputCommit"], record["commit"])
    if _sha(patch_data) != record["diffSha256"]:
        raise BoardError("WORKSPACE_CONFLICT", "The immutable resolved diff changed", path=str(patch_path))
    _write_once(patch_path, patch_data)
    _pin(repository, record["ref"], record["commit"])
    _write_once(directory / record_name, _json(record))
    return record


_RECORD_BINDINGS = ("workspaceId", "taskId", "attemptId", "manifestSha256", "baseCommit", "inputCommit",
                    "commit", "tree", "changedPaths", "includedUntracked", "diffSha256")


def _validate_resolution_record_schema(record):
    """Keep the field meaning of each immutable resolution format distinct."""
    if not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] not in (1, 2, 3, 4):
        raise BoardError("WORKSPACE_CONFLICT", "Unsupported workspace resolution record version")
    kind, action = record.get("kind"), record.get("action")
    if not ((kind == "resolution" and action in ("restore", "adopt"))
            or (kind == "abandoned-site" and action == "abandon")):
        raise BoardError("WORKSPACE_CONFLICT", "Invalid workspace resolution record kind or action")
    explanation = "note" if record["version"] >= 3 else "reason"
    other = "reason" if explanation == "note" else "note"
    if (explanation not in record or other in record
            or record[explanation] is not None and not isinstance(record[explanation], str)):
        raise BoardError("WORKSPACE_CONFLICT", "Invalid workspace resolution record explanation")
    if record["version"] == 1:
        if not isinstance(record.get("actor"), str) or not record["actor"].strip():
            raise BoardError("WORKSPACE_CONFLICT", "Invalid historical workspace resolution actor")
    else:
        _actor_identity(record.get("actor"), "Workspace resolution actor", role_only_host=record["version"] == 4)


def _replay_record(directory, names, *, task_id, attempt_id, manifest):
    """An already published record of the same identity, or None."""
    for name in names:
        record = _record(directory / name)
        if record is None:
            continue
        _validate_resolution_record_schema(record)
        if (record.get("taskId") != task_id or record.get("attemptId") != attempt_id
                or record.get("manifestSha256") != manifest["manifestSha256"]
                or record.get("workspaceId") != manifest["workspaceId"]):
            raise BoardError("WORKSPACE_CONFLICT", "This resolution identity belongs to a different attempt or input")
        return record
    return None


def _resolution_record(root, manifest, repository, directory, observation, *, state_dir, task_id, attempt_id, action, actor, note, conflict_fingerprint):
    workspace_id = manifest["workspaceId"]
    output_id = _sha(_json([task_id, attempt_id]))
    names = (f"resolve-{action}.json", f"resolve-{action}-pending.json")
    existing = _replay_record(directory, names, task_id=task_id, attempt_id=attempt_id, manifest=manifest)
    if existing is not None:
        return _finish_record(repository, existing, directory, ref_name=f"{output_id}-{action}",
                              ref_kind="resolutions", record_name=f"resolve-{action}.json",
                              patch_name=f"resolve-{action}.patch", bindings=_RECORD_BINDINGS)
    entries, changed, excluded_changes, adopted = _output_entries(root, manifest, observation,
                                                                  allow_outside_scope=(action == "adopt"), state_dir=state_dir)
    tree = _tree(root, entries, state_dir=state_dir)
    changed = sorted(_tree_changes(root, manifest["inputTree"], tree))
    commit = manifest["inputCommit"] if tree == manifest["inputTree"] else _commit_tree(root, tree, manifest["inputCommit"], workspace_id + " resolution " + output_id)
    patch_data = _diff(repository, manifest["inputCommit"], commit)
    snapshot = _snapshot_record(manifest, observation, tree, entries, changed, excluded_changes, task_id, attempt_id, commit, patch_data)
    snapshot["adoptedPaths"] = adopted
    record = {"version": 4, "kind": "resolution", "action": action, "actor": actor, "note": note,
              "conflictFingerprint": conflict_fingerprint, "workspaceId": workspace_id, "taskId": task_id,
              "attemptId": attempt_id, "manifestSha256": manifest["manifestSha256"],
              "baseCommit": manifest["baseCommit"], "inputCommit": manifest["inputCommit"], "commit": commit,
              "tree": tree, "changedPaths": changed, "adoptedPaths": adopted,
              "includedUntracked": snapshot["includedUntracked"],
              "snapshot": snapshot, "snapshotSha256": _sha(_json(snapshot)),
              "ref": f"refs/hey-my-buddy/workspaces/{workspace_id}/resolutions/{output_id}-{action}",
              "diffPath": str(directory / f"resolve-{action}.patch"), "diffSha256": _sha(patch_data)}
    _pin(repository, f"refs/hey-my-buddy/workspaces/{workspace_id}/retained/resolution-{output_id}-{action}", commit)
    _write_once(directory / f"resolve-{action}-pending.json", _json(record))
    _write_once(directory / f"resolve-{action}.patch", patch_data)
    return _finish_record(repository, record, directory, ref_name=f"{output_id}-{action}", ref_kind="resolutions",
                          record_name=f"resolve-{action}.json", patch_name=f"resolve-{action}.patch",
                          bindings=_RECORD_BINDINGS)


def _abandoned_record(root, manifest, repository, directory, observation, *, state_dir, task_id, attempt_id, actor, note, conflict_fingerprint):
    """Preserve the abandoned site as immutable evidence before returning input."""
    workspace_id = manifest["workspaceId"]
    output_id = _sha(_json([task_id, attempt_id]))
    names = ("abandoned.json", "abandoned-pending.json")
    existing = _replay_record(directory, names, task_id=task_id, attempt_id=attempt_id, manifest=manifest)
    if existing is not None:
        return _finish_record(repository, existing, directory, ref_name=output_id, ref_kind="abandoned",
                              record_name="abandoned.json", patch_name="abandoned.patch", bindings=_RECORD_BINDINGS)
    entries = observation["tracked"] | observation["untrackedEntries"]
    tree = _tree(root, entries, state_dir=state_dir)
    changed = sorted(_tree_changes(root, manifest["inputTree"], tree))
    commit = _commit_tree(root, tree, manifest["inputCommit"], workspace_id + " abandoned " + output_id)
    patch_data = _diff(repository, manifest["inputCommit"], commit)
    snapshot = _snapshot_record(manifest, observation, tree, entries, changed, [], task_id, attempt_id, commit, patch_data)
    record = {"version": 4, "kind": "abandoned-site", "action": "abandon", "actor": actor, "note": note,
              "conflictFingerprint": conflict_fingerprint, "workspaceId": workspace_id, "taskId": task_id,
              "attemptId": attempt_id, "manifestSha256": manifest["manifestSha256"],
              "baseCommit": manifest["baseCommit"], "inputCommit": manifest["inputCommit"], "commit": commit,
              "tree": tree, "changedPaths": changed, "includedUntracked": snapshot["includedUntracked"],
              "snapshot": snapshot, "snapshotSha256": _sha(_json(snapshot)),
              "ref": f"refs/hey-my-buddy/workspaces/{workspace_id}/abandoned/{output_id}",
              "diffPath": str(directory / "abandoned.patch"), "diffSha256": _sha(patch_data)}
    _pin(repository, f"refs/hey-my-buddy/workspaces/{workspace_id}/retained/abandoned-{output_id}", commit)
    _write_once(directory / "abandoned-pending.json", _json(record))
    _write_once(directory / "abandoned.patch", patch_data)
    return _finish_record(repository, record, directory, ref_name=output_id, ref_kind="abandoned",
                          record_name="abandoned.json", patch_name="abandoned.patch", bindings=_RECORD_BINDINGS)


def _resolution_result(action, state, artifact, resolved, preserved, remaining, observed_fingerprint, resolved_fingerprint):
    return {
        "action": action,
        "state": state,
        "artifact": artifact,
        "resolvedPaths": sorted(resolved),
        "preservedPaths": sorted(preserved),
        "remainingPaths": sorted(remaining),
        "observedFingerprint": observed_fingerprint,
        "resolvedFingerprint": resolved_fingerprint,
    }


def resolve(state_dir, manifest: dict, *, task_id: str, attempt_id: str, action: str, paths,
            observed_fingerprint: str, note: str | None = None, actor: dict | None = None,
            admission_check=None):
    """Mechanically settle one recorded out-of-scope failure site.

    ``restore`` returns the selected paths to their authorized content while
    preserving every other legal change, ``adopt`` explicitly promotes the exact
    recorded site into a new immutable output, and ``abandon`` preserves the whole
    failed site as evidence and returns the checkout to its authorized input state.
    Compare-and-swap failures preserve the site and report the conflicting paths.
    All Git work happens here, outside any database transaction; the caller
    rechecks the acting role and current domain and workspace identities before recording the result.
    Its ``admission_check`` runs under the workspace lock before changing the
    failed site or publishing a Git reference.
    """
    with _errors():
        _validate_manifest(manifest)
        actor = _actor_identity(actor, "Workspace resolution actor", role_only_host=True)
        if action not in RESOLUTION_ACTIONS:
            raise BoardError("INVALID_WORKSPACE", "Resolution action must be restore, adopt or abandon")
        if not isinstance(observed_fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", observed_fingerprint) is None:
            raise BoardError("INVALID_WORKSPACE", "observedFingerprint must be a workspace fingerprint")
        if paths is None:
            selected_paths = []
        elif isinstance(paths, list) and all(isinstance(value, str) for value in paths):
            selected_paths = sorted({_relative(value) for value in paths})
        else:
            raise BoardError("INVALID_WORKSPACE", "paths must be a list of relative workspace paths")
        workspace_id = manifest["workspaceId"]
        workspace_dir = Path(state_dir).resolve() / "workspaces" / workspace_id
        if _record(workspace_dir / "manifest.json") != manifest:
            raise BoardError("WORKSPACE_CONFLICT", "This state directory does not own the supplied workspace manifest")
        with _lock(workspace_dir):
            if admission_check is not None:
                admission_check()
            output_id = _sha(_json([task_id, attempt_id]))
            directory = workspace_dir / "outputs" / output_id
            _mkdir(directory)
            records = _scope_records(workspace_dir, manifest, task_id, attempt_id)
            if not records:
                raise BoardError("WORKSPACE_CONFLICT", "No recorded scope failure evidence exists for this attempt", attemptId=attempt_id)
            entries = _conflict_index(records)
            blocking = sorted({path for record in records for path in record.get("blockingPaths") or []})
            root = Path(manifest["checkoutRoot"])
            actual, _observation = _verify(manifest, state_dir=state_dir, require_unchanged=False)
            repository = Path(actual["repositoryPath"])
            capture = (["."] if action in ("adopt", "abandon") else
                       [*manifest["writeScope"], *(selected_paths or blocking)])
            observation = _observe(root, **_observation_inputs(manifest), state_dir=state_dir, capture=capture)
            if observation["fingerprint"] != observed_fingerprint:
                raise BoardError("WORKSPACE_CHANGED", "The workspace does not match the fingerprint the Host observed",
                                 observedFingerprint=observed_fingerprint, currentFingerprint=observation["fingerprint"])
            if action == "adopt":
                if selected_paths:
                    raise BoardError("INVALID_WORKSPACE", "Adoption binds the whole recorded site and takes no path selection")
                if observed_fingerprint != records[0]["observedFingerprint"]:
                    raise BoardError("WORKSPACE_CONFLICT", "Adoption must bind the exact recorded failure site",
                                     recordedFingerprint=records[0]["observedFingerprint"])
                record = _resolution_record(root, manifest, repository, directory, observation,
                                            task_id=task_id, attempt_id=attempt_id, action="adopt", actor=actor,
                                            note=note, conflict_fingerprint=records[0]["observedFingerprint"], state_dir=state_dir)
                return _resolution_result("adopt", "adopted", record, blocking, [], [],
                                          observation["fingerprint"], record["snapshot"]["observationSha256"])
            if action == "abandon":
                if selected_paths:
                    raise BoardError("INVALID_WORKSPACE", "Abandon returns the whole site and takes no path selection")
                evidence = _abandoned_record(root, manifest, repository, directory, observation,
                                             task_id=task_id, attempt_id=attempt_id, actor=actor,
                                             note=note, conflict_fingerprint=records[0]["observedFingerprint"], state_dir=state_dir)
                reset, remaining, after = _reset_site(root, manifest, observation, state_dir=state_dir)
                excluded_keys = set(manifest["snapshot"]["excludedEntries"]) if manifest["kind"] == "existing" else set()
                remaining = sorted(set(remaining) | set(_blocking_paths(root, manifest, after, state_dir=state_dir)))
                non_excluded_remaining = set(remaining) - excluded_keys
                return _resolution_result("abandon", "open" if non_excluded_remaining else "abandoned", evidence,
                                          reset, [], remaining, observation["fingerprint"], after["fingerprint"])
            selected = selected_paths or blocking
            unknown = [path for path in selected if path not in entries]
            if unknown:
                raise BoardError("INVALID_WORKSPACE", "Selected paths have no recorded failure evidence", paths=unknown[:32])
            if not selected:
                raise BoardError("WORKSPACE_CONFLICT", "The recorded failure site has no blocking path to restore")
            conflicting = _site_conflicts(root, entries, selected, observation)
            if conflicting:
                raise BoardError("WORKSPACE_CONFLICT", "Selected paths changed after the recorded failure; the site is preserved",
                                 conflictingPaths=sorted(conflicting)[:32])
            authorized = {path: entries[path].get("authorized") for path in selected}
            after = _restore_paths(root, observation, authorized,
                                   {path: entries[path].get("authorizedIndex") for path in selected}, state_dir=state_dir,
                                   **_observation_inputs(manifest), capture=manifest["writeScope"])
            remaining = _blocking_paths(root, manifest, after, state_dir=state_dir)
            preserved = sorted(set(entries) - set(selected))
            if remaining:
                # A partial restore is progress, not a completed baseline: the
                # remaining out-of-scope paths stay visible for another decision.
                return _resolution_result("restore", "open", None, selected, preserved, remaining,
                                          observation["fingerprint"], after["fingerprint"])
            record = _resolution_record(root, manifest, repository, directory, after,
                                        task_id=task_id, attempt_id=attempt_id, action="restore", actor=actor,
                                        note=note, conflict_fingerprint=records[0]["observedFingerprint"], state_dir=state_dir)
            return _resolution_result("restore", "restored", record, selected, preserved, [],
                                      observation["fingerprint"], record["snapshot"]["observationSha256"])


# -- integration verification -------------------------------------------------
def _is_ancestor(root, ancestor, descendant, *, env=None):
    try:
        _git(root, "merge-base", "--is-ancestor", ancestor, descendant, env=env)
    except BoardError as error:
        if error.code == "WORKSPACE_GIT_ERROR" and error.details.get("returncode") == 1:
            return False
        raise
    return True


def _tree_changes(root, before_tree, after_tree, *, env=None):
    """Read just the changed paths and their output modes/objects in one Git call."""
    records = _git(root, "diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-abbrev",
                   before_tree, after_tree, "--", env=env).split(b"\0")
    changes = {}
    for metadata, name in zip(records[::2], records[1::2]):
        _before_mode, mode, _before_oid, oid, _status = metadata[1:].decode().split()
        changes[_relative(os.fsdecode(name))] = None if mode == "000000" else {"mode": mode, "oid": oid}
    return changes


def _validate_output_record(final_input, artifact):
    """Validate the retained output record without observing Git or the checkout."""
    if not isinstance(artifact, dict) or not isinstance(artifact.get("snapshot"), dict):
        raise BoardError("WORKSPACE_MANIFEST_CHANGED", "The sealed output snapshot is missing")
    snapshot = artifact["snapshot"]
    bindings = ("workspaceId", "taskId", "attemptId", "manifestSha256", "baseCommit", "inputCommit",
                "commit", "tree", "changedPaths", "includedUntracked", "diffSha256")
    # The oldest outer version-1 records predate the snapshot's version field.
    # Their parent rule and bytes remain the same historical form.
    version = snapshot.get("version", 1)
    if type(version) is not int or version not in (1, 2):
        raise BoardError("WORKSPACE_MANIFEST_CHANGED", "Unsupported sealed snapshot form")
    if artifact.get("kind") in (None, "host-output"):
        if (type(artifact.get("version")) is not int or artifact["version"] not in (1, 2)
                or artifact["version"] != version):
            raise BoardError("WORKSPACE_MANIFEST_CHANGED", "The output and snapshot forms disagree")
    if version == 2:
        bindings += ("commitKind",)
        if (artifact.get("commitKind") not in ("worker", "evidence")
                or artifact.get("kind") is not None and artifact["commitKind"] != "evidence"):
            raise BoardError("WORKSPACE_MANIFEST_CHANGED", "Invalid sealed commit form")
    if (_sha(_json(snapshot)) != artifact.get("snapshotSha256")
            or any(artifact.get(key) != snapshot.get(key) for key in bindings)
            or artifact.get("manifestSha256") != final_input["manifestSha256"]
            or artifact.get("workspaceId") != final_input["workspaceId"]
            or artifact.get("inputCommit") != final_input["inputCommit"]
            or artifact.get("baseCommit") != final_input["baseCommit"]):
        raise BoardError("WORKSPACE_MANIFEST_CHANGED", "The final output does not bind its input manifest")
    commit = artifact.get("commit")
    ref = artifact.get("ref")
    output_id = _sha(_json([artifact.get("taskId"), artifact.get("attemptId")]))
    if artifact.get("kind") == "resolution":
        _validate_resolution_record_schema(artifact)
        expected_ref = (f"refs/hey-my-buddy/workspaces/{final_input['workspaceId']}/resolutions/"
                        f"{output_id}-{artifact['action']}")
    elif artifact.get("kind") == "host-output":
        expected_ref = f"refs/hey-my-buddy/workspaces/{final_input['workspaceId']}/outputs/{output_id}-host"
    elif artifact.get("kind") is None:
        expected_ref = f"refs/hey-my-buddy/workspaces/{final_input['workspaceId']}/outputs/{output_id}"
    else:
        raise BoardError("WORKSPACE_MANIFEST_CHANGED", "The final output record kind is invalid")
    patch_path = artifact.get("diffPath")
    if (not isinstance(commit, str) or not isinstance(ref, str) or ref != expected_ref
            or not isinstance(patch_path, str) or not is_absolute_path(patch_path)):
        raise BoardError("WORKSPACE_MANIFEST_CHANGED", "The final output record is inconsistent")


def _verify_output_git(repository, artifact):
    """Recovery and acceptance use the same proof for each frozen snapshot form."""
    commit = artifact["commit"]
    if _line(repository, "rev-parse", commit + "^{tree}") != artifact["tree"]:
        raise BoardError("WORKSPACE_MANIFEST_CHANGED", "The sealed output tree changed")
    snapshot = artifact["snapshot"]
    if snapshot.get("version", 1) == 2 and artifact["commitKind"] == "worker":
        if commit != snapshot["headCommit"] or not _is_ancestor(repository, artifact["inputCommit"], commit):
            raise BoardError("WORKSPACE_MANIFEST_CHANGED", "The Worker commit does not cover its sealed input and tree")
    elif commit != artifact["inputCommit"]:
        parents = _line(repository, "rev-list", "--parents", "-n", "1", commit).split()
        if parents != [commit, artifact["inputCommit"]]:
            raise BoardError("WORKSPACE_MANIFEST_CHANGED", "The evidence commit has the wrong input parent")


def _artifact_binding(original_input, final_input, artifact, *, repository=None):
    """Prove both input manifests and the final output against fixed Git objects."""
    _validate_output_record(final_input, artifact)
    if repository is None:
        repository = _repository(original_input)
    else:
        repository = Path(repository)
    if (manifest_project_id(final_input) != manifest_project_id(original_input)
            or final_input["checkoutRoot"] != original_input["checkoutRoot"]):
        raise BoardError("WORKSPACE_CHANGED", "The artifact input repository or checkout identity changed")
    trees = {}
    def check_tree(commit, expected):
        if commit not in trees:
            trees[commit] = _line(repository, "rev-parse", commit + "^{tree}")
        if trees[commit] != expected:
            raise BoardError("WORKSPACE_MANIFEST_CHANGED", "A pinned input tree is inconsistent")

    for manifest in (original_input, final_input):
        snapshot = manifest["snapshot"]
        check_tree(manifest["inputCommit"], manifest["inputTree"])
        check_tree(snapshot["stagedCommit"], snapshot["stagedTree"])
    patch = _read(Path(artifact["diffPath"]))
    if patch is None or _sha(patch) != artifact["diffSha256"]:
        raise BoardError("WORKSPACE_MANIFEST_CHANGED", "The sealed output patch changed")
    _verify_output_git(repository, artifact)
    return repository, _tree_changes(repository, original_input["inputTree"], artifact["tree"])


def verify_sealed_output(original_input: dict, final_input: dict, artifact: dict) -> dict:
    """Prove one sealed output/resolution record against its fixed Git objects.

    The record's commit, tree, parent binding and patch hash are checked against
    immutable Git objects; any drift raises. The
    returned changed paths are the whole-micro-task delta the record provably carries,
    so a caller can trust exactly the paths this record names.
    """
    with _errors():
        _validate_manifest(original_input)
        if final_input is not original_input:
            _validate_manifest(final_input)
        _repository, changed = _artifact_binding(original_input, final_input, artifact)
        return {"changedPaths": sorted(changed)}


def integration_verify(artifact: dict, *, original_input: dict, final_input: dict,
                       path: str, ref: str, before_commit: str | None = None,
                       host_paths=None, note: str | None = None,
                       _confirm_adjustments: bool = False, repository=None) -> dict:
    """Compare artifact paths with their clean three-way result in the real target.

    Git writes merge objects in the source repository's common object database;
    the target supplies read-only alternate objects. Neither index nor checkout
    is used. The common baseline is with the original input, so accepting an
    already ancestral artifact cannot hide a later revert or adjustment.
    """
    with _errors():
        _validate_manifest(original_input)
        if final_input is not original_input:
            _validate_manifest(final_input)
        if not isinstance(artifact, dict):
            raise BoardError("INVALID_WORKSPACE", "The integration source artifact is missing")
        source_repository, changed = _artifact_binding(original_input, final_input, artifact, repository=repository)
        if before_commit is not None and (not isinstance(before_commit, str) or not before_commit):
            raise BoardError("INVALID_WORKSPACE", "beforeCommit must name the target commit before the integration")
        host_paths = sorted({_relative(value) for value in (host_paths or [])})
        overlap = sorted(set(host_paths) & set(changed))
        if overlap:
            raise BoardError("INVALID_WORKSPACE", "Host paths must be separate from artifact output paths", paths=overlap[:32])
        identity = _inspect(path)
        identity["projectId"] = (manifest_project_id(original_input) if identity["repositoryPath"] == str(source_repository)
                                 else read_project_id(identity["repositoryPath"]))
        root = Path(identity["checkoutRoot"])
        after = _commit(root, ref)
        after_tree = _line(root, "rev-parse", after + "^{tree}")
        environment = {"GIT_ALTERNATE_OBJECT_DIRECTORIES": json.dumps(
            str(Path(identity["repositoryPath"]) / "objects"), ensure_ascii=False)}
        source = artifact["commit"]
        before = _commit(root, before_commit) if before_commit else None
        if before is None:
            parents = _line(source_repository, "rev-list", "--parents", "-n", "1", after, env=environment).split()[1:]
            if len(parents) > 1 and any(_is_ancestor(source_repository, source, parent, env=environment)
                                        for parent in parents[1:]):
                before = parents[0]
        if before is None:
            raise BoardError("INTEGRATION_UNVERIFIED",
                             "Give beforeCommit naming the target before integration; only a tip merge containing "
                             "the artifact proves it from its parents. For real adjustments also use adjusted:true and note",
                             paths=sorted(changed)[:32])
        before_tree = _line(source_repository, "rev-parse", before + "^{tree}", env=environment)
        interval = _is_ancestor(source_repository, before, after, env=environment)
        if not interval:
            raise BoardError("INTEGRATION_UNVERIFIED", "beforeCommit must be an ancestor of the target; give the actual "
                             "commit before integration", paths=[], verification={"verified": False})
        target_changes = _tree_changes(source_repository, before_tree, after_tree, env=environment)
        missing_host = sorted(set(host_paths) - set(target_changes))
        if missing_host:
            raise BoardError("INVALID_WORKSPACE", "Host paths must be actual changes in the target commit interval", paths=missing_host[:32])
        # Find the baseline against the original task input, not a later seal.
        # A later seal may already be ancestral to 'before' after a cherry-pick
        # or an earlier integration; that does not prove its contents survived.
        try:
            baseline = _line(source_repository, "merge-base", before, original_input["inputCommit"], env=environment)
        except BoardError as error:
            if error.code != "WORKSPACE_GIT_ERROR" or error.details.get("returncode") != 1:
                raise
            raise BoardError("INTEGRATION_UNVERIFIED", "The target and original task input have no common baseline; "
                             "give beforeCommit in the project's history and the intended target ref", paths=[]) from error
        merged = _git(source_repository, "merge-tree", "--write-tree", "--merge-base=" + baseline,
                      "--no-messages", "--name-only", "-z", before, source, env=environment, allowed=(0, 1))
        tree_bytes, conflict_bytes = merged.split(b"\0", 1)
        expected_tree = tree_bytes.decode("ascii")
        conflicts = sorted({_relative(os.fsdecode(value))
                            for value in conflict_bytes.split(b"\0\0", 1)[0].split(b"\0") if value})
        expected_changes = _tree_changes(source_repository, artifact["tree"], expected_tree, env=environment)
        target_changes = _tree_changes(source_repository, expected_tree, after_tree, env=environment)
        matching, differing, missing = [], [], []
        for name in sorted(changed):
            expected = expected_changes.get(name, changed[name])
            actual = target_changes.get(name, expected)
            if actual == expected and name not in conflicts:
                matching.append(name)
            elif actual is None and expected is not None:
                missing.append(name)
            else:
                differing.append({"path": name,
                                  "expectedMode": expected["mode"] if expected else None,
                                  "expectedOid": expected["oid"] if expected else None,
                                  "targetMode": actual["mode"] if actual else None,
                                  "targetOid": actual["oid"] if actual else None})
        differences = {item["path"] for item in differing} | set(missing) | set(conflicts)
        adjustments = sorted(differences) if _confirm_adjustments else []
        if adjustments and not (isinstance(note, str) and note.strip()):
            raise BoardError("INVALID_WORKSPACE", "An adjusted integration requires an explicit note")
        unrecorded = sorted(differences - set(adjustments))
        verification = {
            "version": 2,
            "verified": not unrecorded,
            "strategy": "three-way-adjusted" if adjustments else "three-way",
            "target": {"kind": "checkout", "path": identity["checkoutRoot"],
                       "projectId": identity["projectId"], "ref": ref},
            "beforeCommit": before, "beforeTree": before_tree, "afterCommit": after, "afterTree": after_tree,
            "sourceCommit": source, "sourceTree": artifact.get("tree"),
            "mergeBaseCommit": baseline, "expectedTree": expected_tree, "conflictingPaths": conflicts,
            "matchingPaths": matching,
            "differingPaths": differing,
            "missingPaths": missing,
            "adjustments": adjustments,
            "hostPaths": host_paths,
            "unrecordedPaths": unrecorded,
            "note": note,
        }
        return verification


# -- cleanup of one registered disposable checkout ----------------------------
def _workspace_identifier(value):
    return (isinstance(value, str) and value.startswith("ws-") and len(value) == 35
            and all(character in "0123456789abcdef" for character in value[3:]))


def allocation_lock_directory(state_dir, workspace_id: str | None) -> Path | None:
    """Return an existing private record directory with its existing lock file.

    Both deletion marking and ordinary reclaim use this exact predicate. It
    never creates a new lock.
    """
    if not _workspace_identifier(workspace_id):
        return None
    parent = Path(state_dir).resolve() / "workspaces"
    directory = parent / workspace_id
    if private_dirs.linked(directory):
        return None
    lock_path = directory / ".lock"
    return directory if directory.is_dir() and lock_path.is_file() else None


@contextmanager
def integration_target_lock(state_dir, path):
    """Keep a managed target alive from integration verification to admission."""
    state = Path(state_dir).resolve()
    try:
        parts = Path(path).resolve().relative_to((state / "workspaces").resolve()).parts
    except ValueError:
        parts = ()
    if len(parts) >= 2 and _workspace_identifier(parts[0]) and parts[1] == "checkout":
        with _lock(state / "workspaces" / parts[0], create=False):
            yield
    else:
        yield


def _attached_branch_report(checkout_root, record) -> dict:
    """Identify an attached branch and the command to detach this checkout's HEAD."""
    ref = record.get("branch") if isinstance(record.get("branch"), str) else ""
    head = record.get("HEAD") if isinstance(record.get("HEAD"), str) else ""
    name = ref.removeprefix("refs/heads/")
    report = {
        "branch": name or None,
        "ref": ref or None,
        "headCommit": head or None,
    }
    if head:
        report["detachCommand"] = f"git -C {_shell_quoted(str(checkout_root))} switch --detach {_shell_quoted(head)}"
    return report


def _path_present(path: Path) -> bool:
    """True while anything still occupies this exact path, including a dangling link.

    Cleanup convergence asks whether the deletion target is gone, not whether it
    resolves: a broken symlink left at the managed path is still an occupant that a
    later proof must refuse, not an achieved removal.
    """
    path = native_path(path)
    return path.exists() or path.is_symlink() or path.is_junction()


def _inside(path, root):
    """True when an absolute path stays inside one known checkout root."""
    if not isinstance(path, str) or not path or "\0" in path:
        return False
    try:
        return Path(path).resolve().is_relative_to(Path(root).resolve())
    except (OSError, ValueError):
        return False


def _allocation_candidates(manifest, retained):
    """The current turn/input manifest plus the authoritative retained material."""
    values = [manifest]
    for candidate in retained or ():
        if isinstance(candidate, dict) and candidate not in values:
            values.append(candidate)
    return values


def resolve_allocation(state_dir, manifest: dict, retained=None) -> dict | None:
    """Resolve the physical managed-worktree allocation that owns one manifest's checkout.

    The current manifest may be a later turn/input snapshot of an earlier
    allocation: a continuation reuses the same physical checkout under a new
    logical workspace id, and a borrowed existing workspace never owns anything.
    Provenance therefore comes only from material the board already retained
    (``retained``: pinned input artifacts, canonical turn inputs and prepared
    continuation manifests), never from a cwd that merely sits under
    ``state/workspaces``. A candidate proves the allocation only when all of these
    hold together: the same project and checkout root, the allocation's own
    immutable manifest record under its own workspace directory, the exact
    ``<state>/workspaces/<allocationId>/checkout`` path and a checkout inside that
    path. The caller rechecks the Git ``hey-my-buddy:<allocationId>`` lock against the
    returned identity before any deletion.
    """
    with _errors():
        _validate_manifest(manifest)
        return _resolve_allocation(state_dir, manifest, retained)


def _resolve_allocation(state_dir, manifest, retained=None):
    """Resolve a live allocation from its immutable manifest record."""
    with _errors():
        state_dir = Path(state_dir).resolve()
        checkout_root = manifest["checkoutRoot"]
        for candidate in _allocation_candidates(manifest, retained):
            if candidate.get("kind") != "worktree":
                continue
            workspace_id = candidate["workspaceId"]
            if not _workspace_identifier(workspace_id):
                continue
            if (candidate["checkoutRoot"] != checkout_root
                    or manifest_project_id(candidate) != manifest_project_id(manifest)
                    or not _inside(candidate["path"], checkout_root)):
                continue
            directory = state_dir / "workspaces" / workspace_id
            if str(directory / "checkout") != checkout_root:
                continue
            if not directory.is_dir() or _record(directory / "manifest.json") != candidate:
                continue
            return {"workspaceId": workspace_id, "path": checkout_root, "kind": "worktree",
                    "projectId": manifest_project_id(candidate),
                    "manifestSha256": candidate["manifestSha256"],
                    "manifestWorkspaceId": manifest["workspaceId"]}
        return None


def _allocation_refs(repository, allocation_id, manifest, retained):
    """Complete retention view of every fixed ref that belongs to this checkout."""
    identifiers = list(dict.fromkeys((allocation_id, manifest["workspaceId"])))
    for candidate in _allocation_candidates(manifest, retained):
        value = candidate.get("workspaceId")
        if (candidate.get("checkoutRoot") == manifest["checkoutRoot"]
                and manifest_project_id(candidate) == manifest_project_id(manifest)
                and _workspace_identifier(value)
                and value not in identifiers):
            identifiers.append(value)
    refs = []
    for identifier in identifiers:
        refs.extend(os.fsdecode(line) for line in _git(
            repository, "for-each-ref", "--format=%(refname)", f"refs/hey-my-buddy/workspaces/{identifier}/").splitlines())
    return sorted(set(refs))


def _cleanup_registration(repository, checkout_root, manifest=None, *, check_project=True, expected_project_id=None):
    """Read the surviving registration even when removal erased the gitfile."""
    def refuse(reason):
        raise BoardError("WORKSPACE_UNSAFE", "The started cleanup's allocation cannot be proved",
                         reasons=[reason], path=str(checkout_root))

    present = _path_present(checkout_root)
    if (checkout_root.is_symlink() or checkout_root.is_junction()
            or present and not checkout_root.is_dir()):
        refuse("unsafe-path")
    if check_project and read_project_id(repository) != (expected_project_id if expected_project_id is not None
                                                          else manifest_project_id(manifest)):
        refuse("identity-changed")
    record = _worktree_record(repository, checkout_root)
    git_dir = None
    parent = repository / "worktrees"
    if parent.is_dir():
        for candidate in parent.iterdir():
            if private_dirs.linked(candidate) or not candidate.is_dir():
                continue
            backlink = _read(candidate / "gitdir")
            if backlink is not None:
                pointed = Path(os.fsdecode(backlink).strip())
                if not is_absolute_path(pointed):
                    pointed = candidate / pointed
                if pointed.resolve() == (checkout_root / ".git").resolve():
                    git_dir = candidate
                    break
    if record is None:
        if git_dir is None and (not present or not any(checkout_root.iterdir())):
            return None, None
        refuse("unregistered-checkout")
    if git_dir is None:
        refuse("identity-changed")
    pointer_path = checkout_root / ".git"
    if _path_present(pointer_path):
        if pointer_path.is_symlink() or not pointer_path.is_file():
            refuse("identity-changed")
        pointer = os.fsdecode(_read(pointer_path)).strip()
        if not pointer.startswith("gitdir: "):
            refuse("identity-changed")
        pointed = Path(pointer[len("gitdir: "):])
        if not is_absolute_path(pointed):
            pointed = checkout_root / pointed
        if pointed.resolve() != git_dir.resolve():
            refuse("identity-changed")
    return record, git_dir


def _cleanup_resume_registration(repository, checkout_root, allocation, manifest):
    """Restore an interrupted removal's own Git lock after proving its identity."""
    record, git_dir = _cleanup_registration(repository, checkout_root, manifest)
    if record is None:
        return record, git_dir
    reason = "hey-my-buddy:" + allocation["workspaceId"]
    if "locked" in record and record["locked"] != reason:
        raise BoardError("WORKSPACE_UNSAFE", "The started cleanup's allocation cannot be proved",
                         reasons=["lock-mismatch"], path=str(checkout_root))
    if "locked" not in record:
        _git(repository, "worktree", "lock", "--reason", reason, str(checkout_root))
        record["locked"] = reason
    return record, git_dir


def _require_cleanup_owner(record, checkout_root, allocation):
    """Require the original detached registration and its allocation lock."""
    if record is None:
        raise BoardError("WORKSPACE_UNSAFE", "The cleanup target has no worktree registration",
                         path=str(checkout_root))
    if record.get("locked") != "hey-my-buddy:" + allocation["workspaceId"]:
        raise BoardError("WORKSPACE_UNSAFE", "The cleanup target is locked by a different allocation",
                         path=str(checkout_root))
    if "detached" not in record:
        report = _attached_branch_report(checkout_root, record)
        raise BoardError(
            "WORKSPACE_UNSAFE",
            "The cleanup target is registered and locked but its HEAD is attached to branch "
            + str(report.get("branch"))
            + "; detach it with the recorded command and retry the cleanup",
            path=str(checkout_root), attachedBranch=report,
        )


def _remove_missing_registration(repository, checkout_root, allocation, removal, expected_project_id):
    """Remove only the original Git directory after the physical allocation vanished."""
    directory = checkout_root.parent

    def require_absent():
        if not _path_present(directory) and not _path_present(checkout_root):
            return
        raise BoardError("WORKSPACE_UNSAFE", "The missing allocation path has been occupied again",
                         path=str(checkout_root))

    require_absent()
    record, git_dir = _cleanup_registration(repository, checkout_root, expected_project_id=expected_project_id)
    if record is None:
        require_absent()
        return removal
    _require_cleanup_owner(record, checkout_root, allocation)
    # Keep the original metadata bytes available if a filesystem error leaves
    # this same directory only partly removed. A retry can then prove the same
    # identity, backlink, lock and detached HEAD again.
    original = {name: _read(git_dir / name) for name in ("gitdir", "locked", "HEAD", "commondir")}
    require_absent()
    physical = git_dir.stat()
    physical = (physical.st_dev, physical.st_ino)
    try:
        private_dirs.remove_tree(git_dir)
    except (BoardError, OSError):
        remaining = git_dir.stat() if _path_present(git_dir) and not private_dirs.linked(git_dir) else None
        if remaining is not None and (remaining.st_dev, remaining.st_ino) == physical:
            for name, content in original.items():
                if content is not None and not _path_present(git_dir / name):
                    _write_once(git_dir / name, content)
        raise
    record, git_dir = _cleanup_registration(repository, checkout_root, check_project=False)
    require_absent()
    if record is not None or git_dir is not None:
        raise BoardError("WORKSPACE_IO_ERROR", "The managed checkout or its Git registration still exists after removal",
                         path=str(checkout_root))
    return removal


def cleanup_remove_missing(state_dir, allocation: dict, *, project_id: str, repository: str) -> dict:
    """Resume an applying plan after its entire allocation directory disappeared."""
    with _errors():
        state_dir = Path(state_dir).resolve()
        workspace_id = allocation["workspaceId"]
        checkout_root = Path(allocation["path"])
        if (not _workspace_identifier(workspace_id)
                or str(state_dir / "workspaces" / workspace_id / "checkout") != str(checkout_root)
                or allocation["kind"] != "worktree" or allocation["projectId"] != project_id
                or _path_present(checkout_root.parent)):
            raise BoardError("WORKSPACE_UNSAFE", "The missing allocation no longer has its planned identity",
                             path=str(checkout_root))
        removal = {"removed": True, "path": str(checkout_root), "repositoryPath": str(repository),
                   "workspaceId": workspace_id, "manifestWorkspaceId": allocation["manifestWorkspaceId"],
                   "projectId": project_id, "alreadyRemoved": True}
        return _remove_missing_registration(Path(repository), checkout_root, allocation, removal, project_id)


def _cleanup_restore(checkout_root, repository, git_dir, manifest, sealed, *, state_dir, allowed):
    """Restore only missing retained files, then use the ordinary cleanup proof."""
    if not _path_present(checkout_root / ".git"):
        _write_once(checkout_root / ".git", os.fsencode(f"gitdir: {git_dir}\n"))
    tree = sealed["tree"] if sealed is not None else manifest["inputTree"]
    entries = _entries(repository, tree)
    missing = [path for path in entries if not _path_present(checkout_root / path)]
    if missing:
        # checkout-index without --force preserves a file that is already there.
        with _index(checkout_root, state_dir=state_dir) as environment:
            _git(checkout_root, "read-tree", tree, env=environment)
            write_error = None
            try:
                _git(checkout_root, "checkout-index", "--stdin", "-z",
                     data=b"".join(os.fsencode(path) + b"\0" for path in missing), env=environment)
            except BoardError as error:
                if error.code != "WORKSPACE_GIT_ERROR":
                    raise
                write_error = error
        return _checkout_observation(checkout_root, entries, state_dir=state_dir,
                                     **_observation_inputs(manifest, repository), paths=missing,
                                     capture=[*manifest["writeScope"], *allowed, *missing], git_error=write_error)
    return None


def cleanup_inspect(state_dir, manifest: dict, sealed: dict | None = None, retained=None,
                    allowed: list[str] | None = None, *, resume=False, repository=None) -> dict:
    """Eligibility facts for removing exactly one registered hey-my-buddy worktree.

    The deletion target is the *physical allocation* resolved from authoritative
    retained manifests, not the current turn/input snapshot: a continuation
    reuses the same checkout under a new logical workspace id, so the original
    worktree manifest, the exact allocation path and the original
    ``hey-my-buddy:<allocationId>`` Git lock are what authorize a removal. An arbitrary
    existing cwd under ``state/workspaces`` proves nothing by itself: the source
    checkout, a borrowed directory, a sibling worktree and an unknown path are all
    reported as retention reasons instead of being deleted. ``allowed`` names the
    paths a board-bound Host decision already promoted on this manifest; the
    proof never reads local adoption records on its own authority.
    """
    with _errors():
        _validate_manifest(manifest)
        return _cleanup_inspect(state_dir, manifest, sealed, retained, allowed, resume=resume, repository=repository)


def _cleanup_inspect(state_dir, manifest, sealed=None, retained=None, allowed=None, *, resume=False, repository=None):
    """Inspect removal using the input manifest validated at the read boundary."""
    with _errors():
        state_dir = Path(state_dir).resolve()
        allocation = _resolve_allocation(state_dir, manifest, retained)
        result = {
            "eligible": False, "reasons": [],
            "workspaceId": (allocation or manifest)["workspaceId"],
            "manifestWorkspaceId": manifest["workspaceId"],
            "kind": (allocation or manifest)["kind"],
            "projectId": manifest_project_id(manifest),
            "path": allocation["path"] if allocation else manifest["checkoutRoot"], "cwd": manifest["path"],
            "allocation": allocation, "worktree": False, "locked": None,
            "unsealedPaths": [], "refs": [], "sealedObservation": None,
            "attachedBranch": None,
        }
        if allocation is None:
            result["reasons"].append("not-a-managed-worktree")
            if manifest["kind"] == "worktree":
                # A worktree manifest that no longer names its own allocation is unsafe.
                if Path(manifest["checkoutRoot"]) != state_dir / "workspaces" / manifest["workspaceId"] / "checkout":
                    result["reasons"].append("unsafe-path")
            return result
        checkout_root = Path(allocation["path"])
        # An interrupted Windows removal can have left this checkout under its
        # reserved removal name; the proof below reads the canonical path only.
        # A sibling another process still holds, or both names standing together,
        # is a retention fact of the same plan, not a failure of the plan itself.
        try:
            _recover_windows_removal_sibling(checkout_root)
        except BoardError as error:
            if error.code not in ("WORKSPACE_UNSAFE", "NOT_READY"):
                raise
            result["reasons"].extend(error.details["reasons"])
            return result
        if not _inside(manifest["path"], checkout_root):
            result["reasons"].append("unsafe-path")
        # The plan's terminal binding identifies the allocation. A later Host
        # seal can describe another prepared input on that same checkout.
        proof_input = manifest
        if isinstance(sealed, dict) and isinstance(sealed.get('snapshot'), dict):
            proof_input = next((item for item in (manifest, *(retained or ()))
                                if item['workspaceId'] == sealed.get('workspaceId')
                                and item['manifestSha256'] == sealed.get('manifestSha256')
                                and item['checkoutRoot'] == manifest['checkoutRoot']
                                and manifest_project_id(item) == manifest_project_id(manifest)), None)
            if proof_input is None:
                result['reasons'].append('unsealed-handoff')
                return result
        restored = None
        if resume:
            repository = Path(repository) if repository is not None else _repository(manifest)
            try:
                record, git_dir = _cleanup_resume_registration(repository, checkout_root, allocation, manifest)
            except BoardError as error:
                if error.code != "WORKSPACE_UNSAFE":
                    raise
                result["reasons"].extend(error.details["reasons"])
                return result
            if record is None:
                result["eligible"] = not result["reasons"]
                return result
            restored = _cleanup_restore(checkout_root, repository, git_dir, proof_input, sealed,
                                        state_dir=state_dir, allowed=tuple(allowed or ()))
        try:
            actual = (_inspect(str(checkout_root), checkout=manifest) if repository is not None
                      else inspect(str(checkout_root), checkout=manifest))
        except BoardError as error:
            if error.code == "WORKSPACE_GIT_UNKNOWN":
                raise
            result["reasons"].append("checkout-missing")
            return result
        if repository is None and actual["projectId"] != manifest_project_id(manifest):
            result["reasons"].append("identity-changed")
        if repository is not None and str(repository) != actual["repositoryPath"]:
            result["reasons"].append("identity-changed")
        try:
            _cleanup_proof(Path(actual["repositoryPath"]), checkout_root, allocation, proof_input, retained, sealed,
                           result, state_dir=state_dir, allowed=tuple(allowed or ()), observation=restored,
                           resume=resume)
        except BoardError:
            # The registered owner of this exact path may complete the same removal
            # while its eligibility is still being proven. The checkout then holds no
            # Git facts to prove and nothing left to delete, so it reads exactly like
            # the deterministic missing case. A checkout that is still present keeps
            # the original failure instead of hiding it.
            if _path_present(checkout_root):
                raise
            result["reasons"].append("checkout-missing")
            return result
        result["eligible"] = not result["reasons"]
        return result


def _cleanup_proof(repository, checkout_root, allocation, manifest, retained, sealed, result, *, state_dir, allowed=(), observation=None, resume=False) -> None:
    """Fill one cleanup view with the worktree, seal and unsealed-change proof.

    ``allowed`` carries the exact paths earlier Host decisions already promoted on
    this manifest; they stay authorized for the comparison while anything newly
    outside the write scope still reports ``unsealed-changes``.
    """
    record = _worktree_record(repository, checkout_root)
    if record is None:
        # Registration itself is missing: its own reason, never a claim about
        # locks or branches that were not read.
        result["reasons"].append("unregistered-checkout")
    elif record.get("locked") != "hey-my-buddy:" + allocation["workspaceId"]:
        # A worktree someone else locked stays theirs; the mismatch keeps its
        # own reason instead of hiding behind "unregistered".
        result["reasons"].append("lock-mismatch")
    elif "detached" not in record:
        # Registered and locked by exactly this allocation, but HEAD is attached
        # to a branch. Report the branch and the safe detach; never detach,
        # delete or move any branch or reference here.
        result["reasons"].append("attached-branch")
        result["attachedBranch"] = _attached_branch_report(checkout_root, record)
    else:
        result["worktree"] = True
        result["locked"] = record.get("locked")
    result["refs"] = _allocation_refs(repository, allocation["workspaceId"], manifest, retained)
    def fixed_refs_match(include_output):
        snapshot = manifest["snapshot"]
        expected = ((snapshot["inputRef"], manifest["inputCommit"]),
                    (snapshot["stagedRef"], snapshot["stagedCommit"]))
        if include_output:
            expected += ((sealed["ref"], sealed["commit"]),)
        try:
            return all(_commit(repository, ref) == commit for ref, commit in expected)
        except BoardError as error:
            if error.code == "WORKSPACE_GIT_UNKNOWN":
                raise
            return False

    if not isinstance(sealed, dict) or not isinstance(sealed.get("snapshot"), dict):
        try:
            _verify_contents(manifest, state_dir=state_dir, require_unchanged=True, observation=observation)
        except BoardError as error:
            if error.code == "WORKSPACE_GIT_UNKNOWN":
                raise
            result["reasons"].append("unsealed-changes")
            return
        if not fixed_refs_match(False):
            result["reasons"].append("unsealed-changes")
        return
    snapshot = sealed["snapshot"]
    result["sealedObservation"] = snapshot.get("observationSha256")
    # Cleanup compares the latest seal with its own prepared input. Integration
    # separately compares the run's original input with this final output.
    if (sealed.get("manifestSha256") != manifest["manifestSha256"]
            or snapshot.get("inputCommit") != manifest["inputCommit"]):
        result["reasons"].append("unsealed-handoff")
        return
    try:
        _artifact_binding(manifest, manifest, sealed)
    except BoardError as error:
        if error.code == "WORKSPACE_GIT_UNKNOWN":
            raise
        result["reasons"].append("sealed-output-invalid")
        return
    if not fixed_refs_match(True):
        result["reasons"].append("sealed-output-invalid")
        return
    if observation is None:
        observation = _observe(checkout_root, **_observation_inputs(manifest, repository), state_dir=state_dir,
                               capture=[*manifest["writeScope"], *allowed])
    if observation["fingerprint"] == snapshot.get("observationSha256"):
        return
    unsealed = []
    try:
        sealed_entries = _entries(repository, sealed["tree"])
        # A resumed removal may already have deleted an excluded file that was
        # present unchanged at the seal. It has no content in the sealed tree to
        # restore. Only that absent path is removal progress; surviving changes
        # and newly appearing paths still need the ordinary output proof.
        removed_excluded = set()
        if resume and manifest["kind"] == "existing":
            excluded = manifest["snapshot"]["excludedEntries"]
            candidates = (excluded.keys() - observation["untracked"].keys()
                          - set(snapshot.get("excludedChangedPaths") or [])
                          - sealed_entries.keys())
            removed_excluded = {path for path in candidates if not _path_present(checkout_root / path)}
        entries_now, _changed, excluded_changes, _adopted = _output_entries(checkout_root, manifest, observation,
                                                                           allowed_paths=(*allowed, *removed_excluded),
                                                                           allowed_excluded=tuple(snapshot.get("excludedChangedPaths") or ()))
        unsealed = sorted(path for path in entries_now.keys() | sealed_entries.keys()
                          if entries_now.get(path) != sealed_entries.get(path))
        remaining_excluded = set(excluded_changes) - removed_excluded
        if remaining_excluded != set(snapshot.get("excludedChangedPaths") or []):
            unsealed = sorted(set(unsealed) | remaining_excluded | set(snapshot.get("excludedChangedPaths") or []))
    except BoardError as error:
        if error.code == "WORKSPACE_UNSUPPORTED":
            result["reasons"].append("unsealed-changes")
            return
        if error.code != "WORKSPACE_SCOPE_VIOLATION":
            raise
        unsealed = [path for path in (error.details.get("paths") or []) if path not in set(allowed)]
    if unsealed:
        result["reasons"].append("unsealed-changes")
        result["unsealedPaths"] = unsealed
    return


def deletion_inspect(state_dir, manifest: dict, *, repository=None) -> dict:
    """Prove physical ownership for a macro deletion, including interrupted removal."""
    with _errors():
        _validate_manifest(manifest)
        allocation = _resolve_allocation(state_dir, manifest)
        if allocation is None or allocation["workspaceId"] != manifest["workspaceId"]:
            return {"reasons": ["owner-unproven"], "resume": False}
        checkout = Path(allocation["path"])
        repository = Path(repository) if repository is not None else _repository(manifest)
        try:
            # An interrupted Windows removal can have left this checkout under
            # its reserved removal name; the proofs below read the canonical
            # path, and an occupied or doubled sibling is a reported blocker.
            _recover_windows_removal_sibling(checkout)
            record, _git_dir = _cleanup_registration(repository, checkout, manifest)
        except BoardError as error:
            if error.code == "WORKSPACE_UNSAFE":
                return {"reasons": error.details["reasons"], "resume": True}
            if error.code == "NOT_READY" and error.details.get("reasons") == ["checkout-in-use"]:
                return {"reasons": ["checkout-in-use"], "resume": True}
            raise
        if record is None:
            return {"reasons": [], "resume": True, "eligible": True,
                    "allocation": allocation, "worktree": False}
        if record.get("locked") != "hey-my-buddy:" + allocation["workspaceId"]:
            return {"reasons": ["lock-mismatch"], "resume": True}
        if "detached" not in record:
            return {"reasons": ["attached-branch"], "resume": True,
                    "attachedBranch": _attached_branch_report(checkout, record)}
        return {"reasons": [], "resume": True, "eligible": True,
                "allocation": allocation, "worktree": True}


def deletion_remove_checkout(repository: Path, checkout_root: Path, *, workspace_id: str,
                             project_id: str, input_commit: str, removal_sibling: Path | None = None) -> list[str]:
    """Remove a SQL-owned checkout using its live Git registration and lock.

    Macro deletion can resume after its manifest file has gone. The caller
    proves the exact private directory from owner rows and holds its lock when
    present; this helper reads only Git registration and process evidence.
    """
    repository = Path(repository)
    checkout_root = Path(checkout_root)
    identity = {"version": 4, "projectId": project_id}
    try:
        # An interrupted Windows removal can have left this checkout under its
        # reserved removal name; the removal below addresses the canonical
        # path, and an occupied or doubled sibling is a returned blocker.
        recover_owned_removal(checkout_root, removal_sibling or _windows_removal_sibling(checkout_root))
        record, _git_dir = _cleanup_registration(repository, checkout_root, identity)
    except BoardError as error:
        if error.code == 'NOT_READY' and error.details.get('reasons') == ['checkout-in-use']:
            return ['checkout-in-use']
        if error.code != 'WORKSPACE_UNSAFE':
            raise
        retained = _project_refs(repository, workspace_id)[1].get(
            f'refs/hey-my-buddy/workspaces/{workspace_id}/retained/input')
        if (error.details['reasons'] != ['identity-changed'] or not _path_present(checkout_root)
                or retained != (input_commit, 'commit', '')
                or not _reconnect_checkout(repository, {'workspaceId': workspace_id,
                                                        'checkoutRoot': str(checkout_root)})):
            return error.details['reasons']
        record, _git_dir = _cleanup_registration(repository, checkout_root, identity)
    if record is None:
        if _path_present(checkout_root):
            checkout_root.rmdir()
        return []
    if record.get('locked') != 'hey-my-buddy:' + workspace_id:
        return ['lock-mismatch']
    if 'detached' not in record:
        return ['attached-branch']
    _remove_worktree(repository, checkout_root, identity,
                     {'removed': True, 'path': str(checkout_root), 'repositoryPath': str(repository),
                      'workspaceId': workspace_id, 'manifestWorkspaceId': workspace_id,
                      'projectId': project_id, 'alreadyRemoved': not _path_present(checkout_root)}, sibling=removal_sibling)
    return []


def cleanup_remove(state_dir, manifest: dict, *, retained=None, resume=False, proof=None,
                   repository=None, check_project=True) -> dict:
    """Delete exactly the registered worktree of one manifest's physical allocation.

    The caller has rechecked acceptance, integration, shutdown, dependency and
    checkout working-directory evidence before its deletion fence. A live
    allocation is removed only after its path and locked worktree are proved;
    No parent directory, source checkout, outputs directory or Git reference is touched.
    A borrowed existing checkout, a sibling worktree and a registry entry that
    belongs to someone else are never this cleanup's business. No repository-wide
    ``worktree prune`` runs here.

    Removing an already removed allocation is the same achieved outcome, not a
    failure: the accepted plan and the allocation record are the authorization, and
    the daemon's own sweep or a retry may complete the same deletion first. Only
    this exact allocation's path counts as gone; a Git failure with anything still
    occupying the path or its original Git registration stays fatal.
    """
    with _errors():
        state_dir = Path(state_dir).resolve()
        if proof is None:
            _validate_manifest(manifest)
            allocation = _resolve_allocation(state_dir, manifest, retained)
            if allocation is None or not _inside(manifest["path"], allocation["path"]):
                raise BoardError("WORKSPACE_UNSAFE", "Cleanup only removes a registered disposable hey-my-buddy checkout",
                                 path=manifest["checkoutRoot"])
        else:
            allocation = proof["allocation"]
        checkout_root = Path(allocation["path"])
        _recover_windows_removal_sibling(checkout_root)
        removal = {"removed": True, "path": str(checkout_root),
                   "repositoryPath": str(Path(repository) if repository is not None else _repository(manifest)),
                   "workspaceId": allocation["workspaceId"], "manifestWorkspaceId": manifest["workspaceId"],
                   "projectId": manifest_project_id(manifest), "alreadyRemoved": True}
        present = _path_present(checkout_root)
        if proof is not None and present:
            if not proof["worktree"]:
                checkout_root.rmdir()
                removal["alreadyRemoved"] = False
                return removal
            return _remove_worktree(Path(removal["repositoryPath"]), checkout_root,
                                    manifest, removal)
        if resume or not present:
            repository = Path(repository) if repository is not None else _repository(manifest)
            if resume:
                record, git_dir = _cleanup_resume_registration(repository, checkout_root, allocation, manifest)
            else:
                record, git_dir = _cleanup_registration(repository, checkout_root, manifest, check_project=check_project)
            if record is None:
                # rmdir is the deletion boundary: a concurrent addition makes
                # it fail, so no unregistered content can be removed here.
                if present:
                    checkout_root.rmdir()
                    removal["alreadyRemoved"] = False
                return removal
        else:
            actual = inspect(str(checkout_root))
            if actual["checkoutRoot"] != manifest["checkoutRoot"]:
                raise BoardError("WORKSPACE_CHANGED", "The cleanup target identity changed", field="checkoutRoot")
            if manifest_project_id(manifest) != actual["projectId"]:
                raise BoardError("WORKSPACE_CHANGED", "The cleanup target project changed", field="projectId")
            repository = Path(actual["repositoryPath"])
            record = _worktree_record(repository, checkout_root)
        _require_cleanup_owner(record, checkout_root, allocation)
        removal["repositoryPath"] = str(repository)
        return _remove_worktree(repository, checkout_root, manifest, removal)


def _windows_removal_sibling(checkout_root: Path) -> Path | None:
    """The reserved rename target of a managed checkout's Windows removal.

    NTFS refuses the whole-tree rename while any process still holds the
    checkout or a descendant, so renaming first makes an occupied checkout
    fail before a single file is deleted. Only a managed allocation checkout
    carries the reserved sibling; any other path keeps the direct removal.
    """
    if not _WINDOWS or checkout_root.name != "checkout" or not _workspace_identifier(checkout_root.parent.name):
        return None
    from .checkout_processes import removal_sibling
    return removal_sibling(checkout_root)


def _recover_windows_removal_sibling(checkout_root: Path) -> bool:
    return recover_owned_removal(checkout_root, _windows_removal_sibling(checkout_root))


def recover_owned_removal(checkout_root: Path, sibling: Path | None) -> bool:
    """Return an interrupted Windows removal to the single canonical path.

    A crash between the reserved rename and the finished deletion leaves the
    checkout under its removal sibling, while every proof, fence and recovery
    names the canonical path. Each boundary restores the sibling first, so one
    path stands at a time; both names standing together, or a linked sibling,
    is an unsafe state nothing may resolve by deleting either side.
    """
    if sibling is None or not _path_present(sibling):
        return False
    if private_dirs.linked(sibling) or not native_path(sibling).is_dir() or _path_present(checkout_root):
        raise BoardError("WORKSPACE_UNSAFE", "The reserved checkout removal name is occupied",
                         reasons=["unsafe-path"], path=str(sibling))
    try:
        native_path(sibling).rename(native_path(checkout_root))
    except PermissionError as error:
        raise BoardError("NOT_READY", "The checkout is in use by another process",
                         reasons=["checkout-in-use"], path=str(checkout_root)) from error
    private_files.sync_directory(checkout_root.parent)
    return True


def remove_owned_directory(checkout_root: Path, sibling: Path | None) -> bool:
    """Remove a proven allocation, recovering its reserved Windows rename."""
    recover_owned_removal(checkout_root, sibling)
    present = _path_present(checkout_root)
    target = checkout_root
    if sibling is not None:
        if present:
            try:
                native_path(checkout_root).rename(native_path(sibling))
            except PermissionError as error:
                # Windows refused the whole-tree rename: a process still holds
                # the checkout, and nothing in it has been deleted.
                raise BoardError("NOT_READY", "The checkout is in use by another process",
                                 reasons=["checkout-in-use"], path=str(checkout_root)) from error
            private_files.sync_directory(checkout_root.parent)
        # The whole-tree rename proves no process holds the checkout and keeps
        # its original path free during deletion; deletion always finishes at
        # the reserved sibling.
        target = sibling
    try:
        if _path_present(target):
            private_dirs.remove_tree(target)
    except BaseException:
        # A failure inside this process leaves the tree at the canonical path,
        # exactly like the state before the removal started; the raised error
        # itself stays the reported one, and a restore that cannot run is left
        # to the next boundary's recovery.
        if sibling is not None and not _path_present(checkout_root) and _path_present(sibling):
            try:
                native_path(sibling).rename(native_path(checkout_root))
                private_files.sync_directory(checkout_root.parent)
            except OSError:
                pass
        raise
    if _path_present(checkout_root) or (sibling is not None and _path_present(sibling)):
        raise BoardError("WORKSPACE_IO_ERROR", "The managed checkout still exists after removal", path=str(checkout_root))
    return present


def _remove_worktree(repository, checkout_root, manifest, removal, *, sibling=None):
    """Keep the original locked registration until physical deletion completes.

    Git can remove its registration even when Windows refuses a checkout file.
    The private-tree boundary leaves that registration intact on a partial
    deletion, so the existing applying journal can prove and resume it. A
    Windows removal converges on one path: an interrupted earlier attempt is
    recovered to the canonical checkout before anything is deleted, and an
    in-process deletion failure puts the tree back at that same path before
    the error leaves this function.
    """
    removal["alreadyRemoved"] = not remove_owned_directory(
        checkout_root, sibling or _windows_removal_sibling(checkout_root))
    try:
        # The second force removes our already-proven locked registration;
        # there is no unlocked registration between the two deletion phases.
        _git(repository, "worktree", "remove", "--force", "--force", str(checkout_root))
    except BoardError as error:
        try:
            record, _git_dir = _cleanup_registration(repository, checkout_root, manifest, check_project=False)
        except BoardError as registration_error:
            error.details["registrationError"] = registration_error.payload()
            raise error from registration_error
        if _path_present(checkout_root) or (sibling is not None and _path_present(sibling)) or record is not None:
            raise
        return removal
    record, _git_dir = _cleanup_registration(repository, checkout_root, manifest, check_project=False)
    if _path_present(checkout_root) or (sibling is not None and _path_present(sibling)) or record is not None:
        raise BoardError("WORKSPACE_IO_ERROR", "The managed checkout or its Git registration still exists after removal",
                         path=str(checkout_root))
    return removal
