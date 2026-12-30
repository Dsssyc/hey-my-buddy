"""Private writable console: origin/session/CSRF checks, allowlist, assets, no leaks.

The tests speak real HTTP to the real loopback server. Only the C-Two transport is
skipped by the in-process board harness; every command reaches the same validated
Python operation the CLI and C-Two use.
"""
from __future__ import annotations

from contextlib import nullcontext
import http.client
import json
import os
import socket
import sys
import threading
import uuid
from support import FIXTURE_NODE_ID
import unittest
from unittest import mock
from pathlib import Path, PureWindowsPath
from urllib.parse import quote, urlsplit

from fake_executable import make_fake_executable
from support import catalog_buddy_id
from support import BoardTestCase, PYTHON_ROOT, macro_summaries
from blackboard.tasks.test_workflow import WorkflowTestCase
from hey_my_buddy.errors import BoardError


BUDDY_ID = catalog_buddy_id("dsh:deepseek-official:deepseek-flash:off")
BUDDY = {
    "buddyId": BUDDY_ID,
    "label": "Flash off",
    "harness": "dsh",
    "provider": "deepseek-official",
    "model": "deepseek-flash",
    "effort": "off",
    "available": True,
    "enabled": True,
    "capabilities": [],
    "contextWindow": 1000000,
    "description": "fixture",
    "source": "manual",
}


def http_call(host: str, port: int, method: str, path: str, *, body=None, headers=None, timeout: float = 10):
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        payload = None
        if body is not None:
            payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        connection.request(method, path, body=payload, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        return response.status, {key.lower(): value for key, value in response.getheaders()}, data
    finally:
        connection.close()


class Browser:
    """A minimal same-origin browser client that keeps the private session cookie."""

    def __init__(self, url: str, *, redeem: bool = True):
        parts = urlsplit(url)
        self.host = parts.hostname or "127.0.0.1"
        self.port = parts.port or 80
        self.prefix = parts.path.rstrip("/")
        self.origin = f"http://{self.host}:{self.port}"
        self.cookie: str | None = None
        self.entry_headers: dict = {}
        if redeem and parts.path.startswith("/launch/"):
            status, self.entry_headers, body = self.call("GET", parts.path)
            assert status == 303, body[:400]
            self.prefix = self.entry_headers["location"].rstrip("/")

    # -- raw ----------------------------------------------------------------
    def call(self, method: str, path: str, *, body=None, headers=None):
        merged = {"Host": f"{self.host}:{self.port}", "Origin": self.origin}
        if self.cookie:
            merged["Cookie"] = self.cookie
        merged.update(headers or {})
        status, response_headers, data = http_call(self.host, self.port, method, path, body=body, headers=merged)
        cookie = response_headers.get("set-cookie")
        if cookie:
            self.cookie = cookie.split(";", 1)[0]
        return status, response_headers, data

    def get(self, path: str = "", *, headers=None):
        return self.call("GET", self.prefix + path, headers=headers)

    def bootstrap(self) -> dict:
        status, _headers, body = self.get("/api/console")
        assert status == 200, body[:400]
        return json.loads(body)

    def command(self, operation: str, params: dict, *, csrf: str | None = None):
        headers = {"Content-Type": "application/json"}
        if csrf is not None:
            headers["X-Hey-My-Buddy-CSRF"] = csrf
        return self.call(
            "POST",
            self.prefix + "/api/command",
            body={"operation": operation, "params": params},
            headers=headers,
        )


def raw_status(browser: Browser, csrf: str, *, extra_headers: str) -> str:
    """Send one raw request (optionally declaring a huge body) and return its status line."""
    with socket.create_connection((browser.host, browser.port), timeout=10) as raw:
        raw.sendall(
            (
                f"POST {browser.prefix}/api/command HTTP/1.1\r\nHost: {browser.host}:{browser.port}\r\n"
                f"Origin: {browser.origin}\r\nCookie: {browser.cookie}\r\nX-Hey-My-Buddy-CSRF: {csrf}\r\n"
                f"{extra_headers}Connection: close\r\n\r\n"
            ).encode()
        )
        chunks = []
        while True:
            chunk = raw.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    return b"".join(chunks).decode(errors="replace").split("\r\n", 1)[0]


class ConsoleTestCase(BoardTestCase):
    # These inherited security cases exercise the optional-login mode. Tests of
    # the default cookie-free mode explicitly opt out of this fixture.
    require_login = True

    def board(self, **options):
        board = super().board(**options)
        if self.require_login:
            from hey_my_buddy.install.launcher import write_private
            settings = {"port": 0, "requireLogin": True, "revision": 0}
            write_private(board.directory / "console-settings.json", settings)
            board.console._settings = settings
            board.console.require_login = True
        return board

    def setUp(self) -> None:
        super().setUp()
        self.catalog_fixture()

    def open_console(self, board, *, assets: bool = False):
        if assets:
            root = board.console.assets_dir
            (root / "assets").mkdir(parents=True, exist_ok=True)
            (root / "index.html").write_text(
                '<!doctype html><html><head><script src="./assets/app.js"></script>'
                '</head><body><div id=root>hey-my-buddy console fixture</div></body></html>', encoding="utf-8", newline="\n"
            )
            (root / "assets" / "app.js").write_text("export const ready = true;\n", encoding="utf-8", newline="\n")
            (root / "assets" / "app.css").write_text("body{color:#20332e}\n", encoding="utf-8", newline="\n")
        stated = board.call("console", {"action": "open"})
        self.assertTrue(stated["url"].startswith("http://127.0.0.1:"))
        self.assertFalse(stated["readOnly"])
        return stated, Browser(stated["url"])


class ConsoleSecurityTests(ConsoleTestCase):
    def test_autostart_requires_current_session_and_csrf(self):
        from hey_my_buddy.install import autostart

        board = self.board()
        opened, browser = self.open_console(board)
        csrf = browser.bootstrap()["csrfToken"]
        unauthenticated = Browser(opened["url"], redeem=False)
        unauthenticated.prefix = browser.prefix
        params = {"enabled": True}
        report = {"supported": True, "enabled": True, "upToDate": True,
                  "mechanism": "launchd", "location": "fixture.plist", "reason": None}
        with mock.patch.object(autostart, "status", return_value=report) as status, \
                mock.patch.object(autostart, "enable", return_value=report) as enable, \
                mock.patch("hey_my_buddy.console.server.call_operation", side_effect=AssertionError("must stay local")):
            self.assertEqual(unauthenticated.get("/api/autostart")[0], 401)
            self.assertEqual(unauthenticated.command("autostart_set", params, csrf=csrf)[0], 401)
            self.assertEqual(browser.command("autostart_set", params)[0], 403)
            self.assertEqual(browser.command("autostart_set", params, csrf="forged")[0], 403)
            status.assert_not_called()
            enable.assert_not_called()
            code, headers, body = browser.get("/api/autostart")
            self.assertEqual((code, headers["cache-control"], json.loads(body)), (200, "no-store", report))
            status.assert_called_once_with(state_dir=board.directory)
            cookie = browser.cookie
            code, _, body = browser.command("autostart_set", params, csrf=csrf)
            self.assertEqual((code, json.loads(body)), (200, {"ok": True, "result": report}))
            self.assertEqual(browser.cookie, cookie)
            enable.assert_called_once_with(state_dir=board.directory, blocking=False)

    def test_autostart_cookie_free_strict_params_and_upgrade_fence(self):
        from hey_my_buddy.install import autostart

        self.require_login = False
        board = self.board()
        _opened, browser = self.open_console(board)
        csrf = browser.bootstrap()["csrfToken"]
        disabled = {"supported": True, "enabled": False, "upToDate": False,
                    "mechanism": "windows-run", "location": "fixture", "reason": None}

        def disable_unlocked(**options):
            self.assertFalse(board.console._lock._is_owned())
            return disabled

        with mock.patch.object(autostart, "status", return_value=disabled) as status, \
                mock.patch.object(autostart, "disable", side_effect=disable_unlocked) as disable, \
                mock.patch.object(autostart, "enable", side_effect=BoardError(
                    "CONFLICT", "An installation is in progress; retry shortly")) as enable:
            code, headers, body = browser.get("/api/autostart")
            self.assertEqual((code, json.loads(body)), (200, disabled))
            self.assertNotIn("set-cookie", headers)
            for params in ({}, {"enabled": 0}, {"enabled": 1}, {"enabled": "true"},
                           {"enabled": True, "extra": False}, [False]):
                with self.subTest(params=params):
                    code, _, body = browser.command("autostart_set", params, csrf=csrf)
                    self.assertEqual((code, json.loads(body)["error"]["code"]), (400, "INVALID_ARGUMENT"))
            disable.assert_not_called()
            enable.assert_not_called()
            code, headers, body = browser.command("autostart_set", {"enabled": False}, csrf=csrf)
            self.assertEqual((code, json.loads(body)["result"]), (200, disabled))
            self.assertNotIn("set-cookie", headers)
            disable.assert_called_once_with(state_dir=board.directory, blocking=False)
            code, _, body = browser.command("autostart_set", {"enabled": True}, csrf=csrf)
            self.assertEqual((code, json.loads(body)["error"]["code"]), (409, "CONFLICT"))
            enable.assert_called_once_with(state_dir=board.directory, blocking=False)
            journal = board.directory / "upgrade.json"
            journal.touch()
            try:
                self.assertEqual(browser.get("/api/autostart")[0], 503)
                code, _, body = browser.command("autostart_set", {"enabled": False}, csrf=csrf)
                self.assertEqual((code, json.loads(body)["error"]["code"]), (503, "UPGRADE_IN_PROGRESS"))
            finally:
                journal.unlink()
            status.assert_called_once()
            disable.assert_called_once()

    def test_inbound_revoke_keeps_relay_peer_while_outbound_remains(self):
        board = self.board()
        peer, peer_board, bridge = (str(uuid.uuid4()) for _ in range(3))
        board.store.pair_node({'nodeId': peer, 'nodeName': 'remote', 'relayRoute': f'hmb-node-{peer}',
                               'token': 'a' * 64, 'peerBoardId': peer_board, 'bridgeId': bridge},
                              {'nodeName': 'remote', 'platform': 'test', 'arch': 'test', 'ledgerId': str(uuid.uuid4())})
        board.service.node = mock.Mock()
        board.service.node.list_inbound_peers.return_value = [{'boardId': peer_board, 'peerNodeId': peer,
                                                               'bridgeId': bridge, 'state': 'active'}]
        board.service.node.revoke_inbound.return_value = {'boardId': peer_board, 'peerNodeId': peer, 'state': 'revoked'}
        board.service.network = mock.Mock()
        board.service.network._network_lock = threading.RLock()
        self.assertEqual(board.call('inbound_revoke', {'boardId': peer_board})['state'], 'revoked')
        board.service.network.bridges.relay_action.assert_not_called()
        board.store.revoke_node(peer)
        self.assertEqual(board.call('inbound_revoke', {'boardId': peer_board})['state'], 'revoked')
        board.service.network.bridges.relay_action.assert_called_once_with(bridge, 'forget_peer', f'hmb-node-{peer}')

    def test_pairing_does_not_block_console_reads(self):
        board = self.board()
        _, browser = self.open_console(board)
        csrf = browser.bootstrap()["csrfToken"]
        entered = threading.Event()
        release = threading.Event()
        replies = []

        def pair(*_args, **_kwargs):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("pairing fixture was not released")
            return {"requestId": "fixture"}

        board.service.network = mock.Mock()
        board.service.network.mesh.pair.side_effect = pair
        board.service.network.network_status.return_value = {
            "configured": False, "running": False, "relayId": None, "bridgeUrl": None,
        }
        thread = threading.Thread(target=lambda: replies.append(
            browser.command("mesh_pair", {"target": "example-node"}, csrf=csrf)), daemon=True)
        thread.start()
        try:
            self.assertTrue(entered.wait(5))
            status, _, body = browser.command("selection_list", {}, csrf=csrf)
            self.assertEqual(status, 200, body)
        finally:
            release.set()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(replies[0][0], 200, replies[0][2])

    def test_console_starts_without_reverse_dns(self):
        board = self.board()
        with mock.patch.object(socket, "getfqdn", side_effect=AssertionError("reverse DNS")):
            _stated, browser = self.open_console(board)
            self.assertEqual(board.console._server.server_name, "127.0.0.1")
            self.assertEqual(board.console._server.server_port, browser.port)
            self.assertIn("csrfToken", browser.bootstrap())

    def test_reminder_threshold_requires_console_authority_and_updates_the_snapshot(self):
        board = self.board()
        _stated, browser = self.open_console(board)
        snapshot = browser.bootstrap()
        self.assertEqual(snapshot["reminderSettings"]["silenceSeconds"], 900)
        with self.assertRaises(BoardError) as refused:
            board.call("reminder_settings_set", {"silenceSeconds": 1200})
        self.assertEqual(refused.exception.code, "UNAUTHORIZED")
        csrf = snapshot["csrfToken"]
        status, _headers, body = browser.command("reminder_settings_set", {"silenceSeconds": 0}, csrf=csrf)
        self.assertEqual(status, 400, body)
        for invalid in ({"silenceSeconds": True}, {"silenceSeconds": 1200, "unexpected": 1}):
            status, _headers, body = browser.command("reminder_settings_set", invalid, csrf=csrf)
            self.assertEqual(status, 400, body)
        status, _headers, body = browser.command("reminder_settings_set", {"silenceSeconds": 1200}, csrf=csrf)
        self.assertEqual(status, 200, body)
        changed = json.loads(body)["result"]
        self.assertEqual((changed["silenceSeconds"], changed["revision"]), (1200, 2))
        self.assertEqual(browser.bootstrap()["reminderSettings"], changed)
        events = board.call("events_read", {"after": snapshot["eventCursor"]})["events"]
        self.assertEqual([event["kind"] for event in events], ["reminder.settings_changed"])
        status, _headers, body = browser.command("reminder_settings_set", {"silenceSeconds": 1200}, csrf=csrf)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["result"], changed)
        self.assertEqual(board.call("events_read", {"after": snapshot["eventCursor"]})["events"], events)

    def test_snapshot_uses_the_service_startup_runtime_identity_without_resolving_runtime(self):
        from hey_my_buddy.install import runtime

        identity = "runtime:service-startup-fixture"
        with mock.patch.object(runtime, "resolve_runtime", side_effect=AssertionError("console resolved runtime")):
            board = self.board(runtime_identity=identity)
            _stated, browser = self.open_console(board)
            self.assertEqual(board.control["runtime"], identity)
            self.assertEqual(browser.bootstrap()["runtimeIdentity"], identity)
            # A later runtime selection cannot change the running console's identity.
            board.control["runtime"] = "runtime:later-selection"
            self.assertEqual(browser.bootstrap()["runtimeIdentity"], identity)

    def test_bootstrap_is_the_snapshot_object_and_sets_a_private_session(self):
        board = self.board()
        _stated, browser = self.open_console(board)
        status, headers, body = browser.get("/api/console")
        self.assertEqual(status, 200)
        snapshot = json.loads(body)
        self.assertEqual(sorted(snapshot), sorted(["consoleSession", "consoleAccess", "concurrencyGroups", "coolingGroups", "standaloneCooling", "reminderSettings", "harnesses", "harnessesByNode", "bridges", "csrfToken", "runtimeIdentity", "eventCursor", "executionNodes", "configuration", "buddies", "routingHealth", "unavailableBuddyCount", "models", "modelCorrespondences", "preferences", "decisions", "tasks", "capabilities", "maintenance", "domainNodes", "kindEvaluations"]))
        self.assertEqual(snapshot["runtimeIdentity"], board.control["runtime"])
        self.assertEqual(snapshot["reminderSettings"]["silenceSeconds"], 900)
        self.assertEqual(snapshot["routingHealth"], board.call("health", {})["routingHealth"])
        self.assertEqual(snapshot["routingHealth"]["sampleCount"], 0)
        self.assertTrue(snapshot["csrfToken"])
        self.assertIn("httponly", browser.entry_headers["set-cookie"].lower())
        self.assertIn("samesite=strict", browser.entry_headers["set-cookie"].lower())
        self.assertIn("Max-Age=34560000", headers["set-cookie"])
        # Read routes keep one private browser copy that must always revalidate:
        # the marker check happens on the server before any 304 leaves it.
        self.assertEqual(headers["cache-control"], "private, max-age=0, must-revalidate")
        self.assertEqual(headers["vary"], "Accept-Encoding")
        self.assertTrue(headers["etag"].startswith('"'))
        self.assertIn("content-security-policy", headers)
        self.assertNotIn("access-control-allow-origin", headers)
        self.assertNotIn(board.service.token, body.decode())
        # A second read reuses the same session without rotating it.
        status, headers, _body = browser.get("/api/console")
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=34560000", headers["set-cookie"])
        # The console is a GET-only read surface for the snapshot and never a writer.
        self.assertEqual(board.store.count_tasks(), 0)

    def test_writes_require_session_csrf_and_exact_origin(self):
        board = self.board()
        _stated, browser = self.open_console(board)
        snapshot = browser.bootstrap()
        csrf = snapshot["csrfToken"]
        body = {"operation": "user_policy_publish", "params": {"commandId": "w1", "buddySettings": []}}

        # No session cookie at all.
        status, _headers, data = http_call(
            browser.host,
            browser.port,
            "POST",
            browser.prefix + "/api/command",
            body=body,
            headers={"Host": f"{browser.host}:{browser.port}", "Origin": browser.origin, "X-Hey-My-Buddy-CSRF": csrf},
        )
        self.assertEqual(status, 401, data)
        # Session cookie but no CSRF header.
        status, _headers, _data = browser.call("POST", browser.prefix + "/api/command", body=body)
        self.assertEqual(status, 403)
        # CSRF header but a forged session cookie.
        status, _headers, _data = browser.call(
            "POST",
            browser.prefix + "/api/command",
            body=body,
            headers={"Cookie": "hey_my_buddy_console_session=forged", "X-Hey-My-Buddy-CSRF": csrf},
        )
        self.assertEqual(status, 401)
        # Wrong CSRF value.
        status, _headers, _data = browser.call(
            "POST", browser.prefix + "/api/command", body=body, headers={"X-Hey-My-Buddy-CSRF": "nope"}
        )
        self.assertEqual(status, 403)
        self.assertEqual(browser.bootstrap()["configuration"], snapshot["configuration"])

    def test_refused_write_preserves_the_auth_reply_while_the_body_is_arriving(self):
        from hey_my_buddy.console.server import MAX_BODY_BYTES

        board = self.board()
        _stated, browser = self.open_console(board)
        csrf = browser.bootstrap()["csrfToken"]
        path = browser.prefix + "/api/command"
        accepted = json.dumps({"operation": "reminder_settings_set", "params": {"silenceSeconds": 900}}).encode()
        for method, status, code in (("POST", 401, "CONSOLE_SESSION_EXPIRED"),
                                     ("PUT", 405, "METHOD_NOT_FOUND"), ("DELETE", 405, "METHOD_NOT_FOUND")):
            with self.subTest(method=method), socket.create_connection((browser.host, browser.port), timeout=10) as raw:
                # Consume a valid body first, then refuse the next request on
                # this connection before its body has been sent.
                raw.sendall((f"POST {path} HTTP/1.1\r\nHost: {browser.host}:{browser.port}\r\n"
                             f"Origin: {browser.origin}\r\nCookie: {browser.cookie}\r\n"
                             f"X-Hey-My-Buddy-CSRF: {csrf}\r\nContent-Length: {len(accepted)}\r\n\r\n").encode() + accepted)
                response = http.client.HTTPResponse(raw)
                response.begin()
                self.assertEqual(response.status, 200, response.read())
                raw.sendall((f"{method} {path} HTTP/1.1\r\nHost: {browser.host}:{browser.port}\r\n"
                             f"Content-Length: {MAX_BODY_BYTES}\r\n\r\n").encode())
                response = http.client.HTTPResponse(raw)
                response.begin()
                self.assertEqual(response.status, status)
                self.assertEqual(response.getheader("Connection"), "close")
                self.assertEqual(json.loads(response.read())["error"]["code"], code)
                raw.sendall(b"x" * MAX_BODY_BYTES)
                self.assertEqual(raw.recv(1), b"")
        self.assertEqual(board.store.count_tasks(), 0)

    def test_foreign_origin_host_and_cross_site_requests_are_refused(self):
        board = self.board()
        _stated, browser = self.open_console(board)
        snapshot = browser.bootstrap()
        csrf = snapshot["csrfToken"]
        body = {"operation": "model_catalog_refresh", "params": {}}
        good_headers = {"X-Hey-My-Buddy-CSRF": csrf, "Content-Type": "application/json"}

        status, _h, _d = browser.call(
            "POST", browser.prefix + "/api/command", body=body, headers={**good_headers, "Origin": "http://evil.example"}
        )
        self.assertEqual(status, 403)
        status, _h, _d = browser.call(
            "POST",
            browser.prefix + "/api/command",
            body=body,
            headers={**good_headers, "Host": "localhost:1"},
        )
        self.assertEqual(status, 403)
        status, _h, _d = browser.call(
            "POST",
            browser.prefix + "/api/command",
            body=body,
            headers={**good_headers, "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(status, 403)
        # Reads are refused for a foreign origin too, and never answer with CORS.
        status, headers, _d = browser.get("/api/console", headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        self.assertNotIn("access-control-allow-origin", headers)
        # A valid same-origin write succeeds and returns the command envelope.
        status, _h, data = browser.call("POST", browser.prefix + "/api/command", body=body, headers=good_headers)
        self.assertEqual(status, 200, data)
        self.assertTrue(json.loads(data)["ok"])

    def test_command_allowlist_and_bounded_bodies(self):
        board = self.board()
        _stated, browser = self.open_console(board)
        snapshot = browser.bootstrap()
        csrf = snapshot["csrfToken"]
        for operation in ("dispatch", "store.task_cancel", "_receipt", "console_snapshot", "unknown_operation", "task_retry", "task_acknowledge",
                          "workflow_submit", "workflow_decide", "workflow_continue", "workflow_takeover",
                          "workflow_interrupt", "workflow_accept", "workflow_cancel", "workflow_reclaim",
                          "workflow_acknowledge", "workflow_scope_amend",
                          "workflow_workspace_resolve", "workflow_integration_record", "workspace_cleanup_plan",
                          "workspace_cleanup_apply", "workflow_suggest"):
            status, _h, data = browser.command(operation, {}, csrf=csrf)
            self.assertEqual(status, 404, operation)
            self.assertEqual(json.loads(data)["error"]["code"], "METHOD_NOT_FOUND")
        # Unknown extra fields are rejected rather than ignored.
        status, _h, data = browser.call(
            "POST",
            browser.prefix + "/api/command",
            body={"operation": "task_list", "params": {}, "nonsense": 1},
            headers={"X-Hey-My-Buddy-CSRF": csrf},
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(data)["error"]["code"], "INVALID_ARGUMENT")
        # A missing Content-Length, an empty body and an oversized body are all refused
        # before any command reaches the service.
        self.assertIn("411", raw_status(browser, csrf, extra_headers=""))
        self.assertIn("413", raw_status(browser, csrf, extra_headers="Content-Length: 1048577\r\n"))
        status, _h, _data = browser.call(
            "POST", browser.prefix + "/api/command", body=b"", headers={"X-Hey-My-Buddy-CSRF": csrf}
        )
        self.assertEqual(status, 413)
        # A real oversized body is refused before any of it is parsed. The server may
        # close the connection while the client is still sending, which is the same
        # refusal observed as a reset instead of a response.
        try:
            status, _h, _data = browser.call(
                "POST",
                browser.prefix + "/api/command",
                body=b"x" * (1024 * 1024 + 1),
                headers={"X-Hey-My-Buddy-CSRF": csrf, "Content-Type": "application/json"},
            )
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            status = 413
        self.assertEqual(status, 413)

    def test_console_renames_the_local_execution_node(self):
        board = self.board()
        _, browser = self.open_console(board)
        snapshot = browser.bootstrap()
        node, = snapshot["executionNodes"]
        self.assertTrue(node["isLocal"])
        self.assertRegex(node["nodeName"], r"^(mac|win|linux|node)-[0-9a-f]{4}$")
        self.assertEqual((node["userAlias"], node["alias"]), ("local", "local"))
        self.assertEqual((node["accountScope"], node["peerBoardId"]), ("shared", None))
        status, _headers, data = browser.command(
            "node_rename",
            {"nodeId": node["nodeId"], "nodeAlias": "Workshop"},
            csrf=snapshot["csrfToken"],
        )
        self.assertEqual(status, 200, data)
        self.assertEqual(json.loads(data)["result"]["alias"], "Workshop")
        renamed, = browser.bootstrap()["executionNodes"]
        self.assertEqual((renamed["nodeId"], renamed["nodeName"], renamed["userAlias"], renamed["alias"], renamed["isLocal"]),
                         (node["nodeId"], node["nodeName"], "Workshop", "Workshop", True))

    def test_node_management_keeps_pairing_credentials_private(self):
        board = self.board()
        _, browser = self.open_console(board)
        snapshot = browser.bootstrap()
        csrf = snapshot["csrfToken"]
        from hey_my_buddy.blackboard.store.db import board_id as read_board_id
        with board.store.db.read() as db:
            board_id = read_board_id(db)
        self.assertEqual(snapshot["bridges"], [])
        token = "a" * 64
        node_id = "00000000-0000-4000-8000-000000000099"
        peer_board_id = "00000000-0000-4000-8000-000000000097"
        route = f"hmb-node-{node_id}"
        bridge_id = "00000000-0000-4000-8000-000000000095"
        status = {"boardId": board_id, "bridges": [{"bridgeId": bridge_id, "label": None,
                  "configured": True, "state": "online", "relayId": "fixture-relay",
                  "bridgeUrl": "https://identity:private@bridge.synthetic.invalid:443/path?query=private",
                  "seedUrl": None, "peers": [{"token": token}], "lastError": None}]}
        offline = {"boardId": board_id, "bridges": []}
        board.service.network = mock.Mock(
            network_status=lambda: status,
            configure_network=mock.Mock(return_value=offline),
        )
        board.service.network._network_lock = threading.RLock()
        board.service.network.bridges.select.return_value = bridge_id
        board.service.network.bridges.pin.return_value = nullcontext()
        board.service.nodes = mock.Mock()
        candidate = board.service.nodes.candidate.return_value
        candidate.call.return_value = {"ledgerId": "00000000-0000-4000-8000-000000000098",
                                       "nodeName": "Remote host", "platform": "Windows", "arch": "AMD64",
                                       "nodeBoardId": peer_board_id}
        params = {"nodeId": node_id, "nodeName": "Remote host", "nodeAlias": "Windows lab", "relayRoute": route,
                  "token": token, "accountScope": "separate", "peerBoardId": peer_board_id}
        rejected, _, _ = browser.command("node_pair", params, csrf="invalid")
        self.assertEqual(rejected, 403)
        board.service.nodes.candidate.assert_not_called()
        with mock.patch.object(candidate, "call", side_effect=BoardError("NODE_UNPAIRED", token)):
            rejected, _, body = browser.command("node_pair", params, csrf=csrf)
            self.assertNotEqual(rejected, 200)
            self.assertNotIn(token.encode(), body)
        wrong_board = candidate.call.return_value | {"nodeBoardId": "00000000-0000-4000-8000-000000000096"}
        with mock.patch.object(candidate, "call", return_value=wrong_board):
            rejected, _, body = browser.command("node_pair", params, csrf=csrf)
            self.assertEqual(rejected, 400, body)
            self.assertNotIn(token.encode(), body)
            self.assertEqual(len(board.store.list_nodes()), 1)
        accepted, _, body = browser.command("node_pair", params, csrf=csrf)
        self.assertEqual(accepted, 200, body)
        self.assertNotIn(token.encode(), body)
        board.service.nodes.candidate.assert_called_with(node_id, route, token, bridge_id=bridge_id)
        candidate.client.close.assert_called()
        paired = browser.bootstrap()
        self.assertNotIn(token, json.dumps(paired))
        local, remote = paired["executionNodes"]
        self.assertEqual((remote["nodeId"], remote["trustState"], remote["relayRoute"]), (node_id, "active", route))
        self.assertEqual((remote["accountScope"], remote["peerBoardId"]), ("separate", peer_board_id))
        self.assertEqual(paired["harnessesByNode"][local["nodeId"]], paired["harnesses"])
        self.assertIn(node_id, paired["harnessesByNode"])

        public = {"bridgeId": bridge_id, "label": None, "configured": True, "state": "online",
                  "relayId": "fixture-relay", "bridgeUrl": "https://bridge.synthetic.invalid:443",
                  "seedUrl": None, "peers": [{"relayId": None, "nodeId": None, "status": None,
                                                "routeCount": 0, "selectedPath": None}], "lastError": None}
        self.assertEqual(paired["bridges"], [public])
        for operation in ("node_list",):
            with self.subTest(operation=operation):
                accepted, _, body = browser.command(operation, {}, csrf=csrf)
                self.assertEqual(accepted, 200, body)
                self.assertNotIn(token.encode(), body)
                reply = json.loads(body)["result"]
                self.assertEqual(reply["bridges"], [public])
        accepted, _, body = browser.command("mesh_configure", {"action": "rename", "bridgeId": bridge_id, "label": "Singapore"}, csrf=csrf)
        self.assertEqual(accepted, 200, body)
        board.service.network.configure_network.assert_called_once_with(
            {"action": "rename", "bridgeId": bridge_id, "label": "Singapore"})
        board.service.network.configure_network.reset_mock()
        accepted, _, body = browser.command("mesh_configure", {"action": "remove", "bridgeId": bridge_id}, csrf=csrf)
        self.assertEqual(accepted, 200, body)
        self.assertNotIn(token.encode(), body)
        self.assertEqual(json.loads(body)["result"], offline)
        board.service.network.configure_network.assert_called_once_with({"action": "remove", "bridgeId": bridge_id})
        refused, _, _ = browser.command("node_network", {}, csrf=csrf)
        self.assertEqual(refused, 404)
        refused, _, _ = browser.command("node_stop", {"nodeId": local["nodeId"], "requireIdle": True}, csrf=csrf)
        self.assertEqual(refused, 404)
        refused, _, _ = browser.command("node_stop", {"nodeId": node_id, "requireIdle": True}, csrf=csrf)
        self.assertEqual(refused, 404)
        board.service.node = mock.Mock(
            list_inbound_peers=mock.Mock(return_value=[{"boardId": peer_board_id, "peerNodeId": node_id, "state": "active"}]),
        )
        accepted, _, body = browser.command("node_revoke", {"nodeId": node_id}, csrf=csrf)
        self.assertEqual(accepted, 200, body)
        board.service.node.revoke_inbound.assert_called_once_with(peer_board_id)
        revoked = browser.bootstrap()
        self.assertEqual([node["nodeId"] for node in revoked["executionNodes"]], [local["nodeId"]])
        self.assertNotIn(node_id, revoked["harnessesByNode"])
        self.assertNotIn(token, json.dumps(board.store.events_read({"after": 0})))
        with board.store.db.read() as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM execution_nodes WHERE node_id=?", (node_id,)).fetchone())

    def test_commands_use_the_same_validated_operations(self):
        board = self.board()
        submitted = board.submit_execution(**{
                "requestId": "console-task",
                "task": "keep working",
                "cwd": str(self.workdir()),
                "adapter": "command",
                "argv": ["/bin/echo", "hi"], "expectedSeconds": 1800,
            })
        run_id = submitted["task"]["runId"]
        _, browser = self.open_console(board)
        csrf = browser.bootstrap()["csrfToken"]
        board.call("model_catalog_refresh", {})
        buddy = next(p for p in browser.bootstrap()["buddies"] if p["buddyId"] == BUDDY_ID)
        model_service = {key: buddy[key] for key in ("harness", "provider", "model")}
        status, _h, data = browser.command("task_cancel", {"runId": run_id, 'note': "console operator"}, csrf=csrf)
        self.assertEqual(status, 403, data)
        self.assertEqual(json.loads(data)["error"]["code"], "FORBIDDEN")
        self.assertEqual(board.call("task_get", {"runId": run_id})["task"]["state"], "queued")
        # A publish through the browser is the same operation the CLI uses: it is
        # validated and persisted exactly once.
        status, _h, data = browser.command(
            "user_policy_publish",
            {
                "commandId": "browser-publish",
                "buddySettings": [{"buddyId": BUDDY_ID, "enabled": True}],
                "modelServiceConcurrency": [{"nodeId": FIXTURE_NODE_ID, **model_service, "limit": 4}],
            },
            csrf=csrf,
        )
        self.assertEqual(status, 200, data)
        result = json.loads(data)["result"]
        self.assertTrue(result["published"])
        self.assertTrue(next(p for p in browser.bootstrap()["buddies"] if p["buddyId"] == BUDDY_ID)["enabled"])
        status, _headers, data = browser.get("/api/console")
        self.assertEqual(status, 200)
        group = next(group for group in json.loads(data)["concurrencyGroups"] if
                     any(all(member[key] == value for key, value in model_service.items()) for member in group["members"]))
        self.assertEqual((group["limit"], group["effectiveLimit"], group["active"]), (4, 4, 0))
        self.assertEqual(group["members"], [{"nodeId": FIXTURE_NODE_ID, "nodeAlias": "local",
                                            **model_service, "enabledEffortCount": 1}])
        # Invalid input is a safe 4xx envelope, never a traceback.
        status, _h, data = browser.command("macro_task_pause", {"macroTaskId": "run:" + run_id, "commandId": "invalid-stop", "nonsense": True}, csrf=csrf)
        self.assertEqual(status, 400, data)
        payload = json.loads(data)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "INVALID_ARGUMENT")
        self.assertNotIn("Traceback", data.decode())
        # Snapshot reads expose no control or session secrets.
        snapshot = browser.bootstrap()
        encoded = json.dumps(snapshot)
        self.assertNotIn("test-token", encoded)
        def keys(value):
            if isinstance(value, dict):
                for key, child in value.items():
                    yield key.lower()
                    yield from keys(child)
            elif isinstance(value, list):
                for child in value:
                    yield from keys(child)
        # tokenUsage/inputTokens are public counters, not credential fields.
        self.assertFalse(set(keys(snapshot)) & {"token", "writertoken", "controltoken", "servicetoken", "agentcredential", "accesstoken"})

    def test_browser_reads_decisions_but_cannot_initiate_selection(self):
        """Selection starts through delegation; the console reads its records."""
        board = self.board()
        _stated, browser = self.open_console(board)
        csrf = browser.bootstrap()["csrfToken"]
        created = board.store.decisions.request_select({"requestId": "host-pick", "task": "inspect routing",
                                                        "expectedSeconds": 1800})
        status, _headers, data = browser.command(
            "selection_get", {"decisionId": created["decisionId"]}, csrf=csrf
        )
        self.assertEqual(status, 200, data)
        self.assertEqual(json.loads(data)["result"]["decision"],
                         board.call("selection_get", {"decisionId": created["decisionId"]})["decision"])
        before_tasks = board.store.count_tasks()
        with board.store.db.read() as connection:
            before_events = connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        for operation in ("selection_request",):
            with self.subTest(operation=operation):
                status, _headers, data = browser.command(operation, {"requestId": "not-authorized"}, csrf=csrf)
                self.assertEqual(status, 404, data)
                self.assertEqual(json.loads(data)["error"]["code"], "METHOD_NOT_FOUND")
        self.assertEqual(board.store.count_tasks(), before_tasks)
        with board.store.db.read() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM events").fetchone()[0], before_events)
        _stated, browser = self.open_console(board)
        from hey_my_buddy.blackboard.catalog import catalog

        original = catalog.discover
        catalog.discover = lambda: (_ for _ in ()).throw(AssertionError("GET must not discover models"))
        try:
            snapshot = browser.bootstrap()
            self.assertNotIn("tableRevision", snapshot)
        finally:
            catalog.discover = original


    def test_task_detail_route_returns_the_existing_view(self):
        board = self.board()
        submitted = board.submit_execution(**{
                "requestId": "detail-task",
                "task": "produce a detail view",
                "cwd": str(self.workdir()),
                "adapter": "command",
                "argv": ["/bin/echo", "detail"], "expectedSeconds": 1800,
            })
        run_id = submitted["task"]["runId"]
        from admission import admit_execution
        client = board.client()
        claim = admit_execution(client, "n" * 32, task_id=run_id)["claim"]
        client.submit_result(
            claim["attempt"]["attemptId"],
            claim["attempt"]["generation"],
            "n" * 32,
            {"status": "ok", "result": {"finalText": "detail"}, "shutdownConfirmed": True, "exitCode": 0},
        )
        _stated, browser = self.open_console(board)
        status, headers, body = browser.get(f"/api/tasks/{run_id}")
        self.assertEqual(status, 200, body[:300])
        self.assertIn("application/json", headers["content-type"])
        view = json.loads(body)
        self.assertEqual(view["runId"], run_id)
        self.assertEqual(view["state"], "completed")
        self.assertEqual(view["result"]["finalText"], "detail")
        self.assertEqual(view["resultMeta"]["status"], "ok")
        self.assertEqual(view["spec"]["adapter"], "command")
        # Unknown or crafted identities are a plain 404, never a lookup path.
        self.assertEqual(browser.get("/api/tasks/does-not-exist")[0], 404)
        self.assertEqual(browser.get("/api/tasks/..%2f..%2fcontrol.json")[0], 404)
        self.assertEqual(browser.get("/api/tasks/" + "x" * 200)[0], 404)
        self.assertEqual(browser.get("/api/tasks")[0], 404)



class ConsoleAssetTests(ConsoleTestCase):
    def test_missing_build_is_an_honest_setup_page_but_the_api_works(self):
        board = self.board()
        _stated, browser = self.open_console(board, assets=False)
        status, headers, body = browser.get("/")
        self.assertEqual(status, 503)
        text = body.decode()
        self.assertIn("Console assets are not built", text)
        self.assertIn("/api/console", text)
        self.assertIn("assets/index.html", text)
        self.assertIn("text/html", headers["content-type"])
        # The JSON API is still available without a frontend build.
        snapshot = browser.bootstrap()
        self.assertNotIn("gate", snapshot)
        self.assertFalse(snapshot["capabilities"]["consoleAssets"])

    def test_connection_abort_during_response_uses_only_connection_error_handling(self):
        from hey_my_buddy.console.server import _ConsoleHTTPServer
        board = self.board()
        handler = object.__new__(board.console._handler())
        for error in (BrokenPipeError(), ConnectionResetError(), ConnectionAbortedError(), TimeoutError()):
            with self.subTest(error=type(error).__name__):
                handler._error = mock.Mock()
                handler._send = mock.Mock(side_effect=error)
                with self.assertNoLogs("hey_my_buddy.console.server", level="ERROR"):
                    try:
                        handler._handle_request(lambda: handler._send(200, b"{}", "application/json"))
                    except type(error) as caught:
                        self.assertIs(caught, error)
                        _ConsoleHTTPServer.handle_error(None, None, None)
                    else:
                        self.fail("connection error was swallowed by the request wrapper")
                handler._error.assert_not_called()
                handler._send.assert_called_once()

    def test_asset_request_paths_are_rejected_before_filesystem_access(self):
        board = self.board()
        handler = object.__new__(board.console._handler())
        windows_root = PureWindowsPath("C:/console/assets")
        windows_paths = (
            PureWindowsPath(r"nested\file.js"),
            PureWindowsPath(r"\rooted\x"),
            PureWindowsPath(r"\\host\share\x"),
            PureWindowsPath("D:/outside/x"),
            PureWindowsPath("D:relative"),
        )
        # Pure Windows joins show that UNC/rooted/drive forms can escape the root.
        for path in windows_paths[1:]:
            self.assertFalse((windows_root / path).is_relative_to(windows_root))
        requests = ["/" + quote(str(path), safe="") for path in windows_paths]
        requests += ["/assets//x", "/assets/%2E/x", "/assets/%2E%2E/x", "/assets/x%00.js"]
        for request in requests:
            with self.subTest(request=request):
                handler.path = request
                handler._error = mock.Mock()
                handler._page = mock.Mock()
                with mock.patch.object(Path, "resolve", side_effect=AssertionError("filesystem resolve")), \
                     mock.patch.object(Path, "stat", side_effect=AssertionError("filesystem stat")), \
                     mock.patch.object(Path, "is_file", side_effect=AssertionError("filesystem is_file")):
                    handler._asset(handler._path())
                handler._error.assert_called_once_with(404, "NOT_FOUND", "Not found")
                handler._page.assert_not_called()

    def test_route_failures_are_logged_once_without_private_paths_in_response(self):
        from unittest import mock
        board = self.board()
        _, browser = self.open_console(board, assets=True)
        csrf = browser.bootstrap()["csrfToken"]
        cases = (
            ("hey_my_buddy.console.server.Console.read_snapshot", "/api/console", False),
            ("hey_my_buddy.console.version_info.version_info", "/api/runtime-version", False),
            ("hey_my_buddy.console.server.call_operation", "/api/macro-tasks", False),
            ("hey_my_buddy.console.server.call_operation", "/api/tasks/unknown", False),
            ("hey_my_buddy.console.server.session_content.read", "/api/tasks/task/attempts/attempt/session", False),
            ("hey_my_buddy.console.server.Console.command", "/api/command", True),
        )
        for target, route, command in cases:
            with self.subTest(route=route), mock.patch(target, side_effect=RuntimeError("private/path/secret")):
                with self.assertLogs("hey_my_buddy.console.server", level="ERROR") as recorded:
                    status, _, body = (browser.command("selection_list", {}, csrf=csrf)
                                       if command else browser.get(route))
                self.assertEqual(status, 500)
                self.assertEqual(json.loads(body)["error"]["code"], "INTERNAL_ERROR")
                self.assertNotIn(b"private/path/secret", body)
                self.assertNotIn(b"Traceback", body)
                self.assertEqual(len(recorded.records), 1)
                self.assertIn("private/path/secret", recorded.output[0])

    def test_assets_are_served_with_headers_and_traversal_is_refused(self):
        board = self.board()
        (self.directory / "outside.txt").write_text("not an asset", encoding="utf-8", newline="\n")
        _, browser = self.open_console(board, assets=True)
        status, headers, body = browser.get("/")
        self.assertEqual(status, 200)
        self.assertIn("hey-my-buddy console fixture", body.decode())
        self.assertEqual(headers["cache-control"], "no-cache")
        status, headers, body = browser.get("/assets/app.js")
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("text/javascript"))
        self.assertIn("immutable", headers["cache-control"])
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertIn("default-src 'none'", headers["content-security-policy"])
        self.assertEqual(body.decode().strip(), "export const ready = true;")
        status, headers, _body = browser.get("/assets/app.css")
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("text/css"))
        # Directory listings and files outside the asset root are not reachable.
        self.assertEqual(browser.get("/assets/")[0], 404)
        self.assertEqual(browser.get("/assets")[0], 404)
        self.assertEqual(browser.get("/outside.txt")[0], 404)
        arbitrary = board.console.assets_dir / "assets" / "built.extra"
        arbitrary.write_bytes(b"built asset")
        status, headers, body = browser.get("/assets/built.extra")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "application/octet-stream")
        self.assertEqual(body, b"built asset")
        # Traversal, encoded traversal and paths outside the root are refused.
        for path in (
            "/../outside.txt",
            "/%2e%2e/outside.txt",
            "/assets/../../outside.txt",
            "/assets/%2e%2e/%2e%2e/outside.txt",
            "/assets//etc/passwd",
            "/assets/app.js%00.txt",
            "/..%2foutside.txt",
        ):
            status, _headers, _body = browser.get(path)
            self.assertEqual(status, 404, path)
        # An extension-less navigation path serves the single page document.
        status, headers, body = browser.get("/evaluation/table")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["content-type"])
        self.assertIn("hey-my-buddy console fixture", body.decode())

    def test_console_close_and_reopen_requires_cookie_at_stable_path(self):
        board = self.board()
        stated, browser = self.open_console(board)
        old_prefix = browser.prefix
        board.call("console", {"action": "close"})
        status = board.call("console", {"action": "status"})
        self.assertFalse(status["running"])
        # A fresh ticket does not make the stable URL public.
        reopened = board.call("console", {"action": "open"})
        self.assertNotEqual(reopened["url"], stated["url"])
        new_parts = urlsplit(reopened["url"])
        status, _headers, _body = http_call(
            new_parts.hostname,
            new_parts.port,
            "GET",
            old_prefix + "/api/console",
            headers={"Host": f"{new_parts.hostname}:{new_parts.port}"},
        )
        self.assertEqual(status, 401)


class ConsoleDaemonTests(ConsoleTestCase):
    def test_r05_private_daemon_reads_owned_catalog_without_native_discovery(self):
        """A missing catalog must trip a recording, model-free native decoy."""
        guard = self.directory / "discovery-guard"
        guard.mkdir(mode=0o700)
        trace = self.directory / "native-cli-calls.jsonl"
        decoy = make_fake_executable(guard, "reject-native", source=(
            "import json, sys\n"
            f"with open({str(trace)!r}, 'a') as stream:\n"
            "    stream.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "raise SystemExit(86)\n"))
        # Discovery ignores HOME when resolving system account homes. Intercept
        # its entry before it can inspect any installed CLI or account metadata.
        # The decoy still executes and records the harness that tried discovery.
        (guard / "sitecustomize.py").write_text(
            "import subprocess\n"
            "from hey_my_buddy import harness_locations\n"
            "def reject(harness, **kwargs):\n"
            f"    subprocess.run([{str(decoy)!r}, harness], check=False)\n"
            "    raise RuntimeError('R-05: native discovery reached the rejecting CLI')\n"
            "harness_locations.candidate_snapshot = reject\n", encoding="utf-8", newline="\n"
        )
        environment = self.child_environment({
            "PYTHONPATH": os.pathsep.join((str(guard), str(PYTHON_ROOT), os.environ.get("PYTHONPATH", ""))),
            **{f"HMB_{name}_CLI": str(decoy) for name in ("CLAUDE", "CODEX", "DSH", "ZCODE")},
        })
        private_home = Path(environment["HOME"])
        git_config = private_home / ".gitconfig"
        # The fixture writes this before startup; the service must leave it alone.
        git_config_before = git_config.read_bytes()
        payload = json.loads(self._catalog_fixture_path.read_text(encoding="utf-8"))
        model = payload["providers"][0]["models"][0]
        model["id"] = "r05-first-private-model"
        fixture = self.catalog_fixture(payload)
        try:
            with self.daemon(env=environment):
                code, health = self.cli("health", env=environment)
                self.assertEqual(code, 0, health)
                self.assertEqual(Path(health["stateDir"]), self.directory)
                code, capabilities = self.cli("harnesses", "{}", env=environment)
                self.assertEqual(code, 0, capabilities)
                self.assertFalse(trace.exists(), trace.read_text(encoding="utf-8") if trace.exists() else "")
                code, opened = self.cli("console", json.dumps({"action": "open", "browser": False}), env=environment)
                self.assertEqual(code, 0, opened)
                browser = Browser(opened["url"])
                csrf = browser.bootstrap()["csrfToken"]
                status, _headers, body = browser.command(
                    "model_catalog_refresh", {}, csrf=csrf,
                )
                self.assertEqual(status, 200, body)
                self.assertFalse(trace.exists(), trace.read_text(encoding="utf-8") if trace.exists() else "")
                refreshed = json.loads(body)["result"]["catalog"]
                self.assertEqual(refreshed["source"], "current-native-observations", "R-05: current catalog projection")
                self.assertEqual({item['id'] for item in refreshed['providers'][0]['models']}, {item['id'] for item in payload['providers'][0]['models']}, 'R-05: private fixture content')
                # Re-read changed file contents through the console service boundary;
                # a cached constant or a different fixture cannot satisfy this check.
                model["id"] = "r05-second-private-model"
                fixture.write_text(json.dumps(payload), encoding="utf-8", newline="\n")
                status, _headers, body = browser.command(
                    "model_catalog_refresh", {}, csrf=csrf,
                )
                self.assertEqual(status, 200, body)
                refreshed = json.loads(body)["result"]
                self.assertFalse(trace.exists(), trace.read_text(encoding="utf-8") if trace.exists() else "")
                self.assertEqual(refreshed["catalog"]["source"], "current-native-observations", "R-05: current catalog projection after rewrite")
                self.assertEqual({item['id'] for item in refreshed['catalog']['providers'][0]['models']}, {item['id'] for item in payload['providers'][0]['models']}, 'R-05: private fixture content after rewrite')
                self.assertIn(model["id"], {buddy["model"] for buddy in browser.bootstrap()["buddies"]})
        finally:
            # CLI, HTTP and bootstrap failures must still identify a discovery
            # attempt before the generic transport/status assertion can hide it.
            self.assertFalse(
                trace.exists(),
                "R-05: attempted native discovery/start; rejecting decoy calls: "
                + (trace.read_text(encoding="utf-8") if trace.exists() else ""),
            )
        self.assertEqual(list(private_home.iterdir()), [git_config])
        self.assertEqual(git_config.read_bytes(), git_config_before,
                         "R-05: service changed the fixture's Git configuration")

    def test_cli_console_opens_and_closes_the_real_daemon_surface(self):
        with self.daemon():
            code, opened = self.cli("console", json.dumps({"action": "open", "browser": False}))
            self.assertEqual(code, 0, opened)
            self.assertFalse(opened["readOnly"])
            self.assertTrue(opened["url"].startswith("http://127.0.0.1:"))
            browser = Browser(opened["url"])
            status, headers, body = browser.get("/api/console")
            self.assertEqual(status, 200, body[:300])
            snapshot = json.loads(body)
            self.assertNotIn("tableRevision", snapshot)
            self.assertIn("csrfToken", snapshot)
            self.assertNotIn("access-control-allow-origin", headers)
            code, status_reply = self.cli("console", json.dumps({"action": "status"}))
            self.assertEqual(code, 0, status_reply)
            self.assertTrue(status_reply["running"])
            # The integrated console frontend ships built assets, so the daemon serves
            # a real bundle instead of the "assets not built" setup page.
            self.assertTrue(status_reply["assetsBuilt"])
            code, closed = self.cli("console", json.dumps({"action": "close"}))
            self.assertEqual(code, 0, closed)
            self.assertTrue(closed["closed"])

    def test_console_policy_publish_round_trip_through_ctwo(self):
        with self.daemon():
            code, caps = self.cli("harnesses", "{}")
            self.assertEqual(code, 0, caps)
            for operation in ("selection_get", "user_policy_publish", "model_catalog_refresh"):
                self.assertIn(operation, caps["operations"]["control"])
            self.assertNotIn("selection_request", caps["operations"]["control"])
            self.assertIn("permission:full", caps["adapters"]["codex"]["capabilities"])
            code, opened = self.cli("console", json.dumps({"action": "open", "browser": False}))
            self.assertEqual(code, 0, opened)
            browser = Browser(opened["url"])
            csrf = browser.bootstrap()["csrfToken"]
            self.assertNotIn("tableRevision", browser.bootstrap())
            status, _headers, body = browser.command("model_catalog_refresh", {}, csrf=csrf)
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body)["result"]["catalog"]["source"], "current-native-observations")
            buddy_id = next(row["buddyId"] for row in browser.bootstrap()["buddies"]
                            if all(row[key] == BUDDY[key] for key in ("harness", "provider", "model", "effort")))
            status, _headers, body = browser.command("user_policy_publish", {
                "commandId": "cli-publish",
                "buddySettings": [{"buddyId": buddy_id, "enabled": True}],
            }, csrf=csrf)
            self.assertEqual(status, 200, body)
            published = json.loads(body)["result"]
            self.assertTrue(published["published"])
            final = browser.bootstrap()
            self.assertNotIn("tableRevision", final)
            self.assertTrue(next(p for p in final["buddies"] if p["buddyId"] == buddy_id)["enabled"])
            self.assertNotIn("autoMaintain", final["configuration"])


class ConsoleDecisionBrowseTests(ConsoleTestCase):
    """The bounded decision/routing reads are reachable over the real console HTTP path."""

    def test_console_cannot_cancel_a_host_selection_execution(self):
        from blackboard.routing.test_decision import CATALOG_BUDDY, SECOND_BUDDY

        board = self.board()
        board.call("model_catalog_refresh", {})
        board.console_call("user_policy_publish", {
            "commandId": "configure-cancel-host-selection",
            "buddySettings": [{"buddyId": buddy["buddyId"], "enabled": True}
                              for buddy in (CATALOG_BUDDY, SECOND_BUDDY)],
            "configuration": {"defaultRoutingMode": "fast", "routerBuddyIds": [BUDDY_ID]},
        })
        selected = board.store.decisions.request_select({"requestId": "host-selection", "task": "Choose a Worker",
                                                         "expectedSeconds": 1800})
        self.assertIsNotNone(selected["runId"], selected)
        _, browser = self.open_console(board)
        csrf = browser.bootstrap()["csrfToken"]
        status, _, body = browser.command("selection_get", {"decisionId": selected["decisionId"]}, csrf=csrf)
        self.assertEqual(status, 200, body)
        run_id = json.loads(body)["result"]["decision"]["runId"]
        status, _, body = browser.command("task_cancel", {"runId": run_id}, csrf=csrf)
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"]["code"], "FORBIDDEN")
        self.assertEqual(board.call("task_get", {"runId": run_id})["task"]["state"], "queued")
        with self.assertRaises(BoardError) as denied:
            board.call("task_cancel", {"runId": run_id})
        self.assertEqual(denied.exception.code, "FORBIDDEN")
        cancelled = board.store.task_cancel({"runId": run_id}, initiator="service")
        self.assertEqual(cancelled["task"]["state"], "cancelled")

    def test_only_console_authority_can_cancel_the_profile_from_a_client(self):
        from hey_my_buddy.blackboard.evaluation.models import current_model

        board = self.board()
        board.call("model_catalog_refresh", {})
        board.console_call("user_policy_publish", {
            "commandId": "configure-profile-cancellation",
            "buddySettings": [{"buddyId": BUDDY_ID, "enabled": True}],
            "configuration": {"profileBuddyId": BUDDY_ID},
        })
        with board.store.db.read() as db:
            model_id = current_model(db, "dsh", "deepseek-official", "deepseek-flash")
        _, browser = self.open_console(board)
        csrf = browser.bootstrap()["csrfToken"]
        status, _, body = browser.command("profile_start", {"modelId": model_id}, csrf=csrf)
        self.assertEqual(status, 200, body)
        selector = {"runId": json.loads(body)["result"]["runId"]}
        with self.assertRaises(BoardError) as denied:
            board.call("task_cancel", selector)
        self.assertEqual(denied.exception.code, "FORBIDDEN")
        self.assertEqual(board.call("task_get", selector)["task"]["state"], "queued")
        status, _, body = browser.command("task_cancel", selector, csrf=csrf)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["result"]["task"]["state"], "cancelled")

    def test_selection_list_is_reachable_over_the_console_boundary(self):
        board = self.board()
        board.store.decisions.request_select({"requestId": "http-select", "task": "browse over http",
                                              "expectedSeconds": 1800})
        _stated, browser = self.open_console(board)
        csrf = browser.bootstrap()["csrfToken"]

        status, _headers, data = browser.command("selection_list", {"limit": 5}, csrf=csrf)
        self.assertEqual(status, 200, data)
        listed = json.loads(data)["result"]
        self.assertEqual(listed["total"], 1)
        self.assertEqual(len(listed["decisions"]), 1)
        self.assertIsNone(listed["nextCursor"])

        status, _headers, data = browser.command("selection_list", {"limit": 0}, csrf=csrf)
        self.assertEqual(status, 400, data)
        self.assertEqual(json.loads(data)["error"]["code"], "INVALID_ARGUMENT")
        for invalid_params in (None, False, 0, [], ""):
            status, _headers, data = browser.command("selection_list", invalid_params, csrf=csrf)
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(data)["error"]["code"], "INVALID_ARGUMENT")
        # The CLI spelling is a client alias, never an operation name on the boundary.
        status, _headers, data = browser.command("selection-list", {}, csrf=csrf)
        self.assertEqual(status, 404, data)
        self.assertEqual(json.loads(data)["error"]["code"], "METHOD_NOT_FOUND")

    def test_workflow_get_plain_execution_is_reachable_over_the_console_boundary(self):
        board = self.board()
        plain = board.submit_execution(**{
                "requestId": "console-plain",
                "task": "ordinary",
                "cwd": str(self.workdir()),
                "adapter": "command",
                "argv": ["true"], "expectedSeconds": 1800,
            })
        _stated, browser = self.open_console(board)
        csrf = browser.bootstrap()["csrfToken"]
        status, _headers, data = browser.command(
            "workflow_get",
            {"runId": plain["task"]["runId"], "routingHistory": {"limit": 5}},
            csrf=csrf,
        )
        self.assertEqual(status, 200, data)
        result = json.loads(data)["result"]
        self.assertEqual(result["task"]["lineage"]["kind"], "execution")
        self.assertNotIn("microTask", result)
        self.assertNotIn("routingHistory", result)
        status, _headers, data = browser.command(
            "workflow_get",
            {"runId": plain["task"]["runId"], "routingHistory": {"before": 0}},
            csrf=csrf,
        )
        self.assertEqual(status, 400, data)
        self.assertEqual(json.loads(data)["error"]["code"], "INVALID_ARGUMENT")

    def test_message_list_reads_the_inquiries_of_one_run_over_the_console_boundary(self):
        board = self.board()
        run = board.submit_execution(**{
                "requestId": "console-inquiry",
                "task": "ordinary",
                "cwd": str(self.workdir()),
                "adapter": "command",
                "argv": ["true"], "expectedSeconds": 1800,
            })["task"]["runId"]
        posted = board.store._message_post(run, "ask-1", "Status?")["message"]
        _stated, browser = self.open_console(board)
        csrf = browser.bootstrap()["csrfToken"]

        status, _headers, data = browser.command("message_list", {"runId": run, "limit": 200}, csrf=csrf)
        self.assertEqual(status, 200, data)
        messages = json.loads(data)["result"]["messages"]
        self.assertEqual([message["messageId"] for message in messages], [posted["messageId"]])
        self.assertEqual(messages[0]["question"], "Status?")
        status, _headers, data = browser.command("message_list", {"runId": run, "limit": 201}, csrf=csrf)
        self.assertEqual(status, 400, data)
        self.assertEqual(json.loads(data)["error"]["code"], "INVALID_ARGUMENT")

    def test_a_browser_cannot_bring_its_own_console_authority_to_a_read(self):
        board = self.board()
        _stated, browser = self.open_console(board)
        csrf = browser.bootstrap()["csrfToken"]
        for operation in ("message_list", "workflow_get"):
            status, _headers, data = browser.command(
                operation, {"runId": "unknown", "consoleAuthority": {"sessionId": "forged"}}, csrf=csrf
            )
            self.assertEqual(status, 400, data)
            self.assertEqual(json.loads(data)["error"]["code"], "INVALID_ARGUMENT")
            self.assertIn("consoleAuthority", json.loads(data)["error"]["message"])

    def test_the_preview_answers_only_what_the_real_console_allows(self) -> None:
        from hey_my_buddy.console.server import CONSOLE_OPERATIONS

        probes = Path(__file__).resolve().parents[3] / "tests" / "probes"
        sys.path.insert(0, str(probes))
        try:
            import macro_task_console_preview as preview
        finally:
            sys.path.remove(str(probes))
        retired_mesh = {"node_network", "mesh_link", "mesh_join", "mesh_complete", "mesh_requests",
                        "mesh_approve", "mesh_reject", "mesh_discover"}
        self.assertTrue(set(CONSOLE_OPERATIONS).isdisjoint(retired_mesh))
        self.assertTrue((set(preview.ALLOWED_OPERATIONS) - retired_mesh) <= set(CONSOLE_OPERATIONS))
        self.assertNotIn("autostart_set", preview.ALLOWED_OPERATIONS)
        self.assertIn("message_list", preview.ALLOWED_OPERATIONS)
        self.assertEqual(preview.validate_fixtures(), [])
        nodes = preview.console_snapshot("nodes", True)["executionNodes"]
        self.assertEqual({node["nodeId"] for node in nodes},
                         {preview.EXECUTION_NODE_ID, preview.REMOTE_NODE_ID, preview.BRIDGE_NODE_ID})
        by_id = {node["nodeId"]: node for node in nodes}
        local, remote = by_id[preview.EXECUTION_NODE_ID], by_id[preview.REMOTE_NODE_ID]
        self.assertEqual((local["nodeName"], local["userAlias"], local["accountScope"], local["peerBoardId"]),
                         (f"node-{preview.EXECUTION_NODE_ID[:4]}", "local", "shared", None))
        self.assertEqual((remote["userAlias"], remote["accountScope"], remote["peerBoardId"]),
                         (None, "separate", preview.REMOTE_BOARD_ID))
        with preview.PreviewHTTPServer(("127.0.0.1", 0), assets=self.directory,
                                       scenario="nodes", verbose=False) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                browser = Browser(f"http://127.0.0.1:{server.server_port}")
                csrf = preview.SYNTHETIC_CSRF
                self.assertFalse(json.loads(browser.get("/api/autostart")[2])["enabled"])
                self.assertEqual(browser.command("autostart_set", {"enabled": 1}, csrf=csrf)[0], 400)
                self.assertEqual(browser.command("autostart_set", {"enabled": True}, csrf=csrf)[0], 200)
                self.assertTrue(json.loads(browser.get("/api/autostart")[2])["enabled"])
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()


class ConsoleMacroTaskTests(ConsoleTestCase, WorkflowTestCase):
    """Authenticated read-only macro task routes over the named macro task operations."""

    def test_macro_task_list_and_timeline_routes(self):
        board = self.board()
        first = self.submit(board, request_id="macro-task-http-1", kind="worktree", create_macro={"title": "HTTP group", 'goal': "HTTP group"})
        loose = self.submit(board, request_id="macro-task-http-2", kind="worktree", task="loose root")
        _stated, browser = self.open_console(board)
        status, headers, body = browser.get("/api/macro-tasks?limit=5&filter=all")
        self.assertEqual(status, 200, body[:300])
        self.assertEqual(headers["cache-control"], "private, max-age=0, must-revalidate")
        page = json.loads(body)
        self.assertEqual(page, json.loads(json.dumps(board.call("macro_task_list", {"limit": 5, "filter": "all"}))))
        self.assertEqual(page["defaults"], {"firstLimit": 5, "groupLimit": 20})
        self.assertEqual(page["totals"], {"all": 2, "active": 2, "host": 0, "review": 0})
        self.assertNotIn("total", page)
        self.assertEqual({item["macroTaskId"] for item in macro_summaries(page)},
                         {first["macroTaskId"], f"run:{loose['runId']}"})
        status, _headers, body = browser.get("/api/macro-tasks?limit=5&sort=created-asc")
        self.assertEqual(status, 200, body[:300])
        self.assertEqual(json.loads(body), board.call("macro_task_list", {"limit": 5, "sort": "created-asc"}))
        status, _headers, body = browser.get(f"/api/macro-tasks/{first['macroTaskId']}/timeline?limit=10")
        self.assertEqual(status, 200, body[:300])
        timeline = json.loads(body)
        self.assertEqual([row["runId"] for row in timeline["rows"]], [first["runId"]])
        target = {"nodeId": FIXTURE_NODE_ID, "alias": "local", "isLocal": True}
        self.assertEqual(timeline["rows"][0]["executionTarget"], target)
        status, _headers, body = browser.get(f"/api/tasks/{first['runId']}")
        self.assertEqual(status, 200, body[:300])
        task = json.loads(body)
        self.assertEqual(task["lineage"]["executionTarget"], target)
        self.assertEqual(task["lineage"]["buddy"]["nodeId"], target["nodeId"])
        status, _headers, body = browser.command("workflow_get", {"runId": first["runId"]},
                                                 csrf=browser.bootstrap()["csrfToken"])
        self.assertEqual(status, 200, body[:300])
        self.assertEqual(json.loads(body)["result"]["executionTarget"], target)
        encoded = f"/api/macro-tasks/run%3A{loose['runId']}/timeline"
        status, _headers, body = browser.get(encoded)
        self.assertEqual(status, 200, body[:300])
        self.assertEqual(json.loads(body)["rows"][0]["runId"], loose["runId"])
        for path, code in (("/api/macro-tasks?unknown=1", 400), ("/api/macro-tasks?hostId=old", 400),
                           ("/api/macro-tasks?limit=1&limit=2", 400),
                           ("/api/macro-tasks?sort=created", 400),
                           ("/api/macro-tasks/macro-missing/timeline", 404), ("/api/macro-tasks/bad%20id/timeline", 404),
                           ("/api/macro-tasks/macro-x/timeline?before=1", 400)):
            with self.subTest(path=path):
                self.assertEqual(browser.get(path)[0], code)
        anonymous = Browser(browser.origin + browser.prefix + "/")
        self.assertEqual(anonymous.get("/api/macro-tasks")[0], 401)
