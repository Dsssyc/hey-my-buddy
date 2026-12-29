"""Identity frozen in a service-written Worker turn input."""
import json
import re
from pathlib import PurePosixPath, PureWindowsPath

from ..errors import BoardError
from .checkout import uses_remote_managed_directory


NONE_TURN_INPUT_VERSION = 5
MANAGED_TURN_INPUT_VERSION = 6


def is_fixed_result_turn(version: int) -> bool:
    return version in (NONE_TURN_INPUT_VERSION, MANAGED_TURN_INPUT_VERSION)


def managed_execution_workspace(value: object) -> dict:
    """Read the path-free execution context of a version 6 turn."""
    required = {"kind", "workspaceId", "access", "integrator"}
    if not isinstance(value, dict) or set(value) not in (required, required | {"accessNote"}):
        raise BoardError("TURN_INVALID", "The managed turn has invalid execution workspace fields")
    if (not uses_remote_managed_directory(value["kind"])
            or not isinstance(value["workspaceId"], str)
            or not re.fullmatch(r"ws-[0-9a-f]{32}", value["workspaceId"])):
        raise BoardError("TURN_INVALID", "The managed turn has invalid execution workspace identity")
    _validate_authorization(value)
    return value


def none_execution_workspace(value: object) -> dict:
    """Read the explicit execution context of a version 5 none turn."""
    required = {"kind", "path", "projectId", "projectKind", "access", "integrator"}
    if not isinstance(value, dict) or set(value) not in (required, required | {"accessNote"}):
        raise BoardError("TURN_INVALID", "The none turn has invalid execution workspace fields")
    if (value["kind"] != "none" or not isinstance(value["path"], str)
            or "\0" in value["path"] or not (PurePosixPath(value["path"]).is_absolute()
                                             or PureWindowsPath(value["path"]).is_absolute())
            or not isinstance(value["projectId"], str) or not value["projectId"]
            or value["projectKind"] not in ("git", "folder")):
        raise BoardError("TURN_INVALID", "The none turn has invalid execution workspace identity")
    _validate_authorization(value)
    return value


def _validate_authorization(value: dict) -> None:
    if value["access"] not in ("read", "write", "full"):
        raise BoardError("TURN_INVALID", "The turn has invalid access")
    integrator = value["integrator"]
    if (not isinstance(integrator, dict)
            or (integrator != {"role": "host"}
                and (set(integrator) != {"role", "id"} or integrator.get("role") != "lead"
                     or not isinstance(integrator.get("id"), str) or not integrator["id"]))):
        raise BoardError("TURN_INVALID", "The turn has invalid integrator")
    note = value.get("accessNote")
    if (value["access"] == "full") != (isinstance(note, str) and bool(note.strip())
                                        and note.splitlines() == [note]):
        raise BoardError("TURN_INVALID", "The turn has invalid accessNote")
    if value["access"] != "full" and "accessNote" in value:
        raise BoardError("TURN_INVALID", "The turn cannot carry accessNote")


def turn_buddy(input_json: str | None) -> dict | None:
    """Read the turn's own buddy, never the run's later choice or an attempt triple."""
    return json.loads(input_json)["context"]["buddy"] if input_json is not None else None
