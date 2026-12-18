"""Git tree checks shared by the endpoints of a portable workspace."""
from collections import defaultdict
import os
import re

from . import workspace
from .errors import BoardError
from .paths import windows_platform


_WINDOWS_RESERVED = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?\Z", re.IGNORECASE)
_WINDOWS_ILLEGAL = re.compile(r'[<>:"\\|?*\x00-\x1f]')


def preflight_tree(repository, commit, platform, arch):
    windows = windows_platform(platform)
    if not (windows or platform.lower() in ("darwin", "macos")):
        return
    prefixes = defaultdict(lambda: defaultdict(set))
    offending = set()
    for record in workspace._git(repository, "ls-tree", "-r", "-z", commit).split(b"\0"):
        if not record:
            continue
        metadata, raw_path = record.split(b"\t", 1)
        path = os.fsdecode(raw_path)
        parts = path.split("/")
        if windows and (metadata.startswith(b"120000 ") or any(
                _WINDOWS_RESERVED.fullmatch(part) or _WINDOWS_ILLEGAL.search(part)
                or part.endswith((".", " ")) for part in parts)):
            offending.add(path)
        for index in range(1, len(parts) + 1):
            prefix = "/".join(parts[:index])
            prefixes[prefix.casefold()][prefix].add(path)
    for variants in prefixes.values():
        if len(variants) > 1:
            for paths in variants.values():
                offending.update(paths)
    if offending:
        raise BoardError("WORKSPACE_TREE_UNREPRESENTABLE", "Git tree cannot be checked out on the execution node",
                         platform=platform, arch=arch, **workspace._bounded_path_fields(
                             {"paths": sorted(offending)}, ("paths",)))
