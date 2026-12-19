# Architecture and trust boundaries

```text
Windows WebView2 ── OpenSSH local port forward ─────┐
                                                   ▼
Browser ── SSH tunnel or authenticated TLS proxy ── 127.0.0.1:8765 on PBS
                                                     FastAPI (pbs-controller user)
                                                     token-authenticated REST
                                                        ├─ read log
                                                        ├─ SQLite run history
                                                        └─ local systemd control socket
                                                                    │
                                                                    ▼
                                                        systemd root service
                                                                    │
                                                            truenas-backup.sh
                                                                    │
                                                           TrueNAS → PBS transfer
```

No privileged process runs on Windows. The GUI is a WebView2 shell around the same web UI served on PBS; there is one frontend codebase. The API binds to loopback. Simply loading the UI never starts a backup.

## API

- `GET /api/status`: current systemd state, runtime/exit status, and latest controller run.
- `POST /api/start`: starts only `pbs-truenas-backup.service`. Conflict on an active unit or an in-flight controller start.
- `POST /api/stop`: requires `{"confirm":true}`, records `stopping`, and queues a nonblocking stop of the active or queued backup. Systemd's 45-second stop timeout runs independently of the HTTP request. A rejected command restores the previous history state and returns an error. A run that already exited before the stop request keeps its recorded outcome.
- `GET /api/log?offset=N&file_id=ID`: bounded 64-KiB read with byte offset; detects rotation/truncation and resumes after reconnect.
- `GET /api/log/download`: latest controller run's log segment at time of request.
- `GET /api/history`: SQLite controller-initiated run history.

Every `/api/*` endpoint requires a bearer token, compared as UTF-8 bytes so malformed/non-ASCII credentials return 401. The API runs with `NoNewPrivileges=yes`. It sends one line to `/run/pbs-controller-control.sock` (root:pbs-controller, 0660). Systemd runs a short-lived root helper which accepts only `start` or `stop` and always targets `pbs-truenas-backup.service` with `--no-block`. It accepts no command arguments or unit names.

The frontend uses `textContent` for server-provided strings rather than rendering HTML. Console chunks are appended as text nodes and trimmed from the front above 500,000 characters, retaining an omission marker and auto-follow behavior. No permissive CORS policy. All HTTP responses carry a strict same-origin CSP (scripts and styles are external), `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer`.

## Recovery behavior

The backup runs under a root systemd unit and survives controller/browser/SSH disconnections. On reconnect the backend reads the actual systemd state and stored run metadata; the client polls current log bytes every second, approximating `tail -f` without an always-open WebSocket. A different client can attach while the same backup is running.

A daemon reconciliation thread starts in FastAPI lifespan, checks for unfinished runs once per second independently of client polls, retries read failures, and is joined on shutdown. It queries systemd only when there's an unfinished run. SQLite connections commit/roll back and close after each operation. Existing history is migrated using guarded `ALTER TABLE ... ADD COLUMN` statements.

Each row records the observed `InvocationID` and `ExecMainStartTimestamp`. An unbound row accepts a start between its request time and the startup grace deadline. The initial grace is 60 seconds and is extended while systemd still reports a pending job. A row with no observed start or pending job fails at its deadline. Bound rows require the same start timestamp and, when available, the same invocation ID. The controller unit has an ordering dependency that keeps the backup unit loaded and preserves its last exit metadata while the controller is active. If a later manual invocation replaces the tracked metadata, history records an unavailable outcome. Systemd exposes only the latest invocation, so use one start path at a time.

`finished_at` uses the matching invocation's `ExecMainExitTimestamp`, never the next poll time. Realtime timestamps use the microsecond UTC format from [`systemctl --timestamp=us+utc`](https://www.freedesktop.org/software/systemd/man/252/systemctl.html#--timestamp=). `ExecMainCode=1` exposes `exit_code`; codes 2/3 expose `signal` and `signal_name` (for example, SIGTERM), with `exit_code` null. Both the status card and history render this distinction.

Before every SSH launch, including setup, repair and reconnect, the Windows wrapper checks the user’s `~/.ssh/known_hosts` with `ssh-keygen -F` (using `[host]:port` off port 22). The launcher uses `ssh-keygen` and `ssh-keyscan` from the same directory as `ssh`. For an unknown destination the main thread runs a bounded `ssh-keyscan` and displays each `ssh-keygen -lf` SHA256 fingerprint for comparison on the PBS console. Only explicit confirmation saves the keys. A failed scan or refusal stops the connection. The supervisor never opens a dialog and cannot reconnect without a saved pin.

The launcher uses the literal hostname and port, bypassing SSH configuration files (`-F none`) so aliases and connection sharing cannot redirect verification. It specifies the same user file, disables global key sources and automatic key updates, and requires `StrictHostKeyChecking=yes`. OpenSSH rejects changed keys before authentication.

The Windows wrapper drains SSH stderr continuously into a bounded 64-KiB tail. A supervisor retries an exited tunnel on the same local port with exponential backoff (1–30 seconds), resetting after a stable connection. Shutdown closes the tunnel and worker. Config prompts and saved settings share host/user/port validation, and SSH receives `--` before its destination. Prefer a restricted tunnel-only account; root configurations remain supported.

The controller cannot detect a legacy `nohup` run that bypasses systemd. **All new starts must use the same systemd unit** for reliable duplicate protection. The unit-local `flock` invocation is not a lock shared with legacy nohup calls.

## V1 limitations

- No fake progress percentages, throughput or ETA; if the existing script does not log progress, only text and elapsed time are available.
- Only controller-created run history is stored. Manually started systemd runs appear in current state and logs but are not inserted into history.
- `completed` means exit code 0; actual PBS datastore verification remains separate.
- No automatic schedule and no Windows MSI installer yet. GitHub Actions supplies a standalone EXE artifact.
- This is a job controller, not a replacement for the native PBS management interface.
