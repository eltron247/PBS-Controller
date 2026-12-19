"""Build the desktop executable with a matching, self-contained server source archive."""
from __future__ import annotations

import io
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAYLOAD = ROOT / "build" / "pbs-server.tar.gz"
SERVER_FILES = (
    "controller/__init__.py",
    "controller/api.py",
    "controller/core.py",
    "deploy/install-pbs.sh",
    "deploy/pbs-controller.service",
    "deploy/pbs-truenas-backup.service",
    "server-requirements.txt",
    "web/index.html",
    "web/assets/app.js",
    "web/assets/style.css",
)


def build_payload(destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(destination, "w:gz") as archive:
        for name in SERVER_FILES:
            data = (ROOT / name).read_bytes().replace(b"\r\n", b"\n")
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))


if __name__ == "__main__":
    build_payload(PAYLOAD)
    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile", "--windowed",
        "--name", "PBS-Controller", "--collect-all", "webview",
        "--add-data", "build/pbs-server.tar.gz:.", *sys.argv[1:], "desktop/app.py",
    ], cwd=ROOT, check=True)
