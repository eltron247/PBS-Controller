"""Freeze the server on Linux, then embed the same tested archive on Windows."""
from __future__ import annotations

import platform
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAYLOAD = ROOT / "build" / "pbs-server.tar.gz"
DEPLOY_FILES = (
    "deploy/control.sh",
    "deploy/install-pbs.sh",
    "deploy/pbs-controller-control.socket",
    "deploy/pbs-controller-control@.service",
    "deploy/pbs-controller.service",
    "deploy/pbs-truenas-backup.service",
)


def build_payload(destination: Path) -> None:
    if sys.platform != "linux" or platform.machine() != "x86_64":
        raise SystemExit("Build the offline runtime on x86-64 Linux.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--onedir",
        "--name", "pbs-api", "--collect-all", "uvicorn", "--add-data", "web:web",
        "--paths", str(ROOT), "controller/serve.py",
    ], cwd=ROOT, check=True)
    with tarfile.open(destination, "w:gz") as archive:
        for name in DEPLOY_FILES:
            archive.add(ROOT / name, arcname=name)
        archive.add(ROOT / "dist" / "pbs-api", arcname="server")


if __name__ == "__main__":
    if sys.argv[1:] == ["--server"]:
        build_payload(PAYLOAD)
        sys.exit(0)
    if not PAYLOAD.is_file():
        raise SystemExit("Download PBS-Controller-Linux from the matching CI run into build/ first.")
    with tarfile.open(PAYLOAD) as archive:
        for name in (*DEPLOY_FILES, "server/pbs-api", "server/_internal/web/index.html"):
            archive.getmember(name)
        for name in DEPLOY_FILES:
            if archive.extractfile(name).read() != (ROOT / name).read_bytes().replace(b"\r\n", b"\n"):
                raise SystemExit(f"Stale offline bundle: {name} differs from this checkout.")
    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile", "--windowed",
        "--name", "PBS-Controller", "--collect-all", "webview",
        "--add-data", "build/pbs-server.tar.gz:.", *sys.argv[1:], "desktop/app.py",
    ], cwd=ROOT, check=True)
