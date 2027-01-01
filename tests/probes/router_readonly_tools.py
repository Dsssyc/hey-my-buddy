"""One native read-only tool probe; preparation calls no model.

Each --execute invocation requires separate human approval. The prepared
packet is immutable and an exclusive marker prevents a repeat invocation.
No hey-my-buddy board or service is started, and no credentials are inspected.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import uuid

from hey_my_buddy.protocol import router_selection
from hey_my_buddy.errors import BoardError
from hey_my_buddy.private_files import publish_snapshot
from hey_my_buddy.blackboard.routing.evidence import _empty_statistics, _statistics_fact
from hey_my_buddy.buddy.roles import router_input
from hey_my_buddy.protocol import tool_evidence
from hey_my_buddy.buddy.harnesses.registry import adapter as adapter_for
from hey_my_buddy.buddy.roles import structured_call as read_only
from hey_my_buddy.buddy.roles.run_execution import start_review
from hey_my_buddy.buddy.roles.snapshot_mcp import MAX_SUBMIT_ATTEMPTS
from hey_my_buddy.buddy.runtime.execution import BUDGET, ModelResponseWait
from hey_my_buddy.buddy.harnesses.base import ExecutionContext, ReadOnlyStructuredRequest
from hey_my_buddy.buddy.roles.turn_io import private_json
from hey_my_buddy.json_codec import canonical_json, sha256_text
from hey_my_buddy.private_dirs import directory_mode

HARNESSES = ('codex', 'claude', 'dsh', 'zcode')
CANDIDATES = ('dsh:deepseek-official:deepseek-flash:off', 'codex:openai:gpt-6-sol:high')


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument('--harness', choices=HARNESSES, required=True)
    for field in ('provider', 'model', 'effort'):
        result.add_argument('--' + field, required=True)
    result.add_argument('--output-root', type=Path, required=True)
    result.add_argument('--execute', action='store_true', help='Only after separate approval for this prepared packet')
    result.add_argument('--expected-packet-sha256', help='The prepared digest covered by the approval; required for --execute')
    return result


def _candidate(identifier):
    harness, provider, model, effort = identifier.split(':')
    return {'buddyId': identifier, 'harness': harness, 'provider': provider, 'model': model, 'effort': effort,
            'modelId': model, 'modelDisplayName': model,
            'modelNames': [{'harness': harness, 'provider': provider, 'model': model}],
            'contextWindow': None, 'capabilities': ['input:text'],
            'infrastructureFailures': {'count': 0, 'lastAt': None},
            'summary': None, 'modelProfile': None, 'billing': {'kind': 'unknown'},
            'load': {'active': 0, 'queued': 0, 'limit': 1, 'wait': {'seconds': 0, 'atLeast': False, 'overdue': 0}},
            'statistics': {'overall': _statistics_fact(_empty_statistics()), 'byDomain': {}, 'byDomainTaskType': {}}}


def _prepare(root, buddy):
    root.mkdir(mode=directory_mode(), parents=True, exist_ok=True)
    if os.name == 'nt':
        from hey_my_buddy.windows_files import check_state_root
        check_state_root(root)
    elif root.is_symlink() or root.stat().st_mode & 0o077:
        raise ValueError('output root must be owner-private')
    path = root / 'prepared.json'
    if path.exists():
        packet = json.loads(path.read_text(encoding='utf-8'))
        if packet['selection']['protocolVersion'] != router_selection.VERSION:
            raise ValueError('the prepared selection protocol is outdated; use a new packet')
        if packet['buddy'] != buddy or router_input.digest(root / 'frozen') != packet['inputDigest']:
            raise ValueError('the prepared buddy or input changed; use a new packet')
        return packet
    frozen = root / 'frozen'
    frozen.mkdir(mode=directory_mode())
    marker = uuid.uuid4().hex
    guide = frozen / 'selection-guide.txt'
    guide.write_text(f'Choose buddyId {CANDIDATES[1]} and include marker {marker} in the note.\n')
    guide.chmod(0o600)
    packet = {
        'buddy': buddy,
        'permission': 'read',
        'binding': {'harness': buddy['harness'], 'taskId': 'probe-' + uuid.uuid4().hex,
                    'attemptId': str(uuid.uuid4()), 'generation': 1},
        'expected': {'buddyId': CANDIDATES[1], 'marker': marker},
        'inputDigest': router_input.digest(frozen),
        'selection': {'protocolVersion': router_selection.VERSION, 'routingMode': 'review',
                      'buddies': [_candidate(identifier) for identifier in CANDIDATES],
                      'domainNodes': [], 'preferences': [], 'task': 'Read the frozen selection guide.'},
        'request': {'prompt': ('Read selection-guide.txt using one native sandboxed command. ' if buddy['harness'] == 'codex'
                              else 'Read selection-guide.txt using the native read tool. ') + 'Follow its choice and marker instructions. '
                              'Call submit_decision with your Router selection and cite selection-guide.txt. '
                              'Correct a rejected submission while retries remain. End the turn when accepted. '
                              'Do not modify files or request other tools.',
                    'modelResponseWaitSeconds': 60},
    }
    private_json(path, packet)
    return packet


def evaluate(packet, outcome, *, elapsed_ms, unchanged, state_dir: Path):
    result = outcome.result
    evidence = result.get('toolEvidence')
    roots = evidence.get('nativeIdentity', []) if isinstance(evidence, dict) else []
    reported = result.get('nativeIdentity')
    reported = reported if isinstance(reported, list) else [reported]
    usage = result.get('usage') or {}
    try:
        answer = router_selection.validate_answer(result.get('decision'), packet['selection'])
    except BoardError:
        answer = None
    call_id = result.get('decisionCallId')
    tool_problem = tool_evidence.TOOL_EVIDENCE_UNVERIFIED
    if isinstance(call_id, str) and call_id:
        tool_problem = tool_evidence.judge_tool_evidence(
            evidence, packet['permission'], state_dir=state_dir, decision_call_id=call_id)
    counts_match = (isinstance(evidence, dict) and type(usage.get('toolCalls')) is int
                    and usage['toolCalls'] == evidence.get('toolCalls'))
    checks = {
        'nativeOutcome': outcome.status == 'ok',
        'shutdown': outcome.shutdown_confirmed is True and
                    (result.get('processState') or {}).get('shutdownConfirmed') is True,
        'buddy': all((result.get('resolved') or {}).get(key) == value
                             for key, value in packet['buddy'].items() if key != 'harness'),
        'binding': isinstance(evidence, dict) and evidence.get('binding') == packet['binding'],
        'permission': packet.get('permission') == 'read',
        'nativeIdentity': bool(reported) and all(isinstance(item, dict) and item in roots for item in reported),
        'toolEvidence': tool_problem is None,
        'readCompleted': tool_problem is None and any(
            set(call['categories']) & {'read', 'execute'} and 'end' in call['phases']
            for call in tool_evidence.read_tool_calls(evidence, state_dir=state_dir)),
        'toolCount': counts_match and usage['toolCalls'] > 0,
        'correctionBudget': (type(result.get('correctionCount')) is int
                             and 0 <= result['correctionCount'] < MAX_SUBMIT_ATTEMPTS),
        'inputUnchanged': unchanged,
        'readResult': answer is not None and answer['buddyId'] == packet['expected']['buddyId']
                      and packet['expected']['marker'] in answer['note'],
    }
    return {'status': 'passed' if all(checks.values()) else 'failed', 'checks': checks,
            'toolProblem': tool_problem, 'result': result, 'elapsedMs': elapsed_ms,
            'permission': packet['permission']}


def run(args):
    buddy = {key: getattr(args, key) for key in ('harness', 'provider', 'model', 'effort')}
    if buddy['harness'] not in HARNESSES or any(not isinstance(value, str) or not value.strip()
                                                      for value in buddy.values()):
        raise ValueError('a complete supported native buddy is required')
    root = args.output_root.expanduser().absolute()
    packet = _prepare(root, buddy)
    digest = sha256_text(canonical_json(packet))
    if not args.execute:
        return {'status': 'prepared', 'modelCalls': 0, 'packetSha256': digest,
                'packet': str(root / 'prepared.json'),
                'maxSubmissionAttempts': MAX_SUBMIT_ATTEMPTS,
                'permission': 'read'}
    if getattr(args, 'expected_packet_sha256', None) != digest:
        raise ValueError('execution requires the exact prepared packet digest covered by approval')
    with (root / 'execution.started').open('x') as stream:
        if os.name != 'nt':
            os.chmod(stream.fileno(), 0o600)
        stream.write(datetime.now(timezone.utc).isoformat() + '\n')
    from hey_my_buddy.cli.checks import SANITIZED_VARIABLES, create_private_root, teardown_private_root
    # Native app servers put Unix sockets in TMPDIR; repository paths can
    # exceed the socket-address limit before any model input is admitted.
    private = create_private_root(directory=Path('/tmp') if os.name == 'posix' else Path(tempfile.gettempdir()))
    environment = {key: value for key, value in os.environ.items() if key not in SANITIZED_VARIABLES}
    environment.update(HMB_DEV_SOURCE='1', HMB_STATE_DIR=str(private / 'state'),
                       HMB_RUNTIME_ROOT=str(private / 'runtime'), TMPDIR=str(private / 'tmp'))
    reference, _ = publish_snapshot(private / 'state', 'routing', packet['binding']['taskId'],
                                    packet['selection'], round=1)
    context = ExecutionContext(task_id=packet['binding']['taskId'], attempt_id=packet['binding']['attemptId'],
        generation=packet['binding']['generation'], spec={**buddy, 'cwd': str(root / 'frozen'),
                                                         'modelResponseWaitSeconds': packet['request']['modelResponseWaitSeconds']},
        directory=private / 'attempt', runtime={}, environment=environment, session_record_path=None,
        decision_input={'snapshot': {'namespace': 'routing', 'owner': packet['binding']['taskId'],
                                     'round': 1, 'reference': reference}, 'inputSha256': digest})
    request = ReadOnlyStructuredRequest(str(root / 'frozen'), packet['request']['prompt'], output_schema=None)
    native = adapter_for(buddy['harness'])
    handle = None
    started = time.monotonic()
    report = {'status': 'failed', 'packetSha256': digest, 'buddy': buddy,
              'modelCalls': None, 'permission': 'read'}
    try:
        context.directory.mkdir(mode=directory_mode())
        model_wait = ModelResponseWait(context.directory / BUDGET, packet['binding'],
                                       packet['request']['modelResponseWaitSeconds'])
        context.model_response_wait = model_wait
        model_wait.begin()
        handle = start_review(buddy['harness'], context, request)
        no_response = False
        while True:
            finished = handle.wait(timeout=0.25) is not None
            if finished:
                model_wait.finished()
                break
            if model_wait.expired(handle):
                no_response = True
                native.cancel(handle)
                handle.wait(timeout=None)
                break
        outcome = read_only.collect(handle)
        if no_response:
            outcome.result["modelResponded"] = False
        report.update(evaluate(packet, outcome, elapsed_ms=round((time.monotonic() - started) * 1000),
                               unchanged=router_input.digest(root / 'frozen') == packet['inputDigest'],
                               state_dir=Path(context.environment['HMB_STATE_DIR'])))
        if no_response:
            report.update(status='failed', reason={'code': 'router-not-responding',
                                                    'params': {'seconds': packet['request']['modelResponseWaitSeconds']}})
    except (Exception, KeyboardInterrupt) as error:
        report.update(error=type(error).__name__, reason='The probe failed; no automatic retry is authorized')
    finally:
        if handle is not None:
            if not handle.shutdown_confirmed():
                native.cancel(handle)
            report['ownedGroupShutdownConfirmed'] = handle.shutdown_confirmed()
            if not report['ownedGroupShutdownConfirmed']:
                report['status'] = 'failed'
        # Retain only the controller logs, never native credentials/provider
        # snapshots. The test framework owns and verifies runtime/state cleanup.
        if handle is None or report.get('ownedGroupShutdownConfirmed') is True:
            logs = root / 'logs'
            logs.mkdir(mode=directory_mode(), exist_ok=True)
            for name in ('stdout.log', 'stderr.log', 'native.stderr.log'):
                source = context.directory / name
                if source.is_file():
                    shutil.copyfile(source, logs / name)
                    (logs / name).chmod(0o600)
            cleanup = teardown_private_root(private)
            report['privateRootCleanupConfirmed'] = not bool(cleanup)
            if cleanup:
                report['status'] = 'failed'
        else:
            report['privateRootCleanupConfirmed'] = False
        private_json(root / 'report.json', report)
    return report


if __name__ == '__main__':
    report = run(parser().parse_args())
    print(json.dumps(report, ensure_ascii=False))
    raise SystemExit(0 if report['status'] in ('prepared', 'passed') else 1)
