"""Bounded, harness-neutral model discovery and legal buddy validation.

Harnesses own native discovery. This module validates public metadata, preserves
harness/provider/model identity, and proposes disabled buddies. Discovery never
calls a model or publishes an evaluation card.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable, Protocol

from ...errors import BoardError
from ...json_codec import canonical_json
from ...protocol.schemas import BUDDY_MODEL_FIELDS
from ..store.db import local_node_id
from ...protocol.billing import checked_fact
from ...protocol.reasons import REGISTERED_REASON_PARAMETERS, reason

MAX_TEXT = 2000
MAX_CATALOG_BYTES = 2 * 1024 * 1024
CATALOG_FILE_ENV = "HMB_MODEL_CATALOG_FILE"

#: ADR-027 rule 1: the account-status fact every harness reports per discovery.
#: The blackboard, not the harness, decides whether a reading is trusted; a
#: missing or malformed fact reads as ``unknown`` and cannot replace the catalog.
ACCOUNT_STATUSES = ("confirmed", "unknown", "not-applicable")
TRUSTED_ACCOUNT_STATUSES = ("confirmed", "not-applicable")

#: ADR-027 rule 2: one confirmed absence starts a confirmation window; only a
#: further confirmed absence after this window marks a model unavailable.
CONFIRMATION_SECONDS = 3600

#: ADR-027 rule 4: a harness catalog without a confirmed reading for this long
#: is re-read at the next health check. Unknown readings do not extend it.
CATALOG_SHELF_SECONDS = 6 * 3600

#: ADR-027 rule 3: how an operator refreshes harness catalogs and their readings.

#: The one reason every catalog-caused refusal carries. The user's independent
#: enabled gate keeps its own separate reason.
CATALOG_UNAVAILABLE_REASON = "catalog-unavailable"

# The discovery receipt crosses a process boundary. These are the reasons the
# registered native readers emit, plus the discovery carrier's wait expiry.
_DISCOVERY_REASONS = frozenset({
    "config-options-shape-unreadable", "config-shape-unreadable",
    "model-list-shape-unreadable", "model-cursor-shape-unreadable",
    "catalog.model-shape-unreadable", "native-metadata-wait-expired",
    # The single handshake that reads the Antigravity catalog is also its login check.
    "harness.login-required",
})
_WARNING_REASONS = frozenset({
    "catalog.model-identity-omitted", "catalog.model-identity-or-effort-omitted",
    "catalog.effort-directory-omitted", "catalog.model-list-unreadable",
    "catalog.initialize-incomplete", "catalog.acp-initialize-unreadable",
    "catalog.model-shape-unreadable",
})
_MODEL_REASONS = frozenset({"catalog.native-unavailable"})

#: The service's bounded native re-read uses its existing harness execution path.
class _CatalogRereadHook(Protocol):
    def __call__(self, harness: str, *, node_id: str | None = None) -> None: ...


_catalog_reread: dict[str, _CatalogRereadHook] = {}
CATALOG_REREAD_JOIN_SECONDS = 55
_catalog_reread_gate = threading.Lock()


class _CatalogRereadFlight:
    def __init__(self) -> None:
        self.finished = threading.Event()


_catalog_reread_flights: dict[tuple[str, str, str], _CatalogRereadFlight] = {}


def register_catalog_reread(directory: Path | str, hook: _CatalogRereadHook | None) -> None:
    if hook is None:
        _catalog_reread.pop(str(directory), None)
    else:
        _catalog_reread[str(directory)] = hook


def coordinate_catalog_reread(directory: Path | str, harness: str, *, reader: Callable[[], None],
                              wait: bool, timeout: float | None = None, node_id=None) -> str:
    """Claim or join one bounded harness read shared by validation and health."""
    from ..store.db import Database
    from ..service.harness_health import SCAN_SECONDS, _later
    if timeout is None:
        timeout = CATALOG_REREAD_JOIN_SECONDS
    with _catalog_reread_gate:
        with closing(Database(directory)) as database, database.write() as db:
            node_id = local_node_id(db) if node_id is None else node_id
            key = (str(directory), node_id, harness)
            flight = _catalog_reread_flights.get(key)
            joined = flight is not None
            if flight is None:
                row = db.execute('SELECT scan_after FROM harness_health WHERE node_id=? AND harness=?', (node_id, harness)).fetchone()
                window = _parse_time(row['scan_after']) if row else None
                if window is not None and datetime.now(timezone.utc) < window:
                    return 'window'
                db.execute('INSERT INTO harness_health(node_id,harness,scan_after,record_json) VALUES(?,?,?,?) '
                           'ON CONFLICT(node_id,harness) DO UPDATE SET scan_after=excluded.scan_after',
                           (node_id, harness, _later(SCAN_SECONDS),
                            canonical_json({'reason': reason('harness.not-checked', operation='probe')})))
                flight = _CatalogRereadFlight()
                _catalog_reread_flights[key] = flight
    if joined:
        if not wait:
            return 'inflight'
        return 'joined' if flight.finished.wait(timeout) else 'timeout'
    try:
        reader()
        return 'started'
    finally:
        with _catalog_reread_gate:
            _catalog_reread_flights.pop(key)
        flight.finished.set()


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except ValueError:
        return None


def pending_model_efforts(db, harness: str, provider: str, model: str, *, node_id=None) -> list[str] | None:
    """Efforts retained at first absence; retirement is an independent fact."""
    node_id = local_node_id(db) if node_id is None else node_id
    row = db.execute("SELECT pending_since FROM model_services WHERE node_id=? AND harness=? AND provider=? AND model=?",
                     (node_id, harness, provider, model)).fetchone()
    if row is None or row['pending_since'] is None:
        return None
    return [item['effort'] for item in db.execute(
        "SELECT effort FROM buddies WHERE node_id=? AND harness=? AND provider=? AND model=? AND retired=0 ORDER BY effort_rank,buddy_id",
        (node_id, harness, provider, model))]


def catalog_read_at(db, harness: str, *, node_id=None) -> str | None:
    """When an actual trusted catalog reading was applied."""
    node_id = local_node_id(db) if node_id is None else node_id
    row = db.execute("SELECT read_at FROM catalog_current WHERE node_id=? AND harness=?", (node_id, harness)).fetchone()
    return row['read_at'] if row is not None else None


def _text(value: Any, limit: int = MAX_TEXT) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _identity(value: Any, field: str, limit: int = 200) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise BoardError("CATALOG_INVALID", f"{field} must be a nonempty string of at most {limit} characters")
    return value.strip()


def _strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(item.strip() for item in value if isinstance(item, str) and item.strip()))


def _receipt_reason(value: Any, *, allowed: frozenset[str], field: str,
                    harness: str | None = None) -> dict:
    if not isinstance(value, dict) or set(value) != {"code", "params"}:
        raise BoardError("CATALOG_INVALID", f"{field} must have code and params")
    code, params = value["code"], value["params"]
    if not isinstance(code, str) or code not in allowed or not isinstance(params, dict):
        raise BoardError("CATALOG_INVALID", f"{field} has an unsupported reason")
    if set(params) != set(REGISTERED_REASON_PARAMETERS[code]) or any(
            type(item) is not str or len(item) > MAX_TEXT for item in params.values()):
        raise BoardError("CATALOG_INVALID", f"{field} has invalid reason parameters")
    if harness is not None and "harness" in params and params["harness"] != harness:
        raise BoardError("CATALOG_INVALID", f"{field} names another harness")
    return value


def discovery_payload(value: Any, *, harness: str | None = None) -> dict:
    """Check one native discovery receipt or external catalog override."""
    if not isinstance(value, dict):
        raise BoardError("CATALOG_INVALID", "The discovered catalog must be a JSON object")
    warnings = value.get("warnings", [])
    if not isinstance(warnings, list):
        raise BoardError("CATALOG_INVALID", "warnings must be a list")
    for item in warnings:
        if not isinstance(item, dict):
            raise BoardError("CATALOG_INVALID", "Each warning must be an object")
        _receipt_reason(item.get("reason"), allowed=_WARNING_REASONS, field="warning.reason")
        if "diagnostic" in item and not isinstance(item["diagnostic"], dict):
            raise BoardError("CATALOG_INVALID", "warning.diagnostic must be an object")
    payload = canonical_payload(value)
    payload["warnings"] = [{key: item[key] for key in ("reason", "diagnostic") if key in item}
                           for item in payload["warnings"]]
    if harness is not None and any(item["harness"] != harness
                                   for item in [*payload["providers"], *payload["discoveries"]]):
        raise BoardError("CATALOG_INVALID", "A harness advertised another harness identity")
    for provider in value["providers"]:
        for model in provider["models"]:
            if model.get("unavailableReason") is not None:
                _receipt_reason(model["unavailableReason"], allowed=_MODEL_REASONS,
                                field="model.unavailableReason")
            content = model.get("unavailableContent")
            if content is not None and (not isinstance(content, str) or len(content) > MAX_TEXT):
                raise BoardError("CATALOG_INVALID", "model.unavailableContent must be bounded text")
    for item in value.get("discoveries", []):
        if item.get("reason") is not None:
            _receipt_reason(item["reason"], allowed=_DISCOVERY_REASONS,
                            field="discovery.reason", harness=item["harness"])
        content = item.get("content")
        if content is not None and (not isinstance(content, str) or len(content) > MAX_TEXT):
            raise BoardError("CATALOG_INVALID", "discovery.content must be bounded text")
    return payload


def canonical_payload(value: dict) -> dict:
    """Normalize checked native metadata and internally assembled catalog facts."""
    source = _identity(value.get("source"), "source", 1024)
    raw_providers = value.get("providers")
    if not isinstance(raw_providers, list):
        raise BoardError("CATALOG_INVALID", "providers must be a list")
    providers, seen_providers = [], set()
    for entry in raw_providers:
        if not isinstance(entry, dict):
            raise BoardError("CATALOG_INVALID", "Each provider must be an object")
        harness = _identity(entry.get("harness"), "harness", 32)
        provider = _identity(entry.get("provider"), "provider")
        if (harness, provider) in seen_providers:
            raise BoardError("CATALOG_INVALID", f"Repeated catalog provider {harness}/{provider}")
        seen_providers.add((harness, provider))
        provider_efforts = _strings(entry.get("efforts"))
        raw_models = entry.get("models")
        if not isinstance(raw_models, list):
            raise BoardError("CATALOG_INVALID", f"{harness}/{provider} models must be a list")
        models, seen_models = [], set()
        for model in raw_models:
            if not isinstance(model, dict):
                raise BoardError("CATALOG_INVALID", "Each model must be an object")
            model_id = _identity(model.get("id"), "model.id")
            if model_id in seen_models:
                raise BoardError("CATALOG_INVALID", f"Repeated model {harness}/{provider}/{model_id}")
            seen_models.add(model_id)
            efforts = _strings(model.get("efforts")) if "efforts" in model else provider_efforts
            if not efforts:
                raise BoardError("CATALOG_INVALID", f"No legal efforts declared for {harness}/{provider}/{model_id}")
            context = model.get("contextWindow")
            if isinstance(context, bool) or not isinstance(context, int) or context <= 0:
                context = None
            available = model.get("available", True) is True
            native_content = model.get("unavailableContent")
            native_reason = model.get("unavailableReason")
            if not available and native_reason is None:
                native_reason = reason("catalog.native-unavailable")
            models.append({
                "id": model_id,
                "name": _text(model.get("name"), 200) or model_id,
                "description": _text(model.get("description")),
                "contextWindow": context,
                "inputModalities": _strings(model.get("inputModalities")),
                "efforts": efforts,
                "available": available,
                "unavailableReason": None if available else native_reason,
                "unavailableContent": None if available else native_content,
            })
        # The billing label the native reading established for this provider (the
        # Antigravity session's subscription tier) stays beside the identity it belongs
        # to, like ZCode's access type; a fact of any other shape is refused.
        billing = checked_fact(entry["billing"]) if "billing" in entry else None
        if "billing" in entry and billing is None:
            raise BoardError("CATALOG_INVALID", f"provider.billing must be a billing fact for {harness}/{provider}")
        providers.append({
            "harness": harness, "provider": provider,
            "displayName": _text(entry.get("displayName"), 200) or provider,
            **({"accessType": entry["accessType"]} if harness == "zcode" and
               entry.get("accessType") in ("api-key", "zhipu-coding-plan-api-key") else {}),
            **({"billing": billing} if billing is not None else {}),
            "efforts": list(dict.fromkeys(effort for model in models for effort in model["efforts"])),
            "models": models,
        })
    raw_discoveries = value.get("discoveries", [{"harness": name, "status": "complete"} for name in sorted({p["harness"] for p in providers})])
    if not isinstance(raw_discoveries, list):
        raise BoardError("CATALOG_INVALID", "discoveries must be a list")
    discoveries, seen = [], set()
    for result in raw_discoveries:
        if not isinstance(result, dict) or result.get("status") not in ("complete", "unknown"):
            raise BoardError("CATALOG_INVALID", "discovery status must be complete or unknown")
        name = _identity(result.get("harness"), "discovery.harness", 32)
        if name in seen:
            raise BoardError("CATALOG_INVALID", "Repeated harness observation")
        seen.add(name)
        # The native reading keeps its own status; the account-status fact is
        # normalized, never invented: a missing or malformed fact stays unknown.
        account_status = result.get("accountStatus")
        native_reason = result.get("reason")
        native_content = result.get("content")
        discoveries.append({"harness": name, "status": result["status"],
                            "accountStatus": account_status if account_status in ACCOUNT_STATUSES else "unknown",
                            "reason": native_reason if result["status"] == "unknown" else None,
                            "content": native_content})
    if any(p["harness"] not in seen for p in providers):
        raise BoardError("CATALOG_INVALID", "Every provider must have a harness observation")
    warnings = [{key: item[key] for key in ("reason", "harness", "content", "diagnostic") if key in item}
                for item in value.get("warnings", [])]
    return {
        "source": source,
        "harnessVersion": _text(value.get("harnessVersion"), 256) or None,
        "discoveredAt": _text(value.get("discoveredAt"), 64) or None,
        "providers": providers,
        "discoveries": discoveries,
        "warnings": warnings,
    }


def _override() -> dict | None:
    value = os.environ.get(CATALOG_FILE_ENV)
    if not value:
        return None
    path = Path(value).expanduser()
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_CATALOG_BYTES + 1)
        if len(raw) > MAX_CATALOG_BYTES:
            raise BoardError("CATALOG_INVALID", "The catalog override exceeds the metadata size bound")
        document = json.loads(raw)
        payload = discovery_payload(document)
    except OSError as error:
        raise BoardError("CATALOG_UNAVAILABLE", "The catalog override could not be read") from error
    except ValueError as error:
        raise BoardError("CATALOG_INVALID", "The catalog override is not valid JSON") from error
    # ADR-027 governs native readings, not this operator pin: the file replaces
    # discovery entirely, so the operator vouches for the account state the way
    # a harness's confirmed discovery fact would. An explicitly declared legal
    # fact (even unknown) keeps its declared meaning.
    observations = document.get("discoveries") if isinstance(document, dict) else None
    declared = {item.get("harness"): item.get("accountStatus") for item in observations
                if isinstance(item, dict)} if isinstance(observations, list) else {}
    payload["discoveries"] = [{**entry, "accountStatus": declared[entry["harness"]]
                              if declared.get(entry["harness"]) in ACCOUNT_STATUSES else "confirmed"}
                             for entry in payload["discoveries"]]
    payload["source"] = f"file:{path}"
    return payload


def discovery_available() -> bool:
    if os.environ.get(CATALOG_FILE_ENV):
        return Path(os.environ[CATALOG_FILE_ENV]).expanduser().is_file()
    from ...buddy.harnesses.registry import adapters
    return any(item.model_discovery and item.discovery_available()[0] for item in adapters().values())


def discover(*, directory: Path, harnesses: list[dict], node_id=None, nodes=None) -> dict:
    from c_two.error import CCBaseError
    from ..store.db import Database

    local = True
    if node_id is not None:
        with closing(Database(directory)) as database, database.read() as db:
            local = node_id == local_node_id(db)
    override = _override() if local else None
    if override is not None:
        return override
    from ...buddy.harnesses.registry import adapters
    providers, warnings, sources, versions, discoveries = [], [], [], [], []
    health = {record['harness']: record for record in harnesses}
    for name, instance in adapters().items():
        if not instance.model_discovery or name not in health:
            continue
        from ...harness_selection import bound
        selected_health = health[name]
        try:
            if local:
                environment = dict(os.environ)
                with bound([selected_health], environment=environment):
                    usable, _availability_detail = instance.discovery_available()
                    if not usable:
                        unavailable = selected_health["reason"]
                        warnings.append({"harness": name, "reason": unavailable})
                        discoveries.append({"harness": name, "status": "unknown", "accountStatus": "unknown",
                                            "reason": unavailable})
                        continue
                    payload = instance.discover_models(state_dir=directory)
            else:
                if nodes is None:
                    raise BoardError("C4_UNAVAILABLE", "Board networking is unavailable", nodeId=node_id)
                from . import catalog_store
                snapshot = nodes.get(node_id).refresh_harnesses([name])
                health = next((entry for entry in snapshot["harnesses"] if entry["harness"] == name), None)
                if health is None or health.get("status") != "ready":
                    raise BoardError("CATALOG_UNAVAILABLE", "Execution node supplied no ready catalog",
                                     nodeId=node_id)
                payload = catalog_store.snapshot_catalog_payload(snapshot, harness=name)
            payload = discovery_payload(payload, harness=name)
        except (BoardError, CCBaseError) as error:
            failure = reason("catalog.discovery-failed", harness=name, errorCode=str(error.code))
            warnings.append({"harness": name, "reason": failure})
            discoveries.append({"harness": name, "status": "unknown", "accountStatus": "unknown", "reason": failure})
            continue
        providers.extend(payload["providers"])
        # Preserve this native session's reading status, reason and account fact.
        native_fact = next((item for item in payload["discoveries"] if item["harness"] == name), None)
        discoveries.append({"harness": name, "status": native_fact["status"] if native_fact else "complete",
                            "accountStatus": (native_fact or {}).get("accountStatus", "unknown"),
                            **({"reason": native_fact["reason"]} if native_fact and native_fact.get("reason") is not None else {}),
                            **({"content": native_fact["content"]} if native_fact and native_fact.get("content") is not None else {})})
        warnings.extend({**item, "harness": name} for item in payload["warnings"])
        sources.append(payload["source"])
        if payload.get("harnessVersion"):
            versions.append(f"{name}:{payload['harnessVersion']}")
    return canonical_payload({
        "source": "; ".join(sources) or "native-discovery", "harnessVersion": "; ".join(versions),
        "providers": providers, "warnings": warnings, "discoveries": discoveries,
    })


def _reject_unavailable(selected: dict, *, read_at: str | None) -> BoardError:
    details = {"buddy": selected, "reason": reason("catalog-unavailable")}
    if read_at:
        details["catalogReadAt"] = read_at
    return BoardError("BUDDY_UNAVAILABLE", "The requested native model route is not available", **details)


def validate_buddy(buddy: dict, *, directory: Path, node_id=None) -> dict:
    """Validate an explicit native tuple, without selection or inference.

    A buddy absent from the recorded catalog but still awaiting disappearance
    confirmation stays acceptable (ADR-027 rule 2). When the route is missing or
    unavailable, the board borrows the service's own bounded native refresh for
    that one harness and re-checks once before rejecting (rule 3); that re-read
    shares the harness's ``scan_after`` window and single flight with
    the health scan, a concurrent request boundedly waits for an in-flight read
    and re-judges on its facts, and every outcome — including a window hit or a
    join that times out — re-judges on the facts as they are then recorded, so
    a legally published catalog is never shadowed by the stale first rejection.
    """
    if not isinstance(buddy, dict) or set(buddy) != set(BUDDY_MODEL_FIELDS):
        raise BoardError("INVALID_ARGUMENT", "buddy requires exactly harness, provider, model and effort")
    selected = {key: _identity(buddy[key], key) for key in BUDDY_MODEL_FIELDS}
    from ...buddy.harnesses.registry import adapter
    instance = adapter(selected["harness"])
    if not instance.model_discovery:
        raise BoardError("UNSUPPORTED_HARNESS", "This harness does not declare a model execution catalog")
    payload = _override() if node_id is None else None
    if node_id is None and payload is not None:
        return _check_recorded(selected, CatalogView(payload), pending_efforts=None)
    from ..store.db import Database
    from ..service.harness_health import read_health
    from . import catalog_store

    if node_id is not None:
        with closing(Database(directory)) as database, database.read() as db:
            is_local = node_id == local_node_id(db)
        if is_local and (payload := _override()) is not None:
            return _check_recorded(selected, CatalogView(payload), pending_efforts=None)
    else:
        is_local = True

    def judge():
        """One judgment over the currently recorded catalog state."""
        with closing(Database(directory)) as database, database.read() as db:
            health = read_health(db, selected["harness"], node_id=node_id)
            recorded = catalog_store.current(db, node_id=node_id)
            read_at = catalog_read_at(db, selected["harness"], node_id=node_id)
            pending_efforts = pending_model_efforts(db, selected["harness"], selected["provider"], selected["model"], node_id=node_id)
        if health["status"] != "ready":
            raise BoardError("HARNESS_UNAVAILABLE", "The harness is unavailable", harness=health,
                             reason=health["reason"])
        if recorded is None:
            raise BoardError("CATALOG_UNAVAILABLE", "No native model catalog is recorded",
                             reason=reason("catalog-unavailable"))
        try:
            return _check_recorded(selected, recorded,
                                   pending_efforts=pending_efforts)
        except BoardError as error:
            if error.code != "BUDDY_UNAVAILABLE":
                raise
            raise _reject_unavailable(selected, read_at=read_at) from None

    try:
        return judge()
    except BoardError as error:
        if error.code not in ("CATALOG_UNAVAILABLE", "BUDDY_UNAVAILABLE"):
            raise
        first = error
    hook = _catalog_reread.get(str(directory))
    if hook is None:
        raise first

    reread_issue = None

    def run_reread() -> None:
        nonlocal reread_issue
        try:
            if is_local:
                hook(selected['harness'])
            else:
                hook(selected['harness'], node_id=node_id)
        except (BoardError, OSError, ValueError, sqlite3.Error) as error:
            reread_issue = {"code": error.code if isinstance(error, BoardError) else type(error).__name__,
                            "message": str(error)}

    coordinate_catalog_reread(directory, selected["harness"], reader=run_reread, wait=True, node_id=node_id)
    # Every outcome re-judges on the facts as they are now recorded. The open
    # window and the bounded join timeout suppress only a second native read:
    # a catalog another caller legally published after this caller's first
    # judgment is already the board's current fact, and the stale first
    # rejection must not shadow it.
    try:
        return judge()
    except BoardError as error:
        if error.code in ("CATALOG_UNAVAILABLE", "BUDDY_UNAVAILABLE", "INVALID_ARGUMENT"):
            if reread_issue is not None:
                raise BoardError(error.code, error.message, **{**error.details, "rereadIssue": reread_issue}) from error
            raise
        # The re-read itself broke the harness (for example the native refresh
        # invalidated health). The fresh error and its diagnostics lead, while
        # rule 3's rejection context — catalog read time and refresh method —
        # still rides along instead of being lost at this boundary.
        raise BoardError(error.code, error.message,
                         **{**first.details, **error.details,
                            **({"rereadIssue": reread_issue} if reread_issue is not None else {})}) from error


def _check_recorded(selected: dict, view: "CatalogView", *, pending_efforts: list[str] | None) -> dict:
    model = view.lookup(selected["harness"], selected["provider"], selected["model"])
    if model is None:
        if pending_efforts:
            if selected["effort"] not in pending_efforts:
                raise BoardError("INVALID_ARGUMENT", "The requested effort is not supported by this model",
                                 legalEfforts=pending_efforts, buddy=selected)
            return selected
        raise BoardError("BUDDY_UNAVAILABLE", "The requested native model route is not available",
                         buddy=selected, reason=reason("catalog-unavailable"))
    if not model["available"]:
        raise BoardError("BUDDY_UNAVAILABLE", "The requested native model route is not available",
                         buddy=selected, reason=reason("catalog-unavailable"))
    if selected["effort"] not in model["efforts"]:
        raise BoardError("INVALID_ARGUMENT", "The requested effort is not supported by this model",
                         legalEfforts=model["efforts"], buddy=selected)
    return selected


class CatalogView:
    def __init__(self, payload: dict):
        self.payload = payload

    def lookup(self, harness: str, provider: str, model: str) -> dict | None:
        for entry in self.payload["providers"]:
            if (entry["harness"], entry["provider"]) == (harness, provider):
                return next((item for item in entry["models"] if item["id"] == model), None)
        return None

    def efforts_for(self, harness: str, provider: str, model: str) -> list[str]:
        entry = self.lookup(harness, provider, model)
        return list(entry["efforts"]) if entry else []

    def effort_ranks(self) -> dict[tuple[str, str, str], dict[str, int]]:
        """Each model's native effort order, indexed by its execution identity."""
        return {
            (entry["harness"], entry["provider"], model["id"]): {
                effort: rank for rank, effort in enumerate(model["efforts"])
            }
            for entry in self.payload["providers"]
            for model in entry["models"]
        }

    def proposed_buddies(self) -> list[dict]:
        proposals = []
        for entry in self.payload["providers"]:
            for model in entry["models"]:
                for effort in model["efforts"]:
                    capabilities = ([f"execution:{entry['harness']}", f"effort:{effort}"]
                                    + [f"input:{item}" for item in model["inputModalities"]])
                    proposals.append({
                        "harness": entry["harness"], "provider": entry["provider"], "model": model["id"], "effort": effort,
                        "available": model["available"], "unavailableReason": model["unavailableReason"],
                        "unavailableContent": model["unavailableContent"], "enabled": False,
                        "capabilities": capabilities,
                        "contextWindow": model["contextWindow"],
                        "description": model["description"][:4000],
                    })
        return proposals



def discovered_buddy_id(connection, identity: tuple[str, str, str, str, str]) -> str:
    """Retain catalog and failure identities across removal and rediscovery."""
    fields = " WHERE node_id=? AND harness=? AND provider=? AND model=? AND effort=?"
    row = connection.execute(
        "SELECT buddy_id FROM buddies" + fields + " UNION SELECT buddy_id FROM buddy_infrastructure_failures" + fields,
        (*identity, *identity),
    ).fetchall()
    if row:
        [(buddy_id,)] = row
        return buddy_id
    return new_buddy_id(identity)


def new_buddy_id(identity: tuple[str, str, str, str, str]) -> str:
    name = ":".join(identity)
    if len(name) <= 128 and all(re.fullmatch(r"[A-Za-z0-9._-]+", part) for part in identity):
        return name
    return "buddy:" + hashlib.sha256(canonical_json(identity).encode()).hexdigest()
