"""Strict single-line wire links for personal meshes and one-use invitations."""
from __future__ import annotations

import base64
import re
import unicodedata
from urllib.parse import urlsplit

from ..json_codec import canonical_json, decode_strict_json


_SEED = re.compile(r"iroh://[0-9a-f]{32,128}\Z")
_TOKEN = re.compile(r"[0-9a-f]{64}\Z")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_ROUTE = re.compile(r"hmb-pair-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\Z")


def _text(value: object, *, limit: int = 512) -> bool:
    return isinstance(value, str) and 0 < len(value.encode("utf-8")) <= limit and not any(
        ord(char) < 32 for char in value
    )


def encode_link(scheme: str, fact: dict) -> str:
    _validate_link(scheme, fact)
    raw = canonical_json(fact).encode("utf-8")
    if len(raw) > 4096:
        raise ValueError("mesh link exceeds 4096 bytes")
    return f"{scheme}://" + base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def decode_link(link: str, scheme: str) -> dict:
    if scheme not in ("hmb-pair", "hmb-bridge"):
        raise ValueError("unknown mesh link scheme")
    prefix = f"{scheme}://"
    if not isinstance(link, str) or not link.startswith(prefix) or len(link) > 5500:
        raise ValueError("invalid mesh link")
    payload = link[len(prefix):]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", payload):
        raise ValueError("invalid mesh link encoding")
    raw = base64.b64decode(payload + "=" * (-len(payload) % 4), altchars=b"-_", validate=True)
    if len(raw) > 4096 or base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != payload:
        raise ValueError("invalid mesh link encoding")
    fact = decode_strict_json(raw)
    if canonical_json(fact).encode("utf-8") != raw:
        raise ValueError("non-canonical mesh link")
    if not isinstance(fact, dict) or type(fact.get("v")) is not int or fact["v"] != 1:
        raise ValueError("unsupported mesh link")
    _validate_link(scheme, fact)
    return fact


def _validate_link(scheme: str, fact: dict) -> None:
    if scheme == "hmb-pair":
        validate_invite(fact)
    elif scheme == "hmb-bridge":
        validate_bridge(fact)
    else:
        raise ValueError("unknown mesh link scheme")


def validate_bridge(fact: dict) -> None:
    if (not isinstance(fact, dict)
            or set(fact) not in ({"v", "bridge", "bridgeToken"}, {"v", "bridge", "bridgeToken", "label"})
            or type(fact["v"]) is not int or fact["v"] != 1):
        raise ValueError("invalid bridge link fields")
    bridge = fact["bridge"]
    if not _text(bridge, limit=1024) or any(char.isspace() for char in bridge):
        raise ValueError("invalid bridge URL")
    try:
        parsed = urlsplit(bridge)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.fragment or parsed.port == 0):
            raise ValueError("invalid bridge URL")
    except ValueError:
        raise ValueError("invalid bridge URL") from None
    if not _text(fact["bridgeToken"], limit=1024):
        raise ValueError("invalid bridge token")
    if "label" in fact and (not _text(fact["label"], limit=128)
                            or any(unicodedata.category(char) == "Cc" for char in fact["label"])):
        raise ValueError("invalid bridge label")


def validate_mesh(fact: dict) -> None:
    if (not isinstance(fact, dict) or set(fact) != {"v", "bridge", "bridgeToken", "clusterSecret", "seeds"}
            or type(fact["v"]) is not int or fact["v"] != 1):
        raise ValueError("invalid mesh link fields")
    validate_bridge({"v": 1, "bridge": fact["bridge"], "bridgeToken": fact["bridgeToken"]})
    if not isinstance(fact["clusterSecret"], str) or _TOKEN.fullmatch(fact["clusterSecret"]) is None:
        raise ValueError("invalid cluster secret")
    seeds = fact["seeds"]
    if not isinstance(seeds, list) or not 1 <= len(seeds) <= 9 or any(
        not isinstance(seed, str) or _SEED.fullmatch(seed) is None for seed in seeds
    ) or len(set(seeds)) != len(seeds):
        raise ValueError("invalid mesh seeds")


def validate_invite(fact: dict) -> None:
    if not isinstance(fact, dict):
        raise ValueError("invalid invitation fields")
    if set(fact) not in ({"v", "nodeId", "boardId", "nodeName", "pairRoute", "seedUrl", "inviteId", "inviteSecret", "direction"},
                         {"v", "nodeId", "boardId", "nodeName", "pairRoute", "seedUrl", "inviteId", "inviteSecret", "direction", "mesh"}):
        raise ValueError("invalid invitation fields")
    if fact["direction"] not in ("one-way", "bidirectional"):
        raise ValueError("invalid invitation direction")
    if type(fact["v"]) is not int or fact["v"] != 1 or not isinstance(fact["nodeId"], str) or _UUID.fullmatch(fact["nodeId"]) is None:
        raise ValueError("invalid invitation node")
    if not isinstance(fact["boardId"], str) or _UUID.fullmatch(fact["boardId"]) is None:
        raise ValueError("invalid invitation board")
    if not _text(fact["nodeName"], limit=128) or fact["pairRoute"] != f"hmb-pair-{fact['nodeId']}":
        raise ValueError("invalid invitation identity")
    if not isinstance(fact["seedUrl"], str) or _SEED.fullmatch(fact["seedUrl"]) is None:
        raise ValueError("invalid invitation seed")
    if not isinstance(fact["inviteId"], str) or _UUID.fullmatch(fact["inviteId"]) is None:
        raise ValueError("invalid invitation id")
    if not isinstance(fact["inviteSecret"], str) or _TOKEN.fullmatch(fact["inviteSecret"]) is None:
        raise ValueError("invalid invitation secret")
    if "mesh" in fact:
        validate_mesh(fact["mesh"])
