"""Exercise real systemd installation on a disposable GitHub-hosted Ubuntu runner."""
import os
import socket
import subprocess
import sys
import tempfile
import time
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock, patch

from desktop.build import PAYLOAD

with patch.dict(sys.modules, {"webview": Mock()}):
    from desktop import app


def wait_for_state(token, expected):
    for _ in range(60):
        try:
            if app.check_status(8765, token) == expected:
                return
        except ConnectionRefusedError:
            pass
        time.sleep(0.25)
    raise AssertionError(f"Controller did not reach {expected}")


def request(token, path, body=None):
    client = HTTPConnection("127.0.0.1", 8765, timeout=15)
    try:
        client.request("GET" if body is None else "POST", path, body,
                       {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        response = client.getresponse()
        content = response.read()
        assert response.status == 200 and content, (path, response.status, content[:500])
    finally:
        client.close()


def main():
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or sys.platform != "linux":
        raise SystemExit("Requires a disposable GitHub-hosted Linux runner.")
    script = Path("/usr/local/sbin/truenas-backup.sh")
    if script.exists() or Path("/etc/pbs-controller").exists():
        raise SystemExit("The test requires a clean runner.")
    with tempfile.TemporaryDirectory() as directory:
        payload = PAYLOAD.read_bytes()
        # sudo belongs only to the hosted runner harness. The actual install runs as
        # root in a private network namespace with these host binaries masked.
        masked = "-/usr/bin/sudo -/usr/sbin/visudo -/usr/bin/apt-get -/usr/bin/python3"
        remote = app.install_command(payload, root=True)
        assert "sudo" not in remote
        command = ["sudo", "-n", "systemd-run", "--wait", "--pipe", "--quiet",
                   "-p", "PrivateNetwork=yes", "-p", "InaccessiblePaths=" + masked, "/bin/sh", "-ec",
                   'test "$(id -u)" = 0 && test ! -x /usr/bin/sudo && test ! -x /usr/bin/apt-get '
                   '&& test "$(wc -l < /proc/net/dev)" = 3 || exit 90; ' + remote]
        missing = subprocess.run(command, input=payload, capture_output=True, timeout=30)
        assert missing.returncode != 0 and b"Expected executable backup script" in missing.stderr, (missing.returncode, missing.stderr)
        fixture = Path(directory) / "stub.sh"
        fixture.write_text("#!/bin/sh\ntouch /run/test-pbs-backup\nexec sleep 90\n", encoding="utf-8")
        subprocess.run(["sudo", "-n", "install", "-m", "0755", fixture, script], check=True)
        for unit in ("pbs-controller.service", "pbs-controller-control@.service"):
            config = Path(directory) / "offline.conf"
            config.write_text(f"[Service]\nInaccessiblePaths={masked}\nIPAddressDeny=any\nIPAddressAllow=localhost\n")
            subprocess.run(["sudo", "-n", "install", "-D", config,
                            f"/run/systemd/system/{unit}.d/offline.conf"], check=True)
        result = subprocess.run(command, input=payload, stdout=subprocess.PIPE, timeout=300, check=True)
        lines = result.stdout.splitlines()
        assert lines[0] == b"PBS_UPLOAD_READY" and len(lines) == 2 and lines[1].startswith(b"PBS_PAIRING=")
        token = lines[1].removeprefix(b"PBS_PAIRING=").decode("ascii")
        wait_for_state(token, "idle")
        for path in ("/healthz", "/", "/assets/app.js", "/assets/style.css", "/api/history"):
            request(token, path)
        subprocess.run(["systemctl", "is-enabled", "pbs-controller.service"], check=True)
        duplicate = subprocess.run(command, input=payload, capture_output=True, timeout=30)
        assert duplicate.returncode != 0 and b"already exists" in duplicate.stderr
        assert app.check_status(8765, token) == "idle"
        marker = Path("/run/test-pbs-backup")
        assert not marker.exists()
        subprocess.run(["sudo", "-n", "test", "!", "-e", "/etc/sudoers.d/pbs-controller"], check=True)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5)
            try:
                client.connect("/run/pbs-controller-control.sock")
            except PermissionError:
                pass
            else:
                raise AssertionError("Unprivileged runner could connect to control socket")
        print("Offline root install, pairing, UI, idle status and duplicate guard passed.")
        # The test script on this disposable runner only touches a marker and sleeps.
        try:
            request(token, "/api/start", "{}")
            wait_for_state(token, "running")
            for _ in range(50):
                if marker.exists():
                    break
                time.sleep(0.1)
            assert marker.exists()
            request(token, "/api/stop", '{"confirm":true}')
            wait_for_state(token, "idle")
        except Exception:
            subprocess.run(["sudo", "-n", "journalctl", "--no-pager", "-n", "40",
                            "-u", "pbs-controller-control@*.service", "-u", "pbs-truenas-backup.service"])
            raise
        print("Started and stopped the inert fixture without sudo.")


if __name__ == "__main__":
    main()
