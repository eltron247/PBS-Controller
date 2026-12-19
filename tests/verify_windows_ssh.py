"""Exercise the launcher's OpenSSH options and fingerprint parser without a server."""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

with patch.dict(sys.modules, {"webview": Mock()}):
    from desktop import app


def main():
    ssh = shutil.which("ssh.exe") or shutil.which("ssh")
    if not ssh:
        raise RuntimeError("OpenSSH client not found on PATH")
    keygen, _ = app.openssh_tools(ssh)
    with tempfile.TemporaryDirectory(prefix="PBS profile ") as tmp:
        pins = Path(tmp) / "known_hosts"
        config = subprocess.check_output(
            [ssh, "-G", "-F", "none", "-o", app.known_hosts_option(pins), "example.invalid"],
            text=True, timeout=12,
        )
        paths = [line.split(maxsplit=1)[1] for line in config.splitlines()
                 if line.startswith("userknownhostsfile ")]
        if len(paths) != 1 or Path(paths[0]) != pins:
            raise AssertionError(f"{ssh} -G expected unquoted {pins}, got {paths!r}")
        print(f"PASS ssh -G preserved the unquoted known_hosts path with spaces: {paths[0]}")

        key = Path(tmp) / "test_key"
        subprocess.run([keygen, "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", str(key)],
                       check=True, timeout=12)
        public = key.with_suffix(".pub")
        expected = subprocess.check_output([keygen, "-lf", str(public)], text=True, timeout=12)
        try:
            fingerprint = app.host_key_fingerprint(keygen, public.read_bytes())
        except RuntimeError as exc:
            raise AssertionError(f"{keygen} stdin fingerprint failed validation, file gave {expected!r}") from exc
        if len(expected.split()) < 2 or fingerprint.split()[1] != expected.split()[1]:
            raise AssertionError(f"{keygen} fingerprint mismatch: stdin {fingerprint!r}, file {expected!r}")
        print(f"PASS ED25519 stdin and file fingerprints match: {fingerprint.split()[1]}")


if __name__ == "__main__":
    main()
