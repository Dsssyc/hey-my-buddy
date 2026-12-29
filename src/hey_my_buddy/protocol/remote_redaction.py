"""Projection of execution-node evidence onto the remote Board contract."""

import hashlib
import re
from pathlib import Path, PurePosixPath, PureWindowsPath

from .reasons import reason

_DRIVE = re.compile(r"^[A-Za-z]:")
_EXTENDED = "\\\\?\\"
# The expressions match only literal roots supplied by their owner. Delimiters
# keep a root from matching a sibling or a component of another path.
_LEFT = r"(?:(?<![\w./\\-])|(?<=file://)|(?<=file:///))"
_RIGHT = r"""(?=$|[\\/'"\s,;:!?)\]}>]|[.](?=$|['"\s]))"""


def _windows_root(value):
    return bool(_DRIVE.match(value)) or value.startswith(("\\\\", "//"))


def _unprefixed(value):
    if value.startswith(_EXTENDED):
        plain = value[len(_EXTENDED):]
        return "\\\\" + plain[4:] if plain[:4].lower() == "unc\\" else plain
    return value


def _variants(value):
    original = _unprefixed(str(value))
    value = original.rstrip("/\\")
    drive_root = _DRIVE.fullmatch(value) and len(original) > len(value)
    windows = _windows_root(value)
    if not (windows or value.startswith("/")):
        return
    paths = {value}
    path = Path(value)
    if path.is_absolute():
        paths.add(_unprefixed(str(path.resolve())))
    for path in paths:
        slashes = path.replace("\\", "/")
        backslashes = slashes.replace("/", "\\")
        spellings = {slashes, backslashes}
        if drive_root:
            spellings.update((slashes + "/", backslashes + "\\", _EXTENDED + backslashes + "\\"))
        if windows:
            suffix = "UNC\\" + backslashes[2:] if backslashes.startswith("\\\\") else backslashes
            spellings.add(_EXTENDED + suffix)
        for variant in spellings:
            if variant.strip("/\\"):
                yield variant, windows
                yield variant.replace("\\", "\\\\"), windows


class RemotePathRedactor:
    def __init__(self, *, checkout_root=None, repository_path=None, state_dir=None,
                 node_root=None, harness_paths=(), workspace_root=None, bare_cache=None):
        self._roots = {}
        self._pattern = None
        self.add_workspace(checkout_root, repository_path)
        self.add_workspace_root(workspace_root)
        self.add_bare_cache(bare_cache)
        self.add_state_dir(state_dir)
        self.add_node_root(node_root)
        for path in harness_paths:
            self._add(path, "<remote-harness>")

    def _add(self, path, replacement):
        if path:
            for variant, windows in _variants(path):
                self._roots.setdefault((variant.lower() if windows else variant, windows), replacement)
            self._pattern = None

    def add_node_root(self, path):
        self._add(path, "<remote-node>")

    def add_state_dir(self, path):
        self._add(path, "<remote-state>")

    def add_workspace_root(self, path):
        self._add(path, "<remote-workspace-root>")

    def add_bare_cache(self, path):
        self._add(path, "<remote-repo>")

    def add_workspace(self, checkout_root, repository_path=None):
        self._add(checkout_root, ".")
        self.add_bare_cache(repository_path)

    def add_managed_paths(self, paths):
        for root in paths["roots"]:
            self.add_workspace_root(root)
        for cache in paths["caches"]:
            self.add_bare_cache(cache)

    def add_discovery(self, record):
        for path in discovery_paths(record):
            self._add(path, "<remote-harness>")

    def redact_text(self, text: str) -> str:
        if self._pattern is None:
            entries = [(path, windows, replacement) for (path, windows), replacement in self._roots.items()]
            entries.sort(key=lambda entry: len(entry[0]), reverse=True)
            if not entries:
                return text
            options = []
            replacements = {}
            for index, (path, windows, replacement) in enumerate(entries):
                name = f"path{index}"
                literal = re.escape(path)
                if windows and path.endswith(("/", "\\")):
                    literal += r"(?![\\/])"
                options.append(f"(?P<{name}>(?i:{literal}))" if windows else f"(?P<{name}>{literal})")
                replacements[name] = replacement
            self._pattern = re.compile(_LEFT + "(?:" + "|".join(options) + ")" + _RIGHT), replacements
        pattern, replacements = self._pattern
        return pattern.sub(lambda match: replacements[match.lastgroup], text)

    def redact_value(self, value):
        if isinstance(value, dict):
            return {self.redact_text(key) if isinstance(key, str) else key: self.redact_value(item)
                    for key, item in value.items()}
        if isinstance(value, list):
            return [self.redact_value(item) for item in value]
        if isinstance(value, str):
            return self.redact_text(value)
        return value


def discovery_paths(record):
    paths = [record.get("executable"), *(record.get("command") or ()),
             (record.get("fingerprint") or {}).get("realPath")]
    for entry in (record, record.get("lastProbe") or {}):
        paths.extend(item.get("path") for item in entry.get("candidates") or ())
    return [path for path in paths if isinstance(path, str)
            and (path.startswith("/") or _windows_root(path))]


def redact_remote_reason(reason_obj, *, redactor=None):
    if not isinstance(reason_obj, dict):
        return redactor.redact_value(reason_obj) if redactor else reason_obj
    params = dict(reason_obj.get("params") or {})
    if reason_obj["code"] == "harness.working-directory-rejected":
        system_reason = params.get("systemReason")
        cwd = params.get("cwd")
        if isinstance(system_reason, str):
            if isinstance(cwd, str):
                system_reason = RemotePathRedactor(checkout_root=cwd).redact_text(system_reason)
            if redactor:
                system_reason = redactor.redact_text(system_reason)
        return reason("harness.remote-working-directory-rejected", systemReason=system_reason)
    if redactor:
        params = redactor.redact_value(params)
    if "cause" in params:
        params["cause"] = redact_remote_reason(reason_obj["params"]["cause"], redactor=redactor)
    return {**reason_obj, "params": params}


def redact_remote_message(message, redactor):
    if redactor is None or not isinstance(message, dict) or not isinstance(message.get("text"), str):
        return message
    original = message["text"]
    clean = redactor.redact_text(original)
    if clean == original:
        return message
    projected = {**message, "text": clean}
    if "sourceBytes" in message:
        raw = clean.encode()
        projected.update(sourceBytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    return projected


_SEAL_ERRORS = ("partialSealError", "workspaceSealError", "cumulativePatchError")
_DETAIL_FIELDS = ("paths", "blockingPaths", "changedPaths", "excludedChangedPaths", "evidence")


def _relative_detail(value):
    if isinstance(value, list):
        return [path for path in value if isinstance(path, str) and _relative_detail(path) is not None]
    if isinstance(value, str):
        path = PureWindowsPath(value)
        if not path.anchor and ".." not in path.parts:
            return value
    return None


def _scope_evidence(evidence):
    if not isinstance(evidence, dict):
        return _relative_detail(evidence)
    view = {key: evidence[key] for key in ("version", "workspaceId", "manifestSha256", "observedFingerprint")
            if key in evidence}
    for key in ("writeScope", "blockingPaths", "changedPaths"):
        if isinstance(evidence.get(key), list):
            view[key] = _relative_detail(evidence[key])
    if isinstance(evidence.get("entries"), list):
        view["entries"] = [
            {key: entry[key] for key in ("path", "authorized", "authorizedIndex", "observed", "observedIndex",
                                         "changed", "indexChanged", "excludedChanged") if key in entry}
            for entry in evidence["entries"]
            if isinstance(entry, dict) and isinstance(entry.get("path"), str)
            and _relative_detail(entry["path"]) is not None
        ]
    return view


def _seal_error(error, redactor):
    if not isinstance(error, dict):
        return redactor.redact_value(error)
    view = {key: redactor.redact_value(error[key]) for key in ("code", "message") if key in error}
    if isinstance(details := error.get("details"), dict):
        safe = {}
        for key in _DETAIL_FIELDS:
            project = _scope_evidence if key == "evidence" else _relative_detail
            if key in details and (projected := project(details[key])) is not None:
                safe[key] = redactor.redact_value(projected)
        view["details"] = safe
    return view


def historical_result_redactor(result, *, checkout_root=None):
    """Recover roots only from structured facts written by the old executor."""
    redactor = RemotePathRedactor(checkout_root=checkout_root)
    record = result.get("harness")
    if isinstance(record, dict):
        redactor.add_discovery(record)
    for entry in result.get("harnessAttempts") or ():
        if isinstance(entry.get("harness"), dict):
            redactor.add_discovery(entry["harness"])
    location = result.get("turnResultPath")
    if isinstance(location, str):
        normalized = _unprefixed(location).replace("\\", "/")
        path_type = PureWindowsPath if _windows_root(normalized) else PurePosixPath
        path = path_type(normalized)
        if path.is_absolute() and len(path.parts) > 4 and path.parts[-4] == "attempts":
            state = path.parents[3]
            redactor.add_state_dir(state)
            if state.parent.name == "boards":
                redactor.add_node_root(state.parent.parent)
    failure = result.get("reason")
    if isinstance(failure, dict) and failure.get("code") == "harness.working-directory-rejected":
        cwd = (failure.get("params") or {}).get("cwd")
        redactor.add_workspace(cwd)
    return redactor


def redact_remote_result_payload(result, *, redactor=None):
    from .node_control import remote_discovery_view

    if not isinstance(result, dict):
        return result
    if redactor is None:
        redactor = historical_result_redactor(result)
    view = dict(result)
    view.pop("turnResultPath", None)
    if isinstance(view.get("harness"), dict):
        view["harness"] = remote_discovery_view(view["harness"], redactor=redactor)
    if isinstance(view.get("harnessAttempts"), list):
        history = []
        for item in view["harnessAttempts"]:
            attempt = redactor.redact_value(item)
            if isinstance(item.get("harness"), dict):
                attempt["harness"] = remote_discovery_view(item["harness"], redactor=redactor)
            if "reason" in item:
                attempt["reason"] = redact_remote_reason(item["reason"], redactor=redactor)
            history.append(attempt)
        view["harnessAttempts"] = history
    if "reason" in view:
        view["reason"] = redact_remote_reason(view["reason"], redactor=redactor)
    for key in _SEAL_ERRORS:
        if view.get(key) is not None:
            view[key] = _seal_error(view[key], redactor)
    if isinstance(failure := view.get("sessionRecordFailure"), dict):
        params = dict(failure.get("params") or {})
        # The structured type and diagnostic code suffice even for old OSError
        # messages whose filename was outside a known node root.
        params.pop("message", None)
        if isinstance(close := params.get("closeFailure"), dict):
            params["closeFailure"] = {key: value for key, value in close.items() if key != "message"}
        view["sessionRecordFailure"] = {**failure, "params": params}
    for key in ("nativeAttention", "deniedOperationSummary", "postFinishToolCalls", "inquiryToolFailures",
                "nativeFailure", "error", "harnessVersion", "turn"):
        if key in view:
            view[key] = redactor.redact_value(view[key])
    if "lastAssistantMessage" in view:
        view["lastAssistantMessage"] = redact_remote_message(view["lastAssistantMessage"], redactor)
    if isinstance(checkpoint := view.get("nativeCheckpoint"), dict) and "lastAssistantMessage" in checkpoint:
        view["nativeCheckpoint"] = {**checkpoint, "lastAssistantMessage":
                                    redact_remote_message(checkpoint["lastAssistantMessage"], redactor)}
    return redactor.redact_value(view)


def redact_remote_report(report, *, redactor=None, checkout_root=None):
    view = dict(report)
    paths = redactor
    result = view.get("result")
    if isinstance(result, dict):
        if paths is None:
            paths = historical_result_redactor(result, checkout_root=checkout_root)
        view["result"] = redact_remote_result_payload(result, redactor=paths)
    if paths is None and checkout_root is not None:
        paths = RemotePathRedactor(checkout_root=checkout_root)
    if isinstance(error := view.get("error"), str):
        # Old receipts embed exception reprs. Their filenames need not belong
        # to a known root. The current executor emits a type or code and message.
        prefix = "execution failure: "
        if redactor is None and error.startswith(prefix):
            exception_type, opening, _ = error[len(prefix):].partition("(")
            if opening and exception_type.isidentifier():
                error = "execution failure"
        view["error"] = paths.redact_text(error) if paths else error
    return paths.redact_value(view) if paths else view
