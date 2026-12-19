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
        return content
    finally:
        client.close()


def repair(payload):
    # Local health checks need loopback in the service's network namespace.
    remote = app.install_command(payload, root=True, repair=True)
    assert "sudo" not in remote and "--repair" in remote
    command = ["sudo", "-n", "systemd-run", "--wait", "--pipe", "--quiet",
               "-p", "IPAddressDeny=any", "-p", "IPAddressAllow=localhost",
               "-p", "InaccessiblePaths=-/usr/bin/sudo -/usr/sbin/visudo -/usr/bin/apt-get -/usr/bin/python3",
               "/bin/sh", "-ec", remote]
    return subprocess.run(command, input=payload, capture_output=True, timeout=90)


def verify_repair(payload, token, script, directory):
    def admin(*args, input=None):
        return subprocess.run(["sudo", "-n", *args], input=input, check=True, stdout=subprocess.PIPE).stdout

    history = request(token, "/api/history")
    assert b'"id":' in history
    log = "/var/log/run-pbs-job.log"
    admin("tee", "-a", log, input=b"preserved log\n")
    original = admin("sha256sum", script, log, "/etc/pbs-controller/controller.env",
                     "/etc/systemd/system/pbs-truenas-backup.service")
    healthy = repair(payload)
    assert healthy.returncode and b"responding now" in healthy.stderr, healthy.stderr
    admin("systemctl", "stop", "pbs-controller.service")
    binary = "/opt/pbs-controller/server/pbs-api"
    admin("chmod", "0644", binary)
    start = subprocess.run(["sudo", "-n", "/bin/sh", "-c", app.start_service_command(True)],
                           capture_output=True, timeout=30)
    assert start.returncode == 44, (start.returncode, start.stderr)

    # Keep the replacement from starting even after restoring the executable.
    override = "/run/systemd/system/pbs-controller.service.d/broken.conf"
    config = Path(directory) / "broken.conf"
    config.write_text("[Service]\nExecStart=\nExecStart=/missing-pbs-test-program\n")
    admin("install", "-m", "0644", config, override)
    admin("systemctl", "daemon-reload")
    failed = repair(payload)
    assert failed.returncode and b"Restoring the previous" in failed.stderr, failed.stderr
    assert not os.access(binary, os.X_OK)
    assert b"PBS_PAIRING=" not in failed.stdout
    admin("unlink", override)
    admin("systemctl", "daemon-reload")
    restored = repair(payload)
    assert restored.returncode == 0, restored.stderr
    assert restored.stdout.splitlines() == [b"PBS_UPLOAD_READY", b"PBS_PAIRING=" + token.encode()]
    wait_for_state(token, "idle")
    assert original == admin("sha256sum", script, log, "/etc/pbs-controller/controller.env",
                             "/etc/systemd/system/pbs-truenas-backup.service")
    assert history == request(token, "/api/history")
    print("Verified healthy refusal, failed start detection, rollback, offline repair and data preservation.")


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
            blocked = repair(payload)
            assert blocked.returncode and b"backup unit is idle" in blocked.stderr, blocked.stderr
            assert app.check_status(8765, token) == "running"
            request(token, "/api/stop", '{"confirm":true}')
            wait_for_state(token, "idle")
        except Exception:
            subprocess.run(["sudo", "-n", "journalctl", "--no-pager", "-n", "40",
                            "-u", "pbs-controller-control@*.service", "-u", "pbs-truenas-backup.service"])
            raise
        print("Started and stopped the inert fixture without sudo.")
        verify_repair(payload, token, script, directory)


if __name__ == "__main__":
    main()
