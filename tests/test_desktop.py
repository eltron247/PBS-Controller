"""SSH lifecycle tests use stdlib fakes and never open a desktop window."""
import ast
import io
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

with patch.dict(sys.modules, {"webview": Mock()}):
    from desktop import app as desktop


class DesktopTests(unittest.TestCase):
    def known_host(self):
        # These lifecycle tests fake Popen, which subprocess.run also uses.
        self.enterContext(patch.object(desktop, "openssh_tools", return_value=("keygen", "keyscan")))
        self.enterContext(patch.object(desktop, "KNOWN_HOSTS", Path(__file__), create=True))
        return patch.object(desktop.subprocess, "run", return_value=subprocess.CompletedProcess([], 0))

    def test_root_install_does_not_need_package_tools_or_sudo(self):
        command = desktop.install_command(b"bundle", root=True)
        script = (Path(__file__).resolve().parents[1] / "deploy" / "install-pbs.sh").read_text()
        # Legacy sudoers cleanup mentions sudo in a warning without executing it.
        self.assertNotIn("sudo", command)
        self.assertNotRegex(script.replace("Review local sudo permissions.", ""), r"\bsudo\b")
        for dependency in ("apt-get", "pip ", "python3", "curl ", "wget "):
            self.assertNotIn(dependency, command + script)
        self.assertIn("server/pbs-api", script)
        self.assertIn("--first-install", command)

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
        with self.known_host(), patch.object(desktop.shutil, "which", return_value="ssh.exe"), \
                patch.object(desktop.subprocess, "Popen", return_value=proc) as popen, \
                patch.object(desktop, "HTTPConnection", return_value=connection):
            tunnel = desktop.start_tunnel(dict(desktop.DEFAULTS), 12345)
        self.addCleanup(tunnel.close)
        args = popen.call_args.args[0]
        self.assertEqual(args[-2:], ["--", "pbs-tunnel@pbs"])
        self.assertIn("127.0.0.1:12345:127.0.0.1:8765", args)
        self.assertIn("StrictHostKeyChecking=yes", args)
        self.assertIn("BatchMode=yes", args)

    def test_password_goes_to_askpass_over_stdin(self):
        proc = Mock(stderr=io.BufferedReader(io.BytesIO(b"")), stdin=MagicMock())
        proc.poll.return_value = None
        connection = Mock()
        connection.getresponse.return_value = Mock(status=200)
        password = " a test password! "
        with self.known_host(), patch.object(sys, "frozen", True, create=True), \
                patch.object(desktop.shutil, "which", return_value="ssh.exe"), \
                patch.object(desktop.subprocess, "Popen", return_value=proc) as popen, \
                patch.object(desktop, "HTTPConnection", return_value=connection):
            tunnel = desktop.start_tunnel(dict(desktop.DEFAULTS), 12345, password=password)
        self.addCleanup(tunnel.close)
        args = popen.call_args.args[0]
        self.assertIn("PreferredAuthentications=password", args)
        self.assertIn("StrictHostKeyChecking=yes", args)
        self.assertNotIn(password, args)
        self.assertNotIn(password, popen.call_args.kwargs["env"].values())
        self.assertEqual(popen.call_args.kwargs["env"]["SSH_ASKPASS_REQUIRE"], "force")
        proc.stdin.__enter__.return_value.write.assert_called_once_with(b" a test password! \n")

    def test_waits_for_controller_health_through_ssh(self):
        proc = Mock(stderr=io.BufferedReader(io.BytesIO(b"")))
        proc.poll.return_value = None
        connection = Mock()
        connection.getresponse.side_effect = [
            desktop.HTTPException("Forwarding target closed the connection"),
            Mock(status=503),
            Mock(status=200),
        ]
        with self.known_host(), patch.object(desktop.shutil, "which", return_value="ssh.exe"), \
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
        with self.known_host(), patch.object(desktop.shutil, "which", return_value="ssh.exe"), \
                patch.object(desktop.subprocess, "Popen", return_value=proc):
            with self.assertRaisesRegex(RuntimeError, "host key verification failed"):
                desktop.start_tunnel(dict(desktop.DEFAULTS), 12345)
        self.assertTrue(proc.stderr.closed)

    def test_ssh_port_refusal_identifies_the_windows_to_ssh_connection(self):
        detail = b"ssh: connect to host pbs port 22: Connection refused\n"
        proc = Mock(stderr=io.BufferedReader(io.BytesIO(detail)))
        proc.poll.return_value = 255
        with self.known_host(), patch.object(desktop.shutil, "which", return_value="ssh.exe"), \
                patch.object(desktop.subprocess, "Popen", return_value=proc):
            with self.assertRaisesRegex(RuntimeError, "Windows could not connect to SSH on pbs port 22"):
                desktop.start_tunnel(dict(desktop.DEFAULTS), 12345)

    def test_tunnel_reports_controller_refusal_without_repeated_channel_details(self):
        detail = b"channel 1: open failed: connect failed: Connection refused\n" * 16
        proc = Mock(stderr=io.BufferedReader(io.BytesIO(detail)))
        proc.poll.side_effect = (None, 0)
        connection = Mock()
        connection.getresponse.side_effect = desktop.HTTPException("Connection closed")
        settings = {**desktop.DEFAULTS, "remote_port": 8766}
        with self.known_host(), patch.object(desktop.shutil, "which", return_value="ssh.exe"), \
                patch.object(desktop.subprocess, "Popen", return_value=proc), \
                patch.object(desktop, "HTTPConnection", return_value=connection), \
                patch.object(desktop.time, "monotonic", side_effect=(0, 0, 13)), \
                patch.object(desktop.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "SSH sign-in succeeded.*127.0.0.1:8766") as error:
                desktop.start_tunnel(settings, 12345)
        self.assertIn("pbs-controller.service", str(error.exception))
        self.assertNotIn("channel 1", str(error.exception))

    def test_admin_connection_starts_the_controller_once_and_retries_the_tunnel(self):
        settings = {**desktop.DEFAULTS, "user": "root"}
        tunnel = Mock()
        password = "test-only SSH credential"
        with patch.object(desktop, "start_tunnel", side_effect=[desktop.ControllerUnavailable("Refused"), tunnel]) as connect, \
                patch.object(desktop, "start_controller_service") as start:
            self.assertIs(desktop.connect_controller(settings, 12345, password), tunnel)
        start.assert_called_once_with(settings, password)
        self.assertTrue(connect.call_args_list[0].kwargs["fail_fast_on_refusal"])
        self.assertEqual(connect.call_args_list[1].kwargs, {"password": password})

    def test_healthy_and_tunnel_only_connections_do_not_start_the_service(self):
        root = {**desktop.DEFAULTS, "user": "root"}
        for settings, failure in ((root, None), ({**root, "start_service": False}, desktop.ControllerUnavailable),
                                  (dict(desktop.DEFAULTS), desktop.ControllerUnavailable), (root, desktop.AuthenticationError)):
            with self.subTest(settings=settings, failure=failure), \
                    patch.object(desktop, "start_tunnel", side_effect=failure), \
                    patch.object(desktop, "start_controller_service") as start:
                if failure:
                    with self.assertRaises(failure):
                        desktop.connect_controller(settings, 12345, None)
                else:
                    desktop.connect_controller(settings, 12345, None)
                start.assert_not_called()

    def test_start_service_targets_only_the_controller_unit(self):
        for user in ("root", "administrator"):
            settings = {**desktop.DEFAULTS, "user": user}
            ssh = Mock()
            ssh.proc.wait.return_value = 0
            with self.subTest(user=user), patch.object(desktop, "open_ssh", return_value=ssh) as connect:
                desktop.start_controller_service(settings, "test password")
                settings_arg, options, password, command = connect.call_args.args
                self.assertEqual((settings_arg, options, password), (settings, [], "test password"))
                self.assertIn("systemctl --no-ask-password start pbs-controller.service", command)
                self.assertNotIn("pbs-truenas-backup", command)
                self.assertEqual("/usr/bin/sudo -n " in command, user != "root")
                ssh.close.assert_called_once()

    def test_only_missing_service_offers_install_then_reconnects(self):
        settings = {**desktop.DEFAULTS, "user": "root"}
        tunnel = Mock()
        with patch.object(desktop, "start_tunnel", side_effect=[desktop.ControllerUnavailable(), tunnel]), \
                patch.object(desktop, "start_controller_service", side_effect=desktop.ControllerMissing()), \
                patch.object(desktop, "offer_install", return_value="test-pairing") as install, \
                patch.object(desktop, "write_credential", return_value=True) as save:
            self.assertIs(desktop.connect_controller(settings, 12345, "test-password"), tunnel)
        install.assert_called_once_with(settings, "test-password")
        save.assert_called_once_with("PBS Controller:root@pbs:22/8765", "root", "test-pairing")

    def test_service_permission_failure_does_not_trigger_installation(self):
        settings = {**desktop.DEFAULTS, "user": "root"}
        with patch.object(desktop, "start_tunnel", side_effect=desktop.ControllerUnavailable()), \
                patch.object(desktop, "start_controller_service", side_effect=RuntimeError("Denied")), \
                patch.object(desktop, "offer_install") as install:
            with self.assertRaisesRegex(RuntimeError, "Denied"):
                desktop.connect_controller(settings, 12345, None)
        install.assert_not_called()

    def test_only_remote_failure_code_selects_repair(self):
        settings = {**desktop.DEFAULTS, "user": "root"}
        for result in (1, 44, 255):
            ssh = Mock()
            ssh.proc.wait.return_value = result
            ssh.error_tail.return_value = "Service problem"
            with self.subTest(result=result), patch.object(desktop, "open_ssh", return_value=ssh):
                with self.assertRaises(RuntimeError) as error:
                    desktop.start_controller_service(settings, None)
                self.assertEqual(isinstance(error.exception, desktop.ControllerBroken), result == 44)

    def test_repair_after_start_failure_or_failed_health_check(self):
        settings = {**desktop.DEFAULTS, "user": "root"}
        for failure in (desktop.ControllerBroken("Bad unit"), None):
            tunnel = Mock()
            calls = [desktop.ControllerUnavailable("Refused")]
            if not failure:
                calls.append(desktop.ControllerUnavailable("Unhealthy"))
            calls.append(tunnel)
            with self.subTest(failure=failure), patch.object(desktop, "start_tunnel", side_effect=calls), \
                    patch.object(desktop, "start_controller_service", side_effect=failure), \
                    patch.object(desktop, "offer_install", return_value="pair") as prompt, \
                    patch.object(desktop, "check_status") as status, \
                    patch.object(desktop, "write_credential", return_value=True) as save:
                self.assertIs(desktop.connect_controller(settings, 12345, "pass"), tunnel)
                prompt.assert_called_once_with(settings, "pass", repair_reason="Bad unit" if failure else "Unhealthy")
                status.assert_called_once_with(12345, "pair")
                save.assert_called_once_with(desktop.controller_target(settings), "root", "pair")

    def test_repair_auth_failure_closes_tunnel_without_saving_or_looping(self):
        settings = {**desktop.DEFAULTS, "user": "root"}
        tunnel = Mock()
        with patch.object(desktop, "start_tunnel", side_effect=[desktop.ControllerUnavailable(), tunnel]), \
                patch.object(desktop, "start_controller_service", side_effect=desktop.ControllerBroken("Failed")), \
                patch.object(desktop, "offer_install", return_value="invalid") as prompt, \
                patch.object(desktop, "check_status", side_effect=desktop.AuthenticationError("Rejected")), \
                patch.object(desktop, "write_credential") as save:
            with self.assertRaises(desktop.AuthenticationError):
                desktop.connect_controller(settings, 12345, None)
            prompt.assert_called_once()
            tunnel.close.assert_called_once()
            save.assert_not_called()

    def test_declining_repair_does_not_upload(self):
        settings = {**desktop.DEFAULTS, "user": "root"}
        tk = MagicMock()
        tk.messagebox.askyesno.return_value = False
        with patch.dict(sys.modules, {"tkinter": tk}), patch.object(desktop, "install_controller") as upload:
            with self.assertRaises(SystemExit):
                desktop.offer_install(settings, None, repair_reason="Broken")
            self.assertIn("Repair", tk.messagebox.askyesno.call_args.args[0])
            self.assertIn("pbs", tk.messagebox.askyesno.call_args.args[1])
            upload.assert_not_called()

    def test_no_repair_after_ssh_error_or_on_custom_port(self):
        for port, failure in ((8765, desktop.AuthenticationError("SSH")), (7878, desktop.ControllerBroken("bad"))):
            settings = {**desktop.DEFAULTS, "user": "root", "remote_port": port}
            with patch.object(desktop, "start_tunnel", side_effect=desktop.ControllerUnavailable()), \
                    patch.object(desktop, "start_controller_service", side_effect=failure), \
                    patch.object(desktop, "offer_install") as prompt:
                with self.assertRaises(type(failure)):
                    desktop.connect_controller(settings, 12345, None)
                prompt.assert_not_called()

    def test_repair_uses_dedicated_offline_mode(self):
        command = desktop.install_command(b"bundle", True, repair=True)
        self.assertIn("deploy/install-pbs.sh --repair", command)
        self.assertNotIn("--first-install", command)
        self.assertNotIn("sudo", command)

    def test_server_test_reads_only_authenticated_status(self):
        connection = Mock()
        response = connection.getresponse.return_value
        response.status = 200
        response.read.return_value = b'{"unit":"pbs-truenas-backup.service","state":"idle"}'
        with patch.object(desktop, "HTTPConnection", return_value=connection):
            self.assertEqual(desktop.check_status(12345, "test"), "idle")
        connection.request.assert_called_once_with("GET", "/api/status", headers={"Authorization": "Bearer test"})
        connection.close.assert_called_once()

    def test_test_mode_closes_connection_without_opening_dashboard(self):
        connection = desktop.Connection(dict(desktop.DEFAULTS))
        with patch.object(desktop, "load_config", return_value=connection) as load, \
                patch.object(desktop, "free_local_port", return_value=12345), \
                patch.object(desktop, "TunnelSupervisor") as supervisor, \
                patch.object(desktop, "test_server") as check, patch.object(desktop, "webview") as window:
            desktop.main(test=True)
        load.assert_called_once_with(True)
        check.assert_called_once_with(connection.settings, 12345)
        supervisor.return_value.close.assert_called_once()
        window.create_window.assert_not_called()

    def test_missing_service_is_reported_as_a_server_installation_requirement(self):
        settings = {**desktop.DEFAULTS, "user": "root"}
        ssh = Mock()
        ssh.proc.wait.return_value = 42
        with patch.object(desktop, "open_ssh", return_value=ssh):
            with self.assertRaisesRegex(desktop.ControllerMissing, "pbs-controller.service is missing"):
                desktop.start_controller_service(settings, None)
        ssh.close.assert_called_once()

    def test_changed_host_key_surfaces_as_a_connection_error(self):
        proc = Mock(stderr=io.BufferedReader(io.BytesIO(b"WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!")))
        proc.poll.return_value = 255
        with self.known_host(), patch.object(desktop.shutil, "which", return_value="ssh.exe"), \
                patch.object(desktop.subprocess, "Popen", return_value=proc):
            with self.assertRaisesRegex(RuntimeError, "no longer matches the trusted key"):
                desktop.start_tunnel(dict(desktop.DEFAULTS), 12345)

    def test_supervision_retries_same_port_with_backoff_and_closes(self):
        supervisor = desktop.TunnelSupervisor.__new__(desktop.TunnelSupervisor)
        supervisor.settings = dict(desktop.DEFAULTS)
        supervisor.port = 12345
        supervisor.password = None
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
            self.assertEqual(call.kwargs, {"password": None})
        old.close.assert_called_once()
        recovered.close.assert_called_once()

    def test_rejected_saved_password_stops_automatic_retries(self):
        supervisor = desktop.TunnelSupervisor.__new__(desktop.TunnelSupervisor)
        supervisor.settings = dict(desktop.DEFAULTS)
        supervisor.port = 12345
        supervisor.password = "a test password"
        supervisor.tunnel = None
        supervisor.stopping = Mock()
        supervisor.stopping.wait.side_effect = [False, False, True]
        with patch.object(desktop, "start_tunnel", side_effect=desktop.AuthenticationError("Rejected")) as start:
            supervisor._supervise()
        self.assertEqual(supervisor.stopping.wait.call_count, 2)
        start.assert_called_once()

    def test_invalid_hosts_and_users_are_rejected(self):
        for field in ("host", "user"):
            for value in ("", "-option", "a\nb", "a b", "a\tb", "a@b", "a\x00b", None, 123):
                with self.subTest(field=field, value=value):
                    settings = {**desktop.DEFAULTS, field: value}
                    with self.assertRaises(ValueError):
                        desktop.validate_config(settings)
        for host in ("*", "a,b", "[::1]", "a!b", "|1|x", "a%b"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                desktop.validate_config({**desktop.DEFAULTS, "host": host})
        for host in ("pbs", "pbs.example.com", "192.0.2.10", "fe80::1"):
            with self.subTest(host=host):
                desktop.validate_config({**desktop.DEFAULTS, "host": host})
        desktop.validate_config({**desktop.DEFAULTS, "user": "root"})

    def test_settings_round_trip_and_keep_defaults_for_old_files(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(desktop, "CONFIG", Path(directory) / "config.json"), \
                patch.object(desktop, "ask_config") as prompt:
            desktop.save_config({"host": "backup.example", "identity_file": "my-key"})
            self.assertEqual(desktop.load_config().settings, {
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
        connection = desktop.Connection(settings)
        supervisor = Mock()
        with patch.object(desktop, "load_config", return_value=connection), \
                patch.object(desktop, "free_local_port", return_value=12345), \
                patch.object(desktop, "TunnelSupervisor", side_effect=[RuntimeError("SSH failed"), supervisor]), \
                patch.object(desktop, "ask_config", return_value=connection) as prompt, \
                patch.object(desktop, "remember_token"), patch.object(desktop, "webview"):
            desktop.main()
        prompt.assert_called_once_with(settings, "SSH failed")
        supervisor.close.assert_called_once_with()

    def test_remembering_password_writes_to_credential_manager_and_loads_it(self):
        config = {**desktop.DEFAULTS, "auth_method": "password", "remember_password": True}
        password = "test-only credential"
        cred = Mock()
        cred.CredRead.return_value = {"CredentialBlob": password.encode("utf-16-le")}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(desktop, "CONFIG", Path(directory) / "config.json"), \
                patch.dict(sys.modules, {"win32ctypes.pywin32": Mock(win32cred=cred)}):
            desktop.save_connection(desktop.Connection(config, password, changed=True))
            loaded = desktop.load_config()
            written = desktop.CONFIG.read_text(encoding="utf-8")
        self.assertNotIn(password, written)
        self.assertEqual(loaded.password, password)
        self.assertEqual(cred.CredWrite.call_args.args[0]["TargetName"], "PBS Controller SSH:pbs-tunnel@pbs:22")
        self.assertEqual(cred.CredWrite.call_args.args[0]["CredentialBlob"], password)

    def test_password_sign_in_without_remembering_prompts_next_launch(self):
        settings = {**desktop.DEFAULTS, "auth_method": "password"}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(desktop, "CONFIG", Path(directory) / "config.json"), \
                patch.object(desktop, "read_credential") as read, patch.object(desktop, "ask_config") as prompt:
            desktop.save_config(settings)
            desktop.load_config()
        read.assert_not_called()
        prompt.assert_called_once_with(settings, "Enter your SSH password to continue.")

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
            save = window.expose.call_args.args[0]
            self.assertTrue(save(token))
            window.get_current_url.return_value = "https://example.com/"
            self.assertFalse(save(token))
        credential_api.CredRead.assert_called_once_with(
            "PBS Controller:pbs-tunnel@backup.example:22/8765", credential_api.CRED_TYPE_GENERIC,
        )
        self.assertEqual(credential_api.CredWrite.call_args.args[0]["CredentialBlob"], token)
        credential_api.CredWrite.assert_called_once()


ROOT = Path(__file__).resolve().parents[1]
REAL_SSH = shutil.which("ssh.exe") or shutil.which("ssh")


class HostTrustTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.pins = directory / "profile with spaces" / "known_hosts"
        self.enterContext(patch.object(desktop, "KNOWN_HOSTS", self.pins, create=True))
        self.dialog = self.enterContext(patch.object(desktop, "confirm_host_key", create=True, return_value=False))
        self.enterContext(patch.object(sys, "frozen", True, create=True))
        suffix = ".exe" if os.name == "nt" else ""
        self.ssh = directory / ("ssh" + suffix)
        self.keygen = directory / ("ssh-keygen" + suffix)
        self.keyscan = directory / ("ssh-keyscan" + suffix)
        for tool in (self.ssh, self.keygen, self.keyscan):
            tool.touch(mode=0o755)
        self.which = self.enterContext(patch.object(desktop.shutil, "which", return_value=str(self.ssh)))
        self.enterContext(patch.object(desktop, "server_payload", return_value=b"bundle"))
        http = self.enterContext(patch.object(desktop, "HTTPConnection"))
        http.return_value.getresponse.return_value.status = 200
        self.settings = dict(desktop.DEFAULTS, user="root", auth_method="password")
        self.proc = MagicMock(stderr=io.BufferedReader(io.BytesIO()),
                              stdout=iter([b"PBS_UPLOAD_READY\n", b"PBS_PAIRING=" + b"x" * 32]))
        self.proc.__enter__.return_value = self.proc
        self.proc.poll.return_value = None
        self.proc.wait.return_value = 0
        # Isolate ssh Popen from the real subprocess.run used for ssh-keygen.
        module = self.enterContext(patch.object(desktop, "subprocess", wraps=subprocess))
        module.CREATE_NO_WINDOW = 0
        module.TimeoutExpired = subprocess.TimeoutExpired
        self.popen = module.Popen
        self.popen.return_value = self.proc
        self.run = module.run
        self.scan = b"pbs ssh-ed25519 AAAA\npbs ssh-rsa BBBB\n"
        self.run.side_effect = self.tool

    def tool(self, args, **kwargs):
        self.assertGreater(kwargs["timeout"], 0)
        self.assertNotIn(b"secret", kwargs["input"])
        if args[0] == str(self.keyscan):
            self.assertEqual(args[args.index("-p") + 1], str(self.settings["ssh_port"]))
            return subprocess.CompletedProcess(args, 0, self.scan)
        self.assertEqual(args[0], str(self.keygen))
        if "-F" in args:
            self.assertEqual(Path(args[-1]), self.pins)
            found = args[2].encode() + b" " in self.pins.read_bytes()
            return subprocess.CompletedProcess(args, int(not found), b"", b"")
        self.assertIn("-lf", args)
        kind = b"ED25519" if b"AAAA" in kwargs["input"] else b"RSA"
        return subprocess.CompletedProcess(args, 0, b"256 SHA256:" + b"x" * 43 + b" no comment (" + kind + b")")

    def connect(self):
        desktop.connect_controller(self.settings, 12345, "secret").close()

    def test_decline_blocks_all_entry_paths(self):
        def test_mode():
            with patch.object(desktop, "load_config", return_value=desktop.Connection(self.settings, "secret")), \
                    patch.object(desktop, "ask_config", side_effect=SystemExit) as retry, \
                    patch.object(desktop, "test_server") as check:
                try:
                    desktop.main(test=True)
                except SystemExit:
                    pass
                self.assert_no_ssh()
                check.assert_not_called()
                self.assertIn("not confirmed", retry.call_args.args[1])

        for path, launch in [
            ("connect", self.connect),
            ("service", lambda: desktop.start_controller_service(self.settings, "secret")),
            ("install", lambda: desktop.install_controller(self.settings, "secret")),
            ("repair", lambda: desktop.install_controller(self.settings, "secret", repair=True)),
            ("test mode", test_mode),
        ]:
            with self.subTest(path=path):
                self.proc.stderr = io.BufferedReader(io.BytesIO())
                self.proc.stdout = iter([b"PBS_UPLOAD_READY\n", b"PBS_PAIRING=" + b"x" * 32])
                self.popen.reset_mock()
                self.dialog.reset_mock()
                try:
                    launch()
                except RuntimeError as exc:
                    self.assertIn("not confirmed", str(exc))
                self.assert_no_ssh()
                self.proc.stdin.write.assert_not_called()
                self.proc.stdin.__enter__.return_value.write.assert_not_called()
                self.dialog.assert_called_once()
                self.assertFalse(self.pins.exists())

    def test_requires_tools_next_to_ssh(self):
        if os.name != "nt":
            # Keep the tools beside the selected link, not its target.
            target = self.ssh.parent / "other" / "ssh"
            target.parent.mkdir()
            self.ssh.rename(target)
            self.ssh.symlink_to(target)
        self.pins.parent.mkdir()
        self.pins.write_bytes(self.scan)
        for tool in (self.keygen, self.keyscan):
            with self.subTest(missing=tool.name):
                tool.unlink()
                with self.assertRaisesRegex(RuntimeError, tool.name):
                    self.connect()
                self.assert_no_ssh()
                self.dialog.assert_not_called()
                self.run.assert_not_called()
                tool.touch(mode=0o755)

        self.pins.write_bytes(b"")
        self.dialog.return_value = True
        self.connect()
        self.assertEqual([call.args[0][0] for call in self.run.call_args_list],
                         [str(self.keygen), str(self.keyscan), str(self.keygen), str(self.keygen)])
        self.assertEqual(self.popen.call_args.args[0][0], str(self.ssh))

    def test_scan_failures_do_not_launch(self):
        for failure in (subprocess.CompletedProcess([], 1, self.scan), subprocess.CompletedProcess([], 0, b""),
                        subprocess.TimeoutExpired("ssh-keyscan", 12), subprocess.CompletedProcess([], 0, b"garbage")):
            with self.subTest(failure=failure):
                self.proc.stderr = io.BufferedReader(io.BytesIO())
                self.run.side_effect = [failure]
                with self.assertRaises(RuntimeError):
                    self.connect()
                self.assert_no_ssh()
                self.dialog.assert_not_called()

    def assert_no_ssh(self):
        # Avoid printing the entire inherited process environment on regression.
        if self.popen.called:
            self.fail("Unexpected SSH launch")
        self.popen.assert_not_called()

    def assert_strict(self, args):
        self.assertIn("StrictHostKeyChecking=yes", args)
        self.assertIn(f'UserKnownHostsFile="{self.pins.as_posix()}"', args)

    def test_confirm_before_password_and_upload(self):
        self.settings["ssh_port"] = 2222

        def confirm(host, port, fingerprints):
            self.popen.assert_not_called()
            self.assertFalse(self.pins.exists())
            self.assertEqual((host, port), ("pbs", 2222))
            self.assertEqual(fingerprints, ["256 SHA256:" + "x" * 43 + f" no comment ({kind})"
                                            for kind in ("ED25519", "RSA")])
            return True

        def launch(args, **kwargs):
            self.assert_strict(args)
            self.assertEqual(self.pins.read_bytes().strip(), self.scan.replace(b"pbs ", b"[pbs]:2222 ").strip())
            return self.proc

        self.dialog.side_effect = confirm
        self.popen.side_effect = launch
        self.assertEqual(desktop.install_controller(self.settings, "secret", repair=True), "x" * 32)
        self.dialog.assert_called_once()
        self.assertEqual([c.args[0] for c in self.proc.stdin.write.call_args_list], [b"secret\n", b"bundle"])

    @unittest.skipUnless(REAL_SSH, "OpenSSH unavailable")
    def test_known_host_real_lookup(self):
        # Use the installed tool where available, with no network or SSH session.
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "key"
            self.which.return_value = REAL_SSH
            keygen, _ = desktop.openssh_tools(REAL_SSH)
            subprocess.run([keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
            self.pins.parent.mkdir()
            self.pins.write_bytes(b"pbs " + key.with_suffix(".pub").read_bytes())
            self.run.side_effect = subprocess.run
            desktop.start_controller_service(self.settings, None)
            self.assert_strict(self.popen.call_args.args[0])
            self.dialog.assert_not_called()
            self.assertEqual(self.run.call_args.args[0][1:3], ["-F", "pbs"])

    def test_confirm_first_install(self):
        self.dialog.return_value = True
        self.assertEqual(desktop.install_controller(self.settings, "secret"), "x" * 32)
        self.assert_strict(self.popen.call_args.args[0])
        self.dialog.assert_called_once()
        self.assertEqual(self.pins.read_bytes().strip(), self.scan.strip())

    def test_confirm_test_server_tunnel(self):
        self.dialog.return_value = True
        with patch.object(desktop, "load_config", return_value=desktop.Connection(self.settings, "secret")), \
                patch.object(desktop, "test_server") as check, patch.object(desktop, "message") as error, \
                patch.object(desktop, "ask_config", side_effect=AssertionError("unexpected retry")):
            desktop.main(test=True)
            error.assert_not_called()
            check.assert_called_once()
        self.assert_strict(self.popen.call_args.args[0])
        self.dialog.assert_called_once()
        self.assertEqual(self.pins.read_bytes().strip(), self.scan.strip())

    def test_confirm_default_port_before_tunnel(self):
        self.dialog.return_value = True
        self.connect()
        self.dialog.assert_called_once()
        self.assertEqual(self.pins.read_bytes().strip(), self.scan.strip())
        self.assert_strict(self.popen.call_args.args[0])

    def test_reconnect_with_existing_or_removed_pin(self):
        self.pins.parent.mkdir()
        self.pins.write_bytes(self.scan)
        for known in (True, False):
            if not known:
                self.pins.unlink()
            self.popen.reset_mock()
            self.proc.stderr = io.BufferedReader(io.BytesIO())
            supervisor = desktop.TunnelSupervisor.__new__(desktop.TunnelSupervisor)
            supervisor.settings, supervisor.port, supervisor.password = self.settings, 12345, "secret"
            supervisor.tunnel = None
            supervisor.stopping = Mock()
            supervisor.stopping.wait.side_effect = [False, False, True]
            supervisor.stopping.is_set.return_value = False
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(supervisor._supervise).result()
            self.dialog.assert_not_called()
            if known:
                self.popen.assert_called_once()
                self.assert_strict(self.popen.call_args.args[0])
            else:
                self.assert_no_ssh()


class LaunchAuditTests(unittest.TestCase):
    def test_dialog_defaults_to_no_and_shows_console_command(self):
        tk = Mock()
        tk.messagebox.NO = "no"
        tk.messagebox.askyesno.return_value = False
        # Exercise the actual dialog function with only tkinter replaced.
        with patch.dict(sys.modules, {"tkinter": tk}):
            self.assertTrue(hasattr(desktop, "confirm_host_key"), "Missing confirmation dialog")
            self.assertFalse(desktop.confirm_host_key("pbs", 2222, ["256 SHA256:example (ED25519)"]))
        question = tk.messagebox.askyesno.call_args
        self.assertEqual(question.kwargs["default"], "no")
        for value in ("pbs", "2222", "256 SHA256:example (ED25519)",
                      "ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub"):
            self.assertIn(value, question.args[1])

    def test_all_process_calls_accounted_for(self):
        tree = ast.parse(Path(desktop.__file__).read_text(encoding="utf-8"))
        functions = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        calls = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = ast.unparse(node.func)
            if name.split(".")[-1] not in {"run", "Popen", "ssh_parameters", "host_key_tool"}:
                continue
            owner = min((f for f in functions.values() if f.lineno <= node.lineno <= f.end_lineno),
                        key=lambda f: f.end_lineno - f.lineno)
            first = node.args[0]
            executable = first.elts[0] if isinstance(first, ast.List) else first
            calls.append((owner.name, name, ast.unparse(executable)))
        self.assertCountEqual(calls, [
            ("open_ssh", "ssh_parameters", "settings"), ("open_ssh", "subprocess.Popen", "args"),
            ("install_controller", "ssh_parameters", "settings"), ("install_controller", "subprocess.Popen", "args"),
            ("edit_connection", "subprocess.Popen", "*launch"),
            ("host_key_tool", "subprocess.run", "args"),
            ("ensure_host_key", "host_key_tool", "keygen"),
            ("ensure_host_key", "host_key_tool", "keyscan"),
            ("host_key_fingerprint", "host_key_tool", "keygen"),
        ])
        for name in ("open_ssh", "install_controller"):
            assignments = [n for n in ast.walk(functions[name]) if isinstance(n, ast.Assign)
                           and any(isinstance(t, ast.Name) and t.id == "args" for t in ast.walk(n.targets[0]))]
            self.assertEqual([ast.unparse(n.value.func) for n in assignments], ["ssh_parameters"])
        self.assertIn("launch = [sys.executable]", ast.unparse(functions["edit_connection"]))
        self.assertIn("ensure_host_key(ssh, host, port)", ast.unparse(functions["ssh_parameters"]))

    def test_no_permissive_host_policy(self):
        excluded = {".git", "build", "dist", "__pycache__"}
        forbidden_strings = ("accept" + "-new", "StrictHostKeyChecking=" + "no")
        for directory, subdirectories, filenames in os.walk(ROOT):
            subdirectories[:] = sorted(set(subdirectories) - excluded)
            for filename in sorted(filenames):
                path = Path(directory) / filename
                if filename in excluded or path.is_symlink() or not path.is_file():
                    continue
                raw = path.read_bytes()
                if b"\x00" in raw:
                    continue
                try:
                    contents = raw.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                for forbidden in forbidden_strings:
                    self.assertNotIn(forbidden, contents, str(path.relative_to(ROOT)))


if __name__ == "__main__":
    unittest.main()
