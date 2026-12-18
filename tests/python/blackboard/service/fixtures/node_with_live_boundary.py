"""Run the real node with one deterministic attempt's live execution boundary."""
from hashlib import sha256
from pathlib import Path
import sys
from types import SimpleNamespace

from hey_my_buddy.buddy.node.archive import attempt_material
from hey_my_buddy.buddy.node.supervisor import Supervisor
from buddy.node.fixture_daemon import run_node
from hey_my_buddy.json_codec import canonical_json
from hey_my_buddy.private_files import publish_bytes
from hey_my_buddy.protocol.run_identity import RunIdentity


tick = Supervisor.tick
live_endpoint = Supervisor.live_endpoint


def tick_except_fixture(self):
    if not (self.root / "fixture-live").exists():
        tick(self)


def live_endpoint_or_fixture(self, key):
    if not (self.root / "fixture-live").exists():
        return live_endpoint(self, key)
    material = attempt_material(self.root, key)
    turn_id = material["claim"]["turn"]["turnId"]
    identity = RunIdentity(task_id=key.task_id, attempt_id=key.attempt_id, generation=key.generation,
                           turn_id=turn_id, invocation_id="execution")
    journal = Path(material["stateDir"]) / "attempts" / key.task_id / key.attempt_id / "inquiry.results.jsonl"

    def question(request, *, timeout_ms):
        text = request.payload.question
        record = key.fact() | {"version": 2, "turnId": turn_id, "inquiryId": request.request_id,
                                "question": text, "questionSha256": sha256(text.encode()).hexdigest(),
                                "state": "answered", "answer": {"text": "Settled"}}
        publish_bytes(journal, (canonical_json(record) + "\n").encode())
        return {"observed": True, "status": "answered"}

    return SimpleNamespace(identity=identity, request=question, close=lambda: None)


if __name__ == "__main__":
    Supervisor.tick = tick_except_fixture
    Supervisor.live_endpoint = live_endpoint_or_fixture
    run_node(Path(sys.argv[1]))
