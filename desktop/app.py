"""Windows desktop wrapper: WebView2 + a host-key-verified SSH tunnel to PBS."""
from __future__ import annotations

import json
import os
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
DEFAULTS = {
    "host": "pbs",
    "user": "pbs-tunnel",
    "ssh_port": 22,
    "remote_port": 8765,
    "identity_file": "",
    "auth_method": "key",
    "remember_password": False,
}


@dataclass
class Connection:
    settings: dict
    password: str | None = field(default=None, repr=False)
    changed: bool = False


class AuthenticationError(RuntimeError):
    pass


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
                if key != "password":
                    entry.insert(0, str((settings or DEFAULTS)[key]))
                entry.grid(row=row, column=1, sticky="ew", padx=8, pady=4)
                self.inputs[key] = entry
                if key == "identity_file":
                    ttk.Button(frame, text="Browse…", command=self.browse).grid(row=row, column=2, padx=(0, 8))
                if key == "password":
                    self.remember = tk.BooleanVar(value=(settings or DEFAULTS)["remember_password"])
                    row += 1
                    ttk.Checkbutton(frame, text="Remember SSH password", variable=self.remember).grid(
                        row=row, column=1, sticky="w", padx=8,
                    )
                    row += 1
                    ttk.Label(frame, text="Leave the password blank to use an SSH key or agent.").grid(
                        row=row, column=1, columnspan=2, sticky="w", padx=8, pady=(0, 5),
                    )
                row += 1
            frame.columnconfigure(1, weight=1)
            return self.inputs["password" if settings and settings["auth_method"] == "password" else "host"]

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
                             remember_password=bool(password and self.remember.get()))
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
            or host.startswith("-") or user.startswith("-")
            or "@" in host + user or any(c.isspace() or ord(c) < 32 or c == "\x7f" for c in host + user)):
        raise ValueError("Enter a valid PBS hostname or IP and SSH username.")
    if not isinstance(settings.get("identity_file", ""), str):
        raise ValueError("Enter a path to your SSH private key or leave it blank.")
    if settings.get("auth_method") not in ("key", "password") or not isinstance(settings.get("remember_password"), bool):
        raise ValueError("Invalid SSH authentication settings.")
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


def start_tunnel(settings: dict, local_port: int, stopping: threading.Event | None = None,
                 *, password: str | None = None) -> Tunnel:
    validate_config(settings)
    ssh = shutil.which("ssh.exe") or shutil.which("ssh")
    if not ssh:
        raise RuntimeError("Windows OpenSSH client not found on PATH. Install the Windows OpenSSH Client.")
    dest = settings["user"] + "@" + settings["host"]
    args = [
        ssh, "-N", "-T", "-o", "ExitOnForwardFailure=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-p", str(settings["ssh_port"]),
        "-L", f"127.0.0.1:{local_port}:127.0.0.1:{settings['remote_port']}",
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
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if stopping is not None and stopping.is_set():
            break
        if proc.poll() is not None:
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
            if connection.getresponse().status == 200:
                return tunnel
        except (OSError, HTTPException):
            pass
        finally:
            connection.close()
        time.sleep(0.15)
    tunnel.close()
    detail = tunnel.error_tail()
    channel_errors = [line for line in detail.casefold().splitlines()
                      if line.startswith("channel ") and "open failed:" in line]
    endpoint = f"127.0.0.1:{settings['remote_port']}"
    if any("connection refused" in line for line in channel_errors):
        raise RuntimeError(f"SSH sign-in succeeded, but the PBS server refused the connection to {endpoint}.\n\n"
                           "Check that pbs-controller.service is installed and running on PBS, and that its listening "
                           "port matches Controller port below.")
    if any("administratively prohibited" in line for line in channel_errors):
        raise RuntimeError(f"SSH sign-in succeeded, but the server blocked forwarding to {endpoint}.\n\n"
                           "The PBS SSH account needs permission to forward to this address and port.")
    diagnostics = "\n".join(dict.fromkeys(detail.splitlines()))
    raise RuntimeError("The PBS Controller service did not respond through SSH. "
                       "Check that the service is running and the controller port is correct.\n\n" + diagnostics)


class TunnelSupervisor:
    def __init__(self, settings: dict, port: int, password: str | None = None):
        self.settings, self.port = settings, port
        self.password = password
        self.stopping = threading.Event()
        self.tunnel = start_tunnel(settings, port, password=password)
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
    target = (f"PBS Controller:{settings['user']}@{settings['host'].casefold()}:"
              f"{settings['ssh_port']}/{settings['remote_port']}")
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


def main(edit: bool = False) -> None:
    supervisor = None
    try:
        connection = load_config(edit)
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
    main(edit="--settings" in sys.argv[1:])
