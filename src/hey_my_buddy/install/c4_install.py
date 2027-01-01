"""Install the independently released, pinned c4 executable."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import platform
import sys
import tempfile
from urllib.parse import urljoin
from urllib.request import urlopen

from ..errors import BoardError
from ..home import data_root
from ..private_dirs import ensure_private_dir, linked
from ..private_files import sync_directory
from ..protocol.c4_relay import _MANIFEST, cached_c4_status, resolve_c4_binary


def platform_key() -> str:
    system = {"darwin": "darwin", "linux": "linux", "win32": "win32"}.get(sys.platform, sys.platform)
    machine = platform.machine().lower()
    arch = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "x64", "amd64": "x64"}.get(machine, machine)
    return f"{system}-{arch}"


def status(*, refresh=False) -> dict:
    return {"platform": platform_key(), **cached_c4_status(refresh=refresh)}


def install(params: dict) -> dict:
    if params.get("action", "install") == "status":
        return status()
    directory = ensure_private_dir(data_root() / "bin")
    target = directory / ("c4.exe" if os.name == "nt" else "c4")
    if linked(target):
        raise BoardError("PRIVATE_PATH_UNSAFE", "The c4 installation target must be an ordinary file")
    from_file = params.get("fromFile")
    current = cached_c4_status(str(target))
    if (from_file is None and current["available"] and current["version"] == _MANIFEST["version"]
            and not params.get("force", False)):
        return {**status(refresh=True), "installed": False, "source": "private"}
    key = platform_key()
    if from_file is None and key not in _MANIFEST["platforms"]:
        raise BoardError("C4_PLATFORM_UNSUPPORTED", f"No pinned c4 binary for {key}")
    item = _MANIFEST["platforms"].get(key)
    # The suffix is required for executing the temporary binary on Windows.
    descriptor, name = tempfile.mkstemp(prefix=".c4-", suffix=".exe" if os.name == "nt" else ".tmp", dir=directory)
    temporary = Path(name)
    try:
        digest = hashlib.sha256()
        size = 0
        try:
            if from_file is not None:
                source = open(from_file, "rb")
            else:
                base = params.get("baseUrl") or os.environ.get("HMB_C4_BASE_URL") or _MANIFEST["baseUrl"]
                source = urlopen(urljoin(base.rstrip("/") + "/", item["filename"]), timeout=60)
            with source, os.fdopen(descriptor, "wb") as destination:
                descriptor = None
                while chunk := source.read(1024 * 1024):
                    size += len(chunk)
                    if from_file is None and size > item["bytes"]:
                        raise BoardError("C4_INTEGRITY_FAILED", "Downloaded c4 exceeds the pinned size")
                    digest.update(chunk)
                    destination.write(chunk)
                destination.flush()
                os.fsync(destination.fileno())
                if os.name != "nt":
                    os.fchmod(destination.fileno(), 0o755)
        except OSError as error:
            raise BoardError("C4_INSTALL_FAILED", f"Could not read or write the c4 executable: {error}") from error
        if from_file is None and (size != item["bytes"] or digest.hexdigest() != item["sha256"]):
            raise BoardError("C4_INTEGRITY_FAILED", "Downloaded c4 does not match the pinned size and digest")
        resolve_c4_binary(str(temporary))
        try:
            os.replace(temporary, target)
        except OSError as error:
            message = "Could not replace c4; stop the service or bridge first" if os.name == "nt" else "Could not replace c4"
            raise BoardError("C4_INSTALL_FAILED", message) from error
        sync_directory(directory)
        return {**status(refresh=True), "installed": True, "source": "from-file" if from_file else "manifest",
                "verifiedByManifest": from_file is None}
    finally:
        if descriptor is not None:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)
