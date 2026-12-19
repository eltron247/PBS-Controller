"""Exercise real systemd installation on a disposable GitHub-hosted Ubuntu runner."""
import json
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
    return run_installer(payload, remote)


def run_installer(payload, remote, timeout=90):
    command = ["sudo", "-n", "systemd-run", "--wait", "--pipe", "--quiet",
               "-p", "IPAddressDeny=any", "-p", "IPAddressAllow=localhost",
               "-p", "InaccessiblePaths=-/usr/bin/sudo -/usr/sbin/visudo -/usr/bin/apt-get -/usr/bin/python3",
               "/bin/sh", "-ec", remote]
    return subprocess.run(command, input=payload, capture_output=True, timeout=timeout)


def admin(*args, input=None):
    return subprocess.run(["sudo", "-n", *args], input=input, check=True, stdout=subprocess.PIPE).stdout


def verify_repair(payload, token, script, directory):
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


SERVICE = "pbs-controller.service"
BACKUP = "/etc/systemd/system/pbs-truenas-backup.service"
SUDOERS = "/etc/sudoers.d/pbs-controller"
TRIGGER = "/run/test-pbs-finish"


def manual(payload):
    # Extract as root inside the transient unit, just as for desktop setup.
    return run_installer(payload, """
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$work"
tar -xzf -
bash deploy/install-pbs.sh
""")


def verify_backup_unit(payload):
    original = admin("cat", BACKUP)
    try:
        admin("tee", "-a", BACKUP, input=b"\nEnvironment=PBS_TEST_LOCAL=1\n")
        before = admin("sha256sum", BACKUP)
        result = manual(payload)
        assert result.returncode == 0, result.stderr
        assert before == admin("sha256sum", BACKUP), "manual upgrade overwrote local backup unit"
        assert (b"Warning:" in result.stderr and BACKUP.encode() in result.stderr
                and b"/deploy/pbs-truenas-backup.service" in result.stderr), result.stderr
    finally:
        admin("tee", BACKUP, input=original)
        admin("systemctl", "daemon-reload")


LEGACY_GRANT = (b"pbs-controller ALL=(root) NOPASSWD: /usr/bin/systemctl start --no-block "
                b"pbs-truenas-backup.service, /usr/bin/systemctl stop --no-block pbs-truenas-backup.service\n")
LEGACY_TREES = ["/opt/pbs-controller/" + name for name in ("venv", "controller", "web")]


def seed_legacy():
    for tree in LEGACY_TREES:
        admin("mkdir", tree)
        admin("touch", tree + "/legacy")
    admin("tee", SUDOERS, input=LEGACY_GRANT)
    admin("chmod", "0440", SUDOERS)


def legacy_snapshot():
    paths = admin("find", SUDOERS, *LEGACY_TREES, "-printf", "%p %y %m %u %g\n")
    contents = admin("sha256sum", SUDOERS, *(tree + "/legacy" for tree in LEGACY_TREES))
    return paths, contents


def verify_legacy(payload, token):
    custom = LEGACY_GRANT + b"# local policy\n"
    unit = "/etc/systemd/system/" + SERVICE
    admin("systemctl", "stop", SERVICE)
    admin("tee", unit, input=b"""[Unit]
After=network-online.target pbs-truenas-backup.service
[Service]
Type=exec
User=pbs-controller
Group=pbs-controller
WorkingDirectory=/opt/pbs-controller
EnvironmentFile=/etc/pbs-controller/controller.env
ExecStart=/opt/pbs-controller/venv/bin/uvicorn controller.api:app --host 127.0.0.1 --port 8765 --workers 1
[Install]
WantedBy=multi-user.target
""")
    admin("systemctl", "daemon-reload")
    try:
        seed_legacy()
        first = manual(payload)
        assert first.returncode == 0, first.stderr
        wait_for_state(token, "idle")
        admin("systemctl", "is-active", "--quiet", SERVICE)
        retained = admin("sh", "-c", 'for path do if test -e "$path"; then echo "$path"; fi; done',
                         "check", SUDOERS, *LEGACY_TREES).splitlines()

        admin("tee", SUDOERS, input=custom)
        admin("chmod", "0440", SUDOERS)
        second = manual(payload)
        assert second.returncode == 0, second.stderr
        wait_for_state(token, "idle")
        kept = admin("cat", SUDOERS) == custom
        warned = b"Warning:" in second.stderr and SUDOERS.encode() in second.stderr
        assert not retained and kept and warned, (
            f"legacy paths left after healthy upgrade: {retained}, custom kept={kept}, warned={warned}")
    finally:
        admin("rm", "-f", SUDOERS)


def verify_manual_failure(payload, token):
    override = "/run/systemd/system/pbs-controller.service.d/broken.conf"
    # Keep Type=exec active without HTTP so only the readiness probe can detect failure.
    admin("tee", override, input=b"[Service]\nExecStart=\nExecStart=/usr/bin/sleep infinity\n")
    try:
        admin("systemctl", "daemon-reload")
        seed_legacy()
        before = legacy_snapshot()
        result = manual(payload)
        installed = any(line.startswith(b"Installed.") for line in result.stdout.splitlines())
        assert result.returncode and not installed and b"API health check failed" in result.stderr, (
            result.returncode, installed, result.stderr)
        assert legacy_snapshot() == before, "failed upgrade changed legacy files or permissions"
    finally:
        admin("rm", "-rf", *LEGACY_TREES)
        admin("rm", "-f", SUDOERS)
        admin("unlink", override)
        admin("systemctl", "daemon-reload")
        admin("systemctl", "reset-failed", SERVICE)
        admin("systemctl", "restart", SERVICE)
        wait_for_state(token, "idle")


def completed_run(token, run_id):
    for _ in range(60):
        runs = json.loads(request(token, "/api/history"))["runs"]
        if runs and runs[0]["id"] == run_id and runs[0]["status"] not in ("starting", "running"):
            assert runs[0]["status"] == "completed" and runs[0]["exit_code"] == 0, runs
            return runs[0]
        time.sleep(0.25)
    raise AssertionError(f"Expected completion of {run_id}, observed {runs}")


def verify_completion(token, offline=False):
    run_id = json.loads(request(token, "/api/start", "{}"))["id"]
    wait_for_state(token, "running")
    running = json.loads(request(token, "/api/status"))["run"]
    assert running["id"] == run_id and running["status"] == "running", running
    try:
        if offline:
            # Prevent the background reconciler racing the restart.
            admin("systemctl", "stop", SERVICE)
        admin("touch", TRIGGER)
        if offline:
            for _ in range(60):
                if admin("systemctl", "show", "-p", "ActiveState", "--value",
                         "pbs-truenas-backup.service").strip() == b"inactive":
                    break
                time.sleep(0.1)
            else:
                raise AssertionError("Backup did not finish while controller was stopped")
        else:
            completed_run(token, run_id)
    finally:
        admin("systemctl", "restart", SERVICE)
        admin("rm", "-f", TRIGGER)
        admin("/opt/pbs-controller/server/pbs-api", "--wait-ready")
    history = completed_run(token, run_id)
    status = json.loads(request(token, "/api/status"))
    assert status["run"] == history, (history, status)
    if offline:
        return  # M8b reports whether the unobserved finish was recovered.
    # A persisted SQLite row alone does not prove systemd retained the result.
    state = status["systemd"]
    assert state["result"] == "success" and state["exit_code"] == 0, (history, state)


def verify_upgrades(payload, token):
    failures = []
    for name, check, args in (
        ("M2", verify_backup_unit, (payload,)),
        ("M5", verify_manual_failure, (payload, token)),
        ("P2", verify_legacy, (payload, token)),
        ("M8", verify_completion, (token,)),
        ("M8b", verify_completion, (token, True)),
    ):
        try:
            # Rapid consecutive upgrades can hit the per-unit start limit.
            admin("systemctl", "reset-failed", SERVICE)
            check(*args)
        except Exception as exc:
            if name != "M8b":
                failures.append(name)
            print(f"CHECK {name} FAIL: {exc!r}", flush=True)
        else:
            print(f"CHECK {name} PASS", flush=True)
    if failures:
        raise AssertionError("Failed checks: " + ", ".join(failures))


def main():
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or sys.platform != "linux":
        raise SystemExit("Requires a disposable GitHub-hosted Linux runner.")
    script = Path("/usr/local/sbin/truenas-backup.sh")
    if script.exists() or Path("/etc/pbs-controller").exists():
        raise SystemExit("The test requires a clean runner.")
    with tempfile.TemporaryDirectory() as directory:
        payload = PAYLOAD.read_bytes()
        # Keep missing-script and duplicate checks isolated even from host loopback.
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
        fixture.write_text("#!/bin/sh\ntouch /run/test-pbs-backup\nfor i in $(seq 1 900); do\n"
                           "  test ! -f /run/test-pbs-finish || exit 0\n"
                           "  sleep 0.1\ndone\nexit 1\n", encoding="utf-8")
        subprocess.run(["sudo", "-n", "install", "-m", "0755", fixture, script], check=True)
        for unit in ("pbs-controller.service", "pbs-controller-control@.service"):
            config = Path(directory) / "offline.conf"
            config.write_text(f"[Service]\nInaccessiblePaths={masked}\nIPAddressDeny=any\nIPAddressAllow=localhost\n")
            subprocess.run(["sudo", "-n", "install", "-D", config,
                            f"/run/systemd/system/{unit}.d/offline.conf"], check=True)
        # A successful install now probes the host API on loopback.
        result = run_installer(payload, remote, timeout=300)
        assert result.returncode == 0, result.stderr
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
        verify_upgrades(payload, token)


if __name__ == "__main__":
    main()
