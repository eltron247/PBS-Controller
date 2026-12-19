"""Exercise real systemd installation on a disposable GitHub-hosted Ubuntu runner."""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock, patch

from desktop.build import build_payload

with patch.dict(sys.modules, {"webview": Mock()}):
    from desktop import app


def main():
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or sys.platform != "linux":
        raise SystemExit("Requires a disposable GitHub-hosted Linux runner.")
    script = Path("/usr/local/sbin/truenas-backup.sh")
    if script.exists() or Path("/etc/pbs-controller").exists():
        raise SystemExit("The test requires a clean runner.")
    with tempfile.TemporaryDirectory() as directory:
        bundle = Path(directory) / "server.tar.gz"
        build_payload(bundle)
        payload = bundle.read_bytes()
        command = ["/bin/sh", "-c", app.install_command(payload, root=False)]
        missing = subprocess.run(command, input=payload, capture_output=True, timeout=30)
        assert missing.returncode != 0 and b"Expected executable backup script" in missing.stderr
        fixture = Path(directory) / "stub.sh"
        fixture.write_text("#!/bin/sh\ntouch /run/unexpected-pbs-backup\nexit 99\n", encoding="utf-8")
        subprocess.run(["sudo", "-n", "install", "-m", "0755", fixture, script], check=True)
        result = subprocess.run(command, input=payload, stdout=subprocess.PIPE, timeout=300, check=True)
        lines = result.stdout.splitlines()
        assert lines[0] == b"PBS_UPLOAD_READY" and len(lines) == 2 and lines[1].startswith(b"PBS_PAIRING=")
        token = lines[1].removeprefix(b"PBS_PAIRING=").decode("ascii")
        for attempt in range(30):
            try:
                state = app.check_status(8765, token)
                break
            except ConnectionRefusedError:
                if attempt == 29:
                    raise
                time.sleep(0.5)
        assert state == "idle"
        subprocess.run(["systemctl", "is-enabled", "pbs-controller.service"], check=True)
        duplicate = subprocess.run(command, input=payload, capture_output=True, timeout=30)
        assert duplicate.returncode != 0 and b"already exists" in duplicate.stderr
        assert app.check_status(8765, token) == "idle"
        assert not Path("/run/unexpected-pbs-backup").exists()
        print("Verified first install, authenticated status, duplicate protection and idle backup.")


if __name__ == "__main__":
    main()
