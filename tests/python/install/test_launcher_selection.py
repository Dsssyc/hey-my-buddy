"""Matching client selection and preserved operator settings, all private."""
import os
from unittest import mock
from hey_my_buddy.install import launcher, upgrade
from hey_my_buddy.errors import BoardError
from hey_my_buddy import private_dirs
from support import BoardTestCase

class LauncherSelectionTests(BoardTestCase):
    def test_current_pointer_selects_previous_client_and_preserves_scoped_credentials(self):
        root=(self.directory/'runtime').resolve();target=root/('a'*32);target.mkdir(parents=True)
        launcher.write_active_runtime(self.directory,target,{'HMB_MAX_CONCURRENT':'7'})
        clean={k:v for k,v in os.environ.items() if k not in ('HMB_RUNTIME','HMB_DEV_SOURCE')}
        with mock.patch.dict(os.environ,{**clean,'HMB_RUNTIME_ROOT':str(root),'HMB_AGENT_CREDENTIAL_FILE':'/private/attempt'},clear=True), mock.patch('hey_my_buddy.install.runtime.is_ready',return_value=True):
            self.assertEqual(launcher.selected_runtime(self.directory),target)
            self.assertEqual(launcher.runtime_environment(target)['HMB_AGENT_CREDENTIAL_FILE'],'/private/attempt')
        self.assertEqual(launcher.launch_defaults(self.directory)['HMB_MAX_CONCURRENT'],'7')
        with os.fdopen(private_dirs.open_regular_fd(self.directory/'active-runtime.json', os.O_RDONLY), 'rb') as stream:
            private_dirs.validate_private_fd(stream.fileno())

    def test_upgrade_environment_preserves_capacity_and_strips_retired_wait_capacity(self):
        launcher.write_private(self.directory/'upgrade.json',{'environment':{'HMB_MAX_CONCURRENT':'7','HMB_WAIT_CAPACITY':'32'}})
        with mock.patch.dict(os.environ,{'HMB_MAX_CONCURRENT':'8','HMB_WAIT_CAPACITY':'64'}):
            with mock.patch.object(upgrade.runtime, 'read_ready', return_value={'sourceCommit': 'f' * 40}):
                values=upgrade._environment(self.directory,self.directory/'target')
        self.assertEqual(values['HMB_MAX_CONCURRENT'],'7')
        self.assertNotIn('HMB_WAIT_CAPACITY',values)

    def test_pointer_outside_root_and_unknown_launch_settings_are_refused(self):
        root=(self.directory/'runtime').resolve();root.mkdir()
        launcher.write_active_runtime(self.directory,self.directory/'outside'/('b'*32))
        clean={k:v for k,v in os.environ.items() if k not in ('HMB_RUNTIME','HMB_DEV_SOURCE')}
        with mock.patch.dict(os.environ,{**clean,'HMB_RUNTIME_ROOT':str(root)},clear=True), mock.patch('hey_my_buddy.install.runtime.is_ready',return_value=True):
            with self.assertRaises(BoardError):launcher.selected_runtime(self.directory)
        for bad in ({'ARBITRARY_ENV': '1'}, {'HMB_WAIT_CAPACITY': '32'}):
            launcher.write_private(self.directory/'launch-settings.json',{'environment':bad})
            with self.assertRaises(BoardError):launcher.launch_defaults(self.directory)
        launcher.write_private(self.directory/'launch-settings.json',
                               {'environment':{'HMB_MAX_CONCURRENT':'5','HMB_WAIT_CAPACITY':'32'}})
        self.assertEqual(upgrade._read_upgrade_launch_defaults(self.directory),
                         {'HMB_MAX_CONCURRENT': '5', 'HMB_WAIT_CAPACITY': '32'})


class TargetEntryModuleTests(BoardTestCase):
    def write_entrypoints(self, target, daemon):
        path = target / 'src' / 'hey_my_buddy' / 'install' / 'entrypoints.py'
        path.parent.mkdir(parents=True)
        modules = {'client': 'hey_my_buddy.protocol.client', 'daemon': daemon,
                   'cli': 'hey_my_buddy.cli.main'}
        path.write_text(f"ENTRY_MODULES = {{'hey_my_buddy': {modules!r}}}\n", encoding='utf-8')
        return modules

    def test_entry_modules_address_the_target_runtime(self):
        for index, daemon in enumerate(('hey_my_buddy.blackboard.service.daemon', 'hey_my_buddy.cli.daemon')):
            target = self.directory / 'runtime' / (str(index) * 32)
            modules = self.write_entrypoints(target, daemon)
            self.assertEqual(launcher.entry_modules(target), modules)
        old = self.directory / 'runtime' / ('a' * 32)
        (old / 'src' / 'buddy').mkdir(parents=True)
        with self.assertRaises(BoardError) as caught:
            launcher.entry_modules(old)
        self.assertEqual(caught.exception.code, 'RUNTIME_LAYOUT_UNKNOWN')

    def test_the_launcher_execs_the_current_cli_module(self):
        target = self.directory / 'runtime' / ('f' * 32)
        self.write_entrypoints(target, 'hey_my_buddy.cli.daemon')
        with mock.patch.dict(os.environ, {'HMB_STATE_DIR': str(self.directory)}, clear=True), \
                mock.patch('hey_my_buddy.install.launcher.selected_runtime', return_value=target), \
                mock.patch('hey_my_buddy.install.launcher._exec_runtime', side_effect=SystemExit(0)) as execute:
            with self.assertRaises(SystemExit):
                launcher.main(['ping'])
        self.assertEqual(execute.call_args.args[1],
                         [str(upgrade.runtime.runtime_python(target)), '-P', '-m', 'hey_my_buddy.cli.main', 'ping'])
