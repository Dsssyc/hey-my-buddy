"""Recoverable personal-mesh pairing on an isolated unauthenticated CRM."""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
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
_TTL = 180
_INVITE_TTL = 600
_REPLAY_TTL = 60
_PENDING_LIMIT = 16


def _hash(secret: str) -> str:
    return hashlib.sha256(bytes.fromhex(secret)).hexdigest()


def _paired_at(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _sas(request: dict) -> str:
    material = (request["requestId"] + request["challengeHash"] + request["initiatorNodeId"]
                + request["responderNodeId"]).encode("ascii")
    return f"{int.from_bytes(hashlib.sha256(material).digest(), 'big') % 1_000_000:06d}"


def _peer_routes(routes) -> set[str]:
    return {route.get("name", route.get("route")) for route in routes
            if isinstance(route, dict) and route.get("locality") == "peer"}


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

    def request_pair(self, request):
        return self._call("request_pair", request)

    def poll_pair(self, request):
        return self._call("poll_pair", request)

    def complete_pair(self, request):
        return self._call("complete_pair", request)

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
        self._discovered_lock = threading.Lock()
        self._discovered_peers = []
        self._discovered_at = 0.0
        self._discovering = False
        try:
            self._state = read_private_json(self.path)
        except FileNotFoundError:
            self._state = {"incoming": {}, "outgoing": {}, "invites": {}}
        if set(self._state) != {"incoming", "outgoing", "invites"}:
            raise ValueError("invalid private pairing state")

    def _save(self):
        write_private_json(self.path, self._state)

    def _prune(self):
        """Keep completed and expired history only through the replay windows."""
        now = time.time()
        incoming = self._state["incoming"]
        outgoing = self._state["outgoing"]
        invites = self._state["invites"]
        before = (len(incoming), len(outgoing), len(invites))
        for key, record in tuple(incoming.items()):
            deadline = (record["completedAt"] if record["status"] == "complete" else
                        record.get("completionStartedAt", record["expiresAt"])) + _REPLAY_TTL
            if now >= deadline:
                del incoming[key]
        for key, record in tuple(invites.items()):
            deadline = record.get("claimAt", record["expiresAt"]) + (
                _REPLAY_TTL if "claimAt" in record else 0)
            if now >= deadline:
                del invites[key]
        for key, record in tuple(outgoing.items()):
            deadline = (record["completedAt"] if record["status"] == "complete" else
                        record["expiresAt"]) + _REPLAY_TTL
            if now >= deadline:
                del outgoing[key]
        return before != (len(incoming), len(outgoing), len(invites))

    def _ready(self):
        if self.upgrading():
            raise BoardError("UPGRADE_IN_PROGRESS", "Pairing is fenced during upgrade")

    def _rate(self, method: str):
        limit = 120 if method in ("preview", "poll_pair") else 32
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

    def _public_status(self, record):
        status = record["status"]
        if status in ("pending", "approved") and time.time() >= record["expiresAt"]:
            status = "expired"
        if status in ("completing", "complete"):
            status = "approved"
        return status

    def _in_request_pair(self, fact):
        self._ready()
        self._rate("request_pair")
        if (fact["initiatorNodeId"] == self.node_id or fact["initiatorBoardId"] == self.board_id
                or fact["contractVersion"] != CONTRACT_VERSION):
            raise BoardError("NODE_IDENTITY_MISMATCH", "Pairing request names another node or contract")
        with self._lock:
            self._prune()
            incoming = self._state["incoming"]
            current = incoming.get(fact["requestId"])
            if current is None:
                if len(incoming) >= 128:
                    raise BoardError("PAIRING_BUSY", "Too many unfinished pairing records")
                pending = sum(self._public_status(item) == "pending" for item in incoming.values())
                if pending >= _PENDING_LIMIT:
                    raise BoardError("PAIRING_BUSY", "Too many pairing requests await approval")
                current = fact | {"status": "pending", "expiresAt": int(time.time()) + _TTL,
                                  "sas": _sas(fact | {"responderNodeId": self.node_id})}
                incoming[fact["requestId"]] = current
                self._save()
            elif any(current.get(key) != value for key, value in fact.items()):
                raise BoardError("PAIRING_CONFLICT", "Pairing request identity changed on retry")
            return {"status": self._public_status(current)}

    def _in_poll_pair(self, fact):
        self._ready()
        self._rate("poll_pair")
        with self._lock:
            if self._prune():
                self._save()
            record = self._state["incoming"].get(fact["requestId"])
            if record is None or record["challengeHash"] != fact["challengeHash"]:
                raise BoardError("PAIRING_NOT_FOUND", "Pairing request is unknown")
            return {"status": self._public_status(record)}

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

    def _in_complete_pair(self, fact):
        self._ready()
        self._rate("complete_pair")
        with self._lock:
            if self._prune():
                self._save()
            record = self._state["incoming"].get(fact["requestId"])
            if record is None:
                raise BoardError("PAIRING_NOT_FOUND", "Pairing request is unknown")
            if not secrets.compare_digest(record["challengeHash"], _hash(fact["challengeSecret"])):
                raise BoardError("PAIRING_CHALLENGE_MISMATCH", "Pairing challenge did not match")
            now = time.time()
            if record["status"] == "complete":
                if now >= record["completedAt"] + _REPLAY_TTL:
                    raise BoardError("PAIRING_NOT_FOUND", "Pairing replay window has closed")
            elif (record["status"] == "approved" and now >= record["expiresAt"] or
                  record["status"] == "completing" and
                  now >= record["completionStartedAt"] + _REPLAY_TTL or
                  record["status"] not in ("approved", "completing")):
                raise BoardError("PAIRING_NOT_APPROVED", "Pairing request is not approved")
            reciprocal = record["bidirectional"]
            if reciprocal != ("reverseToken" in fact):
                raise BoardError("INVALID_ARGUMENT", "Reciprocal credential does not match pairing direction")
            if reciprocal:
                if (fact["reverseRelayRoute"] != f"hmb-node-{record['initiatorNodeId']}"
                        or fact["reverseInputRoute"] != f"hmb-board-input-{record['initiatorBoardId']}"):
                    raise BoardError("NODE_IDENTITY_MISMATCH", "Reciprocal routes do not match the requester")
                existing = record.get("reverseToken")
                if existing is not None and existing != fact["reverseToken"]:
                    raise BoardError("PAIRING_CONFLICT", "Reciprocal credential changed on retry")
                if existing is None:
                    record["reverseToken"] = fact["reverseToken"]
            if record["status"] == "approved":
                record["status"] = "completing"
                record["completionStartedAt"] = int(now)
            self._save()
            if record["status"] == "complete":
                return self._credential_response(record)
            peer = {"nodeId": record["initiatorNodeId"], "boardId": record["initiatorBoardId"]}
            response = self._credential_response(record)
            inbound = {"boardId": record["initiatorBoardId"], "token": record["nodeToken"],
                       "peerNodeId": record["initiatorNodeId"], "peerNodeName": record["initiatorNodeName"],
                       "pairedAt": record["pairedAt"], "state": "active"}
        self.grant_inbound(inbound)
        if reciprocal:
            self._commit(peer, fact["reverseToken"])
        with self._lock:
            record["status"] = "complete"
            record.setdefault("completedAt", int(time.time()))
            self._save()
        return response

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

    def link(self):
        status = self.network_status()
        if not status["running"] or status["seedUrl"] is None:
            raise BoardError("C4_UNAVAILABLE", "A running mesh with a seed is required")
        config = read_private_json(network_config_path(self.directory))
        if not all(config.get(key) for key in ("bridge", "bridgeToken", "clusterSecret")):
            raise BoardError("C4_UNAVAILABLE", "A bridged mesh is required for a share link")
        seeds = [status["seedUrl"]]
        for peer in status["peers"]:
            if peer.get("status") != "Alive" or peer.get("relay_id") == status["relayId"]:
                continue
            endpoint = peer.get("address", {}).get("iroh")
            seed = f"iroh://{endpoint['endpoint_id']}" if endpoint and endpoint.get("endpoint_id") else None
            if seed and seed not in seeds:
                seeds.append(seed)
            if len(seeds) == 9:
                break
        return {"link": encode_link("hmb-mesh", {"v": 1, "bridge": config["bridge"],
                "bridgeToken": config["bridgeToken"], "clusterSecret": config["clusterSecret"], "seeds": seeds})}

    def join(self, link):
        self._ready()
        mesh = decode_link(link, "hmb-mesh")
        return self.configure_network({key: mesh[key] for key in ("bridge", "bridgeToken", "clusterSecret", "seeds")})

    def invite(self, *, include_mesh=False):
        self._ready()
        status = self.network_status()
        if not status["running"] or not status["seedUrl"]:
            raise BoardError("C4_UNAVAILABLE", "A running mesh with a seed is required")
        invite_id, secret = str(uuid.uuid4()), secrets.token_hex(32)
        fact = {"v": 1, "nodeId": self.node_id, "nodeName": self.node_name(),
                "pairRoute": f"hmb-pair-{self.node_id}", "seedUrl": status["seedUrl"],
                "inviteId": invite_id, "inviteSecret": secret}
        if include_mesh:
            fact["mesh"] = decode_link(self.link()["link"], "hmb-mesh")
        with self._lock:
            self._prune()
            if len(self._state["invites"]) >= 32:
                raise BoardError("PAIRING_BUSY", "Too many outstanding invitations")
            self._state["invites"][invite_id] = {"secretHash": _hash(secret),
                                                  "expiresAt": int(time.time()) + _INVITE_TTL}
            self._save()
        return {"link": encode_link("hmb-pair", fact), "inviteId": invite_id,
                "expiresAt": self._state["invites"][invite_id]["expiresAt"]}

    def _discover_now(self):
        status = self.network_status()
        if not status["running"]:
            return {"discoveredPeers": []}
        routes = []
        for route in sorted(_peer_routes(status["routes"])):
            match = _PAIR_ROUTE.fullmatch(route)
            if match is None or match[1] == self.node_id or node_credential_path(self.directory, match[1]).exists():
                continue
            routes.append(route)
        peers = []
        def preview_route(route):
            try:
                return self._check_preview(route, self._rpc(route, "preview", {})) | {"pairRoute": route}
            except (BoardError, OSError, ValueError, rpc_error.CCBaseError):
                return None
        with ThreadPoolExecutor(max_workers=4) as executor:
            for offset in range(0, len(routes), 16):
                futures = [executor.submit(preview_route, route) for route in routes[offset:offset + 16]]
                for future in as_completed(futures):
                    if (preview := future.result()) is not None:
                        peers.append(preview)
        return {"discoveredPeers": sorted(peers, key=lambda peer: peer["nodeId"])}

    def discover(self):
        result = self._discover_now()
        with self._discovered_lock:
            self._discovered_peers = result["discoveredPeers"]
            self._discovered_at = time.monotonic()
        return result

    def discovered_peers(self):
        """Non-blocking cached discovery; a stale cache refreshes in the background."""
        now = time.monotonic()
        with self._discovered_lock:
            peers = list(self._discovered_peers)
            stale = now - self._discovered_at >= 10.0 and not self._discovering
            if stale:
                self._discovering = True
        if stale:
            def refresh():
                try:
                    result = self._discover_now()
                except Exception:
                    return
                finally:
                    with self._discovered_lock:
                        self._discovering = False
                with self._discovered_lock:
                    self._discovered_peers = result["discoveredPeers"]
                    self._discovered_at = time.monotonic()
            threading.Thread(target=refresh, name="mesh-discover-refresh", daemon=True).start()
        return peers

    def pair(self, target, *, direction="one-way"):
        self._ready()
        if direction not in ("one-way", "bidirectional"):
            raise BoardError("INVALID_ARGUMENT", "Invalid pairing direction")
        invitation = decode_link(target, "hmb-pair") if target.startswith("hmb-pair://") else None
        if invitation is not None and "mesh" in invitation:
            self.join(encode_link("hmb-mesh", invitation["mesh"]))
        route = invitation["pairRoute"] if invitation else target
        if _PAIR_ROUTE.fullmatch(route) is None or route == f"hmb-pair-{self.node_id}":
            raise BoardError("INVALID_ARGUMENT", "Target is not a pairing route or invitation")
        if invitation is None:
            preview = self._check_preview(route, self._rpc(route, "preview", {}))
        else:
            deadline = time.monotonic() + 8
            while True:
                try:
                    preview = self._check_preview(route, self._rpc(route, "preview", {}))
                    break
                except (OSError, rpc_error.CCBaseError):
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.2)
        if invitation is not None and (preview["nodeId"] != invitation["nodeId"]
                                       or preview["nodeName"] != invitation["nodeName"]):
            raise BoardError("NODE_IDENTITY_MISMATCH", "Invitation differs from its live node")
        if node_credential_path(self.directory, preview["nodeId"]).exists():
            raise BoardError("PAIRING_CONFLICT", "Node is already paired")
        request_id = str(uuid.uuid4())
        own = self._identity()
        record = {"requestId": request_id, "direction": direction, "route": route, "peer": preview,
                  "status": "starting", "initiatorToken": secrets.token_hex(32) if direction == "bidirectional" else None,
                  "initiatorNodeName": own["nodeName"], "initiatorPlatform": own["platform"],
                  "initiatorArch": own["arch"], "createdAt": int(time.time()),
                  "expiresAt": int(time.time()) + _TTL}
        if invitation is None:
            record["challengeSecret"] = secrets.token_hex(32)
            record["challengeHash"] = _hash(record["challengeSecret"])
        else:
            record["inviteId"] = invitation["inviteId"]
            record["inviteSecret"] = invitation["inviteSecret"]
        with self._lock:
            self._prune()
            if len(self._state["outgoing"]) >= 128:
                raise BoardError("PAIRING_BUSY", "Too many unfinished pairing requests")
            self._state["outgoing"][request_id] = record
            self._save()
        if invitation is not None:
            return self.complete(request_id)
        status = self._send_request(record)
        return {"requestId": request_id, "status": status, "sas": self._outgoing_sas(record),
                "expiresAt": record["expiresAt"], "peer": preview}

    def _outgoing_request(self, record):
        return {"requestId": record["requestId"], "challengeHash": record["challengeHash"],
                "initiatorNodeId": self.node_id, "initiatorBoardId": self.board_id,
                "initiatorNodeName": record["initiatorNodeName"],
                "initiatorPlatform": record["initiatorPlatform"], "initiatorArch": record["initiatorArch"],
                "bidirectional": record["direction"] == "bidirectional",
                "contractVersion": CONTRACT_VERSION}

    def _outgoing_sas(self, record):
        return _sas(self._outgoing_request(record) | {"responderNodeId": record["peer"]["nodeId"]})

    def _send_request(self, record):
        response = self._rpc(record["route"], "request_pair", self._outgoing_request(record))
        with self._lock:
            self._state["outgoing"][record["requestId"]]["status"] = response["status"]
            self._save()
        return response["status"]

    def _outgoing(self, request_id):
        with self._lock:
            if self._prune():
                self._save()
            record = self._state["outgoing"].get(request_id)
            if record is None:
                raise BoardError("PAIRING_NOT_FOUND", "Outgoing pairing request is unknown")
            return record.copy()

    def complete(self, request_id):
        self._ready()
        record = self._outgoing(request_id)
        if record["status"] == "complete":
            return {"requestId": request_id, "status": "complete", "peer": record["peer"]}
        if "inviteId" not in record:
            if record["status"] == "starting":
                self._send_request(record)
            status = self._rpc(record["route"], "poll_pair", {"requestId": request_id,
                "challengeHash": record["challengeHash"]})["status"]
            if status != "approved":
                with self._lock:
                    self._state["outgoing"][request_id]["status"] = status
                    self._save()
                return {"requestId": request_id, "status": status, "peer": record["peer"]}
        with self._lock:
            self._state["outgoing"][request_id]["status"] = "completing"
            self._save()
        token = record["initiatorToken"]
        if token is not None:
            self.grant_inbound({"boardId": record["peer"]["boardId"], "token": token,
                                "peerNodeId": record["peer"]["nodeId"],
                                "peerNodeName": record["peer"]["nodeName"],
                                "pairedAt": _paired_at(record["createdAt"]), "state": "active"})
        definite_refusal = {
            "PAIRING_INVITE_EXPIRED", "PAIRING_INVITE_INVALID", "PAIRING_INVITE_CLAIMED",
            "PAIRING_NOT_APPROVED", "PAIRING_NOT_FOUND", "PAIRING_CHALLENGE_MISMATCH",
            "NODE_IDENTITY_MISMATCH", "INVALID_ARGUMENT",
        }
        try:
            if "inviteId" in record:
                request = {"inviteId": record["inviteId"], "inviteSecret": record["inviteSecret"],
                           "initiatorNodeId": self.node_id, "initiatorBoardId": self.board_id,
                           "initiatorNodeName": record["initiatorNodeName"],
                           "initiatorPlatform": record["initiatorPlatform"],
                           "initiatorArch": record["initiatorArch"],
                           "bidirectional": record["direction"] == "bidirectional",
                           "contractVersion": CONTRACT_VERSION}
                if token is not None:
                    request.update({"reverseToken": token, "reverseRelayRoute": f"hmb-node-{self.node_id}",
                                    "reverseInputRoute": f"hmb-board-input-{self.board_id}"})
                response = self._rpc(record["route"], "claim_invite", request)
            else:
                request = {"requestId": request_id, "challengeSecret": record["challengeSecret"]}
                if token is not None:
                    request.update({"reverseToken": token, "reverseRelayRoute": f"hmb-node-{self.node_id}",
                                    "reverseInputRoute": f"hmb-board-input-{self.board_id}"})
                response = self._rpc(record["route"], "complete_pair", request)
            if (response["nodeBoardId"] != record["peer"]["boardId"]
                    or response["relayRoute"] != f"hmb-node-{record['peer']['nodeId']}"):
                raise BoardError("NODE_IDENTITY_MISMATCH", "Pairing completion differs from the preview")
        except BoardError as error:
            if error.code in definite_refusal:
                if token is not None and self.revoke_inbound is not None:
                    self.revoke_inbound(record["peer"]["boardId"])
                with self._lock:
                    if request_id in self._state["outgoing"]:
                        self._state["outgoing"][request_id]["status"] = (
                            "expired" if "EXPIRED" in error.code else "rejected")
                        self._save()
            raise
        self._commit(record["peer"], response["token"])
        with self._lock:
            self._state["outgoing"][request_id]["status"] = "complete"
            self._state["outgoing"][request_id].setdefault("completedAt", int(time.time()))
            self._save()
        return {"requestId": request_id, "status": "complete", "peer": record["peer"]}

    def requests(self):
        with self._lock:
            if self._prune():
                self._save()
            incoming = [{"requestId": key, "nodeId": record["initiatorNodeId"],
                         "nodeName": record["initiatorNodeName"], "boardId": record["initiatorBoardId"],
                         "direction": "bidirectional" if record["bidirectional"] else "one-way", "sas": record["sas"],
                         "status": self._public_status(record), "expiresAt": record["expiresAt"],
                         "side": "incoming"}
                        for key, record in self._state["incoming"].items()
                        if self._public_status(record) == "pending"]
            outgoing = [{"requestId": key, "nodeId": record["peer"]["nodeId"],
                         "nodeName": record["peer"]["nodeName"], "status": record["status"],
                         "sas": self._outgoing_sas(record), "expiresAt": record["expiresAt"],
                         "side": "outgoing"}
                        for key, record in self._state["outgoing"].items()
                        if "challengeHash" in record and record["status"] != "complete"]
        return {"pairingRequests": incoming + outgoing}

    def approve(self, request_id):
        self._ready()
        with self._lock:
            record = self._state["incoming"].get(request_id)
            if record is None:
                raise BoardError("PAIRING_NOT_FOUND", "Pairing request is unknown")
            if self._public_status(record) == "expired" or record["status"] == "rejected":
                raise BoardError("PAIRING_NOT_APPROVED", "Pairing request has expired or was rejected")
            if record["status"] == "pending":
                record["nodeToken"] = secrets.token_hex(32)
                record["pairedAt"] = _paired_at(int(time.time()))
                record["status"] = "approved"
                self._save()
        return {"requestId": request_id, "status": "approved"}

    def reject(self, request_id):
        self._ready()
        with self._lock:
            record = self._state["incoming"].get(request_id)
            if record is None:
                raise BoardError("PAIRING_NOT_FOUND", "Pairing request is unknown")
            if record["status"] != "pending":
                raise BoardError("PAIRING_NOT_PENDING", "Pairing request cannot be rejected")
            record["status"] = "rejected"
            self._save()
        return {"requestId": request_id, "status": "rejected"}
