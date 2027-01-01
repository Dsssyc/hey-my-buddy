"""Shared platform-aware environment allowlist and merge helpers.

This root module depends only on the standard library so bootstrap launchers,
harness discovery and ACP runners can share one Windows base key set and one
case-normalization rule without importing blackboard, buddy or C-Two code.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import os

#: Windows system environment keys shared by long-lived services and native
#: harness children. Kept in canonical uppercase to match Windows ``os.environ``.
WINDOWS_BASIC_ENVIRONMENT_KEYS: tuple[str, ...] = (
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
)


def _is_windows(windows: bool | None) -> bool:
    return os.name == "nt" if windows is None else windows


def env_get(environment: Mapping[str, str], name: str, default: str | None = None, *,
            windows: bool | None = None) -> str | None:
    """Read one environment value, matching case-insensitively on Windows."""
    if not _is_windows(windows):
        return environment.get(name, default)
    if name in environment:
        return environment[name]
    upper = name.upper()
    if upper in environment:
        return environment[upper]
    for key in environment:
        if isinstance(key, str) and key.upper() == upper:
            return environment[key]
    return default


def allowlisted_environment(source: Mapping[str, str], allowed: Iterable[str], *,
                            windows: bool | None = None) -> dict[str, str]:
    """Copy only allowlisted keys without enumerating disallowed values.

    On POSIX, key names stay case-sensitive. On Windows, matching is
    case-insensitive and output keys are canonicalized to uppercase so a
    case-insensitive mapping such as ``os.environ`` never yields duplicate
    proxy spellings and mixed-case plain dicts never drop system keys.
    """
    if not _is_windows(windows):
        return {key: source[key] for key in allowed if key in source}
    allowed_upper = {key.upper() for key in allowed if isinstance(key, str)}
    result: dict[str, str] = {}
    for raw_key in source:
        if isinstance(raw_key, str):
            canonical = raw_key.upper()
            if canonical in allowed_upper:
                result[canonical] = source[raw_key]
    return result


def merge_environment(target: dict[str, str], updates: Mapping[str, str], *,
                      windows: bool | None = None) -> dict[str, str]:
    """Apply explicit environment overrides without creating Windows case duplicates."""
    is_windows = _is_windows(windows)
    for key, value in updates.items():
        if not isinstance(key, str):
            continue
        if is_windows:
            canonical = key.upper()
            for existing in [name for name in target
                             if isinstance(name, str) and name.upper() == canonical and name != canonical]:
                del target[existing]
            target[canonical] = str(value)
        else:
            target[key] = str(value)
    return target
