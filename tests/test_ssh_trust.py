import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import ModuleType
import unittest
from unittest.mock import Mock, call, patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SERVER_KEY = b"offline-server-public-key"
MATCHING_PIN = "SHA256:JRDJY9IbpVgC/NWaxo2pz9Rss8C2tPp16skY9o862Wk"
OTHER_PIN = "SHA256:" + "A" * 43


class HostKeyTests(unittest.TestCase):
    def setUp(self):
        contexts = contextlib.ExitStack()
        self.addCleanup(contexts.close)
        fixture = contexts.enter_context(tempfile.TemporaryDirectory(dir=ROOT))
        self.config_path = Path(fixture) / "bh-config.json"
        self.config = {"host": "192.0.2.10", "user": "offline-test"}
        self.stderr = contexts.enter_context(contextlib.redirect_stderr(io.StringIO()))
        contexts.enter_context(contextlib.redirect_stdout(io.StringIO()))
        contexts.enter_context(patch.dict(os.environ, {"BH_PASS": "test-password", "BH_USER": "offline-test"}))
        self.connect = contexts.enter_context(patch("socket.create_connection"))
        self.transport = Mock()
        self.transport.get_remote_server_key.return_value.asbytes.return_value = SERVER_KEY
        self.transport.is_authenticated.return_value = False
        paramiko = ModuleType("paramiko")
        paramiko.Transport = Mock(return_value=self.transport)
        contexts.enter_context(patch.dict("sys.modules", {"paramiko": paramiko}))
        self.log = Mock()

    def run_session(self):
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        session = SCRIPTS / "bh-session.py"
        namespace = {"__name__": "offline_session", "__file__": str(self.config_path.with_name(session.name))}
        exec(compile(session.read_bytes(), session, "exec"), namespace)
        namespace.update(acquire_single_instance=Mock(), log=self.log, read_code=Mock())
        namespace["main"]()

    def test_missing_pin_stops_before_connecting(self):
        with self.assertRaises(SystemExit) as exit_error:
            self.run_session()

        self.assertEqual(exit_error.exception.code, 1)
        self.connect.assert_not_called()
        self.assertIn("host_key_sha256", self.stderr.getvalue())

    def test_invalid_pin_stops_before_connecting(self):
        for value in ("", None, 123, [MATCHING_PIN], MATCHING_PIN + "=", MATCHING_PIN + "\n",
                      MATCHING_PIN.replace("SHA256:", "sha256:"), MATCHING_PIN[:-1] + "l"):
            with self.subTest(value=value):
                self.config["host_key_sha256"] = value
                with self.assertRaises(SystemExit) as exit_error:
                    self.run_session()
                self.assertEqual(exit_error.exception.code, 1)

        self.connect.assert_not_called()

    def test_mismatching_pin_closes_transport_without_authentication(self):
        self.config["host_key_sha256"] = OTHER_PIN

        with self.assertRaises(SystemExit) as exit_error:
            self.run_session()

        self.assertEqual(exit_error.exception.code, 1)
        self.transport.start_client.assert_called_once_with(timeout=20)
        self.transport.get_remote_server_key.assert_called_once_with()
        self.transport.auth_interactive.assert_not_called()
        self.transport.close.assert_called_once_with()
        self.assertIn("HOST_KEY_MISMATCH", " ".join(str(entry) for entry in self.log.call_args_list))

    def test_matching_pin_allows_authentication_only_after_key_exchange(self):
        self.config["host_key_sha256"] = MATCHING_PIN

        with self.assertRaises(SystemExit) as exit_error:
            self.run_session()

        self.assertEqual(exit_error.exception.code, 2)
        self.transport.assert_has_calls([
            call.start_client(timeout=20),
            call.get_remote_server_key(),
            call.get_remote_server_key().asbytes(),
        ])
        calls = [entry[0] for entry in self.transport.mock_calls]
        self.assertGreater(calls.index("auth_interactive"), calls.index("get_remote_server_key().asbytes"))


@unittest.skipUnless(shutil.which("powershell.exe"), "Windows PowerShell is required")
class InstallerHostKeyTests(unittest.TestCase):
    def run_installer(self, config):
        with tempfile.TemporaryDirectory(dir=ROOT) as fixture:
            fixture = Path(fixture)
            (fixture / "bh-supervisor.py").touch()
            (fixture / "bh-pass.txt").touch()
            (fixture / "bh-config.json").write_text(json.dumps(config), encoding="utf-8")
            # A missing executable exits before any ScheduledTasks cmdlet.
            return subprocess.run(
                [
                    "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                    "-File", str(SCRIPTS / "install-autostart.ps1"), "-Root", str(fixture),
                    "-TaskName", "Offline-Trust-Test", "-PythonExe", str(fixture / "missing" / "pythonw.exe"),
                ],
                capture_output=True, check=False, timeout=20,
            )

    def test_installer_rejects_missing_pin_even_with_explicit_task_name(self):
        result = self.run_installer({})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"host_key_sha256", result.stderr)

    def test_installer_rejects_noncanonical_pin(self):
        result = self.run_installer({"host_key_sha256": MATCHING_PIN[:-1] + "l"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"host_key_sha256", result.stderr)

    def test_installer_requires_pin_under_exact_config_key(self):
        result = self.run_installer({"host_key_SHA256": MATCHING_PIN})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"host_key_sha256", result.stderr)

    def test_installer_requires_pin_in_top_level_config_object(self):
        result = self.run_installer([{"host_key_sha256": MATCHING_PIN}])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"host_key_sha256", result.stderr)

    def test_installer_accepts_canonical_pin(self):
        result = self.run_installer({"host_key_sha256": MATCHING_PIN})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"pythonw.exe not found", result.stderr)


if __name__ == "__main__":
    unittest.main()
