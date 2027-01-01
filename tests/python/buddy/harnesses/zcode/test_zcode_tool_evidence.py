"""ZCode native tool facts: projection into the shared evidence and receipt wiring.

No paid model calls: the projection matrix runs against raw fake app-server
frames and the controller wiring runs against the fake ZCode app-server only.
The fake app-server and its harness live here and are shared with
``test_no_tool_zcode`` so the no-tool regression keeps its native-parameter
assertions against the same server.
"""
from __future__ import annotations

import json
import inspect
import os
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock
from buddy.harnesses.fixture_selection import select_fixture
from buddy.harnesses.zcode.fixtures.mcp import list_private_tools

from hey_my_buddy.protocol import tool_evidence
from hey_my_buddy.buddy.harnesses.base import ExecutionContext, NoToolStructuredRequest
from hey_my_buddy.buddy.harnesses.zcode.adapter import ZcodeAdapter
from hey_my_buddy.buddy.roles.controller import FastPreparation, start_router_preparation
from hey_my_buddy.buddy.roles.structured_call import collect
from hey_my_buddy.buddy.harnesses.zcode.protocol import NativeError
from hey_my_buddy.buddy.harnesses.zcode.tool_evidence import ZcodeToolFacts
from hey_my_buddy.json_codec import canonical_json
from hey_my_buddy.paths import native_path


SCHEMA = {"type": "object", "properties": {"choice": {"type": "string", "enum": ["a"]}},
          "required": ["choice"], "additionalProperties": False}

BINDING = {"harness": "zcode", "taskId": "task-1", "attemptId": "attempt-1", "generation": 3}
ROOT = {"sessionId": "s-1", "turnId": "t-1"}

FAKE = '''#!/usr/bin/env python3
import json, os, subprocess, sys, time
from pathlib import Path
''' + inspect.getsource(list_private_tools) + '''
sys.stdin.reconfigure(encoding='utf-8')
if '--version' in sys.argv:
    print('fixture-0.16.9'); sys.exit(0)
case = os.environ.get('HMB_ZCODE_TEST_CASE', 'ok')
snapshot_scope, _, snapshot_fault = case.removeprefix('snapshot-').partition('-')
snapshot_name = 'mcp__hey_my_buddy_snapshot__query_task'
session = 0
subscribed = False
closed = False
prompt_count = 0
inputs = []
requests = []
messages = []
workspace = {}
provider = 'fixture-api'
if case == 'native-config':
    personal = Path(os.environ['ZCODE_DATA_BASE_DIR']) / '.zcode/v2/provider_config.json'
    provider = json.loads(personal.read_text(encoding='utf-8'))['config']['providerConfigRules']['providerRules'][0]['providerId']
Path(__file__).with_name('launch-environment.json').write_text(json.dumps(
    {key: value for key, value in os.environ.items() if key.startswith('ZCODE_')}), encoding='utf-8', newline='\\n')
def send(data):
    print(json.dumps(data), flush=True)
def event(kind, seq, payload):
    send({'method':'session/event','params':{'sessionId':f's-{session}','turnId':f't-{prompt_count or 1}',
          'seq':prompt_count * 100 + seq,'type':kind,'payload':payload}})
for line in sys.stdin:
    call = json.loads(line); method = call['method']; p = call.get('params', {})
    if method in ('session/create', 'session/subscribe', 'session/send', 'session/close'):
        requests.append({'method': method, 'params': p})
        Path(__file__).with_name('rpc-trace.json').write_text(json.dumps(requests), encoding='utf-8')
    result = {}
    if method == 'runtime/capabilities':
        send({'method':'startup/storageState','params':{'phase':'ready','elapsedMs':10}})
    if method == 'session/create':
        assert 'titleGenerationEnabled' not in p
        if case == 'discovery' or case == 'native-config' and 'mcpServers' not in p:
            assert p['toolAllowlist'] == []
        elif case.startswith('snapshot-'):
            assert len(p['mcpServers']) == 1
            server = p['mcpServers'][0]
            assert server['name'] == 'hey_my_buddy_snapshot'
            from hey_my_buddy.buddy.roles.snapshot_mcp import SnapshotService
            service = SnapshotService.from_file(Path(server['args'][-1]))
            exact = ['mcp__hey_my_buddy_snapshot__' + tool['name'] for tool in service.tools]
            assert set(p['toolAllowlist']) == set(exact + (
                ['Read', 'Glob', 'Grep', 'Bash', 'WebFetch'] if snapshot_scope == 'read' else []))
        elif case in ('write-final', 'write-post-close'):
            assert p.get('mode') == 'yolo' and p['mcpServers'] == []
        else:
            assert p['toolAllowlist'] == [] and p['mcpServers'] == []
            assert p['offPeakToolEnabled'] is False and p['dynamicWorkflowEnabled'] is False
        if p.get('mcpServers'):
            list_private_tools(p['mcpServers'])
        session += 1; workspace = p['workspace']; subscribed = False; closed = False; prompt_count = 0; messages = []
        result = {'session':{'sessionId':f's-{session}','sessionKind':'interactive','workspace':workspace},
          'settings':{'model':{'available':[{'ref':{'providerId':provider,'modelId':'fixture-model'},
          'reasoning':{'levels':[{'value':'low'}]}}]},'thoughtLevel':{'current':'low'}}}
        send({'id':'runtime-preferences','method':'session/requestRuntimePreferences',
              'params':{'sessionId':f's-{session}','scope':'runtime-materialization'}})
        reply = json.loads(sys.stdin.readline())
        Path(__file__).with_name('runtime-preferences-reply.json').write_text(json.dumps(reply['result']), encoding='utf-8', newline='\\n')
        if case.startswith('snapshot-'):
            send({'method':'session/lifecycle/changed','params':{'sessionId':f's-{session}','state':'starting','generation':1,'revision':1,'lastError':None}})
            send({'id':f'official-auth-{session}','method':'interaction/requestOfficialMcpAuthHeaders',
                  'params':{'mcpKey':'sites','pluginId':'zcode-site@zcode-plugins-official'}})
            auth_reply = json.loads(sys.stdin.readline())
            assert auth_reply['error']['code'] == -32601
            send({'method':'session/lifecycle/changed','params':{'sessionId':f's-{session}','state':'ready','generation':1,'revision':2,'lastError':None}})
        if case == 'preference-correct' and session == 1:
            settings = Path(os.environ['ZCODE_DATA_BASE_DIR']) / '.zcode/v2/setting.json'
            settings.write_text(json.dumps({'memoryEnabled':False, 'nativeSearchEnhancementsEnabled':False}), encoding='utf-8', newline='\\n')
    elif method in ('session/setModel','session/setThoughtLevel'):
        result = {'session':{'sessionId':f's-{session}','workspace':workspace},
          'settings':{'model':{'current':{'providerId':provider,'modelId':'fixture-model',
          'options':{'reasoningLevel':'low'}}},'thoughtLevel':{'current':'low'}}}
    elif method == 'session/messages':
        cursor = p.get('afterMessageId')
        if case == 'quota-read-error' and subscribed and prompt_count:
            result = {'messages':'invalid'}
        elif case == 'usage-correct-lost-cursor' and prompt_count == 2:
            result = {'messages': messages if cursor == 'a-1' else []}
        elif cursor:
            start = next((i + 1 for i, item in enumerate(messages)
                          if item['info']['messageId'] == cursor), 0)
            result = {'messages': messages[start:]}
        else:
            result = {'messages': messages}
    elif method == 'session/subscribe':
        assert p['deliveryKind'] == 'web-remote-replayable' and p['includeSnapshot'] is False
        subscribed = True
    elif method == 'session/send':
        assert case != 'discovery', 'discovery must never send an input'
        assert subscribed and not closed and p['sessionId'] == f's-{session}'
        assert p['inputId'] not in inputs
        inputs.append(p['inputId'])
        if case == 'reverse-before-send-reply':
            send({'id':'srv-before-reply','method':'interaction/requestPermission',
                  'params':{'sessionId':f's-{session}','kind':'shell'}})
            reply = json.loads(sys.stdin.readline())
            Path('refusal-reply.json').write_text(json.dumps(
                {'id':reply.get('id'),'refused':'error' in reply}), encoding='utf-8', newline='\\n')
            time.sleep(30)
            sys.exit(0)
        result = {'accepted':True,'sessionId':f's-{session}'}
    elif method == 'session/close':
        if closed:
            send({'id':call['id'],'error':{'code':-32004,'message':'Session is not active'}})
            continue
        closed = True
        result = {'closed': case not in ('close-fail', 'correct-close-fail')}
    if case == 'native-stream' and method == 'session/create':
        event('session.created',1,{})
        send({'method':'state.updated','params':{'scope':'server','reason':'session_created'}})
    if case == 'native-stream' and method == 'session/setModel':
        event('session.updated',2,{})
    send({'id':call['id'],'result':result})
    if method == 'session/close' and case == 'post-close-foreign':
        send({'method':'session/event','params':{'sessionId':'s-child','turnId':'t-child',
              'seq':3,'type':'tool.updated','payload':{'kind':'scheduled','toolCallId':'c-foreign',
              'toolName':'Glob','source':'sub-agent'}}})
    if method == 'session/close' and case in ('post-close-tool', 'write-post-close'):
        payload = {'kind':'scheduled','toolCallId':'c-late','toolName':'Bash'} if case == 'write-post-close' \
                  else {'kind':'scheduled','toolName':'mcp'}
        event('tool.updated',3,payload)
    if method == 'session/send':
        prompt_count += 1
        if case.startswith('usage-') or case in ('quota-truncated', 'correct-quota-before') or case.startswith('snapshot-'):
            if case != 'correct-quota-before' or prompt_count == 1:
                record = {'info':{'sessionId':f's-{session}', 'messageId':f'a-{prompt_count}',
                    'parentMessageId':f'u-{prompt_count}', 'role':'assistant',
                    'tokens':{'input':12, 'output':3, 'reasoning':1, 'cache':{'read':2,'write':1}}},
                    'parts':[]}
                messages.append(record)
        ident = p['inputId']
        if case == 'native-stream':
            send({'method':'computer-use/operation-event','params':{'sessionId':f's-{session}',
                  'turnId':f't-{prompt_count}','kind':'turn-started','sequenceNumber':2}})
            send({'method':'v4/telemetry/event','params':{'sessionId':f's-{session}',
                  'turnId':f't-{prompt_count}','kind':'turn.started','eventSeq':1}})
        event('turn.started',1,{'inputId':ident})
        if case == 'unmounted-stream':
            event('model.streaming', 2, {'kind': 'tool_input_start', 'toolCallId': 'page',
                  'toolName': snapshot_name})
            continue
        if case.startswith('snapshot-'):
            send({'id':f'reply-language-{prompt_count}','method':'session/readReplyLanguage',
                  'params':{'sessionId':f's-{session}'}})
            lang_reply = json.loads(sys.stdin.readline())
            assert lang_reply['error']['code'] == -32601
            seq = 1
            calls = [('page', 'query_task', {'limit': 5}), ('error', 'query_task', {'offset': 999})]
            if not snapshot_fault:
                decision = {"buddyId": None, "domainNodeId": None, "taskType": "change",
                            "note": "fixture decision",
                            "evidence": [{"kind": "modelProfile", "ref": "fixture profile"}]}
                args = decision
                if case == 'snapshot-route':
                    args['buddyId'] = 'legal'
                calls.extend([('rejected', 'submit_decision', {'evidence': [{'kind': 'tool'}]}),
                              ('submitted', 'submit_decision', args)])
            for call_id, bare_name, args in calls:
                name = 'rogue_tool' if snapshot_fault == 'rogue' else 'mcp__hey_my_buddy_snapshot__' + bare_name
                tool = {'toolCallId': call_id, 'toolName': name}
                start = {'kind': 'tool_input_start', **tool}
                if snapshot_fault == 'child':
                    start['parentToolCallId'] = 'parent'
                event('model.streaming', seq + 1, start)
                event('model.streaming', seq + 2, {'kind': 'tool_input_delta', 'toolCallId': call_id,
                      'delta': json.dumps(args)})
                event('model.streaming', seq + 3, {'kind': 'tool_input_end', 'toolCallId': call_id})
                event('model.streaming', seq + 4, {'kind': 'tool_call', **tool, 'input': args, 'done': False})
                root = {'sessionId': f's-{session}', 'turnId': f't-{prompt_count}'}
                send({'method': 'v4/telemetry/model-request-metrics', 'params': {**root, 'kind': 'model.request.metrics'}})
                send({'method': 'v4/conversation/contextCompositionChanged', 'params': {**root}})
                event('session.updated', seq + 5, {'stopReason': 'tool-calls', 'toolCallCount': 1})
                for index, phase in enumerate(('scheduled', 'started')):
                    send({'method': 'computer-use/operation-event', 'params': {
                        **root, **tool, 'kind': 'tool-' + phase, 'sequenceNumber': seq + index}})
                for index, phase in enumerate(('scheduled', 'started', 'progress')):
                    send({'method': 'v4/telemetry/event', 'params': {
                        **root, **tool, 'kind': 'tool.lifecycle', 'phase': phase, 'eventSeq': seq + index}})
                event('tool.updated', seq + 6, {'kind': 'scheduled', **tool, 'inputOmitted': True})
                if snapshot_fault == 'permission':
                    send({'method': 'v4/telemetry/event', 'params': {
                        **root, **tool, 'kind': 'permission.lifecycle', 'phase': 'requested',
                        'eventSeq': seq + 3}})
                reply = service.mcp_call(bare_name, args)
                send({'method': 'v4/telemetry/event', 'params': {
                    **root, **tool, 'kind': 'tool.lifecycle', 'phase': 'completed', 'eventSeq': seq + 4}})
                prefix = 'MCP tool returned an error:' + chr(10) if reply['isError'] else ''
                event('tool.updated', seq + 7, {'kind': 'result', 'toolCallId': call_id,
                      'result': {'success': True, 'content': prefix + reply['content'][0]['text']}})
                event('streamRecovery.updated', seq + 8, {
                    'kind': 'tool_result', **tool, 'committedToolCallIds': [call_id]})
                seq += 8
            send({'method': 'v4/telemetry/event', 'params': {
                **root, 'kind': 'turn.terminal', 'eventSeq': seq,
                'toolCallCount': 3 if snapshot_fault == 'count' else len(calls)}})
            event('turn.completed', seq + 1, {'resultType': 'success', 'inputId': ident, 'toolCalls': len(calls)})
            send({'method':'state.updated','params':{'sessionId':f's-{session}','reason':'prompt_completed'}})
            continue
        if case in ('usage-quota', 'usage-projection-quota', 'usage-correct-quota'):
            send({'method':'v4/telemetry/event','params':{'version':1,'eventId':f'usage-{prompt_count}',
                  'eventSeq':3,'sessionId':f's-{session}','turnId':f't-{prompt_count}',
                  'kind':'usage.delta','inputTokens':12,'outputTokens':3,'totalTokens':15,
                  'reasoningTokens':1,'cacheReadTokens':2,'cacheWriteTokens':1}})
        if case == 'native-stream':
            send({'method':'process/mcpTelemetry','params':{'status':'connected'}})
            send({'method':'process/mcpResourceSamples','params':{'samples':[]}})
            event('part.started',2,{'part':{'type':'text','text':''}})
            event('part.delta',3,{'delta':{'type':'text','text':'{'}})
            event('message.upserted',4,{'message':{'parts':[{'type':'text','text':'{"choice":"a"}'}]}})
            event('model.streaming',5,{'streaming':False})
        if case == 'reverse-request':
            send({'id':'srv-1','method':'interaction/requestPermission',
                  'params':{'sessionId':f's-{session}','kind':'shell'}})
            reply = json.loads(sys.stdin.readline())
            Path('refusal-reply.json').write_text(json.dumps(
                {'id': reply.get('id'), 'refused': 'error' in reply}), encoding='utf-8', newline='\\n')
            sys.exit(0)
        elif case == 'reverse-oauth':
            send({'id':'srv-2','method':'interaction/requestProviderRuntimeHeaders',
                  'params':{'sessionId':f's-{session}','providerId':'fixture-account'}})
            time.sleep(30)
        if case in ('usage-quota', 'usage-projection-quota', 'quota-before',
                    'quota-truncated', 'quota-read-error') or case in ('usage-correct-quota', 'correct-quota-before') and prompt_count == 2:
            if case == 'usage-projection-quota':
                send({'method':'computer-use/operation-event','params':{'sessionId':f's-{session}',
                      'turnId':f't-{prompt_count}','kind':'turn-failed','sequenceNumber':2}})
            event('turn.failed',2,{'inputId':ident, 'turnPhase':'execute', 'error':{
                'type':'AiSdkModelAdapterError','code':'model_rate_limited','retryable':False,
                'message':'private-test-secret', 'attribution':{'source':'provider', 'reason':'rate_limited', 'errorPhase':'stream',
                'exceptionKind':'provider_business', 'providerId':provider, 'modelId':'fixture-model', 'transport':'sse',
                'statusCode':429,'providerErrorCode':'1310','retryable':False}}})
        elif case == 'tool':
            event('tool.updated',2,{'kind':'scheduled','toolName':'shell'})
        elif case == 'tool-foreign':
            send({'method':'session/event','params':{'sessionId':'s-child','turnId':'t-child',
                  'seq':2,'type':'tool.updated','payload':{'kind':'scheduled','toolCallId':'c-f',
                  'toolName':'Glob','source':'sub-agent'}}})
        elif case == 'unknown':
            event('future.unknown',2,{})
            event('turn.completed',3,{'inputId':ident,'resultType':'success','response':'{"choice":"a"}'})
            send({'method':'state.updated','params':{'sessionId':f's-{session}','reason':'prompt_completed'}})
        elif case == 'timeout':
            Path(__file__).with_name('prompt-ready').write_text(ident, encoding='utf-8', newline='\\n')
            time.sleep(5)
        elif case == 'truncated':
            sys.exit(0)
        else:
            answer = ('bad JSON' if case in ('correct', 'correct-close-fail', 'usage-correct', 'usage-correct-quota',
                                            'usage-correct-lost-cursor', 'correct-quota-before',
                                            'preference-correct') and prompt_count == 1 else
                      '{"choice":"b"}' if case == 'enum' else '{"choice":"a"}')
            if case == 'native-stream':
                send({'method':'computer-use/operation-event','params':{'sessionId':f's-{session}',
                      'turnId':f't-{prompt_count}','kind':'turn-completed','sequenceNumber':12}})
                send({'method':'v4/telemetry/event','params':{'sessionId':f's-{session}',
                      'turnId':f't-{prompt_count}','kind':'turn.terminal','eventSeq':9,'toolCallCount':0}})
            event('turn.completed',6 if case == 'native-stream' else 2,{'inputId':ident,'resultType':'success','response':answer})
            send({'method':'state.updated','params':{'sessionId':f's-{session}','reason':'prompt_completed'}})
'''


def frame(payload, *, session="s-1", turn="t-1", seq=2, kind="tool.updated"):
    return {"method": "session/event", "params": {"sessionId": session, "turnId": turn,
            "seq": seq, "type": kind, "payload": payload}}


class ProjectionTests(unittest.TestCase):
    """The fixed projection of real tool.updated frames into shared facts."""

    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.state_dir = Path(private.name) / "state"

    def facts(self) -> ZcodeToolFacts:
        facts = ZcodeToolFacts(dict(BINDING), state_dir=self.state_dir)
        facts.add_root("s-1", "t-1")
        return facts

    def test_native_result_and_error_kinds_set_outcome(self):
        cases = (("result", {"result": {"success": True}}, "success"),
                 ("result", {"result": {"success": False}}, "failure"),
                 ("result", {"result": {"content": "ok"}}, "unknown"),
                 ("error", {"error": {"message": "failed"}}, "failure"))
        for kind, extra, expected in cases:
            with self.subTest(kind=kind, extra=extra):
                facts = self.facts()
                facts.observe(frame({"kind": "scheduled", "toolCallId": "c-1", "toolName": "Read"}))
                facts.observe(frame({"kind": kind, "toolCallId": "c-1", **extra}, seq=3))
                call = list(tool_evidence.read_tool_calls(facts.finish(True), state_dir=self.state_dir))[0]
                self.assertEqual(call["outcome"], expected)

    def test_verified_permission_denial_is_a_failed_end(self):
        facts = self.facts()
        facts.observe(frame({"kind": "scheduled", "toolCallId": "c-1", "toolName": "Read"}))
        facts.observe_denial({**ROOT, "event": "tool.permission.denied", "status": "failed",
                              "toolCallId": "c-1", "context": {"decision": "deny", "toolName": "Read"}})
        package = facts.finish(True)
        call = list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir))[0]
        self.assertEqual((call["outcome"], call["phases"]), ("failure", ["end", "start"]))

    def test_verified_delivery_exclusion_joins_the_root_and_preserves_unsettled_counts(self):
        facts = self.facts()
        for session, turn, name in (("s-1", "t-1", "mcp__session__finish"),
                                    ("s-foreign", "t-foreign", "Bash")):
            facts.observe(frame({'kind': 'scheduled', 'toolCallId': 'shared', 'toolName': name},
                                session=session, turn=turn))
            facts.observe(frame({'kind': 'result', 'toolCallId': 'shared',
                                 'result': {'success': True}}, session=session, turn=turn))
        facts.observe(frame({'kind': 'scheduled', 'toolCallId': 'open', 'toolName': 'Bash'}))
        package = facts.finish(True, exclude_calls={(canonical_json(ROOT), "shared")})
        self.assertEqual((package["toolCalls"], package["unsettledToolCalls"]), (2, 1))
        self.assertEqual([(call["nativeIdentity"]["sessionId"], call["callId"])
                          for call in tool_evidence.read_tool_calls(package, state_dir=self.state_dir)],
                         [("s-foreign", "shared"), ("s-1", "open")])

    def test_native_started_and_progress_belong_to_the_existing_call(self):
        facts = self.facts()
        for seq, payload in enumerate((
                {'kind': 'scheduled', 'toolCallId': 'read', 'toolName': 'Read'},
                {'kind': 'started', 'toolCallId': 'read'},
                {'kind': 'progress', 'toolCallId': 'read'},
                {'kind': 'result', 'toolCallId': 'read'}), 2):
            facts.observe(frame(payload, seq=seq))
        package = facts.finish(True)
        self.assertEqual(package['toolCalls'], 1)
        self.assertEqual(list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir))[0]['phases'], ['end', 'start'])
        self.assertIsNone(tool_evidence.judge_tool_evidence(package, 'read', state_dir=self.state_dir))

    def test_streamed_fragments_use_the_full_native_call_identity(self):
        name = "mcp__hey_my_buddy_snapshot__query_task"
        facts = ZcodeToolFacts(dict(BINDING), state_dir=self.state_dir, session_tools=(name,))
        facts.add_root("s-1", "t-1")
        facts.add_root("s-1", "t-2")
        start = frame({"kind": "tool_input_start", "toolCallId": "call", "toolName": name},
                      kind="model.streaming")
        facts.observe(start)
        for read in (False, True):
            with self.subTest(read=read):
                self.assertTrue(facts.explains_tool_frame(start, read=read))
                for turn, call_id in (("t-1", "call"), ("t-2", "call"), ("t-1", "other")):
                    delta = frame({"kind": "tool_input_delta", "toolCallId": call_id},
                                  kind="model.streaming", turn=turn)
                    self.assertIs(facts.explains_tool_frame(delta, read=read),
                                  (turn, call_id) == ("t-1", "call"))
            for kind in ("tool_input_delta", "tool_input_end"):
                with self.subTest(read=read, kind=kind, tool_name=None):
                    fragment = frame({"kind": kind, "toolCallId": "call", "toolName": None},
                                     kind="model.streaming")
                    self.assertTrue(facts.explains_tool_frame(fragment, read=read))

    def test_only_mounted_call_arguments_are_opaque_to_tool_marker_detection(self):
        from copy import deepcopy
        from hey_my_buddy.buddy.harnesses.zcode.native_run import _Classifier, _RunFacts

        name = "mcp__hey_my_buddy_snapshot__query_task"
        facts = ZcodeToolFacts(dict(BINDING), state_dir=self.state_dir, session_tools=(name,))
        facts.add_root("s-1", "t-1")
        for event_type, phase in (("model.streaming", "tool_call"), ("tool.updated", "scheduled")):
            for slot in ("input", "arguments"):
                call = {"kind": phase, "toolCallId": "call", "toolName": name,
                        slot: {"evidence": [{"kind": "tool", "toolCallId": "model-data"}]}}
                message = frame(call, kind=event_type)
                facts.observe(message)
                for where, extra in ((None, {}), ("outer", {"toolCallId": "hidden"}),
                                     ("params", {"extra": {"type": "tool.unrecognized"}}),
                                     ("payload", {"extra": {"childToolCallId": "child"}}),
                                     ("payload", {"toolCallIds": ["unknown"]})):
                    with self.subTest(event_type=event_type, slot=slot, where=where, extra=extra):
                        candidate = deepcopy(message)
                        envelope = {"outer": candidate, "params": candidate["params"],
                                    "payload": candidate["params"]["payload"]}
                        if where is not None:
                            envelope[where].update(extra)
                        run_facts = _RunFacts()
                        classifier = _Classifier(run_facts)
                        if not facts.explains_tool_frame(candidate, read=False):
                            classifier.observe(candidate)
                        self.assertEqual(run_facts.markers, int(where is not None))

    def test_metadata_start_counts_for_the_observer_but_still_requires_a_canonical_start(self):
        name = "mcp__hey_my_buddy_snapshot__query_task"
        facts = ZcodeToolFacts(dict(BINDING), state_dir=self.state_dir, session_tools=(name,))
        facts.add_root("s-1", "t-1")
        scheduled = {"method": "computer-use/operation-event", "params": {
            **ROOT, "kind": "tool-scheduled", "toolCallId": "call", "toolName": name}}
        facts.observe(scheduled)
        self.assertTrue(facts.explains_tool_frame(scheduled, read=False))
        self.assertEqual((facts.tool_calls, facts.session_tool_calls), (1, 1))
        started = {"method": "computer-use/operation-event", "params": {
            "sessionId": "s-1", "kind": "tool-started", "toolCallId": "call"}}
        facts.observe(started)
        self.assertTrue(facts.explains_tool_frame(started, read=False))
        self.assertFalse(facts.explains_tool_frame(
            {**started, "params": {**started["params"], "toolName": "Read"}}, read=False))
        facts.observe(frame({"kind": "result", "toolCallId": "call", "result": {"success": True}}))
        package = facts.finish(True)
        self.assertEqual(package["unsettledToolCalls"], 0)
        self.assertFalse(package["streamComplete"])

    def test_terminal_counts_are_bounded_by_explained_calls_in_each_root(self):
        name = "mcp__hey_my_buddy_snapshot__query_task"
        facts = ZcodeToolFacts(dict(BINDING), state_dir=self.state_dir, session_tools=(name,))
        facts.add_root("s-1", "t-1")
        facts.add_root("s-1", "t-2")
        for turn, tool_name in (("t-1", name), ("t-1", "Read"), ("t-2", name)):
            facts.observe(frame({"kind": "scheduled", "toolCallId": tool_name, "toolName": tool_name}, turn=turn))
        for read, count, expected in ((False, 1, True), (False, 2, False), (True, 2, True),
                                      (True, 3, False), (True, True, False), (True, -1, False)):
            with self.subTest(read=read, count=count):
                for terminal in (
                    {"method": "v4/telemetry/event",
                     "params": {**ROOT, "kind": "turn.terminal", "toolCallCount": count}},
                    frame({"toolCalls": count}, kind="turn.completed"),
                ):
                    self.assertIs(facts.explains_tool_frame(terminal, read=read), expected)

    def test_subagent_source_and_post_close_streaming_fragments_are_not_explained(self):
        from hey_my_buddy.buddy.harnesses.zcode.native_run import _carries_tool_marker
        name = "mcp__hey_my_buddy_snapshot__query_task"
        facts = ZcodeToolFacts(dict(BINDING), state_dir=self.state_dir, session_tools=(name,))
        facts.add_root("s-1", "t-1")
        relayed = frame({"kind": "tool_input_start", "toolCallId": "sub", "toolName": name, "source": "subagent"},
                        kind="model.streaming")
        facts.observe(relayed)
        self.assertFalse(facts.explains_tool_frame(relayed, read=False))
        self.assertFalse(facts.explains_tool_frame(relayed, read=True))
        start = frame({"kind": "tool_input_start", "toolCallId": "root", "toolName": name}, kind="model.streaming")
        facts.observe(start)
        self.assertTrue(facts.explains_tool_frame(start, read=False))
        facts.observe(frame({"resultType": "success"}, kind="turn.completed"))
        late = frame({"kind": "tool_input_delta", "toolCallId": "root"}, kind="model.streaming")
        self.assertFalse(facts.explains_tool_frame(late, read=False))
        self.assertFalse(facts.explains_tool_frame(late, read=True))
        self.assertFalse(_carries_tool_marker({"toolCallCount": 0}))
        self.assertFalse(_carries_tool_marker({"toolCalls": None}))
        for bad in (-1, True, False, "1"):
            with self.subTest(bad=bad):
                self.assertTrue(_carries_tool_marker({"toolCallCount": bad}))
                self.assertTrue(_carries_tool_marker({"toolCalls": bad}))

    def test_session_updated_and_stream_recovery_frames_require_known_allowed_calls(self):
        name = "mcp__hey_my_buddy_snapshot__query_task"
        facts = ZcodeToolFacts(dict(BINDING), state_dir=self.state_dir, session_tools=(name,))
        facts.add_root("s-1", "t-1")
        facts.observe(frame({"kind": "tool_input_start", "toolCallId": "q1", "toolName": name},
                            kind="model.streaming"))
        # session.updated before tool.updated scheduled is bounded by streamed allowed calls.
        self.assertTrue(facts.explains_tool_frame(
            frame({"stopReason": "tool-calls", "toolCallCount": 1}, kind="session.updated"), read=False))
        self.assertFalse(facts.explains_tool_frame(
            frame({"stopReason": "tool-calls", "toolCallCount": 2}, kind="session.updated"), read=False))
        self.assertFalse(facts.explains_tool_frame(
            frame({"toolCallCount": 1, "toolCallId": "smuggled"}, kind="session.updated"), read=False))
        # streamRecovery.updated requires a scheduled allowed call and matching committed ids.
        self.assertFalse(facts.explains_tool_frame(
            frame({"kind": "tool_result", "toolCallId": "q1", "toolName": name},
                  kind="streamRecovery.updated"), read=False))
        facts.observe(frame({"kind": "scheduled", "toolCallId": "q1", "toolName": name}))
        facts.observe(frame({"kind": "scheduled", "toolCallId": "edit1", "toolName": "Edit"}))
        for recovery_kind in ("tool_result", "tool_error"):
            self.assertTrue(facts.explains_tool_frame(
                frame({"kind": recovery_kind, "toolCallId": "q1", "toolName": name,
                       "committedToolCallIds": ["q1"]}, kind="streamRecovery.updated"), read=False))
            self.assertTrue(facts.explains_tool_frame(
                frame({"kind": recovery_kind, "toolCallId": "q1", "toolName": name,
                       "committedToolCallIds": ["q1"]}, kind="streamRecovery.updated"), read=True))
        for bad_payload, read in (
            ({"kind": "tool_result", "toolCallId": "q1", "toolName": "Read"}, False),
            ({"kind": "tool_result", "toolCallId": "q1", "toolName": name, "committedToolCallIds": ["unknown"]}, False),
            ({"kind": "tool_result", "toolCallId": "edit1", "toolName": "Edit"}, True),
            ({"kind": "tool_result", "toolCallId": "q1", "toolName": name, "extra": {"role": "tool"}}, False),
            ({"kind": "other", "toolCallId": "q1", "toolName": name}, False),
        ):
            with self.subTest(bad_payload=bad_payload, read=read):
                self.assertFalse(facts.explains_tool_frame(
                    frame(bad_payload, kind="streamRecovery.updated"), read=read))
        facts.observe(frame({"resultType": "success"}, kind="turn.completed"))
        self.assertFalse(facts.explains_tool_frame(
            frame({"toolCallCount": 1}, kind="session.updated"), read=False))
        self.assertFalse(facts.explains_tool_frame(
            frame({"kind": "tool_result", "toolCallId": "q1", "toolName": name},
                  kind="streamRecovery.updated"), read=False))

    def test_unbound_conflicting_and_late_intermediate_frames_stay_incomplete(self):
        for payload in ({'kind': 'started', 'toolCallId': 'foreign'},
                        {'kind': 'progress', 'toolCallId': 'read', 'toolName': 'Bash'}):
            facts = self.facts()
            facts.observe(frame({'kind': 'scheduled', 'toolCallId': 'read', 'toolName': 'Read'}))
            facts.observe(frame(payload, seq=3))
            self.assertIsNotNone(tool_evidence.judge_tool_evidence(facts.finish(True), 'read', state_dir=self.state_dir))
        facts = self.facts()
        facts.observe(frame({'kind': 'scheduled', 'toolCallId': 'read', 'toolName': 'Read'}))
        facts.observe(frame({'kind': 'result', 'toolCallId': 'read'}, seq=3))
        facts.observe(frame({'kind': 'progress', 'toolCallId': 'read'}, seq=4))
        self.assertIsNotNone(tool_evidence.judge_tool_evidence(facts.finish(True), 'read', state_dir=self.state_dir))
        facts = self.facts()
        facts.observe(frame({'kind': 'scheduled', 'toolCallId': 'read', 'toolName': 'Read'}))
        facts.observe({'method': 'session/event', 'params': {**ROOT, 'type': 'turn.completed'}})
        facts.observe(frame({'kind': 'progress', 'toolCallId': 'read'}, seq=4))
        self.assertIsNotNone(tool_evidence.judge_tool_evidence(facts.finish(True), 'read', state_dir=self.state_dir))

    def test_settled_pair_keeps_the_scheduled_category_and_fixed_fields_only(self):
        facts = self.facts()
        facts.observe(frame({"kind": "scheduled", "toolCallId": "c-1", "toolName": "Read",
                             "title": "Reading main.py", "input": {"path": "/etc/passwd"}}))
        facts.observe(frame({"kind": "result", "toolCallId": "c-1",
                             "result": {"content": "whole file body"}}, seq=3))
        package = facts.finish(True)
        self.assertEqual(list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir)), [
            {"nativeIdentity": dict(ROOT), "callId": "c-1", "categories": ["read"],
             "phases": ["end", "start"], "facts": [{"toolName": "Read", "category": "read"}],
             "consistent": True, "endBeforeStart": False, "outcome": "unknown",
             "incomplete": False, "malformed": False, "belongsToRoot": True,
             "sessionServiceVerified": False}])
        self.assertEqual((package["toolCalls"], package["unsettledToolCalls"]), (1, 0))
        self.assertEqual(package["binding"], BINDING)
        self.assertEqual(package["nativeIdentity"], [ROOT])
        self.assertTrue(package["streamComplete"])
        self.assertEqual(set(package), tool_evidence.SESSION_PACKAGE_FIELDS)
        # The blackboard consumes the projection: the recorded read call is a
        # legal review fact, and fast mode's zero-call rule rejects it.
        self.assertIsNone(tool_evidence.judge_tool_evidence(package, "read", state_dir=self.state_dir))
        self.assertEqual(tool_evidence.judge_tool_evidence(package, "none", state_dir=self.state_dir),
                         tool_evidence.TOOLS_FORBIDDEN)

    def test_error_kind_ends_the_call_from_the_scheduled_record(self):
        facts = self.facts()
        facts.observe(frame({"kind": "scheduled", "toolCallId": "c-1", "toolName": "Grep"}))
        facts.observe(frame({"kind": "error", "toolCallId": "c-1",
                             "error": {"message": "the pattern failed"}}, seq=3))
        package = facts.finish(True)
        call = list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir))[0]
        self.assertEqual(call["phases"], ["end", "start"])
        self.assertEqual(call["categories"], ["search"])
        self.assertEqual((package["toolCalls"], package["unsettledToolCalls"]), (1, 0))

    def test_each_known_tool_maps_and_unknown_names_stay_other(self):
        for name, category in (("Read", "read"), ("Glob", "search"), ("Grep", "search"),
                               ("Bash", "execute"), ("Write", "edit"), ("Edit", "edit"),
                               ("WebFetch", "fetch"), ("mcp__server__tool", "other"),
                               ("dispatch_agent", "other")):
            with self.subTest(name=name):
                facts = self.facts()
                facts.observe(frame({"kind": "scheduled", "toolCallId": "c-1", "toolName": name}))
                call = list(tool_evidence.read_tool_calls(facts.finish(True), state_dir=self.state_dir))[0]
                self.assertEqual(call["categories"], [category])
                self.assertEqual(call["callId"], "c-1")

    def test_result_before_its_scheduled_stays_an_unnamed_end_fact(self):
        facts = self.facts()
        facts.observe(frame({"kind": "result", "toolCallId": "c-1"}, seq=2))
        package = facts.finish(True)
        self.assertEqual(list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir)), [
            {"nativeIdentity": dict(ROOT), "callId": "c-1", "categories": ["other"],
             "phases": ["end"], "facts": [{"toolName": None, "category": "other"}],
             "consistent": True, "endBeforeStart": True, "outcome": "unknown",
             "incomplete": True, "malformed": True, "belongsToRoot": True,
             "sessionServiceVerified": False}])
        self.assertEqual((package["toolCalls"], package["unsettledToolCalls"]), (0, 0))
        self.assertFalse(package["streamComplete"])
        self.assertEqual(tool_evidence.judge_tool_evidence(package, "read", state_dir=self.state_dir),
                         tool_evidence.TOOL_EVIDENCE_UNVERIFIED)

    def test_missing_call_id_is_retained_and_never_invented(self):
        facts = self.facts()
        facts.observe(frame({"kind": "scheduled", "toolName": "Bash"}))
        package = facts.finish(True)
        self.assertEqual(list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir)), [
            {"nativeIdentity": dict(ROOT), "callId": None, "categories": ["execute"],
             "phases": ["start"], "facts": [{"toolName": "Bash", "category": "execute"}],
             "consistent": True, "endBeforeStart": False, "outcome": "unknown",
             "incomplete": True, "malformed": True, "belongsToRoot": True,
             "sessionServiceVerified": False}])
        self.assertEqual(package["toolCalls"], 0)
        self.assertEqual(tool_evidence.judge_tool_evidence(package, "read", state_dir=self.state_dir),
                         tool_evidence.TOOL_EVIDENCE_UNVERIFIED)

    def test_missing_turn_or_session_identity_stays_incomplete(self):
        for params in ({"turnId": ""}, {"sessionId": None}, {"turnId": 5}):
            with self.subTest(params=params):
                facts = self.facts()
                message = frame({"kind": "scheduled", "toolCallId": "c-1", "toolName": "Read"})
                message["params"].update(params)
                facts.observe(message)
                package = facts.finish(True)
                surviving = {"sessionId": "s-1", "turnId": "t-1"}
                for key, value in params.items():
                    if not (isinstance(value, str) and value):
                        surviving.pop(key, None)
                call = list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir))[0]
                self.assertEqual(call["nativeIdentity"], surviving)
                self.assertEqual(call["callId"], "c-1")
                self.assertTrue(call["incomplete"])
                self.assertFalse(package["streamComplete"])

    def test_unknown_payload_kind_is_an_incomplete_fact_without_a_phase(self):
        facts = self.facts()
        facts.observe(frame({"kind": "updated", "toolCallId": "c-1", "toolName": "Read"}))
        call = list(tool_evidence.read_tool_calls(facts.finish(True), state_dir=self.state_dir))[0]
        self.assertEqual((call["phases"], call["categories"], call["incomplete"]), ([], ["other"], True))

    def test_a_title_never_becomes_the_tool_name(self):
        facts = self.facts()
        facts.observe(frame({"kind": "scheduled", "toolCallId": "c-1", "title": "Read /etc/passwd"}))
        call = list(tool_evidence.read_tool_calls(facts.finish(True), state_dir=self.state_dir))[0]
        self.assertEqual(call["categories"], ["other"])
        self.assertTrue(call["incomplete"])

    def test_identical_projections_collapse_and_conflicting_names_are_kept(self):
        facts = self.facts()
        facts.observe(frame({"kind": "scheduled", "toolCallId": "c-1", "toolName": "Read"}))
        facts.observe(frame({"kind": "scheduled", "toolCallId": "c-1", "toolName": "Read"}, seq=3))
        package = facts.finish(True)
        self.assertEqual(len(list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir))), 1)
        self.assertEqual(package["toolCalls"], 1)
        facts = self.facts()
        facts.observe(frame({"kind": "scheduled", "toolCallId": "c-1", "toolName": "Read"}))
        facts.observe(frame({"kind": "scheduled", "toolCallId": "c-1", "toolName": "Write"}, seq=3))
        package = facts.finish(True)
        calls = list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["categories"], ["edit", "read"])
        self.assertFalse(calls[0]["consistent"])
        self.assertEqual(package["toolCalls"], 1)
        self.assertEqual(tool_evidence.judge_tool_evidence(package, "read", state_dir=self.state_dir),
                         tool_evidence.TOOL_EVIDENCE_UNVERIFIED)

    def test_foreign_child_and_old_turn_frames_are_kept_but_never_trusted(self):
        for session, turn in (("s-child", "t-child"), ("s-1", "t-old"), ("s-other", "t-1")):
            with self.subTest(session=session, turn=turn):
                facts = self.facts()
                facts.observe(frame({"kind": "scheduled", "toolCallId": "c-9", "toolName": "Read",
                                     "source": "sub-agent", "parentToolCallId": "c-root",
                                     "childSessionId": "s-deep"}, session=session, turn=turn))
                package = facts.finish(True)
                calls = list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir))
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["nativeIdentity"], {"sessionId": session, "turnId": turn})
                self.assertEqual(calls[0]["callId"], "c-9")
                self.assertEqual(calls[0]["categories"], ["read"])
                self.assertFalse(calls[0]["belongsToRoot"])
                self.assertEqual(package["toolCalls"], 1)
                self.assertEqual(tool_evidence.judge_tool_evidence(package, "read", state_dir=self.state_dir),
                                 tool_evidence.TOOL_EVIDENCE_UNVERIFIED)

    def test_late_frames_after_the_close_leave_the_stream_incomplete(self):
        facts = self.facts()
        facts.observe(frame({"kind": "scheduled", "toolCallId": "c-1", "toolName": "Read"}))
        facts.observe(frame({"kind": "result", "toolCallId": "c-1"}, seq=3))
        self.assertTrue(facts.finish(True)["streamComplete"])
        facts.observe(frame({"kind": "scheduled", "toolCallId": "c-2", "toolName": "Read"}, seq=4))
        package = facts.finish(True)
        self.assertEqual(package["toolCalls"], 2)
        self.assertFalse(package["streamComplete"])

    def test_root_identities_come_only_from_controller_receipts(self):
        facts = ZcodeToolFacts(dict(BINDING), state_dir=self.state_dir)
        facts.observe(frame({"kind": "scheduled", "toolCallId": "c-1", "toolName": "Read"}))
        package = facts.finish(True)
        self.assertEqual(package["nativeIdentity"], [])
        self.assertEqual(tool_evidence.judge_tool_evidence(package, "read", state_dir=self.state_dir),
                         tool_evidence.TOOL_EVIDENCE_UNVERIFIED)
        facts.add_root("s-1", "t-1")
        facts.add_root("s-1", "t-1")
        facts.add_root("s-2", "t-2")
        self.assertEqual(facts.finish(True)["nativeIdentity"], [ROOT, {"sessionId": "s-2", "turnId": "t-2"}])

    def test_non_tool_frames_project_nothing(self):
        facts = self.facts()
        for message in ({"method": "state.updated", "params": {"sessionId": "s-1", "reason": "prompt_completed"}},
                        {"method": "session/event", "params": {"sessionId": "s-1", "turnId": "t-1", "seq": 1,
                         "type": "turn.started", "payload": {"inputId": "input"}}},
                        {"method": "session/event", "params": {"sessionId": "s-1", "turnId": "t-1", "seq": 2,
                         "type": "message.upserted", "payload": {"message": {"parts": []}}}}):
            facts.observe(message)
        package = facts.finish(True)
        self.assertEqual(list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir)), [])
        self.assertTrue(package["streamComplete"])

    def test_correction_sessions_accumulate_in_one_collector(self):
        facts = ZcodeToolFacts(dict(BINDING), state_dir=self.state_dir)
        facts.add_root("s-1", "t-1")
        facts.observe(frame({"kind": "scheduled", "toolCallId": "c-1", "toolName": "Read"}))
        facts.observe(frame({"kind": "result", "toolCallId": "c-1"}, seq=3))
        facts.close_pending = True
        facts.close_pending = False
        facts.add_root("s-2", "t-2")
        facts.observe(frame({"kind": "scheduled", "toolCallId": "c-2", "toolName": "Glob"},
                            session="s-2", turn="t-2", seq=1))
        facts.observe(frame({"kind": "result", "toolCallId": "c-2"}, session="s-2", turn="t-2", seq=2))
        package = facts.finish(True)
        self.assertEqual(package["nativeIdentity"], [ROOT, {"sessionId": "s-2", "turnId": "t-2"}])
        self.assertEqual(package["toolCalls"], 2)
        self.assertEqual(len(list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir))), 2)
        self.assertTrue(package["streamComplete"])

    def test_batch_acknowledges_more_than_128_identified_calls(self):
        facts = self.facts()
        ids = [f"c-{index}" for index in range(131)]
        for index, call_id in enumerate(ids):
            facts.observe(frame({"kind": "scheduled", "toolCallId": call_id,
                                 "toolName": "Read"}, seq=index * 2 + 2))
            facts.observe(frame({"kind": "result", "toolCallId": call_id,
                                 "result": {"success": True}}, seq=index * 2 + 3))
        facts.observe(frame({"kind": "batch", "toolCallIds": ids,
                             "successCount": len(ids), "errorCount": 0}, seq=300))
        package = facts.finish(True)
        calls = list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir))
        self.assertEqual((package["toolCalls"], package["unsettledToolCalls"]), (131, 0))
        self.assertEqual(len(calls), 131)
        self.assertTrue(package["streamComplete"])
        self.assertTrue(all(call["categories"] == ["read"] and call["phases"] == ["end", "start"]
                            and call["consistent"] and not call["incomplete"] for call in calls))
        self.assertIsNone(tool_evidence.judge_tool_evidence(package, "read", state_dir=self.state_dir))


class ProjectionOrderingTests(unittest.TestCase):
    """Facts are projected and classified before the role decides and before the
    driver's own protocol checks run — the ordering the unified run preserves."""

    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.state_dir = Path(private.name) / "state"

    def facts(self) -> ZcodeToolFacts:
        facts = ZcodeToolFacts(dict(BINDING), state_dir=self.state_dir)
        facts.add_root("s-1", "t-1")
        return facts

    def chain(self, facts: ZcodeToolFacts):
        from hey_my_buddy.buddy.harnesses.zcode import native_run
        from hey_my_buddy.buddy.roles.run_observers import NoToolObserver
        run_facts = native_run._RunFacts()
        classifier = native_run._Classifier(run_facts)
        classifier.admitted = True
        protocol = native_run.NoToolProtocol("s-1", facts)
        protocol.start_prompt("input")
        correction = NoToolObserver()
        return protocol, classifier, run_facts, correction

    def test_correction_preserves_subscription_sequence_and_requires_settlement(self):
        from hey_my_buddy.buddy.harnesses.zcode.protocol import NativeError

        facts = self.facts()
        protocol, _, _, _ = self.chain(facts)
        protocol.observe(frame({"inputId": "input"}, seq=5, kind="turn.started"), 1)
        protocol.observe(frame({"inputId": "input", "resultType": "success", "response": "old"},
                               seq=6, kind="turn.completed"), 2)
        with self.assertRaisesRegex(NativeError, "requires a settled turn"):
            protocol.start_prompt("next-input")
        protocol.observe({"method": "state.updated",
                          "params": {"sessionId": "s-1", "reason": "prompt_completed"}}, 3)
        protocol.start_prompt("next-input")
        with self.assertRaisesRegex(NativeError, "event order"):
            protocol.observe(frame({"inputId": "next-input"}, turn="t-2", seq=6, kind="turn.started"), 4)
        self.assertIsNone(protocol.raw_answer)
        self.assertFalse(protocol.completed)
        self.assertFalse(protocol.settled)
        protocol.observe(frame({"inputId": "next-input"}, turn="t-2", seq=7, kind="turn.started"), 5)
        self.assertEqual(protocol.events, 3)
        self.assertEqual(facts.roots, [ROOT, {"sessionId": "s-1", "turnId": "t-2"}])

    def test_rejected_tool_frames_are_projected_before_the_no_tool_refusal(self):
        for payload, session in (({"kind": "scheduled", "toolCallId": "c-1", "toolName": "shell"}, "s-1"),
                                 ({"kind": "scheduled", "source": "child", "toolCallId": "c-2",
                                   "toolName": "Glob"}, "s-child")):
            with self.subTest(session=session):
                facts = self.facts()
                protocol, classifier, run_facts, correction = self.chain(facts)
                protocol.observe(frame({"inputId": "input"}, session="s-1", turn="t-1", seq=1, kind="turn.started"), 1)
                self.assertEqual(facts.roots, [{"sessionId": "s-1", "turnId": "t-1"}])
                tool_frame = frame(payload, session=session)
                facts.observe(tool_frame)
                changed = classifier.observe(tool_frame)
                self.assertTrue(changed)
                self.assertEqual(correction.observer(run_facts.mapping(tool_calls=facts.tool_calls,
                                                                       settled=False, raw_answer=None)).action,
                                 "stop")
                self.assertEqual(correction.stop_reason, "no-tool-violation")
                package = facts.finish(False)
                self.assertEqual(len(list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir))), 1)
                self.assertEqual(package["toolCalls"], 1)
                self.assertFalse(package["streamComplete"])

    def test_a_tool_frame_with_a_stale_sequence_is_a_fact_before_the_protocol_check(self):
        facts = self.facts()
        protocol, classifier, run_facts, correction = self.chain(facts)
        protocol.observe(frame({"inputId": "input"}, session="s-1", turn="t-1", seq=5, kind="turn.started"), 1)
        tool_frame = frame({"kind": "scheduled", "toolCallId": "c-1", "toolName": "Read"}, seq=2)
        facts.observe(tool_frame)
        self.assertTrue(classifier.observe(tool_frame))
        self.assertEqual(correction.observer(run_facts.mapping(tool_calls=facts.tool_calls,
                                                               settled=False, raw_answer=None)).action,
                         "stop")
        self.assertEqual(correction.stop_reason, "no-tool-violation")
        self.assertEqual(facts.finish(False)["toolCalls"], 1)

    def test_a_non_tool_frame_with_a_stale_sequence_stays_a_protocol_error(self):
        facts = self.facts()
        protocol, classifier, run_facts, correction = self.chain(facts)
        protocol.observe(frame({"inputId": "input"}, session="s-1", turn="t-1", seq=5, kind="turn.started"), 1)
        stale = {"method": "session/event", "params": {"sessionId": "s-1", "turnId": "t-1",
                 "seq": 2, "type": "message.upserted", "payload": {}}}
        self.assertFalse(classifier.observe(stale))
        with self.assertRaises(NativeError) as caught:
            protocol.observe(stale, 2)
        self.assertEqual(caught.exception.code, "invalid-protocol")
        self.assertEqual(list(tool_evidence.read_tool_calls(facts.finish(False), state_dir=self.state_dir)), [])

    def test_terminal_summary_smuggling_streamed_count_forecast_and_drain_metadata(self):
        from hey_my_buddy.buddy.harnesses.zcode import native_run
        from hey_my_buddy.buddy.harnesses.zcode.tool_evidence import carries_tool_marker

        self.assertFalse(carries_tool_marker({"toolCallIds": [], "committedToolCallIds": []}))
        self.assertTrue(carries_tool_marker({"toolCallIds": ["c-1"]}))
        self.assertTrue(carries_tool_marker({"committedToolCallIds": ["c-1"]}))

        snapshot_tool = "mcp__hmb_snapshot__query_task"
        facts = ZcodeToolFacts(dict(BINDING), state_dir=self.state_dir, session_tools=(snapshot_tool,))
        facts.add_root("s-1", "t-1")
        facts.observe(frame({"kind": "scheduled", "toolCallId": "c-1", "toolName": snapshot_tool}, seq=2))
        facts.observe(frame({"kind": "result", "toolCallId": "c-1", "result": {"success": True}}, seq=3))
        clean_terminal = {"method": "v4/telemetry/event", "params": {
            "sessionId": "s-1", "turnId": "t-1", "kind": "turn.terminal", "toolCallCount": 1}}
        smuggled_terminal = {"method": "v4/telemetry/event", "params": {
            "sessionId": "s-1", "turnId": "t-1", "kind": "turn.terminal", "toolCallCount": 1,
            "extra": {"type": "tool_call", "name": "Bash"}}}
        self.assertTrue(facts.explains_tool_frame(clean_terminal, read=False))
        self.assertTrue(facts.explains_terminal_metadata(clean_terminal, read=False))
        self.assertFalse(facts.explains_tool_frame(smuggled_terminal, read=False))

        # Streamed-only forecast in session.updated must fail finish() when never canonically scheduled.
        forecast = ZcodeToolFacts(dict(BINDING), state_dir=self.state_dir, session_tools=(snapshot_tool,))
        forecast.add_root("s-1", "t-1")
        stream_start = frame({"kind": "tool_input_start", "toolCallId": "c-ghost", "toolName": snapshot_tool},
                             seq=2, kind="model.streaming")
        forecast.observe(stream_start)
        self.assertTrue(forecast.explains_tool_frame(stream_start, read=False))
        updated = frame({"stopReason": "tool-calls", "toolCallCount": 1}, seq=3, kind="session.updated")
        self.assertTrue(forecast.explains_tool_frame(updated, read=False))
        package = forecast.finish(True)
        self.assertEqual(tool_evidence.judge_tool_evidence(package, "none", state_dir=self.state_dir),
                         tool_evidence.TOOL_EVIDENCE_UNVERIFIED)

        # Post-close EOF drain accepts pure terminal metadata without firing observer-interrupt,
        # while still flagging post-close tool starts.
        import queue as py_queue
        run_facts = native_run._RunFacts()
        classifier = native_run._Classifier(run_facts)
        classifier.admitted = True
        protocol = native_run.NoToolProtocol("s-1", facts)
        protocol.start_prompt("input")
        state = native_run._RunState()
        conn = mock.Mock()
        conn.messages = py_queue.Queue()
        conn.messages.put(clean_terminal)
        conn.messages.put(None)
        drained = native_run._drain(
            conn, facts, classifier, protocol, run_facts, state,
            lambda: None, None,
            explain_terminal=lambda msg: facts.explains_terminal_metadata(msg, read=False))
        self.assertTrue(drained)
        self.assertEqual(run_facts.markers, 0)


class FakeAppServerTests(unittest.TestCase):
    """The shared fake ZCode app-server harness (migrated from test_no_tool_zcode)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="hey-my-buddy-zcode-evidence-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cwd = self.root / "empty"
        self.cwd.mkdir(mode=0o700)
        self.fake = self.root / "fake-zcode"
        self.fake.write_text(textwrap.dedent(FAKE), encoding="utf-8", newline="\n")
        builtin = self.root / "provider/zcode-builtin.json"
        builtin.parent.mkdir()
        builtin.write_text('{"config":{"providerConfigRules":{"templateRules":[],"providerRules":[]}}}', encoding="utf-8", newline="\n")
        native_home = self.root / "native-user-home"
        native_home.mkdir(mode=0o700)
        self.environment = {k: v for k, v in os.environ.items() if not k.startswith(("HMB_", "ZCODE_", "ZAI_", "ZHIPU_", "GLM_"))
                            and k not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")}
        self.environment["PYTHONPATH"] = str(Path(__file__).parents[5] / "src") + os.pathsep + os.environ.get("PYTHONPATH", "")
        self.environment.update(HMB_DEV_SOURCE="1", HMB_STATE_DIR=str(self.root / "state"),
                                HMB_RUNTIME_ROOT=str(self.root / "runtime"),
                                HOME=str(native_home), USERPROFILE=str(native_home),
                                ZCODE_DATA_BASE_DIR=str(native_home))
        self.state_dir = Path(self.environment["HMB_STATE_DIR"])
        select_fixture(self.environment, self.root, "zcode", self.fake)

    def execute(self, case="ok", *, timeout=3, cancel=False):
        ready = self.root / "prompt-ready"
        previous_input = ready.read_text(encoding="utf-8") if ready.exists() else ""
        context = ExecutionContext("task", "attempt", 1,
            {"provider": "fixture-api", "model": "fixture-model", "effort": "low", "cwd": str(self.cwd),
             "modelResponseWaitSeconds": timeout}, self.root / "attempt", {},
            {**self.environment, "HMB_ZCODE_TEST_CASE": case},
            session_record_path=str(self.root / "session-attempt.jsonl"))
        request = NoToolStructuredRequest(str(self.cwd), "Choose a buddy", SCHEMA)
        handle = start_router_preparation(FastPreparation("zcode",  request, context, self.cwd))
        self.addCleanup(lambda: (handle.terminate(grace_seconds=0.1), handle.wait(15)) if not handle.finished else None)
        if cancel:
            # Cancel an active native turn, not a controller still importing.
            deadline = time.monotonic() + 8
            def prompted():
                return ready.exists() and ready.read_text(encoding="utf-8") not in ("", previous_input)
            while not prompted() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(prompted(), "fake native turn never received the prompt")
            handle.terminate(grace_seconds=8)
        self.assertIsNotNone(handle.wait(timeout + 8))
        outcome = collect(handle)
        if outcome.result.get("code") == "invalid-native-result":
            self.fail(f"controller emitted no result: {native_path(Path(handle.log_paths['stderr'])).read_text(encoding="utf-8")}")
        return outcome


class NoToolReceiptWiringTests(FakeAppServerTests):
    """Every structured no-tool receipt carries the attempt's toolEvidence."""

    def test_zero_tool_receipt_carries_complete_judge_ready_evidence(self):
        outcome = self.execute("ok")
        self.assertEqual(outcome.status, "ok", outcome.to_report())
        package = outcome.result["toolEvidence"]
        self.assertEqual(package["version"], tool_evidence.TOOL_EVIDENCE_VERSION)
        self.assertEqual(package["sessionServiceTools"], [])
        self.assertEqual(package["binding"], {"harness": "zcode", "taskId": "task",
                                              "attemptId": "attempt", "generation": 1})
        self.assertEqual(package["nativeIdentity"], [{"sessionId": "s-1", "turnId": "t-1"}])
        self.assertEqual(list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir)), [])
        self.assertEqual((package["toolCalls"], package["unsettledToolCalls"]), (0, 0))
        self.assertTrue(package["streamComplete"])
        self.assertEqual(outcome.result["usage"]["toolCalls"], 0)
        self.assertIsNone(tool_evidence.judge_tool_evidence(package, "none", state_dir=self.state_dir))

    def test_tool_call_receipt_keeps_the_fact_and_fails_the_judge(self):
        outcome = self.execute("tool")
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.result["code"], "no-tool-violation", outcome.to_report())
        package = outcome.result["toolEvidence"]
        # The fixture's frame carries no toolCallId: the fact is kept unnamed
        # and the observed count stays unknown rather than inventing one call.
        calls = list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["nativeIdentity"], ROOT)
        self.assertIsNone(calls[0]["callId"])
        self.assertEqual(calls[0]["categories"], ["other"])
        self.assertTrue(calls[0]["incomplete"])
        self.assertEqual(package["toolCalls"], 0)
        self.assertFalse(package["streamComplete"])
        self.assertEqual(outcome.result["usage"]["toolCalls"], 0)
        self.assertEqual(tool_evidence.judge_tool_evidence(package, "none", state_dir=self.state_dir),
                         tool_evidence.TOOL_EVIDENCE_UNVERIFIED)

    def test_foreign_child_call_is_a_kept_foreign_fact(self):
        outcome = self.execute("tool-foreign")
        # The no-tool protocol refuses a foreign session before observer judgment;
        # the foreign tool fact remains evidence, without root model output.
        self.assertEqual(outcome.result["code"], "invalid-protocol", outcome.to_report())
        self.assertEqual(outcome.result["error"], "foreign session event in a no-tool call")
        self.assertIs(outcome.result["modelResponded"], False)
        package = outcome.result["toolEvidence"]
        call = list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir))[0]
        self.assertEqual(call["nativeIdentity"], {"sessionId": "s-child", "turnId": "t-child"})
        self.assertEqual(call["callId"], "c-f")
        self.assertFalse(call["belongsToRoot"])
        self.assertEqual(package["toolCalls"], 1)
        self.assertEqual(tool_evidence.judge_tool_evidence(package, "read", state_dir=self.state_dir),
                         tool_evidence.TOOL_EVIDENCE_UNVERIFIED)

    def test_a_late_frame_after_the_close_is_recorded_and_incomplete(self):
        outcome = self.execute("post-close-tool")
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.result["code"], "no-tool-violation", outcome.to_report())
        package = outcome.result["toolEvidence"]
        self.assertEqual(package["toolCalls"], 0)
        self.assertEqual(len(list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir))), 1)
        self.assertFalse(package["streamComplete"])
        self.assertEqual(outcome.result["usage"]["toolCalls"], 0)

    def test_close_failure_keeps_the_facts_and_reports_the_actual_error(self):
        outcome = self.execute("close-fail")
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.result["code"], "session-close-unconfirmed")
        package = outcome.result["toolEvidence"]
        self.assertEqual(list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir)), [])
        self.assertEqual(package["toolCalls"], 0)
        self.assertFalse(package["streamComplete"])

    def test_cancelled_and_timeout_receipts_carry_incomplete_evidence(self):
        outcome = self.execute("timeout", timeout=10, cancel=True)
        self.assertIn(outcome.status, ("failed", "cancelled"))
        package = outcome.result["toolEvidence"]
        self.assertEqual(list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir)), [])
        self.assertFalse(package["streamComplete"])
        self.assertEqual(package["toolCalls"], 0)

    def test_timeout_after_prompt_carries_incomplete_evidence(self):
        from hey_my_buddy.buddy.harnesses.run_contract import (
            PrivateStatePaths, RunBudget, RunBuddy, RunIdentity, RunRequest,
        )
        from hey_my_buddy.buddy.harnesses.zcode import native_run
        from hey_my_buddy.buddy.roles.run_observers import NoToolObserver
        from hey_my_buddy.buddy.roles.structured_call import structured_prompt

        prompt = structured_prompt("Choose a buddy", SCHEMA)
        request = RunRequest(
            identity=RunIdentity(task_id="task", attempt_id="attempt", generation=1,
                                 invocation_id="timeout-after-prompt"),
            harness="zcode", buddy=RunBuddy(provider="fixture-api", model="fixture-model", effort="low"),
            session_record_path=str(self.root / "session.jsonl"),
            cwd=str(self.cwd),
            private_state=PrivateStatePaths(state_dir=str(self.state_dir),
                                            invocation_root=str(self.root / "invocation"),
                                            native_root=str(self.root / "native")),
            input_text=prompt, permission="none", output_schema=SCHEMA,
            budget=RunBudget(timeout_seconds=None))
        ready = self.root / "prompt-ready"
        expired_at_prompt = []
        original_pump = native_run.NativeConnection._pump

        def pump(connection, wait_seconds):
            if not expired_at_prompt and ready.exists() and ready.read_text(encoding="utf-8"):
                expired_at_prompt.append(True)
                connection.deadline = time.monotonic() - 1
            return original_pump(connection, wait_seconds)

        with mock.patch.dict(os.environ, {**self.environment, "HMB_ZCODE_TEST_CASE": "timeout"}, clear=True), \
                mock.patch.object(native_run.NativeConnection, "_pump", pump):
            result = native_run.run(request, observer=NoToolObserver().observer,
                                    services=None, cancelled=lambda: False)

        self.assertTrue(expired_at_prompt, "fake native turn never received the prompt")
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "timeout")
        package = result.tool_evidence.value
        self.assertIsNotNone(package)
        self.assertEqual(package["nativeIdentity"], [{"sessionId": "s-1", "turnId": "t-1"}])
        self.assertEqual(list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir)), [])
        self.assertFalse(package["streamComplete"])
        self.assertEqual(package["toolCalls"], 0)

    def test_terminal_drain_rejects_outer_tool_marker_and_streamed_arguments_preserve_input(self):
        from hey_my_buddy.buddy.harnesses.zcode.session_content import ZcodeSessionProjector
        from hey_my_buddy.buddy.harnesses.zcode.tool_evidence import ZcodeToolFacts
        from hey_my_buddy.buddy.harnesses.session_record import SessionRecord

        submit = "mcp__hey_my_buddy_snapshot__submit_decision"
        facts = ZcodeToolFacts({"harness": "zcode", "taskId": "t", "attemptId": "a", "generation": 1},
                               state_dir=self.state_dir, session_tools=(submit,))
        facts.add_root("s-1", "t-1")
        args = {"buddyId": None, "domainNodeId": None, "taskType": "change", "note": "ok", "evidence": []}
        streamed = {"method": "session/event", "params": {
            "sessionId": "s-1", "turnId": "t-1", "type": "model.streaming",
            "payload": {"kind": "tool_call", "toolCallId": "c-1", "toolName": submit, "arguments": args}}}
        scheduled = {"method": "session/event", "params": {
            "sessionId": "s-1", "turnId": "t-1", "type": "tool.updated",
            "payload": {"kind": "scheduled", "toolCallId": "c-1", "toolName": submit, "inputOmitted": True}}}
        facts.observe(streamed)
        facts.observe(scheduled)
        rows = facts.snapshot_calls.calls()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["arguments"], args)

        class Recorder:
            def __init__(self):
                self.events = []

            def append(self, item):
                self.events.append(item)

        record = Recorder()
        projector = ZcodeSessionProjector(record)
        projector.start_prompt("s-1", "in-1", "prompt", "inv-1")
        projector.observe_notification({"method": "session/event", "params": {
            "sessionId": "s-1", "turnId": "t-1", "type": "turn.started", "payload": {"inputId": "in-1"}}})
        projector.observe_notification(streamed)
        projector.observe_notification(scheduled)
        tool_calls = [item for item in record.events if getattr(item, "tool_call_id", None) == "c-1"]
        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(tool_calls[0].raw_input, args)

        clean_terminal = {"method": "v4/telemetry/event", "params": {
            "sessionId": "s-1", "turnId": "t-1", "kind": "turn.terminal", "toolCallCount": 1}}
        smuggled_terminal = {**clean_terminal, "toolCallId": "hidden-call"}
        self.assertTrue(facts.explains_terminal_metadata(clean_terminal, read=False))
        self.assertFalse(facts.explains_terminal_metadata(smuggled_terminal, read=False))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
