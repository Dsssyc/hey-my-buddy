"""Routing starts with bounded input and reads full evidence from its frozen round."""
from blackboard.routing.test_decision import DecisionTestCase
from admission import admit_board

from hey_my_buddy.blackboard.routing import router_sequence
from hey_my_buddy.buddy.roles.router import selection_prompt
from hey_my_buddy.json_codec import canonical_json
from hey_my_buddy.private_files import read_snapshot
from hey_my_buddy.protocol.snapshot_query import SnapshotQuery


def candidate():
    def statistics(samples, first_passes, failures, median):
        return {"samples": samples, "successes": samples - failures, "firstPasses": first_passes,
                "failures": failures, "reworkRounds": 0, "defects": min(1, samples - failures),
                "firstPassRate": first_passes / samples if samples else None,
                "failureRate": failures / samples if samples else None,
                "medianDeliverySeconds": median}
    return {"buddyId": "legal", "load": {"active": 2, "limit": 2, "queued": 1,
            "wait": {"seconds": 300, "atLeast": True, "overdue": 1}},
            "statistics": {"overall": statistics(20, 16, 4, 120),
                           "byDomain": {"domain": statistics(10, 10, 0, 60)},
                           "byDomainTaskType": {"domain": {"review": statistics(4, 0, 4, None)}}}}

class RouterPromptTests(DecisionTestCase):
    def test_claim_and_prompt_stay_bounded_and_query_recovers_the_full_task(self):
        board = self.board()
        self.seed(board)
        # At byte 8192, the UTF-8 preview ends in the middle of the emoji.
        task = "维修解" * 910 + "😀" + "析器😀" * 8000
        selected = self.request(board, task=task)
        claim = admit_board(board, {"nonce": "n" * 32, "taskId": selected["runId"]})["claim"]
        document = claim["decisionInput"]
        source = document["snapshot"]
        self.assertEqual((source["namespace"], source["owner"], source["round"]), ("routing", selected["decisionId"], 1))
        self.assertEqual(document["protocolVersion"], 21)
        self.assertTrue(document["taskTruncated"])
        self.assertEqual(document["taskCharacters"], len(task))
        self.assertEqual(document["taskBytes"], len(task.encode()))
        self.assertLessEqual(len(document["task"].encode()), 8192)
        self.assertEqual(document["task"], "维修解" * 910)
        self.assertEqual(document["taskNextOffset"], len(document["task"]))
        self.assertLess(len(canonical_json(document).encode()), 12 * 1024)
        prompt = selection_prompt(document)
        self.assertIn("using taskNextOffset as the initial offset", prompt.parts.role)
        self.assertIn("following nextOffset", prompt.parts.role)
        self.assertIn(f'"taskNextOffset":{document["taskNextOffset"]}', prompt.parts.task)
        self.assertLess(len(prompt.encode()), 12 * 1024)
        for field in ("buddies", "domainNodes", "routingBasis", "resultTime", "firstPassRateInterval"):
            self.assertNotIn(f'"{field}"', prompt)
        self.assertNotIn("outputSchema", document)
        base = read_snapshot(board.directory, "routing", source["owner"], source["reference"], round=1)
        self.assertEqual(base["protocolVersion"], 21)
        self.assertNotIn("outputSchema", base)
        self.assertGreaterEqual(len(base["buddies"]), 2)
        query = SnapshotQuery(base)
        offset = document["taskNextOffset"]
        pages = [document["task"]]
        while offset is not None:
            page, _ = query.call("query_task", {"offset": offset})
            pages.append(page["text"])
            offset = page["nextOffset"]
        self.assertEqual("".join(pages), task)
        with board.store.db.read() as connection:
            dispatch = router_sequence.dispatch(connection, selected["runId"])
        from hey_my_buddy.json_codec import sha256_text
        self.assertEqual(document["inputSha256"], sha256_text(canonical_json(dispatch["document"])))

    def test_task_at_the_inline_byte_limit_has_no_offset(self):
        board = self.board()
        self.seed(board)
        task = "检" * 2728 + "😀😀"
        self.assertEqual(len(task.encode()), 8192)
        selected = self.request(board, task=task)
        claim = admit_board(board, {"nonce": "n" * 32, "taskId": selected["runId"]})["claim"]
        document = claim["decisionInput"]
        self.assertEqual(document["task"], task)
        self.assertNotIn("taskTruncated", document)
        self.assertNotIn("taskNextOffset", document)
        self.assertNotIn("taskNextOffset", selection_prompt(document))

    def test_selection_guidance_tracks_mode_truncation_and_quota(self):
        for mode in ("fast", "review"):
            for truncated in (None, False, True):
                for quota in (None, False, True):
                    with self.subTest(mode=mode, truncated=truncated, quota=quota):
                        document = {"routingMode": mode, "task": "separate task text"}
                        if truncated is not None:
                            document["taskTruncated"] = truncated
                        if quota is not None:
                            document["exploration"] = {"quota": quota}
                        prompt = selection_prompt(document)
                        self.assertEqual("query_task" in prompt.parts.role, truncated is True)
                        self.assertEqual("query_explore" in prompt.parts.role, quota is True)
                        self.assertEqual("only the frozen query tools" in prompt.parts.role, mode == "fast")
                        self.assertEqual("checkout-relative path without a :line suffix" in prompt.parts.role,
                                         mode == "review")
                        self.assertEqual(prompt.parts.task, canonical_json(document))
                        self.assertNotIn(document["task"], prompt.parts.role)

    def test_historical_protocol_20_snapshot_is_read_as_written(self):
        import json

        board = self.board()
        self.seed(board)
        selected = self.request(board)
        with board.store.db.write() as connection:
            row = connection.execute("SELECT snapshot_json FROM router_requests WHERE decision_id=?",
                                     (selected["decisionId"],)).fetchone()
            sealed = json.loads(row[0])
            base = sealed["baseInput"]
            base["protocolVersion"] = 20
            connection.execute("UPDATE router_requests SET snapshot_json=? WHERE decision_id=?",
                               (canonical_json(sealed), selected["decisionId"]))
        self.assertEqual(self.decision(board, selected["decisionId"])["input"]["protocolVersion"], 20)

    def test_historical_protocol_19_dispatch_remains_readable_without_a_snapshot_file(self):
        import json

        board = self.board()
        self.seed(board)
        selected = self.request(board)
        with board.store.db.write() as connection:
            record = connection.execute("SELECT snapshot_json FROM router_requests WHERE decision_id=?",
                                        (selected["decisionId"],)).fetchone()
            sealed = json.loads(record[0])
            base = sealed["baseInput"]
            del base["protocolVersion"]
            base["outputSchema"] = {"properties": {"buddyId": {"enum": [
                candidate["buddyId"] for candidate in base["buddies"]] + [None]}}}
            connection.execute("UPDATE router_requests SET snapshot_json=? WHERE decision_id=?",
                               (canonical_json(sealed), selected["decisionId"]))
        audit = self.decision(board, selected["decisionId"])
        self.assertEqual(audit["input"]["outputSchema"], base["outputSchema"])
        self.assertNotIn("protocolVersion", audit["input"])
