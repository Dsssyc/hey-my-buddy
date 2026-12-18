"""Local-board catalog callbacks injected into the embedded NodeRuntime.

The composition root (``cli/daemon.py``) wires these narrow callables into the
buddy-side runtime; neither side imports the other.
"""
from __future__ import annotations

from ..store.db import local_node_id
from ...errors import BoardError
from . import buddy_state, catalog_store


def local_catalog_snapshot(store, *, node_id=None):
    with store.db.read() as db:
        return catalog_store.local_catalog_snapshot(db, node_id=node_id)


def local_catalog_digest(store, *, node_id=None):
    with store.db.read() as db:
        return catalog_store.catalog_digest(db, node_id=node_id)


def local_refresh_harnesses(service, harnesses=None):
    from ...protocol.harness_names import HARNESS_NAMES
    names = list(HARNESS_NAMES) if not harnesses else list(harnesses)
    for name in names:
        if name not in HARNESS_NAMES:
            raise BoardError("UNSUPPORTED_HARNESS", "Expected dsh, zcode, codex or claude")
    for name in names:
        service.harnesses.refresh(name, force=True)
    return local_catalog_snapshot(service.store)


def local_set_buddy_enabled(store, changes, *, node_id=None):
    results = []
    with store.db.write() as db:
        if store.upgrading():
            raise BoardError("UPGRADE_IN_PROGRESS", "Catalog publication is fenced until upgrade verification finishes")
        node_id = local_node_id(db) if node_id is None else node_id
        for change in changes:
            identity = (change["harness"], change["provider"], change["model"], change["effort"])
            row = db.execute(
                "SELECT buddy_id FROM buddies WHERE node_id=? AND harness=? AND provider=? AND model=? AND effort=?",
                (node_id, *identity)).fetchone()
            if row is None:
                raise BoardError("NOT_FOUND", "Unknown buddy", **{key: change[key] for key in
                                                                    ("harness", "provider", "model", "effort")})
            current = buddy_state.get(db, row["buddy_id"])
            if change["enabled"] and not current["available"]:
                raise BoardError("BUDDY_UNAVAILABLE", "This buddy is not currently available",
                                 **{key: change[key] for key in ("harness", "provider", "model", "effort")})
        for change in changes:
            identity = (change["harness"], change["provider"], change["model"], change["effort"])
            db.execute(
                "UPDATE buddies SET enabled=? WHERE node_id=? AND harness=? AND provider=? AND model=? AND effort=?",
                (int(change["enabled"]), node_id, *identity))
            results.append({key: change[key] for key in ("harness", "provider", "model", "effort", "enabled")})
        if changes:
            store._append_event(db, "evaluation.published", payload={
                "kind": "remote", "counts": {"buddySettings": len(changes), "provided": ["buddySettings"]}})
        head = store._head_of(db)
    if changes:
        store._notify(head)
    with store.db.read() as db:
        digest = catalog_store.catalog_digest(db, node_id=node_id)
    return {"results": results, "catalogDigest": digest}
