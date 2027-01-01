"""The C-Two resource implementation behind the named board operations.

``BoardService`` owns the control resource (mutations, reads, observation and
lifecycle). Every method validates its request schema, translates
:class:`BoardError` into structured JSON errors, and never exposes a generic
``dispatch(method, JSON)`` entry point.
"""
from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import os
import threading
from pathlib import Path
from typing import Any, Callable

import re

from c_two import error as rpc_error

from ...install import runtime
from ...protocol import schemas
from ...protocol.c4_relay import cached_c4_status
from ...protocol.harness_names import HARNESS_NAMES
from ..tasks import macro_tasks, micro_task, workflow as workflow_module
from ...buddy.harnesses.registry import capability_report
from ..store.db import SCHEMA_VERSION, board_id, local_node_id, resolve_execution_target, utc_now
from ...errors import BoardError
from ..store.store import BoardStore
from .live_registry import LiveRegistry

PROTOCOL_VERSION = 2

CONSOLE_NODE_OPERATIONS = frozenset({
    "node.pair", "node.revoke", "node.list", "node.rename", "node.account_scope",
    "mesh.configure", "mesh.invite", "mesh.invite_revoke", "mesh.pair",
    "node.workspace_root", "inbound.list", "inbound.stop", "inbound.revoke",
})

#: Operations exposed on ``BuddyControl``. Used for capability reporting and to
#: reject a typo loudly instead of silently ignoring it.
CONTROL_OPERATIONS = (
    "ping",
    "health",
    "capabilities",
    "accounts",
    "harness_set",
    "harness_prepare",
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
    "mesh_configure",
    "mesh_invite",
    "mesh_invite_revoke",
    "mesh_pair",
    "inbound_list",
    "inbound_stop",
    "inbound_revoke",
    "node_workspace_root",
    "service_control",
    "console",
    "reminder_settings_set",
    "maintenance_start",
    "profile_start",
    "maintenance_pending",
    "domain_rename",
    "domain_merge",
    "runtime_info",
    "storage_plan",
    "storage_apply",
    "project_relocate",
    "worker_sessions",
    "task_get",
    "task_list",
    "task_result",
    "task_cancel",
    "task_observe",
    "execution_progress",
    "execution_result",
    "execution_maintenance",
    "execution_profile",
    "message_get",
    "message_list",
    "inquiry_observe",
    "artifact_list",
    "events_read",
    "user_policy_publish",
    "selection_get",
    "selection_list",
    "model_catalog_refresh",
    "buddy_list",
    "buddy_remove",
    "workflow_create",
    "workflow_amend",
    "workflow_submit",
    "workflow_get",
    "workflow_continue",
    "workflow_cancel",
    "workflow_accept",
    "workflow_interrupt",
    "workflow_suggest",
    "macro_task_list",
    "macro_task_timeline",
    "macro_task_goal_history",
    "macro_task_pause",
    "macro_task_resume",
    "macro_task_end",
    "macro_task_deletion_preview",
    "macro_task_delete",
)

#: Pure read/observation operations that never consult harness discovery.
PURE_OBSERVATION_OPERATIONS = frozenset({
    "ping",
    "events.read",
    "task.observe",
    "task.get",
    "task.result",
    "message.get",
    "message.list",
    "artifact.list",
})


class _BaseResource:
    def __init__(self, store: BoardStore, token: str = ""):
        self.store = store
        self.token = token

    def _guard(self, operation: str, request_json: Any, handler: Callable[[dict], dict]) -> str:
        try:
            params = schemas.decode_request(request_json, f"{operation} request")
            scope = self._authenticate(params)
            path_hint = params.pop('_harnessPathHint', None)
            if scope.get('kind') == workflow_module.SERVICE_KIND and getattr(self, 'harnesses', None) is not None:
                self.harnesses.add_path_hint(path_hint)
            if scope.get("kind") == workflow_module.AGENT_KIND:
                # A request that presents an attempt-scoped credential is confined to
                # the permitted operations and to its own run, before any handler runs.
                workflow_module.WorkflowCoordinator.authorize_agent_operation(
                    self.store.workflow, operation.replace(".", "_"), params, scope
                )
            if operation in ("harness.prepare", "execution.profile", "execution.maintenance") and "nodeId" in params:
                if scope.get("kind") != workflow_module.SERVICE_KIND:
                    raise BoardError("FORBIDDEN", "Execution Node callbacks require local service authority")
                self.store.node_callback(params)
            workflow_module.set_request_scope(scope)
            try:
                common_cli = {"health", "capabilities", "harness.set", "cooling.clear", "runtime.info", "storage.plan", "storage.apply", "project.relocate", "worker.sessions", "service.control", "console"}
                if (operation.startswith(("node.", "mesh.", "inbound.")) and scope["kind"] != workflow_module.SERVICE_KIND
                        and not (scope["kind"] == workflow_module.CONSOLE_KIND and operation in CONSOLE_NODE_OPERATIONS)):
                    raise BoardError("FORBIDDEN", "Node management requires local service authority")
                if operation in common_cli or operation.startswith(("concurrency.group.", "cooling.group.", "node.", "mesh.", "inbound.")):
                    from ...protocol.requests import parse_request, dump_request
                    params = dump_request(parse_request(operation.replace(".", "_"), params, audience="service"))
                if self.store.upgrading():
                    permitted = operation in {"ping", "health", "runtime.info", "capabilities"}
                    if operation == 'capabilities' and params.get('refresh'):
                        permitted = False
                    permitted = permitted or (operation == "console" and params.get("action") == "status")
                    permitted = permitted or (operation == "service.control" and params.get("action") in {"restart", "status"})
                    if not permitted:
                        raise BoardError("UPGRADE_IN_PROGRESS", "Installation verification or recovery is in progress; rerun install to recover an interrupted installation, then retry the same command and identity")
                from ...harness_selection import bound
                health = getattr(self, 'harnesses', None)
                bind_harnesses = (
                    health is not None
                    and getattr(self, 'automatic_discovery', False)
                    and operation not in PURE_OBSERVATION_OPERATIONS
                    and not operation.startswith(("node.", "mesh.", "inbound."))
                )
                with bound(health.all()) if bind_harnesses else nullcontext():
                    result = handler(params)
            finally:
                workflow_module.clear_request_scope()
            return schemas.encode(result)
        except BoardError as error:
            return schemas.encode({"error": error.payload()})
        except RecursionError:
            return schemas.encode({"error": {"code": "INVALID_ARGUMENT", "message": "Request is too deeply nested"}})
        except Exception as error:
            if operation == "node.pair" or operation.startswith("mesh."):
                # Neither exception text nor a traceback from the credential exchange is public.
                logging.error("node.pair failed inside the service (%s)", type(error).__name__)
                return schemas.encode({"error": {"code": "INTERNAL_ERROR", "message": "Node pairing failed inside the service"}})
            logging.exception("%s failed inside the service", operation)
            detail = f"{type(error).__name__}: {str(error)[:4000]}"
            return schemas.encode(
                {"error": {"code": "INTERNAL_ERROR", "message": f"{operation} failed inside the service: {detail}"}}
            )


    def _authenticate(self, params: dict) -> dict:
        """Every operation carries the private service token, verified here.

        A caller may additionally present an attempt-scoped credential or an
        authenticated console session. An invalid scoped credential is never quietly
        replaced by the service token: presenting one is a claim of scoped authority,
        and a false claim is rejected.
        """
        import hmac as _hmac

        provided = params.pop("token", None)
        if not isinstance(provided, str) or not _hmac.compare_digest(provided, self.token or ""):
            raise BoardError("UNAUTHORIZED", "Invalid service token")
        credential = params.pop("credential", None)
        authority = params.pop(schemas.CONSOLE_AUTHORITY_FIELD, None)
        scope: dict = {"kind": workflow_module.SERVICE_KIND}
        if authority is not None:
            session_id = authority.get("sessionId") if isinstance(authority, dict) else None
            public_id = self.console_public_identity(session_id) if isinstance(session_id, str) else None
            if public_id is None:
                raise BoardError(
                    "UNAUTHORIZED",
                    "The console authority is not a registered authenticated console session; a caller-controlled "
                    "field can never substitute for Host control",
                )
            scope = {"kind": workflow_module.CONSOLE_KIND, "sessionId": public_id}
        if credential is not None:
            if scope["kind"] == workflow_module.CONSOLE_KIND:
                raise BoardError("UNAUTHORIZED", "An attempt-scoped credential cannot claim console authority")
            scope = self.store.workflow.resolve_credential(credential)
        return scope


class BoardService(_BaseResource):
    """Control resource: authoritative mutations, reads and lifecycle."""

    def __init__(
        self,
        store: BoardStore,
        *,
        live_registry: LiveRegistry,
        token: str,
        control: dict,
        on_stop: Callable[[dict], dict],
        on_restart: Callable[[dict], dict],
        console_factory: Callable[[dict], dict] | None = None,
        runtime_directory: Path | None = None,
        automatic_discovery: bool = False,
        admission_lock: threading.RLock | None = None,
        node=None,
        nodes=None,
        network=None,
    ):
        super().__init__(store)
        self.token = token
        self.live_registry = live_registry
        self.control = control
        self.on_stop = on_stop
        self.network = network
        self.nodes = nodes
        self._node_settings_lock = threading.Lock()
        self.on_restart = on_restart
        self.console_factory = console_factory
        self.runtime_directory = runtime_directory
        self.evaluation = store.evaluation
        self.decisions = store.decisions
        from .harness_health import HarnessHealth
        self.automatic_discovery = automatic_discovery
        self._admission_lock = admission_lock or threading.RLock()
        self.harnesses = HarnessHealth(store, catalog_refresh=self._refresh_harness_catalog, node=nodes.local if nodes is not None else node, nodes=nodes)
        # ADR-027 rule 3: explicit-buddy validation borrows this service's
        # own bounded native refresh for its single re-read of one harness.
        from ..catalog.catalog import register_catalog_reread
        register_catalog_reread(store.directory, self._reread_catalog_for_validation)
        from ..catalog.accounts import Accounts
        self.account_settings = Accounts(store)
        # Startup/upgrade verification must not mutate health or retained model
        # facts. A missing record projects as unknown until a Host-triggered scan.
        # Console-user authority: only a session the console itself registered can
        # present it, so a caller-controlled JSON field can never bypass Host control.
        self._console_sessions: dict[str, str] = {}
        self._console_lock = threading.Lock()
        self.node = node
        self.started_at = utc_now()

    # -- service ------------------------------------------------------------
    def ping(self, request_json: str) -> str:
        """Authenticated process liveness; deliberately no storage/runtime scan."""
        def handler(params: dict) -> dict:
            schemas.reject_unknown(params, set(), "ping")
            return {
                "status": "ok",
                "protocol": PROTOCOL_VERSION,
                "contractVersion": self.control["contract_version"],
                "schemaVersion": SCHEMA_VERSION,
                "serviceId": self.control.get("service_id"),
                "pid": os.getpid(),
                "persistenceError": self.store.persistence_error,
            }

        return self._guard("ping", request_json, handler)

    def health(self, request_json: str) -> str:
        def handler(params: dict) -> dict:
            identity = runtime.resolve_runtime()
            return {
                "status": "ok",
                "c4": cached_c4_status(),
                "protocol": PROTOCOL_VERSION,
                "contractVersion": self.control.get("contract_version"),
                "schemaVersion": SCHEMA_VERSION,
                "serviceId": self.control.get("service_id"),
                "pid": os.getpid(),
                "startedAt": self.started_at,
                "stateDir": str(self.store.directory),
                "runtimeIdentity": identity.get("identity"),
                "runtimeStable": bool(identity.get("stable")),
                "runtimeContentId": identity.get("contentId"),
                # One machine-wide concurrent-attempt ceiling shared by routing and
                # execution; ``capacity.models`` reports the per-model-service limits and
                # occupancy so a caller never has to infer which limit refused a
                # claim.
                "maxConcurrent": self.store.max_concurrent,
                "capacity": self.store.capacity_report(),
                "routingHealth": self.decisions.health_summary(),
                "activeSubscribers": (
                    int(self.control["active_subscribers"]())
                    if callable(self.control.get("active_subscribers")) else 0
                ),
                "rpcProfile": self.control.get("rpc_profile"),
                "persistenceError": self.store.persistence_error,
                "serviceIssues": self.store.service_issues(),
                "integrity": self.store.integrity(),
                "activeWork": len(self.store.active_work()["attempts"]),
                **({"localNode": self.node.call("node_info")} if self.node is not None else {}),
            }

        return self._guard("health", request_json, handler)

    def capabilities(self, request_json: str) -> str:
        def handler(params: dict) -> dict:
            from ...buddy.harnesses.registry import local_capabilities
            from .harness_health import HARNESSES
            from ...harness_selection import bound
            selected = self._catalog_node(params.get('nodeId'))
            node_id = selected['node_id'] if selected else None
            remote = selected is not None and not selected['is_local']
            if params.get('refresh', False):
                for name in [params['harness']] if params.get('harness') else HARNESSES:
                    self.harnesses.refresh(name, force=True, node_id=node_id)
            elif not remote and self.automatic_discovery and not self.store.upgrading():
                self.harnesses.kick()
            records = self.harnesses.all(node_id=node_id)
            with bound(records) if remote or self.automatic_discovery or params.get('refresh') else nullcontext():
                report, capabilities = capability_report(), local_capabilities()
            for record in records:
                if self.automatic_discovery or record['revision']:
                    report[record['harness']].update(available=record['status'] == 'ready', reason=record.get('reason'), harness=record)

            return {
                "adapters": report,
                "localCapabilities": capabilities,
                "harnesses": records,
                "operations": {"control": list(CONTROL_OPERATIONS)},
            }

        return self._guard("capabilities", request_json, handler)

    def storage_plan(self, request_json: str) -> str:
        from ..tasks import storage
        return self._guard("storage.plan", request_json, lambda params: storage.plan(self.store, params))

    def storage_apply(self, request_json: str) -> str:
        from ..tasks import storage
        return self._guard("storage.apply", request_json, lambda params: storage.apply(self.store, params))

    def project_relocate(self, request_json: str) -> str:
        from ..tasks import projects
        return self._guard("project.relocate", request_json, lambda params: projects.relocate(self.store, params))

    def runtime_info(self, request_json: str) -> str:
        def handler(params: dict) -> dict:
            destination = params.get("destination")
            return {
                "identity": runtime.resolve_runtime(),
                "runtime": runtime.describe(destination=Path(destination) if destination else None),
                "leaks": runtime.source_leaks(),
            }

        return self._guard("runtime.info", request_json, handler)

    def service_control(self, request_json: str) -> str:
        def handler(params: dict) -> dict:
            action = params["action"]
            if action == "status":
                return {"action": "status", "control": dict(self.control)}
            drain = params.get("drainSeconds",10)
            note = params.get("note")
            if action == "stop":
                return self.on_stop({"drainSeconds": drain, "note": note})
            return self.on_restart({"drainSeconds": drain, "note": note})

        return self._guard("service.control", request_json, handler)

    # -- console and evaluation ---------------------------------------------
    def console(self, request_json: str) -> str:
        def handler(params: dict) -> dict:
            action = params.get("action") or "open"
            if self.console_factory is None:
                raise BoardError("UNSUPPORTED", "This service build has no console")
            return self.console_factory({**params, "action": action})

        return self._guard("console", request_json, handler)


    def reminder_settings_view(self) -> dict:
        with self.store.db.read() as db:
            row = db.execute("SELECT silence_seconds,updated_at,revision FROM reminder_settings WHERE id=1").fetchone()
        return {"silenceSeconds": row["silence_seconds"], "updatedAt": row["updated_at"], "revision": row["revision"]}

    @staticmethod
    def _require_console():
        scope = workflow_module.current_scope()
        if scope is None or scope.get("kind") != workflow_module.CONSOLE_KIND:
            raise BoardError("UNAUTHORIZED", "Maintenance controls require an authenticated console session")

    def maintenance_start(self, request_json: str) -> str:
        def handler(params):
            self._require_console()
            schemas.reject_unknown(params, set(), "maintenance.start")
            return self.store.maintenance.trigger(manual=True)
        return self._guard("maintenance.start", request_json, handler)

    def profile_start(self, request_json: str) -> str:
        def handler(params):
            self._require_console()
            schemas.reject_unknown(params, {"modelId"}, "profile.start")
            model_id = schemas.required_string(params, "modelId", max_length=128, pattern=schemas.IDENTIFIER_PATTERN)
            return self.store.profile.trigger(model_id)
        return self._guard("profile.start", request_json, handler)

    def maintenance_pending(self, request_json: str) -> str:
        def handler(params):
            self._require_console()
            schemas.reject_unknown(params, set(), "maintenance.pending")
            from ..routing.maintenance_data import pending_count
            with self.store.db.read() as connection:
                return {"pendingMicroTaskCount": pending_count(connection)}
        return self._guard("maintenance.pending", request_json, handler)

    def domain_rename(self, request_json: str) -> str:
        def handler(params):
            self._require_console()
            schemas.reject_unknown(params, {"nodeId", "name", "definition"}, "domain.rename")
            from ..routing.maintenance_data import rename_domain
            with self.store.db.write() as connection:
                rename_domain(connection, params.get("nodeId"), params.get("name"), params.get("definition"))
                self.store._append_event(connection, "domain.renamed", payload=params)
                head = self.store._head_of(connection)
            self.store._notify(head)
            return {"nodeId": params["nodeId"]}
        return self._guard("domain.rename", request_json, handler)

    def domain_merge(self, request_json: str) -> str:
        def handler(params):
            self._require_console()
            schemas.reject_unknown(params, {"sourceId", "targetId"}, "domain.merge")
            from ..routing.maintenance_data import merge_domain
            with self.store.db.write() as connection:
                merge_domain(connection, params.get("sourceId"), params.get("targetId"))
                self.store._append_event(connection, "domain.merged", payload=params)
                head = self.store._head_of(connection)
            self.store._notify(head)
            return {"sourceId": params["sourceId"], "targetId": params["targetId"]}
        return self._guard("domain.merge", request_json, handler)

    def reminder_settings_set(self, request_json: str) -> str:
        def handler(params: dict) -> dict:
            schemas.reject_unknown(params, {"silenceSeconds"}, "reminder.settings.set")
            scope = workflow_module.current_scope()
            if scope is None or scope.get("kind") != workflow_module.CONSOLE_KIND:
                raise BoardError("UNAUTHORIZED", "Reminder settings require an authenticated console session")
            if "silenceSeconds" not in params:
                raise BoardError("INVALID_ARGUMENT", "silenceSeconds is required")
            seconds = schemas.optional_int(params, "silenceSeconds", 900, 1, 86400)
            with self.store.db.write() as db:
                row = db.execute("SELECT silence_seconds,updated_at,revision FROM reminder_settings WHERE id=1").fetchone()
                if row["silence_seconds"] == seconds:
                    return {"silenceSeconds": row["silence_seconds"], "updatedAt": row["updated_at"], "revision": row["revision"]}
                now = self.store.now()
                revision = row["revision"] + 1
                db.execute("UPDATE reminder_settings SET silence_seconds=?,updated_at=?,revision=? WHERE id=1",
                           (seconds, now, revision))
                self.store._append_event(db, "reminder.settings_changed",
                                         payload={"silenceSeconds": seconds, "revision": revision,
                                                  "actor": {"role": "console", "id": scope["sessionId"]}})
                head = self.store._head_of(db)
            self.store._notify(head)
            return {"silenceSeconds": seconds, "updatedAt": now, "revision": revision}
        return self._guard("reminder.settings.set", request_json, handler)

    def user_policy_publish(self, request_json: str) -> str:
        def handler(params: dict) -> dict:
            return self._publish_user_policy(params)
        return self._guard("user.policy.publish", request_json, handler)

    def _publish_user_policy(self, params: dict) -> dict:
        from ..evaluation import user_policy
        user_policy.require_console()
        schemas.reject_unknown(params, {"commandId", *user_policy.PATCH_FIELDS}, "user_policy.publish")
        command_id = schemas.required_string(params, "commandId", max_length=128)
        request = {key: value for key, value in params.items() if key != "commandId"}
        with self.store.db.read() as db:
            receipt = self.board_receipt(db, command_id, "user_policy.publish", request)
        if receipt is not None:
            return {**receipt, "duplicate": True}
        entries = user_policy._changes(params, "buddySettings", {"buddyId", "enabled", "alias"})
        remote_changes: dict[str, list[dict]] = {}
        local_entries = []
        with self.store.db.read() as db:
            for entry in entries:
                if "enabled" not in entry and "alias" not in entry:
                    raise BoardError("INVALID_ARGUMENT", "buddySettings requires enabled or alias",
                                     buddyId=entry["buddyId"])
                if "enabled" in entry and type(entry["enabled"]) is not bool:
                    raise BoardError("INVALID_ARGUMENT", "enabled must be a boolean", buddyId=entry["buddyId"])
                row = db.execute(
                    "SELECT b.buddy_id,b.node_id,b.harness,b.provider,b.model,b.effort,n.is_local"
                    " FROM buddies b JOIN execution_nodes n USING(node_id) WHERE b.buddy_id=?",
                    (entry["buddyId"],)).fetchone()
                if row is None:
                    raise BoardError("NOT_FOUND", "Unknown buddyId", buddyId=entry["buddyId"])
                if "enabled" in entry and not row["is_local"]:
                    remote_changes.setdefault(row["node_id"], []).append({
                        "harness": row["harness"], "provider": row["provider"],
                        "model": row["model"], "effort": row["effort"], "enabled": entry["enabled"],
                    })
                    if "alias" in entry:
                        local_entries.append({"buddyId": entry["buddyId"], "alias": entry["alias"]})
                else:
                    local_entries.append(entry)
        remote_results = []
        confirmed: dict[str, dict] = {}
        tokens: dict[str, int] = {}
        if remote_changes:
            nodes = self.nodes or getattr(self.store, "node_pool", None)
            if nodes is None:
                raise BoardError("NODE_CONTROL_UNAVAILABLE",
                                 "Execution node connections require the Board daemon")
            try:
                for node_id in remote_changes:
                    tokens[node_id] = self.store.begin_catalog_write(node_id)
                single = len(remote_changes) == 1
                for node_id, changes in remote_changes.items():
                    try:
                        handle = nodes.get(node_id)
                        reply = handle.set_local_buddy_enabled(changes)
                    except BoardError as error:
                        offline = error.code in {
                            "NODE_CONTROL_UNAVAILABLE", "C4_UNAVAILABLE", "NODE_OFFLINE",
                            "NODE_RECONNECT_BACKOFF", "NODE_CONNECT_PENDING", "NODE_CLIENT_CLOSED",
                            "NODE_CALL_CAPACITY",
                        }
                        mapped = "NODE_OFFLINE" if error.code in {"C4_UNAVAILABLE", "NODE_OFFLINE"} else (
                            "NODE_CONTROL_UNAVAILABLE" if offline else error.code)
                        if single:
                            raise BoardError(mapped, error.message, nodeId=node_id) from error
                        remote_results.append({
                            "nodeId": node_id, "status": "offline" if offline else "failed",
                            "error": {"code": mapped, "message": error.message},
                        })
                        continue
                    except Exception as error:  # transport SDK errors from an injected handle
                        from c_two.error import CCBaseError
                        if not isinstance(error, CCBaseError):
                            raise
                        offline = True
                        if single:
                            raise BoardError("NODE_CONTROL_UNAVAILABLE",
                                             f"Could not complete set_local_buddy_enabled on the execution node",
                                             nodeId=node_id, transportCode=getattr(error, "code", None)) from error
                        remote_results.append({
                            "nodeId": node_id, "status": "offline",
                            "error": {"code": "NODE_CONTROL_UNAVAILABLE",
                                      "message": "Could not reach the execution node"},
                        })
                        continue
                    confirmed[node_id] = reply
                    remote_results.append({
                        "nodeId": node_id, "status": "confirmed", "results": reply.get("results", []),
                        "catalogDigest": reply.get("catalogDigest"),
                    })
                local_params = dict(params)
                if "buddySettings" in params:
                    local_params["buddySettings"] = local_entries
                with self.store._catalog_lock:
                    with self.store.db.write() as connection:
                        receipt = self.board_receipt(connection, command_id, "user_policy.publish", request)
                        if receipt is not None:
                            return {**receipt, "duplicate": True}
                        now = self.evaluation._now()
                        for node_id, reply in confirmed.items():
                            if tokens[node_id] != self.store._catalog_generations.get(node_id, 0):
                                continue  # a newer local write superseded this response
                            for result in reply.get("results", []):
                                connection.execute(
                                    "UPDATE buddies SET enabled=? WHERE node_id=? AND harness=? AND provider=?"
                                    " AND model=? AND effort=?",
                                    (int(result["enabled"]), node_id, result["harness"], result["provider"],
                                     result["model"], result["effort"]))
                        published = user_policy.publish(self.evaluation, connection, now=now, params=local_params)
                        counts = {**published["counts"], "buddySettings": len(entries)}
                        self.store._append_event(connection, "evaluation.published",
                                                 payload={"kind": "human", "counts": counts})
                        response = {"published": True, "counts": counts, "duplicate": False,
                                    **({"remoteResults": remote_results} if remote_changes else {})}
                        self.store._store_receipt(connection, command_id, "user_policy.publish", request, response)
                        head = self.store._head_of(connection)
                    self.store._notify(head)
                return response
            finally:
                for node_id in tokens:
                    self.store.end_catalog_write(node_id)
        published = self.evaluation.user_policy_publish(params)
        return published

    def board_receipt(self, connection, command_id, operation, request):
        return self.store._receipt(connection, command_id, operation, request)

    def _catalog_node(self, node_id):
        if node_id is None:
            return None
        record = self.store.node_record(node_id)
        if record['trust_state'] != 'active':
            raise BoardError('NODE_REVOKED', 'Execution node is not trusted', nodeId=node_id)
        return record

    def _refresh_harness_catalog(self, name, record, catalog_scan_claimed=False, *, node_id=None, native=None):
        from ...protocol.reasons import reason
        from ..catalog import catalog, catalog_store
        from ...buddy.harnesses.registry import adapter
        from ...harness_selection import bound
        if node_id is not None and native is None:
            if self._catalog_node(node_id)['is_local']:
                node_id = None
            else:
                self.refresh_remote_catalog(node_id, [name], refresh=True)
                return
        if self.harnesses.get(name, node_id=node_id)['revision'] != record['revision']:
            return
        try:
            if native is None:
                observation = catalog_store.begin(self.evaluation, harnesses=[record], node_id=node_id)
                with bound([record], environment=self.harnesses.environment()):
                    if self.node is None:
                        native = adapter(name).discover_models(state_dir=self.store.directory)
                    else:
                        details = self.harnesses.node.discover(name, manual_path=record['manualPath'], include_catalog=True,
                                                            search_path=self.harnesses.environment().get('PATH'))
                        native = details.get('catalog', {})
            else:
                observation = None
            payload = catalog.discovery_payload(native, harness=name)
            native_fact = (next((item for item in payload['discoveries'] if item['harness'] == name), None)
                           if 'discoveries' in native else None)
            if native_fact is None:
                raise BoardError('CATALOG_INVALID', 'Native discovery omitted its harness observation', harness=name)
            payload['discoveries'] = [native_fact]
            if observation is None:
                observation = catalog_store.begin(self.evaluation, harnesses=[record], node_id=node_id)
            catalog_store.record(self.evaluation, payload, observation['sequence'],
                                 health_generation=(name, record['revision']), node_id=node_id)
        except (BoardError, rpc_error.CCBaseError) as error:
            if node_id is None and getattr(error, 'code', None) != 'UPGRADE_IN_PROGRESS':
                self.harnesses.invalidate(name, record['revision'],
                                          cause=reason('catalog.discovery-failed', harness=name, errorCode=str(error.code)))
            elif node_id is not None:
                self.store.record_service_issue(f'harness-catalog:{node_id}:{name}', error)
        else:
            if node_id is not None:
                self.store.clear_service_issue(f'harness-catalog:{node_id}:{name}')

    def _reread_catalog_for_validation(self, name, *, node_id=None):
        """One bounded re-read through the service's ordinary refresh path."""
        self.harnesses.refresh(name, force=True, catalog_scan_claimed=True, node_id=node_id)

    def refresh_remote_catalog(self, node_id, harnesses=None, *, refresh=True):
        """Explicitly route remote discovery into the target's own coordinator."""
        from ..catalog import catalog_store
        nodes = self.nodes or getattr(self.store, "node_pool", None)
        if nodes is None:
            raise BoardError("NODE_CONTROL_UNAVAILABLE",
                             "Execution node connections require the Board daemon")
        handle = nodes.get(node_id)
        generation = self.store.catalog_generation(node_id)
        snapshot = (handle.refresh_harnesses(harnesses) if refresh
                    else handle.get_catalog_snapshot())
        catalog_store.apply_remote_catalog_snapshot(self.store, node_id, snapshot, generation=generation)
        return snapshot

    def node_account_scope(self, request_json: str) -> str:
        from ..catalog import catalog_store

        def handler(params: dict) -> dict:
            return catalog_store.set_account_scope(self.store, params)
        return self._guard("node.account_scope", request_json, handler)

    def harness_set(self, request_json: str) -> str:
        def handler(params):
            name = params['harness']
            return {'harness': self.harnesses.set_path(name, params['path'], node_id=params.get('nodeId'))}
        return self._guard('harness.set', request_json, handler)

    def accounts(self, request_json: str) -> str:
        def handler(params):
            schemas.reject_unknown(params, set(), 'accounts')
            return {'accounts': self.account_settings.all()}
        return self._guard('accounts', request_json, handler)


    def harness_prepare(self, request_json: str) -> str:
        def handler(params):
            schemas.reject_unknown(params, {'attemptId', 'generation', 'nonce', 'commandId', 'retry', 'failedOnly', 'healthRevision'}, 'harness.prepare')
            command_id = schemas.required_string(params, 'commandId', max_length=128)
            retry = schemas.optional_bool(params, 'retry', False)
            failed_only = schemas.optional_bool(params, 'failedOnly', False)
            if retry and failed_only:
                raise BoardError('INVALID_ARGUMENT', 'A failure report cannot also request a retry')
            if (retry or failed_only) and type(params.get('healthRevision')) is not int:
                raise BoardError('INVALID_ARGUMENT', 'A pre-start failure must identify the selected health revision')
            with self.store.db.read() as db:
                attempt = self.store._verify_attempt_actor(db, params)
                if attempt['execution_state'] == 'finished' or attempt['cancel_requested_at']:
                    raise BoardError('ATTEMPT_FINISHED', 'This attempt cannot start a harness')
                name = attempt['model_harness'] or attempt['adapter']
                if name not in HARNESS_NAMES:
                    return {'harness': None}
                request = {key: params.get(key) for key in ('attemptId', 'generation', 'retry', 'failedOnly', 'healthRevision')}
                subject = self.store._subject(params['nonce'], attempt['attempt_id'])
                receipt = self.store._receipt(db, command_id, 'harness.prepare', request, subject)
                if receipt is not None:
                    return receipt
                if retry and db.execute("SELECT 1 FROM events WHERE task_id=? AND kind='harness.start_retry' AND json_extract(payload_json,'$.attemptId')=?", (attempt['task_id'], attempt['attempt_id'])).fetchone():
                    raise BoardError('HARNESS_RETRY_EXHAUSTED', 'Only one pre-model retry is permitted per attempt')
            if retry or failed_only:
                self.harnesses.invalidate(name, params.get('healthRevision'))
            record = self.harnesses.get(name) if failed_only else self.harnesses.refresh(name, force=retry, preflight=True)
            with self.store.db.write() as db:
                attempt = self.store._verify_attempt_actor(db, params)
                receipt = self.store._receipt(db, command_id, 'harness.prepare', request, subject)
                if receipt is not None:
                    return receipt
                if attempt['execution_state'] == 'finished' or attempt['cancel_requested_at']:
                    raise BoardError('ATTEMPT_FINISHED', 'This attempt cannot start a harness')
                if retry and db.execute("SELECT 1 FROM events WHERE task_id=? AND kind='harness.start_retry' AND json_extract(payload_json,'$.attemptId')=?", (attempt['task_id'], attempt['attempt_id'])).fetchone():
                    raise BoardError('HARNESS_RETRY_EXHAUSTED', 'Only one pre-model retry is permitted per attempt')
                response = {'harness': record, 'retry': retry}
                # The probe outcome is the attempt row's own fact: unknown means
                # no preflight could prove the harness ready, and a later ready
                # record clears it. A receipt-bound attempt no longer shows one.
                probe_unknown = 1 if (record.get('status') == 'unknown'
                                      or (record.get('lastProbe') or {}).get('status') == 'unknown') else 0
                if (attempt['execution_state'] not in ('finalizing', 'finished')
                        and attempt['result_json'] is None
                        and int(attempt['probe_unknown']) != probe_unknown):
                    cursor = db.execute(
                        "UPDATE attempts SET probe_unknown=?, updated_at=?, revision=revision+1"
                        " WHERE attempt_id=? AND revision=?",
                        (probe_unknown, self.store.now(), attempt['attempt_id'], attempt['revision']))
                    if cursor.rowcount != 1:
                        raise BoardError('REVISION_CONFLICT', 'The attempt changed concurrently; re-read it and retry')
                    db.execute("UPDATE tasks SET updated_at=? WHERE task_id=? AND state IN ('running','cancelling')",
                               (self.store.now(), attempt['task_id']))
                self.store._append_event(
                    db,
                    'harness.start_failed' if failed_only else 'harness.start_retry' if retry else 'harness.execution_selected',
                    task_id=attempt['task_id'],
                    payload={'attemptId': attempt['attempt_id'], 'harness': record},
                )
                self.store._store_receipt(db, command_id, 'harness.prepare', request, response, subject=subject, task_id=attempt['task_id'])
                head = self.store._head_of(db)
            self.store._notify(head)
            return response
        return self._guard('harness.prepare', request_json, handler)

    def cooling_clear(self, request_json: str) -> str:
        from ..routing.cooling import clear_cooling

        def handler(db, params):
            return clear_cooling(db, params.get('harness'), params.get('provider'),
                                 group_id=params.get('groupId'), model=params.get('model'), node_id=params.get('nodeId'))

        return self._group_operation('cooling.clear', request_json, handler)

    def concurrency_group_create(self, request_json: str) -> str:
        from ..evaluation.user_policy import concurrency_group_create

        return self._group_operation('concurrency.group.create', request_json,
                                     concurrency_group_create)

    def concurrency_group_update(self, request_json: str) -> str:
        from ..evaluation.user_policy import concurrency_group_update

        return self._group_operation('concurrency.group.update', request_json,
                                     concurrency_group_update)

    def concurrency_group_assign(self, request_json: str) -> str:
        from ..evaluation.user_policy import concurrency_group_assign

        return self._group_operation('concurrency.group.assign', request_json,
                                     concurrency_group_assign)

    def concurrency_group_delete(self, request_json: str) -> str:
        from ..evaluation.user_policy import concurrency_group_delete

        return self._group_operation('concurrency.group.delete', request_json,
                                     concurrency_group_delete)

    def cooling_group_create(self, request_json: str) -> str:
        from ..evaluation.user_policy import cooling_group_create

        return self._group_operation('cooling.group.create', request_json,
                                     cooling_group_create)

    def cooling_group_update(self, request_json: str) -> str:
        from ..evaluation.user_policy import cooling_group_update

        return self._group_operation('cooling.group.update', request_json,
                                     cooling_group_update)

    def cooling_group_assign(self, request_json: str) -> str:
        from ..evaluation.user_policy import cooling_group_assign

        return self._group_operation('cooling.group.assign', request_json,
                                     cooling_group_assign)

    def cooling_group_delete(self, request_json: str) -> str:
        from ..evaluation.user_policy import cooling_group_delete

        return self._group_operation('cooling.group.delete', request_json,
                                     cooling_group_delete)

    def network_status(self):
        if self.network is not None:
            return self.network.network_status()
        with self.store.db.read() as db:
            return {"boardId": board_id(db), "bridges": []}

    def _require_network(self):
        if self.network is None:
            raise BoardError("C4_UNAVAILABLE", "Board networking requires the Board daemon")
        return self.network

    def node_pair(self, request_json: str) -> str:
        def handler(params):
            node_id = params["nodeId"]
            with self.store.db.read() as db:
                local_id = local_node_id(db)
                identity = board_id(db)
            if node_id == local_id:
                raise BoardError("INVALID_ARGUMENT", "The local execution node cannot be paired")
            if params.get("boardId", identity) != identity:
                raise BoardError("INVALID_ARGUMENT", "Pairing credentials belong to another Board")
            self._require_network()
            bridge_id = self.network.bridges.select(params.get('bridgeId'))
            params['bridgeId'] = bridge_id
            with self.network.bridges.pin(bridge_id):
                self.network._pairing_conflict(node_id, params.get('peerBoardId'), bridge_id)
                try:
                    candidate = self.nodes.candidate(node_id, params["relayRoute"], params["token"], bridge_id=bridge_id)
                    try:
                        info = candidate.call("node_info")
                    finally:
                        candidate.client.close()
                except BoardError as error:
                    raise BoardError(error.code, "Could not verify the execution node for pairing", nodeId=node_id) from None
                if params.get("ledgerId") not in (None, info["ledgerId"]):
                    raise BoardError("NODE_LEDGER_MISMATCH", "Pairing credentials name a different dispatch ledger")
                peer_board_id = info["nodeBoardId"]
                if peer_board_id == identity or params.get("peerBoardId", peer_board_id) != peer_board_id:
                    raise BoardError("INVALID_ARGUMENT", "Pairing credentials name a different peer Board")
                params["peerBoardId"] = peer_board_id
                self.network._pairing_conflict(node_id, peer_board_id, bridge_id)
                with self.network._network_lock:
                    with self._node_settings_lock:
                        result = self.store.pair_node(params, info)
                        self.nodes.forget(node_id)
                    self.network.bridges.relay_action(bridge_id, 'allow_peer', params["relayRoute"])
                scheduler = getattr(self.network, "scheduler", None)
                if scheduler is not None:
                    scheduler.request_catalog_sync(node_id)
                    scheduler.wake()
                return result
        return self._guard("node.pair", request_json, handler)

    def node_revoke(self, request_json: str) -> str:
        def handler(params):
            with self.network._network_lock if self.network is not None else nullcontext():
                with self._node_settings_lock:
                    original = self.store.node_record(params['nodeId'])
                    try:
                        result = self.store.revoke_node(params["nodeId"])
                    finally:
                        if self.nodes is not None:
                            self.nodes.forget(params["nodeId"])
                if self.node is not None:
                    for peer in self.node.list_inbound_peers():
                        if (peer.get("peerNodeId") == params["nodeId"]
                                or (original.get("peer_board_id") and peer["boardId"] == original["peer_board_id"])):
                            self.node.revoke_inbound(peer["boardId"])
                if self.network is not None and original['bridge_id'] is not None:
                    self.network.bridges.relay_action(original['bridge_id'], 'forget_peer', f"hmb-node-{params['nodeId']}")
            return result
        return self._guard("node.revoke", request_json, handler)

    def node_list(self, request_json: str) -> str:
        def handler(_params):
            from ...console.reads import bridge_views
            status = self.network_status()
            return {"nodes": self.store.list_nodes(), "boardId": status['boardId'],
                    "bridges": bridge_views(status['bridges'])}
        return self._guard("node.list", request_json, handler)

    def node_rename(self, request_json: str) -> str:
        return self._guard("node.rename", request_json,
                           lambda params: self.store.rename_node(params["nodeId"], params["nodeAlias"]))

    def _require_mesh(self):
        mesh = getattr(self._require_network(), "mesh", None)
        if mesh is None:
            raise BoardError("C4_UNAVAILABLE", "Personal mesh is unavailable")
        return mesh

    def mesh_configure(self, request_json: str) -> str:
        def handler(params):
            from ...console.reads import bridge_views
            result = self._require_network().configure_network(params)
            return {**result, 'bridges': bridge_views(result['bridges'])}
        return self._guard("mesh.configure", request_json, handler)

    def mesh_invite(self, request_json: str) -> str:
        return self._guard("mesh.invite", request_json,
                           lambda params: self._require_mesh().invite(params.get('bridgeId'), params.get('direction', 'one-way')))

    def mesh_invite_revoke(self, request_json: str) -> str:
        return self._guard("mesh.invite_revoke", request_json,
                           lambda params: self._require_mesh().revoke_invite(params['inviteId']))

    def mesh_pair(self, request_json: str) -> str:
        return self._guard("mesh.pair", request_json,
                           lambda params: self._require_mesh().pair(params["target"]))

    def _require_local_node(self):
        if self.node is None:
            raise BoardError("C4_UNAVAILABLE", "The local execution node is unavailable")
        return self.node

    def inbound_list(self, request_json: str) -> str:
        return self._guard("inbound.list", request_json,
                           lambda _: {"attempts": self._require_local_node().list_inbound_attempts()})

    def inbound_stop(self, request_json: str) -> str:
        def handler(params):
            binding = {key: params[key] for key in ("boardId", "nodeId", "taskId", "attemptId", "generation")}
            return self._require_local_node().stop_inbound_attempt(binding, ledger_id=params["ledgerId"])
        return self._guard("inbound.stop", request_json, handler)

    def node_workspace_root(self, request_json: str) -> str:
        return self._guard("node.workspace_root", request_json,
                           lambda params: self._require_local_node().workspace_root(**params))

    def inbound_revoke(self, request_json: str) -> str:
        def handler(params):
            with self.network._network_lock if self.network is not None else nullcontext():
                peers = self._require_local_node().list_inbound_peers()
                bridge_id = next((peer.get('bridgeId') for peer in peers if peer['boardId'] == params['boardId']), None)
                result = self._require_local_node().revoke_inbound(params["boardId"])
                if self.network is not None and bridge_id is not None and result.get("peerNodeId"):
                    with self.store.db.read() as connection:
                        outbound = connection.execute(
                            "SELECT 1 FROM execution_nodes WHERE trust_state='active' AND bridge_id=?"
                            " AND (node_id=? OR peer_board_id=?) LIMIT 1",
                            (bridge_id, result['peerNodeId'], params['boardId']),
                        ).fetchone()
                    if outbound is None:
                        self.network.bridges.relay_action(bridge_id, 'forget_peer', f"hmb-node-{result['peerNodeId']}")
            return result
        return self._guard("inbound.revoke", request_json, handler)

    def _group_operation(self, operation, request_json, mutate):
        def handler(params):
            if operation != 'cooling.clear':
                from ..evaluation.user_policy import require_console
                require_console()
            command_id = operation.replace('.', '-') + ':' + params.pop('requestId')
            with self.store.db.write() as db:
                previous = self.store._receipt(db, command_id, operation, params, 'group-control')
                if previous is not None:
                    return {**previous, 'duplicate': True}
                response = {**mutate(db, params), 'duplicate': False}
                self.store._append_event(db, operation, payload=response)
                self.store._store_receipt(db, command_id, operation, params, response, subject='group-control')
                head = self.store._head_of(db)
            self.store._notify(head)
            return response
        return self._guard(operation, request_json, handler)

    def _touch_harnesses(self, buddy=None):
        if not self.automatic_discovery:
            return
        if buddy is not None:
            name = buddy["harness"]
            if self.harnesses.get(name)['status'] != 'ready':
                self.harnesses.refresh(name, force=True)
        self.harnesses.kick()

    # -- decisions ----------------------------------------------------------

    def selection_get(self, request_json: str) -> str:
        return self._guard("selection.get", request_json, self.decisions.get)

    def selection_list(self, request_json: str) -> str:
        return self._guard("selection.list", request_json, self.decisions.list_decisions)

    def model_catalog_refresh(self, request_json: str) -> str:
        def handler(params: dict) -> dict:
            from ..catalog import catalog, catalog_store

            schemas.reject_unknown(params, {"nodeId"}, "model.catalog.refresh")
            node_id = schemas.optional_string(params, "nodeId", max_length=36)
            selected = self._catalog_node(node_id)
            if self.automatic_discovery or node_id is not None:
                from .harness_health import HARNESSES

                def refresh_local():
                    for name in HARNESSES:
                        self.harnesses.refresh(name, force=True)

                if node_id is not None:
                    if selected['is_local']:
                        refresh_local()
                    else:
                        self.refresh_remote_catalog(node_id, None, refresh=True)
                else:
                    nodes = self.nodes or getattr(self.store, "node_pool", None)
                    remote_ids = ([item for item in nodes.active_ids() if item != nodes.local.node_id]
                                  if nodes is not None and getattr(nodes, "local", None) is not None else [])
                    if remote_ids:
                        with ThreadPoolExecutor(max_workers=len(remote_ids)) as executor:
                            pending = [executor.submit(self.refresh_remote_catalog, remote, None, refresh=True)
                                       for remote in remote_ids]
                            refresh_local()
                            for probe in pending:
                                probe.result()
                    else:
                        refresh_local()
                return catalog_store.response(self.evaluation, node_id=node_id)
            from ...harness_selection import bound
            observation = catalog_store.begin(self.evaluation)
            with bound(observation['harnesses']):
                discovered = catalog.discover(directory=self.store.directory, harnesses=observation['harnesses'])
            return self.evaluation.record_catalog(discovered, observation["sequence"])

        return self._guard("model.catalog.refresh", request_json, handler)

    def buddy_list(self, request_json: str) -> str:
        from ..catalog import catalog_store

        def handler(params):
            self._touch_harnesses()
            return catalog_store.buddies(self.evaluation, params)
        return self._guard("buddy.list", request_json, handler)

    def buddy_remove(self, request_json: str) -> str:
        from ..catalog import catalog_store

        return self._guard("buddy.remove", request_json,
                           lambda params: catalog_store.remove_buddies(self.evaluation, params))

    # -- micro-task workflow --------------------------------------------------
    def workflow_create(self, request_json: str) -> str:
        return self._guard("workflow.create", request_json, self.store.workflow.create)

    def workflow_amend(self, request_json: str) -> str:
        return self._guard("workflow.amend", request_json, self.store.workflow.amend)

    def workflow_submit(self, request_json: str) -> str:
        def handler(params):
            normalized = self.store.workflow.normalize_submission(params)
            with self.store.db.read() as connection:
                target = resolve_execution_target(connection, normalized.get("executionTarget", "local"))
                if target["trust_state"] != "active":
                    raise BoardError("NODE_REVOKED", "Execution target is not trusted", nodeId=target["node_id"])
            return self.store.workflow.submit_normalized(normalized,
                prepare_buddy=self._touch_harnesses)
        return self._guard("workflow.submit", request_json, handler)

    def workflow_get(self, request_json: str) -> str:
        return self._guard("workflow.get", request_json, self.store.workflow.get)


    def workflow_continue(self, request_json: str) -> str:
        def handler(params: dict) -> dict:
            return self.store.workflow.continue_run(
                params, console_authority=workflow_module.console_authority_from_scope(),
                prepare_buddy=self._touch_harnesses,
            )

        return self._guard("workflow.continue", request_json, handler)


    def workflow_cancel(self, request_json: str) -> str:
        def handler(params: dict) -> dict:
            return self.store.workflow.cancel(
                params, console_authority=workflow_module.console_authority_from_scope()
            )

        return self._guard("workflow.cancel", request_json, handler)

    def workflow_accept(self, request_json: str) -> str:
        def handler(params: dict) -> dict:
            return self.store.workflow.accept(
                params, console_authority=workflow_module.console_authority_from_scope()
            )

        return self._guard("workflow.accept", request_json, handler)

    def workflow_interrupt(self, request_json: str) -> str:
        def handler(params: dict) -> dict:
            return self.store.workflow.interrupt(
                params, console_authority=workflow_module.console_authority_from_scope()
            )

        return self._guard("workflow.interrupt", request_json, handler)





    def worker_sessions(self, request_json: str) -> str:
        from ..tasks import worker_sessions
        return self._guard("worker.sessions", request_json,
                           lambda params: worker_sessions.handle(self.store, params))

    def workflow_suggest(self, request_json: str) -> str:
        def handler(params: dict) -> dict:
            return self.store.workflow.suggest(params, scope=workflow_module.current_scope())

        return self._guard("workflow.suggest", request_json, handler)

    # -- work macro tasks ----------------------------------------------------
    def macro_task_list(self, request_json: str) -> str:
        # Read-only: no lease, no model call; an attempt-scoped credential is refused
        # by the agent operation allowlist before this handler runs.
        from ..tasks import macro_tasks

        return self._guard("macro_task.list", request_json, lambda params: macro_tasks.macro_task_list(self.store, params))

    def macro_task_timeline(self, request_json: str) -> str:
        from ..tasks import macro_tasks

        return self._guard(
            "macro_task.timeline", request_json, lambda params: macro_tasks.macro_task_timeline(self.store, params)
        )

    def macro_task_goal_history(self, request_json: str) -> str:
        return self._guard(
            "macro_task.goal_history", request_json,
            lambda params: macro_tasks.macro_task_goal_history(self.store, params),
        )

    def macro_task_pause(self, request_json: str) -> str:
        return self._guard(
            "macro_task.pause", request_json,
            lambda params: self.store.workflow.pause_macro_task(
                params, console_authority=workflow_module.console_authority_from_scope()
            ),
        )

    def macro_task_resume(self, request_json: str) -> str:
        return self._guard(
            "macro_task.resume", request_json,
            lambda params: self.store.workflow.resume_macro_task(
                params, console_authority=workflow_module.console_authority_from_scope()
            ),
        )

    def macro_task_end(self, request_json: str) -> str:
        return self._guard(
            "macro_task.end", request_json,
            lambda params: self.store.workflow.end_macro_task(
                params, console_authority=workflow_module.console_authority_from_scope()
            ),
        )

    def macro_task_deletion_preview(self, request_json: str) -> str:
        from ..tasks import macro_task_deletion

        return self._guard(
            "macro_task.deletion_preview", request_json,
            lambda params: macro_task_deletion.preview_request(
                self.store, params, console_authority=workflow_module.console_authority_from_scope()
            ),
        )

    def macro_task_delete(self, request_json: str) -> str:
        from ..tasks import macro_task_deletion

        return self._guard(
            "macro_task.delete", request_json,
            lambda params: macro_task_deletion.delete_request(
                self.store, params, console_authority=workflow_module.console_authority_from_scope()
            ),
        )

    # -- console-user authority --------------------------------------------
    def register_console_authority(self, session_id: str, public_id: str | None = None) -> None:
        import hashlib
        if not isinstance(session_id, str) or not session_id:
            raise BoardError("INVALID_ARGUMENT", "A console capability is required")
        if public_id is not None and (not isinstance(public_id, str) or re.fullmatch(r"[0-9a-f]{24}", public_id) is None):
            raise BoardError("INVALID_ARGUMENT", "A public console identity must be 24 hex characters")
        # The bearer stays only in this in-memory authorization map. Durable
        # events record the public identity, never the session credential.
        with self._console_lock:
            self._console_sessions[session_id] = public_id or hashlib.sha256(session_id.encode()).hexdigest()[:24]

    def revoke_console_authority(self, session_id: str | None = None) -> None:
        with self._console_lock:
            if session_id is None:
                self._console_sessions.clear()
            else:
                self._console_sessions.pop(session_id, None)

    def console_public_identity(self, capability: str) -> str | None:
        import hmac as _hmac
        with self._console_lock:
            sessions = tuple(self._console_sessions.items())
        return next((public for secret, public in sessions
                     if _hmac.compare_digest(capability.encode(), secret.encode())), None)

    def console_session_valid(self, session_id: str) -> bool:
        return self.console_public_identity(session_id) is not None

    # -- tasks --------------------------------------------------------------
    def task_get(self, request_json: str) -> str:
        return self._guard("task.get", request_json, self.store.task_get)

    def task_list(self, request_json: str) -> str:
        return self._guard("task.list", request_json, self.store.task_list)

    def task_result(self, request_json: str) -> str:
        return self._guard("task.result", request_json, self.store.task_result)

    def task_cancel(self, request_json: str) -> str:
        return self._guard("task.cancel", request_json, self.store.task_cancel)

    def task_observe(self, request_json: str) -> str:
        return self._guard("task.observe", request_json, self.store.task_observe)




    # -- executions ---------------------------------------------------------
    def admit_execution(self, nonce: str | None = None, task_id: str | None = None) -> dict:
        if self.automatic_discovery and not self.control.get("stopping"):
            # Refresh the queued harness before admission freezes its continuation.
            with self.store.db.read() as db:
                names = {row[0] for row in db.execute(
                    "SELECT DISTINCT t.adapter FROM tasks t JOIN workflow_runs r ON r.run_id=t.task_id"
                    " WHERE t.state='queued' AND r.target_node_id=?"
                    " AND t.queue_reason IN ('awaiting-execution','capacity','awaiting-buddy-validation')",
                    (local_node_id(db),))}
            for name in sorted(names & set(HARNESS_NAMES)):
                self.harnesses.refresh(name, preflight=True)
        params = {"taskId": task_id} if task_id else {}
        self.store.workflow.prepare_continuation_workspace(params)
        self.store.workflow.prepare_dispatch(params)
        with self._admission_lock:
            if self.control.get("stopping") or self.control.get("restart_requested"):
                return {"claim": None, "reason": "service-stopping"}
            return self.store.admit_execution(
                nonce, task_id=task_id,
                dispatch_prepared=True)

    def execution_profile(self, request_json: str) -> str:
        return self._guard("execution.profile", request_json, self.store.profile.answer)

    def execution_maintenance(self, request_json: str) -> str:
        return self._guard("execution.maintenance", request_json, self.store.maintenance.answer)

    # -- messages -----------------------------------------------------------
    def message_get(self, request_json: str) -> str:
        return self._guard("message.get", request_json, self.store.message_get)

    def message_list(self, request_json: str) -> str:
        return self._guard("message.list", request_json, self.store.message_list)

    def inquiry_observe(self, request_json: str) -> str:
        def handler(params: dict) -> dict:
            from ..tasks.inquiry import observe

            return observe(self.store, params, live_registry=self.live_registry)

        return self._guard("inquiry.observe", request_json, handler)

    def artifact_list(self, request_json: str) -> str:
        return self._guard("artifact.list", request_json, self.store.artifact_list)

    # -- events -------------------------------------------------------------
    def events_read(self, request_json: str) -> str:
        return self._guard("events.read", request_json, self.store.events_read)


def call_operation(service: Any, operation: str, params: dict) -> dict:
    """Call one named operation in-process and raise :class:`BoardError` on failure.

    The console HTTP surface and the in-process test harness both call this, so a
    browser command reaches exactly the same validated operation, token check and
    transaction as the C-Two/CLI route. There is no second SQL path and no
    ``dispatch(method, JSON)`` facade: the name is resolved against the resource.
    """
    if not isinstance(operation, str) or operation.startswith("_") or not hasattr(service, operation):
        raise BoardError("METHOD_NOT_FOUND", f"Unknown operation {operation!r}")
    # The same private token the transport carries is presented here, so an
    # in-process call exercises exactly the same authentication path.
    payload = {**params, "token": getattr(service, "token", "")}
    raw = getattr(service, operation)(json.dumps(payload, ensure_ascii=False))
    value = json.loads(raw)
    if isinstance(value, dict) and "error" in value:
        error = value["error"]
        details = error.get("details") if isinstance(error.get("details"), dict) else {}
        raise BoardError(error.get("code", "SERVICE_ERROR"), error.get("message", "operation failed"), **details)
    return value
