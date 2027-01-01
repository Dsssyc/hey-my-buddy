"""Recoverable personal-mesh pairing on an isolated unauthenticated CRM."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager, ExitStack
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
from ...protocol.c4_relay import node_credential_path, read_private_json, write_private_json
from ...protocol.contracts import CONTRACT_VERSION
from ...protocol.mesh_link import decode_link, encode_link
from ...protocol.node_control import (
    MAX_PAIRING_BYTES, NodePairing, decode_pairing_fact, encode_envelope,
)

_PAIR_ROUTE = re.compile(r"hmb-pair-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\Z")
_INVITE_TTL = 600
_REPLAY_TTL = 60
_STATE_KEYS = frozenset({"invites", "claims"})
_DEFINITIVE_COMMIT_ERRORS = frozenset({
    "PAIRING_CONFLICT", "NODE_IDENTITY_MISMATCH", "NODE_AUTH_FAILED", "FORBIDDEN",
    "NODE_LEDGER_MISMATCH", "ALIAS_CONFLICT", "INVALID_ARGUMENT",
})


def _hash(secret: str) -> str:
    return hashlib.sha256(bytes.fromhex(secret)).hexdigest()


def _paired_at(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class _PairingResource:
    def __init__(self, owner: MeshPairing, bridge_id):
        self.owner = owner
        self.bridge_id = bridge_id

    def _call(self, method, payload):
        try:
            fact = decode_pairing_fact(method, "request", payload)
            result = getattr(self.owner, "_in_" + method)(fact, bridge_id=self.bridge_id)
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
    def __init__(self, directory, *, node_id, board_id, node_name, bridges,
                 grant_inbound, revoke_inbound, list_inbound, verify_node, commit_outbound, upgrading, local_info, conflict):
        self.directory = directory
        self.node_id = node_id
        self.board_id = board_id
        self.node_name = node_name
        self.bridges = bridges
        self.conflict = conflict
        self.grant_inbound = grant_inbound
        self.revoke_inbound = revoke_inbound
        self.list_inbound = list_inbound
        self.verify_node = verify_node
        self.commit_outbound = commit_outbound
        self.local_info = local_info
        self.upgrading = upgrading
        self.path = directory / "network" / "pairing.json"
        self._lock = threading.RLock()
        self._peer_reservations = set()
        self._peer_changed = threading.Event()
        self._peer_changed.set()
        self._rates = {}
        try:
            state = read_private_json(self.path)
        except FileNotFoundError:
            state = {"invites": {}, "claims": {}}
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

    @contextmanager
    def _peer_guard(self, node_id, board_id):
        """Reserve overlapping peer identities without holding a lock over RPC."""
        keys = {('node', node_id), ('board', board_id)}
        while True:
            with self._lock:
                if self._peer_reservations.isdisjoint(keys):
                    self._peer_reservations.update(keys)
                    break
                self._peer_changed.clear()
            self._peer_changed.wait()
        try:
            yield
        finally:
            with self._lock:
                self._peer_reservations.difference_update(keys)
                self._peer_changed.set()

    def register_relay(self, bridge_id, url, ipc_root):
        runtime = cc.Runtime(inherit_env=False)
        try:
            if ipc_root is not None:
                runtime.set_local_endpoint(root=ipc_root)
            runtime.set_relay_anchor(url)
            runtime.set_server(admission_hook=lambda _: cc.AdmissionDecision.allow(),
                               max_payload_size=2 * MAX_PAIRING_BYTES,
                               outcome_max_retained_bytes=4 * MAX_PAIRING_BYTES)
            runtime.register(NodePairing, _PairingResource(self, bridge_id), name=f"hmb-pair-{self.node_id}",
                             concurrency=cc.ConcurrencyConfig(mode="parallel"))
        except BaseException:
            runtime.shutdown(timeout=5)
            raise
        return runtime

    def _rpc(self, bridge_id: str, route: str, method: str, fact: dict):
        if _PAIR_ROUTE.fullmatch(route) is None or route == f"hmb-pair-{self.node_id}":
            raise BoardError("INVALID_ARGUMENT", "Invalid pairing route")
        self._ready()
        endpoint = self.bridges.endpoint(bridge_id)
        runtime = cc.Runtime(inherit_env=False)
        with ExitStack() as resources:
            resources.callback(runtime.shutdown, timeout=5)
            if endpoint["ipcRoot"] is not None:
                runtime.set_local_endpoint(root=endpoint["ipcRoot"])
            proxy = runtime.connect(NodePairing, address=endpoint["url"], name=route, timeout=3)
            resources.callback(cc.close, proxy)
            with cc.with_call_options(proxy, timeout=25 if method == "claim_invite" else 3) as client:
                with encode_envelope(fact) as request, getattr(client, method)(request) as response:
                    try:
                        return decode_pairing_fact(method, "response", response)
                    except ValueError as error:
                        raise BoardError("NODE_IDENTITY_MISMATCH", "Peer returned an invalid pairing response") from error

    def _check_preview(self, route: str, preview: dict):
        if (preview["nodeId"] != _PAIR_ROUTE.fullmatch(route)[1] or preview["nodeId"] == self.node_id
                or preview["boardId"] == self.board_id or preview["contractVersion"] != CONTRACT_VERSION
                or preview["relayRoute"] != f"hmb-node-{preview['nodeId']}"):
            raise BoardError("NODE_IDENTITY_MISMATCH", "Pairing preview names another node or contract")
        return preview

    def _in_preview(self, _fact, *, bridge_id):
        self._ready()
        self._rate("preview")
        return self._identity()

    def _credential_response(self, record):
        if "response" not in record:
            info = self.local_info()
            if info["nodeId"] != self.node_id or info["nodeBoardId"] != self.board_id:
                raise BoardError("NODE_IDENTITY_MISMATCH", "Local node identity changed during pairing")
            record["response"] = {"ledgerId": info["ledgerId"],
                                  "relayRoute": f"hmb-node-{self.node_id}", "nodeBoardId": self.board_id,
                                  "nodeName": info["nodeName"], "platform": info["platform"], "arch": info["arch"]}
            if record["direction"] == "bidirectional":
                record["response"]["token"] = record["nodeToken"]
            self._save()
        return record["response"].copy()

    def _commit(self, peer, token, bridge_id):
        node_id, board_id = peer["nodeId"], peer["boardId"]
        path = node_credential_path(self.directory, node_id)
        try:
            existing = read_private_json(path)
        except FileNotFoundError:
            existing = None
        if existing is not None and existing["token"] != token:
            raise BoardError("PAIRING_CONFLICT", "Existing node credentials cannot rotate during pairing")
        info = self.verify_node(node_id, token, board_id, bridge_id)
        if info["nodeId"] != node_id or info["nodeBoardId"] != board_id:
            raise BoardError("NODE_IDENTITY_MISMATCH", "Verified node differs from the frozen peer")
        params = {"nodeId": node_id, "nodeName": info["nodeName"], "relayRoute": f"hmb-node-{node_id}",
                  "token": token, "peerBoardId": board_id, "bridgeId": bridge_id}
        return self.commit_outbound(params, info)

    def _in_claim_invite(self, fact, *, bridge_id):
        with self._peer_guard(fact['initiatorNodeId'], fact['initiatorBoardId']):
            with self.bridges.pin(bridge_id):
                return self._claim_invite(fact, bridge_id=bridge_id)

    def _check_new_inbound(self, board_id):
        if any(peer["boardId"] == board_id and peer["state"] in ("active", "draining-revoked")
               for peer in self.list_inbound()):
            raise BoardError("PAIRING_CONFLICT", "The peer already has inbound authorization")

    def _grant(self, record):
        try:
            self.grant_inbound(record)
        except BoardError as error:
            if error.code == "NODE_INBOUND_CONFLICT":
                raise BoardError("PAIRING_CONFLICT", "The peer already has inbound authorization") from error
            raise

    def _claim_invite(self, fact, *, bridge_id):
        self._ready()
        self._rate("claim_invite")
        if (fact["initiatorNodeId"] == self.node_id or fact["initiatorBoardId"] == self.board_id
                or fact["contractVersion"] != CONTRACT_VERSION):
            raise BoardError("INVALID_ARGUMENT", "Invalid invitation claimant")
        if (
                fact["reverseRelayRoute"] != f"hmb-node-{fact['initiatorNodeId']}"
                or fact["reverseInputRoute"] != f"hmb-board-input-{fact['initiatorBoardId']}"):
            raise BoardError("NODE_IDENTITY_MISMATCH", "Reciprocal routes do not match the claimant")
        with self._lock:
            record = self._state["invites"].get(fact["inviteId"])
            if record is None or ("claimant" not in record and time.time() >= record["expiresAt"]):
                raise BoardError("PAIRING_INVITE_EXPIRED", "Invitation has expired")
            if not secrets.compare_digest(record["secretHash"], _hash(fact["inviteSecret"])):
                raise BoardError("PAIRING_INVITE_INVALID", "Invitation secret did not match")
            if record['bridgeId'] != bridge_id:
                raise BoardError('PAIRING_CONFLICT', 'Invitation belongs to another bridge')
            if fact["direction"] != record["direction"]:
                raise BoardError("INVALID_ARGUMENT", "Invitation direction does not match the claim")
            self.conflict(fact['initiatorNodeId'], fact['initiatorBoardId'], bridge_id)
            claimant = {key: fact[key] for key in ("initiatorNodeId", "initiatorBoardId", "initiatorNodeName",
                                                  "initiatorPlatform", "initiatorArch", "direction",
                                                  "reverseToken", "reverseRelayRoute", "reverseInputRoute",
                                                  "contractVersion")}
            if "claimant" not in record:
                if node_credential_path(self.directory, fact["initiatorNodeId"]).exists():
                    raise BoardError("PAIRING_CONFLICT", "Node is already paired")
                if fact["direction"] == "bidirectional":
                    self._check_new_inbound(fact["initiatorBoardId"])
                record["claimant"] = claimant
                record["claimAt"] = int(time.time())
                if fact["direction"] == "bidirectional":
                    record["nodeToken"] = secrets.token_hex(32)
                record["status"] = "claiming"
                self._save()
            elif record["claimant"] != claimant:
                raise BoardError("PAIRING_INVITE_CLAIMED", "Invitation belongs to another or expired claim")
            elif time.time() >= record["claimAt"] + _REPLAY_TTL:
                raise BoardError("PAIRING_INVITE_EXPIRED", "Invitation replay has expired")
            if record["status"] == "complete":
                return self._credential_response(record)
            if record['status'] == 'rejected':
                raise BoardError('PAIRING_CONFLICT', 'The invitation claim was rejected')
            peer = {"nodeId": fact["initiatorNodeId"], "boardId": fact["initiatorBoardId"]}
        granting = False
        try:
            self._commit(peer, fact["reverseToken"], bridge_id)
            if fact["direction"] == "bidirectional":
                granting = True
                self._grant({"boardId": fact["initiatorBoardId"], "token": record["nodeToken"],
                             "peerNodeId": fact["initiatorNodeId"], "peerNodeName": fact["initiatorNodeName"],
                             "pairedAt": _paired_at(record["claimAt"]), "state": "active", "bridgeId": bridge_id})
        except Exception as error:
            if granting and not (isinstance(error, BoardError) and error.code == 'PAIRING_CONFLICT'):
                self.revoke_inbound(peer['boardId'])
            if isinstance(error, BoardError) and error.code in _DEFINITIVE_COMMIT_ERRORS:
                with self._lock:
                    record['status'] = 'rejected'
                    self._save()
            raise
        with self._lock:
            record["status"] = "complete"
            record.setdefault("completedAt", int(time.time()))
            self._save()
            return self._credential_response(record)

    def _mesh_config(self, bridge_id):
        config = self.bridges.config(bridge_id)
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

    def invite(self, bridge_id=None, direction="one-way"):
        self._ready()
        if direction not in ("one-way", "bidirectional"):
            raise BoardError("INVALID_ARGUMENT", "Invalid pairing direction")
        bridge_id = self.bridges.select(bridge_id)
        status = next(item for item in self.bridges.status() if item['bridgeId'] == bridge_id)
        if status['state'] != 'online' or not status["seedUrl"]:
            raise BoardError("C4_UNAVAILABLE", "A running mesh with a seed is required")
        invite_id, secret = str(uuid.uuid4()), secrets.token_hex(32)
        fact = {"v": 1, "nodeId": self.node_id, "boardId": self.board_id, "nodeName": self.node_name(),
                "pairRoute": f"hmb-pair-{self.node_id}", "seedUrl": status["seedUrl"],
                "inviteId": invite_id, "inviteSecret": secret, "direction": direction}
        config = self._mesh_config(bridge_id)
        if config is not None:
            fact["mesh"] = {"v": 1, "bridge": config["bridge"], "bridgeToken": config["bridgeToken"],
                            "clusterSecret": config["clusterSecret"], "seeds": self._mesh_seeds(status)}
        with self._lock:
            pruned = self._prune()
            replaced = [old_id for old_id, old in self._state["invites"].items()
                        if old["bridgeId"] == bridge_id and "claimant" not in old]
            if len(self._state["invites"]) - len(replaced) >= 32:
                if pruned:
                    self._save()
                raise BoardError("PAIRING_BUSY", "Too many outstanding invitations")
            for old_id in replaced:
                del self._state["invites"][old_id]
            self._state["invites"][invite_id] = {"secretHash": _hash(secret),
                                                  "expiresAt": int(time.time()) + _INVITE_TTL,
                                                  'bridgeId': bridge_id, 'direction': direction}
            expires_at = self._state["invites"][invite_id]["expiresAt"]
            self._save()
        return {"link": encode_link("hmb-pair", fact), "inviteId": invite_id,
                "bridgeId": bridge_id, "direction": direction, "expiresAt": expires_at}

    def active_invites(self):
        with self._lock:
            if self._prune():
                self._save()
            return sorted(({"inviteId": invite_id, "bridgeId": record["bridgeId"],
                            "direction": record["direction"], "expiresAt": record["expiresAt"]}
                           for invite_id, record in self._state["invites"].items() if "claimant" not in record),
                          key=lambda item: (item["expiresAt"], item["inviteId"]))

    def revoke_invite(self, invite_id):
        with self._lock:
            changed = self._prune()
            record = self._state["invites"].get(invite_id)
            revoked = record is not None and "claimant" not in record
            if revoked:
                del self._state["invites"][invite_id]
            if changed or revoked:
                self._save()
            return {"revoked": revoked, "inviteId": invite_id}

    def _join_mesh(self, invitation, *, expected_bridge_id=None):
        mesh = invitation.get('mesh')
        configs = self.bridges.configs()
        if mesh is not None:
            network = {key: mesh[key] for key in ("bridge", "bridgeToken", "clusterSecret", "seeds")}
            matches = [entry for entry in configs if entry.get('bridge') == mesh['bridge']
                       and entry.get('clusterSecret') == mesh['clusterSecret']]
        else:
            network = {'seeds': [invitation['seedUrl']]}
            matches = [entry for entry in configs if not entry.get('bridge')
                       and invitation['seedUrl'] in entry.get('seeds', [])]
        bridge_id = matches[0]['bridgeId'] if matches else None
        if expected_bridge_id is not None and bridge_id != expected_bridge_id:
            raise BoardError('PAIRING_CONFLICT', 'Pending invitation belongs to a different bridge')
        self.conflict(invitation['nodeId'], invitation['boardId'], bridge_id)
        if mesh is not None and matches and matches[0].get('bridgeToken') != mesh['bridgeToken']:
            raise BoardError('BRIDGE_TOKEN_MISMATCH', 'The matching bridge has a different token')
        if bridge_id is None:
            try:
                return self.bridges.add(network), True
            except BoardError as error:
                if error.code != 'BRIDGE_ALREADY_EXISTS' or mesh is None:
                    raise
                matching = [entry for entry in self.bridges.configs() if entry.get('bridge') == mesh['bridge']
                            and entry.get('clusterSecret') == mesh['clusterSecret']]
                if not matching:
                    raise BoardError('C4_UNAVAILABLE', 'The matching bridge was removed during pairing') from error
                bridge_id = matching[0]['bridgeId']
                self.conflict(invitation['nodeId'], invitation['boardId'], bridge_id)
        self.bridges.merge_seeds(bridge_id, network['seeds'])
        return bridge_id, False

    def pair(self, target):
        self._ready()
        if not isinstance(target, str) or not target.startswith("hmb-pair://"):
            raise BoardError("INVALID_ARGUMENT", "Target must be an hmb-pair:// invitation")
        try:
            invitation = decode_link(target, "hmb-pair")
        except ValueError as error:
            raise BoardError("INVALID_ARGUMENT", "Target must be an hmb-pair:// invitation") from error
        with self._peer_guard(invitation['nodeId'], invitation['boardId']):
            return self._pair_invitation(invitation, invitation['direction'])

    def _pair_invitation(self, invitation, direction):
        with self._lock:
            self._prune()
            existing = self._state['claims'].get(invitation['inviteId'])
            if existing is not None:
                if (existing['peer']['nodeId'] != invitation['nodeId']
                        or existing['peer']['boardId'] != invitation['boardId'] or existing['direction'] != direction):
                    raise BoardError('PAIRING_CONFLICT', 'Invitation claim conflicts with another attempt')
                if existing['status'] == 'complete':
                    return {'requestId': existing['requestId'], 'status': 'complete', 'peer': existing['peer']}
                if existing['status'] in ('expired', 'rejected'):
                    raise BoardError('PAIRING_INVITE_EXPIRED', 'Invitation claim is no longer active')
            else:
                if direction == 'bidirectional' and node_credential_path(self.directory, invitation['nodeId']).exists():
                    raise BoardError('PAIRING_CONFLICT', 'Node is already paired')
                self._check_new_inbound(invitation['boardId'])
        bridge_id, created_bridge = self._join_mesh(
            invitation, expected_bridge_id=existing['bridgeId'] if existing is not None else None)
        try:
            with self.bridges.pin(bridge_id):
                return self._pair_on_bridge(invitation, direction, bridge_id, created_bridge)
        except BoardError:
            with self._lock:
                record = self._state['claims'].get(invitation['inviteId'])
                discard = record is not None and record.get('createdBridge') and record['status'] in ('rejected', 'expired')
            if discard:
                self._discard_created_bridge(bridge_id)
            raise

    def _pair_on_bridge(self, invitation, direction, bridge_id, created_bridge):
        mesh = invitation.get('mesh')
        if mesh is not None:
            current = self.bridges.config(bridge_id)
            if current.get('bridgeToken') != mesh['bridgeToken']:
                raise BoardError('BRIDGE_TOKEN_MISMATCH', 'The matching bridge has a different token')
        with self._lock:
            self._prune()
            record = self._state['claims'].get(invitation['inviteId'])
            if record is not None:
                if (record['peer']['nodeId'] != invitation['nodeId'] or record['peer']['boardId'] != invitation['boardId']
                        or record['direction'] != direction or record['bridgeId'] != bridge_id):
                    raise BoardError('PAIRING_CONFLICT', 'Invitation claim conflicts with another attempt')
                if record['status'] == 'complete':
                    return {'requestId': record['requestId'], 'status': 'complete', 'peer': record['peer']}
                if record['status'] in ('expired', 'rejected'):
                    raise BoardError('PAIRING_INVITE_EXPIRED', 'Invitation claim is no longer active')
                created_bridge = record.get('createdBridge', False)
            else:
                now = int(time.time())
                own = self._identity()
                record = {'requestId': str(uuid.uuid4()), 'direction': direction,
                          'peer': {key: invitation[key] for key in ('nodeId', 'nodeName', 'boardId')},
                          'initiatorToken': secrets.token_hex(32),
                          'initiatorNodeName': own['nodeName'], 'initiatorPlatform': own['platform'],
                          'initiatorArch': own['arch'], 'createdAt': now, 'expiresAt': now + _INVITE_TTL,
                          'status': 'completing', 'bridgeId': bridge_id, 'createdBridge': created_bridge}
                self._state['claims'][invitation['inviteId']] = record
                self._save()
        route = invitation["pairRoute"]
        deadline = time.monotonic() + 20
        while True:
            try:
                preview = self._check_preview(route, self._rpc(bridge_id, route, "preview", {}))
                break
            except BoardError as error:
                if error.code != "C4_UNAVAILABLE":
                    with self._lock:
                        record['status'] = 'rejected'
                        self._save()
                    raise
                if time.monotonic() >= deadline:
                    raise
            except (OSError, rpc_error.CCBaseError) as error:
                if time.monotonic() >= deadline:
                    raise BoardError("C4_UNAVAILABLE", "Peer pairing route did not become reachable") from error
            time.sleep(0.2)
        if (preview["nodeId"] != invitation["nodeId"] or preview["nodeName"] != invitation["nodeName"]
                or preview['boardId'] != invitation['boardId']):
            with self._lock:
                record['status'] = 'rejected'
                self._save()
            raise BoardError("NODE_IDENTITY_MISMATCH", "Invitation differs from its live node")
        bidirectional = direction == "bidirectional"
        with self._lock:
            record['peer'] = preview
            self._save()
        token = record["initiatorToken"]
        try:
            self._grant({"boardId": record["peer"]["boardId"], "token": token,
                         "peerNodeId": record["peer"]["nodeId"],
                         "peerNodeName": record["peer"]["nodeName"],
                         "pairedAt": _paired_at(record["createdAt"]), "state": "active", 'bridgeId': bridge_id})
        except BoardError as error:
            if error.code in ('C4_UNAVAILABLE', 'NODE_CONTROL_UNAVAILABLE', 'NODE_RECONNECT_BACKOFF', 'NODE_CONNECT_PENDING'):
                raise
            if error.code != 'PAIRING_CONFLICT':
                self.revoke_inbound(record["peer"]["boardId"])
            with self._lock:
                record['status'] = 'rejected'
                self._save()
            raise
        except OSError as error:
            raise BoardError('C4_UNAVAILABLE', 'Could not prepare inbound authorization') from error
        request = {"inviteId": invitation["inviteId"], "inviteSecret": invitation["inviteSecret"],
                   "initiatorNodeId": self.node_id, "initiatorBoardId": self.board_id,
                   "initiatorNodeName": record["initiatorNodeName"],
                   "initiatorPlatform": record["initiatorPlatform"],
                   "initiatorArch": record["initiatorArch"], "direction": direction,
                   "reverseToken": token, "reverseRelayRoute": f"hmb-node-{self.node_id}",
                   "reverseInputRoute": f"hmb-board-input-{self.board_id}", "contractVersion": CONTRACT_VERSION}
        try:
            try:
                response = self._rpc(bridge_id, route, "claim_invite", request)
            except (OSError, rpc_error.CCBaseError) as error:
                raise BoardError("C4_UNAVAILABLE", "Peer pairing route became unavailable") from error
            if (response["nodeBoardId"] != record["peer"]["boardId"]
                    or response["relayRoute"] != f"hmb-node-{record['peer']['nodeId']}"):
                raise BoardError("NODE_IDENTITY_MISMATCH", "Pairing completion differs from the preview")
            if ("token" in response) != bidirectional:
                raise BoardError("NODE_IDENTITY_MISMATCH", "Pairing credential differs from the invitation direction")
        except BoardError as error:
            if error.code not in ('C4_UNAVAILABLE', 'NODE_CONTROL_UNAVAILABLE', 'NODE_RECONNECT_BACKOFF', 'NODE_CONNECT_PENDING'):
                self.revoke_inbound(record["peer"]["boardId"])
                with self._lock:
                    if invitation["inviteId"] in self._state["claims"]:
                        self._state["claims"][invitation["inviteId"]]["status"] = (
                            "expired" if "EXPIRED" in error.code else "rejected")
                        self._save()
            raise
        try:
            if bidirectional:
                self._commit(record["peer"], response["token"], bridge_id)
        except BoardError as error:
            if error.code in _DEFINITIVE_COMMIT_ERRORS:
                self.revoke_inbound(record['peer']['boardId'])
                with self._lock:
                    record['status'] = 'rejected'
                    self._save()
            raise
        with self._lock:
            self._state["claims"][invitation["inviteId"]]["status"] = "complete"
            self._state["claims"][invitation["inviteId"]].setdefault("completedAt", int(time.time()))
            self._save()
        return {"requestId": record["requestId"], "status": "complete", "peer": record["peer"]}

    def _discard_created_bridge(self, bridge_id):
        try:
            self.bridges.remove(bridge_id)
        except BoardError as error:
            if error.code != 'BRIDGE_IN_USE':
                raise
