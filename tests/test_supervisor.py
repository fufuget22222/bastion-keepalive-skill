import importlib.util
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, Mock, patch


REPO = Path(__file__).resolve().parents[1]


class TestSupervisor(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=REPO)
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.source = self.folder / 'bh-supervisor.py'
        self.source.write_bytes((REPO / 'scripts' / self.source.name).read_bytes())
        (self.folder / 'bh-config.json').write_text(
            '{"supervisor_stale_seconds": 120, "relaunch_backoff_seconds": 300}',
            encoding='utf-8',
        )
        (self.folder / 'bh-session.py').touch()
        (self.folder / 'bh-pass.txt').write_text('test-password', encoding='utf-8')
        self.lock = self.folder / 'bh-session.lock'
        self.pause = self.folder / 'bh-pause.flag'
        self.supervisor_pid = self.folder / 'bh-supervisor.pid'
        self.flock = Mock()
        self.locking = Mock()
        self.now = 1000
        self.handler = None

    def load(self, platform):
        executable = self.folder / ('pythonw.exe' if platform == 'win32' else 'python3')
        (self.folder / 'python.exe').touch()
        modules = {
            'fcntl': SimpleNamespace(flock=self.flock, LOCK_EX=2, LOCK_NB=4),
            'msvcrt': SimpleNamespace(locking=self.locking, LK_NBLCK=2),
        }
        spec = importlib.util.spec_from_file_location('supervisor_fixture', self.source)
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, modules), patch.multiple(
            sys, platform=platform, executable=str(executable),
        ):
            spec.loader.exec_module(module)
        return module, str(executable)

    def write_heartbeat(self, pid, age=0):
        self.lock.write_text(str(pid), encoding='utf-8')
        os.utime(self.lock, (self.now - age, self.now - age))

    def register_signal(self, signum, handler):
        self.assertEqual(signum, signal.SIGTERM)
        self.handler = handler

    def stop(self):
        if self.handler is None:
            raise KeyboardInterrupt
        self.handler(signal.SIGTERM, None)

    def run_supervisor(self, supervisor, launch, after_sleep=None):
        def sleep(seconds):
            self.now += seconds
            if after_sleep is not None:
                after_sleep()
            if self.now > 1700:
                raise KeyboardInterrupt

        signal_api = SimpleNamespace(SIGTERM=signal.SIGTERM, signal=self.register_signal)
        clock = SimpleNamespace(time=lambda: self.now, sleep=sleep)
        with patch.object(supervisor, 'time', clock), patch.object(
            supervisor, 'signal', signal_api, create=True,
        ), patch.object(supervisor, 'kill_recorded_pid') as kill_recorded, patch.object(
            supervisor.os, 'kill', side_effect=AssertionError('unexpected direct PID signal'),
        ) as kill_by_pid, patch.object(supervisor.subprocess, 'Popen', side_effect=launch) as start:
            try:
                supervisor.main()
            except KeyboardInterrupt:
                pass
            except SystemExit as exc:
                self.assertEqual(exc.code, 0)
        kill_by_pid.assert_not_called()
        return start, kill_recorded

    def test_macos_uses_python3_without_windows_flags(self):
        supervisor, executable = self.load('darwin')
        child = Mock(spec=subprocess.Popen, pid=2001, **{'poll.return_value': 0})
        start, kill_recorded = self.run_supervisor(supervisor, lambda *a, **kw: child, self.stop)

        start.assert_called_once()
        self.assertEqual(start.call_args.args[0], [executable, str(self.folder / 'bh-session.py')])
        self.assertNotIn('creationflags', start.call_args.kwargs)
        self.flock.assert_called_once_with(ANY, 6)
        self.locking.assert_not_called()
        kill_recorded.assert_not_called()

    def test_contended_macos_supervisor_lock_preserves_existing_pid(self):
        supervisor, _ = self.load('darwin')
        self.flock.side_effect = BlockingIOError
        self.supervisor_pid.write_text('4321', encoding='utf-8')
        start, _ = self.run_supervisor(supervisor, lambda *a, **kw: None, self.stop)

        self.assertEqual(self.supervisor_pid.read_text(encoding='utf-8'), '4321')
        start.assert_not_called()

    def test_macos_reaps_stale_child_then_retries_at_backoff(self):
        supervisor, _ = self.load('darwin')
        child = Mock(spec=subprocess.Popen, pid=2001, **{'poll.return_value': None})
        child.wait.side_effect = [subprocess.TimeoutExpired('python3', 5), 0]
        retry = Mock(spec=subprocess.Popen, pid=2002, **{'poll.return_value': 0})
        launches = []

        def launch(*args, **kwargs):
            launches.append(self.now)
            if len(launches) == 1:
                self.write_heartbeat(child.pid)
                return child
            self.stop()  # Covers a stop request arriving while Popen returns.
            return retry

        _, kill_recorded = self.run_supervisor(supervisor, launch)

        self.assertEqual(launches, [1000, 1300])
        child.terminate.assert_called_once()
        child.kill.assert_called_once()
        self.assertEqual(child.wait.call_count, 2)
        self.assertFalse(self.lock.exists())
        kill_recorded.assert_not_called()

    def test_macos_leaves_a_replacement_lock_after_stopping_owned_child(self):
        supervisor, _ = self.load('darwin')
        child = Mock(spec=subprocess.Popen, pid=2001, **{'poll.return_value': None})

        def replace_heartbeat(*args, **kwargs):
            self.write_heartbeat(4321)
            return 0

        def launch(*args, **kwargs):
            self.write_heartbeat(child.pid)
            self.stop()
            return child

        child.wait.side_effect = replace_heartbeat
        start, kill_recorded = self.run_supervisor(supervisor, launch)

        start.assert_called_once()
        child.terminate.assert_called_once()
        self.assertEqual(self.lock.read_text(encoding='utf-8'), '4321')
        kill_recorded.assert_not_called()

    def test_macos_clears_a_recent_heartbeat_from_a_child_that_already_exited(self):
        supervisor, _ = self.load('darwin')
        child = Mock(spec=subprocess.Popen, pid=2001, **{'poll.return_value': 1})
        heartbeat_during_backoff = []

        def launch(*args, **kwargs):
            self.write_heartbeat(child.pid)
            return child

        def after_sleep():
            if self.now >= 1120:
                heartbeat_during_backoff.append(self.lock.exists())
                self.stop()

        start, _ = self.run_supervisor(supervisor, launch, after_sleep)

        start.assert_called_once()
        child.terminate.assert_not_called()
        self.assertEqual(heartbeat_during_backoff, [False])

    def test_macos_leaves_an_unowned_stale_lock_intact(self):
        supervisor, _ = self.load('darwin')
        self.write_heartbeat(4321, age=500)
        child = Mock(spec=subprocess.Popen, pid=2001, **{'poll.return_value': 0})
        start, kill_recorded = self.run_supervisor(supervisor, lambda *a, **kw: child, self.stop)

        start.assert_called_once()
        self.assertEqual(self.lock.read_text(encoding='utf-8'), '4321')
        kill_recorded.assert_not_called()

    def test_macos_pause_keeps_supervisor_idle_until_launchd_stops_it(self):
        supervisor, _ = self.load('darwin')
        child = Mock(spec=subprocess.Popen, pid=2001, **{'poll.return_value': None})

        def launch(*args, **kwargs):
            self.write_heartbeat(child.pid, age=500)
            self.pause.touch()
            return child

        def after_sleep():
            if self.now >= 1360:
                child.terminate.assert_not_called()
                self.stop()

        start, kill_recorded = self.run_supervisor(supervisor, launch, after_sleep)

        start.assert_called_once()
        child.terminate.assert_called_once()
        child.wait.assert_called_once()
        self.assertFalse(self.lock.exists())
        kill_recorded.assert_not_called()

    def test_windows_keeps_console_python_and_no_window_flag(self):
        supervisor, _ = self.load('win32')
        start, kill_recorded = self.run_supervisor(supervisor, lambda *a, **kw: None, self.stop)

        start.assert_called_once()
        self.assertEqual(
            start.call_args.args[0],
            [str(self.folder / 'python.exe'), str(self.folder / 'bh-session.py')],
        )
        self.assertEqual(start.call_args.kwargs['creationflags'], 0x08000000)
        self.locking.assert_called_once()
        self.flock.assert_not_called()
        kill_recorded.assert_called_once()


if __name__ == '__main__':
    unittest.main()
