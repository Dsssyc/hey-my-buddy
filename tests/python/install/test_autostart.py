"""ADR-045 login registration through isolated OS and installation boundaries."""
from __future__ import annotations

from contextlib import ExitStack, redirect_stderr
import io
import json
import os
from pathlib import Path, PureWindowsPath
import plistlib
import shutil
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from hey_my_buddy.errors import BoardError
from hey_my_buddy.install import autostart, launcher, runtime, skill_install, upgrade
from hey_my_buddy.protocol import c4_relay, service_process
from hey_my_buddy.private_dirs import open_lock_fd


class Platform:
    def __init__(self, name, home):
        self.platform = name
        self.directory = home
        self.calls = []
        self.values = {}
        self.registry_writes = []
        self.disabled = None
        self.manager = True
        self.fragment = None

    def home(self):
        return self.directory

    def uid(self):
        return 501

    def config_home(self):
        return self.directory / "config"

    @staticmethod
    def pythonw(target):
        return target / "venv/Scripts/pythonw.exe"

    def run(self, args):
        self.calls.append(tuple(args))
        if args[:2] == ["launchctl", "print-disabled"]:
            return (subprocess.CompletedProcess(args, 0, self.disabled) if self.disabled is not None
                    else subprocess.CompletedProcess(args, 1, "No GUI domain"))
        if args[:2] == ["launchctl", "enable"]:
            self.disabled = 'disabled services = {\n "io.hey-my-buddy.service" => enabled\n}'
            return subprocess.CompletedProcess(args, 0, "")
        self.assert_systemctl(args)
        command = args[2:]
        if command == ["show", "--property=Version", "--value"]:
            return subprocess.CompletedProcess(args, 0 if self.manager else 1, "255" if self.manager else "")
        unit = self.config_home() / "systemd/user/hey-my-buddy.service"
        wants = unit.parent / "default.target.wants" / unit.name
        if command == ["show", "--property=FragmentPath", "--value", unit.name]:
            return subprocess.CompletedProcess(args, 0, self.fragment or (str(unit) if unit.exists() else ""))
        if command == ["is-enabled", unit.name]:
            if unit.is_symlink():
                return subprocess.CompletedProcess(args, 1, "masked")
            if wants.exists():
                return subprocess.CompletedProcess(args, 0, "enabled")
            return subprocess.CompletedProcess(args, 1, "disabled" if unit.exists() else "not-found")
        if command == ["daemon-reload"]:
            return subprocess.CompletedProcess(args, 0, "")
        raise AssertionError(args)

    @staticmethod
    def assert_systemctl(args):
        if args[:2] != ["systemctl", "--user"]:
            raise AssertionError(args)

    def read_value(self, key):
        return self.values.get(key)

    def write_value(self, key, value):
        self.registry_writes.append(("write", key))
        self.values[key] = (value, 1)

    def delete_value(self, key):
        self.registry_writes.append(("delete", key))
        self.values.pop(key, None)


class AutostartTests(unittest.TestCase):
    def setUp(self):
        # The runner owns this temporary tree on every platform.
        root = tempfile.TemporaryDirectory(prefix="hmba-")
        self.addCleanup(root.cleanup)
        self.home = Path(root.name).resolve() / 'home 中'
        self.state = self.home / "state"
        self.runtimes = self.home / "runtime"
        self.skills = self.home / ".agents/skills"
        self.skill = self.skills / "hey-my-buddy"
        self.marker = {"name": self.skill.name, "version": "0.90.0", "contract": "0.90.0", "sourceCommit": "a" * 40}
        self.state.mkdir(parents=True)
        self.write_skill(self.skill)
        self.target = self.generation("a")
        launcher.write_active_runtime(self.state, self.target)
        self.env = {"HMB_DEV_SOURCE": "", "HMB_STATE_DIR": str(self.state), "HMB_RUNTIME_ROOT": str(self.runtimes),
                    "HMB_AGENT_SKILLS_DIR": str(self.skills), "HMB_CHECKS_TMPDIR": str(self.home)}
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(mock.patch.dict(os.environ, self.env))
        patches.enter_context(mock.patch.object(Path, "home", return_value=self.home))
        patches.enter_context(mock.patch.object(autostart, "default_state_dir", return_value=self.state))
        patches.enter_context(mock.patch.object(autostart, "default_runtime_root", return_value=self.runtimes))
        # Registry tests use the runner's deep private paths. The exact Windows
        # budget is exercised independently with commands of controlled lengths.
        patches.enter_context(mock.patch.object(autostart, "_WINDOWS_COMMAND_LIMIT", 4096))

    def write_skill(self, skill):
        for relative in ("scripts/hey-my-buddy", "package/src/hey_my_buddy/install/launcher.py"):
            path = skill / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        (skill / "skill.json").write_text(json.dumps(self.marker), encoding="utf-8")

    def generation(self, character):
        target = self.runtimes / (character * 32)
        python = runtime.runtime_python(target)
        for path in (python, Platform.pythonw(target)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        (target / "READY.json").write_text(json.dumps({
            "format": 1, "state": "READY", "contentId": target.name, "python": str(python),
            "sourceCommit": self.marker["sourceCommit"],
        }), encoding="utf-8")
        return target

    def assert_error(self, code, call, **kwargs):
        with self.assertRaises(BoardError) as caught:
            call(**kwargs)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_only_default_installed_roots_and_no_real_os_in_tests(self):
        backend = Platform("win32", self.home)
        self.assertTrue(autostart.status(backend=backend)["supported"])
        self.assertFalse((self.skills / ".hey-my-buddy-install.lock").exists())
        with mock.patch.dict(os.environ, {"HMB_STATE_DIR": str(self.state / ".." / "state"),
                                          "HMB_RUNTIME_ROOT": str(self.runtimes / ".." / "runtime"),
                                          "HMB_AGENT_SKILLS_DIR": str(self.skills / ".." / "skills")}):
            self.assertTrue(autostart.status(backend=backend)["supported"])
        for key, value, reason in (
            ("HMB_DEV_SOURCE", "1", "source-mode"),
            ("HMB_STATE_DIR", str(self.home / "other"), "non-default-state"),
            ("HMB_RUNTIME_ROOT", str(self.home / "other"), "non-default-state"),
            ("HMB_AGENT_SKILLS_DIR", str(self.home / "other"), "non-default-state"),
        ):
            with self.subTest(key=key), mock.patch.dict(os.environ, {key: value}):
                self.assertEqual(autostart.status(backend=backend)["reason"], reason)
                error = self.assert_error("AUTOSTART_UNAVAILABLE", autostart.enable, backend=backend)
                self.assertEqual(error.details["reason"], reason)
        with mock.patch.object(autostart, "_System", side_effect=AssertionError("real OS backend")):
            self.assertEqual(autostart.status()["reason"], "unsupported-platform")
            self.assert_error("AUTOSTART_UNAVAILABLE", autostart.disable)
        (self.state / "active-runtime.json").unlink()
        self.assertEqual(autostart.status(backend=backend)["reason"], "not-installed")
        self.assertEqual(backend.registry_writes, [])

    def test_mutation_uses_nonblocking_install_lock_and_fences_an_upgrade(self):
        backend = Platform("win32", self.home)
        fd = open_lock_fd(self.skills / ".hey-my-buddy-install.lock")
        try:
            self.assert_error("CONFLICT", autostart.enable, backend=backend, blocking=False)
        finally:
            os.close(fd)
        installed = autostart.enable(backend=backend)
        backend.registry_writes.clear()
        (self.state / "upgrade.json").touch()
        self.assert_error("UPGRADE_IN_PROGRESS", autostart.enable, backend=backend, blocking=False)
        self.assertEqual(autostart.planned_write_path(self.state, backend=backend), installed["location"])
        self.assertFalse(backend.registry_writes)

    def test_sanitize_login_path_uses_requested_platform_on_any_host(self):
        with mock.patch.object(autostart.sys, "prefix", "/hmb-venv"), \
                mock.patch.object(autostart, "runtime_root", return_value="/hmb-runtime"):
            raw = ":relative:/hmb-venv/bin:/hmb-runtime/current/bin:/uv/archive-v0/temp/bin:/hmb-tools:/hmb-tools"
            self.assertEqual(autostart.sanitize_login_path(raw, windows=False), "/hmb-tools:/usr/bin:/bin")
        home = PureWindowsPath(self.home) if os.name == "nt" else PureWindowsPath(r"Q:\hmb-test")
        prefix, runtimes, tools = (home / name for name in ("venv", "runtime", "tools"))
        with mock.patch.object(autostart.sys, "prefix", str(prefix)), \
                mock.patch.object(autostart, "runtime_root", return_value=runtimes):
            raw = ";".join(("", "relative", str(prefix / "Scripts"), str(runtimes / "current/Scripts"),
                            str(tools), str(tools).lower()))
            self.assertEqual(autostart.sanitize_login_path(raw, windows=True), str(tools))

    @unittest.skipIf(os.name == "nt", "LaunchAgents use POSIX file permissions")
    def test_launch_agent_path_and_os_disabled_table(self):
        backend = Platform("darwin", self.home)
        backend.disabled = ('disabled services = {\n "io.hey-my-buddy.service-other" => true\n'
                            ' "io.hey-my-buddy.service" => disabled\n}')
        raw_path = os.pathsep.join(("", "relative", str(Path(autostart.sys.prefix) / "bin"),
                                    str(self.target / "venv/bin"), "/cache/uv/archive-v0/temp/bin",
                                    "/opt/tools/bin", "/opt/tools/bin"))
        with mock.patch.dict(os.environ, {"PATH": raw_path}):
            enabled = autostart.enable(backend=backend)
        self.assertTrue(enabled["enabled"])
        self.assertTrue(enabled["upToDate"])
        self.assertIn(("launchctl", "enable", "gui/501/io.hey-my-buddy.service"), backend.calls)
        path = Path(enabled["location"])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        log = self.state / "autostart.log"
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        content = plistlib.loads(path.read_bytes())
        self.assertEqual(content, {
            "Label": "io.hey-my-buddy.service", "ProgramArguments": [str(self.skill / "scripts/hey-my-buddy"), "health"],
            "RunAtLoad": True, "KeepAlive": False, "AbandonProcessGroup": True,
            "StandardOutPath": str(log), "StandardErrorPath": str(log),
            "EnvironmentVariables": {"PATH": "/opt/tools/bin:/usr/bin:/bin"},
        })
        with mock.patch.dict(os.environ, {"PATH": "/other/bin"}):
            self.assertTrue(autostart.status(backend=backend)["upToDate"])
            self.assertEqual(autostart.sync_after_install(self.state, backend=backend)["action"], "synced")
        self.assertEqual(plistlib.loads(path.read_bytes()), content)
        for environment in ({}, {"PATH": ""}, {"PATH": 1}, {"PATH": "/usr/bin:/bin", "OTHER": "value"}):
            with self.subTest(environment=environment):
                path.write_bytes(plistlib.dumps(content | {"EnvironmentVariables": environment}))
                result = autostart.status(backend=backend)
                self.assertTrue(result["enabled"])
                self.assertFalse(result["upToDate"])
        path.write_bytes(plistlib.dumps(content))
        for output, reason in (('disabled services = {\n "io.hey-my-buddy.service" => true\n}', "os-disabled"),
                               ("unparseable", "os-state-unknown"), (None, "os-state-unknown")):
            backend.disabled = output
            result = autostart.status(backend=backend)
            self.assertFalse(result["enabled"])
            self.assertEqual(result["reason"], reason)
        backend.calls.clear()
        self.assertFalse(autostart.disable(backend=backend)["enabled"])
        self.assertFalse(path.exists())
        self.assertTrue(all(call[:2] == ("launchctl", "print-disabled") for call in backend.calls))

    @unittest.skipIf(os.name == "nt", "LaunchAgents use POSIX symbolic links")
    def test_launch_agent_leaves_symlink_and_foreign_plist_intact(self):
        backend = Platform("darwin", self.home)
        path = self.home / "Library/LaunchAgents/io.hey-my-buddy.service.plist"
        path.parent.mkdir(parents=True)
        foreign = self.home / "foreign"
        foreign.write_text("foreign", encoding="utf-8")
        path.symlink_to(foreign)
        for body in (None, b"<plist><broken", plistlib.dumps({"Label": "foreign"})):
            if body is not None:
                path.unlink()
                path.write_bytes(body)
                path.chmod(0o600)
            self.assertEqual(autostart.status(backend=backend)["reason"], "conflict")
            self.assertIsNone(autostart.planned_write_path(self.state, backend=backend))
            self.assert_error("AUTOSTART_CONFLICT", autostart.disable, backend=backend)
            self.assert_error("AUTOSTART_CONFLICT", autostart.enable, backend=backend)
            self.assertEqual(path.read_bytes(), body or b"foreign")
        self.assertFalse(backend.calls)

    def test_windows_run_quoting_and_disabled_override_survive_a_b_c_refresh(self):
        backend = Platform("win32", self.home)
        run = autostart._RUN_KEY
        approved = autostart._APPROVED_KEY
        installed = autostart.enable(backend=backend)
        original = backend.values[run][0]
        self.assertTrue(installed["enabled"])
        self.assertEqual(backend.values[run][1], 1)
        self.assertEqual(original, subprocess.list2cmdline([
            str(Platform.pythonw(self.target)), "-P", str(self.skill / autostart._LAUNCHER), "health"]))
        windows_args = [r'C:\Program Files\目录 %&\pythonw.exe', "-P", 'path with "quotes" \\', "health"]
        self.assertEqual(autostart._windows_arguments(subprocess.list2cmdline(windows_args)), windows_args)
        approved_value = (b"\x07\0\0\0" + b"\x01" * 8, 3)
        backend.values[approved] = approved_value
        backend.registry_writes.clear()
        previous = self.target
        for generation in ("b", "c"):
            target = self.generation(generation)
            launcher.write_active_runtime(self.state, target)
            shutil.rmtree(previous)
            self.assertEqual(autostart.planned_write_path(self.state, backend=backend), installed["location"])
            self.assertFalse(autostart.status(backend=backend)["upToDate"])
            self.assertEqual(autostart.sync_after_install(self.state, backend=backend)["action"], "synced")
            self.assertIn(str(Platform.pythonw(target)), backend.values[run][0])
            self.assertEqual(backend.values[approved], approved_value)
            report = autostart.status(backend=backend)
            self.assertTrue(report["upToDate"])
            self.assertFalse(report["enabled"])
            self.assertEqual(report["reason"], "os-disabled")
            previous = target
        self.assertEqual(backend.registry_writes, [("write", run)] * 2)
        self.assertTrue(autostart.enable(backend=backend)["enabled"])
        self.assertEqual(backend.registry_writes[-2:], [("write", run), ("delete", approved)])
        backend.values[approved] = approved_value
        autostart.disable(backend=backend)
        self.assertNotIn(run, backend.values)
        self.assertEqual(backend.values[approved], approved_value)

    def test_windows_startup_approved_requires_known_binary_dword(self):
        backend = Platform("win32", self.home)
        autostart.enable(backend=backend)
        approved = autostart._APPROVED_KEY
        for value, kind, reason in (
            (bytes(12), 3, "os-state-unknown"),
            (b"\x02\0", 3, "os-state-unknown"),
            (b"\x02" + bytes(11), 1, "os-state-unknown"),
            (b"\x02\x01" + bytes(10), 3, "os-state-unknown"),
            (b"\x02" + bytes(11), 3, None), (b"\x06" + bytes(11), 3, None),
            (b"\x03" + bytes(11), 3, "os-disabled"), (b"\x07" + bytes(11), 3, "os-disabled"),
        ):
            with self.subTest(value=value, kind=kind):
                backend.values[approved] = value, kind
                result = autostart.status(backend=backend)
                self.assertEqual(result["reason"], reason)
                self.assertEqual(result["enabled"], reason is None)
        unknown = (b"unrecognized", 3)
        backend.values[approved] = unknown
        self.assertEqual(autostart.enable(backend=backend)["reason"], "os-state-unknown")
        self.assertEqual(backend.values[approved], unknown)

    def test_windows_refuses_foreign_values_missing_pythonw_and_overlong_commands(self):
        backend = Platform("win32", self.home)
        with mock.patch.object(backend, "pythonw", return_value=self.home / "missing.exe"):
            self.assert_error("AUTOSTART_UNAVAILABLE", autostart.enable, backend=backend)
        self.assertEqual(backend.registry_writes, [])
        run = autostart._RUN_KEY
        original = autostart.enable(backend=backend)
        self.assertTrue(original["enabled"])
        owned = backend.values[run][0]
        for value in ((owned, 2), ('"another.exe" -P "' + str(self.skill / autostart._LAUNCHER) + '" health', 1)):
            backend.values[run] = value
            self.assertEqual(autostart.status(backend=backend)["reason"], "conflict")
            self.assert_error("AUTOSTART_CONFLICT", autostart.enable, backend=backend)
            self.assert_error("AUTOSTART_CONFLICT", autostart.disable, backend=backend)
            self.assertEqual(backend.values[run], value)

    def test_windows_command_limit_counts_utf16_code_units_before_writing(self):
        backend = Platform("win32", self.home)
        run = autostart._RUN_KEY
        registration = autostart._WindowsRun(backend, self.state, self.skill / autostart._LAUNCHER, self.target)
        limit = "x" * 258 + "😀"
        with mock.patch.object(autostart, "_WINDOWS_COMMAND_LIMIT", 260), \
                mock.patch.object(registration, "command", return_value=limit) as command:
            registration.write(None, explicit=False)
            self.assertEqual(backend.values[run], (limit, 1))
            command.return_value += "x"
            with self.assertRaises(BoardError) as caught:
                registration.write(None, explicit=False)
            self.assertEqual(caught.exception.code, "AUTOSTART_PATH_TOO_LONG")
            self.assertEqual(backend.registry_writes, [("write", run)])

    @unittest.skipIf(os.name == "nt", "systemd uses POSIX paths and symbolic links")
    def test_systemd_unit_escapes_path_preserves_it_on_refresh_and_removes_only_its_link(self):
        backend = Platform("linux", self.home)
        backend.manager = False
        self.assertEqual(autostart.status(backend=backend)["reason"], "systemd-user-unavailable")
        self.assert_error("AUTOSTART_UNAVAILABLE", autostart.enable, backend=backend)
        backend.manager = True
        launcher_path = self.home / 'space $%"\\中' / 'hey-my-buddy'
        launcher_path.parent.mkdir()
        launcher_path.touch()
        (self.skill / "scripts/hey-my-buddy").unlink()
        (self.skill / "scripts/hey-my-buddy").symlink_to(launcher_path)
        with mock.patch.dict(os.environ, {"PATH": str(launcher_path.parent)}):
            report = autostart.enable(backend=backend)
        unit = Path(report["location"])
        content = unit.read_text()
        self.assertTrue(report["enabled"])
        self.assertIn('ExecStart="' + str(self.home) + '/space $$%%\\"\\\\中/hey-my-buddy" health\n', content)
        self.assertIn('Environment="PATH=' + str(self.home) + '/space $%%\\"\\\\中:/usr/bin:/bin"\n', content)
        for line in ("Type=oneshot", "RemainAfterExit=no", "TimeoutStartSec=60", "KillMode=process",
                     "WantedBy=default.target"):
            self.assertIn(line + "\n", content)
        self.assertNotIn("After=", content)
        wants = unit.parent / "default.target.wants" / unit.name
        self.assertEqual(wants.resolve(), unit)
        wants.unlink()
        self.assertEqual(autostart.status(backend=backend)["reason"], "os-disabled")
        with mock.patch.dict(os.environ, {"PATH": "/different"}):
            self.assertEqual(autostart.sync_after_install(self.state, backend=backend)["action"], "synced")
            self.assertEqual(unit.read_text(), content)
            self.assertFalse(wants.exists())
            autostart.enable(backend=backend)
        other = wants.parent / "other.service"
        other.symlink_to(unit)
        autostart.disable(backend=backend)
        self.assertFalse(unit.exists())
        self.assertFalse(wants.is_symlink())
        self.assertTrue(other.is_symlink())
        self.assertTrue(all(call[2] in ("show", "is-enabled", "daemon-reload") for call in backend.calls))

    @unittest.skipIf(os.name == "nt", "systemd uses POSIX symbolic links")
    def test_systemd_conflicts_preserve_units_masks_foreign_links_and_fragments(self):
        backend = Platform("linux", self.home)
        unit = backend.config_home() / "systemd/user/hey-my-buddy.service"
        unit.parent.mkdir(parents=True)
        unit.symlink_to("/dev/null")
        self.assertEqual(autostart.status(backend=backend)["reason"], "conflict")
        self.assert_error("AUTOSTART_CONFLICT", autostart.enable, backend=backend)
        self.assertEqual(unit.readlink(), Path("/dev/null"))
        unit.unlink()
        backend.fragment = "/etc/systemd/user/hey-my-buddy.service"
        self.assert_error("AUTOSTART_CONFLICT", autostart.enable, backend=backend)
        backend.fragment = None
        autostart.enable(backend=backend)
        wants = unit.parent / "default.target.wants" / unit.name
        wants.unlink()
        wants.symlink_to("/other.service")
        self.assert_error("AUTOSTART_CONFLICT", autostart.disable, backend=backend)
        self.assertEqual(wants.readlink(), Path("/other.service"))
        wants.unlink()
        unit.write_text("[Service]\nExecStart=/foreign health\n")
        self.assert_error("AUTOSTART_CONFLICT", autostart.disable, backend=backend)
        self.assertEqual(unit.read_text(), "[Service]\nExecStart=/foreign health\n")
        with self.assertRaisesRegex(BoardError, "control characters"):
            autostart._systemd_quote("launch\nother")

    def install_fixture(self, stack):
        source = self.home / "package-input"
        self.write_skill(source)
        stack.enter_context(mock.patch.object(skill_install, "packaged_skill", return_value=source))
        stack.enter_context(mock.patch.object(skill_install, "_link_facts", return_value={}))
        stack.enter_context(mock.patch.object(skill_install, "_matches", return_value=False))
        stack.enter_context(mock.patch.object(runtime, "materialize", return_value={"runtimeDir": str(self.target)}))
        stack.enter_context(redirect_stderr(io.StringIO()))
        return source

    def test_first_install_and_same_generation_refresh_once_while_locked(self):
        lock = self.skills / ".hey-my-buddy-install.lock"

        def sync(state):
            self.assertEqual(state, self.state)
            self.assertEqual(launcher.selected_runtime(state, allow_overrides=False), self.target)
            with self.assertRaises(BlockingIOError):
                os.close(open_lock_fd(lock, blocking=False))
            return {"action": "none"}

        with ExitStack() as stack:
            self.install_fixture(stack)
            (self.state / "active-runtime.json").unlink()
            shutil.rmtree(self.skill)
            refresh = stack.enter_context(mock.patch.object(autostart, "sync_after_install", side_effect=sync))
            first = skill_install.install({})
            self.assertEqual(first["skill"]["placement"], "installed")
            self.assertEqual(first["autostart"], {"action": "none"})
            refresh.assert_called_once_with(self.state)
            refresh.reset_mock()
            stack.enter_context(mock.patch.object(skill_install, "_matches", return_value=True))
            stack.enter_context(mock.patch.object(runtime, "runtime_dir", return_value=self.target))
            same = skill_install.install({})
            self.assertEqual(same["skill"]["placement"], "already-current")
            refresh.assert_called_once_with(self.state)

    def test_install_refresh_after_hot_and_cross_contract_upgrade_and_plan(self):
        (self.state / "control.json").touch()
        for changed in (False, True):
            with self.subTest(contract_changed=changed), ExitStack() as stack:
                self.install_fixture(stack)
                target = self.generation("c" if changed else "b")
                endpoint = self.state / "control.json"
                endpoint.write_text(json.dumps({"contractVersion": "0.89.0" if changed else "0.90.0"}))
                location = "HKCU\\Synthetic\\HeyMyBuddy"
                stack.enter_context(mock.patch.object(autostart, "planned_write_path", return_value=location))
                effects = []

                def cutover(state, *, skill_source, skill_target):
                    self.assertEqual(json.loads(endpoint.read_text())["contractVersion"] != "0.90.0", changed)
                    self.assertEqual(skill_target, self.skill)
                    launcher.write_active_runtime(state, target)
                    effects.append("cutover")
                    return {"upgraded": True, **({"backup": {}} if changed else {})}

                def refresh(state):
                    self.assertEqual(launcher.selected_runtime(state, allow_overrides=False), target)
                    effects.append("refresh")
                    return {"action": "synced", "location": location}

                stack.enter_context(mock.patch.object(upgrade, "upgrade", side_effect=cutover))
                stack.enter_context(mock.patch.object(autostart, "sync_after_install", side_effect=refresh))
                result = skill_install.install({})
                self.assertEqual(effects, ["cutover", "refresh"])
                self.assertEqual(result["autostart"], {"action": "synced", "location": location})
                self.assertIn(location, result["writePaths"])

    def test_install_refresh_follows_successful_upgrade_and_requires_a_clear_journal(self):
        with ExitStack() as stack:
            self.install_fixture(stack)
            (self.state / "control.json").touch()
            refresh = stack.enter_context(mock.patch.object(autostart, "sync_after_install"))
            cutover = stack.enter_context(mock.patch.object(upgrade, "upgrade", return_value={
                "upgraded": False, "error": {"code": "UPGRADE_ROLLED_BACK", "message": "restored"},
            }))
            with self.assertRaisesRegex(BoardError, "restored"):
                skill_install.install({})
            refresh.assert_not_called()
            journal = self.state / "upgrade.json"

            def leave_journal(*args, **kwargs):
                journal.touch()
                return {"upgraded": True, "journalError": "retained"}

            cutover.side_effect = leave_journal
            result = skill_install.install({})
            self.assertEqual(result["autostart"], {"action": "deferred", "reason": "upgrade-journal-present"})
            refresh.assert_not_called()

            cutover.reset_mock()
            cutover.side_effect = BoardError("UPGRADE_RECOVERY_REQUIRED", "Could not recover interrupted upgrade")
            with self.assertRaisesRegex(BoardError, "Could not recover interrupted upgrade"):
                skill_install.install({})
            cutover.assert_called_once_with(self.state)
            self.assertTrue(journal.exists())
            refresh.assert_not_called()

            target = self.generation("b")

            def recover_then_upgrade(state, *, skill_source=None, skill_target=None):
                refresh.assert_not_called()
                if skill_source is None:
                    self.assertTrue(journal.exists())
                    journal.unlink()
                    return {"upgraded": False, "recoveredJournal": True, "rollback": {}}
                self.assertFalse(journal.exists())
                launcher.write_active_runtime(state, target)
                return {"upgraded": True}

            def sync(state):
                self.assertFalse(journal.exists())
                self.assertEqual(launcher.selected_runtime(state, allow_overrides=False), target)
                return {"action": "synced"}

            cutover.side_effect = recover_then_upgrade
            refresh.side_effect = sync
            result = skill_install.install({})
            self.assertTrue(result["recovery"]["recoveredJournal"])
            self.assertEqual(result["autostart"], {"action": "synced"})
            refresh.assert_called_once_with(self.state)

    def test_first_install_keeps_published_runtime_when_os_refresh_fails(self):
        with ExitStack() as stack:
            self.install_fixture(stack)
            (self.state / "active-runtime.json").unlink()
            shutil.rmtree(self.skill)
            stack.enter_context(mock.patch.object(autostart, "sync_after_install", side_effect=OSError("OS failure")))
            result = skill_install.install({})
            self.assertEqual(result["autostart"]["action"], "failed")
            self.assertEqual(result["autostart"]["error"]["code"], "AUTOSTART_FAILED")
            self.assertEqual(launcher.selected_runtime(self.state, allow_overrides=False), self.target)
            self.assertTrue(self.skill.exists())

    def test_pythonw_launcher_switches_runtime_and_logs_errors_without_stdio(self):
        candidate = Platform.pythonw(self.target)
        windows_os = SimpleNamespace(**{**vars(os), "name": "nt"})
        windows_sys = SimpleNamespace(executable="pythonw.exe", stdout=None, stderr=None)
        with mock.patch.object(launcher, "os", windows_os), mock.patch.object(launcher, "sys", windows_sys), \
                mock.patch.object(launcher, "clean_host_environment"), \
                mock.patch.object(launcher, "entry_modules", return_value={"cli": "target.cli"}), \
                mock.patch.object(launcher, "_exec_runtime", side_effect=SystemExit(0)) as launch, \
                mock.patch.object(runtime, "runtime_pythonw", return_value=candidate):
            with self.assertRaises(SystemExit) as exited:
                launcher.main(["health"])
            self.assertEqual(exited.exception.code, 0)
            launch.assert_called_once()
            python, args, environment = launch.call_args.args
            self.assertEqual((python, args), (str(candidate), [str(candidate), "-P", "-m", "target.cli", "health"]))
            self.assertEqual(environment["HMB_RUNTIME"], str(self.target))
            launch.reset_mock()
            candidate.unlink()
            self.assertEqual(launcher.main(["health"]), 1)
            launch.assert_not_called()
            log = self.state / "autostart.log"
            self.assertIn("pythonw.exe", log.read_text())
            with mock.patch.object(launcher, "selected_runtime", side_effect=BoardError("FAILED", "故障\n" * 2000)):
                self.assertEqual(launcher.main(["health"]), 1)
            first, long_line = log.read_bytes().splitlines()
            self.assertLessEqual(len(long_line), 2047)
            self.assertTrue(long_line.decode("utf-8").startswith("FAILED: 故障 故障"))
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)

    def test_windows_probes_use_no_window_creation_flag(self):
        flags = service_process.CREATE_NO_WINDOW
        windows_os = SimpleNamespace(name="nt")
        with mock.patch.object(service_process, "os", windows_os):
            with mock.patch.object(runtime.subprocess, "run", return_value=SimpleNamespace(
                    stdout=json.dumps([str(self.home), str(self.home)]))) as run:
                self.assertEqual(runtime._runtime_site_packages("python.exe"), [self.home])
                self.assertEqual(run.call_args.kwargs["creationflags"], flags)
            with mock.patch.object(c4_relay.subprocess, "run", return_value=SimpleNamespace(
                    stdout="c4 " + c4_relay._MANIFEST["version"], stderr="", returncode=0)) as run:
                c4_relay._probe_c4_binary("c4.exe")
                self.assertEqual(run.call_args.kwargs["creationflags"], flags)
