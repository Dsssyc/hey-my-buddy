"""User-login registration for the canonical installation (ADR-045)."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import errno
import ntpath
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import plistlib
import posixpath
import re
import subprocess
import sys
from xml.parsers.expat import ExpatError

from .. import private_dirs
from ..errors import BoardError
from ..home import default_runtime_root, default_state_dir
from ..paths import native_path, resolved_path
from ..private_files import publish_bytes
from ..state_root import get_state_dir
from .launcher import selected_runtime
from .runtime import installation_lock, runtime_pythonw, runtime_root
from .skill_install import SKILL, _marker, agent_skills_home

_LABEL = "io.hey-my-buddy.service"
_UNIT = "hey-my-buddy.service"
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
_VALUE = "HeyMyBuddy"
_REG_SZ = 1
_REG_BINARY = 3
_WINDOWS_COMMAND_LIMIT = 260
_LAUNCHER = Path("package/src/hey_my_buddy/install/launcher.py")
_INVALID_PATH = re.compile(r"[\x00-\x1f\x7f]")


class _System:
    platform = sys.platform
    pythonw = staticmethod(runtime_pythonw)

    @staticmethod
    def home() -> Path:
        return Path.home()

    @staticmethod
    def uid() -> int:
        return os.getuid()

    @staticmethod
    def config_home() -> Path:
        path = Path(os.environ.get("XDG_CONFIG_HOME", ""))
        return path if path.is_absolute() else Path.home() / ".config"

    @staticmethod
    def run(args: list[str]) -> subprocess.CompletedProcess | None:
        try:
            return subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None

    @staticmethod
    def read_value(key: str) -> tuple | None:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as handle:
                return winreg.QueryValueEx(handle, _VALUE)
        except FileNotFoundError:
            return None

    @staticmethod
    def write_value(key: str, value: str) -> None:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key, access=winreg.KEY_SET_VALUE) as handle:
            winreg.SetValueEx(handle, _VALUE, 0, winreg.REG_SZ, value)

    @staticmethod
    def delete_value(key: str) -> None:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, access=winreg.KEY_SET_VALUE) as handle:
                winreg.DeleteValue(handle, _VALUE)
        except FileNotFoundError:
            pass


def sanitize_login_path(raw_path: str, *, windows: bool | None = None) -> str:
    if windows is None:
        windows = os.name == "nt"
    path_module = ntpath if windows else posixpath
    path_type = PureWindowsPath if windows else PurePosixPath

    def normalize(path):
        if windows == (os.name == "nt"):
            return Path(path).resolve()
        return path_type(path_module.normpath(path))

    runtimes = normalize(runtime_root())
    prefix_bin = normalize(path_type(sys.prefix) / ("Scripts" if windows else "bin"))
    seen = set()
    entries = []
    for entry in raw_path.split(path_module.pathsep):
        path = path_type(entry)
        if not path.is_absolute() or _INVALID_PATH.search(entry):
            continue
        resolved = normalize(path)
        # uv tool invocations use cache/archive-v0 or cache/builds-v0/.tmp*/bin.
        parts = set(path.parts) | set(resolved.parts)
        temporary = bool(parts & {"archive-v0", "builds-v0", "environments-v2", "uvx"})
        if resolved == prefix_bin or resolved.is_relative_to(runtimes) or temporary or resolved in seen:
            continue
        seen.add(resolved)
        entries.append(entry)
    if not windows:
        entries.extend(entry for entry in ("/usr/bin", "/bin") if entry not in entries)
    return path_module.pathsep.join(entries)


def _login_path(saved: object, *, windows: bool) -> str:
    if isinstance(saved, str) and saved and sanitize_login_path(saved, windows=windows) == saved:
        return saved
    return sanitize_login_path(os.environ.get("PATH", ""), windows=windows)


def _report(registration=None, *, reason=None, enabled=False, current=False) -> dict:
    return {"supported": registration is not None, "enabled": enabled, "upToDate": current,
            "mechanism": registration.mechanism if registration else None,
            "location": str(registration.location) if registration else None, "reason": reason}


def _resolved_root(path: Path) -> Path:
    return resolved_path(Path(os.path.abspath(path)) if os.name == "nt" else path)


def _scope(state: Path, backend):
    if os.environ.get("HMB_DEV_SOURCE") == "1":
        return None, "source-mode"
    home = _resolved_root(agent_skills_home())
    if (_resolved_root(state) != _resolved_root(default_state_dir())
            or _resolved_root(runtime_root()) != _resolved_root(default_runtime_root())
            or home != _resolved_root(Path.home() / ".agents/skills")):
        return None, "non-default-state"
    if backend is None:
        if any(key in os.environ for key in ("HMB_CHECKS_TMPDIR", "PYTEST_CURRENT_TEST")):
            return None, "unsupported-platform"
        backend = _System()
    if backend.platform not in _IMPLEMENTATIONS:
        return None, "unsupported-platform"
    return backend, None


def _available(state: Path, backend):
    state = _resolved_root(state)
    home = _resolved_root(agent_skills_home())
    skill = home / SKILL
    launcher = skill / (_LAUNCHER if backend.platform == "win32" else Path("scripts") / SKILL)
    if not _marker(skill) or not native_path(launcher).is_file():
        return None, "not-installed"
    try:
        target = selected_runtime(state, allow_overrides=False)
    except BoardError as error:
        if error.code not in {"ACTIVE_RUNTIME_INVALID", "ACTIVE_RUNTIME_MISSING",
                              "ACTIVE_RUNTIME_UNAVAILABLE", "DEV_SOURCE_REQUIRED"}:
            raise
        return None, "not-installed"
    if target is None:
        return None, "not-installed"
    registration = _IMPLEMENTATIONS[backend.platform](backend, state, resolved_path(launcher), target)
    if not registration.available():
        return None, "systemd-user-unavailable"
    return registration, None


@dataclass
class _Entry:
    current: bool
    reason: str | None = None
    path: str | None = None
    linked: bool = False


class _Registration:
    def __init__(self, backend, state: Path, launcher: Path, target: Path):
        self.backend = backend
        self.state = state
        self.launcher = launcher
        self.target = target

    def conflict(self):
        raise BoardError("AUTOSTART_CONFLICT", "The login registration is owned by another program or is masked",
                         location=str(self.location))

    def available(self) -> bool:
        return True

    def check_refresh(self) -> None:
        pass

    def failed(self, message: str):
        raise BoardError("AUTOSTART_FAILED", message, location=str(self.location))

    def report(self, entry: _Entry | None) -> dict:
        return _report(self, reason=entry.reason if entry else None,
                       enabled=entry is not None and entry.reason is None,
                       current=entry is not None and entry.current)

    def read_file(self) -> bytes | None:
        try:
            with os.fdopen(private_dirs.open_regular_fd(self.location, os.O_RDONLY), "rb") as stream:
                if os.fstat(stream.fileno()).st_mode & 0o022:
                    self.conflict()
                return stream.read()
        except FileNotFoundError:
            return None
        except BoardError as error:
            if error.code == "PRIVATE_PATH_UNSAFE":
                self.conflict()
            raise

    def write_file(self, data: bytes) -> None:
        self.location.parent.mkdir(parents=True, exist_ok=True)
        publish_bytes(self.location, data)

    def owns_launcher(self, value: object) -> bool:
        if not isinstance(value, str) or not Path(value).is_absolute() or _INVALID_PATH.search(value):
            return False
        path = Path(value)
        if resolved_path(path) == self.launcher:
            return True
        # Recognize an older installed skill's script even after its link is gone.
        return (path.name == SKILL and path.parent.name == "scripts"
                and path.parent.parent.name == SKILL and _marker(path.parent.parent) is not None)


class _LaunchAgent(_Registration):
    mechanism = "launchd"

    def __init__(self, backend, state, launcher, target):
        super().__init__(backend, state, launcher, target)
        self.location = backend.home() / "Library/LaunchAgents" / f"{_LABEL}.plist"

    @property
    def domain(self) -> str:
        return f"gui/{self.backend.uid()}"

    def settings(self) -> dict:
        log = str(self.state / "autostart.log")
        return {"Label": _LABEL, "ProgramArguments": [str(self.launcher), "health"], "RunAtLoad": True,
                "KeepAlive": False, "AbandonProcessGroup": True, "StandardOutPath": log, "StandardErrorPath": log}

    def os_reason(self) -> str | None:
        result = self.backend.run(["launchctl", "print-disabled", self.domain])
        if result is None or result.returncode:
            return "os-state-unknown"
        match = re.fullmatch(r"\s*disabled services\s*=\s*\{([^{}]*)\}\s*", result.stdout)
        if not match:
            return "os-state-unknown"
        entries = {}
        for line in match[1].splitlines():
            if not line.strip():
                continue
            item = re.fullmatch(r'\s*"([^"]+)"\s*=>\s*(disabled|true|enabled|false)\s*', line)
            if not item or item[1] in entries:
                return "os-state-unknown"
            entries[item[1]] = item[2]
        return "os-disabled" if entries.get(_LABEL) in ("disabled", "true") else None

    def inspect(self) -> _Entry | None:
        raw = self.read_file()
        if raw is None:
            return None
        try:
            value = plistlib.loads(raw)
        except (ValueError, OverflowError, TypeError, plistlib.InvalidFileException, ExpatError):
            self.conflict()
        args = value.get("ProgramArguments") if isinstance(value, dict) else None
        if (not isinstance(args, list) or not args or value.get("Label") != _LABEL
                or not self.owns_launcher(args[0]) or "Program" in value):
            self.conflict()
        environment = value.get("EnvironmentVariables")
        path = environment.get("PATH") if isinstance(environment, dict) and set(environment) == {"PATH"} else None
        settings = self.settings()
        current = (isinstance(path, str) and bool(path) and set(value) == {*settings, "EnvironmentVariables"}
                   and all(type(value.get(key)) is type(expected) and value[key] == expected
                           for key, expected in settings.items()))
        return _Entry(current, self.os_reason(), path)

    def write(self, entry: _Entry | None, *, explicit: bool) -> None:
        if explicit:
            fd = private_dirs.open_regular_fd(self.state / "autostart.log", os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        reason = (entry.reason if entry else self.os_reason()) if explicit else None
        path = _login_path(entry.path if entry and not explicit else None, windows=False)
        self.write_file(plistlib.dumps(self.settings() | {"EnvironmentVariables": {"PATH": path}}))
        if reason == "os-disabled":
            result = self.backend.run(["launchctl", "enable", f"{self.domain}/{_LABEL}"])
            if result is None or result.returncode:
                self.failed("Could not enable the launchd login item")

    def remove(self, entry: _Entry) -> None:
        self.location.unlink()


def _windows_arguments(command: str) -> list[str]:
    """Read the CRT argument quoting emitted by list2cmdline."""
    args = []
    word = []
    quoted = started = False
    for token in re.findall(r'\\+"|""|"|[ \t]+|[^"\\ \t]+|\\+', command):
        if token[0] == "\\" and token.endswith('"'):
            count = len(token) - 1
            word.append("\\" * (count // 2))
            if count % 2:
                word.append('"')
            else:
                quoted = not quoted
        elif token == '""' and quoted:
            word.append('"')
        elif token == '"':
            quoted = not quoted
        elif token[0] in " \t" and not quoted:
            if started:
                args.append("".join(word))
            word = []
            started = False
            continue
        else:
            word.append(token if token != '""' else "")
        started = True
    if quoted:
        return []
    if started:
        args.append("".join(word))
    return args


class _WindowsRun(_Registration):
    mechanism = "windows-run"
    location = f"HKCU\\{_RUN_KEY}\\{_VALUE}"

    @property
    def pythonw(self) -> Path:
        return self.backend.pythonw(self.target)

    def command(self) -> str:
        return subprocess.list2cmdline([str(self.pythonw), "-P", str(self.launcher), "health"])

    def owned_python(self, value: str) -> str:
        args = _windows_arguments(value)
        if len(args) != 4 or args[1] != "-P" or args[3] != "health":
            self.conflict()
        python, _, launcher, _ = (ntpath.normcase(ntpath.normpath(arg)) for arg in args)
        prefix = ntpath.normcase(ntpath.normpath(str(self.target.parent))) + "\\"
        if (not python.startswith(prefix)
                or not re.fullmatch(r"[0-9a-f]{32}\\venv\\scripts\\pythonw?\.exe", python[len(prefix):])
                or launcher != ntpath.normcase(ntpath.normpath(str(self.launcher)))):
            self.conflict()
        return python

    def os_reason(self) -> str | None:
        approved = self.backend.read_value(_APPROVED_KEY)
        if approved is None:
            return None
        value, kind = approved
        if kind == _REG_BINARY and isinstance(value, bytes) and len(value) == 12:
            state = int.from_bytes(value[:4], "little")
            if state in (2, 6):
                return None
            if state in (3, 7):
                return "os-disabled"
        return "os-state-unknown"

    def inspect(self) -> _Entry | None:
        stored = self.backend.read_value(_RUN_KEY)
        if stored is None:
            return None
        value, kind = stored
        if kind != _REG_SZ or not isinstance(value, str):
            self.conflict()
        python = self.owned_python(value)
        current = python == ntpath.normcase(ntpath.normpath(str(self.pythonw))) and native_path(self.pythonw).is_file()
        return _Entry(current, self.os_reason())

    def checked_command(self) -> str:
        if not native_path(self.pythonw).is_file():
            _unavailable("not-installed")
        command = self.command()
        if len(command.encode("utf-16-le")) // 2 > _WINDOWS_COMMAND_LIMIT:
            raise BoardError("AUTOSTART_PATH_TOO_LONG", "The Windows login command exceeds 260 UTF-16 code units")
        return command

    def check_refresh(self) -> None:
        self.checked_command()

    def write(self, entry: _Entry | None, *, explicit: bool) -> None:
        command = self.checked_command()
        reason = (entry.reason if entry else self.os_reason()) if explicit else None
        self.backend.write_value(_RUN_KEY, command)
        if reason == "os-disabled":
            self.backend.delete_value(_APPROVED_KEY)

    def remove(self, entry: _Entry) -> None:
        self.backend.delete_value(_RUN_KEY)


def _systemd_quote(value: str, *, command: bool = False) -> str:
    if _INVALID_PATH.search(value):
        raise BoardError("AUTOSTART_FAILED", "The systemd login registration cannot contain control characters")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if command:
        escaped = escaped.replace("$", "$$")
    return '"' + escaped + '"'


def _systemd_unquote(value: str, *, command: bool = False) -> str:
    pattern = r'"((?:\\[\\"]|[^"\\])*)"'
    quoted = re.fullmatch(pattern, value)
    if quoted:
        value = re.sub(r'\\([\\"])', r'\1', quoted[1])
    elif not value or re.search(r"""[\s"'\\]""", value):
        return ""
    if "%" in value.replace("%%", "") or (command and "$" in value.replace("$$", "")):
        return ""
    value = value.replace("%%", "%")
    return value.replace("$$", "$") if command else value


class _SystemdUnit(_Registration):
    mechanism = "systemd-user"

    def __init__(self, backend, state, launcher, target):
        super().__init__(backend, state, launcher, target)
        self.location = backend.config_home() / "systemd/user" / _UNIT
        self.wants = self.location.parent / "default.target.wants" / _UNIT

    def run(self, *args: str):
        return self.backend.run(["systemctl", "--user", *args])

    def available(self) -> bool:
        result = self.run("show", "--property=Version", "--value")
        return result is not None and result.returncode == 0 and bool(result.stdout.strip())

    def reload(self) -> None:
        result = self.run("daemon-reload")
        if result is None or result.returncode:
            self.failed("Could not reload the systemd user manager")

    def settings(self) -> dict[str, dict[str, str]]:
        return {"Unit": {"Description": "hey-my-buddy local service"},
                "Service": {"Type": "oneshot", "RemainAfterExit": "no", "TimeoutStartSec": "60",
                            "KillMode": "process", "ExecStart": _systemd_quote(str(self.launcher), command=True) + " health"},
                "Install": {"WantedBy": "default.target"}}

    def _read_settings(self, raw: bytes) -> dict:
        # The product unit is deliberately flat. A repeated directive or a
        # continuation can change what systemd executes and is ambiguous ownership.
        sections = {}
        section = None
        try:
            for line in raw.decode("utf-8").split("\n"):
                line = line.strip()
                if not line or line.startswith(("#", ";")):
                    continue
                header = re.fullmatch(r"\[([^\[\]]+)\]", line)
                if header and header[1] not in sections:
                    section = sections[header[1]] = {}
                    continue
                key, sep, value = line.partition("=")
                key = key.strip()
                if section is None or not sep or key in section or line.endswith("\\"):
                    self.conflict()
                section[key] = value.strip()
        except UnicodeError:
            self.conflict()
        return sections

    def inspect(self) -> _Entry | None:
        raw = self.read_file()
        try:
            link = self.wants.readlink()
        except FileNotFoundError:
            link = None
        except OSError as error:
            if error.errno != errno.EINVAL:
                raise
            self.conflict()
        if link is not None and Path(os.path.abspath(self.wants.parent / link)) != self.location.absolute():
            self.conflict()

        enabled = self.run("is-enabled", _UNIT)
        fragment = self.run("show", "--property=FragmentPath", "--value", _UNIT)
        mode = enabled.stdout.strip() if enabled is not None else ""
        source = fragment.stdout.strip() if fragment is not None and fragment.returncode == 0 else None
        if (mode.startswith("masked") or (source and
                (not Path(source).is_absolute() or resolved_path(Path(source)) != resolved_path(self.location)))):
            self.conflict()
        if raw is None:
            if link is not None or source or mode in ("enabled", "enabled-runtime", "linked", "linked-runtime"):
                self.conflict()
            if source is None and mode != "not-found":
                self.failed("Could not confirm where systemd loads the login unit")
            return None

        settings = self._read_settings(raw)
        service = settings.get("Service", {})
        exec_start = re.fullmatch(r"(.+)[ \t]+health", service.get("ExecStart", ""))
        if (settings.get("Unit", {}).get("Description") != "hey-my-buddy local service"
                or not exec_start or not self.owns_launcher(_systemd_unquote(exec_start[1], command=True))):
            self.conflict()
        path = _systemd_unquote(service.pop("Environment", ""))
        if source and mode == "enabled" and enabled.returncode == 0 and link is not None:
            reason = None
        elif mode in ("disabled", "static", "indirect") and enabled.returncode == 1 and link is None:
            reason = "os-disabled"
        else:
            reason = "os-state-unknown"
        return _Entry(settings == self.settings(), reason, path[5:] if path.startswith("PATH=") else None,
                      link is not None)

    def write(self, entry: _Entry | None, *, explicit: bool) -> None:
        path = _login_path(entry.path if entry and not explicit else None, windows=False)
        settings = self.settings()
        settings["Service"]["Environment"] = _systemd_quote("PATH=" + path)
        content = "\n".join(f"[{section}]\n" + "".join(f"{key}={value}\n" for key, value in values.items())
                            for section, values in settings.items())
        self.write_file(content.encode("utf-8"))
        if explicit and not (entry and entry.linked):
            self.wants.parent.mkdir(parents=True, exist_ok=True)
            self.wants.symlink_to(Path("..") / _UNIT)
        self.reload()

    def remove(self, entry: _Entry) -> None:
        if entry.linked:
            self.wants.unlink()
        self.location.unlink()
        self.reload()


_IMPLEMENTATIONS = {"darwin": _LaunchAgent, "win32": _WindowsRun, "linux": _SystemdUnit}


def status(*, state_dir=None, backend=None) -> dict:
    state = get_state_dir(state_dir)
    backend, reason = _scope(state, backend)
    if backend is None:
        return _report(reason=reason)
    registration, reason = _available(state, backend)
    if registration is None:
        return _report(reason=reason)
    try:
        return registration.report(registration.inspect())
    except BoardError as error:
        if error.code == "AUTOSTART_CONFLICT":
            return _report(registration, reason="conflict")
        if error.code == "AUTOSTART_FAILED":
            return _report(registration, reason="os-state-unknown")
        raise
    except OSError:
        return _report(registration, reason="os-state-unknown")


def _unavailable(reason: str):
    raise BoardError("AUTOSTART_UNAVAILABLE", "Login autostart is unavailable for this installation", reason=reason)


def _change(action: str, state_dir, backend, hold_install_lock: bool, blocking: bool) -> dict:
    state = get_state_dir(state_dir)
    # Check the default roots before taking the installation lock.
    backend, reason = _scope(state, backend)
    if backend is None:
        _unavailable(reason)
    home = _resolved_root(agent_skills_home())
    if not native_path(home).is_dir():
        _unavailable("not-installed")
    try:
        with ExitStack() as stack:
            if hold_install_lock:
                try:
                    stack.enter_context(installation_lock(home / f".{SKILL}-install.lock", blocking=blocking))
                except BlockingIOError as error:
                    raise BoardError("CONFLICT", "An installation is in progress; retry shortly") from error
            if (state / "upgrade.json").exists():
                raise BoardError("UPGRADE_IN_PROGRESS", "Upgrade verification is in progress; retry shortly")
            registration, reason = _available(state, backend)
            if registration is None:
                _unavailable(reason)
            entry = registration.inspect()
            if action == "enable":
                registration.write(entry, explicit=True)
                observed = registration.inspect()
                if (observed is None or not observed.current or observed.reason == "os-disabled"
                        or registration.mechanism == "systemd-user" and observed.reason is not None):
                    registration.failed("The login registration could not be enabled")
                return registration.report(observed)
            if entry is not None:
                registration.remove(entry)
            return registration.report(None)
    except OSError as error:
        raise BoardError("AUTOSTART_FAILED", f"Could not {action} login autostart: {error}") from error


def enable(*, state_dir=None, backend=None, hold_install_lock=True, blocking=True) -> dict:
    return _change("enable", state_dir, backend, hold_install_lock, blocking)


def disable(*, state_dir=None, backend=None, hold_install_lock=True, blocking=True) -> dict:
    return _change("disable", state_dir, backend, hold_install_lock, blocking)


def run_cli(action: str, *, state_dir=None, backend=None) -> dict:
    return {"status": status, "enable": enable, "disable": disable}[action](state_dir=state_dir, backend=backend)


def sync_after_install(state_dir: Path, *, backend=None) -> dict:
    backend, reason = _scope(state_dir, backend)
    if backend is None:
        return {"action": "skipped", "reason": reason}
    registration, reason = _available(state_dir, backend)
    if registration is None:
        return {"action": "skipped", "reason": reason}
    entry = registration.inspect()
    if entry is None:
        return {"action": "none"}
    registration.write(entry, explicit=False)
    return {"action": "synced", "location": str(registration.location)}


def planned_write_path(state_dir: Path, *, backend=None) -> str | None:
    try:
        backend, _ = _scope(state_dir, backend)
        if backend is None:
            return None
        registration, _ = _available(state_dir, backend)
        if registration is not None and registration.inspect() is not None:
            registration.check_refresh()
            return str(registration.location)
    except OSError:
        # Planning is advisory. The successful install reports refresh failures.
        pass
    except BoardError as error:
        if error.code not in {"AUTOSTART_CONFLICT", "AUTOSTART_FAILED", "AUTOSTART_PATH_TOO_LONG",
                              "AUTOSTART_UNAVAILABLE"}:
            raise
    return None
