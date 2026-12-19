"""Run with python -m tests.verify_hostkey on Linux as an unprivileged user."""
import getpass
import os
import socket
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

with patch.dict(sys.modules, {"webview": Mock()}):
    from desktop import app


def generate(path):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)


@contextmanager
def server(directory, port, key):
    generate(key)
    config = directory / "sshd_config"
    config.write_text(f"""ListenAddress 127.0.0.1
Port {port}
HostKey {key}
PidFile {directory}/sshd.pid
AuthorizedKeysFile {directory}/client.pub
# Parent /tmp is world writable. The test directory is private (0700).
StrictModes no
PasswordAuthentication no
KbdInteractiveAuthentication no
UsePAM no
""")
    with subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", str(config)]) as daemon:
        try:
            for _ in range(100):
                if daemon.poll() is not None:
                    raise RuntimeError("sshd exited during startup")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1) as sock:
                        if sock.recv(256).startswith(b"SSH-"):
                            break
                except OSError:
                    pass
                try:
                    daemon.wait(timeout=0.05)
                except subprocess.TimeoutExpired:
                    pass
            else:
                raise RuntimeError("sshd did not become ready")
            yield
        finally:
            daemon.terminate()
            daemon.wait(timeout=5)


def connect(settings):
    tunnel = app.open_ssh(settings, ["-o", "IdentitiesOnly=yes"], None, "true")
    try:
        result = tunnel.proc.wait(timeout=15)
    finally:
        tunnel.close()
    return result, tunnel.error_tail()


def main(directory):
    if os.getuid() == 0:
        raise RuntimeError("Run as a regular user")
    client = directory / "client"
    generate(client)
    port = app.free_local_port()
    settings = dict(app.DEFAULTS, host="127.0.0.1", user=getpass.getuser(),
                    ssh_port=port, identity_file=str(client))
    pins = directory / "profile with spaces" / "known_hosts"
    with patch.object(app, "KNOWN_HOSTS", pins), patch.object(app, "confirm_host_key", return_value=True) as dialog:
        with server(directory, port, directory / "original"):
            result, detail = connect(settings)
            assert result == 0, detail
            dialog.assert_called_once()
            fingerprint = subprocess.check_output(["ssh-keygen", "-lf", str(directory / "original.pub")]).split()[1]
            assert fingerprint.decode() in dialog.call_args.args[2][0]
            subprocess.run(["ssh-keygen", "-F", f"[127.0.0.1]:{port}", "-f", str(pins)], check=True)
            print("Confirmed host key, found pin and authenticated")
        with server(directory, port, directory / "replacement"):
            result, detail = connect(settings)
            assert result == 255 and "REMOTE HOST IDENTIFICATION HAS CHANGED" in detail, detail
            dialog.assert_called_once()
            print("Replacement host key rejected without a second prompt")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        main(Path(tmp))
