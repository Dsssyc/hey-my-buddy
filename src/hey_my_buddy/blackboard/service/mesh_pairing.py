"""Recoverable personal-mesh pairing on an isolated unauthenticated CRM."""
from __future__ import annotations

from collections import deque
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import platform
import re
import secrets
import sys
import threading
import time
import uuid

import c_two as cc
from c_two import error as rpc_error

from ...errors import BoardError
from ...json_codec import canonical_json
from ...protocol.c4_relay import (
    network_config_path, node_credential_path, read_private_json, write_private_json,
)
from ...protocol.contracts import CONTRACT_VERSION
from ...protocol.mesh_link import decode_link, encode_link
from ...protocol.node_control import (
    MAX_PAIRING_BYTES, NodePairing, decode_pairing_fact, encode_envelope,
)

_PAIR_ROUTE = re.compile(r"hmb-pair-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\Z")
_INVITE_TTL = 600
_REPLAY_TTL = 60
_STATE_KEYS = frozenset({"invites", "claims"})


def _hash(secret: str) -> str:
    return hashlib.sha256(bytes.fromhex(secret)).hexdigest()


def _paired_at(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class _PairingResource:
    def __init__(self, owner: MeshPairing):
        self.owner = owner

    def _call(self, method, payload):
        try:
            fact = decode_pairing_fact(method, "request", payload)
            result = getattr(self.owner, "_in_" + method)(fact)
        except BoardError as error:
            result = {"error": {"code": error.code, "message": error.message}}
        except ValueError:
            result = {"error": {"code": "INVALID_ARGUMENT", "message": "Invalid pairing request"}}
        if len(canonical_json(result).encode("utf-8")) > MAX_PAIRING_BYTES:
            raise AssertionError("pairing response exceeds its wire bound")
        return encode_envelope(result)

    def preview(self, request):
        return self._call("preview", request)

    def claim_invite(self, request):
        return self._call("claim_invite", request)


class MeshPairing:
    def __init__(self, directory, *, node_id, board_id, node_name, network_status,
                 configure_network, grant_inbound, verify_node, commit_outbound, upgrading, local_info,
                 revoke_inbound=None):
        self.directory = directory
        self.node_id = node_id
        self.board_id = board_id
        self.node_name = node_name
        self.network_status = network_status
        self.configure_network = configure_network
        self.grant_inbound = grant_inbound
        self.revoke_inbound = revoke_inbound
        self.verify_node = verify_node
        self.commit_outbound = commit_outbound
        self.local_info = local_info
        self.upgrading = upgrading
        self.path = directory / "network" / "pairing.json"
        self._lock = threading.RLock()
        self._rates = {}
        try:
            state = read_private_json(self.path)
        except FileNotFoundError:
            state = {"invites": {}, "claims": {}}
        if set(state) == {"incoming", "outgoing", "invites"}:
            state = {"invites": state["invites"], "claims": {}}
        if not isinstance(state, dict) or set(state) != _STATE_KEYS:
            raise ValueError("invalid private pairing state")
        self._state = state

    def _save(self):
        write_private_json(self.path, self._state)

    def _prune(self):
        """Keep completed and expired history only through the replay windows."""
        now = time.time()
        invites = self._state["invites"]
        claims = self._state["claims"]
        before = (len(invites), len(claims))
        for key, record in tuple(invites.items()):
            deadline = record.get("claimAt", record["expiresAt"]) + (
                _REPLAY_TTL if "claimAt" in record else 0)
            if now >= deadline:
                del invites[key]
        for key, record in tuple(claims.items()):
            deadline = (record["completedAt"] if record["status"] == "complete" else
                        record["expiresAt"]) + _REPLAY_TTL
            if now >= deadline:
                del claims[key]
        return before != (len(invites), len(claims))

    def _ready(self):
        if self.upgrading():
            raise BoardError("UPGRADE_IN_PROGRESS", "Pairing is fenced during upgrade")

    def _rate(self, method: str):
        limit = 120 if method == "preview" else 32
        now = time.monotonic()
        with self._lock:
            history = self._rates.setdefault(method, deque())
            while history and history[0] <= now - 60:
                history.popleft()
            if len(history) >= limit:
                raise BoardError("PAIRING_RATE_LIMITED", "Too many pairing requests")
            history.append(now)

    def _identity(self):
        return {"nodeId": self.node_id, "nodeName": self.node_name(), "boardId": self.board_id,
                "platform": sys.platform, "arch": platform.machine(), "contractVersion": CONTRACT_VERSION,
                "relayRoute": f"hmb-node-{self.node_id}"}

    def register_relay(self, url, ipc_root):
        runtime = cc.Runtime(inherit_env=False)
        try:
            if ipc_root is not None:
                runtime.set_local_endpoint(root=ipc_root)
            runtime.set_relay_anchor(url)
            runtime.set_server(admission_hook=lambda _: cc.AdmissionDecision.allow(),
                               max_payload_size=2 * MAX_PAIRING_BYTES,
                               outcome_max_retained_bytes=4 * MAX_PAIRING_BYTES)
            runtime.register(NodePairing, _PairingResource(self), name=f"hmb-pair-{self.node_id}",
                             concurrency=cc.ConcurrencyConfig(mode="parallel"))
        except BaseException:
            runtime.shutdown(timeout=5)
            raise
        return runtime

    def _rpc(self, route: str, method: str, fact: dict):
        if _PAIR_ROUTE.fullmatch(route) is None or route == f"hmb-pair-{self.node_id}":
            raise BoardError("INVALID_ARGUMENT", "Invalid pairing route")
        self._ready()
        try:
            endpoint = read_private_json(self.directory / "network" / "relay.json")
        except FileNotFoundError:
            raise BoardError("C4_UNAVAILABLE", "Local mesh relay is offline") from None
        runtime = cc.Runtime(inherit_env=False)
        with ExitStack() as resources:
            resources.callback(runtime.shutdown, timeout=5)
            if endpoint["ipcRoot"] is not None:
                runtime.set_local_endpoint(root=endpoint["ipcRoot"])
            proxy = runtime.connect(NodePairing, address=endpoint["url"], name=route, timeout=3)
            resources.callback(cc.close, proxy)
            with cc.with_call_options(proxy, timeout=3) as client:
                with encode_envelope(fact) as request, getattr(client, method)(request) as response:
                    return decode_pairing_fact(method, "response", response)

    def _check_preview(self, route: str, preview: dict):
        if (preview["nodeId"] != _PAIR_ROUTE.fullmatch(route)[1] or preview["nodeId"] == self.node_id
                or preview["boardId"] == self.board_id or preview["contractVersion"] != CONTRACT_VERSION
                or preview["relayRoute"] != f"hmb-node-{preview['nodeId']}"):
            raise BoardError("NODE_IDENTITY_MISMATCH", "Pairing preview names another node or contract")
        return preview

    def _in_preview(self, _fact):
        self._ready()
        self._rate("preview")
        return self._identity()

    def _credential_response(self, record):
        if "response" not in record:
            info = self.local_info()
            if info["nodeId"] != self.node_id or info["nodeBoardId"] != self.board_id:
                raise BoardError("NODE_IDENTITY_MISMATCH", "Local node identity changed during pairing")
            record["response"] = {"token": record["nodeToken"], "ledgerId": info["ledgerId"],
                                  "relayRoute": f"hmb-node-{self.node_id}", "nodeBoardId": self.board_id,
                                  "nodeName": info["nodeName"], "platform": info["platform"], "arch": info["arch"]}
            self._save()
        return record["response"].copy()

    def _commit(self, peer, token):
        node_id, board_id = peer["nodeId"], peer["boardId"]
        path = node_credential_path(self.directory, node_id)
        try:
            existing = read_private_json(path)
        except FileNotFoundError:
            existing = None
        if existing is not None and existing["token"] != token:
            raise BoardError("PAIRING_CONFLICT", "Existing node credentials cannot rotate during pairing")
        info = self.verify_node(node_id, token, board_id)
        if info["nodeId"] != node_id or info["nodeBoardId"] != board_id:
            raise BoardError("NODE_IDENTITY_MISMATCH", "Verified node differs from the frozen peer")
        params = {"nodeId": node_id, "nodeName": info["nodeName"], "relayRoute": f"hmb-node-{node_id}",
                  "token": token, "peerBoardId": board_id}
        return self.commit_outbound(params, info)

    def _in_claim_invite(self, fact):
        self._ready()
        self._rate("claim_invite")
        if (fact["initiatorNodeId"] == self.node_id or fact["initiatorBoardId"] == self.board_id
                or fact["contractVersion"] != CONTRACT_VERSION
                or ("reverseToken" in fact) != fact["bidirectional"]):
            raise BoardError("INVALID_ARGUMENT", "Invalid invitation claimant")
        if fact["bidirectional"] and (
                fact["reverseRelayRoute"] != f"hmb-node-{fact['initiatorNodeId']}"
                or fact["reverseInputRoute"] != f"hmb-board-input-{fact['initiatorBoardId']}"):
            raise BoardError("NODE_IDENTITY_MISMATCH", "Reciprocal routes do not match the claimant")
        with self._lock:
            record = self._state["invites"].get(fact["inviteId"])
            if record is None or ("claimant" not in record and time.time() >= record["expiresAt"]):
                raise BoardError("PAIRING_INVITE_EXPIRED", "Invitation has expired")
            if not secrets.compare_digest(record["secretHash"], _hash(fact["inviteSecret"])):
                raise BoardError("PAIRING_INVITE_INVALID", "Invitation secret did not match")
            claimant = {key: fact[key] for key in ("initiatorNodeId", "initiatorBoardId", "initiatorNodeName",
                                                  "initiatorPlatform", "initiatorArch", "bidirectional",
                                                  "contractVersion")}
            for key in ("reverseToken", "reverseRelayRoute", "reverseInputRoute"):
                if key in fact:
                    claimant[key] = fact[key]
            if "claimant" not in record:
                record["claimant"] = claimant
                record["claimAt"] = int(time.time())
                record["nodeToken"] = secrets.token_hex(32)
                record["status"] = "claiming"
                self._save()
            elif record["claimant"] != claimant:
                raise BoardError("PAIRING_INVITE_CLAIMED", "Invitation belongs to another or expired claim")
            elif time.time() >= record["claimAt"] + _REPLAY_TTL:
                raise BoardError("PAIRING_INVITE_EXPIRED", "Invitation replay has expired")
            if record["status"] == "complete":
                return self._credential_response(record)
            response = self._credential_response(record)
            inbound = {"boardId": fact["initiatorBoardId"], "token": record["nodeToken"],
                       "peerNodeId": fact["initiatorNodeId"], "peerNodeName": fact["initiatorNodeName"],
                       "pairedAt": _paired_at(record["claimAt"]), "state": "active"}
            peer = {"nodeId": fact["initiatorNodeId"], "boardId": fact["initiatorBoardId"]}
        self.grant_inbound(inbound)
        if fact["bidirectional"]:
            self._commit(peer, fact["reverseToken"])
        with self._lock:
            record["status"] = "complete"
            record.setdefault("completedAt", int(time.time()))
            self._save()
        return response

    def configure(self, network):
        self._ready()
        return self.configure_network(network)

    def _mesh_config(self):
        try:
            config = read_private_json(network_config_path(self.directory))
        except FileNotFoundError:
            return None
        if not all(config.get(key) for key in ("bridge", "bridgeToken", "clusterSecret")):
            return None
        return config

    def _mesh_seeds(self, status):
        seeds = [status["seedUrl"]]
        for peer in status.get("peers", []):
            if peer.get("status") != "Alive" or peer.get("relay_id") == status.get("relayId"):
                continue
            endpoint = peer.get("address", {}).get("iroh")
            seed = f"iroh://{endpoint['endpoint_id']}" if endpoint and endpoint.get("endpoint_id") else None
            if seed and seed not in seeds:
                seeds.append(seed)
            if len(seeds) == 9:
                break
        return seeds

    def invite(self):
        self._ready()
        status = self.network_status()
        if not status["running"] or not status["seedUrl"]:
            raise BoardError("C4_UNAVAILABLE", "A running mesh with a seed is required")
        invite_id, secret = str(uuid.uuid4()), secrets.token_hex(32)
        fact = {"v": 1, "nodeId": self.node_id, "nodeName": self.node_name(),
                "pairRoute": f"hmb-pair-{self.node_id}", "seedUrl": status["seedUrl"],
                "inviteId": invite_id, "inviteSecret": secret}
        config = self._mesh_config()
        if config is not None:
            fact["mesh"] = {"v": 1, "bridge": config["bridge"], "bridgeToken": config["bridgeToken"],
                            "clusterSecret": config["clusterSecret"], "seeds": self._mesh_seeds(status)}
        with self._lock:
            self._prune()
            if len(self._state["invites"]) >= 32:
                raise BoardError("PAIRING_BUSY", "Too many outstanding invitations")
            self._state["invites"][invite_id] = {"secretHash": _hash(secret),
                                                  "expiresAt": int(time.time()) + _INVITE_TTL}
            self._save()
        return {"link": encode_link("hmb-pair", fact), "inviteId": invite_id,
                "expiresAt": self._state["invites"][invite_id]["expiresAt"]}

    def _join_mesh(self, mesh):
        network = {key: mesh[key] for key in ("bridge", "bridgeToken", "clusterSecret", "seeds")}
        status = self.network_status()
        try:
            local = read_private_json(network_config_path(self.directory))
        except FileNotFoundError:
            local = None
        if local is None:
            self.configure_network(network)
            return
        identity = (mesh["bridge"], mesh["bridgeToken"], mesh["clusterSecret"])
        if (local.get("bridge"), local.get("bridgeToken"), local.get("clusterSecret")) != identity:
            raise BoardError("MESH_CONFLICT", "Local networking is configured for a different mesh")
        if not status.get("running"):
            self.configure_network(network)
            return
        existing = [seed for seed in local.get("seeds", []) if isinstance(seed, str)]
        merged = list(dict.fromkeys([*existing, *mesh["seeds"]]))
        if merged != existing:
            write_private_json(network_config_path(self.directory), {**local, "seeds": merged})

    def pair(self, target, *, direction="one-way"):
        self._ready()
        if direction not in ("one-way", "bidirectional"):
            raise BoardError("INVALID_ARGUMENT", "Invalid pairing direction")
        if not isinstance(target, str) or not target.startswith("hmb-pair://"):
            raise BoardError("INVALID_ARGUMENT", "Target must be an hmb-pair:// invitation")
        try:
            invitation = decode_link(target, "hmb-pair")
        except ValueError as error:
            raise BoardError("INVALID_ARGUMENT", "Target must be an hmb-pair:// invitation") from error
        if "mesh" in invitation:
            self._join_mesh(invitation["mesh"])
        route = invitation["pairRoute"]
        deadline = time.monotonic() + 8
        while True:
            try:
                preview = self._check_preview(route, self._rpc(route, "preview", {}))
                break
            except BoardError as error:
                if error.code != "C4_UNAVAILABLE" or time.monotonic() >= deadline:
                    raise
            except (OSError, rpc_error.CCBaseError):
                if time.monotonic() >= deadline:
                    raise
            time.sleep(0.2)
        if preview["nodeId"] != invitation["nodeId"] or preview["nodeName"] != invitation["nodeName"]:
            raise BoardError("NODE_IDENTITY_MISMATCH", "Invitation differs from its live node")
        bidirectional = direction == "bidirectional"
        with self._lock:
            self._prune()
            record = self._state["claims"].get(invitation["inviteId"])
            if record is not None:
                if (record["peer"]["nodeId"] != preview["nodeId"]
                        or record["direction"] != direction):
                    raise BoardError("PAIRING_CONFLICT", "Invitation claim conflicts with another attempt")
                if record["status"] == "complete":
                    return {"requestId": record["requestId"], "status": "complete", "peer": record["peer"]}
            elif node_credential_path(self.directory, preview["nodeId"]).exists():
                raise BoardError("PAIRING_CONFLICT", "Node is already paired")
            if record is None:
                now = int(time.time())
                own = self._identity()
                record = {"requestId": str(uuid.uuid4()), "direction": direction, "peer": preview,
                          "initiatorToken": secrets.token_hex(32) if bidirectional else None,
                          "initiatorNodeName": own["nodeName"], "initiatorPlatform": own["platform"],
                          "initiatorArch": own["arch"], "createdAt": now,
                          "expiresAt": now + _INVITE_TTL, "status": "completing"}
                self._state["claims"][invitation["inviteId"]] = record
                self._save()
        token = record["initiatorToken"]
        if token is not None:
            self.grant_inbound({"boardId": record["peer"]["boardId"], "token": token,
                                "peerNodeId": record["peer"]["nodeId"],
                                "peerNodeName": record["peer"]["nodeName"],
                                "pairedAt": _paired_at(record["createdAt"]), "state": "active"})
        request = {"inviteId": invitation["inviteId"], "inviteSecret": invitation["inviteSecret"],
                   "initiatorNodeId": self.node_id, "initiatorBoardId": self.board_id,
                   "initiatorNodeName": record["initiatorNodeName"],
                   "initiatorPlatform": record["initiatorPlatform"],
                   "initiatorArch": record["initiatorArch"], "bidirectional": bidirectional,
                   "contractVersion": CONTRACT_VERSION}
        if token is not None:
            request.update({"reverseToken": token, "reverseRelayRoute": f"hmb-node-{self.node_id}",
                            "reverseInputRoute": f"hmb-board-input-{self.board_id}"})
        definite_refusal = {
            "PAIRING_INVITE_EXPIRED", "PAIRING_INVITE_INVALID", "PAIRING_INVITE_CLAIMED",
            "NODE_IDENTITY_MISMATCH", "INVALID_ARGUMENT",
        }
        try:
            response = self._rpc(route, "claim_invite", request)
            if (response["nodeBoardId"] != record["peer"]["boardId"]
                    or response["relayRoute"] != f"hmb-node-{record['peer']['nodeId']}"):
                raise BoardError("NODE_IDENTITY_MISMATCH", "Pairing completion differs from the preview")
        except BoardError as error:
            if error.code in definite_refusal:
                if token is not None and self.revoke_inbound is not None:
                    self.revoke_inbound(record["peer"]["boardId"])
                with self._lock:
                    if invitation["inviteId"] in self._state["claims"]:
                        self._state["claims"][invitation["inviteId"]]["status"] = (
                            "expired" if "EXPIRED" in error.code else "rejected")
                        self._save()
            raise
        self._commit(record["peer"], response["token"])
        with self._lock:
            self._state["claims"][invitation["inviteId"]]["status"] = "complete"
            self._state["claims"][invitation["inviteId"]].setdefault("completedAt", int(time.time()))
            self._save()
        return {"requestId": record["requestId"], "status": "complete", "peer": record["peer"]}
