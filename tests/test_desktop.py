"""SSH lifecycle tests use stdlib fakes and never open a desktop window."""
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

with patch.dict(sys.modules, {"webview": Mock()}):
    from desktop import app as desktop


class DesktopTests(unittest.TestCase):
    def test_stderr_is_drained_past_pipe_capacity_and_bounded(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stderr.write('x' * 300000 + 'TAIL'); sys.stderr.flush()"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        tunnel = desktop.Tunnel(proc)
        self.addCleanup(tunnel.close)
        self.assertEqual(proc.wait(timeout=5), 0)
        tunnel.close()
        self.assertTrue(tunnel.error_tail().endswith("TAIL"))
        self.assertLessEqual(len(tunnel.error_tail()), 1200)
        self.assertLessEqual(sum(map(len, tunnel._tail)), 65536)

    def test_ssh_destination_is_after_option_terminator(self):
        proc = Mock(stderr=io.BufferedReader(io.BytesIO(b"")))
        proc.poll.return_value = None
        connection = Mock()
        connection.getresponse.return_value = Mock(status=200)
        with patch.object(desktop.shutil, "which", return_value="ssh.exe"), \
                patch.object(desktop.subprocess, "Popen", return_value=proc) as popen, \
                patch.object(desktop, "HTTPConnection", return_value=connection):
            tunnel = desktop.start_tunnel(dict(desktop.DEFAULTS), 12345)
        self.addCleanup(tunnel.close)
        args = popen.call_args.args[0]
        self.assertEqual(args[-2:], ["--", "pbs-tunnel@pbs"])
        self.assertIn("127.0.0.1:12345:127.0.0.1:8765", args)
        self.assertIn("StrictHostKeyChecking=accept-new", args)

    def test_waits_for_controller_health_through_ssh(self):
        proc = Mock(stderr=io.BufferedReader(io.BytesIO(b"")))
        proc.poll.return_value = None
        connection = Mock()
        connection.getresponse.side_effect = [
            desktop.HTTPException("Forwarding target closed the connection"),
            Mock(status=503),
            Mock(status=200),
        ]
        with patch.object(desktop.shutil, "which", return_value="ssh.exe"), \
                patch.object(desktop.subprocess, "Popen", return_value=proc), \
                patch.object(desktop, "HTTPConnection", return_value=connection) as connect, \
                patch.object(desktop.time, "sleep"):
            tunnel = desktop.start_tunnel(dict(desktop.DEFAULTS), 12345)
        self.addCleanup(tunnel.close)
        connect.assert_called_with("127.0.0.1", 12345, timeout=0.3)
        connection.request.assert_called_with("GET", "/healthz")
        self.assertEqual(connection.request.call_count, 3)
        self.assertEqual(connection.close.call_count, 3)

    def test_startup_failure_includes_drained_stderr_tail(self):
        proc = Mock(stderr=io.BufferedReader(io.BytesIO(b"host key verification failed")))
        proc.poll.return_value = 255
        with patch.object(desktop.shutil, "which", return_value="ssh.exe"), \
                patch.object(desktop.subprocess, "Popen", return_value=proc):
            with self.assertRaisesRegex(RuntimeError, "host key verification failed"):
                desktop.start_tunnel(dict(desktop.DEFAULTS), 12345)
        self.assertTrue(proc.stderr.closed)

    def test_changed_host_key_surfaces_as_a_connection_error(self):
        proc = Mock(stderr=io.BufferedReader(io.BytesIO(b"WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!")))
        proc.poll.return_value = 255
        with patch.object(desktop.shutil, "which", return_value="ssh.exe"), \
                patch.object(desktop.subprocess, "Popen", return_value=proc):
            with self.assertRaisesRegex(RuntimeError, "no longer matches the trusted key"):
                desktop.start_tunnel(dict(desktop.DEFAULTS), 12345)

    def test_supervision_retries_same_port_with_backoff_and_closes(self):
        supervisor = desktop.TunnelSupervisor.__new__(desktop.TunnelSupervisor)
        supervisor.settings = dict(desktop.DEFAULTS)
        supervisor.port = 12345
        old, recovered = Mock(), Mock()
        old.proc.poll.return_value = 255
        supervisor.tunnel = old
        supervisor.stopping = Mock()
        waits = []

        def wait(timeout):
            waits.append(timeout)
            return len(waits) == 7

        supervisor.stopping.wait.side_effect = wait
        with patch.object(desktop, "start_tunnel", side_effect=[RuntimeError("down"), OSError("down"), recovered]) as start:
            supervisor._supervise()
        self.assertEqual(waits, [0.5, 1, 0.5, 2, 0.5, 4, 0.5])
        self.assertEqual(start.call_count, 3)
        for call in start.call_args_list:
            self.assertEqual(call.args, (supervisor.settings, 12345, supervisor.stopping))
        old.close.assert_called_once()
        recovered.close.assert_called_once()

    def test_invalid_hosts_and_users_are_rejected(self):
        for field in ("host", "user"):
            for value in ("", "-option", "a\nb", "a b", "a\tb", "a@b", "a\x00b", None, 123):
                with self.subTest(field=field, value=value):
                    settings = {**desktop.DEFAULTS, field: value}
                    with self.assertRaises(ValueError):
                        desktop.validate_config(settings)
        desktop.validate_config({**desktop.DEFAULTS, "user": "root"})

    def test_settings_round_trip_and_keep_defaults_for_old_files(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(desktop, "CONFIG", Path(directory) / "config.json"), \
                patch.object(desktop, "ask_config") as prompt:
            desktop.save_config({"host": "backup.example", "identity_file": "my-key"})
            self.assertEqual(desktop.load_config(), {
                **desktop.DEFAULTS, "host": "backup.example", "identity_file": "my-key",
            })
            prompt.assert_not_called()

    def test_bad_saved_settings_reopen_the_connection_form(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(desktop, "CONFIG", Path(directory) / "config.json"), \
                patch.object(desktop, "ask_config") as prompt:
            desktop.save_config({"ssh_port": None})
            self.assertIs(desktop.load_config(), prompt.return_value)
            self.assertIn("saved connection settings", prompt.call_args.kwargs["problem"])

    def test_connection_failure_reopens_the_form_with_previous_settings(self):
        settings = {**desktop.DEFAULTS, "host": "backup.example"}
        supervisor = Mock()
        with patch.object(desktop, "load_config", return_value=settings), \
                patch.object(desktop, "free_local_port", return_value=12345), \
                patch.object(desktop, "TunnelSupervisor", side_effect=[RuntimeError("SSH failed"), supervisor]), \
                patch.object(desktop, "ask_config", return_value=settings) as prompt, \
                patch.object(desktop, "remember_token"), patch.object(desktop, "webview"):
            desktop.main()
        prompt.assert_called_once_with(settings, "SSH failed")
        supervisor.close.assert_called_once_with()

    def test_token_storage_is_scoped_to_the_pbs_connection_and_dashboard(self):
        port_url = "http://127.0.0.1:12345"
        token = "test-token-for-the-credential-store-only"
        credential_api = Mock()
        credential_api.CredRead.return_value = {"CredentialBlob": token.encode("utf-16-le")}
        package = Mock(win32cred=credential_api)
        window = Mock()
        window.events.loaded = MagicMock()
        window.get_current_url.return_value = port_url + "/"
        with patch.dict(sys.modules, {"win32ctypes.pywin32": package}):
            desktop.remember_token(window, port_url, {**desktop.DEFAULTS, "host": "Backup.Example"})
        credential_api.CredRead.assert_called_once_with(
            "PBS Controller:pbs-tunnel@backup.example:22/8765", credential_api.CRED_TYPE_GENERIC,
        )
        save = window.expose.call_args.args[0]
        self.assertTrue(save(token))
        self.assertEqual(credential_api.CredWrite.call_args.args[0]["CredentialBlob"], token)
        window.get_current_url.return_value = "https://example.com/"
        self.assertFalse(save(token))
        credential_api.CredWrite.assert_called_once()


if __name__ == "__main__":
    unittest.main()
