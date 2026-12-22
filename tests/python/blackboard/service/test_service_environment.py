"""ADR-018 item 21: every service process starts from an explicit environment allowlist.

The launcher, the cold-start path and the upgrade path are checked directly.
The CLI invocation path keeps a scoped attempt credential.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from hey_my_buddy import environment as environment_module
from hey_my_buddy.install import launcher, upgrade
from hey_my_buddy.protocol import transport


FIXTURE_ROOT = Path("C:/" if os.name == "nt" else "/")


#: Variables a Claude Code or Codex Host session exports that must never enter a
#: long-lived service process, plus a representative attempt credential.
HOST_SESSION_VARIABLES = {
    "CLAUDECODE": "1",
    "HMB_DEBUG": "1",
    "CLAUDE_CODE_ENTRYPOINT": "cli",
    "CLAUDE_CODE_SESSION_ID": "9f1c4a2e-0000-4000-8000-000000000001",
    "CLAUDE_CODE_SSE_PORT": "12345",
    "CLAUDE_CODE_OAUTH_TOKEN": "session-token",
    "CLAUDE_CODE_EFFORT_LEVEL": "max",
    "CLAUDE_CODE_USE_BEDROCK": "1",
    "ANTHROPIC_API_KEY": "provider-key",
    "ANTHROPIC_AUTH_TOKEN": "bearer-token",
    "ANTHROPIC_BASE_URL": "https://gateway.example.invalid",
    "ANTHROPIC_MODEL": "claude-other",
    "OPENAI_BASE_URL": "https://gateway.example.invalid/v1",
    "CODEX_SESSION_ID": "codex-session",
    "CODEX_API_KEY": "codex-key",
    "HMB_AGENT_CREDENTIAL_FILE": str(FIXTURE_ROOT / "private/attempt.json"),
    "HMB_TASK_ID": "run:host-session",
    "HMB_ATTEMPT_ID": "attempt:host-session",
    "HMB_HARNESS_RECORD_FILE": str(FIXTURE_ROOT / "private/harness-selection.json"),
}

#: Values a service must keep: process basics, native account directories and the
#: program's own private roots and explicitly supported settings.
SERVICE_KEPT_VARIABLES = {
    "HOME": str(FIXTURE_ROOT / "users/fixture"),
    "USERPROFILE": str(FIXTURE_ROOT / "users/fixture"),
    "LOCALAPPDATA": str(FIXTURE_ROOT / "users/fixture/AppData/Local"),
    "PATH": os.pathsep.join(str(FIXTURE_ROOT / part) for part in ("usr/bin", "bin")),
    "USER": "fixture",
    "LOGNAME": "fixture",
    "TMPDIR": str(FIXTURE_ROOT / "tmp/fixture"),
    "SYSTEMROOT": str(FIXTURE_ROOT / "Windows"),
    "SYSTEMDRIVE": FIXTURE_ROOT.drive or "C:",
    "WINDIR": str(FIXTURE_ROOT / "Windows"),
    "CLAUDE_CONFIG_DIR": str(FIXTURE_ROOT / "users/fixture/.claude"),
    "CODEX_HOME": str(FIXTURE_ROOT / "users/fixture/.codex"),
    "ZCODE_DATA_BASE_DIR": str(FIXTURE_ROOT / "users/fixture/.zcode"),
    "DSH_HOME": str(FIXTURE_ROOT / "users/fixture/.dsh"),
    "HMB_STATE_DIR": str(FIXTURE_ROOT / "private/service/state"),
    "HMB_RUNTIME_ROOT": str(FIXTURE_ROOT / "private/service/runtime"),
    "HMB_MAX_CONCURRENT": "4",
    "HMB_WAIT_CAPACITY": "16",
    "HMB_CONSOLE_PORT": "0",
    "HMB_MODEL_CATALOG_FILE": str(FIXTURE_ROOT / "private/catalog.json"),
}


def forbidden_environment(environment: dict, *, ignore: frozenset[str] = frozenset()) -> set[str]:
    return (set(HOST_SESSION_VARIABLES) - ignore) & set(environment)


class ServiceEnvironmentBuilderTests(unittest.TestCase):
    def test_upgrade_uses_its_selected_runtime_even_from_a_development_worker(self):
        with tempfile.TemporaryDirectory(prefix="hey-my-buddy-upgrade-env-") as directory:
            with mock.patch.dict(os.environ, {"HMB_DEV_SOURCE": "1",
                                              "HMB_RUNTIME": str(FIXTURE_ROOT / "old")}, clear=True):
                with mock.patch.object(upgrade.runtime, "read_ready", return_value={"sourceCommit": "f" * 40}):
                    environment = upgrade._environment(Path(directory), Path(directory) / "selected")
            self.assertNotIn("HMB_DEV_SOURCE", environment)
            self.assertEqual(environment["HMB_RUNTIME"], str(Path(directory) / "selected"))

    def test_the_builder_is_an_allowlist_not_the_host_session(self):
        with mock.patch.dict(os.environ, {**HOST_SESSION_VARIABLES, **SERVICE_KEPT_VARIABLES}, clear=True):
            environment = launcher.service_environment()
        self.assertEqual(forbidden_environment(environment), set())
        self.assertEqual(environment["HOME"], str(FIXTURE_ROOT / "users/fixture"))
        self.assertEqual(environment["USERPROFILE"], str(FIXTURE_ROOT / "users/fixture"))
        self.assertEqual(environment["LOCALAPPDATA"], str(FIXTURE_ROOT / "users/fixture/AppData/Local"))
        self.assertEqual(environment["TMPDIR"], str(FIXTURE_ROOT / "tmp/fixture"))
        self.assertEqual(environment["SYSTEMROOT"], str(FIXTURE_ROOT / "Windows"))
        self.assertEqual(environment["SYSTEMDRIVE"], FIXTURE_ROOT.drive or "C:")
        self.assertEqual(environment["WINDIR"], str(FIXTURE_ROOT / "Windows"))
        self.assertEqual(environment["CLAUDE_CONFIG_DIR"], str(FIXTURE_ROOT / "users/fixture/.claude"))
        self.assertEqual(environment["HMB_STATE_DIR"], str(FIXTURE_ROOT / "private/service/state"))
        self.assertEqual(environment["HMB_RUNTIME_ROOT"], str(FIXTURE_ROOT / "private/service/runtime"))
        self.assertEqual(environment["HMB_MAX_CONCURRENT"], "4")
        # The development extension is read only under the explicit switch.
        self.assertNotIn("HMB_DEV_SOURCE", environment)
        self.assertNotIn("HMB_CLAUDE_CLI", environment)

    def test_ca_certificate_paths_reach_the_service_environment(self):
        # Certificate paths name trust roots, not credentials: the service and
        # its native children need them for TLS while Host secrets stay behind.
        certificates = {"SSL_CERT_FILE": str(FIXTURE_ROOT / "certs/root.pem"), "SSL_CERT_DIR": str(FIXTURE_ROOT / "certs/dirs"),
                        "REQUESTS_CA_BUNDLE": str(FIXTURE_ROOT / "certs/bundle.pem"), "CURL_CA_BUNDLE": str(FIXTURE_ROOT / "certs/curl.pem"),
                        "NODE_EXTRA_CA_CERTS": str(FIXTURE_ROOT / "certs/node.pem")}
        with mock.patch.dict(os.environ, {**HOST_SESSION_VARIABLES, **certificates}, clear=True):
            environment = launcher.service_environment()
        self.assertEqual({key: environment.get(key) for key in certificates}, certificates)
        self.assertEqual(forbidden_environment(environment), set())

    def test_the_development_extension_names_each_fixture_instead_of_a_prefix_rule(self):
        inherited = {**HOST_SESSION_VARIABLES,
                     "HMB_DEV_SOURCE": "1",
                     "HMB_CLAUDE_CLI": str(FIXTURE_ROOT / "private/fixtures/claude"),
                     "HMB_CODEX_CLI": str(FIXTURE_ROOT / "private/fixtures/codex"),
                     "HMB_CLAUDE_FIXTURE_CASE": "quota-rejected",
                     "HMB_CODEX_FIXTURE_STATE": str(FIXTURE_ROOT / "private/fixture.json"),
                     "HMB_NOT_A_REAL_SETTING": "must-not-pass",
                     "HMB_AGENT_CREDENTIAL_FILE": str(FIXTURE_ROOT / "private/attempt.json")}
        with mock.patch.dict(os.environ, inherited, clear=True):
            environment = launcher.service_environment()
        self.assertEqual(environment["HMB_DEV_SOURCE"], "1")
        self.assertEqual(environment["HMB_CLAUDE_CLI"], str(FIXTURE_ROOT / "private/fixtures/claude"))
        self.assertEqual(environment["HMB_CODEX_CLI"], str(FIXTURE_ROOT / "private/fixtures/codex"))
        self.assertEqual(environment["HMB_CLAUDE_FIXTURE_CASE"], "quota-rejected")
        self.assertEqual(environment["HMB_CODEX_FIXTURE_STATE"], str(FIXTURE_ROOT / "private/fixture.json"))
        self.assertNotIn("HMB_NOT_A_REAL_SETTING", environment)
        self.assertEqual(forbidden_environment(environment), set())

    def test_explicit_overrides_win_over_ambient_values(self):
        with mock.patch.dict(os.environ, {"HMB_STATE_DIR": str(FIXTURE_ROOT / "ambient"), "PATH": str(FIXTURE_ROOT / "usr/bin")}, clear=True):
            environment = launcher.service_environment({"HMB_STATE_DIR": str(FIXTURE_ROOT / "explicit")})
        self.assertEqual(environment["HMB_STATE_DIR"], str(FIXTURE_ROOT / "explicit"))
        self.assertEqual(environment["PATH"], str(FIXTURE_ROOT / "usr/bin"))

    def test_pypi_check_disable_reaches_service_without_leaking_test_runner_vars(self):
        with mock.patch.dict(os.environ, {"HMB_DISABLE_PYPI_CHECK": "1"}, clear=True):
            self.assertEqual(launcher.service_environment()["HMB_DISABLE_PYPI_CHECK"], "1")
        for marker in ("HMB_CHECKS_TMPDIR", "PYTEST_CURRENT_TEST"):
            with self.subTest(marker=marker), mock.patch.dict(os.environ, {marker: "active"}, clear=True):
                environment = launcher.service_environment()
                self.assertEqual(environment["HMB_DISABLE_PYPI_CHECK"], "1")
                self.assertNotIn(marker, environment)

    def test_windows_service_environment_keeps_case_folded_system_keys_without_duplicates(self):
        uppercase_windows = {
            **HOST_SESSION_VARIABLES,
            "PATH": r"C:\Windows\System32",
            "SYSTEMDRIVE": "C:",
            "SYSTEMROOT": r"C:\Windows",
            "WINDIR": r"C:\Windows",
            "PROGRAMFILES": r"C:\Program Files",
            "PROGRAMFILES(X86)": r"C:\Program Files (x86)",
            "PROGRAMDATA": r"C:\ProgramData",
            "COMSPEC": r"C:\Windows\System32\cmd.exe",
            "PATHEXT": ".COM;.EXE;.BAT;.CMD",
            "OS": "Windows_NT",
            "NUMBER_OF_PROCESSORS": "16",
            "PROCESSOR_ARCHITECTURE": "AMD64",
            "HTTP_PROXY": "http://proxy.local:8080",
        }
        mixed_windows = {
            **HOST_SESSION_VARIABLES,
            "Path": r"C:\Windows\System32",
            "SystemDrive": "C:",
            "SystemRoot": r"C:\Windows",
            "windir": r"C:\Windows",
            "ProgramFiles": r"C:\Program Files",
            "ProgramFiles(x86)": r"C:\Program Files (x86)",
            "ProgramData": r"C:\ProgramData",
            "http_proxy": "http://proxy.local:8080",
        }
        with mock.patch.object(environment_module, "os", SimpleNamespace(name="nt")):
            with mock.patch.dict(os.environ, uppercase_windows, clear=True):
                result = launcher.service_environment({"path": r"C:\Custom\Bin"})
            self.assertEqual(forbidden_environment(result), set())
            for key in ("SYSTEMDRIVE", "SYSTEMROOT", "WINDIR", "PROGRAMFILES", "PROGRAMFILES(X86)",
                        "PROGRAMDATA", "COMSPEC", "PATHEXT", "OS", "NUMBER_OF_PROCESSORS",
                        "PROCESSOR_ARCHITECTURE", "HTTP_PROXY"):
                self.assertEqual(result[key], uppercase_windows[key], key)
            self.assertEqual(result["PATH"], r"C:\Custom\Bin")
            self.assertNotIn("path", result)
            self.assertNotIn("http_proxy", result)

            folded = environment_module.allowlisted_environment(
                mixed_windows, launcher.SERVICE_ENVIRONMENT_KEYS, windows=True)
            self.assertEqual(folded["SYSTEMDRIVE"], "C:")
            self.assertEqual(folded["SYSTEMROOT"], r"C:\Windows")
            self.assertEqual(folded["WINDIR"], r"C:\Windows")
            self.assertEqual(folded["PROGRAMFILES"], r"C:\Program Files")
            self.assertEqual(folded["PROGRAMFILES(X86)"], r"C:\Program Files (x86)")
            self.assertEqual(folded["PROGRAMDATA"], r"C:\ProgramData")
            self.assertEqual(folded["HTTP_PROXY"], "http://proxy.local:8080")
            self.assertNotIn("http_proxy", folded)
            self.assertNotIn("windir", folded)
            self.assertNotIn("SystemDrive", folded)

    def test_the_cli_invocation_path_preserves_attempt_credential(self):
        with mock.patch.dict(os.environ, {"HMB_AGENT_CREDENTIAL_FILE": str(FIXTURE_ROOT / "private/attempt.json")}, clear=True):
            environment = launcher.runtime_environment(FIXTURE_ROOT / "private/runtime" / ("a" * 32))
        self.assertEqual(environment["HMB_AGENT_CREDENTIAL_FILE"], str(FIXTURE_ROOT / "private/attempt.json"))


class ColdStartEnvironmentTests(unittest.TestCase):
    def test_cold_start_builds_the_daemon_environment_from_the_allowlist(self):
        with tempfile.TemporaryDirectory(prefix="hey-my-buddy-service-env-") as temporary:
            state = Path(temporary) / "state"
            target = {"python": str(FIXTURE_ROOT / "stable/venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")), "pythonPath": None, "identity": "runtime:fixed",
                      "stable": True, "installed": False,
                      "runtime": {"runtimeDir": str(FIXTURE_ROOT / "stable/runtime"), "environment": str(FIXTURE_ROOT / "stable/venv")}}
            with mock.patch.dict(os.environ, {**HOST_SESSION_VARIABLES, **SERVICE_KEPT_VARIABLES}, clear=True), \
                    mock.patch.object(transport, "_attach_read_only", return_value=None), \
                    mock.patch("hey_my_buddy.install.runtime.launch_target", return_value=target), \
                    mock.patch.object(transport, "_healthy", return_value={"pid": 4242}), \
                    mock.patch("hey_my_buddy.install.launcher.write_active_runtime"), \
                    mock.patch("hey_my_buddy.install.launcher.entry_modules",
                               return_value={"daemon": "hey_my_buddy.cli.daemon"}), \
                    mock.patch.object(transport.subprocess, "Popen") as spawn:
                spawn.return_value.poll.return_value = None
                endpoint = transport.ensure_service(state)
            self.assertEqual(endpoint, {"pid": 4242})
            environment = spawn.call_args.kwargs["env"]
            self.assertEqual(forbidden_environment(environment), set())
            self.assertEqual(environment["HMB_STATE_DIR"], str(state.resolve()))
            self.assertEqual(environment["HMB_RUNTIME"], str(FIXTURE_ROOT / "stable/runtime"))
            self.assertEqual(environment["HMB_RUNTIME_IDENTITY"], "runtime:fixed")
            self.assertEqual(environment["CLAUDE_CONFIG_DIR"], str(FIXTURE_ROOT / "users/fixture/.claude"))
            self.assertEqual(environment["C2_RELAY_ANCHOR_ADDRESS"], "")
            self.assertEqual(environment["C2_ENV_FILE"], "")

    def test_cold_start_keeps_the_development_checkout_through_python_path_only(self):
        with tempfile.TemporaryDirectory(prefix="hey-my-buddy-service-dev-") as temporary:
            state = Path(temporary) / "state"
            target = {"python": sys.executable, "pythonPath": str(FIXTURE_ROOT / "checkout/src"), "identity": "source:fixture",
                      "stable": False, "installed": False, "runtime": {"runtimeDir": str(FIXTURE_ROOT / "unused")}}
            with mock.patch.dict(os.environ, {**HOST_SESSION_VARIABLES, "HMB_DEV_SOURCE": "1",
                                              "HMB_CLAUDE_CLI": str(FIXTURE_ROOT / "private/fixtures/claude"),
                                              "PYTHONPATH": str(FIXTURE_ROOT / "host/injected")}, clear=True), \
                    mock.patch.object(transport, "_attach_read_only", return_value=None), \
                    mock.patch("hey_my_buddy.install.runtime.launch_target", return_value=target), \
                    mock.patch.object(transport, "_healthy", return_value={"pid": 4242}), \
                    mock.patch.object(transport.subprocess, "Popen") as spawn:
                spawn.return_value.poll.return_value = None
                transport.ensure_service(state)
            environment = spawn.call_args.kwargs["env"]
            self.assertEqual(forbidden_environment(environment), set())
            self.assertEqual(environment["HMB_DEV_SOURCE"], "1")
            self.assertEqual(environment["HMB_CLAUDE_CLI"], str(FIXTURE_ROOT / "private/fixtures/claude"))
            self.assertEqual(environment["PYTHONPATH"], str(FIXTURE_ROOT / "checkout/src"))
            self.assertNotIn("HMB_RUNTIME", environment)


class UpgradeEnvironmentTests(unittest.TestCase):
    def test_upgrade_start_uses_the_allowlist_and_the_journaled_launch_settings(self):
        with tempfile.TemporaryDirectory(prefix="hey-my-buddy-service-upgrade-") as temporary:
            state = Path(temporary)
            launcher.write_private(state / "upgrade.json",
                                   {"environment": {"HMB_MAX_CONCURRENT": "7", "HMB_WAIT_CAPACITY": "32"}})
            target = state / "target"
            with mock.patch.dict(os.environ, {**HOST_SESSION_VARIABLES, **SERVICE_KEPT_VARIABLES}, clear=True):
                with mock.patch.object(upgrade.runtime, "read_ready", return_value={"sourceCommit": "f" * 40}):
                    environment = upgrade._environment(state, target)
        self.assertEqual(forbidden_environment(environment), set())
        self.assertEqual(environment["HMB_STATE_DIR"], str(state))
        self.assertEqual(environment["HMB_RUNTIME"], str(target))
        self.assertEqual(environment["HMB_RUNTIME_IDENTITY"], "runtime:" + target.name)
        self.assertEqual(environment["HMB_MAX_CONCURRENT"], "7")
        self.assertNotIn("HMB_WAIT_CAPACITY", environment)
        self.assertNotIn("HMB_PYTHON", environment)
        self.assertEqual(environment["PATH"], os.pathsep.join(str(FIXTURE_ROOT / part) for part in ("usr/bin", "bin")))


if __name__ == "__main__":
    unittest.main()
