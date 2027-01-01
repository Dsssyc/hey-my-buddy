"""Frozen Router selection output and validation for both sides of an attempt."""
from __future__ import annotations

import unicodedata

from ..errors import BoardError
from .structured_schema import schema_issues
from .task_types import TASK_TYPES

VERSION = 21
MAX_NOTE = 4000
MAX_NOTE_BYTES = 16384
MAX_REF = 1024
MAX_REF_BYTES = 4096
MAX_REFERENCES = 32
MAX_ERRORS = 8
SUBMIT_DECISION = "submit_decision"
HARD_BOUND_CODES = frozenset({"router-out-of-bounds", "router-evidence-out-of-bounds", "router-exploration-out-of-bounds"})


def routing_facts(request: dict, *, actor: dict | None = None, include_wait: bool = True) -> dict:
    facts = {key: request.get(key) for key in
             ("routerBuddyIds", "routerIdentities", "routerBuddyId", "routerBuddy", "routerIndex",
              "routingMode", "routerRetryIntervalSeconds", "routerProblem")}
    if include_wait:
        facts["modelResponseWaitSeconds"] = request.get("modelResponseWaitSeconds")
    if actor is not None:
        facts.update(routerBuddyId=actor["buddyId"], routerBuddy=actor["buddy"],
                     routerIndex=actor["routerIndex"])
    return facts


def answer_schema(routing_mode: str, *, exploration: bool = False) -> dict:
    """The model's protocol-21 schema, independent of the frozen input's size."""
    evidence_kinds = ["preference", "statistics", "summary", "modelProfile"]
    if routing_mode == "review":
        evidence_kinds.append("file")
    properties = {
        "buddyId": {"type": ["string", "null"], "minLength": 1},
        "domainNodeId": {"type": ["string", "null"], "minLength": 1},
        "taskType": {"type": "string", "enum": list(TASK_TYPES)},
        "note": {"type": "string", "minLength": 1, "maxLength": MAX_NOTE},
        "evidence": {"type": "array", "maxItems": MAX_REFERENCES, "items": {
            "type": "object", "additionalProperties": False, "required": ["kind", "ref"],
            "properties": {
                "kind": {"type": "string", "enum": evidence_kinds},
                "ref": {"type": "string", "minLength": 1, "maxLength": MAX_REF},
            },
        }},
    }
    if exploration:
        properties["preferredBuddyId"] = {"type": "string", "minLength": 1}
    return {"type": "object", "additionalProperties": False,
            "required": list(properties), "properties": properties}


def submit_decision_schema(routing_mode: str, *, exploration: bool = False) -> dict:
    """Exposed tool schema with optional typed hints and server-side validation (ADR-044 §5).

    Declaring property types lets provider tool-call parsers (such as BigModel
    GLM models via ZCode CLI 0.18.0) decode arrays and nulls instead of
    stringifying undeclared keys, while omitting required/enum/length/item
    bounds and keeping additionalProperties: true lets missing fields, extra
    keys, unknown enums and oversized values pass client-side checks into
    SnapshotService for HMAC-signed in-turn correction.
    """
    properties = {
        "buddyId": {"type": ["string", "null"]},
        "domainNodeId": {"type": ["string", "null"]},
        "taskType": {"type": "string"},
        "note": {"type": "string"},
        "evidence": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string"},
                    "ref": {"type": "string"},
                },
                "additionalProperties": True,
            },
        },
    }
    if exploration:
        properties["preferredBuddyId"] = {"type": "string"}
    return {"type": "object", "properties": properties, "additionalProperties": True}


def submit_decision_description(routing_mode: str, *, exploration: bool = False) -> str:
    """Concise contract description paired with the permissive tool schema."""
    evidence_kinds = ["preference", "statistics", "summary", "modelProfile"]
    if routing_mode == "review":
        evidence_kinds.append("file")
    fields = (
        f"Submit the final Router decision as a JSON object with exact keys: "
        f"buddyId (legal candidate buddyId string, or null to abstain), "
        f"domainNodeId (active domain nodeId string, or null), "
        f"taskType (one of: {', '.join(TASK_TYPES)}), "
        f"note (nonempty explanation, at most {MAX_NOTE} characters and {MAX_NOTE_BYTES} UTF-8 bytes), "
        f"evidence (array of 0..{MAX_REFERENCES} objects {{\"kind\": {'|'.join(evidence_kinds)}, "
        f"\"ref\": nonempty string <= {MAX_REF} chars and <= {MAX_REF_BYTES} UTF-8 bytes}})"
    )
    if exploration:
        fields += ", preferredBuddyId (legal candidate buddyId string; required for exploration quota)"
    return (
        f"{fields}. No extra keys are allowed. "
        "Correct a rejected submission while retries remain. After acceptance, end the turn immediately."
    )


def _relative_path(ref: str) -> bool:
    parts = ref.split("/")
    if ref.startswith("/") or ".." in parts or "\\" in ref or ":" in ref or ref == ".":
        return False
    return "." not in parts and all(unicodedata.category(char) != "Cc" for char in ref)


def reselected(answer: dict) -> bool:
    """A quota-bearing, validated answer can keep, reselect or abstain."""
    return ("preferredBuddyId" in answer and answer["buddyId"] is not None
            and answer["buddyId"] != answer["preferredBuddyId"])


def first_level_domain(nodes: list[dict], node_id: str) -> str:
    """The first-level ancestor of one node in the frozen domain tree."""
    parents = {node["nodeId"]: node["parentId"] for node in nodes}
    while parents[node_id] is not None:
        node_id = parents[node_id]
    return node_id


def validate_exploration(document: dict, answer: dict) -> None:
    """Selection can move only to a kind with strictly fewer frozen samples."""
    if not reselected(answer):
        return
    domain = answer["domainNodeId"]
    level = first_level_domain(document["domainNodes"], domain) if domain is not None else None
    samples_by_kind = {}
    kind_by_id = {}
    for candidate in document["buddies"]:
        kind = (candidate["harness"], candidate["modelId"], candidate["effort"])
        kind_by_id[candidate["buddyId"]] = kind
        statistics = candidate.get("statistics") or {}
        stats = (statistics.get("overall", {}) if level is None else
                 (statistics.get("byDomain") or {}).get(level, {}))
        samples_by_kind.setdefault(kind, stats.get("samples", 0))
    chosen = kind_by_id[answer["buddyId"]]
    preferred = kind_by_id[answer["preferredBuddyId"]]
    chosen_samples, preferred_samples = samples_by_kind[chosen], samples_by_kind[preferred]
    if chosen_samples >= preferred_samples:
        raise BoardError(
            "router-exploration-out-of-bounds",
            f"$.buddyId has {chosen_samples} samples and $.preferredBuddyId has {preferred_samples}; "
            "the selected kind must have fewer samples",
            field="$.buddyId", bound="not-less-sampled",
        )


def validate_answer(raw: object, document: dict) -> dict:
    """Validate one submitted object and determine the primary error before clipping details."""
    if raw is None:
        raise BoardError("router-no-answer", "The native run submitted no Router decision")
    exploration = (document.get("exploration") or {}).get("quota") is True
    mode = document["routingMode"]
    schema = answer_schema(mode, exploration=exploration)
    properties = schema["properties"]
    errors = []
    primary = None

    def issue(field, reason, message, *, code="answer-shape", bound=None):
        nonlocal primary
        detail = {"field": field, "reason": reason, "message": message}
        errors.append(detail)
        if primary is None or primary[0] == "answer-shape" and code in HARD_BOUND_CODES:
            primary = code, detail, bound

    def shape(value, rule, path):
        for field, keyword in schema_issues(value, rule, path):
            issue(field, keyword, f"{field} violates the JSON Schema ({keyword})")

    def check_text(value, rule, path, max_bytes=None):
        if not isinstance(value, str):
            shape(value, rule, path)
            return False
        characters = len(value)
        try:
            size = len(value.encode("utf-8"))
        except UnicodeEncodeError:
            issue(path, "invalid-unicode", f"{path} has {characters} characters and contains invalid Unicode")
            return False
        limit = rule.get("maxLength")
        if characters < rule["minLength"] or limit is not None and (characters > limit or size > max_bytes):
            limits = f"1..{limit} characters and at most {max_bytes} UTF-8 bytes" if limit else "at least 1 character"
            issue(path, "length", f"{path} has {characters} characters and {size} UTF-8 bytes; use {limits}")
            return False
        return True

    if not isinstance(raw, dict):
        shape(raw, schema, "$")
    else:
        # Check the root's keys separately so evidence is visited only once.
        shape({key: None for key in raw}, {**schema, "properties": dict.fromkeys(properties, {})}, "$")
        candidates = {candidate["buddyId"] for candidate in document["buddies"]}
        domains = {node["nodeId"] for node in document["domainNodes"]}

        def check_id(field, allowed, bound):
            if field not in raw:
                return False
            value = raw[field]
            if value is None and field != "preferredBuddyId":
                return True
            path = f"$.{field}"
            if not check_text(value, properties[field], path):
                return False
            if value not in allowed:
                issue(path, bound, f"{path} is outside the frozen {'active domains' if field == 'domainNodeId' else 'candidates'}",
                      code="router-out-of-bounds", bound=bound)
                return False
            return True

        candidate_valid = check_id("buddyId", candidates, "not-a-candidate")
        if exploration:
            preferred_valid = check_id("preferredBuddyId", candidates, "not-a-candidate")
        else:
            preferred_valid = False
            unexpected = raw.get("preferredBuddyId")
            if isinstance(unexpected, str) and unexpected and unexpected not in candidates:
                issue("$.preferredBuddyId", "not-a-candidate",
                      "$.preferredBuddyId is outside the frozen candidates",
                      code="router-out-of-bounds", bound="not-a-candidate")
        domain_valid = check_id("domainNodeId", domains, "not-an-active-domain")
        if "taskType" in raw:
            shape(raw["taskType"], properties["taskType"], "$.taskType")
        if "note" in raw:
            check_text(raw["note"], properties["note"], "$.note", MAX_NOTE_BYTES)
        if "evidence" in raw:
            entries = raw["evidence"]
            if not isinstance(entries, list):
                shape(entries, properties["evidence"], "$.evidence")
            else:
                if len(entries) > MAX_REFERENCES:
                    issue("$.evidence", "maxItems",
                          f"$.evidence has {len(entries)} entries; use at most {MAX_REFERENCES}")
                item_rule = properties["evidence"]["items"]
                ref_rule = item_rule["properties"]["ref"]
                for index, entry in enumerate(entries):
                    path = f"$.evidence[{index}]"
                    if not isinstance(entry, dict):
                        shape(entry, item_rule, path)
                        continue
                    kind = entry.get("kind")
                    file_forbidden = mode == "fast" and kind == "file"
                    if file_forbidden:
                        issue(path + ".kind", "file", "Fast routing cannot cite repository files",
                              code="router-evidence-out-of-bounds")
                    item_properties = {**item_rule["properties"], "ref": {}}
                    if file_forbidden:
                        item_properties["kind"] = {}
                    safe_fields = {key: value if key == "kind" else None for key, value in entry.items()}
                    shape(safe_fields, {**item_rule, "properties": item_properties}, path)
                    if "ref" in entry:
                        ref = entry["ref"]
                        check_text(ref, ref_rule, path + ".ref", MAX_REF_BYTES)
                        if mode == "review" and kind == "file" and isinstance(ref, str) and not _relative_path(ref):
                            issue(path + ".ref", "relative-path",
                                  "Use only a checkout-relative path without a line number")
        if candidate_valid and preferred_valid and domain_valid and reselected(raw):
            try:
                validate_exploration(document, raw)
            except BoardError as error:
                issue(error.details["field"], error.details["bound"], error.message,
                      code=error.code, bound=error.details["bound"])
    if primary is not None:
        code, detail, bound = primary
        raise BoardError(code, detail["message"], field=detail["field"], errors=errors[:MAX_ERRORS],
                         **({} if bound is None else {"bound": bound}))
    return {key: raw[key] for key in properties}
