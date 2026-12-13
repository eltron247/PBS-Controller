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
}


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


def ask_config(settings: dict | None = None, problem: str = "") -> dict:
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk

    class ConnectionDialog(simpledialog.Dialog):
        def body(self, frame):
            self.inputs = {}
            fields = (
                ("host", "PBS hostname or IP"),
                ("user", "SSH username"),
                ("identity_file", "SSH private key (optional)"),
                ("ssh_port", "SSH port"),
                ("remote_port", "Controller port"),
            )
            if problem:
                ttk.Label(frame, text=problem, wraplength=480, justify="left").grid(
                    row=0, columnspan=3, sticky="w", padx=8, pady=(5, 10),
                )
            for row, (key, label) in enumerate(fields, start=1):
                ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=8, pady=4)
                entry = ttk.Entry(frame, width=36)
                entry.insert(0, str((settings or DEFAULTS)[key]))
                entry.grid(row=row, column=1, sticky="ew", padx=8, pady=4)
                self.inputs[key] = entry
                if key == "identity_file":
                    ttk.Button(frame, text="Browse…", command=self.browse).grid(row=row, column=2, padx=(0, 8))
            frame.columnconfigure(1, weight=1)
            return self.inputs["host"]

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
            candidate = {key: entry.get().strip() for key, entry in self.inputs.items()}
            try:
                validate_config(candidate)
                save_config(candidate)
            except (OSError, ValueError) as exc:
                messagebox.showerror("PBS Controller", str(exc), parent=self)
                return False
            self.result = candidate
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


def load_config() -> dict:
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
    return settings


def validate_config(settings: dict) -> None:
    host, user = settings.get("host", ""), settings.get("user", "")
    if (not isinstance(host, str) or not isinstance(user, str) or not host or not user
            or host.startswith("-") or user.startswith("-")
            or "@" in host + user or any(c.isspace() or ord(c) < 32 or c == "\x7f" for c in host + user)):
        raise ValueError("Enter a valid PBS hostname or IP and SSH username.")
    if not isinstance(settings.get("identity_file", ""), str):
        raise ValueError("Enter a path to your SSH private key or leave it blank.")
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


def start_tunnel(settings: dict, local_port: int, stopping: threading.Event | None = None) -> Tunnel:
    validate_config(settings)
    ssh = shutil.which("ssh.exe") or shutil.which("ssh")
    if not ssh:
        raise RuntimeError("Windows OpenSSH client not found on PATH. Install the Windows OpenSSH Client.")
    dest = settings["user"] + "@" + settings["host"]
    args = [
        ssh, "-N", "-T", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-p", str(settings["ssh_port"]),
        "-L", f"127.0.0.1:{local_port}:127.0.0.1:{settings['remote_port']}",
    ]
    if settings.get("identity_file"):
        args.extend(["-i", settings["identity_file"]])
    args.extend(["--", dest])
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE, creationflags=flags,
    )
    tunnel = Tunnel(proc)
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
            raise RuntimeError("SSH could not connect. Check the address, username and private key.\n\n" + detail)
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
    raise RuntimeError("The PBS Controller service did not respond through SSH. "
                       "Check that the service is running and the controller port is correct.\n\n" + tunnel.error_tail())


class TunnelSupervisor:
    def __init__(self, settings: dict, port: int):
        self.settings, self.port = settings, port
        self.stopping = threading.Event()
        self.tunnel = start_tunnel(settings, port)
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
                    self.tunnel = start_tunnel(self.settings, self.port, self.stopping)
                    connected_at = time.monotonic()
                except (RuntimeError, OSError):
                    pass  # Existing page polling recovers when SSH/controller returns.
                backoff = min(30, backoff * 2)
        finally:
            if self.tunnel is not None:
                self.tunnel.close()

    def close(self) -> None:
        self.stopping.set()
        self.worker.join()


def remember_token(window, url: str, settings: dict) -> None:
    from win32ctypes.pywin32 import pywintypes, win32cred

    target = (f"PBS Controller:{settings['user']}@{settings['host'].casefold()}:"
              f"{settings['ssh_port']}/{settings['remote_port']}")
    credential_type = win32cred.CRED_TYPE_GENERIC
    try:
        stored = win32cred.CredRead(target, credential_type)
        saved = stored["CredentialBlob"].decode("utf-16-le") if stored else ""
    except (pywintypes.error, UnicodeDecodeError):
        saved = ""

    def save_controller_token(token: str) -> bool:
        if (window.get_current_url() not in (url, url + "/") or not isinstance(token, str)
                or not 32 <= len(token) <= 1024 or not token.isascii() or not token.isprintable()):
            return False
        try:
            win32cred.CredWrite({
                "Type": credential_type,
                "TargetName": target,
                "UserName": settings["user"],
                "CredentialBlob": token,
                "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
            })
        except pywintypes.error:
            return False
        return True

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


def main() -> None:
    supervisor = None
    try:
        config = load_config()
        while supervisor is None:
            try:
                port = free_local_port()
                supervisor = TunnelSupervisor(config, port)
            except (RuntimeError, OSError) as exc:
                config = ask_config(config, str(exc))
        url = f"http://127.0.0.1:{port}"
        window = webview.create_window(
            "PBS Controller", url,
            width=1270, height=900, min_size=(800, 560),
        )
        remember_token(window, url, config)
        webview.start(gui="edgechromium", debug=False)
    except Exception as exc:
        message("PBS Controller", str(exc))
    finally:
        if supervisor is not None:
            supervisor.close()


if __name__ == "__main__":
    main()
