"""The public C-Two signatures are fixed for each major/minor contract version."""
from __future__ import annotations

import ast
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tomllib
import unittest

import c_two as cc
from fastdb4py.payload import CompiledSpec

from hey_my_buddy.json_codec import canonical_json
from hey_my_buddy.protocol import node_control
from hey_my_buddy.protocol.contracts import CONTRACT_VERSION


ROOT = Path(__file__).resolve().parents[3]
CONTRACT_SOURCE = ROOT / "src/hey_my_buddy/protocol/contracts.py"
NODE_SOURCE = CONTRACT_SOURCE.with_name("node_control.py")
SIGNATURE_FIXTURE = Path(__file__).with_name("contract_signatures.json")
RESOURCE_NAMES = ("BuddyControl", "ExecutionLive")
NODE_RESOURCE_NAMES = ("NodePairing", "NodeControl", "NodeExecutionSink", "BoardInput")
PAYLOAD_SPEC_NAMES = ("ENVELOPE_SPEC", "CHUNK_SPEC", "HINT_SPEC")


def contract_signature_digest(
    source: str, names: tuple[str, ...] = RESOURCE_NAMES, *, include_class_decorators: bool = False,
) -> str:
    """Hash declared signatures and decorators, including @cc.topic declarations."""
    classes = {node.name: node for node in ast.parse(source).body if isinstance(node, ast.ClassDef)}
    signatures = []
    for name in names:
        methods = [
            [method.name, [ast.unparse(decorator) for decorator in method.decorator_list],
             ast.unparse(method.args), ast.unparse(method.returns)]
            for method in classes[name].body if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        signature = [name, methods]
        if include_class_decorators:
            signature.append([ast.unparse(decorator) for decorator in classes[name].decorator_list])
        signatures.append(signature)
    canonical = json.dumps(signatures, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _parsed_spec(spec: dict) -> dict:
    with CompiledSpec.compile(canonical_json(spec).encode("utf-8")) as compiled:
        return json.loads(compiled.canonical_json())


def _fact_digest(schemas: dict, pairing_schemas: dict | None = None) -> str:
    return _digest({
        "methods": schemas,
        "pairingMethods": node_control.PAIRING_FACT_SCHEMAS if pairing_schemas is None else pairing_schemas,
        "callIdPattern": node_control.CALL_ID_PATTERN,
        "callIdSeparator": node_control.CALL_ID_SEPARATOR,
        "boardIdMetadata": node_control.BOARD_ID_METADATA,
        "nodeIdMetadata": node_control.NODE_ID_METADATA,
        "inputBindingMetadata": node_control.INPUT_BINDING_METADATA,
        "uuidPattern": node_control.UUID_PATTERN,
        "sessionGroupPattern": node_control.SESSION_GROUP_PATTERN,
        "sha256Pattern": node_control.SHA256_PATTERN.pattern,
        "inquiryIdPattern": node_control.INQUIRY_ID_PATTERN.pattern,
        "maxQuestionBytes": node_control.MAX_QUESTION_BYTES,
        "maxControlBytes": node_control.MAX_CONTROL_BYTES,
        "maxPairingBytes": node_control.MAX_PAIRING_BYTES,
        "maxChunkBytes": node_control.MAX_CHUNK_BYTES,
        "maxSnapshotBytes": node_control.MAX_SNAPSHOT_BYTES,
        "maxInputBytes": node_control.MAX_INPUT_BYTES,
        "maxI64": node_control.MAX_I64,
        "maxTextBytes": node_control.MAX_TEXT_BYTES,
        "maxFactItems": node_control.MAX_FACT_ITEMS,
        "maxWorkspaceInspections": node_control.MAX_WORKSPACE_INSPECTIONS,
        "maxSeconds": node_control.MAX_SECONDS,
        "maxWaitMs": node_control.MAX_WAIT_MS,
    })


def node_signatures(source: str) -> dict:
    return {
        "astSha256": contract_signature_digest(source, NODE_RESOURCE_NAMES, include_class_decorators=True),
        "descriptorSha256": {
            name: _digest(json.loads(cc.contract.export_descriptor(getattr(node_control, name))))
            for name in NODE_RESOURCE_NAMES
        },
        "payloadSha256": {
            name: _digest(_parsed_spec(getattr(node_control, name))) for name in PAYLOAD_SPEC_NAMES
        },
        "factsSha256": _fact_digest(node_control.NODE_FACT_SCHEMAS),
    }


class ContractVersionTests(unittest.TestCase):
    def test_contract_version_matches_software_major_and_minor(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        major, minor, _patch = project["project"]["version"].split(".")
        self.assertEqual(CONTRACT_VERSION, f"{major}.{minor}.0")

    def test_contract_signatures_match_the_pinned_version(self):
        fixture = json.loads(SIGNATURE_FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(CONTRACT_VERSION, fixture["contractVersion"])
        self.assertEqual(contract_signature_digest(CONTRACT_SOURCE.read_text(encoding="utf-8")), fixture["sha256"])
        self.assertEqual(node_signatures(NODE_SOURCE.read_text(encoding="utf-8")), fixture["node"])

    def test_cleanup_workspace_accepts_only_a_boolean_missing_fence(self):
        board_id = "00000000-0000-4000-8000-000000000001"
        fact = {"boardId": board_id, "nodeId": board_id, "ledgerId": board_id, "allocationId": "ws-" + "1" * 32}
        for expected in (True, False):
            with node_control.encode_envelope(fact | {"expectMissing": expected}) as request:
                self.assertIs(node_control.decode_request("cleanup_workspace", request, board_id=board_id)["expectMissing"],
                              expected)
        with node_control.encode_envelope(fact | {"expectMissing": "true"}) as request, self.assertRaises(ValueError):
            node_control.decode_request("cleanup_workspace", request, board_id=board_id)

    def test_node_management_contract_exposes_only_board_operations(self):
        from hey_my_buddy.protocol.contracts import BuddyControl

        names = set(vars(BuddyControl))
        self.assertEqual({name for name in names if name.startswith("node_")}, {
            "node_pair", "node_revoke", "node_list", "node_rename", "node_account_scope", "node_workspace_root",
        })
        self.assertEqual({name for name in names if name.startswith("mesh_")}, {
            "mesh_configure", "mesh_invite", "mesh_invite_revoke", "mesh_pair",
        })

    def test_bare_imports_do_not_load_fastdb_or_numpy(self):
        for module in ("c_two", "hey_my_buddy.protocol.contracts"):
            with self.subTest(module=module):
                result = subprocess.run(
                    [sys.executable, "-c", f"import sys; import {module}; "
                     "assert 'fastdb4py' not in sys.modules and 'numpy' not in sys.modules"],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_signature_digest_changes_when_a_method_signature_changes(self):
        source = CONTRACT_SOURCE.read_text(encoding="utf-8")
        changed = source.replace(
            "def ping(self, request_json: str) -> str:",
            "def ping(self, request_json: bytes) -> str:",
            1,
        )
        self.assertNotEqual(changed, source)
        self.assertNotEqual(contract_signature_digest(changed), contract_signature_digest(source))

    def test_signature_digest_changes_when_a_topic_decorator_changes(self):
        source = CONTRACT_SOURCE.read_text(encoding="utf-8")
        removed = source.replace("    @cc.topic\n", "", 1)
        self.assertNotEqual(removed, source)
        self.assertNotEqual(contract_signature_digest(removed), contract_signature_digest(source))

    def test_node_decorator_changes_ast_and_descriptor_digests(self):
        source = NODE_SOURCE.read_text(encoding="utf-8")
        class_start = source.index("class NodeControl:")
        changed = source[:class_start] + source[class_start:].replace("    @cc.read\n", "", 1)
        self.assertNotEqual(
            contract_signature_digest(changed, NODE_RESOURCE_NAMES, include_class_decorators=True),
            contract_signature_digest(source, NODE_RESOURCE_NAMES, include_class_decorators=True),
        )
        # Compile the edited class so the export uses the changed SDK binding.
        node_class = next(node for node in ast.parse(changed).body
                          if isinstance(node, ast.ClassDef) and node.name == "NodeControl")
        namespace = vars(node_control).copy()
        exec(compile(ast.Module(body=[node_class], type_ignores=[]), str(NODE_SOURCE), "exec"), namespace)
        self.assertNotEqual(
            _digest(json.loads(cc.contract.export_descriptor(namespace["NodeControl"]))),
            _digest(json.loads(cc.contract.export_descriptor(node_control.NodeControl))),
        )

    def test_node_payload_field_changes_the_parsed_spec_digest(self):
        changed = deepcopy(node_control.CHUNK_SPEC)
        changed["entries"][1]["type"]["nullable"] = True
        self.assertNotEqual(_digest(_parsed_spec(changed)), _digest(_parsed_spec(node_control.CHUNK_SPEC)))

    def test_node_fact_field_changes_the_fact_digest(self):
        changed = deepcopy(node_control.NODE_FACT_SCHEMAS)
        changed["cleanup_archive"]["request"]["optional"].pop("archiveSha256")
        self.assertNotEqual(_fact_digest(changed), _fact_digest(node_control.NODE_FACT_SCHEMAS))

    def test_pairing_fact_field_changes_the_fact_digest(self):
        changed = deepcopy(node_control.PAIRING_FACT_SCHEMAS)
        changed["claim_invite"]["request"]["required"].pop("reverseToken")
        self.assertNotEqual(_fact_digest(node_control.NODE_FACT_SCHEMAS, changed),
                            _fact_digest(node_control.NODE_FACT_SCHEMAS))
        self.assertEqual(set(node_control.PAIRING_FACT_SCHEMAS), {"preview", "claim_invite"})
        self.assertEqual(set(vars(node_control.NodePairing)) & {
            "preview", "claim_invite", "request_pair", "poll_pair", "complete_pair",
        }, {"preview", "claim_invite"})
