import importlib
import json
import os
import plistlib
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
TEST_CONFIG = {'host_key_sha256': 'SHA256:' + 'A' * 43}


class FakeLaunchctl:
    def __init__(self):
        self.calls = []
        self.loaded = False
        self.disabled = False
        self.fail_bootstrap = False
        self.bootout_delay = 0
        self.prints_before_unload = None

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        action = args[1]
        code = 0
        if action == 'print':
            if args[-1].count('/') > 1 and self.prints_before_unload is not None:
                if self.prints_before_unload == 0:
                    self.loaded = False
                    self.prints_before_unload = None
                else:
                    self.prints_before_unload -= 1
            code = 0 if self.loaded or args[-1].count('/') == 1 else 1
        elif action == 'enable':
            self.disabled = False
        elif action == 'disable':
            self.disabled = True
        elif action == 'bootstrap':
            code = int(self.disabled or self.fail_bootstrap)
            self.loaded = code == 0
        elif action == 'bootout':
            self.prints_before_unload = self.bootout_delay
        return subprocess.CompletedProcess(args, code, '', 'test launchctl failure' if code else '')


class LaunchAgentTests(unittest.TestCase):
    def setUp(self):
        with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
            self.macos = importlib.import_module('bh_macos')
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.root = home / 'working directory'
        self.root.mkdir()
        (self.root / 'bh-supervisor.py').touch()
        (self.root / 'bh-pass.txt').touch()
        self.launchctl = FakeLaunchctl()
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(Path, 'home', return_value=home))
        stack.enter_context(patch.object(os, 'getuid', return_value=501, create=True))
        stack.enter_context(patch.object(self.macos.importlib.util, 'find_spec', return_value=object()))
        stack.enter_context(patch.object(self.macos.subprocess, 'run', side_effect=self.launchctl))
        self.agent = self.macos.LaunchAgent(self.root)

    def test_install_uses_current_user_and_preserves_paths_with_spaces(self):
        self.agent.install(TEST_CONFIG)

        with self.agent.plist.open('rb') as file:
            payload = plistlib.load(file)
        self.assertEqual(payload['ProgramArguments'], [sys.executable, str(self.root / 'bh-supervisor.py')])
        self.assertEqual(payload['WorkingDirectory'], str(self.root))
        self.assertEqual(self.agent.plist.parent, Path.home() / 'Library' / 'LaunchAgents')
        self.assertNotIn('EnvironmentVariables', payload)
        self.assertIn(['/bin/launchctl', 'bootstrap', 'gui/501', str(self.agent.plist)], self.launchctl.calls)
        self.assertEqual(self.agent.state(), 'LOADED')

    def test_install_validates_key_before_touching_launchd(self):
        with self.assertRaisesRegex(ValueError, 'host_key_sha256'):
            self.agent.install({'host_key_sha256': ''})

        self.assertFalse(self.agent.plist.exists())
        self.assertEqual(self.launchctl.calls, [])

    def test_pause_and_resume_are_idempotent_and_use_the_same_service(self):
        self.agent.install(TEST_CONFIG)
        self.launchctl.bootout_delay = 2
        self.agent.pause()
        self.assertFalse(self.launchctl.loaded)
        self.agent.pause()
        self.assertEqual(self.agent.state(), 'PAUSED')
        self.assertTrue(self.launchctl.disabled)
        self.assertFalse(self.launchctl.loaded)

        self.agent.resume()
        self.agent.resume()
        self.assertEqual(self.agent.state(), 'LOADED')
        self.assertFalse(self.launchctl.disabled)
        actions = [args[1] for args in self.launchctl.calls]
        self.assertEqual(actions.count('bootout'), 1)
        self.assertEqual(actions.count('bootstrap'), 2)

    def test_install_reloads_changed_plist_after_the_old_agent_exits(self):
        self.agent.install(TEST_CONFIG)
        self.launchctl.bootout_delay = 2
        replacement_python = str(self.root / 'new python')
        with patch.object(sys, 'executable', replacement_python):
            self.agent.install(TEST_CONFIG)

        self.assertEqual(self.agent.state(), 'LOADED')
        actions = [args[1] for args in self.launchctl.calls]
        self.assertEqual(actions.count('bootout'), 1)
        self.assertEqual(actions.count('bootstrap'), 2)
        with self.agent.plist.open('rb') as file:
            self.assertEqual(plistlib.load(file)['ProgramArguments'][0], replacement_python)

    def test_pause_reports_timeout_while_preventing_restart(self):
        self.agent.install(TEST_CONFIG)
        self.launchctl.bootout_delay = 10
        with patch.object(self.macos.time, 'monotonic', side_effect=[0, 31]):
            with self.assertRaisesRegex(RuntimeError, '超时'):
                self.agent.pause()

        self.assertTrue(self.agent.pause_flag.is_file())
        self.assertTrue(self.launchctl.disabled)

    def test_failed_resume_retains_pause_and_can_be_retried(self):
        self.agent.install(TEST_CONFIG)
        self.agent.pause()
        self.launchctl.fail_bootstrap = True
        with self.assertRaisesRegex(RuntimeError, 'bootstrap'):
            self.agent.resume()

        self.assertTrue(self.launchctl.disabled)
        self.assertEqual(self.agent.state(), 'PAUSED')
        self.launchctl.fail_bootstrap = False
        self.agent.resume()
        self.assertEqual(self.agent.state(), 'LOADED')

    def test_cli_installs_and_reports_loaded_agent_on_macos(self):
        cli = self.root / 'bhctl.py'
        shutil.copyfile(SCRIPTS / 'bhctl.py', cli)
        (self.root / 'bh-config.json').write_text(json.dumps(TEST_CONFIG), encoding='utf-8')
        with patch.object(sys, 'platform', 'darwin'), patch('builtins.print') as display:
            commands = runpy.run_path(str(cli))
            with patch.object(sys, 'argv', [str(cli), 'install']):
                self.assertEqual(commands['main'](), 0)
            with patch.object(sys, 'argv', [str(cli), 'status']):
                self.assertEqual(commands['main'](), 0)

        display.assert_any_call('任务状态      : LOADED')


class WindowsControlRegression(unittest.TestCase):
    def test_existing_windows_resume_and_pause_call_task_scheduler(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cli = root / 'bhctl.py'
            shutil.copyfile(SCRIPTS / 'bhctl.py', cli)
            (root / 'bh-config.json').write_text(json.dumps({'task_name': 'TestTask'}), encoding='utf-8')
            (root / 'bh-session.log').write_text('需要短信验证码\n', encoding='utf-8')
            with patch.object(sys, 'platform', 'win32'), patch('time.sleep'), patch('builtins.print'):
                commands = runpy.run_path(str(cli))
                with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, b'', b'')) as run:
                    self.assertEqual(commands['cmd_resume'](), 0)
                    self.assertEqual(commands['cmd_pause'](), 0)

            self.assertEqual([call.args[0] for call in run.call_args_list], [
                ['schtasks', '/change', '/tn', 'TestTask', '/enable'],
                ['schtasks', '/run', '/tn', 'TestTask'],
                ['schtasks', '/change', '/tn', 'TestTask', '/disable'],
            ])
            self.assertTrue((root / 'bh-pause.flag').is_file())


if __name__ == '__main__':
    unittest.main()
