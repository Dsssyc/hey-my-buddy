"""Native provider identity and optional billing, with private synthetic files."""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock
from buddy.harnesses.fixture_selection import select_fixture

from buddy.harnesses.zcode.test_native_run import NativeRunCase
from buddy.harnesses.zcode.test_zcode_tool_evidence import FAKE
from hey_my_buddy.buddy.harnesses.zcode import native_run
from hey_my_buddy.buddy.harnesses.zcode.adapter import ZcodeAdapter
from hey_my_buddy.buddy.harnesses.zcode.config import load_runtime_preferences, provider_access_types
from hey_my_buddy.errors import BoardError
from hey_my_buddy.buddy.roles.run_observers import FastCorrection, worker_observer
from hey_my_buddy.protocol.billing import zcode_access
from hey_my_buddy.paths import native_path


class NativeConfigCase(NativeRunCase):
    def setUp(self):
        super().setUp()
        self.native_config = self.root / "用户 .配置 空格"
        self.fake = self.native_config / "bin/zcode"
        self.fake.parent.mkdir(parents=True)
        self.fake.write_text(FAKE, encoding="utf-8", newline="\n")
        self.builtin = self.native_config / "config/provider/zcode-builtin.json"
        self.builtin.parent.mkdir(parents=True)
        self.builtin.write_text(json.dumps({"config": {"providerConfigRules": {
            "templateRules": [], "providerRules": []}}}), encoding="utf-8", newline="\n")
        self.personal = self.native_config / ".zcode/v2/provider_config.json"
        self.personal.parent.mkdir(parents=True)
        self.write_provider("zhipu-account")
        os.environ.update(ZCODE_DATA_BASE_DIR=str(self.native_config))
        select_fixture(os.environ, self.root, "zcode", self.fake)
        # These deliberately wrong shell pins must not override native defaults.
        os.environ.update(ZCODE_BUILTIN_PROVIDER_CONFIG_FILE=str(self.root / "missing-builtin"),
                          ZCODE_PERSONAL_PROVIDER_CONFIG_FILE=str(self.root / "missing-personal"))
        self.cwd = self.root / "检出 .有点 空格"
        self.cwd.mkdir()

    def write_provider(self, access, provider="fixture-account"):
        self.personal.write_text(json.dumps({"config": {"providerConfigRules": {"providerRules": [{
            "providerId": provider, "config": {"access": {
                "type": access, "apiKey": "secret-never-returned"},
                "api": {"baseUrl": "https://secret-endpoint.invalid"},
                "requestAuth": {"headers": {"Authorization": "secret-never-returned"}}}}]}}}), encoding="utf-8", newline="\n")

    def discover(self):
        return native_run.run_discovery(cwd=str(self.cwd), invocation_root=self.base / "discover",
            native_root=self.base / "discovery-native", timeout_seconds=5, cancelled=lambda: False)


class NativeConfigTests(NativeConfigCase):
    def test_non_key_native_provider_is_discovered_and_selectable_with_no_snapshots(self):
        os.environ["HMB_ZCODE_TEST_CASE"] = "native-config"
        receipt = self.discover()
        provider = receipt["providers"][0]
        self.assertEqual(provider["provider"], "fixture-account")
        self.assertEqual(provider["accessType"], "unknown")
        request = self.fast_request("Choose a buddy. Return only one JSON value matching this schema: {}")
        request = request.model_copy(update={"buddy": request.buddy.model_copy(
            update={"provider": provider["provider"]})})
        result = native_run.run(request, observer=worker_observer, services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result)
        self.assertEqual(result.buddy.checked.provider.value, "fixture-account")
        env = json.loads(self.fake.with_name("launch-environment.json").read_text(encoding="utf-8"))
        self.assertEqual(env["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"], str(self.builtin.resolve()))
        self.assertNotIn("ZCODE_MODEL_TELEMETRY_ENABLED", env)
        self.assertEqual(env["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"], str(self.personal.resolve()))
        self.assertEqual(env["ZCODE_STORAGE_DIR"], str(Path(request.private_state.native_root).resolve() / "storage"))
        self.assertEqual(env["ZCODE_SESSION_DB_PATH"], str(Path(request.private_state.native_root).resolve() / "sessions.sqlite"))
        for name in ("builtin-provider.json", "personal-provider.json"):
            self.assertEqual(list(native_path(self.base).rglob(name)), [])
        self.assertFalse((self.cwd / ".zcode/config.json").exists())
        self.assertNotIn("secret-never-returned", json.dumps(receipt))

    def test_unreadable_billing_files_preserve_native_catalog_and_names(self):
        os.environ["HMB_ZCODE_TEST_CASE"] = "discovery"
        self.write_provider("api-key", provider="fixture-api")
        before = self.discover()
        self.assertEqual(before["providers"][0]["accessType"], "api-key")
        self.personal.write_text("invalid JSON", encoding="utf-8", newline="\n")
        after = self.discover()
        self.assertEqual([{**p, "accessType": "unknown"} for p in before["providers"]], after["providers"])
        self.assertEqual(after["providers"][0]["provider"], "fixture-api")
        self.assertEqual(zcode_access(after["providers"][0]["accessType"], "fixture")["kind"], "unknown")
        self.personal.unlink()
        self.assertEqual(self.discover()["providers"], after["providers"])
        for contents in ("null", "[]", '{"config":{"providerConfigRules":null}}'):
            self.personal.write_text(contents, encoding="utf-8", newline="\n")
            self.assertEqual(self.discover()["providers"], after["providers"])
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("private fixture")):
            self.assertEqual(provider_access_types(self.builtin, self.personal), {})

    def test_billing_only_projects_the_access_type_with_native_inheritance(self):
        for access, kind in (("api-key", "metered"), ("zhipu-coding-plan-api-key", "subscription"),
                             ("zhipu-account", "unknown")):
            with self.subTest(access=access):
                self.write_provider(access)
                value = provider_access_types(self.builtin, self.personal)
                self.assertEqual(set(value), {"fixture-account"})
                self.assertEqual(zcode_access(value["fixture-account"], "fixture")["kind"], kind)
                self.assertNotIn("secret", json.dumps(value))
        self.builtin.write_text(json.dumps({"config": {"providerConfigRules": {
            "templateRules": [{"templateId": "plan", "config": {"access": {"type": "zhipu-coding-plan-api-key"}}}],
            "providerRules": [{"providerId": "fixture-account", "templateId": "plan"}]}}}), encoding="utf-8", newline="\n")
        self.personal.write_text(json.dumps({"config": {"providerConfigRules": {"providerRules": [{
            "providerId": "fixture-account", "config": {"api": {"baseUrl": "ignored"}}}]}}}), encoding="utf-8", newline="\n")
        self.assertEqual(provider_access_types(self.builtin, self.personal),
                         {"fixture-account": "zhipu-coding-plan-api-key"})
        value = json.loads(self.personal.read_text(encoding="utf-8"))
        value["config"]["providerConfigRules"]["providerRules"][0]["config"]["access"] = None
        self.personal.write_text(json.dumps(value), encoding="utf-8", newline="\n")
        self.assertEqual(provider_access_types(self.builtin, self.personal), {"fixture-account": "unknown"})

    def test_availability_and_preparation_do_not_read_provider_files(self):
        with mock.patch("hey_my_buddy.harness_selection.selected", return_value={
                "harness": "zcode", "status": "ready", "command": [sys.executable, str(self.fake)]}), \
             mock.patch.object(Path, "read_text", side_effect=AssertionError("provider read")):
            self.assertEqual(ZcodeAdapter().available(), (True, None))
            native_run.check_preparation({"provider": "fixture-account"}, dict(os.environ))

    def test_missing_installed_builtin_is_unavailable_before_any_process(self):
        self.builtin.unlink()
        with mock.patch.object(native_run, "probe_version") as version, \
             mock.patch.object(native_run, "owned_popen") as spawn:
            with self.assertRaises(BoardError) as caught:
                native_run.check_preparation({"provider": "fixture-account"}, dict(os.environ))
            self.assertEqual(caught.exception.code, "HARNESS_UNAVAILABLE")
            result = native_run.run(self.fast_request("no input will be sent"),
                observer=worker_observer, services=None, cancelled=lambda: False)
        version.assert_not_called()
        spawn.assert_not_called()
        self.assertEqual(result.end.reason_code, "harness-unavailable")
        self.assertIs(result.model_responded, False)

    def test_unreadable_builtin_billing_content_does_not_refuse_preparation(self):
        self.builtin.write_text("not JSON", encoding="utf-8", newline="\n")
        native_run.check_preparation({"provider": "fixture-account"}, dict(os.environ))
        os.environ["HMB_ZCODE_TEST_CASE"] = "discovery"
        self.assertEqual(self.discover()["providers"][0]["accessType"], "unknown")

    def test_active_builtin_prefers_newer_runtime_synced_revision_and_never_downgrades(self):
        from hey_my_buddy.buddy.harnesses.zcode.config import (
            _client_platform, _endpoint_dir, active_builtin_provider_path,
        )
        env = {"ZCODE_DATA_BASE_DIR": str(self.native_config)}
        self.builtin.write_text(json.dumps({"schemaVersion": 1, "revision": 44, "config": {
            "providerConfigRules": {"templateRules": [], "providerRules": []}}}), encoding="utf-8", newline="\n")
        base_runtime = (self.native_config / ".zcode/v2/runtime/provider" / _client_platform())
        endpoint = _endpoint_dir(env)
        older = base_runtime / "3.18.2" / endpoint / "zcode-builtin.json"
        older.parent.mkdir(parents=True)
        older.write_text(json.dumps({"schemaVersion": 1, "revision": 43, "config": {}}), encoding="utf-8", newline="\n")
        self.assertEqual(active_builtin_provider_path(env, [str(self.fake)], self.builtin), self.builtin)

        newer = base_runtime / "3.19.1" / endpoint / "zcode-builtin.json"
        newer.parent.mkdir(parents=True)
        newer.write_text(json.dumps({"schemaVersion": 1, "revision": 47, "config": {
            "providerConfigRules": {"templateRules": [{"templateId": "plan", "config": {
                "access": {"type": "zhipu-coding-plan-api-key"}}}],
                "providerRules": [{"providerId": "fixture-account", "templateId": "plan"}]}}}),
            encoding="utf-8", newline="\n")
        self.assertEqual(active_builtin_provider_path(env, [str(self.fake)], self.builtin), newer)

        # Higher schemaVersion or corrupt JSON is ignored rather than breaking launch.
        bad_schema = base_runtime / "3.20.0" / endpoint / "zcode-builtin.json"
        bad_schema.parent.mkdir(parents=True)
        bad_schema.write_text(json.dumps({"schemaVersion": 2, "revision": 99, "config": {}}), encoding="utf-8", newline="\n")
        self.assertEqual(active_builtin_provider_path(env, [str(self.fake)], self.builtin), newer)

        # Exact app version match (ZCODE_APP_VERSION / macOS Info.plist) wins when newer than bundled.
        exact = base_runtime / "3.19.0" / endpoint / "zcode-builtin.json"
        exact.parent.mkdir(parents=True)
        exact.write_text(json.dumps({"schemaVersion": 1, "revision": 46, "config": {}}), encoding="utf-8", newline="\n")
        self.assertEqual(active_builtin_provider_path({**env, "ZCODE_APP_VERSION": "3.19.0"},
                                                      [str(self.fake)], self.builtin), exact)

        # Spawn receives the newer runtime-synced builtin and native personal config paths.
        os.environ["HMB_ZCODE_TEST_CASE"] = "native-config"
        request = self.fast_request("Choose a buddy. Return only one JSON value matching this schema: {}")
        request = request.model_copy(update={"buddy": request.buddy.model_copy(
            update={"provider": "fixture-account"})})
        result = native_run.run(request, observer=worker_observer, services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result)
        launched = json.loads(self.fake.with_name("launch-environment.json").read_text(encoding="utf-8"))
        self.assertEqual(launched["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"], str(newer.resolve()))
        self.assertEqual(launched["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"], str(self.personal.resolve()))


class RuntimePreferenceTests(NativeConfigCase):
    def write_settings(self, value):
        self.settings = self.native_config / ".zcode/v2/setting.json"
        self.settings.write_text(json.dumps(value), encoding="utf-8", newline="\n")

    def execute_preferences(self, *, no_tools):
        os.environ["HMB_ZCODE_TEST_CASE"] = "ok" if no_tools else "write-final"
        request = self.fast_request("Return only one JSON value matching this schema: {}")
        if not no_tools:
            request = request.model_copy(update={"permission": "write"})
        return native_run.run(request, observer=worker_observer, services=None, cancelled=lambda: False)

    def preference_facts(self, result):
        self.assertEqual(result.end.status, "ok", result)
        ref = next(ref for ref in result.evidence_refs if ref.kind == "native-runtime-preferences")
        return json.loads(native_path(Path(ref.location)).read_text(encoding="utf-8"))

    def test_user_preferences_are_answered_and_no_tools_only_tightens_search(self):
        for memory, search, no_tools in ((True, False, False), (False, True, False),
                                        (True, True, True), (False, False, True)):
            with self.subTest(memory=memory, search=search, no_tools=no_tools):
                self.write_settings({"memoryEnabled": memory, "nativeSearchEnhancementsEnabled": search,
                                     "askUserQuestionAutoResolutionEnabled": True,
                                     "proxy": "secret-proxy-never-returned"})
                result = self.execute_preferences(no_tools=no_tools)
                facts = self.preference_facts(result)
                reply = json.loads(self.fake.with_name("runtime-preferences-reply.json").read_text(encoding="utf-8"))
                self.assertEqual(reply, {"memoryEnabled": memory,
                    "nativeSearchEnhancementsEnabled": search and not no_tools,
                    "askUserQuestionAutoResolutionEnabled": False, "modelContextBudgetStrategy": "preflight-v1"})
                self.assertEqual(facts["memoryEnabled"], {"value": memory, "source": "user-settings"})
                self.assertEqual(facts["nativeSearchEnhancementsEnabled"], {
                    "value": search and not no_tools, "configuredValue": search,
                    "source": "user-settings", "restrictedByToolScope": no_tools})
                self.assertNotIn("secret-proxy-never-returned", json.dumps(facts))

    def test_invalid_or_absent_settings_fall_back_without_refusing(self):
        self.settings = self.native_config / ".zcode/v2/setting.json"
        for contents in (None, "invalid JSON", "[]", "null", "{}",
                         '{"memoryEnabled":1,"nativeSearchEnhancementsEnabled":"true"}'):
            with self.subTest(contents=contents):
                if contents is None:
                    self.settings.unlink(missing_ok=True)
                else:
                    self.settings.write_text(contents, encoding="utf-8", newline="\n")
                for no_tools in (False, True):
                    facts = self.preference_facts(self.execute_preferences(no_tools=no_tools))
                    self.assertEqual(facts["memoryEnabled"], {"value": False, "source": "fallback"})
                    self.assertEqual(facts["nativeSearchEnhancementsEnabled"], {
                        "value": not no_tools, "configuredValue": True,
                        "source": "fallback", "restrictedByToolScope": no_tools})
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("fixture denied")):
            values = load_runtime_preferences(dict(os.environ))
        self.assertEqual(values["memoryEnabled"], {"value": False, "source": "fallback"})
        self.assertEqual(values["nativeSearchEnhancementsEnabled"], {"value": True, "source": "fallback"})

    def test_each_key_has_its_own_source_and_only_two_keys_are_projected(self):
        self.write_settings({"memoryEnabled": True, "nativeSearchEnhancementsEnabled": None,
                             "proxy": "secret-proxy-never-returned"})
        values = load_runtime_preferences(dict(os.environ))
        self.assertEqual(values, {"memoryEnabled": {"value": True, "source": "user-settings"},
            "nativeSearchEnhancementsEnabled": {"value": True, "source": "fallback"}})

    def test_preferences_are_read_once_for_all_correction_rounds(self):
        self.write_settings({"memoryEnabled": True, "nativeSearchEnhancementsEnabled": True})
        os.environ["HMB_ZCODE_TEST_CASE"] = "preference-correct"
        request = self.fast_request("Return only one JSON value matching this schema: {}")
        correction = FastCorrection(request.output_schema.value, request.input_text, session_preserved=True)
        with mock.patch.object(native_run, "load_runtime_preferences", wraps=load_runtime_preferences) as read:
            result = native_run.run(request, observer=correction.observer, services=None, cancelled=lambda: False)
        self.assertEqual(read.call_count, 1)
        self.assertEqual(result.value.correction_count, 1)
        # The mock rewrote the file after the first materialization request.
        self.assertFalse(json.loads(self.settings.read_text(encoding="utf-8"))["memoryEnabled"])
        self.assertTrue(self.preference_facts(result)["memoryEnabled"]["value"])
        self.assertTrue(json.loads(self.fake.with_name("runtime-preferences-reply.json").read_text(encoding="utf-8"))["memoryEnabled"])


class FinalMessageUsageTests(NativeRunCase):
    def execute_rounds(self, case):
        os.environ["HMB_ZCODE_TEST_CASE"] = case
        request = self.fast_request("Choose a buddy. Return only one JSON value matching this schema: {}")
        correction = FastCorrection(request.output_schema.value, request.input_text, session_preserved=True)
        return native_run.run(request, observer=correction.observer, services=None, cancelled=lambda: False)

    def test_success_and_format_correction_keep_all_native_usage(self):
        for case, rounds in (("usage-ok", 1), ("usage-correct", 2)):
            with self.subTest(case=case):
                result = self.execute_rounds(case)
                self.assertEqual(result.end.status, "ok", result)
                self.assertEqual(result.usage.value["inputTokens"], 12 * rounds)
                self.assertEqual(result.usage.value["outputTokens"], 3 * rounds)
                self.assertEqual(result.usage.value["cachedInputTokens"], 3 * rounds)
                self.assertEqual(result.usage.value["cacheReadTokens"], 2 * rounds)
                self.assertEqual(result.usage.value["cacheWriteTokens"], rounds)
                self.assertEqual(result.usage.value["completeness"], "complete")

    def test_unresolved_correction_cursor_cannot_repeat_earlier_usage(self):
        result = self.execute_rounds("usage-correct-lost-cursor")
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.correction_count, 1)
        self.assertEqual(result.usage.value["nativeRecords"], 1)
        self.assertEqual(result.usage.value["inputTokens"], 12)
        self.assertEqual(result.usage.value["completeness"], "partial")

    def test_canonical_provider_refusal_keeps_failure_quota_and_usage(self):
        for case, rounds in (("usage-quota", 1), ("usage-projection-quota", 1), ("usage-correct-quota", 2)):
            with self.subTest(case=case):
                result = self.execute_rounds(case)
                self.assertEqual(result.end.reason_code, "native-turn-failed", result)
                self.assertEqual(result.native_error.value["attribution"]["providerErrorCode"], "1310")
                self.assertEqual(result.provider_rejection.value["code"], "quota-exceeded")
                self.assertEqual(result.provider_rejection.value["nativeCode"], "1310")
                self.assertEqual(result.usage.value["inputTokens"], 12 * rounds)
                self.assertNotIn("private-test-secret", str(result.native_error))


if __name__ == "__main__":
    unittest.main()
