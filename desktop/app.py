"""Windows desktop wrapper: WebView2 + a host-key-verified SSH tunnel to PBS."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException
from pathlib import Path

import webview

CONFIG_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / "PBS-Controller"
CONFIG = CONFIG_DIR / "config.json"
KNOWN_HOSTS = Path.home() / ".ssh" / "known_hosts"
DEFAULTS = {
    "host": "pbs",
    "user": "pbs-tunnel",
    "ssh_port": 22,
    "remote_port": 8765,
    "identity_file": "",
    "auth_method": "key",
    "remember_password": False,
    "start_service": None,
}


@dataclass
class Connection:
    settings: dict
    password: str | None = field(default=None, repr=False)
    changed: bool = False


class AuthenticationError(RuntimeError):
    pass


class ControllerUnavailable(RuntimeError):
    pass


class ControllerMissing(RuntimeError):
    pass


class ControllerBroken(RuntimeError):
    """The remote service manager reported a controller startup failure."""


def should_start_service(settings: dict) -> bool:
    choice = settings.get("start_service")
    return settings["user"] == "root" if choice is None else choice


def message(title: str, msg: str) -> None:
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(title, msg, parent=root)
        root.destroy()
    except Exception:
        print(title + ": " + msg, file=sys.stderr)


def ask_config(settings: dict | None = None, problem: str = "") -> Connection:
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk

    class ConnectionDialog(simpledialog.Dialog):
        def body(self, frame):
            self.inputs = {}
            defaults = settings or DEFAULTS
            self.username = tk.StringVar(value=defaults["user"])
            self.start_service = tk.BooleanVar(value=should_start_service(defaults))
            self.automatic_start_choice = defaults["start_service"] is None
            self.username.trace_add("write", self.update_start_choice)
            fields = (
                ("host", "PBS hostname or IP"),
                ("user", "SSH username"),
                ("password", "SSH password"),
                ("identity_file", "SSH private key (optional)"),
                ("ssh_port", "SSH port"),
                ("remote_port", "Controller port"),
            )
            if problem:
                ttk.Label(frame, text=problem, wraplength=480, justify="left").grid(
                    row=0, columnspan=3, sticky="w", padx=8, pady=(5, 10),
                )
            row = 1
            for key, label in fields:
                ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=8, pady=4)
                entry = ttk.Entry(frame, width=36, show="*" if key == "password" else "")
                if key == "user":
                    entry.configure(textvariable=self.username)
                elif key != "password":
                    entry.insert(0, str(defaults[key]))
                entry.grid(row=row, column=1, sticky="ew", padx=8, pady=4)
                self.inputs[key] = entry
                if key == "identity_file":
                    ttk.Button(frame, text="Browse…", command=self.browse).grid(row=row, column=2, padx=(0, 8))
                if key == "password":
                    self.remember = tk.BooleanVar(value=defaults["remember_password"])
                    row += 1
                    ttk.Checkbutton(frame, text="Remember SSH password", variable=self.remember).grid(
                        row=row, column=1, sticky="w", padx=8,
                    )
                    row += 1
                    ttk.Label(frame, text="Leave the password blank to use an SSH key or agent.").grid(
                        row=row, column=1, columnspan=2, sticky="w", padx=8, pady=(0, 5),
                    )
                row += 1
            ttk.Checkbutton(frame, text="Start or offer to install or repair the controller (SSH administrator)",
                            variable=self.start_service, command=self.choose_start_option).grid(
                row=row, columnspan=3, sticky="w", padx=8, pady=5,
            )
            frame.columnconfigure(1, weight=1)
            return self.inputs["password" if settings and settings["auth_method"] == "password" else "host"]

        def update_start_choice(self, *_):
            if self.automatic_start_choice:
                self.start_service.set(self.username.get().strip() == "root")

        def choose_start_option(self):
            self.automatic_start_choice = False

        def browse(self):
            path = filedialog.askopenfilename(parent=self, title="Choose an SSH private key")
            if path:
                entry = self.inputs["identity_file"]
                entry.delete(0, tk.END)
                entry.insert(0, path)

        def buttonbox(self):
            buttons = ttk.Frame(self, padding=8)
            ttk.Button(buttons, text="Connect", command=self.ok).pack(side="left", padx=4)
            ttk.Button(buttons, text="Cancel", command=self.cancel).pack(side="left", padx=4)
            self.bind("<Return>", self.ok)
            self.bind("<Escape>", self.cancel)
            buttons.pack()

        def validate(self):
            password = self.inputs["password"].get() or None
            candidate = {key: entry.get().strip() for key, entry in self.inputs.items() if key != "password"}
            candidate.update(auth_method="password" if password else "key",
                             remember_password=bool(password and self.remember.get()),
                             start_service=self.start_service.get())
            try:
                validate_config(candidate)
                if password is not None:
                    password_input(password)
            except ValueError as exc:
                messagebox.showerror("PBS Controller", str(exc), parent=self)
                return False
            self.result = Connection(candidate, password, changed=True)
            return True

    root = tk.Tk()
    root.withdraw()
    try:
        dialog = ConnectionDialog(root, "PBS Controller")
    finally:
        root.destroy()
    if dialog.result is None:
        raise SystemExit(0)
    return dialog.result


def save_config(settings: dict) -> None:
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    pending = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=CONFIG.parent, delete=False) as file:
            pending = Path(file.name)
            json.dump(settings, file, indent=2)
        pending.replace(CONFIG)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def load_config(edit: bool = False) -> Connection:
    try:
        saved = json.loads(CONFIG.read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            raise ValueError("Invalid connection settings")
        settings = {**DEFAULTS, **saved}
        validate_config(settings)
    except FileNotFoundError:
        return ask_config()
    except (OSError, ValueError):
        return ask_config(problem="The saved connection settings could not be read. Enter your connection details to continue.")
    if edit:
        return ask_config(settings)
    if settings["auth_method"] == "password":
        password = read_credential(ssh_password_target(settings)) if settings["remember_password"] else None
        return Connection(settings, password) if password else ask_config(settings, "Enter your SSH password to continue.")
    return Connection(settings)


def validate_config(settings: dict) -> None:
    host, user = settings.get("host", ""), settings.get("user", "")
    if (not isinstance(host, str) or not isinstance(user, str) or not host or not user
            or not re.fullmatch(r"[A-Za-z0-9_:.-]+", host) or host.startswith("-") or user.startswith("-")
            or "@" in host + user or any(c.isspace() or ord(c) < 32 or c == "\x7f" for c in host + user)):
        raise ValueError("Enter a valid PBS hostname or IP and SSH username.")
    if not isinstance(settings.get("identity_file", ""), str):
        raise ValueError("Enter a path to your SSH private key or leave it blank.")
    if settings.get("auth_method") not in ("key", "password") or not isinstance(settings.get("remember_password"), bool):
        raise ValueError("Invalid SSH authentication settings.")
    if settings.get("start_service") is not None and not isinstance(settings["start_service"], bool):
        raise ValueError("Invalid controller service startup setting.")
    for port_name in ("ssh_port", "remote_port"):
        label = "SSH port" if port_name == "ssh_port" else "Controller port"
        try:
            port = int(str(settings[port_name]))
        except ValueError:
            raise ValueError(f"{label} must be a number between 1 and 65535.") from None
        if port < 1 or port > 65535:
            raise ValueError(f"{label} must be between 1 and 65535.")
        settings[port_name] = port


def free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def password_input(password: str) -> bytes:
    encoded = password.encode("utf-8")
    if not encoded or len(encoded) > 1022 or any(char in password for char in "\r\n\0"):
        raise ValueError("Enter an SSH password on one line, up to 1022 UTF-8 bytes.")
    return encoded + b"\n"


def askpass() -> int:
    """Relay one password from the SSH process's inherited pipe to its askpass output pipe."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    if (len(sys.argv) != 2 or not sys.argv[1].rstrip().endswith("'s password:")
            or os.environ.get("SSH_ASKPASS_PROMPT") == "confirm"):
        return 1
    # A windowed Python process can lack sys.stdin/sys.stdout even with valid Windows handles.
    get_handle = ctypes.WinDLL("kernel32", use_last_error=True).GetStdHandle
    get_handle.argtypes = (wintypes.DWORD,)
    get_handle.restype = wintypes.HANDLE
    try:
        with os.fdopen(msvcrt.open_osfhandle(get_handle(-10), os.O_RDONLY | os.O_BINARY), "rb") as source:
            value = source.readline(1024)
        if not 1 < len(value) <= 1023 or not value.endswith(b"\n"):
            return 1
        with os.fdopen(msvcrt.open_osfhandle(get_handle(-11), os.O_WRONLY | os.O_BINARY), "wb") as sink:
            sink.write(value)
    except (OSError, TypeError, ValueError):
        return 1
    return 0


class Tunnel:
    """Continuously drain SSH diagnostics, retaining at most 64 KiB."""

    def __init__(self, proc: subprocess.Popen):
        self.proc = proc
        self._tail = deque(maxlen=16)
        self._tail_lock = threading.Lock()
        self._reader = threading.Thread(target=self._drain, name="ssh-stderr", daemon=True)
        self._reader.start()

    def _drain(self) -> None:
        while chunk := self.proc.stderr.read1(4096):
            with self._tail_lock:
                self._tail.append(chunk)

    def error_tail(self) -> str:
        with self._tail_lock:
            return b"".join(self._tail).decode("utf-8", errors="replace")[-1200:]

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=4)
        self._reader.join(timeout=1)
        self.proc.stderr.close()


def confirm_host_key(host: str, port: int, fingerprints: list[str]) -> bool:
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.withdraw()
    try:
        return messagebox.askyesno(
            "Verify PBS SSH host keys",
            f"Server: {host}   Port: {port}\n\n" + "\n".join(fingerprints)
            + "\n\nCompare EVERY fingerprint on the PBS console using:\n"
              "ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub\n"
              "For RSA or ECDSA replace ed25519 with rsa or ecdsa.\n"
              "If any key differs or cannot be verified, choose No.\n\nTrust all these keys?",
            default=messagebox.NO, parent=root,
        )
    finally:
        root.destroy()


def openssh_tools(ssh: str) -> tuple[str, str]:
    directory = Path(ssh).absolute().parent
    suffix = ".exe" if os.name == "nt" else ""
    keygen = directory / ("ssh-keygen" + suffix)
    keyscan = directory / ("ssh-keyscan" + suffix)
    for tool in (keygen, keyscan):
        if not tool.is_file() or not os.access(tool, os.X_OK):
            raise RuntimeError(f"Required OpenSSH tool missing or not executable next to {ssh}: {tool}")
    return str(keygen), str(keyscan)


def host_key_tool(args: list[str], data: bytes = b"") -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, input=data, capture_output=True, timeout=12,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Cannot verify SSH host keys with {args[0]}: {exc}") from exc


def host_key_fingerprint(keygen: str, key: bytes) -> str:
    result = host_key_tool([keygen, "-E", "sha256", "-lf", "-"], key)
    if result.returncode or not re.fullmatch(rb"\d+ SHA256:[A-Za-z0-9+/]{43} .*\([A-Z0-9]+\)", result.stdout.strip()):
        raise RuntimeError("Could not verify an SSH host key fingerprint.")
    return result.stdout.strip().decode("ascii")


def ensure_host_key(ssh: str, host: str, port: int) -> None:
    keygen, keyscan = openssh_tools(ssh)
    target = host if port == 22 else f"[{host}]:{port}"
    if KNOWN_HOSTS.exists():
        lookup = host_key_tool([keygen, "-F", target, "-f", str(KNOWN_HOSTS)])
        if lookup.returncode == 0:
            return
        if lookup.returncode != 1 or lookup.stderr:
            raise RuntimeError(f"Cannot check SSH host keys in {KNOWN_HOSTS}.")

    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("SSH host key missing. Reopen the launcher to verify the server.")

    scan = host_key_tool([keyscan, "-T", "5", "-p", str(port), "-t", "ed25519,ecdsa,rsa", host])
    if scan.returncode or not scan.stdout.strip():
        raise RuntimeError(f"No SSH host keys obtained from {host} port {port}. Check the address and SSH service.")

    entries, fingerprints = [], []
    for line in scan.stdout.splitlines():
        fields = line.split()
        if not fields or fields[0].startswith(b"#"):
            continue
        # Never copy a scanner-supplied host pattern or comment into known_hosts or the dialog.
        if len(fields) != 3 or not re.fullmatch(rb"ssh-(ed25519|rsa)|ecdsa-sha2-nistp(256|384|521)", fields[1]):
            raise RuntimeError("Invalid SSH host key scan.")
        key = b" ".join(fields[1:]) + b"\n"
        entries.append(target.encode("ascii") + b" " + key)
        fingerprints.append(host_key_fingerprint(keygen, key))
    if not entries:
        raise RuntimeError("No SSH host keys found.")
    if confirm_host_key(host, port, fingerprints) is not True:
        raise RuntimeError("SSH host keys were not confirmed. Connection cancelled.")
    KNOWN_HOSTS.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with KNOWN_HOSTS.open("ab") as stream:
        stream.write(b"\n" + b"".join(entries))


def known_hosts_option(path: Path) -> str:
    return f'UserKnownHostsFile="{path.as_posix()}"'


def ssh_parameters(settings: dict, options: list[str], password: str | None, command: str | None):
    ssh = shutil.which("ssh.exe") or shutil.which("ssh")
    if not ssh:
        raise RuntimeError("Windows OpenSSH client not found on PATH. Install the Windows OpenSSH Client.")
    validate_config(settings)
    host, port = settings["host"].lower(), settings["ssh_port"]
    ensure_host_key(ssh, host, port)
    dest = settings["user"] + "@" + host
    args = [
        ssh, "-T", "-F", "none",
        "-o", "StrictHostKeyChecking=yes", "-o", "GlobalKnownHostsFile=none",
        "-o", known_hosts_option(KNOWN_HOSTS),
        "-o", "UpdateHostKeys=no",
        "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-p", str(port),
        *options,
    ]
    env = None
    payload = None
    if password is None:
        args.extend(["-o", "BatchMode=yes"])
        if settings["identity_file"]:
            args.extend(["-i", settings["identity_file"]])
    else:
        payload = password_input(password)
        helper = Path(sys.executable)
        if not getattr(sys, "frozen", False):
            helper = Path(__file__).resolve().parents[1] / "dist" / "PBS-Controller.exe"
        if not helper.is_file():
            raise RuntimeError("Build the Windows executable to use SSH password sign-in when running from source.")
        args.extend(["-o", "BatchMode=no", "-o", "PreferredAuthentications=password",
                     "-o", "PasswordAuthentication=yes", "-o", "NumberOfPasswordPrompts=1",
                     "-o", "StdinNull=no", "-o", "ControlPath=none"])
        env = {**os.environ, "SSH_ASKPASS": str(helper), "SSH_ASKPASS_REQUIRE": "force",
               "PBS_CONTROLLER_ASKPASS": "1"}
        env.pop("SSH_ASKPASS_PROMPT", None)
    args.extend(["--", dest])
    if command is not None:
        args.append(command)
    return args, env, payload


def open_ssh(settings: dict, options: list[str], password: str | None, command: str | None = None) -> Tunnel:
    args, env, payload = ssh_parameters(settings, options, password, command)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        args, stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=flags, env=env,
    )
    tunnel = Tunnel(proc)
    if payload is not None:
        try:
            with proc.stdin as source:
                source.write(payload)
        except BrokenPipeError:
            pass  # Read OpenSSH's diagnostic below if it already exited.
        except OSError:
            tunnel.close()
            raise
    return tunnel


def forwarding_failures(detail: str) -> list[str]:
    return [line for line in detail.casefold().splitlines() if line.startswith("channel ") and "open failed:" in line]


def start_tunnel(settings: dict, local_port: int, stopping: threading.Event | None = None,
                 *, password: str | None = None, fail_fast_on_refusal: bool = False) -> Tunnel:
    validate_config(settings)
    options = ["-N", "-o", "ExitOnForwardFailure=yes",
               "-L", f"127.0.0.1:{local_port}:127.0.0.1:{settings['remote_port']}"]
    tunnel = open_ssh(settings, options, password)
    deadline = time.monotonic() + 12
    reached_endpoint = False
    while time.monotonic() < deadline:
        if stopping is not None and stopping.is_set():
            break
        if tunnel.proc.poll() is not None:
            tunnel.close()
            detail = tunnel.error_tail()
            if any(warning in detail for warning in (
                "REMOTE HOST IDENTIFICATION HAS CHANGED", "POSSIBLE DNS SPOOFING", "REVOKED HOST KEY",
            )):
                raise RuntimeError(
                    "The server's SSH identity no longer matches the trusted key. "
                    "Ask the PBS administrator to check the server identity, or select a different server."
                )
            if password is not None and "permission denied" in detail.casefold():
                raise AuthenticationError("SSH rejected the sign-in. Check the username and SSH password.\n\n" + detail)
            if any(line.startswith("ssh: connect to host ") and "connection refused" in line
                   for line in detail.casefold().splitlines()):
                raise RuntimeError(f"Windows could not connect to SSH on {settings['host']} port {settings['ssh_port']}. "
                                   "Check that the SSH service is listening on that port.")
            raise RuntimeError("SSH could not connect. Check the address and your SSH sign-in details.\n\n" + detail)
        connection = HTTPConnection("127.0.0.1", local_port, timeout=0.3)
        try:
            connection.request("GET", "/healthz")
            response = connection.getresponse()
            reached_endpoint = True
            if response.status == 200:
                return tunnel
        except (OSError, HTTPException):
            pass
        finally:
            connection.close()
        if fail_fast_on_refusal and any("connection refused" in line for line in forwarding_failures(tunnel.error_tail())):
            break
        time.sleep(0.15)
    tunnel.close()
    detail = tunnel.error_tail()
    channel_errors = forwarding_failures(detail)
    endpoint = f"127.0.0.1:{settings['remote_port']}"
    if any("connection refused" in line for line in channel_errors):
        raise ControllerUnavailable(f"SSH sign-in succeeded, but the PBS server refused the connection to {endpoint}.\n\n"
                                    "Check that pbs-controller.service is installed and running on PBS, and that its listening "
                                    "port matches Controller port below.")
    if any("administratively prohibited" in line for line in channel_errors):
        raise RuntimeError(f"SSH sign-in succeeded, but the server blocked forwarding to {endpoint}.\n\n"
                           "The PBS SSH account needs permission to forward to this address and port.")
    if reached_endpoint and not channel_errors:
        raise ControllerUnavailable(f"The controller at {endpoint} did not pass its health check.")
    diagnostics = "\n".join(dict.fromkeys(detail.splitlines()))
    raise RuntimeError("The PBS Controller service did not respond through SSH. "
                       "Check that the service is running and the controller port is correct.\n\n" + diagnostics)


def start_service_command(root: bool) -> str:
    # Reserve 42 and 44 for explicit remote results. Keep SSH, authorization
    # and systemd communication errors out of the repair path.
    prefix = "" if root else "/usr/bin/sudo -n "
    return f"""export LC_ALL=C
state=$(/usr/bin/systemctl show --property=LoadState --value pbs-controller.service)
case "$state" in
  not-found) exit 42 ;;
  bad-setting|error) exit 44 ;;
  loaded) ;;
  *) echo "Cannot start controller (systemd load state: $state)." >&2; exit 1 ;;
esac
detail=$(/usr/bin/timeout 20 {prefix}/usr/bin/systemctl --no-ask-password start pbs-controller.service 2>&1) && exit 0
result=$?
echo "$detail" >&2
case "$detail" in
  *sudo:*|*denied*|*authentication*|*"Failed to connect"*|*"not permitted"*|*masked*) exit 1 ;;
esac
if [ "$result" = 124 ] || [ "$result" = 1 ]; then exit 44; fi
exit 1"""


def start_controller_service(settings: dict, password: str | None) -> None:
    validate_config(settings)
    ssh = open_ssh(settings, [], password, start_service_command(settings["user"] == "root"))
    try:
        result = ssh.proc.wait(timeout=25)
    except subprocess.TimeoutExpired:
        raise RuntimeError("Timed out waiting for the PBS Controller service to start. Retry to check its health.") from None
    finally:
        ssh.close()
    if result == 42:
        raise ControllerMissing("pbs-controller.service is missing on this host.")
    if result == 44:
        raise ControllerBroken(ssh.error_tail().strip() or "Systemd could not start pbs-controller.service.")
    if result != 0:
        detail = ssh.error_tail()
        if not detail:
            detail = "Check that the SSH account can run the service start command on PBS."
        raise RuntimeError("PBS did not start pbs-controller.service.\n\n" + detail)


def controller_target(settings: dict) -> str:
    return (f"PBS Controller:{settings['user']}@{settings['host'].casefold()}:"
            f"{settings['ssh_port']}/{settings['remote_port']}")


def server_payload() -> bytes:
    directory = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1] / "build"
    return (directory / "pbs-server.tar.gz").read_bytes()


def install_command(payload: bytes, root: bool, *, repair: bool = False) -> str:
    digest = hashlib.sha256(payload).hexdigest()
    script = f"""set -eu
export LC_ALL=C
umask 022
work=$(mktemp -d /tmp/pbs-controller.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
cd "$work"
echo PBS_UPLOAD_READY
cat > server.tar.gz
echo '{digest}  server.tar.gz' | sha256sum --check --status || exit 43
tar -xzf server.tar.gz
/bin/bash deploy/install-pbs.sh {"--repair" if repair else "--first-install"}
"""
    sudo = "" if root else "/usr/bin/sudo -n "
    return f"exec {sudo}/bin/bash -c {shlex.quote(script)}"


def install_controller(settings: dict, password: str | None, *, repair: bool = False) -> str:
    validate_config(settings)
    payload = server_payload()
    command = install_command(payload, settings["user"] == "root", repair=repair)
    args, env, login = ssh_parameters(settings, ["-o", "StdinNull=no"], password, command)
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=env) as proc:
        ssh = Tunnel(proc)
        # Wait for the authenticated session before writing any archive bytes to the
        # pipe used by Windows OpenSSH's password helper. Bound stalled setup as well.
        timeout = threading.Timer(300, proc.kill)
        timeout.start()
        try:
            try:
                with proc.stdin:
                    if login:
                        proc.stdin.write(login)
                        proc.stdin.flush()
                    for line in proc.stdout:
                        if line.strip() == b"PBS_UPLOAD_READY":
                            proc.stdin.write(payload)
                            break
            except BrokenPipeError:
                pass
            pairing = None
            for line in proc.stdout:
                if line.startswith(b"PBS_PAIRING="):
                    pairing = line.strip().removeprefix(b"PBS_PAIRING=")
            result = proc.wait()
        finally:
            timeout.cancel()
            ssh.close()
    if result == 43:
        raise RuntimeError("PBS could not verify the uploaded controller files. Reconnect to retry.")
    if result == 44 and not repair:
        raise ControllerBroken(ssh.error_tail().strip() or "The newly installed controller failed to start.")
    if result != 0:
        detail = ssh.error_tail().strip() or "The connection timed out or the administrator command was denied."
        raise RuntimeError("Controller setup failed.\n\n" + detail)
    if not pairing or not re.fullmatch(rb"[!-~]{32,1024}", pairing):
        raise RuntimeError("PBS did not return a valid controller pairing token. Reconnect to check the service.")
    return pairing.decode("ascii")


def offer_install(settings: dict, password: str | None, *, repair_reason: str | None = None) -> str:
    import tkinter as tk
    from concurrent.futures import ThreadPoolExecutor
    from tkinter import messagebox, ttk

    if settings["remote_port"] != DEFAULTS["remote_port"]:
        raise RuntimeError("Installation and repair use controller port 8765. Check your port and reconnect.")
    repair = repair_reason is not None
    root = tk.Tk()
    root.withdraw()
    try:
        host = settings["host"]
        if repair:
            title = "Repair PBS Controller?"
            prompt = (f"The controller on {host} failed to start or respond.\n\n{repair_reason}\n\n"
                      "Reinstall the bundled controller offline, restart it and reconnect? "
                      "Repair preserves the backup script, log, history and valid pairing token. "
                      "It does not start or stop a backup.")
        else:
            title = "Install PBS Controller?"
            prompt = (f"The controller is missing on {host}. Install and start it now?\n\n"
                      "Setup installs the offline runtime, service account and service units, "
                      "then pairs this Windows account. The existing TrueNAS backup script is required. "
                      "Setup does not start a backup.")
        if not messagebox.askyesno(title, prompt, parent=root, default="no"):
            raise SystemExit(0)
        root.title("PBS Controller")
        root.protocol("WM_DELETE_WINDOW", lambda: None)
        action = "Repairing" if repair else "Installing"
        ttk.Label(root, text=f"{action} and starting PBS Controller on {host}…", padding=16).pack()
        progress = ttk.Progressbar(root, mode="indeterminate")
        progress.pack(fill="x", padx=16, pady=(0, 16))
        progress.start()
        root.deiconify()
        with ThreadPoolExecutor(max_workers=1) as executor:
            task = executor.submit(install_controller, settings, password, repair=repair)

            def check_progress():
                if task.done():
                    root.quit()
                else:
                    root.after(150, check_progress)

            root.after(150, check_progress)
            root.mainloop()
            return task.result()
    finally:
        root.destroy()


def connect_controller(settings: dict, port: int, password: str | None) -> Tunnel:
    auto_start = should_start_service(settings)
    try:
        return start_tunnel(settings, port, password=password, fail_fast_on_refusal=auto_start)
    except ControllerUnavailable:
        if not auto_start:
            raise
    try:
        try:
            start_controller_service(settings, password)
        except ControllerMissing:
            token = offer_install(settings, password)
            if not write_credential(controller_target(settings), settings["user"], token):
                raise RuntimeError("PBS installed the controller, but Windows could not save the pairing token.")
        return start_tunnel(settings, port, password=password)
    except (ControllerBroken, ControllerUnavailable) as exc:
        if settings["remote_port"] != DEFAULTS["remote_port"]:
            raise
        token = offer_install(settings, password, repair_reason=str(exc))
    # Only one repair per connection attempt. Verify the repaired API before
    # replacing a saved credential or opening the dashboard.
    tunnel = start_tunnel(settings, port, password=password)
    try:
        check_status(port, token)
        if not write_credential(controller_target(settings), settings["user"], token):
            raise RuntimeError("Repair succeeded, but Windows could not save the pairing token.")
    except Exception:
        tunnel.close()
        raise
    return tunnel


class TunnelSupervisor:
    def __init__(self, settings: dict, port: int, password: str | None = None):
        self.settings, self.port = settings, port
        self.password = password
        self.stopping = threading.Event()
        self.tunnel = connect_controller(settings, port, password)
        self.worker = threading.Thread(target=self._supervise, name="ssh-supervisor", daemon=True)
        self.worker.start()

    def _supervise(self) -> None:
        backoff = 1
        connected_at = time.monotonic()
        try:
            while not self.stopping.wait(0.5):
                if self.tunnel is not None:
                    if self.tunnel.proc.poll() is None:
                        if time.monotonic() - connected_at >= 30:
                            backoff = 1
                        continue
                    self.tunnel.close()
                    self.tunnel = None
                if self.stopping.wait(backoff):
                    break
                try:
                    self.tunnel = start_tunnel(self.settings, self.port, self.stopping, password=self.password)
                    connected_at = time.monotonic()
                except AuthenticationError:
                    break  # A saved password may have changed. Avoid repeated rejected attempts.
                except (RuntimeError, OSError):
                    pass  # Existing page polling recovers when SSH/controller returns.
                backoff = min(30, backoff * 2)
        finally:
            if self.tunnel is not None:
                self.tunnel.close()

    def close(self) -> None:
        self.stopping.set()
        self.worker.join()


def read_credential(target: str) -> str | None:
    from win32ctypes.pywin32 import pywintypes, win32cred

    try:
        stored = win32cred.CredRead(target, win32cred.CRED_TYPE_GENERIC)
        return stored["CredentialBlob"].decode("utf-16-le") if stored else None
    except (pywintypes.error, UnicodeDecodeError):
        return None


def write_credential(target: str, username: str, secret: str) -> bool:
    from win32ctypes.pywin32 import pywintypes, win32cred

    try:
        win32cred.CredWrite({
            "Type": win32cred.CRED_TYPE_GENERIC,
            "TargetName": target,
            "UserName": username,
            "CredentialBlob": secret,
            "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
        })
    except pywintypes.error:
        return False
    return True


def ssh_password_target(settings: dict) -> str:
    return f"PBS Controller SSH:{settings['user']}@{settings['host'].casefold()}:{settings['ssh_port']}"


def save_connection(connection: Connection) -> None:
    from win32ctypes.pywin32 import pywintypes, win32cred

    settings = connection.settings
    target = ssh_password_target(settings)
    if settings["remember_password"] and connection.password is not None:
        if not write_credential(target, settings["user"], connection.password):
            settings["remember_password"] = False
            message("PBS Controller", "Connected, but Windows Credential Manager could not save the SSH password.")
    else:
        try:
            win32cred.CredDelete(target, win32cred.CRED_TYPE_GENERIC)
        except pywintypes.error as exc:
            if exc.winerror != 1168:  # ERROR_NOT_FOUND
                message("PBS Controller", "Connected, but Windows Credential Manager could not remove the saved SSH password.")
    save_config(settings)


def remember_token(window, url: str, settings: dict) -> None:
    target = controller_target(settings)
    saved = read_credential(target) or ""

    def save_controller_token(token: str) -> bool:
        if (window.get_current_url() not in (url, url + "/") or not isinstance(token, str)
                or not 32 <= len(token) <= 1024 or not token.isascii() or not token.isprintable()):
            return False
        return write_credential(target, settings["user"], token)

    def attach_to_dashboard() -> None:
        if window.get_current_url() not in (url, url + "/"):
            return
        # The existing dashboard keeps this token in sessionStorage after successful sign-in.
        # This also works with dashboards served by older installations on PBS.
        window.run_js(f"""(() => {{
            if (location.origin !== {json.dumps(url)} || location.pathname !== "/") return;
            const overlay = document.getElementById("login-overlay");
            const form = document.getElementById("login-form");
            const input = document.getElementById("token");
            if (!overlay || !form || !input) return;
            const key = "pbs-controller-token";
            let lastSaved = {json.dumps(saved)};
            const remember = () => {{
                const token = sessionStorage.getItem(key);
                if (!overlay.hidden || !token || token === lastSaved) return;
                lastSaved = token;
                window.pywebview.api.save_controller_token(token).then(ok => {{
                    if (!ok) alert("Signed in, but the token could not be saved to Windows Credential Manager.");
                }});
            }};
            new MutationObserver(remember).observe(overlay, {{ attributeFilter: ["hidden"] }});
            remember();
            if (lastSaved && !sessionStorage.getItem(key) && !input.value) {{
                input.value = lastSaved;
                form.requestSubmit();
                input.value = "";
            }}
        }})()""")

    window.expose(save_controller_token)
    window.events.loaded += attach_to_dashboard


def check_status(port: int, token: str) -> str:
    connection = HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request("GET", "/api/status", headers={"Authorization": "Bearer " + token})
        response = connection.getresponse()
        if response.status == 401:
            raise AuthenticationError("The controller rejected the access token.")
        if response.status != 200:
            raise RuntimeError(f"The controller status check returned HTTP {response.status}.")
        data = json.loads(response.read(65536))
        if (not isinstance(data, dict) or data.get("unit") != "pbs-truenas-backup.service"
                or data.get("state") not in ("idle", "running", "starting", "failed")):
            raise RuntimeError("The response did not identify the TrueNAS backup service.")
        return data["state"]
    except (HTTPException, ValueError) as exc:
        raise RuntimeError("PBS returned an invalid response to the status check.") from exc
    finally:
        connection.close()


def test_server(settings: dict, port: int) -> None:
    import tkinter as tk
    from tkinter import messagebox, simpledialog

    target = controller_target(settings)
    token = read_credential(target)
    root = tk.Tk()
    root.withdraw()
    try:
        if token:
            try:
                state = check_status(port, token)
            except AuthenticationError:
                token = None
        if not token:
            token = simpledialog.askstring("PBS Controller test", "Enter the controller API token for this server.",
                                           show="*", parent=root)
            if not token:
                return
            state = check_status(port, token.strip())
            if not write_credential(target, settings["user"], token.strip()):
                raise RuntimeError("Status check passed, but Windows could not remember the controller token.")
        messagebox.showinfo(
            "PBS Controller test passed",
            f"{settings['host']} passed SSH, controller health and authenticated status checks.\n\n"
            f"Backup state: {state}. The test did not start or stop a backup.",
            parent=root,
        )
    finally:
        root.destroy()


def main(edit: bool = False, test: bool = False) -> None:
    supervisor = None
    try:
        connection = load_config(edit or test)
        while supervisor is None:
            try:
                port = free_local_port()
                supervisor = TunnelSupervisor(connection.settings, port, connection.password)
            except (RuntimeError, OSError) as exc:
                connection = ask_config(connection.settings, str(exc))
        if connection.changed:
            try:
                save_connection(connection)
            except OSError:
                message("PBS Controller", "Connected, but the connection settings could not be saved.")
        if test:
            test_server(connection.settings, port)
            return
        url = f"http://127.0.0.1:{port}"
        window = webview.create_window(
            "PBS Controller", url,
            width=1270, height=900, min_size=(800, 560),
        )
        remember_token(window, url, connection.settings)

        def edit_connection() -> None:
            launch = [sys.executable]
            if not getattr(sys, "frozen", False):
                launch.append(__file__)
            try:
                subprocess.Popen([*launch, "--settings"], env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except OSError as exc:
                message("PBS Controller", f"Could not open connection settings.\n\n{exc}")
            else:
                window.destroy()

        menu = webview.menu.Menu("Connection", [webview.menu.MenuAction("Reconnect with different settings…", edit_connection)])
        webview.start(gui="edgechromium", debug=False, menu=[menu])
    except Exception as exc:
        message("PBS Controller", str(exc))
    finally:
        if supervisor is not None:
            supervisor.close()


if __name__ == "__main__":
    if os.environ.get("PBS_CONTROLLER_ASKPASS") == "1":
        raise SystemExit(askpass())
    main(edit="--settings" in sys.argv[1:], test="--test-server" in sys.argv[1:])
