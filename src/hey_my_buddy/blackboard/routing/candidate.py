"""Current hard bounds shared by candidate scans and routing projections."""
from __future__ import annotations

import json

from ...protocol import schemas
from ...protocol.capabilities import buddy_capabilities
from .quota_routing import cooling
from ..store.db import local_node_id


def node_has_pins(connection, node_id):
    return connection.execute(
        "SELECT 1 FROM evaluation_preferences p JOIN buddies b USING(buddy_id)"
        " WHERE p.mode='pin' AND b.node_id=? LIMIT 1", (node_id,),
    ).fetchone() is not None


def candidate_bound(connection, candidate, request, now, *, frozen=None,
                    require_health=True, apply_preferences=True, check_cooling=True, has_pins=None):
    target_node_id = request.get("targetNodeId")
    if target_node_id is None:
        target_node_id = local_node_id(connection)
    if candidate is None:
        return "unavailable"
    if candidate["node_id"] != target_node_id:
        return "execution-target"
    if frozen is not None and (frozen.get("nodeId", target_node_id) != candidate["node_id"]
                               or any(candidate[key] != frozen[key] for key in schemas.BUDDY_MODEL_FIELDS)):
        return "identity-changed"
    if not candidate["enabled"]:
        return "disabled"
    if not candidate["catalog_available"]:
        return "unavailable"
    if require_health and candidate['harness_status'] != 'ready':
        return "harness-unavailable"
    if request.get("codingOnly", True) and candidate["harness"] not in schemas.CODING_HARNESSES:
        return "constraints"
    if any(candidate[key] != value for key, value in request.get("constraints", {}).items()):
        return "constraints"
    capabilities = buddy_capabilities(candidate["harness"], json.loads(candidate["capabilities_json"]))
    if not set(request.get("requiredCapabilities", [])) <= set(capabilities):
        return "capability-missing"
    if apply_preferences:
        preference = connection.execute("SELECT mode FROM evaluation_preferences WHERE buddy_id=?",
                                        (candidate["buddy_id"],)).fetchone()
        if preference and preference[0] == "exclude":
            return "excluded"
        if has_pins is None:
            has_pins = node_has_pins(connection, target_node_id)
        if has_pins and (not preference or preference[0] != "pin"):
            return "not-pinned"
    if any(candidate["node_id"] == excluded.get("nodeId", target_node_id)
           and all(candidate[key] == excluded[key] for key in ("harness", "provider", "model"))
           for excluded in request.get("routingBasis", {}).get("overloadedModelServices", [])):
        return "overloaded"
    if check_cooling and cooling(connection, candidate, now=now) is not None:
        return "quota-exhausted"
    return None
