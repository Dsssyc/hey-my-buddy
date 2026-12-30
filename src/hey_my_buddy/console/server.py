"""Private writable local console: a loopback browser surface over board operations.

The console binds ``127.0.0.1`` on a fixed configurable port. Local access is
login-free by default; optional login uses a single-use ten-minute entry and
explicitly revocable hashed sessions. Every request passes the exact loopback
origin boundary and writes also need a bootstrap CSRF value. Each admitted client
uses the existing named, validated operations and command receipts. There is no
CORS, generic SQL surface or browser authority over Host workflow commands.

The page is the built React/Vite bundle served from ``src/hey_my_buddy/console/assets``.
When that bundle is absent the console answers with an honest setup page and the JSON
API keeps working, so the backend can be verified without a frontend build.

Honesty boundary: this is a same-user local service. The HTTP origin and CSRF checks protect
against other browser origins and casual cross-site requests; they do not claim OS
isolation from a full-shell process running as the same user.
"""
from __future__ import annotations

import json
import hmac
import logging
import os
import re
import secrets
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from ..errors import BoardError
from ..install import autostart
from .console_sessions import BrowserSession, ConsoleSessions, ENTRY_SECONDS, COOKIE_SECONDS
from .read_cache import ReadCache, encoding_unacceptable, select_encoding
from . import reads, session_content
from ..blackboard.service.service import call_operation

MAX_BODY_BYTES = 1024 * 1024
SESSION_COOKIE = "hey_my_buddy_console_session"
CSRF_HEADER = "X-Hey-My-Buddy-CSRF"
ACCESS_OPERATIONS = frozenset({"console_access_set", "console_logout", "console_session_revoke"})
#: Commands whose service handler may perform remote node RPCs; the console
#: lock is released after authentication and before the call.
CONSOLE_NETWORK_OPERATIONS = frozenset({
    "node_pair", "node_account_scope", "mesh_configure", "mesh_invite", "mesh_invite_revoke", "mesh_pair",
    "user_policy_publish", "model_catalog_refresh", "capabilities", "storage_plan", "storage_apply",
    "macro_task_delete", "node_workspace_root",
})

#: Conditional read responses are private to this browser and always revalidate:
#: the browser may keep one cached copy and skip the transfer on 304, but it can
#: never serve a stored body without the server's marker check first.
READ_CACHE_CONTROL = "private, max-age=0, must-revalidate"

#: The snapshot's session list is a display clock: activity stamps are rounded
#: to whole minutes so one poll's body can serve the next unchanged poll. The
#: exact activity time stays available through the access commands.
SESSION_STAMP_SECONDS = 60

_QUERY_INTEGER = re.compile(r"^[0-9]{1,7}$")
#: Exact parameter whitelists of the read-only macro task routes; they reach the
#: same named ``macro_task_list``/``macro_task_timeline`` operations as the CLI.
MACRO_TASK_LIST_PARAMETERS = frozenset({"limit", "before", "group", "query", "filter", "sort"})
MACRO_TASK_TIMELINE_PARAMETERS = frozenset({"limit", "query", "filter"})
_MACRO_TASK_ID = re.compile(r"^(macro-[A-Za-z0-9-]{1,120}|run:[A-Za-z0-9._:-]{1,128})$")


def parse_macro_task_query(query: str, allowed: frozenset[str]) -> dict:
    """Parse one macro task route query string; unknown or repeated names are refused."""
    entries = parse_qs(query, keep_blank_values=True)
    params: dict[str, Any] = {}
    for name in sorted(entries):
        if name not in allowed:
            raise BoardError("INVALID_ARGUMENT", f"Unknown macro_task parameter: {name}", field=name)
        values = entries[name]
        if len(values) != 1:
            raise BoardError("INVALID_ARGUMENT", f"Duplicate macro_task parameter: {name}", field=name)
        value = values[0]
        if name == "limit":
            if not _QUERY_INTEGER.match(value):
                raise BoardError("INVALID_ARGUMENT", "limit must be a nonnegative integer", field=name)
            params[name] = int(value)
        else:
            if not value:
                raise BoardError("INVALID_ARGUMENT", f"{name} must be a nonempty value", field=name)
            params[name] = value
    return params


#: The only operations a browser may invoke. Everything else — including any raw SQL
#: or an unwrapped store call — is not reachable through this surface.
#:
#: The browser can publish authenticated user settings and inspect selection
#: decisions and invoke maintenance, but cannot initiate routing selections.
CONSOLE_OPERATIONS = (
    "accounts",
    "capabilities",
    "harness_set",
    "cooling_clear",
    "concurrency_group_create",
    "concurrency_group_update",
    "concurrency_group_assign",
    "concurrency_group_delete",
    "cooling_group_create",
    "cooling_group_update",
    "cooling_group_assign",
    "cooling_group_delete",
    "node_pair",
    "node_revoke",
    "node_list",
    "node_rename",
    "node_account_scope",
    "node_workspace_root",
    "mesh_configure", "mesh_invite", "mesh_invite_revoke", "mesh_pair",
    "inbound_list", "inbound_stop", "inbound_revoke",
    "user_policy_publish",
    "reminder_settings_set",
    "maintenance_start",
    "profile_start",
    "maintenance_pending",
    "task_cancel",
    "domain_rename",
    "domain_merge",
    "selection_get",
    "selection_list",
    "model_catalog_refresh",
    "buddy_list",
    "buddy_remove",
    "workflow_get",
    "message_list",
    "macro_task_pause",
    "macro_task_resume",
    "macro_task_end",
    "macro_task_deletion_preview",
    "macro_task_delete",
    "storage_plan",
    "storage_apply",
)

#: Fields the console server owns. A browser that supplies one is refused: console
#: authority is the session this server registered with the service, never a JSON
#: value a caller can choose.
BROWSER_REFUSED_FIELDS = frozenset({"consoleAuthority"})

STATUS_BY_CODE = {
    "AUTOSTART_UNAVAILABLE": 409,
    "AUTOSTART_CONFLICT": 409,
    "AUTOSTART_PATH_TOO_LONG": 400,
    "AUTOSTART_FAILED": 500,
    "UPGRADE_IN_PROGRESS": 503,
    "INVALID_ARGUMENT": 400,
    "INVALID_RESPONSE": 502,
    "STATE_INTEGRITY": 500,
    "METHOD_NOT_FOUND": 404,
    "NOT_FOUND": 404,
    "SESSION_NOT_INTEGRATED": 501,
    "SESSION_NOT_RECORDED": 404,
    "SESSION_DELETED": 410,
    "SESSION_INVALID_RECORD": 422,
    "SESSION_UNREADABLE": 500,
    "UNAUTHORIZED": 401,
    "FORBIDDEN": 403,
    "CONFLICT": 409,
    "BUDDY_IN_USE": 409,
    "BUDDY_NOT_REMOVABLE": 409,
    "REVISION_CONFLICT": 409,
    "MACRO_TASK_NOT_SETTLED": 409,
    "MACRO_TASK_STORAGE_IN_USE": 409,
    "MACRO_TASK_HARNESS_UNAVAILABLE": 409,
    "MACRO_TASK_BUSY": 409,
    "STORAGE_BUSY": 409,
    "PLAN_EXPIRED": 409,
    "STORAGE_CHANGED": 409,
    "STORAGE_PROTECTED": 409,
    "STORAGE_UNSAFE": 409,
    "STORAGE_INCOMPLETE": 503,
    "NODE_LEDGER_UNBOUND": 409,
    "NODE_LEDGER_MISMATCH": 409,
    "WORKSPACE_UNAVAILABLE": 409,
    "WORKSPACE_UNSAFE": 409,
    "C4_UNAVAILABLE": 503,
    "TASK_DELETING": 409,
    "MACRO_TASK_DELETING": 409,
    "STALE_GENERATION": 409,
    "NOT_READY": 409,
    "SHUTDOWN_UNCONFIRMED": 409,
    "PREPARATION_CONFLICT": 409,
    "SNAPSHOT_CHANGED": 409,
    "TURN_INPUT_MISMATCH": 409,
    "WORKSPACE_INVALID": 409,
    "WORKSPACE_CONFLICT": 409,
    "BRIDGE_ALREADY_EXISTS": 409,
    "BRIDGE_IN_USE": 409,
    "BRIDGE_TOKEN_MISMATCH": 409,
    "PAIRING_CONFLICT": 409,
    "MESSAGE_TOO_LARGE": 413,
    "UNSUPPORTED": 501,
    "UNSUPPORTED_ADAPTER": 501,
    "UNSUPPORTED_HARNESS": 501,
    "CATALOG_UNAVAILABLE": 503,
    "CATALOG_INVALID": 502,
    "ADAPTER_UNAVAILABLE": 503,
    "HARNESS_UNAVAILABLE": 503,
    "SERVICE_UNAVAILABLE": 503,
    "INTERNAL_ERROR": 500,
    "CONSOLE_ENTRY_EXPIRED": 410,
    "CONSOLE_SESSION_EXPIRED": 401,
    "CONSOLE_LIMIT": 429,
}

#: Content types for the built console assets.
ASSET_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".txt": "text/plain; charset=utf-8",
    ".wasm": "application/wasm",
}

CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
)

SETUP_PAGE = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>hey-my-buddy console — assets not built</title>
<style>body{{font:16px system-ui,sans-serif;max-width:720px;margin:10vh auto;padding:0 24px;color:#20332e;background:#f4f7f5}}
code{{background:#e5ece8;padding:2px 6px;border-radius:4px}}pre{{background:#fff;padding:16px;border-radius:10px;overflow-wrap:anywhere;white-space:pre-wrap}}</style>
<h1>Console assets are not built</h1>
<p>This hey-my-buddy build has no <code>assets/index.html</code>, so there is no React bundle to serve.
Nothing was mocked or invented in its place; the JSON API below is live and can be read directly:</p>
<pre>{api}</pre>
<p>Build the frontend into <code>src/hey_my_buddy/console/assets/</code> (the frontend workstream owns
that directory), then reload this page. Running the backend never requires npm.</p>
<p>{detail}</p></html>"""


def default_assets_dir() -> Path:
    return Path(__file__).resolve().parent / "assets"


def assets_ready(assets_dir: Path | None = None) -> bool:
    root = Path(assets_dir) if assets_dir is not None else default_assets_dir()
    return (root / "index.html").is_file()


class _ConsoleHTTPServer(ThreadingHTTPServer):
    """A loopback server that never dumps a client-abort traceback into the log."""

    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address

    def handle_error(self, request, client_address):  # pragma: no cover - connection hygiene
        import sys

        error = sys.exc_info()[1]
        if isinstance(error, (ConnectionError, TimeoutError, OSError)):
            return
        logging.getLogger(__name__).exception("Console connection failed")


class Console:
    """One loopback console instance owned by the service."""

    def __init__(self, store, service, *, runtime_identity: str, assets_dir: Path | str | None = None, port: int | None = None, clock=time.time):
        self.store = store
        self.service = service
        self.runtime_identity = runtime_identity
        self.assets_dir = Path(assets_dir) if assets_dir is not None else default_assets_dir()
        self.host = "127.0.0.1"
        self._persist_port = port is None
        from ..install.launcher import read_private
        self._settings = read_private(self.store.directory / "console-settings.json") or {}
        self.require_login = self._settings.get("requireLogin", False)
        self.access_revision = self._settings.get("revision", 0)
        self.port = port if port is not None else self._settings.get("port", 49637)
        if port is None and "HMB_CONSOLE_PORT" in os.environ:
            try:
                self.port = int(os.environ["HMB_CONSOLE_PORT"])
                if not 0 <= self.port <= 65535:
                    raise ValueError()
            except ValueError as error:
                raise BoardError("INVALID_ARGUMENT", "HMB_CONSOLE_PORT must be an integer port") from error
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._clock = clock
        self._sessions: ConsoleSessions | None = None
        self._local_session: BrowserSession | None = None
        #: Marker-checked, session-private response cache for the read routes.
        self.read_cache = ReadCache(store.db, clock=clock)
        self.origin: str | None = None

    # -- lifecycle -----------------------------------------------------------
    def start(self, *, issue_ticket: bool = True) -> dict:
        with self._lock:
            already_running = self._server is not None
            if not already_running:
                self._sessions = ConsoleSessions(clock=self._clock, path=self.store.directory / "console-sessions.json")
                self._local_session = self._new_local_session()
                try:
                    server = _ConsoleHTTPServer((self.host, self.port), self._handler())
                except OSError as error:
                    self._sessions = None
                    raise BoardError("CONSOLE_PORT_IN_USE", f"Cannot bind 127.0.0.1:{self.port}; free the port or configure HMB_CONSOLE_PORT") from error
                if self._persist_port:
                    try:
                        from ..install.launcher import write_private
                        write_private(self.store.directory / "console-settings.json", {**self._settings, "port": self.port})
                    except Exception:
                        server.server_close()
                        self._sessions = None
                        raise
                self._server = server
                self.origin = f"http://{self.host}:{server.server_address[1]}"
                self._thread = threading.Thread(target=server.serve_forever, name="hey-my-buddy-console", daemon=True)
                self._thread.start()
            if not issue_ticket:
                return self.status()
            ticket = self._sessions.issue() if self.require_login else None
            return {
                "url": f"{self.origin}/launch/{ticket}" if ticket else f"{self.origin}/",
                "consoleId": self._sessions.console_id,
                "expiresAt": (datetime.fromtimestamp(self._clock(), timezone.utc) + timedelta(seconds=ENTRY_SECONDS)).isoformat() if ticket else None,
                "requireLogin": self.require_login,
                "readOnly": False,
                "running": True,
                "alreadyRunning": already_running,
                "assetsBuilt": assets_ready(self.assets_dir),
            }

    def close(self, expected_console_id: str | None = None) -> dict:
        with self._lock:
            console_id = self._sessions.console_id if self._sessions else None
            if expected_console_id is not None and console_id is not None and expected_console_id != console_id:
                return {"closed": False, "reason": "replaced", "consoleId": console_id}
            server, self._server = self._server, None
            if self._sessions is not None:
                for session in self._sessions.sessions.values():
                    self.service.revoke_console_authority(session.cookie)
            if self._local_session is not None:
                self.service.revoke_console_authority(self._local_session.cookie)
            self._local_session = None
            self._sessions = None
            self.origin = None
            self.read_cache.close()
        # A handler waiting for the ownership lock must not deadlock shutdown.
        if server is not None:
            server.shutdown()
            server.server_close()
        return {"closed": True, "consoleId": console_id}

    def status(self) -> dict:
        with self._lock:
            return {
                "consoleId": self._sessions.console_id if self._sessions else None,
                "running": self._server is not None,
                "sessionCount": len(self._sessions.sessions) if self._sessions else 0,
                "requireLogin": self.require_login,
                "baseUrl": self.origin + "/" if self.origin else None,
                "assetsBuilt": assets_ready(self.assets_dir),
                "assetsDir": str(self.assets_dir),
            }

    # -- local access settings ----------------------------------------------
    def _new_local_session(self) -> BrowserSession:
        return BrowserSession(secrets.token_hex(12), secrets.token_urlsafe(32), secrets.token_urlsafe(32), self._clock())

    def _authenticate(self, session: BrowserSession) -> None:
        if self._sessions is None:
            raise BoardError("CONSOLE_SESSION_EXPIRED", "The console is closed")
        if not self.require_login and session is self._local_session:
            return
        if self.require_login and session is not self._local_session:
            self._sessions.authenticate(session.id, session.cookie)
            return
        raise BoardError("CONSOLE_SESSION_EXPIRED", "Console access changed; reload or run hey-my-buddy console")

    def access_view(self, session: BrowserSession | None = None) -> dict:
        return {"requireLogin": self.require_login, "revision": self.access_revision,
                "sessions": [{"id": item.id,
                              # Minute-granular display stamp: the snapshot stays
                              # byte-stable between a session's own polls while the
                              # exact activity time remains a private session fact.
                              "lastSeen": int(item.last_seen // SESSION_STAMP_SECONDS) * SESSION_STAMP_SECONDS,
                              "current": item is session}
                             for item in self._sessions.sessions.values()] if self.require_login and self._sessions else []}

    def access_command(self, operation: str, params: dict, session: BrowserSession) -> tuple[dict, BrowserSession | None]:
        """Console-local authority only; no new service operation or database schema."""
        with self._lock:
            self._authenticate(session)
            if not isinstance(params, dict):
                raise BoardError("INVALID_ARGUMENT", "params must be an object")
            allowed = {"requireLogin"} if operation == "console_access_set" else {"sessionId"} if operation == "console_session_revoke" else set()
            if operation not in ACCESS_OPERATIONS or set(params) != allowed:
                raise BoardError("INVALID_ARGUMENT", "Invalid console access fields")
            sessions = self._sessions
            if operation == "console_access_set":
                required = params["requireLogin"]
                if type(required) is not bool:
                    raise BoardError("INVALID_ARGUMENT", "requireLogin must be boolean")
                if required == self.require_login:
                    return self.access_view(session), session
                from ..install.launcher import write_private
                previous = dict(sessions.sessions)
                settings = {**self._settings, "port": self.port, "requireLogin": required, "revision": self.access_revision + 1}
                try:
                    revoked = sessions.revoke()
                    replacement = sessions.create() if required else self._new_local_session()
                    write_private(self.store.directory / "console-settings.json", settings)
                except Exception:
                    sessions.sessions = previous
                    sessions._save()
                    raise
                for item in revoked:
                    self.service.revoke_console_authority(item.cookie)
                if self._local_session is not None:
                    self.service.revoke_console_authority(self._local_session.cookie)
                sessions.entries.clear()
                self._settings = settings
                self.require_login, self.access_revision = required, settings["revision"]
                self._local_session = None if required else replacement
                self.service.register_console_authority(replacement.cookie, replacement.id)
                return self.access_view(replacement), replacement
            if not self.require_login:
                raise BoardError("CONFLICT", "Login is disabled; there is no browser login to revoke")
            target = session.id if operation == "console_logout" else params["sessionId"]
            if not isinstance(target, str) or re.fullmatch(r"[0-9a-f]{24}", target) is None:
                raise BoardError("INVALID_ARGUMENT", "sessionId must identify a console login")
            for item in sessions.revoke(target):
                self.service.revoke_console_authority(item.cookie)
            current = None if target == session.id else session
            return self.access_view(current), current

    # -- dispatch ------------------------------------------------------------
    def command(self, operation: str, params: dict, *, session: BrowserSession) -> dict:
        # Serialize authentication and mutation with console close/revocation.
        with self._lock:
            self._authenticate(session)
            if operation not in CONSOLE_NETWORK_OPERATIONS and not operation.startswith("mesh_"):
                return self._command(operation, params, session=session)
        # Network calls must not hold the console lock. The service verifies the
        # console authority again at the operation boundary.
        return self._command(operation, params, session=session)

    def set_autostart(self, params: object, *, session: BrowserSession) -> dict:
        if not isinstance(params, dict) or set(params) != {"enabled"} or type(params["enabled"]) is not bool:
            raise BoardError("INVALID_ARGUMENT", "autostart_set requires only a boolean enabled field")
        with self._lock:
            self._authenticate(session)
        change = autostart.enable if params["enabled"] else autostart.disable
        return change(state_dir=self.store.directory, blocking=False)

    def _command(self, operation: str, params: dict, *, session: BrowserSession) -> dict:
        if operation not in CONSOLE_OPERATIONS:
            raise BoardError(
                "METHOD_NOT_FOUND",
                f"Operation {operation!r} is not available through the console; only validated board operations are",
            )
        if not isinstance(params, dict):
            raise BoardError("INVALID_ARGUMENT", "params must be an object")
        params = dict(params)
        refused = sorted(set(params) & BROWSER_REFUSED_FIELDS)
        if refused:
            raise BoardError(
                "INVALID_ARGUMENT",
                f"{refused[0]} is not accepted from the browser; console authority is attached by the console server",
            )
        params["consoleAuthority"] = {"sessionId": session.cookie}
        if operation == "node_pair" and "token" in params:
            # The service's own private auth uses the wire field "token".
            params["nodeToken"] = params.pop("token")
        result = call_operation(self.service, operation, params)
        return result

    def _compose_snapshot(self, session: BrowserSession, projection: dict) -> dict:
        """The projection plus this session's private overlay fields."""
        snapshot = {**projection}
        snapshot["runtimeIdentity"] = self.runtime_identity
        snapshot["csrfToken"] = session.csrf
        snapshot["consoleSession"] = session.view()
        with self._lock:
            snapshot["consoleAccess"] = self.access_view(session)
        snapshot["capabilities"] = {**projection["capabilities"], "consoleAssets": assets_ready(self.assets_dir)}
        return snapshot

    def _sessions_marker(self) -> tuple:
        """The snapshot overlay's session-set and activity-minute fingerprint.

        The sessions file is not SQL: ``create``/``revoke``/``authenticate``
        never move the database marker and never bump ``access_revision`` (only
        the access settings do), so a login creating, leaving or revoking a
        session would otherwise leave every other session's cached snapshot
        answering 304 with a stale session list. The fingerprint is the set of
        session ids plus each session's displayed activity minute: a session's
        own polls inside one minute leave it unchanged, and any cross-session
        change moves it. Call under the console lock.
        """
        if not (self.require_login and self._sessions is not None):
            return ()
        return (
            tuple(
                sorted(
                    (item.id, int(item.last_seen // SESSION_STAMP_SECONDS))
                    for item in self._sessions.sessions.values()
                )
            ),
        )

    def _minute_boundary(self, now: float) -> float:
        """The next whole activity-display minute after ``now``."""
        return (int(now // SESSION_STAMP_SECONDS) + 1) * SESSION_STAMP_SECONDS

    def read_snapshot(self, session: BrowserSession, *, if_none_match: str | None = None, coding: str = "identity"):
        """The periodic console read: marker-checked, per-session, conditional.

        Authentication has already happened on the HTTP path; the representation
        was negotiated before this call. This composes and caches the snapshot
        body under the board marker plus this console's own state (asset
        availability, access settings, the session-set/activity-minute
        fingerprint), bounded by the projection's time-derived deadline and, in
        login mode, by the next display minute. The fingerprint is re-read as a
        callable so a session change during generation is caught by the same
        before/after rule as a database change. Two sessions never share an
        entry.
        """
        def generate() -> tuple[dict, float | None]:
            projection, deadline = reads.console_snapshot_projection(self.service, clock=self._clock)
            if self.require_login:
                # The sessions overlay displays activity minutes; the next
                # whole minute bounds the entry to its own display grain.
                deadline = min(deadline, self._minute_boundary(self._clock()))
            return self._compose_snapshot(session, projection), deadline

        with self._lock:
            marker_state = (assets_ready(self.assets_dir), self.require_login, self.access_revision)

        def extra_marker() -> tuple:
            with self._lock:
                return (*marker_state, *self._sessions_marker())

        return self.read_cache.serve(
            kind="console",
            key="snapshot",
            session=session.id,
            extra_marker=extra_marker,
            generate=generate,
            if_none_match=if_none_match,
            coding=coding,
        )

    # -- HTTP ----------------------------------------------------------------
    def _handler(self):
        console = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "hey-my-buddy-console"
            #: A stalled local client must not pin a console thread forever.
            timeout = 30

            def log_message(self, *_args):  # noqa: D102 - silence access logging
                return

            def parse_request(self) -> bool:
                self._body_handled = False
                return super().parse_request()

            # -- response helpers ------------------------------------------
            def _security_headers(self) -> None:
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.send_header("Cross-Origin-Opener-Policy", "same-origin")
                self.send_header("Content-Security-Policy", CONTENT_SECURITY_POLICY)

            def _send(self, status: int, body: bytes, content_type: str, *, cache: str = "no-store") -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", cache)
                if self.close_connection:
                    self.send_header("Connection", "close")
                if getattr(self, "clear_cookie", False):
                    self.send_header("Set-Cookie", f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")
                elif console.require_login and getattr(self, "browser_session", None) is not None:
                    self.send_header("Set-Cookie", f"{SESSION_COOKIE}={self.browser_session.cookie}; Path=/; Max-Age={COOKIE_SECONDS}; HttpOnly; SameSite=Strict")
                self._security_headers()
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _json(self, status: int, value: Any) -> None:
                body = json.dumps(value, ensure_ascii=False).encode()
                self._send(status, body, "application/json; charset=utf-8")

            def _negotiated_coding(self) -> str | None:
                """Select the representation before any conditional decision.

                Negotiation precedes the conditional evaluation (RFC 9110), and
                a coding the client refuses is refused before any cache or
                marker work happens at all.
                """
                coding = select_encoding(self.headers.get_all("Accept-Encoding"))
                if encoding_unacceptable(coding):
                    self._error(406, "INVALID_ARGUMENT", "Neither identity nor gzip is acceptable")
                    return None
                return coding

            def _send_read(self, outcome, coding: str, *, cache: str = READ_CACHE_CONTROL) -> None:
                """One conditional JSON read for an already-negotiated coding.

                The validator, the body and the Vary metadata on the wire all
                belong to the selected representation: identity and gzip carry
                different strong validators (RFC 9110 §8.8.3), and a matching
                If-None-Match costs a bodyless 304 instead of a transfer. The
                cache control line lets the browser keep one private copy that
                it must always revalidate.
                """
                etag = outcome.entry.validator(coding)
                payload: bytes | None = None
                if outcome.not_modified:
                    self.send_response(304)
                else:
                    self.send_response(200)
                    payload = outcome.entry.representation(coding)
                    if coding == "gzip":
                        self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(payload)))
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", cache)
                self.send_header("Vary", "Accept-Encoding")
                if self.close_connection:
                    self.send_header("Connection", "close")
                if getattr(self, "clear_cookie", False):
                    self.send_header("Set-Cookie", f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")
                elif console.require_login and getattr(self, "browser_session", None) is not None:
                    self.send_header("Set-Cookie", f"{SESSION_COOKIE}={self.browser_session.cookie}; Path=/; Max-Age={COOKIE_SECONDS}; HttpOnly; SameSite=Strict")
                self._security_headers()
                self.end_headers()
                if payload is not None and self.command != "HEAD":
                    self.wfile.write(payload)

            def _error(self, status: int, code: str, message: str, details: dict | None = None) -> None:
                # Refusals may precede body consumption. Never reuse a connection
                # whose unread body could be parsed as a subsequent request.
                self.close_connection = True
                error: dict[str, Any] = {"code": code, "message": message}
                if details:
                    error["details"] = details
                self._json(status, {"ok": False, "error": error})
                self.wfile.flush()
                if not self._body_handled:
                    self._discard_body()

            def _discard_body(self) -> None:
                """Keep a refused bounded body from resetting its response on close."""
                self._body_handled = True
                lengths = self.headers.get_all("Content-Length", [])
                if "Transfer-Encoding" in self.headers or len(lengths) != 1:
                    return
                raw = lengths[0].strip(" \t")
                if not raw.isascii() or not raw.isdecimal():
                    return
                try:
                    length = int(raw)
                except ValueError:
                    return
                if 0 < length <= MAX_BODY_BYTES:
                    self.rfile.read(length)

            def _cookie(self) -> str:
                raw = self.headers.get("Cookie") or ""
                values = []
                for part in raw.split(";"):
                    name, _, value = part.strip().partition("=")
                    if name == SESSION_COOKIE:
                        values.append(value)
                # Do not guess which of two same-named cookies is authoritative.
                return values[0] if len(values) == 1 else ""

            # -- trust checks ----------------------------------------------
            def _trusted_request(self) -> bool:
                self.browser_session = None
                self.clear_cookie = False
                if (console.store.directory / "upgrade.json").exists():
                    self._error(503, "UPGRADE_IN_PROGRESS", "Upgrade verification is in progress; retry shortly")
                    return False
                expected_host = f"{console.host}:{console._server.server_address[1]}" if console._server else ""
                if self.headers.get_all("Host", []) != [expected_host]:
                    self._error(403, "FORBIDDEN", "Host is not the loopback console origin")
                    return False
                origin = self.headers.get("Origin")
                if origin is not None and (origin != console.origin or len(self.headers.get_all("Origin")) != 1):
                    self._error(403, "FORBIDDEN", "Origin is not the console origin")
                    return False
                site = self.headers.get("Sec-Fetch-Site")
                if site is not None and (site not in ("same-origin", "none") or len(self.headers.get_all("Sec-Fetch-Site")) != 1):
                    self._error(403, "FORBIDDEN", "Cross-site request refused")
                    return False
                return True

            def _write_trusted(self) -> bool:
                """Writes require exact Origin and the admitted access mode’s CSRF value."""
                if self.headers.get("Origin") != console.origin:
                    self._error(403, "FORBIDDEN", "A write requires the exact console Origin")
                    return False
                if not hmac.compare_digest((self.headers.get(CSRF_HEADER) or "").encode(), self.browser_session.csrf.encode()):
                    self._error(
                        403,
                        "FORBIDDEN",
                        "A write requires the current bootstrap CSRF header; "
                        "open a fresh entry if this browser session is unavailable",
                    )
                    return False
                return True

            def _path(self) -> str:
                return unquote(urlsplit(self.path).path)

            def _authenticated_path(self, path: str) -> str | None:
                with console._lock:
                    sessions = console._sessions
                    if sessions is None:
                        self._error(401, "CONSOLE_SESSION_EXPIRED", "The console is closed; run hey-my-buddy console again")
                        return None
                    try:
                        self.browser_session = sessions.authenticate(None, self._cookie()) if console.require_login else console._local_session
                        console.service.register_console_authority(self.browser_session.cookie, self.browser_session.id)
                    except BoardError as error:
                        self._board_error(error)
                        return None
                    return path

            def _launch(self, path: str) -> None:
                ticket = path.removeprefix("/launch/")
                try:
                    with console._lock:
                        sessions = console._sessions
                        if sessions is None or re.fullmatch(r"[A-Za-z0-9_-]{43}", ticket) is None:
                            raise BoardError("CONSOLE_ENTRY_EXPIRED", "This entry link is unavailable; run hey-my-buddy console again")
                        session = sessions.redeem(ticket, self._cookie())
                        console.service.register_console_authority(session.cookie, session.id)
                except BoardError as error:
                    body = (console.assets_dir / "index.html").read_bytes()
                    body = body.replace(
                        b"</head>",
                        b'<meta name="hey-my-buddy-reason" content="console.entry-unavailable"></head>',
                        1,
                    ).replace(b'./assets/', b'/assets/')
                    return self._send(STATUS_BY_CODE.get(error.code, 400), body, "text/html; charset=utf-8")
                self.send_response(303)
                self.send_header("Location", "/")
                self.send_header("Set-Cookie", f"{SESSION_COOKIE}={session.cookie}; Path=/; Max-Age={COOKIE_SECONDS}; HttpOnly; SameSite=Strict")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self._security_headers()
                self.end_headers()

            # -- routes ----------------------------------------------------
            def _handle_request(self, dispatch) -> None:
                try:
                    dispatch()
                except (ConnectionError, TimeoutError):
                    raise
                except Exception:
                    logging.getLogger(__name__).exception("Console request failed")
                    self._error(500, "INTERNAL_ERROR", "The console request failed inside the service")

            def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
                self._handle_request(self._get)

            def _get(self):
                if not self._trusted_request():
                    return
                path = self._path()
                if path.startswith("/launch/"):
                    return self._launch(path)
                if path.startswith("/assets/"):
                    return self._asset(path)
                relative = self._authenticated_path(path)
                if relative is None:
                    return
                if relative in ("", "/"):
                    return self._page()
                if relative == "/api/console":
                    return self._console_read()
                if relative == "/api/nodes/live":
                    return self._nodes_live()
                if relative == "/api/runtime-version":
                    return self._runtime_version()
                if relative == "/api/autostart":
                    try:
                        return self._json(200, autostart.status(state_dir=console.store.directory))
                    except BoardError as error:
                        return self._board_error(error)
                if relative == "/api/published-version":
                    from .published_version import published_version
                    return self._json(200, published_version())
                if relative == "/api/macro-tasks":
                    return self._macro_task_read("macro_task_list", {}, MACRO_TASK_LIST_PARAMETERS)
                if relative.startswith("/api/macro-tasks/") and relative.endswith("/timeline"):
                    # The request path is already percent-decoded once by _path().
                    identifier = relative[len("/api/macro-tasks/"):-len("/timeline")]
                    if not _MACRO_TASK_ID.match(identifier):
                        return self._error(404, "NOT_FOUND", "Not found")
                    return self._macro_task_read(
                        "macro_task_timeline", {"macroTaskId": identifier}, MACRO_TASK_TIMELINE_PARAMETERS
                    )
                if relative.startswith("/api/macro-tasks/") and relative.endswith("/goals"):
                    identifier = relative[len("/api/macro-tasks/"):-len("/goals")]
                    return self._macro_task_read("macro_task_goal_history", {"macroTaskId": identifier}, frozenset())
                if relative.startswith("/api/tasks/"):
                    session = re.fullmatch(r"/api/tasks/([A-Za-z0-9._:-]{1,128})/attempts/([A-Za-z0-9._:-]{1,128})/session", relative)
                    if session is not None:
                        return self._session_content(*session.groups())
                    return self._task(relative[len("/api/tasks/"):])
                if relative.startswith("/api/"):
                    return self._error(404, "NOT_FOUND", "Not found")
                return self._asset(relative)

            def _page(self) -> None:
                index = console.assets_dir / "index.html"
                if not index.is_file():
                    body = SETUP_PAGE.format(
                        api=f"{console.origin}/api/console",
                        detail=f"Asset directory: {console.assets_dir}",
                    ).encode()
                    return self._send(503, body, "text/html; charset=utf-8")
                body = index.read_bytes()
                self._send(200, body, "text/html; charset=utf-8", cache="no-cache")

            def _asset(self, relative: str) -> None:
                target = console.resolve_asset(relative)
                if target is None:
                    return self._error(404, "NOT_FOUND", "Not found")
                if not target.is_file():
                    # Standard single-page-app fallback: an extension-less navigation
                    # path outside the asset and API prefixes serves the same index
                    # document. Directories, /assets and /api are never guessed.
                    first = Path(relative.lstrip("/")).parts[0] if relative.strip("/") else ""
                    if (
                        not relative.endswith("/")
                        and "." not in Path(relative).name
                        and first not in ("assets", "api")
                    ):
                        return self._page()
                    return self._error(404, "NOT_FOUND", "Not found")
                body = target.read_bytes()
                content_type = ASSET_TYPES.get(target.suffix.lower(), "application/octet-stream")
                cache = "no-cache" if target.suffix.lower() == ".html" else "private, max-age=31536000, immutable"
                self._send(200, body, content_type, cache=cache)

            def _console_read(self) -> None:
                """The periodic snapshot: slim, per-session, conditional."""
                coding = self._negotiated_coding()
                if coding is None:
                    return
                try:
                    outcome = console.read_snapshot(
                        self.browser_session,
                        if_none_match=self.headers.get("If-None-Match"),
                        coding=coding,
                    )
                except BoardError as error:
                    return self._board_error(error)
                self._send_read(outcome, coding)

            def _nodes_live(self) -> None:
                """Live topology and inbound reads independent of the board cursor."""
                try:
                    view = reads.nodes_live(console.service)
                except BoardError as error:
                    return self._board_error(error)
                self._json(200, view)

            def _runtime_version(self) -> None:
                """Version facts are read only when settings explicitly asks for them."""
                from .version_info import version_info
                report = version_info(console.store.directory)
                self._json(200, report)

            def _macro_task_read(self, operation: str, fixed: dict, allowed: frozenset[str]) -> None:
                """Authenticated read-only macro task browsing; no lease, write authority or model call.

                The summary (and the timeline) is cached by its query and the board
                marker: keyset, filter and ``changed`` semantics are untouched, only
                recomputation of an unchanged answer is skipped.
                """
                coding = self._negotiated_coding()
                if coding is None:
                    return
                query = urlsplit(self.path).query
                try:
                    params = {**parse_macro_task_query(query, allowed), **fixed}
                    outcome = console.read_cache.serve(
                        kind="macroTasks",
                        key=f"{operation}:{json.dumps(params, sort_keys=True, ensure_ascii=False)}",
                        session=self.browser_session.id,
                        extra_marker=(),
                        generate=lambda: (call_operation(console.service, operation, params), None),
                        if_none_match=self.headers.get("If-None-Match"),
                        coding=coding,
                    )
                except BoardError as error:
                    return self._board_error(error)
                self._send_read(outcome, coding)

            def _session_content(self, task_id: str, attempt_id: str) -> None:
                try:
                    params = session_content.parse_query(urlsplit(self.path).query)
                    view = session_content.read(console.store, task_id, attempt_id, params)
                except BoardError as error:
                    return self._board_error(error)
                self._json(200, view)

            def _task(self, run_id: str) -> None:
                if not re.match(r"^[A-Za-z0-9._:-]{1,128}$", run_id):
                    return self._error(404, "NOT_FOUND", "Not found")
                try:
                    view = call_operation(console.service, "task_get", {"runId": run_id})["task"]
                    if view.get("resultAvailable"):
                        view = {**view, **call_operation(console.service, "task_result", {"runId": run_id})}
                except BoardError as error:
                    return self._board_error(error)
                self._json(200, view)

            def _board_error(self, error: BoardError) -> None:
                status = STATUS_BY_CODE.get(error.code, 400)
                self._error(status, error.code, error.message, error.details or None)

            def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler API
                self._handle_request(self._post)

            def _post(self):
                if not self._trusted_request():
                    return
                path = self._path()
                relative = self._authenticated_path(path)
                if relative is None:
                    return
                if relative != "/api/command":
                    return self._error(404, "NOT_FOUND", "Not found")
                if not self._write_trusted():
                    return
                body = self._read_body()
                if body is None:
                    return
                try:
                    value = json.loads(body)
                except ValueError:
                    return self._error(400, "INVALID_ARGUMENT", "The request body is not valid JSON")
                if not isinstance(value, dict):
                    return self._error(400, "INVALID_ARGUMENT", "The request body must be a JSON object")
                unknown = sorted(set(value) - {"operation", "params"})
                if unknown:
                    return self._error(400, "INVALID_ARGUMENT", f"Unknown command field: {unknown[0]}")
                operation = value.get("operation")
                if not isinstance(operation, str) or not operation:
                    return self._error(400, "INVALID_ARGUMENT", "operation is required")
                try:
                    if operation in ACCESS_OPERATIONS:
                        result, self.browser_session = console.access_command(operation, value.get("params", {}), self.browser_session)
                        self.clear_cookie = self.browser_session is None or not console.require_login
                    elif operation == "autostart_set":
                        result = console.set_autostart(value.get("params", {}), session=self.browser_session)
                    else:
                        result = console.command(operation, value.get("params", {}), session=self.browser_session)
                except BoardError as error:
                    return self._board_error(error)
                self._json(200, {"ok": True, "result": result})

            def _read_body(self) -> bytes | None:
                self._body_handled = True
                if (self.headers.get("Transfer-Encoding") or "").strip():
                    self._error(411, "INVALID_ARGUMENT", "A bounded Content-Length body is required")
                    return None
                raw = self.headers.get("Content-Length")
                try:
                    length = int(raw) if raw is not None else -1
                except ValueError:
                    length = -1
                if length < 0:
                    self._error(411, "INVALID_ARGUMENT", "A bounded Content-Length body is required")
                    return None
                if length == 0 or length > MAX_BODY_BYTES:
                    self._error(413, "MESSAGE_TOO_LARGE", f"The request body must be 1..{MAX_BODY_BYTES} bytes")
                    return None
                return self.rfile.read(length)

            def do_OPTIONS(self):  # noqa: N802 - BaseHTTPRequestHandler API
                self._error(405, "METHOD_NOT_FOUND", "Method not allowed")

            def do_PUT(self):  # noqa: N802 - BaseHTTPRequestHandler API
                self._error(405, "METHOD_NOT_FOUND", "Method not allowed")

            def do_DELETE(self):  # noqa: N802 - BaseHTTPRequestHandler API
                self._error(405, "METHOD_NOT_FOUND", "Method not allowed")

        return Handler

    # -- assets --------------------------------------------------------------
    def resolve_asset(self, relative: str) -> Path | None:
        """Validate the URL path before constructing a path under the asset root."""
        parts = relative.removeprefix("/").split("/")
        if any(part in ("", ".", "..") or any(char in part for char in "\\:\0") for part in parts):
            return None
        return self.assets_dir.joinpath(*parts)


__all__ = ["Console", "CONSOLE_OPERATIONS", "assets_ready", "default_assets_dir"]
