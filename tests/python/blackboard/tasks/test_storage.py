"""Private protected inventory and exact-plan guards."""
import hashlib
import io
import json
import os
from pathlib import Path
from contextlib import redirect_stderr
import stat
import subprocess
import sys
from types import SimpleNamespace
from unittest import mock, skipIf
from hey_my_buddy.errors import BoardError
from hey_my_buddy import private_dirs, locking, process_observation as observation
from hey_my_buddy.blackboard.tasks import storage
from hey_my_buddy.private_files import publish_bytes, read_bytes
from support import BoardTestCase
from process_observation_fakes import native_references, proc_references, process, processes
from hey_my_buddy.paths import native_path

class StorageTests(BoardTestCase):
    def test_storage_lock_releases_after_a_body_error_without_remapping_it(self):
        board = self.board()
        with self.assertRaises(BlockingIOError) as caught, storage.locked(board.store):
            raise BlockingIOError('operation failed')
        self.assertEqual(str(caught.exception), 'operation failed')
        with storage.locked(board.directory, blocking=True) as directory:
            self.assertEqual(directory, board.directory / 'storage')

    def test_inbound_workspace_and_old_cache_are_counted_once_and_cleaned_by_node(self):
        import uuid
        from hey_my_buddy.blackboard.store.db import board_id, local_node_id
        from hey_my_buddy.buddy.node.daemon import NodeRuntime

        board = self.board()
        store = board.store
        with store.db.read() as db:
            local_board, node_id = board_id(db), local_node_id(db)
        node_root = store.directory / 'local-node'
        node = NodeRuntime(node_root, local_board_id=local_board, node_identity={
            'nodeId': node_id, 'nodeName': 'Local fixture', 'capacity': 1})
        node._load()
        self.addCleanup(node.ledger.close)
        store.local_node = node
        remote_board = str(uuid.uuid4())
        node.grant_inbound({'boardId': remote_board, 'peerNodeId': str(uuid.uuid4()), 'token': 'a' * 64,
                            'peerNodeName': 'Peer', 'bridgeId': str(uuid.uuid4()), 'pairedAt': store.now(),
                            'state': 'active'})
        owner = node.attempt_state(remote_board)
        identifier = 'ws-' + '1' * 32
        work = node.workspaces.allocation(owner, remote_board, identifier, 'scratch', 'Project', 'Fixture')
        publish_bytes(work / 'research.dat', b'research')
        cache_id, cache = node.workspaces.git_cache(owner, remote_board, 'b' * 64, None, None,
                                                   create_for='a' * 40)
        node.workspace_root(path=str(self.workdir('new-node-root')))
        node.revoke_inbound(remote_board)
        plan = board.call('storage_plan', {})
        orphan, = [row for row in plan['candidates'] if row['category'] == 'inbound-workspaces']
        old_cache, = [row for row in plan['candidates'] if row['category'] == 'repository-caches']
        durable, = [row for row in plan['candidates'] if row.get('path') == str(node_root)]
        self.assertTrue(orphan['eligible'] and old_cache['eligible'])
        self.assertEqual((orphan['workspaceId'], old_cache['cacheId']), (identifier, cache_id))
        self.assertEqual(orphan['ledgerId'], node.ledger.ledger_id)
        self.assertEqual(durable['bytes'] + orphan['bytes'] + old_cache['bytes'], storage.tree_info(node_root)[0])
        params = {'planId': plan['planId'], 'commandId': 'clean-local-node', 'confirm': True}
        result = board.call('storage_apply', params)
        self.assertEqual(result['removedBytes'], orphan['bytes'] + old_cache['bytes'])
        self.assertEqual(board.call('storage_apply', params), result)
        self.assertFalse(work.exists())
        self.assertFalse(cache.exists())

    def test_inbound_plan_recovers_an_empty_windows_removal_sibling(self):
        import uuid
        from hey_my_buddy.blackboard.store.db import board_id, local_node_id
        from hey_my_buddy.buddy.node.daemon import NodeRuntime
        from hey_my_buddy.checkout_processes import removal_sibling

        board = self.board()
        store = board.store
        with store.db.read() as db:
            local, node_id = board_id(db), local_node_id(db)
        node = NodeRuntime(store.directory / 'local-node', local_board_id=local, board_state=store.directory,
                           node_identity={'nodeId': node_id, 'nodeName': 'Fixture', 'capacity': 1})
        node._load()
        self.addCleanup(node.ledger.close)
        store.local_node = node
        peer, identifier = str(uuid.uuid4()), "ws-" + "5" * 32
        work = node.workspaces.allocation(node.attempt_state(peer), peer, identifier, 'scratch', 'Fixture', 'Empty')
        sibling = removal_sibling(work)
        work.rename(sibling)
        self.assertEqual(node.inbound_workspace_leftovers()['workspaces'], [])
        with node.ledger.write() as db:
            db.execute("UPDATE managed_workspaces SET state='clearing' WHERE allocation_id=?", (identifier,))
        work.mkdir()
        self.assertEqual(node.inbound_workspace_leftovers()['workspaces'], [])
        work.rmdir()
        plan = board.call('storage_plan', {})
        candidate, = [row for row in plan['candidates'] if row['category'] == 'inbound-workspaces']
        self.assertEqual((candidate['path'], candidate['eligible'], candidate['bytes']), (str(sibling), True, 0))
        with mock.patch('hey_my_buddy.buddy.node.managed_workspaces.os', SimpleNamespace(name='nt')):
            result = board.call('storage_apply', {'planId': plan['planId'], 'commandId': 'resume', 'confirm': True})
        self.assertEqual([row['id'] for row in result['removed']], [candidate['id']])
        self.assertFalse(sibling.exists())
        self.assertFalse(work.parent.exists())

    def test_deep_inventory_and_pending_tomb_keep_ordinary_paths(self):
        root = self.directory / 'long-storage'
        deep = root
        while len(str(deep)) < 310:
            deep /= 'directory-' + 'a' * 35
        private_dirs.ensure_private_dir(deep)
        publish_bytes(deep / 'evidence.json', b'payload')
        size, fingerprint, safe, stable = storage.tree_info(root)
        self.assertEqual((size, safe, stable), (len(b'payload'), True, True))
        self.assertEqual(storage.tree_info(root), (size, fingerprint, safe, True))
        publish_bytes(deep / 'evidence.json', b'changed')
        self.assertNotEqual(storage.tree_info(root)[1], fingerprint)
        metadata = root.lstat()
        tomb = root.with_name('.reclaim-long-storage')
        receipt = self.directory / 'long-storage-receipt.json'
        result = {'removed': [], 'removedBytes': 0, 'pending': {
            'id': 'deep', 'path': str(root), 'tomb': str(tomb), 'bytes': len(b'changed'),
            'fingerprint': storage.tree_info(root)[1], 'device': metadata.st_dev, 'inode': metadata.st_ino}}
        storage._finish_pending(result, receipt)
        self.assertFalse(root.exists())
        self.assertFalse(tomb.exists())
        self.assertEqual(result['removed'][0]['path'], str(root))
        self.assertNotIn('\\\\?\\', read_bytes(receipt).decode())

    def test_a_tree_stable_at_plan_changes_at_apply_reinspection(self):
        board = self.board()
        candidate, planned, row = self._runtime_plan(board)
        self.assertEqual(row['reasons'], [])
        real_tree_info = storage.tree_info
        apply_phase = []

        def changing_only_under_apply(path):
            size, fingerprint, safe, stable = real_tree_info(path)
            if apply_phase and private_dirs._absolute(Path(path)) == candidate:
                return size, '', safe, False
            return size, fingerprint, safe, stable

        with mock.patch.object(storage, 'tree_info', side_effect=changing_only_under_apply):
            apply_phase.append(None)
            result = board.call('storage_apply', {'planId': planned['planId'],
                                                  'commandId': 'apply-reinspect-changing', 'confirm': True})
        self.assertTrue(result['complete'])
        self.assertEqual(result['removed'], [])
        skipped = next(item for item in result['skipped'] if item['path'] == str(candidate))
        self.assertEqual(skipped['reasons'], ['changing'])
        self.assertTrue(candidate.is_dir())
        self.assertTrue((candidate / 'payload').exists())

    def test_a_tree_changing_at_the_final_pre_removal_recheck_is_skipped(self):
        board = self.board()
        real_tree_info = storage.tree_info
        measurements = []

        def changing_on_final_recheck(path):
            if private_dirs._absolute(Path(path)).name == 'expired-runtime':
                measurements.append(None)
                # Plan scan, apply reinspection, then the pre-removal recheck.
                if len(measurements) > 2:
                    return 0, '', True, False
            return real_tree_info(path)

        with mock.patch.object(storage, 'tree_info', side_effect=changing_on_final_recheck):
            candidate, planned, row = self._runtime_plan(board)
            self.assertEqual(row['reasons'], [])
            result = board.call('storage_apply', {'planId': planned['planId'],
                                                  'commandId': 'final-recheck-changing', 'confirm': True})
        self.assertEqual(len(measurements), 3)
        self.assertTrue(result['complete'])
        self.assertEqual(result['removed'], [])
        skipped = next(item for item in result['skipped'] if item['path'] == str(candidate))
        self.assertEqual(skipped['reasons'], ['STORAGE_CHANGED'])
        self.assertTrue(candidate.is_dir())
        self.assertTrue((candidate / 'payload').exists())

    def test_a_pending_resume_refuses_an_original_tree_that_changed(self):
        board = self.board()
        candidate, planned, row = self._runtime_plan(board)
        identity = candidate.lstat()
        receipt = board.directory / 'storage' / ('receipt-' + hashlib.sha256(b'pending-changed-tree').hexdigest() + '.json')
        receipt.write_text(json.dumps({
            'planId': planned['planId'], 'removedBytes': 0, 'removed': [], 'skipped': [], 'complete': False,
            'pending': {'id': row['id'], 'path': row['path'], 'tomb': str(candidate.with_name(
                '.reclaim-' + planned['planId'] + '-' + candidate.name)),
                'bytes': row['bytes'], 'fingerprint': row['fingerprint'],
                'device': identity.st_dev, 'inode': identity.st_ino}}), encoding='utf-8', newline='\n')
        real_tree_info = storage.tree_info
        with mock.patch.object(storage, 'tree_info',
                               side_effect=lambda path: ((0, '', True, False)
                                                         if private_dirs._absolute(Path(path)) == candidate
                                                         else real_tree_info(path))):
            with self.assertRaises(BoardError) as caught:
                board.call('storage_apply', {'planId': planned['planId'],
                                             'commandId': 'pending-changed-tree', 'confirm': True})
        self.assertEqual(caught.exception.code, 'STORAGE_CHANGED')
        self.assertTrue(candidate.is_dir())
        self.assertTrue((candidate / 'payload').exists())
        self.assertFalse(candidate.with_name('.reclaim-' + planned['planId'] + '-' + candidate.name).exists())

    def test_a_directory_vanishing_under_scandir_alone_marks_the_scan_changing(self):
        root = self.directory / 'scandir-vanishing'
        vanishing = root / 'vanishing-directory'
        vanishing.mkdir(parents=True)
        (vanishing / 'payload').write_bytes(b'deleted by its owning process')
        real_scandir = os.scandir
        def replaced_under_scan(path):
            if native_path(path) == native_path(vanishing):
                native_path(vanishing / 'payload').unlink()
                native_path(vanishing).rmdir()
                try:
                    return real_scandir(path)
                finally:
                    # The owning process recreates the site before the scan's
                    # measuring pass, so no listed entry is missing at lstat.
                    native_path(vanishing).mkdir()
            return real_scandir(path)
        with mock.patch.object(storage.os, 'scandir', replaced_under_scan):
            self.assertEqual(storage.tree_info(root), (0, '', True, False))
        self.assertTrue(vanishing.is_dir())
        self.assertEqual(list(vanishing.iterdir()), [])

    def test_a_tree_changing_under_the_scan_is_listed_and_never_reclaimed(self):
        board = self.board()
        root = Path(os.environ['HMB_RUNTIME_ROOT'])
        root.mkdir()
        # A directory the owning process empties and removes while the scan
        # enters it leaves the same fact as a file removed before its lstat.
        vanishing_directory = root / 'vanishing-directory'
        vanishing_directory.mkdir()
        (vanishing_directory / 'payload').write_bytes(b'gone with the directory')
        real_scandir = os.scandir
        def emptied_first(path):
            if native_path(path) == native_path(vanishing_directory):
                native_path(vanishing_directory / 'payload').unlink()
                native_path(vanishing_directory).rmdir()
            return real_scandir(path)
        with mock.patch.object(storage.os, 'scandir', emptied_first):
            self.assertEqual(storage.tree_info(root), (0, '', True, False))
        candidate = root / ('c' * 32)
        candidate.mkdir()
        (candidate / 'READY.json').write_text(json.dumps({
            'state': 'READY', 'contentId': candidate.name, 'format': 0,
            'runtimeRoot': str(root), 'python': str(candidate / 'venv/bin/python'),
        }), encoding="utf-8", newline="\n")
        (candidate / 'payload').write_bytes(b'private runtime')
        vanishing = candidate / 'vanishing'
        vanishing.write_bytes(b'deleted by its owning process')
        (board.directory / 'runtime-retention.json').write_text(json.dumps({
            'current': 'a' * 32, 'previous': 'b' * 32}), encoding="utf-8", newline="\n")
        patches = (mock.patch('hey_my_buddy.blackboard.tasks.storage.process_inventory', return_value=([], [], True)),
                   mock.patch('hey_my_buddy.blackboard.tasks.storage.runtime_usage', return_value=[]),
                   mock.patch('hey_my_buddy.blackboard.tasks.storage.is_ready', return_value=True))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        # The owning process removes the entry after the scan listed it and
        # before the scan measures it: the race that once failed whole plans.
        real_lstat = Path.lstat
        observations = []
        def removed_before_lstat(path, *args, **kwargs):
            if private_dirs._absolute(Path(path)) == vanishing:
                observations.append(None)
                if len(observations) > 1:
                    native_path(vanishing).unlink()
            return real_lstat(path, *args, **kwargs)
        with mock.patch.object(Path, 'lstat', removed_before_lstat):
            planned = board.call('storage_plan', {})
        self.assertEqual(len(observations), 2)
        row = next(row for row in planned['candidates'] if row['path'] == str(candidate))
        self.assertFalse(row['eligible'])
        self.assertEqual(row['reasons'], ['changing'])
        self.assertEqual(row['fingerprint'], '')
        self.assertEqual(row['bytes'],
                         (candidate / 'READY.json').stat().st_size + len(b'private runtime'))
        self.assertFalse(vanishing.exists())
        # The settled tree measures a real fingerprint again and stays reclaimable.
        self.assertNotEqual(storage.tree_info(candidate)[1], '')
        result = board.call('storage_apply', {'planId': planned['planId'],
                                               'commandId': 'changing-tree', 'confirm': True})
        self.assertTrue(result['complete'])
        self.assertEqual(result['removed'], [])
        skipped = next(item for item in result['skipped'] if item['path'] == str(candidate))
        self.assertEqual(skipped['reasons'], ['changing'])
        self.assertTrue(candidate.is_dir())
        self.assertTrue((candidate / 'payload').exists())

    def test_session_record_inventory_is_disjoint_protected_and_does_not_follow_links(self):
        board = self.board()
        first = private_dirs.session_record_path(board.directory, 'run:orphan', 'first')
        second = private_dirs.session_record_path(board.directory, 'run:orphan', 'second')
        for record, data in ((first, b'first record'), (second, b'second record')):
            private_dirs.ensure_private_dir(record.parent)
            record.write_bytes(data)
        other = private_dirs.attempt_root(board.directory, 'codex', 'orphan', 'first') / 'receipt.json'
        private_dirs.ensure_private_dir(other.parent)
        native_path(other).write_bytes(b'receipt')
        outside = self.directory / 'outside-session'
        outside.write_bytes(b'private outside content')
        linked = private_dirs.session_record_path(board.directory, 'run:linked', 'linked')
        private_dirs.ensure_private_dir(linked.parent)
        linked.symlink_to(outside)
        with mock.patch.object(storage, 'process_inventory', return_value=([], [], True)):
            report = storage.inspect(board.store)
        records = [row for row in report['candidates'] if row['category'] == 'session-records']
        parent = next(row for row in report['candidates'] if row['category'] == 'harnesses')
        self.assertEqual(parent['reasons'], ['owner-unproven'])
        self.assertEqual(parent['bytes'], native_path(other).stat().st_size)
        category = next(row for row in report['categories'] if row['id'] == 'session-records')
        self.assertEqual({row['path'] for row in records}, {str(first), str(second), str(linked)})
        self.assertEqual(category['bytes'], native_path(first).stat().st_size + native_path(second).stat().st_size)
        self.assertEqual(category['reclaimableBytes'], 0)
        self.assertTrue(all('owner-unproven' in row['reasons'] and not row['eligible'] for row in records))
        self.assertIn('linked-path', next(row['reasons'] for row in records if row['path'] == str(linked)))
        self.assertEqual(outside.read_bytes(), b'private outside content')
        private_dirs.remove_tree(private_dirs.micro_task_root(board.directory, 'codex', 'orphan'))
        with mock.patch.object(storage, 'process_inventory', return_value=([], [], True)):
            self.assertTrue(any(row['category'] == 'session-records'
                                for row in storage.inspect(board.store)['candidates']))

    def _age_runtime_entry(self, path):
        expired = storage.time.time() - storage.GRACE_SECONDS - 60
        if path.is_dir() and not path.is_symlink():
            for child in native_path(path).rglob('*'):
                if os.name == 'nt':
                    if not private_dirs.linked(child):
                        os.utime(child, (expired, expired))
                else:
                    os.utime(child, (expired, expired), follow_symlinks=False)
        if os.name == 'nt':
            os.utime(native_path(path), (expired, expired))
        else:
            os.utime(native_path(path), (expired, expired), follow_symlinks=False)

    @skipIf(os.name == 'nt', 'POSIX runtime absence proof; Windows remains unknown')
    def test_storage_plan_logs_each_denied_identity_once_without_adding_reasons(self):
        board = self.board()
        root = Path(os.environ['HMB_RUNTIME_ROOT'])
        root.mkdir()
        candidates = [root / (letter * 32) for letter in ('c', 'd')]
        for candidate in candidates:
            candidate.mkdir()
            (candidate / 'payload').write_bytes(b'private runtime')
            self._age_runtime_entry(candidate)
        (board.directory / 'runtime-retention.json').write_text(json.dumps({
            'current': 'a' * 32, 'previous': 'b' * 32,
        }), encoding='utf-8')
        target = process(104, ['agent'], name='kernel-hidden-agent', created=2345.6)
        # The same identity fails different path reads in the two candidates.
        target.cwd.side_effect = [storage.psutil.AccessDenied(104), storage.psutil.AccessDenied(104), '/']
        target.memory_maps.side_effect = storage.psutil.AccessDenied(104)
        log = io.StringIO()
        with (processes(target), mock.patch.object(observation, '_proc_fd_paths', return_value=set()),
              mock.patch.object(observation.psutil, 'WINDOWS', False),
              mock.patch.object(observation.psutil, 'LINUX', True),
              mock.patch.object(observation.psutil, 'MACOS', False), redirect_stderr(log)):
            plan = storage.plan(board.store, {})
            first_lines = log.getvalue().splitlines()
            target.cwd.side_effect = storage.psutil.AccessDenied(104)
            storage.plan(board.store, {})
        for candidate in candidates:
            row = next(row for row in plan['candidates'] if row['path'] == str(candidate))
            self.assertTrue(row['eligible'])
            self.assertEqual(row['reasons'], [])
        category = next(row for row in plan['categories'] if row['id'] == 'runtimes')
        self.assertEqual(category['reasons'], [])
        self.assertEqual(set(plan), {'planId', 'createdAt', 'expiresAt', 'categories', 'candidates', 'orphanProcesses'})
        self.assertEqual(len(first_lines), 1)
        self.assertEqual(log.getvalue().splitlines(), first_lines * 2)
        for detail in ('pid=104', 'createTime=2345.6', "name='kernel-hidden-agent'", 'read=cwd', 'AccessDenied'):
            self.assertIn(detail, first_lines[0])
        saved = json.loads((board.directory / 'storage' / (plan['planId'] + '.json')).read_text())
        self.assertEqual(saved['candidates'], plan['candidates'])

    def test_runtime_leftovers_require_age_free_locks_and_unretained_real_paths(self):
        board = self.board()
        root = Path(os.environ['HMB_RUNTIME_ROOT'])
        root.mkdir()
        current, previous = 'a' * 32, 'b' * 32
        (board.directory / 'runtime-retention.json').write_text(json.dumps({
            'current': current, 'previous': previous}), encoding="utf-8", newline="\n")
        names = [current, previous, 'c' * 32, 'd' * 32, '0' * 32, '6' * 32,
                 '.' + 'e' * 32 + '.build-abandoned', '.' + 'f' * 32 + '.build-recent',
                 '.' + current + '.build-retained']
        entries = {name: root / name for name in names}
        for path in entries.values():
            path.mkdir()
            (path / 'payload').write_bytes(b'incomplete installation')
            self._age_runtime_entry(path)
        # A fresh file also protects a directory whose own timestamp is old.
        (entries['d' * 32] / 'payload').touch()
        (entries['.' + 'f' * 32 + '.build-recent'] / 'payload').touch()
        outside = self.directory / 'outside-runtime'
        outside.mkdir()
        sentinel = outside / 'payload'
        sentinel.write_bytes(b'outside')
        linked = root / ('9' * 32)
        linked.symlink_to(outside, target_is_directory=True)
        with mock.patch.object(storage, 'process_inventory', return_value=([], [], True)), \
             mock.patch.object(storage, 'runtime_usage', side_effect=lambda path, *_, **kwargs: (
                 ['runtime-in-use'] if path.name == '6' * 32 else [])):
            result = storage.prune_old_runtimes(board.store)
        self.assertTrue(result['complete'])
        expected_removed = {str(entries[name]) for name in ('c' * 32, '0' * 32,
                                                          '.' + 'e' * 32 + '.build-abandoned')}
        self.assertEqual({row['path'] for row in result['removed']}, expected_removed)
        for path in [*entries.values(), linked]:
            self.assertEqual(path.exists(), str(path) not in expected_removed, path)
        self.assertTrue((root / storage.INSTALL_LOCK).is_file())
        reasons = {Path(row['path']).name: row['reasons'] for row in result['skipped']}
        self.assertIn('retention-grace', reasons['d' * 32])
        self.assertIn('runtime-in-use', reasons['6' * 32])
        self.assertIn('linked-path', reasons[linked.name])
        self.assertEqual(sentinel.read_bytes(), b'outside')

    def test_runtime_cleanup_holds_the_installation_lock_until_directory_removal(self):
        board = self.board()
        root = Path(os.environ['HMB_RUNTIME_ROOT'])
        candidate = root / ('c' * 32)
        candidate.mkdir(parents=True)
        (candidate / 'payload').write_text('incomplete installation', encoding="utf-8", newline="\n")
        self._age_runtime_entry(candidate)
        (board.directory / 'runtime-retention.json').write_text(json.dumps({
            'current': 'a' * 32, 'previous': 'b' * 32}), encoding="utf-8", newline="\n")
        real_remove = private_dirs.remove_tree
        observed = []
        def remove(tomb):
            lock_path = root / storage.INSTALL_LOCK
            fd = os.open(lock_path, os.O_RDWR)
            try:
                with self.assertRaises(BlockingIOError):
                    locking.lock(fd, blocking=False)
                observed.append(tomb)
                return real_remove(tomb)
            finally:
                os.close(fd)
        with mock.patch.object(storage, 'process_inventory', return_value=([], [], True)), \
             mock.patch.object(storage, 'runtime_usage', return_value=[]), \
             mock.patch.object(private_dirs, 'remove_tree', side_effect=remove):
            result = storage.prune_old_runtimes(board.store)
        self.assertEqual(len(observed), 1)
        self.assertEqual([row['path'] for row in result['removed']], [str(candidate)])
        self.assertFalse(candidate.exists())
        self.assertEqual(list(root.iterdir()), [root / storage.INSTALL_LOCK])

    def test_all_runtime_removal_waits_for_the_root_installation_lock(self):
        board = self.board()
        root = Path(os.environ['HMB_RUNTIME_ROOT'])
        build = root / '.build-abandoned'
        build.mkdir(parents=True)
        (build / 'payload').write_text('unfinished build', encoding="utf-8", newline="\n")
        self._age_runtime_entry(build)
        (board.directory / 'runtime-retention.json').write_text(json.dumps({
            'current': 'a' * 32, 'previous': 'b' * 32}), encoding="utf-8", newline="\n")
        lock_path = root / storage.INSTALL_LOCK
        lock_path.touch(mode=0o600)
        self._age_runtime_entry(lock_path)
        fd = os.open(lock_path, os.O_RDWR)
        with mock.patch.object(storage, 'process_inventory', return_value=([], [], True)), \
             mock.patch.object(storage, 'runtime_usage', return_value=[]):
            try:
                locking.lock(fd, blocking=False)
                result = storage.prune_old_runtimes(board.store)
                self.assertTrue(build.is_dir())
                row = next(row for row in result['skipped'] if row['path'] == str(build))
                self.assertIn('runtime-installation-active', row['reasons'])
            finally:
                os.close(fd)
            result = storage.prune_old_runtimes(board.store)
        self.assertEqual([row['path'] for row in result['removed']], [str(build)])
        self.assertEqual(list(root.iterdir()), [lock_path])

    def _runtime_plan(self, board):
        root = Path(os.environ['HMB_RUNTIME_ROOT'])
        root.mkdir()
        candidate = root / 'expired-runtime'
        candidate.mkdir()
        (candidate / 'READY.json').write_text('{}', encoding="utf-8", newline="\n")
        (candidate / 'payload').write_text('runtime payload', encoding="utf-8", newline="\n")
        (board.directory / 'runtime-retention.json').write_text(json.dumps({'current': 'current', 'previous': 'previous'}), encoding="utf-8", newline="\n")
        patches = (mock.patch('hey_my_buddy.blackboard.tasks.storage.process_inventory', return_value=([], [], True)),
                   mock.patch('hey_my_buddy.blackboard.tasks.storage.runtime_usage', return_value=[]),
                   mock.patch('hey_my_buddy.blackboard.tasks.storage.is_ready', return_value=True))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        planned = board.call('storage_plan', {})
        row = next(row for row in planned['candidates'] if row['path'] == str(candidate))
        self.assertTrue(row['eligible'])
        return candidate, planned, row

    def test_runtime_apply_refuses_an_installer_that_started_after_the_plan(self):
        board = self.board()
        candidate, planned, _ = self._runtime_plan(board)
        lock_path = candidate.parent / storage.INSTALL_LOCK
        with storage.installation_lock(lock_path):
            result = board.call('storage_apply', {
                'planId': planned['planId'], 'commandId': 'installer-won', 'confirm': True})
        self.assertEqual(result['removed'], [])
        self.assertTrue(candidate.is_dir())
        skipped = next(row for row in result['skipped'] if row['path'] == str(candidate))
        self.assertIn('runtime-installation-active', skipped['reasons'])
        self.assertTrue(lock_path.is_file())

    def test_private_state_cannot_prune_the_default_states_runtime_inventory(self):
        board = self.board()
        shared = self.directory / 'shared-default-runtime'
        previous = shared / 'retained-by-another-state'
        previous.mkdir(parents=True)
        (previous / 'READY.json').write_text('{}', encoding="utf-8", newline="\n")
        (board.directory / 'runtime-retention.json').write_text(json.dumps({'current': 'test-current', 'previous': 'test-previous'}), encoding="utf-8", newline="\n")
        with mock.patch.dict(os.environ, {'HMB_RUNTIME_ROOT': str(shared)}), \
             mock.patch('hey_my_buddy.blackboard.tasks.storage.DEFAULT_RUNTIME_ROOT', shared), \
             mock.patch('hey_my_buddy.home.default_state_dir', return_value=self.directory / 'daily-state'), \
             mock.patch('hey_my_buddy.blackboard.tasks.storage.process_inventory', return_value=([], [], True)), \
             mock.patch('hey_my_buddy.blackboard.tasks.storage.runtime_usage', return_value=[]), \
             mock.patch('hey_my_buddy.blackboard.tasks.storage.is_ready', return_value=True):
            result = storage.prune_old_runtimes(board.store)
        self.assertTrue(previous.is_dir())
        self.assertEqual(result['removedBytes'], 0)

    def setUp(self):
        super().setUp()
        self.env = mock.patch.dict(os.environ, {'HMB_RUNTIME_ROOT':str((self.directory / 'runtime').resolve())})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_legacy_harness_layout_and_durable_state_are_not_reclaimed(self):
        board = self.board()
        previous_board = board.directory / 'backups/current/board.sqlite3.gz'
        previous_board.parent.mkdir(parents=True)
        previous_board.write_bytes(b'previous board')
        legacy = [board.directory / 'harnesses' / adapter / 'unknown'
                  for adapter in ('zcode', 'codex')]
        for root in legacy:
            root.mkdir(parents=True)
            (root / 'sessions.sqlite').write_bytes(b'protected')
        with mock.patch('hey_my_buddy.blackboard.tasks.storage.process_inventory', return_value=([], [], True)):
            planned = board.call('storage_plan', {})
            backup_row = next(row for row in planned['categories'] if row['id'] == 'backup')
            self.assertEqual(backup_row, {
                'id': 'backup', 'bytes': previous_board.stat().st_size, 'reclaimableBytes': 0,
                'count': 1, 'eligibleCount': 0, 'reasons': ['current-backup'],
            })
            self.assertEqual(backup_row['bytes'], previous_board.stat().st_size)
            self.assertEqual(backup_row['reclaimableBytes'], 0)
            self.assertFalse(any(row['id'] == 'zcode' for row in planned['categories']))
            self.assertFalse(any(Path(row['path']) in legacy for row in planned['candidates']))
            params = {'planId':planned['planId'], 'commandId':'apply-once', 'confirm':True}
            result = board.call('storage_apply', params)
            self.assertEqual(result['removedBytes'], 0)
            self.assertTrue(all((root / 'sessions.sqlite').exists() for root in legacy))
            self.assertEqual(previous_board.read_bytes(), b'previous board')
            self.assertEqual(board.call('storage_apply', params), result)

    def test_archived_upgrade_evidence_stays_out_of_storage_plan_and_apply(self):
        board = self.board()
        archive = board.directory / 'archives' / 'schema-18'
        archive.mkdir(parents=True)
        evidence = archive / 'board.sqlite3'
        evidence.write_bytes(b'archived board evidence')
        with mock.patch('hey_my_buddy.blackboard.tasks.storage.process_inventory', return_value=([], [], True)):
            planned = board.call('storage_plan', {})
            self.assertFalse(any(Path(row['path']) == archive or
                                 Path(row['path']).is_relative_to(archive) or
                                 archive.is_relative_to(Path(row['path']))
                                 for row in planned['candidates']))
            board.call('storage_apply', {'planId': planned['planId'],
                                         'commandId': 'retain-archive-evidence', 'confirm': True})
        self.assertEqual(evidence.read_bytes(), b'archived board evidence')

    def test_confirmation_expiry_and_command_binding(self):
        board = self.board()
        with mock.patch('hey_my_buddy.blackboard.tasks.storage.process_inventory', return_value=([], [], True)):
            first = board.call('storage_plan', {})
            with self.assertRaises(BoardError) as caught:
                board.call('storage_apply', {'planId':first['planId'], 'commandId':'x'})
            self.assertEqual(caught.exception.code, 'INVALID_ARGUMENT')
            self.assertEqual(caught.exception.details['field'], 'confirm')
            board.call('storage_apply', {'planId':first['planId'], 'commandId':'x', 'confirm':True})
            second = board.call('storage_plan', {})
            with self.assertRaises(BoardError) as caught:
                board.call('storage_apply', {'planId':second['planId'], 'commandId':'x', 'confirm':True})
            self.assertEqual(caught.exception.code, 'CONFLICT')
            path = board.directory / 'storage' / (second['planId'] + '.json')
            data = json.loads(path.read_text(encoding="utf-8"));data['expiresAt']='2000-01-01T00:00:00+00:00';path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
            with self.assertRaises(BoardError) as caught:
                board.call('storage_apply', {'planId':second['planId'], 'commandId':'expired', 'confirm':True})
            self.assertEqual(caught.exception.code, 'PLAN_EXPIRED')

    def test_inventory_does_not_follow_a_link_and_reports_current_previous(self):
        board = self.board()
        root = Path(os.environ['HMB_RUNTIME_ROOT']);root.mkdir()
        older = 'e' * 32
        for name in ('current','previous',older):
            target=root/name;target.mkdir()
            (target/'READY.json').write_text(json.dumps({
                'state': 'READY', 'contentId': name, 'format': 0,
                'runtimeRoot': str(root), 'python': str(target / 'venv/bin/python'),
            }), encoding="utf-8", newline="\n")
        (board.directory/'runtime-retention.json').write_text(json.dumps({'current':'current','previous':'previous'}), encoding="utf-8", newline="\n")
        with mock.patch('hey_my_buddy.blackboard.tasks.storage.process_inventory', return_value=([], [], True)), mock.patch('hey_my_buddy.blackboard.tasks.storage.runtime_usage', return_value=['runtime-in-use']):
            planned=board.call('storage_plan', {})
        rows=[r for r in planned['candidates'] if r['category']=='runtimes']
        self.assertEqual(len(rows),3)
        self.assertTrue(all(not r['eligible'] for r in rows))
        self.assertIn('runtime-identity-unproven', next(r for r in rows if Path(r['path']).name == older)['reasons'])

    def test_pruning_reports_bad_entries_and_keeps_older_ready_format(self):
        board = self.board()
        root = Path(os.environ['HMB_RUNTIME_ROOT'])
        root.mkdir()
        older = root / ('a' * 32)
        older.mkdir()
        (older / 'READY.json').write_text(json.dumps({
            'state': 'READY', 'contentId': older.name, 'format': 0,
            'runtimeRoot': str(root), 'python': str(older / 'venv/bin/python'),
        }), encoding="utf-8", newline="\n")
        (older / 'payload').write_bytes(b'old runtime')
        active, unknown = 'b' * 32, 'c' * 32
        for name in ('current', 'previous', active, unknown, 'incomplete'):
            candidate = root / name
            candidate.mkdir()
            if name != 'incomplete':
                (candidate / 'READY.json').write_text(json.dumps({
                    'state': 'READY', 'contentId': name, 'format': 0,
                    'runtimeRoot': str(root), 'python': str(candidate / 'venv/bin/python'),
                }), encoding="utf-8", newline="\n")
        (root / 'install.lock').write_text('lock', encoding="utf-8", newline="\n")
        (root / 'linked').symlink_to(older, target_is_directory=True)
        corrupt = root / 'corrupt-marker'
        corrupt.mkdir()
        (corrupt / 'READY.json').write_bytes(b'\xff')
        nonregular = root / 'nonregular-marker'
        (nonregular / 'READY.json').mkdir(parents=True)
        false_identity = root / ('d' * 32)
        false_identity.mkdir()
        (false_identity / 'READY.json').write_text(json.dumps({
            'state': 'READY', 'contentId': false_identity.name, 'format': 0,
            'runtimeRoot': str(root), 'python': str(self.directory / 'outside-python'),
        }), encoding="utf-8", newline="\n")
        (board.directory / 'runtime-retention.json').write_text(json.dumps({
            'current': 'current', 'previous': 'previous',
        }), encoding="utf-8", newline="\n")
        with mock.patch('hey_my_buddy.blackboard.tasks.storage.process_inventory', return_value=([], [], True)), \
             mock.patch('hey_my_buddy.blackboard.tasks.storage.runtime_usage', side_effect=lambda path, *_, **kwargs: (
                 ['runtime-in-use'] if path.name == active else
                 ['process-inspection-unavailable'] if path.name == unknown else [])):
            result = storage.prune_old_runtimes(board.store)
        self.assertTrue(result['complete'])
        self.assertEqual(result['removed'], [])
        self.assertEqual(result['removedBytes'], 0)
        self.assertTrue(older.exists())
        skipped = {Path(row['path']).name: row['reasons'] for row in result['skipped']}
        self.assertIn('runtime-identity-unproven', skipped[older.name])
        self.assertIn('retained-runtime', skipped['current'])
        self.assertIn('retained-runtime', skipped['previous'])
        self.assertIn('runtime-identity-unproven', skipped[active])
        self.assertIn('runtime-identity-unproven', skipped[unknown])
        self.assertIn('runtime-identity-unproven', skipped['incomplete'])
        self.assertIn('runtime-format-unsupported', skipped['install.lock'])
        self.assertIn('linked-path', skipped['linked'])
        self.assertIn('runtime-identity-unproven', skipped['corrupt-marker'])
        self.assertIn('runtime-format-unsupported', skipped['nonregular-marker'])
        self.assertIn('runtime-identity-unproven', skipped[false_identity.name])
        self.assertEqual(len(result['removed']), 0)
        self.assertEqual(len(result['skipped']), 11)

    def test_linked_legacy_native_ancestor_is_ignored(self):
        board=self.board()
        outside=self.directory/'outside-native';outside.mkdir();sentinel=outside/'sessions.sqlite';sentinel.write_bytes(b'outside')
        (board.directory/'harnesses').mkdir()
        (board.directory/'harnesses/zcode').symlink_to(outside, target_is_directory=True)
        with mock.patch('hey_my_buddy.blackboard.tasks.storage.process_inventory', return_value=([],[],True)):
            planned=board.call('storage_plan',{})
            self.assertFalse(any(Path(row['path']) == board.directory/'harnesses/zcode'
                                 for row in planned['candidates']))
            board.call('storage_apply',{'planId':planned['planId'],'commandId':'linked-no-delete','confirm':True})
        self.assertEqual(sentinel.read_bytes(),b'outside')

    def test_codex_user_sessions_are_not_inventory_or_micro_task_removal_targets(self):
        from hey_my_buddy.buddy.harnesses.codex.native_run import session_facts
        board = self.board()
        user_home = self.directory / 'user-home' / '.codex'
        user_home.mkdir(parents=True)
        session = user_home / 'rollout.jsonl'
        session.write_bytes(b'user-owned native session')
        native = private_dirs.ensure_private_dir(private_dirs.native_root(board.directory, 'codex', 'fixture-task'))
        # Even a link left in blackboard-owned storage does not grant ownership
        # of the user store. Inventory never follows it, removal unlinks it.
        (native / 'native-user-store').symlink_to(user_home, target_is_directory=True)
        facts = session_facts(native, 'thread-1')
        self.assertEqual((facts['storageScope'], facts['storageOwner']),
                         ('harness-user-store', 'harness-user-store'))
        with mock.patch('hey_my_buddy.blackboard.tasks.storage.process_inventory', return_value=([], [], True)):
            candidates = storage.inspect(board.store)['candidates']
        self.assertFalse(any(Path(row['path']).is_relative_to(user_home) for row in candidates))
        private = next(row for row in candidates if row.get('adapter') == 'codex')
        self.assertEqual(private['bytes'], 0)
        self.assertFalse(private['eligible'])
        private_dirs.remove_tree(private_dirs.micro_task_root(board.directory, 'codex', 'fixture-task'))
        self.assertEqual(session.read_bytes(), b'user-owned native session')

    def test_native_roots_without_an_owner_remain_visible_and_protected(self):
        board = self.board()
        state = board.directory.resolve()
        for adapter in ('codex', 'claude', 'dsh', 'zcode'):
            root = private_dirs.ensure_private_dir(private_dirs.native_root(state, adapter, 'unknown-micro-task'))
            (root / 'session.json').write_text('retained', encoding="utf-8", newline="\n")
        with mock.patch('hey_my_buddy.blackboard.tasks.storage.process_inventory', return_value=([], [], True)):
            planned = board.call('storage_plan', {})
            micro_tasks = [row for row in planned['candidates'] if row['category'] == 'harnesses']
            self.assertEqual({row['adapter'] for row in micro_tasks}, {'codex', 'claude', 'dsh', 'zcode'})
            self.assertTrue(all(row['reasons'] == ['owner-unproven'] and not row['eligible'] for row in micro_tasks))
            board.call('storage_apply', {'planId':planned['planId'], 'commandId':'protected-micro-tasks', 'confirm':True})

    def test_storage_lock_plan_receipt_and_save_reject_links_without_touching_targets(self):
        board = self.board()
        outside = self.directory / 'outside-record'
        outside.write_text('{"sentinel":"untouched"}', encoding="utf-8", newline="\n")
        storage_root = board.directory / 'storage'
        storage_root.mkdir()
        (storage_root / '.lock').symlink_to(outside)
        with self.assertRaises(BoardError) as caught:
            board.call('storage_plan', {})
        self.assertEqual(caught.exception.code, 'STORAGE_UNSAFE')
        (storage_root / '.lock').unlink()
        with mock.patch('hey_my_buddy.blackboard.tasks.storage.process_inventory', return_value=([], [], True)):
            planned = board.call('storage_plan', {})
        params = {'planId': planned['planId'], 'commandId': 'linked-receipt', 'confirm': True}
        receipt = storage_root / ('receipt-' + hashlib.sha256(b'linked-receipt').hexdigest() + '.json')
        receipt.symlink_to(outside)
        with self.assertRaises(BoardError) as caught:
            board.call('storage_apply', params)
        self.assertEqual(caught.exception.code, 'STORAGE_UNSAFE')
        receipt.unlink()
        plan_path = storage_root / (planned['planId'] + '.json')
        plan_path.unlink()
        plan_path.symlink_to(outside)
        with self.assertRaises(BoardError) as caught:
            board.call('storage_apply', params)
        self.assertEqual(caught.exception.code, 'STORAGE_UNSAFE')
        plan_path.unlink()
        receipt.symlink_to(outside)
        storage._save_receipt(receipt, {'planId': planned['planId']})
        self.assertFalse(receipt.is_symlink())
        self.assertEqual(outside.read_text(encoding="utf-8"), '{"sentinel":"untouched"}')

    def test_pending_journal_must_rebind_eligible_plan_and_fixed_tomb(self):
        board = self.board()
        candidate, planned, row = self._runtime_plan(board)
        outside = self.directory / 'outside-delete-target'
        outside.mkdir()
        sentinel = outside / 'sentinel'
        sentinel.write_text('preserved', encoding="utf-8", newline="\n")
        params = {'planId': planned['planId'], 'commandId': 'forged-pending', 'confirm': True}
        receipt = board.directory / 'storage' / ('receipt-' + hashlib.sha256(b'forged-pending').hexdigest() + '.json')
        identity = candidate.lstat()
        valid = {'id': row['id'], 'path': row['path'], 'fingerprint': row['fingerprint'], 'bytes': row['bytes'],
                 'tomb': str(candidate.with_name('.reclaim-' + planned['planId'] + '-' + candidate.name)),
                 'device': identity.st_dev, 'inode': identity.st_ino}
        base = {'planId': planned['planId'], 'removedBytes': 0, 'removed': [], 'skipped': [], 'complete': False}
        for corrupted in ({**valid, 'path': str(outside)},
                          {**valid, 'tomb': str(outside)},
                          {**valid, 'fingerprint': 'forged'},
                          {**valid, 'id': 'forged'},
                          {**valid, 'bytes': row['bytes'] + 1}):
            receipt.write_text(json.dumps({**base, 'pending': corrupted}), encoding="utf-8", newline="\n")
            with self.assertRaises(BoardError) as caught:
                board.call('storage_apply', params)
            self.assertEqual(caught.exception.code, 'STORAGE_UNSAFE')
            self.assertTrue(candidate.exists())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), 'preserved')
        receipt.write_text(json.dumps({**base, 'pending': valid}), encoding="utf-8", newline="\n")
        plan_path = board.directory / 'storage' / (planned['planId'] + '.json')
        for update in ({'eligible': False}, {'category': 'durable'}, {'category': 'harnesses'}):
            altered = json.loads(json.dumps(planned))
            next(item for item in altered['candidates'] if item['id'] == row['id']).update(update)
            plan_path.write_text(json.dumps(altered), encoding="utf-8", newline="\n")
            with self.assertRaises(BoardError) as caught:
                board.call('storage_apply', params)
            self.assertEqual(caught.exception.code, 'STORAGE_UNSAFE')
            self.assertTrue(candidate.exists())
        plan_path.write_text(json.dumps(planned), encoding="utf-8", newline="\n")
        receipt.write_text(json.dumps({**base, 'planId': 'stg-' + 'f' * 32, 'pending': valid}), encoding="utf-8", newline="\n")
        with self.assertRaises(BoardError) as caught:
            board.call('storage_apply', params)
        self.assertEqual(caught.exception.code, 'CONFLICT')
        self.assertTrue(candidate.exists())

    def test_linked_complete_and_pending_receipts_never_read_their_journals(self):
        board = self.board()
        candidate, planned, row = self._runtime_plan(board)
        outside = self.directory / 'external-receipt'
        receipt = board.directory / 'storage' / ('receipt-' + hashlib.sha256(b'linked-journal').hexdigest() + '.json')
        receipt.symlink_to(outside)
        for complete in (True, False):
            with self.subTest(complete=complete):
                value = {'planId': planned['planId'], 'complete': complete, 'removedBytes': 0,
                         'removed': [], 'skipped': []}
                if not complete:
                    value['pending'] = {**row, 'tomb': str(self.directory / 'external-delete')}
                encoded = json.dumps(value)
                outside.write_text(encoded, encoding="utf-8", newline="\n")
                with mock.patch('hey_my_buddy.blackboard.tasks.storage.json.load', side_effect=AssertionError('External journal was read')):
                    with self.assertRaises(BoardError) as caught:
                        board.call('storage_apply', {'planId': planned['planId'], 'commandId': 'linked-journal', 'confirm': True})
                self.assertEqual(caught.exception.code, 'STORAGE_UNSAFE')
                self.assertTrue(candidate.exists())
                self.assertEqual(outside.read_text(encoding="utf-8"), encoded)

    def test_pending_tomb_cannot_redirect_deletion_after_live_name_is_absent(self):
        board = self.board()
        candidate, planned, row = self._runtime_plan(board)
        candidate.rename(candidate.with_name('parked-candidate'))
        outside = self.directory / 'external-tomb-target'
        outside.mkdir()
        sentinel = outside / 'sentinel'
        sentinel.write_text('keep outside', encoding="utf-8", newline="\n")
        receipt = board.directory / 'storage' / ('receipt-' + hashlib.sha256(b'outside-tomb').hexdigest() + '.json')
        receipt.write_text(json.dumps({'planId': planned['planId'], 'complete': False,
            'removedBytes': 0, 'removed': [], 'skipped': [],
            'pending': {key: row[key] for key in ('id', 'path', 'fingerprint', 'bytes')} | {'tomb': str(outside)}}), encoding="utf-8", newline="\n")
        with self.assertRaises(BoardError) as caught:
            board.call('storage_apply', {'planId': planned['planId'], 'commandId': 'outside-tomb', 'confirm': True})
        self.assertEqual(caught.exception.code, 'STORAGE_UNSAFE')
        self.assertEqual(sentinel.read_text(encoding="utf-8"), 'keep outside')

    def test_linked_storage_root_allows_plan_and_receipt(self):
        board = self.board()
        redirect = self.directory / 'storage-target'
        redirect.mkdir()
        (board.directory / 'storage').symlink_to(redirect, target_is_directory=True)
        with mock.patch.object(storage, 'process_inventory', return_value=([], [], True)):
            planned = board.call('storage_plan', {})
            result = board.call('storage_apply', {'planId': planned['planId'],
                                                  'commandId': 'linked-storage-root', 'confirm': True})
        self.assertTrue(result['complete'])
        self.assertTrue((redirect / (planned['planId'] + '.json')).is_file())
        self.assertTrue((redirect / ('receipt-' + hashlib.sha256(b'linked-storage-root').hexdigest() + '.json')).is_file())

    def test_pending_removal_replays_after_plan_expiry_and_partial_tomb_cleanup(self):
        board = self.board()
        candidate, planned, _ = self._runtime_plan(board)
        params = {'planId': planned['planId'], 'commandId': 'replay-pending', 'confirm': True}
        real_remove = private_dirs.remove_tree
        with mock.patch('hey_my_buddy.blackboard.tasks.storage.private_dirs.remove_tree', side_effect=OSError('interrupted')):
            with self.assertRaises(BoardError) as caught:
                board.call('storage_apply', params)
        self.assertEqual(caught.exception.code, 'STORAGE_INCOMPLETE')
        tomb = candidate.with_name('.reclaim-' + planned['planId'] + '-' + candidate.name)
        self.assertTrue(tomb.exists())
        (tomb / 'payload').unlink()
        plan_path = board.directory / 'storage' / (planned['planId'] + '.json')
        value = json.loads(plan_path.read_text(encoding="utf-8"))
        value['expiresAt'] = '2000-01-01T00:00:00+00:00'
        plan_path.write_text(json.dumps(value), encoding="utf-8", newline="\n")
        with mock.patch('hey_my_buddy.blackboard.tasks.storage.private_dirs.remove_tree', wraps=real_remove):
            result = board.call('storage_apply', params)
        self.assertTrue(result['complete'])
        self.assertEqual(len(result['removed']), 1)
        self.assertFalse(tomb.exists())

    def test_pending_receipt_requires_device_and_inode_before_deleting_tomb(self):
        board = self.board()
        candidate, planned, row = self._runtime_plan(board)
        tomb = candidate.with_name('.reclaim-' + planned['planId'] + '-' + candidate.name)
        candidate.rename(tomb)
        params = {'planId': planned['planId'], 'commandId': 'legacy-pending', 'confirm': True}
        receipt = board.directory / 'storage' / ('receipt-' + hashlib.sha256(b'legacy-pending').hexdigest() + '.json')
        pending = {'id': row['id'], 'path': row['path'], 'tomb': str(tomb),
                   'bytes': row['bytes'], 'fingerprint': row['fingerprint']}
        identity = tomb.lstat()
        plan_path = board.directory / 'storage' / (planned['planId'] + '.json')
        value = json.loads(plan_path.read_text(encoding="utf-8"))
        value['expiresAt'] = '2000-01-01T00:00:00+00:00'
        plan_path.write_text(json.dumps(value), encoding="utf-8", newline="\n")
        for incomplete in (pending, {**pending, 'device': identity.st_dev},
                           {**pending, 'inode': identity.st_ino}):
            receipt.write_text(json.dumps({'planId': planned['planId'], 'removedBytes': 0, 'removed': [],
                                           'skipped': [], 'complete': False, 'pending': incomplete}),
                               encoding='utf-8', newline='\n')
            with self.assertRaises(BoardError) as caught:
                board.call('storage_apply', params)
            self.assertEqual(caught.exception.code, 'STORAGE_UNSAFE')
            self.assertTrue(tomb.exists())

    def test_replaced_pending_tomb_is_not_deleted(self):
        board = self.board()
        candidate, planned, _ = self._runtime_plan(board)
        params = {'planId': planned['planId'], 'commandId': 'replaced-tomb', 'confirm': True}
        with mock.patch('hey_my_buddy.blackboard.tasks.storage.private_dirs.remove_tree', side_effect=OSError('interrupted')):
            with self.assertRaises(BoardError) as caught:
                board.call('storage_apply', params)
        self.assertEqual(caught.exception.code, 'STORAGE_INCOMPLETE')
        tomb = candidate.with_name('.reclaim-' + planned['planId'] + '-' + candidate.name)
        tomb.rename(tomb.with_name('parked-original'))
        tomb.mkdir()
        sentinel = tomb / 'replacement-sentinel'
        sentinel.write_text('retain replacement', encoding="utf-8", newline="\n")
        with self.assertRaises(BoardError) as caught:
            board.call('storage_apply', params)
        self.assertEqual(caught.exception.code, 'STORAGE_CHANGED')
        self.assertEqual(sentinel.read_text(encoding="utf-8"), 'retain replacement')

    def test_linked_runtime_and_ready_path_are_protected_before_ready_read(self):
        board = self.board()
        root = Path(os.environ['HMB_RUNTIME_ROOT'])
        root.mkdir()
        outside = self.directory / 'outside-ready'
        outside.mkdir()
        (outside / 'READY.json').write_text('outside', encoding="utf-8", newline="\n")
        (root / 'linked-runtime').symlink_to(outside, target_is_directory=True)
        local = root / 'local-runtime'
        local.mkdir()
        (local / 'READY.json').symlink_to(outside / 'READY.json')
        with mock.patch('hey_my_buddy.blackboard.tasks.storage.process_inventory', return_value=([], [], True)), \
             mock.patch('hey_my_buddy.blackboard.tasks.storage.is_ready', side_effect=AssertionError('external READY was read')) as ready:
            planned = board.call('storage_plan', {})
        ready.assert_not_called()
        rows = [row for row in planned['candidates'] if row['category'] == 'runtimes']
        self.assertEqual({Path(row['path']).name for row in rows}, {'linked-runtime', 'local-runtime'})
        reasons = {Path(row['path']).name: row['reasons'] for row in rows}
        self.assertIn('linked-path', reasons['linked-runtime'])
        self.assertIn('runtime-format-unsupported', reasons['local-runtime'])
        self.assertNotIn('linked-path', reasons['local-runtime'])
        self.assertTrue(all(not row['eligible'] for row in rows))

    def test_linked_runtime_ancestor_does_not_block_real_runtime_leaf(self):
        board = self.board()
        actual_parent = self.directory / 'actual-parent'
        actual_parent.mkdir()
        linked_parent = self.directory / 'linked-parent'
        linked_parent.symlink_to(actual_parent, target_is_directory=True)
        root = linked_parent / 'runtime'
        root.mkdir()
        candidate = root / ('c' * 32)
        candidate.mkdir()
        (candidate / 'payload').write_bytes(b'incomplete installation')
        self._age_runtime_entry(candidate)
        (board.directory / 'runtime-retention.json').write_text(json.dumps({
            'current': 'a' * 32, 'previous': 'b' * 32}), encoding='utf-8', newline='\n')
        with mock.patch.dict(os.environ, {'HMB_RUNTIME_ROOT': str(root)}), \
             mock.patch.object(storage, 'process_inventory', return_value=([], [], True)), \
             mock.patch.object(storage, 'runtime_usage', return_value=[]):
            planned = board.call('storage_plan', {})
        row = next(row for row in planned['candidates'] if row['path'] == str(candidate))
        self.assertTrue(row['eligible'])
        self.assertNotIn('linked-path', row['reasons'])

    def test_reparse_runtime_and_ready_are_protected_without_reading_ready(self):
        board = self.board()
        root = Path(os.environ['HMB_RUNTIME_ROOT']).resolve()
        root.mkdir()
        candidate = root / 'reparse-runtime'
        candidate.mkdir()
        ready_path = candidate / 'READY.json'
        ready_path.write_text('retained READY', encoding="utf-8", newline="\n")
        original = Path.lstat
        for marked in (candidate, ready_path):
            with self.subTest(marked=marked):
                def reparse(path, *args, **kwargs):
                    value = original(path, *args, **kwargs)
                    if private_dirs._absolute(path) == marked:
                        return SimpleNamespace(st_mode=value.st_mode, st_file_attributes=0x400,
                                               st_ino=value.st_ino, st_size=value.st_size,
                                               st_mtime_ns=value.st_mtime_ns, st_dev=value.st_dev)
                    return value
                with mock.patch.object(Path, 'lstat', reparse), \
                     mock.patch('hey_my_buddy.blackboard.tasks.storage.process_inventory', return_value=([], [], True)), \
                     mock.patch('hey_my_buddy.blackboard.tasks.storage.is_ready', side_effect=AssertionError('Reparse READY was read')) as ready:
                    planned = board.call('storage_plan', {})
                ready.assert_not_called()
                row = next(row for row in planned['candidates'] if Path(row['path']).name == candidate.name)
                self.assertFalse(row['eligible'])
                self.assertIn('linked-path' if marked == candidate else 'runtime-format-unsupported', row['reasons'])
        self.assertEqual(ready_path.read_text(encoding="utf-8"), 'retained READY')


class ProcessInventoryServiceTests(BoardTestCase):
    """Literal argv fixtures identify services independently of the entry table."""

    def test_real_inventory_recognizes_current_service_modules(self):
        state = self.directory / 'state'
        state.mkdir()
        foreign = self.directory / '另一个 board'
        foreign.mkdir()
        runtime = self.directory / '路径 with spaces' / 'runtime' / ('a' * 32)
        python = str(runtime / 'venv/bin/python')
        fixtures = [
            process(101, ['/usr/bin/python3', '-P', '-m', 'buddy.daemon', '--state-dir', str(foreign)]),
            process(102, ['/usr/bin/python3', '-m', 'buddy.worker.supervisor', '--worker-id', 'old-0', '--state-dir', str(foreign)]),
            process(103, [python, '-P', '-m', 'hey_my_buddy.cli.daemon'],
                    files=[foreign / 'board-owner.lock']),
            process(104, [python, '-m', 'hey_my_buddy.buddy.runtime.execution', '--startup',
                          str(foreign / 'local-node/attempts/attempt-key/files/execution-input.json')]),
            *[process(pid, ['/usr/bin/python3', '-m', module, '--state-dir', str(foreign)])
              for pid, module in enumerate([
                  'buddy.daemonization', 'xbuddy.daemon', 'hey_my_buddy.buddy.runtime.supervisord',
                  'hey_my_buddy.blackboard.service.daemonware', 'hey_my_buddy.buddy.runtime.executionish',
                  'buddy.client'], 201)],
        ]
        with processes(*fixtures):
            orphans, commands, known = storage.process_inventory(state)
        self.assertTrue(known)
        self.assertEqual({row['pid']: row for row in orphans}, {
            103: {'pid': 103, 'kind': 'daemon', 'stateDir': str(foreign), 'runtimeDir': str(runtime)},
            104: {'pid': 104, 'kind': 'execution', 'stateDir': str(foreign), 'runtimeDir': str(runtime)},
        })
        self.assertEqual(len(commands), 10)
        self.assertIn(f'/usr/bin/python3 -m buddy.daemonization --state-dir {foreign}', commands)

    def test_execution_startup_path_with_spaces_identifies_its_board(self):
        state = self.directory / 'observed board'
        state.mkdir()
        foreign = self.directory / '另一个 execution-start.json board'
        foreign.mkdir()
        execution = process(104, ['/usr/bin/python3', '-m', 'hey_my_buddy.buddy.runtime.execution',
                                  '--startup', str(foreign / 'local-node/attempts/attempt-key/files/execution-input.json')])
        with processes(execution):
            orphans, _, known = storage.process_inventory(state)
        execution.open_files.assert_not_called()
        self.assertTrue(known)
        self.assertEqual(orphans[0]['stateDir'], str(foreign))

    def test_an_argument_containing_module_syntax_is_not_a_service(self):
        fixture = process(104, ['python', '-c', 'print(" -m hey_my_buddy.blackboard.service.daemon")'])
        with processes(fixture):
            orphans, _, known = storage.process_inventory(self.directory)
        self.assertEqual(orphans, [])
        self.assertTrue(known)

    def test_unreadable_processes_keep_runtime_status_unknown(self):
        fixture = process(104, ['python'])
        fixture.cmdline.side_effect = observation.psutil.AccessDenied(104)
        with processes(fixture):
            _, commands, known = storage.process_inventory(self.directory)
        self.assertFalse(known)
        self.assertEqual(storage.runtime_usage(self.directory, commands, known),
                         ['process-inspection-unavailable'])

    def test_process_ended_before_opening_its_snapshot_entry_is_not_unknown(self):
        current = process(0)
        def lookup(pid=None):
            if pid is None:
                return current
            raise observation.psutil.NoSuchProcess(pid)
        with mock.patch.object(observation.psutil, 'pids', return_value=[104]), \
             mock.patch.object(observation.psutil, 'Process', side_effect=lookup):
            self.assertTrue(storage.process_inventory(self.directory)[2])

    def test_unreadable_service_files_keep_state_and_runtime_usage_unknown(self):
        fixture = process(104, ['python', '-m', 'hey_my_buddy.cli.daemon'])
        fixture.open_files.side_effect = storage.psutil.AccessDenied(104)
        with processes(fixture):
            orphans, _, known = storage.process_inventory(self.directory)
        self.assertFalse(known)
        self.assertIsNone(orphans[0]['stateDir'])

    def test_ended_service_is_not_an_orphan_or_runtime_user(self):
        for phase in ('cmdline', 'open_files'):
            for error in (storage.psutil.NoSuchProcess(104), storage.psutil.ZombieProcess(104)):
                with self.subTest(phase=phase, error=type(error).__name__):
                    fixture = process(104, ['python', '-m', 'hey_my_buddy.cli.daemon'])
                    getattr(fixture, phase).side_effect = error
                    with processes(fixture):
                        orphans, commands, known = storage.process_inventory(self.directory)
                    self.assertEqual(orphans, [])
                    self.assertEqual(commands, [])
                    self.assertTrue(known)

    @skipIf(os.name == 'nt', 'POSIX runtime absence proof; Windows remains unknown')
    def test_runtime_references_from_cwd_mappings_and_deleted_descriptors(self):
        runtime = self.directory / '运行时 with spaces'
        for channel in ('cwd', 'mappings', 'deleted-file', 'directory-fd'):
            with self.subTest(channel=channel):
                fixture = process(104, cwd=str(runtime) if channel == 'cwd' else '/',
                                  mappings=[runtime / 'library.so'] if channel == 'mappings' else [])
                opened = (f'p104\nn{runtime}/unlinked (deleted)\n' if channel == 'deleted-file' else
                          f'p104\nn{runtime}\n' if channel == 'directory-fd' else 'p104\n')
                linux = channel in ('cwd', 'mappings')
                with (processes(fixture),
                      mock.patch.object(observation.psutil, 'WINDOWS', False),
                      mock.patch.object(observation.psutil, 'LINUX', linux),
                      mock.patch.object(observation.psutil, 'MACOS', not linux),
                      proc_references() if linux else native_references(opened)):
                    self.assertEqual(storage.runtime_usage(runtime, [], True), ['runtime-in-use'])
                fixture.open_files.assert_not_called()  # Native descriptors are the one channel.

    @skipIf(os.name == 'nt', 'POSIX cwd and symbolic-link runtime observation')
    def test_runtime_with_linked_parent_is_in_use_by_a_real_process_cwd(self):
        parent = self.directory / 'real parent'
        (parent / 'runtime').mkdir(parents=True)
        alias = self.directory / 'linked parent'
        alias.symlink_to(parent, target_is_directory=True)
        child = subprocess.Popen(
            [sys.executable, '-c', 'import sys; print("ready", flush=True); sys.stdin.read()'],
            cwd=alias / 'runtime', stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline(), 'ready\n')
            self.assertEqual(storage.runtime_usage(alias / 'runtime', [], True), ['runtime-in-use'])
        finally:
            child.stdin.close()
            child.wait(timeout=10)
            child.stdout.close()

    @skipIf(os.name == 'nt', 'POSIX runtime absence proof; Windows remains unknown')
    def test_incomplete_path_observation_never_releases_a_runtime(self):
        for attribute in ('uids', 'status', 'create_time', 'name'):
            with self.subTest(attribute=attribute):
                fixture = process(104)
                getattr(fixture, attribute).side_effect = storage.psutil.AccessDenied(104)
                if attribute == 'name':
                    fixture.cwd.side_effect = storage.psutil.AccessDenied(104)
                linux = attribute != 'status'
                with (processes(fixture),
                      mock.patch.object(observation.psutil, 'WINDOWS', False),
                      mock.patch.object(observation.psutil, 'LINUX', linux),
                      mock.patch.object(observation.psutil, 'MACOS', not linux),
                      proc_references() if linux else native_references('')):
                    self.assertEqual(storage.runtime_usage(self.directory, [], True),
                                     ['process-inspection-unavailable'])

    @skipIf(os.name == 'nt', 'POSIX runtime absence proof; Windows remains unknown')
    def test_complete_unreferenced_runtime_and_incomplete_native_channels(self):
        for native, expected in ((SimpleNamespace(stdout='p104\n', stderr='', returncode=0), []),
                                 (SimpleNamespace(stdout='', stderr='permission denied', returncode=0),
                                  ['process-inspection-unavailable']),
                                 (SimpleNamespace(stdout='', stderr='', returncode=1),
                                  ['process-inspection-unavailable'])):
            with self.subTest(native=native), processes(process(104)), \
                 mock.patch.object(observation.psutil, 'WINDOWS', False), \
                 mock.patch.object(observation.psutil, 'LINUX', False), \
                 mock.patch.object(observation.psutil, 'MACOS', True), \
                 mock.patch.object(observation.shutil, 'which', return_value='lsof'), \
                 mock.patch.object(observation.subprocess, 'run', return_value=native):
                self.assertEqual(storage.runtime_usage(self.directory, [], True), expected)

class RoutingSnapshotStorageTests(BoardTestCase):
    def test_snapshot_namespaces_rounds_and_digest_are_isolated(self):
        from hey_my_buddy import private_files

        board = self.board()
        owner = "decision-fixture"
        value = {"task": "冻结输入"}
        for namespace, round in (("maintenance", None), ("profile", None), ("routing", 1), ("routing", 2)):
            with self.subTest(namespace=namespace, round=round):
                reference, created = private_files.publish_snapshot(board.directory, namespace, owner, value, round=round)
                self.assertTrue(created)
                self.assertEqual(private_files.publish_snapshot(board.directory, namespace, owner, value, round=round),
                                 (reference, False))
                self.assertEqual(private_files.read_snapshot(board.directory, namespace, owner, reference, round=round), value)
        root = private_dirs.snapshot_root(board.directory, "routing", owner, 1)
        publish_bytes(root / (reference["sha256"] + ".json"), b"{}")
        with self.assertRaises(BoardError) as caught:
            private_files.read_snapshot(board.directory, "routing", owner, reference, round=1)
        self.assertEqual(caught.exception.code, "ARTIFACT_MISMATCH")
        self.assertEqual(private_files.read_snapshot(board.directory, "routing", owner, reference, round=2), value)

    def test_routing_is_a_reclaimable_managed_runtime_directory(self):
        from hey_my_buddy import private_files

        board = self.board()
        _, created = private_files.publish_snapshot(board.directory, "routing", "orphan", {}, round=1)
        self.assertTrue(created)
        path = private_dirs.snapshot_root(board.directory, "routing", "orphan", 1)
        plan = board.call("storage_plan", {})
        candidate = next(item for item in plan["candidates"] if item["path"] == str(path))
        self.assertEqual((candidate["category"], candidate["eligible"]), ("routing", True))
        result = board.call("storage_apply", {"planId": plan["planId"], "commandId": "apply-routing", "confirm": True})
        self.assertIn(candidate["id"], {item["id"] for item in result["removed"]})
        self.assertFalse(path.exists())
