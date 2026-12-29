"""Paths and guarded filesystem operations for harness-owned private state."""
from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
import secrets

from .paths import is_absolute_path, native_path, windows_path
from .protocol.harness_names import ADAPTER_NAMES as ADAPTERS
from .errors import BoardError

_ATTEMPT_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z')
_REPARSE_POINT = 0x400
_CREDENTIAL_FILES = frozenset({
    'agent-credential.json', 'execution-start.json',
    'inquiry.json', 'finish-bridge.json', 'snapshot-mcp.json',
    'zcode-control.json', 'builtin-provider.json', 'personal-provider.json',
    'auth.json', 'patch.json', 'settings.json', 'inquiry.sock',
})
_PUBLICATION_TEMPORARY = re.compile(r'\.(.+)\.[0-9a-f]{32}\.tmp')


def linked(path: Path) -> bool:
    """Inspect the directory entry itself, including Windows reparse points."""
    path = Path(path)
    try:
        metadata = native_path(path).lstat()
    except FileNotFoundError:
        return False
    return _linked(metadata)


def _linked(metadata: os.stat_result) -> bool:
    return (stat.S_ISLNK(metadata.st_mode)
            or bool(getattr(metadata, 'st_file_attributes', 0) & _REPARSE_POINT))


def _absolute(path: Path) -> Path:
    path = Path(path).absolute()
    if os.name == 'nt':
        path = Path(windows_path(path, extended=False))
    if not is_absolute_path(path):
        raise BoardError('PRIVATE_PATH_UNSAFE', 'Private path must be absolute')
    if '..' in path.parts:
        raise BoardError('PRIVATE_PATH_UNSAFE', 'Private path contains a parent traversal', path=str(path))
    return path


def directory_chain(path: Path) -> bool:
    """Check every component without stepping through a link or reparse point."""
    path = _absolute(path)
    for component in (*reversed(path.parents), path):
        try:
            metadata = native_path(component).lstat()
        except FileNotFoundError:
            return False
        if _linked(metadata) or not stat.S_ISDIR(metadata.st_mode):
            raise BoardError("PRIVATE_PATH_UNSAFE", "Directory chain is unsafe", path=str(component))
    return True


def open_regular_fd(path: Path, flags: int, mode: int = 0o600) -> int:
    """Open an ordinary leaf without following a link or reparse point."""
    path = _absolute(path)
    if flags & os.O_TRUNC and not flags & os.O_EXCL:
        raise BoardError('PRIVATE_PATH_UNSAFE', 'Unsafe ordinary-file open', path=str(path))
    if os.name == 'nt':
        from .windows_files import open_regular_fd as windows_open
        return windows_open(path, flags, mode)
    fd = None
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise BoardError('PRIVATE_PATH_UNSAFE', 'Path is not an ordinary file', path=str(path))
        return fd
    except BaseException as error:
        if fd is not None:
            os.close(fd)
        if isinstance(error, OSError) and error.errno in (errno.ELOOP, errno.EISDIR):
            raise BoardError('PRIVATE_PATH_UNSAFE', 'Path is not an ordinary file', path=str(path)) from error
        raise


def open_lock_fd(path: Path, *, blocking: bool = True, create: bool = True) -> int:
    """Open and lock an ordinary leaf; closing the descriptor releases the lock."""
    from . import locking
    fd = open_regular_fd(path, os.O_RDWR | (os.O_CREAT if create else 0))
    try:
        locking.lock(fd, blocking=blocking)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _adapter(adapter: str) -> str:
    if adapter not in ADAPTERS:
        raise BoardError('INVALID_ARGUMENT', 'Unknown adapter for private state', adapter=adapter)
    return adapter


def micro_task_root(state: Path, adapter: str, task_id: str) -> Path:
    if not isinstance(task_id, str) or not task_id or '\0' in task_id:
        raise BoardError('INVALID_ARGUMENT', 'Private micro task requires a task identity')
    return _absolute(state) / 'harnesses' / _adapter(adapter) / 'micro-tasks' / hashlib.sha256(task_id.encode()).hexdigest()


def native_root(state: Path, adapter: str, task_id: str) -> Path:
    return micro_task_root(state, adapter, task_id) / 'native'


def attempt_root(state: Path, adapter: str, task_id: str, attempt_id: str) -> Path:
    if not isinstance(attempt_id, str) or _ATTEMPT_ID.fullmatch(attempt_id) is None or attempt_id in ('.', '..'):
        raise BoardError('INVALID_ARGUMENT', 'Private attempt requires a safe attempt identity')
    return micro_task_root(state, adapter, task_id) / 'attempts' / attempt_id


def session_group_root(state: Path, group_id: str) -> Path:
    """The session directory of the console's authoritative task group."""
    independent = group_id.startswith('run:')
    identity = group_id[4:] if independent else group_id
    if _ATTEMPT_ID.fullmatch(identity) is None or identity in ('.', '..'):
        raise BoardError('INVALID_ARGUMENT', 'Session records require a safe group identity')
    return _absolute(state) / 'sessions' / ('micro-tasks' if independent else 'macro-tasks') / identity


def session_record_path(state: Path, group_id: str, attempt_id: str) -> Path:
    """One execution's display record, shared by the service and its reader."""
    if not isinstance(attempt_id, str) or _ATTEMPT_ID.fullmatch(attempt_id) is None or attempt_id in ('.', '..'):
        raise BoardError('INVALID_ARGUMENT', 'Session records require a safe attempt identity')
    return session_group_root(state, group_id) / (attempt_id + '.jsonl')


def context_root(context, adapter: str | None = None) -> Path:
    """Resolve an execution's private root from its explicit service state root."""
    state = context.environment['HMB_STATE_DIR']
    selected = adapter or context.spec.get('adapter')
    return attempt_root(Path(state), selected, context.task_id, context.attempt_id)


def directory_mode() -> int:
    """Inherit Windows ACLs; restrict newly created POSIX directories."""
    return 0o777 if os.name == 'nt' else 0o700


def ensure_private_dir(path: Path) -> Path:
    path = _absolute(path)
    missing = []
    current = path
    while not native_path(current).exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        try:
            native_path(directory).mkdir(mode=directory_mode())
        except FileExistsError:
            pass
    if not native_path(path).is_dir():
        raise BoardError('PRIVATE_PATH_UNSAFE', 'Private path is not a directory', path=str(path))
    return path


def make_temporary_dir(*, prefix: str, directory: Path) -> Path:
    """Keep Windows temporary directories inheriting their parent's ACL too."""
    if os.name != 'nt':
        return Path(tempfile.mkdtemp(prefix=prefix, dir=directory))
    path = _absolute(directory) / (prefix + secrets.token_urlsafe(6))
    native_path(path).mkdir()
    return path


def _open_tree_directory(name: Path | str, parent_fd: int | None) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        return os.open(name, flags, dir_fd=parent_fd)
    except PermissionError:
        mode = os.lstat(name, dir_fd=parent_fd).st_mode
        if not stat.S_ISDIR(mode) or mode & 0o700 == 0o700:
            raise
        if hasattr(os, 'O_PATH'):
            # Linux can pin an inaccessible directory without opening it for read.
            # Python 3.12 can chmod that handle through procfs.
            handle = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            try:
                mode = os.fstat(handle).st_mode
                os.chmod(f'/proc/self/fd/{handle}', stat.S_IMODE(mode) | 0o700)
            finally:
                os.close(handle)
        else:
            os.chmod(name, stat.S_IMODE(mode) | 0o700, dir_fd=parent_fd, follow_symlinks=False)
        return os.open(name, flags, dir_fd=parent_fd)


def _prune_posix_tree(directory: Path, keep: frozenset[Path], parent_fd: int | None = None) -> bool:
    name = directory if parent_fd is None else directory.name
    fd = _open_tree_directory(name, parent_fd)
    try:
        def in_directory(operation, *args, **kwargs):
            try:
                return operation(*args, **kwargs)
            except PermissionError:
                mode = os.fstat(fd).st_mode
                if mode & 0o700 == 0o700:
                    raise
                os.fchmod(fd, stat.S_IMODE(mode) | 0o700)
                return operation(*args, **kwargs)

        def child_names():
            with os.scandir(fd) as entries:
                return [entry.name for entry in entries]

        retained = False
        for name in in_directory(child_names):
            child = directory / name
            mode = in_directory(os.lstat, name, dir_fd=fd).st_mode
            if not stat.S_ISLNK(mode) and child in keep:
                retained = True
            elif stat.S_ISDIR(mode):
                if _prune_posix_tree(child, keep, fd):
                    in_directory(os.rmdir, name, dir_fd=fd)
                else:
                    retained = True
            else:
                in_directory(os.unlink, name, dir_fd=fd)
        return not retained
    finally:
        os.close(fd)


def remove_tree(path: Path, *, keep: frozenset[Path] = frozenset()) -> bool:
    """Remove one real tree, retaining exact files or subtrees and their parents."""
    path = _absolute(path)
    keep = frozenset(_absolute(item) for item in keep)
    try:
        metadata = native_path(path).lstat()
    except FileNotFoundError:
        return False
    if _linked(metadata):
        raise BoardError('PRIVATE_PATH_UNSAFE', 'Refusing to remove a linked private root', path=str(path))
    if not stat.S_ISDIR(metadata.st_mode):
        raise BoardError('PRIVATE_PATH_UNSAFE', 'Private removal target is not a directory', path=str(path))
    if os.name != 'nt':
        if not _prune_posix_tree(path, keep):
            return False
        path.rmdir()
        return True

    from .windows_files import remove_directory, unlink_regular_file

    def descend(directory: Path) -> bool:
        with os.scandir(native_path(directory)) as entries:
            children = [directory / entry.name for entry in entries]
        retained = False
        for child in children:
            if linked(child):
                if native_path(child).is_junction():
                    native_path(child).rmdir()
                else:
                    native_path(child).unlink()
            elif child in keep:
                retained = True
            elif native_path(child).is_dir():
                retained = not descend(child) or retained
            else:
                unlink_regular_file(child)
        if not retained:
            remove_directory(directory)
        return not retained

    return descend(path)


def cleanup_attempt_credentials(state: Path, adapter: str, task_id: str, attempt_id: str) -> dict:
    """Remove credentials after the caller has independently proved native stop."""
    root = attempt_root(state, adapter, task_id, attempt_id)
    if linked(root):
        raise BoardError('PRIVATE_PATH_UNSAFE', 'Private attempt root is linked', path=str(root))
    if not native_path(root).exists():
        return {'count': 0, 'paths': []}
    if not native_path(root).is_dir():
        raise BoardError('PRIVATE_PATH_UNSAFE', 'Private attempt root is not a directory', path=str(root))
    removed = []
    def inspect(directory: Path) -> None:
        with os.scandir(native_path(directory)) as entries:
            children = [directory / entry.name for entry in entries]
        for child in children:
            temporary = _PUBLICATION_TEMPORARY.fullmatch(child.name)
            credential = child.name in _CREDENTIAL_FILES or (
                temporary is not None and temporary[1] in _CREDENTIAL_FILES
            )
            if linked(child):
                if credential:
                    if native_path(child).is_junction():
                        native_path(child).rmdir()
                    else:
                        native_path(child).unlink()
                    removed.append(str(child))
            elif native_path(child).is_dir():
                if credential:
                    raise BoardError('PRIVATE_PATH_UNSAFE', 'Credential path is a directory', path=str(child))
                inspect(child)
            elif credential:
                native_path(child).unlink()
                removed.append(str(child))

    inspect(root)
    return {'count': len(removed), 'paths': removed[:20]}


def validate_private_fd(fd: int) -> None:
    """Validate an already opened file without reopening its path."""
    if os.name == 'nt':
        import msvcrt
        from .windows_files import WindowsFileAPI
        api = WindowsFileAPI()
        handle = msvcrt.get_osfhandle(fd)
        attributes, _ = api.info(handle)
        if attributes & 0x10 or api.file_type(handle) != 1:
            raise BoardError('PRIVATE_PATH_UNSAFE', 'Private descriptor is not an ordinary file')
    else:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise BoardError('PRIVATE_PATH_UNSAFE', 'File must be owner-private')


def snapshot_root(state: Path, namespace: str, owner: str | None = None,
                  round: int | None = None) -> Path:
    """Resolve a private snapshot namespace, owner, or routing round."""
    if namespace not in {"routing", "maintenance", "profile"}:
        raise BoardError("INVALID_ARGUMENT", "Unknown private snapshot namespace")
    root = _absolute(state) / ("profiles" if namespace == "profile" else namespace)
    if owner is not None:
        if not isinstance(owner, str) or not owner or "\0" in owner:
            raise BoardError("INVALID_ARGUMENT", "Invalid private snapshot owner")
        root /= hashlib.sha256(owner.encode()).hexdigest()
    if round is not None:
        if namespace != "routing" or owner is None or type(round) is not int or round < 1:
            raise BoardError("INVALID_ARGUMENT", "Invalid private snapshot round")
        root /= str(round)
    return root
