"""Relay lifecycle and cross-relay C-Two calls against the minimum supported c4."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import secrets
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
import uuid

import c_two as cc
from c_two import error as rpc_error

from hey_my_buddy.blackboard.service.daemon import Daemon
from hey_my_buddy.cli.daemon import start_node
from hey_my_buddy.buddy.node.daemon import _BoardControl
from hey_my_buddy.errors import BoardError
from hey_my_buddy.protocol.c4_relay import (
    C4RelaySupervisor, free_loopback_port, network_config_path, read_private_json, resolve_c4_binary, write_private_json,
)
from hey_my_buddy.protocol.node_client import NodeClient, NodeEndpoint, NodeTarget, _Target
from hey_my_buddy.protocol.node_control import BOARD_ID_METADATA, NodeControl
from hey_my_buddy.protocol.requests import NodeNetworkRequest, dump_request
from support import BoardTestCase


def until(action, *, timeout=25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = action()
        except (BoardError, rpc_error.CCBaseError, FileNotFoundError) as error:
            last = error
        else:
            if result:
                return result
            last = result
        time.sleep(0.1)
    raise AssertionError(f"Condition did not become true: {last}")


def test_binary(case):
    try:
        return resolve_c4_binary()
    except BoardError as error:
        case.skipTest(error.message)


@contextmanager
def bridge(root, binary):
    log = root / "bridge.log"
    state = root / "bridge"
    with log.open("wb") as writer:
        child = subprocess.Popen([binary, "bridge", "--bind", "127.0.0.1:0", "--quic-bind", "off",
                                  "--state-dir", str(state)], stdin=subprocess.DEVNULL,
                                 stdout=writer, stderr=subprocess.STDOUT)
    def credentials():
        output = log.read_text(encoding="utf-8")
        if child.poll() is not None:
            raise AssertionError(f"c4 bridge exited with {child.returncode}")
        url = re.search(r"--bridge '([^']+)'", output)
        if url and (state / "bridge-token").exists():
            return {"bridge": url[1], "bridgeToken": (state / "bridge-token").read_text().strip(),
                    "clusterSecret": secrets.token_hex(32)}
        return None
    try:
        yield until(credentials)
    finally:
        if child.poll() is None:
            child.terminate()
        child.wait(timeout=5)


class RelayTests(BoardTestCase):
    def test_explicit_private_and_path_binary_lookup_order(self):
        module = "hey_my_buddy.protocol.c4_relay"
        explicit = str(self.directory / "explicit-c4")
        system_binary = str(self.directory / "system-c4")
        for platform, filename in (("posix", "c4"), ("nt", "c4.exe")):
            with self.subTest(platform=platform), patch(f"{module}.data_root", return_value=self.directory), \
                    patch(f"{module}.os", SimpleNamespace(name=platform, path=os.path)), \
                    patch(f"{module}.shutil.which") as which, patch(f"{module}.subprocess.run") as run:
                run.return_value = Mock(stdout="c4 0.9.0-rc.7\n", returncode=0)
                private = str(self.directory / "bin" / filename)
                for requested, found, calls in (
                    (explicit, explicit, [call(explicit)]),
                    (None, private, [call(private)]),
                    (None, system_binary, [call(private), call("c4")]),
                ):
                    which.reset_mock()
                    which.side_effect = [None, found] if len(calls) == 2 else [found]
                    self.assertEqual(resolve_c4_binary(requested), found)
                    self.assertEqual(which.call_args_list, calls)
                    self.assertEqual(run.call_args.args[0], [found, "--version"])

    def test_release_and_release_candidate_order(self):
        with patch("hey_my_buddy.protocol.c4_relay.shutil.which", return_value="c4"), \
                patch("hey_my_buddy.protocol.c4_relay.subprocess.run") as run:
            for version, accepted in (("0.9.0-rc.6", False), ("0.9.0-rc.7", True), ("0.9.0", True),
                                      ("0.9.1", True), ("0.8.9", False)):
                with self.subTest(version=version):
                    run.return_value = Mock(stdout=f"c4 {version}\n", returncode=0)
                    if accepted:
                        self.assertEqual(Path(resolve_c4_binary()).name, "c4")
                    else:
                        with self.assertRaises(BoardError) as failure:
                            resolve_c4_binary()
                        self.assertEqual(failure.exception.code, "C4_VERSION_UNSUPPORTED")
                        self.assertIn(version, failure.exception.message)

    def test_bridge_configuration_generates_and_reuses_one_secret(self):
        daemon = Daemon(self.directory, start_node=start_node)
        self.addCleanup(daemon.store.db.close)
        daemon.node = SimpleNamespace(board_id="board", node_id="node")
        params = dump_request(NodeNetworkRequest(action="configure", network={
            "bridge": "https://example.test", "clusterSecret": None,
        }))
        config_path = network_config_path(self.directory)
        with patch("hey_my_buddy.blackboard.service.daemon.C4RelaySupervisor") as relay:
            daemon.configure_network(params)
            first = read_private_json(config_path)
            self.assertEqual(first["relayId"], "hmb-node-node")
            self.assertRegex(first["clusterSecret"], r"^[0-9a-f]{64}$")
            daemon.configure_network(params)
            self.assertEqual(read_private_json(config_path), first)
            relay.assert_called_once()
            daemon.configure_network({"action": "configure", "network": {"bridge": "https://other.test"}})
            switched = read_private_json(config_path)
            self.assertRegex(switched["clusterSecret"], r"^[0-9a-f]{64}$")
            self.assertNotEqual(switched["clusterSecret"], first["clusterSecret"])
        with self.assertRaisesRegex(ValueError, "bridgeToken requires bridge"):
            NodeNetworkRequest(action="configure", network={"bridgeToken": "token"})
        with self.assertRaises(BoardError) as error:
            daemon.configure_network({"action": "configure", "network": {"relayId": "hmb-node-other"}})
        self.assertEqual(error.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(read_private_json(config_path), switched)

    def test_legacy_relay_is_retired_before_reconfiguration(self):
        daemon = Daemon(self.directory, start_node=start_node)
        self.addCleanup(daemon.store.db.close)
        daemon.node = SimpleNamespace(board_id="board", node_id="node")
        config_path = network_config_path(self.directory)
        legacy = {"bridge": "https://example.test", "clusterSecret": "old-secret", "relayId": "hmb-board-board"}
        write_private_json(config_path, legacy)
        lifecycle = Mock()
        lifecycle.old.force_leave.side_effect = BoardError("C4_FORCE_LEAVE_FAILED", "Unavailable")
        lifecycle.supervisor.return_value.status.return_value = {"running": True}
        lifecycle.supervisor.return_value.config = legacy
        daemon.relay = lifecycle.old
        with patch("hey_my_buddy.blackboard.service.daemon.C4RelaySupervisor", lifecycle.supervisor), \
                self.assertLogs(level="WARNING"):
            daemon.configure_network({"action": "configure", "network": {"bridge": legacy["bridge"]}})
        self.assertEqual(lifecycle.mock_calls[:4], [
            call.old.force_leave("hmb-board-board"), call.old.stop(),
            call.supervisor(self.directory / "network", legacy | {"relayId": "hmb-node-node"},
                            daemon._register_relay_runtimes,
                            routes=("hmb-pair-node", "hmb-node-node", "hmb-board-input-board")),
            call.supervisor().start(),
        ])
        self.assertEqual(read_private_json(config_path), legacy | {"relayId": "hmb-node-node"})

    def test_platform_specific_directory_ownership(self):
        module = "hey_my_buddy.protocol.c4_relay"
        with patch(f"{module}.resolve_c4_binary", return_value="c4"):
            relay = C4RelaySupervisor(self.directory, {"bridge": "https://example.test", "clusterSecret": "secret"},
                                      Mock())
        with patch(f"{module}.os") as windows, \
                patch(f"{module}.ensure_private_dir", side_effect=lambda path: path) as ensure:
            windows.name = "nt"
            argv = relay._command(12345)
            self.assertNotIn("--ipc-root", argv)
            self.assertEqual(argv[argv.index("--state-dir") + 1], str(relay.state_dir))
            ensure.assert_called_once_with(relay.state_dir.parent)
            self.assertFalse(relay.state_dir.exists())
        with patch(f"{module}.os") as posix, patch(f"{module}.ensure_private_dir", side_effect=lambda path: path):
            posix.name = "posix"
            self.assertIn("--ipc-root", relay._command(12345))

    def test_reconnecting_node_waits_at_most_five_seconds_after_a_failure(self):
        target = _Target("board", "node", NodeTarget("token", lambda: None), 8, 1, 0.25, 0.1)
        self.addCleanup(target.runtime.shutdown, timeout=5)
        with patch("hey_my_buddy.protocol.node_client.time.monotonic", return_value=100):
            for _ in range(12):
                target._back_off()
            self.assertEqual(target.next_open, 105.0)
        with patch("hey_my_buddy.protocol.node_client.time.monotonic", return_value=120):
            target._back_off()
            self.assertAlmostEqual(target.next_open, 120.1)

    def test_windows_relay_keeps_the_job_handle_until_shutdown(self):
        module = "hey_my_buddy.protocol.c4_relay"
        runtime = Mock()
        child = Mock(pid=4321)
        child.poll.return_value = None
        runtime.shutdown.return_value = {"completed": True}
        with patch(f"{module}.resolve_c4_binary", return_value="c4"):
            relay = C4RelaySupervisor(self.directory, {"bindPort": 12345}, lambda *_: runtime)
        windows = SimpleNamespace(name="nt", fdopen=os.fdopen, O_CREAT=os.O_CREAT, O_WRONLY=os.O_WRONLY)
        with patch(f"{module}.os", windows), \
                patch.object(relay, "_command", return_value=["c4"]), \
                patch(f"{module}._json_request", return_value={"status": "ok"}), \
                patch(f"{module}.owned_popen", return_value=child) as spawn:
            relay._spawn()
            spawn.assert_called_once()
            child._buddy_job.close.assert_not_called()
            relay._retire()
        child._buddy_job.close.assert_called_once_with()
        child.wait.assert_called_once_with()
        child.terminate.assert_not_called()

    def test_shutdown_withdraws_routes_before_stopping_a_live_child(self):
        with patch("hey_my_buddy.protocol.c4_relay.resolve_c4_binary", return_value="c4"):
            relay = C4RelaySupervisor(self.directory, {}, Mock())
        owned = Mock()
        relay._child = owned.child
        relay._runtimes = [owned.runtime]
        owned.child.poll.return_value = None
        owned.runtime.shutdown.return_value = {"completed": True}
        relay._retire()
        self.assertEqual(owned.mock_calls, [
            call.child.poll(), call.runtime.shutdown(timeout=5), call.child.terminate(), call.child.wait(timeout=3),
        ])

    def test_crash_cleanup_reaps_child_even_when_runtime_shutdown_is_incomplete(self):
        with patch("hey_my_buddy.protocol.c4_relay.resolve_c4_binary", return_value="c4"):
            relay = C4RelaySupervisor(self.directory, {}, Mock())
        owned = Mock()
        relay._child = owned.child
        relay._runtimes = [owned.runtime]
        owned.child.poll.return_value = -9
        owned.runtime.shutdown.return_value = {"completed": False}
        with self.assertLogs(level="WARNING"):
            relay._retire()
        self.assertEqual(owned.mock_calls, [
            call.child.poll(), call.child.wait(), call.runtime.shutdown(timeout=5),
        ])
        self.assertEqual(relay._runtimes, [])
        self.assertIsNone(relay._child)

    def test_three_routes_are_required_and_each_runtime_is_closed(self):
        module = "hey_my_buddy.protocol.c4_relay"
        with patch(f"{module}.resolve_c4_binary", return_value="c4"):
            relay = C4RelaySupervisor(self.directory, {}, Mock(), routes=("pair", "node", "input"))
        relay.url = "http://127.0.0.1:1"
        with patch(f"{module}._json_request", return_value={"routes": ["pair", "node", "input"]}):
            self.assertTrue(relay._routes_registered())
        with patch(f"{module}._json_request", return_value={"routes": ["pair", "input"]}):
            self.assertFalse(relay._routes_registered())
        with patch(f"{module}._json_request", return_value={"routes": [
                {"name": "pair", "locality": "local"}, {"name": "node", "locality": "peer"},
                {"name": "input", "locality": "local"}]}):
            self.assertFalse(relay._routes_registered())
        runtimes = [Mock() for _ in range(3)]
        for runtime in runtimes:
            runtime.shutdown.return_value = {"completed": True}
        relay._runtimes = runtimes
        relay._retire()
        for runtime in runtimes:
            runtime.shutdown.assert_called_once_with(timeout=5)

    def test_partial_registration_closes_every_runtime_already_created(self):
        daemon = Daemon(self.directory, start_node=start_node)
        self.addCleanup(daemon.store.db.close)
        for failed_stage in ("node", "input"):
            with self.subTest(failed_stage=failed_stage):
                pairing = Mock()
                node = Mock()
                daemon.register_pairing_relay = Mock(return_value=pairing)
                daemon.node = SimpleNamespace(register_relay=Mock(return_value=node))
                if failed_stage == "node":
                    daemon.node.register_relay.side_effect = RuntimeError("node registration failed")
                with patch.object(daemon, "_register_relay_input", side_effect=RuntimeError("input registration failed")):
                    with self.assertRaises(RuntimeError):
                        daemon._register_relay_runtimes("http://127.0.0.1:1", None)
                pairing.shutdown.assert_called_once_with(timeout=5)
                if failed_stage == "input":
                    node.shutdown.assert_called_once_with(timeout=5)
                else:
                    node.shutdown.assert_not_called()

    def test_known_peers_are_scoped_bounded_and_removed_on_revoke(self):
        module = "hey_my_buddy.protocol.c4_relay"
        config = {"bridge": "https://bridge.test", "clusterSecret": "secret", "relayId": "self"}
        with patch(f"{module}.resolve_c4_binary", return_value="c4"):
            relay = C4RelaySupervisor(self.directory, config, Mock())
            peers = [{"relay_id": "self", "status": "Alive",
                      "address": {"iroh": {"endpoint_id": "self"}}}]
            peers.extend({"relay_id": f"peer-{index}", "status": "Alive",
                          "address": {"iroh": {"endpoint_id": f"seed-{index}"}}}
                         for index in range(40))
            peers.append({"relay_id": "dead", "status": "Dead",
                          "address": {"iroh": {"endpoint_id": "dead"}}})
            peers.append({"relay_id": "alias", "status": "Alive",
                          "address": {"iroh": {"endpoint_id": "seed-39"}}})
            relay._endpoint = {"seedUrl": "iroh://own-endpoint"}
            peers.append({"relay_id": "aliased-self", "status": "Alive",
                          "address": {"iroh": {"endpoint_id": "own-endpoint"}}})
            relay._remember_seeds(peers)
            saved = read_private_json(relay.known_peers_path)
            self.assertEqual(saved["network"], relay.network_fingerprint)
            self.assertEqual(len(saved["peers"]), 32)
            self.assertNotIn("self", saved["peers"])
            self.assertNotIn("dead", saved["peers"])
            self.assertNotIn("aliased-self", saved["peers"])
            self.assertEqual(list(saved["peers"].values()).count("iroh://seed-39"), 1)
            restored = C4RelaySupervisor(self.directory, config, Mock())
            self.assertEqual(restored._peer_seeds, saved["peers"])
            self.assertIn("iroh://seed-39", restored._command(12345)[-1])
            restored.forget_peer("alias")
            self.assertNotIn("alias", read_private_json(relay.known_peers_path)["peers"])
            restored._remember_seeds([{"relay_id": "alias", "status": "Alive",
                                       "address": {"iroh": {"endpoint_id": "seed-39"}}}])
            self.assertNotIn("alias", restored._peer_seeds)
            restarted = C4RelaySupervisor(self.directory, config, Mock())
            restarted._remember_seeds([{"relay_id": "alias", "status": "Alive",
                                        "address": {"iroh": {"endpoint_id": "seed-39"}}}])
            self.assertNotIn("alias", restarted._peer_seeds)
            restarted.allow_peer("alias")
            restarted._remember_seeds([{"relay_id": "alias", "status": "Alive",
                                        "address": {"iroh": {"endpoint_id": "seed-39"}}}])
            self.assertEqual(restarted._peer_seeds["alias"], "iroh://seed-39")
            other = C4RelaySupervisor(self.directory, config | {"clusterSecret": "other"}, Mock())
            self.assertEqual(other._peer_seeds, {})
            self.assertEqual(read_private_json(relay.known_peers_path)["peers"], {})
            self.assertNotEqual(other.network_fingerprint, relay.network_fingerprint)

    def test_peer_call_child_restart_registration_and_force_leave(self):
        binary = test_binary(self)
        board_id, node_id, ledger_id = (str(uuid.uuid4()) for _ in range(3))
        route = f"hmb-node-{node_id}"
        binding = {"boardId": board_id, "nodeId": node_id}
        registrations = []
        connection_events = []

        class ObserveEvents:
            def __init__(self, events):
                self.events = events

            def recv(self, *, timeout):
                event = self.events.recv(timeout=timeout)
                if event is not None:
                    connection_events.append(event.kind)
                return event

            def close(self):
                self.events.close()

        def board_ready(url, root):
            runtime = cc.Runtime(inherit_env=False)
            runtime.set_local_endpoint(root=root)
            runtime.set_relay_anchor(url)
            return runtime

        def node_ready(url, root):
            runtime = board_ready(url, root)
            runtime.set_server(admission_hook=lambda context: cc.AdmissionDecision.allow(
                extension=context.metadata[BOARD_ID_METADATA]))
            ledger = SimpleNamespace(ledger_id=ledger_id, capacity=4, active_count=lambda _: 0)
            node = SimpleNamespace(node_id=node_id, local_board_id=board_id, name="remote", ledger=ledger, runtime=None,
                                   runtime_id=ledger_id)
            runtime.register(NodeControl, _BoardControl(node), name=route)
            registrations.append(runtime)
            return SimpleNamespace(connection_events=lambda: ObserveEvents(runtime.connection_events()),
                                   shutdown=runtime.shutdown)

        with bridge(self.directory, binary) as config:
            board = C4RelaySupervisor(self.directory / "board", config | {"relayId": "board"}, board_ready)
            board.start()
            try:
                node = C4RelaySupervisor(self.directory / "node", config | {
                    "relayId": "node", "seeds": [board.endpoint()["seedUrl"]]}, node_ready)
                node.start()
                client = NodeClient(board_id, {node_id: NodeTarget(
                    "a" * 64, lambda: NodeEndpoint(node_id, board.url, board.ipc_root, route))}, timeout=2)
                try:
                    until(lambda: client.call("node_info", binding))
                    first = node.endpoint()
                    node._child.kill()
                    until(lambda: node.endpoint()["pid"] != first["pid"])
                    self.assertEqual(node.endpoint()["seedUrl"], first["seedUrl"])
                    self.assertGreaterEqual(len(registrations), 2)
                    self.assertIn("closed", connection_events)
                    self.assertEqual(until(lambda: client.call("node_info", binding), timeout=75)["ledgerId"], ledger_id)
                    self.assertTrue(board.status()["peers"])
                    stable_pid = node.endpoint()["pid"]
                    client.close()
                    time.sleep(0.8)
                    self.assertEqual(node.endpoint()["pid"], stable_pid)
                    self.assertTrue(node._routes_registered())
                    client = NodeClient(board_id, {node_id: NodeTarget(
                        "a" * 64, lambda: NodeEndpoint(node_id, board.url, board.ipc_root, route))}, timeout=2)

                    first = board.endpoint()
                    new_port = free_loopback_port()
                    with patch("hey_my_buddy.protocol.c4_relay.free_loopback_port", return_value=new_port):
                        board._child.kill()
                        restarted = until(lambda: board.endpoint() if board.endpoint()["pid"] != first["pid"] else None)
                    self.assertEqual(restarted["url"], f"http://127.0.0.1:{new_port}")
                    self.assertNotEqual(restarted["url"], first["url"])
                    self.assertEqual(until(lambda: client.call("node_info", binding), timeout=75)["ledgerId"], ledger_id)
                    self.assertEqual(node.endpoint()["pid"], stable_pid)

                    node._child.kill()
                    node._stop.set()
                    until(lambda: board.force_leave("node") or True, timeout=90)
                    until(lambda: not any(peer["relay_id"] == "node" and peer["status"] == "Alive"
                                          for peer in board.status()["peers"]))
                finally:
                    client.close()
                    node.stop()
                self.assertFalse((node.directory / "relay.json").exists())
            finally:
                board.stop()

    def test_one_of_three_local_routes_drops_and_supervisor_rebuilds_all(self):
        binary = test_binary(self)
        board_id, node_id, ledger_id = (str(uuid.uuid4()) for _ in range(3))
        routes = (f"hmb-pair-{node_id}", f"hmb-node-{node_id}", f"hmb-board-input-{board_id}")
        generations = []

        def register(url, root):
            self.assertFalse(relay.publication.exists())
            runtimes = []
            ledger = SimpleNamespace(ledger_id=ledger_id, capacity=4, active_count=lambda _: 0)
            node = SimpleNamespace(node_id=node_id, local_board_id=board_id, name="remote", ledger=ledger,
                                   runtime=None, runtime_id=ledger_id)
            for route in routes:
                runtime = cc.Runtime(inherit_env=False)
                runtime.set_local_endpoint(root=root)
                runtime.set_relay_anchor(url)
                runtime.set_server(admission_hook=lambda context: cc.AdmissionDecision.allow(
                    extension=context.metadata.get(BOARD_ID_METADATA, board_id)))
                runtime.register(NodeControl, _BoardControl(node), name=route)
                runtimes.append(runtime)
            generations.append(runtimes)
            return runtimes

        with bridge(self.directory, binary) as config:
            relay = C4RelaySupervisor(self.directory / "three", config | {"relayId": f"hmb-node-{node_id}"},
                                      register, routes=routes)
            relay.start()
            try:
                first = relay.endpoint()["pid"]
                self.assertEqual(len(generations[0]), 3)
                for index in range(3):
                    generations[index][index].shutdown(timeout=5)
                    first = until(lambda: relay.endpoint()["pid"] if relay.endpoint()["pid"] != first else None,
                                  timeout=30)
                    self.assertGreaterEqual(len(generations), index + 2)
                    self.assertTrue(relay._routes_registered())
            finally:
                relay.stop()


if __name__ == "__main__":
    import unittest
    unittest.main()
