# Deployment and validation

## Prerequisites

- x86-64 PBS on Debian 12 or newer with systemd and working executable `/usr/local/sbin/truenas-backup.sh`.
- Standard Debian utilities including Bash, tar, gzip, coreutils, `flock`, `pgrep` and `useradd`. The root path needs no sudo, Python installation, package repositories or internet connection.
- Script credentials and mount paths accessible when run by root via systemd.
- Windows OpenSSH client with key or agent authentication preferred, WebView2 Runtime for desktop.

## Handoff from nohup

The existing command is:

```sh
nohup /usr/local/sbin/truenas-backup.sh > /var/log/run-pbs-job.log 2>&1 & disown
tail -f /var/log/run-pbs-job.log
```

**Wait until the last legacy transfer completes.** Do not use `nohup` alongside unit-managed jobs. The installer does not stop existing jobs or change `truenas-backup.sh`.

## Windows setup and server test

1. Wait for any existing backup to finish. Launch the Windows app as your usual Windows user. A shortcut to the executable with the argument `--test-server` opens the connection form and runs the server test.
2. Confirm the PBS host and sign in by SSH key as `root` or a sudo-capable administrator. Leave the password blank for key or agent authentication. Keep controller port **8765** and select **Start or offer to install or repair the controller**. Choose **Connect**. A non-root installer account requires passwordless sudo permission.
3. On a new host, verify the fingerprint as described under [Windows and browser access](#windows-and-browser-access). For a missing controller, review the target host in the installation prompt and select **Yes**. The launcher uploads the runtime, web assets and service files over SSH and checks their digest before extraction. The installer checks the backup script and running transfers and tests the packaged runtime before installing any units.
4. Setup creates the controller account, API and backup units, control socket and token. It enables and starts the API, then pairs the Windows account through Windows Credential Manager. A stopped controller only needs permission to start its unit. Tunnel-only accounts require an already running service.
5. **PBS Controller test passed** confirms SSH, the API health check and authenticated status for the TrueNAS backup unit. The test reports the current backup state and exits. It never submits a backup start or stop. Reopen the regular launcher for the dashboard.

## Repair a failed controller from Windows

Open the launcher or its server test shortcut. If starting an installed controller fails or it fails the subsequent health check, the launcher offers **Repair PBS Controller?** once. Verify the host and choose **Yes**. Choosing **No** exits without uploading anything. SSH sign-in or forwarding permission errors do not trigger repair.

Repair uses the embedded offline archive. It refuses a healthy controller, an active backup, a masked or unrecognized controller unit, or conflicting backup and control units. It replaces the managed controller runtime and unit, clears the systemd failure counter, and restarts the controller. It preserves valid pairing credentials, the log, the history database and the TrueNAS script. If the token is missing or unusable, setup creates a replacement. If restart or the local health check fails, the installer restores the previous controller files. Windows checks authenticated status through the tunnel before saving the pairing and opening the dashboard.

## Manual installation

Extract the **PBS-Controller-Linux** artifact from the desired CI run on a workstation. Transfer the included archive to a new, private directory on PBS. As root, run

```sh
tar xzf pbs-server.tar.gz
bash deploy/install-pbs.sh
```

This places the bundled server under `/opt/pbs-controller/server`, secret under `/etc/pbs-controller/controller.env`, service units under `/etc/systemd/system`, and run history at `/var/lib/pbs-controller/history.sqlite3`. The installer preserves `/var/log/run-pbs-job.log`, gives the controller group read access, enables and restarts the API service. **It does not start or stop a backup.** The manual installer prints the token only on first installation.

The API runs as `pbs-controller`. A group-restricted systemd socket activates a root helper for start and stop requests on the fixed backup unit. No sudoers rule is installed. Every installation waits for the local API to answer and checks that the service is active. If startup or readiness fails, manual setup reports the failure and exits nonzero without printing `Installed.` Windows setup withholds the pairing token.

**Runtime trade-off** — The bundled runtime receives no Debian security updates between releases. Rebuild the archive and upgrade to refresh it.

### Manual upgrades

Run the same commands from a fresh extraction. If `/etc/systemd/system/pbs-truenas-backup.service` differs from the shipped unit or is a symlink, manual setup keeps it and warns with both paths. Compare the files and save local changes. To adopt the shipped version deliberately while the backup is idle, move the existing unit (including any symlink) to a safe location outside the unit directory, then run the following from the extracted archive as root.

```sh
install -m 0644 -o root -g root deploy/pbs-truenas-backup.service /etc/systemd/system/pbs-truenas-backup.service
systemctl daemon-reload
```

Before upgrading from the Python virtual environment release, save any local files under `/opt/pbs-controller/{venv,controller,web}`. After a healthy start, manual setup and repair delete these three legacy directories and their contents, skipping symlinks at those paths. Cleanup leaves the bundled `server` directory alone. It removes `/etc/sudoers.d/pbs-controller` only if it is a regular, non-symlink file matching the old backup start/stop grant byte for byte. A warning means the file or link remains and an administrator should review any remaining privileges.

Check API before any backup:

```sh
systemctl status pbs-controller.service
curl -fsS http://127.0.0.1:8765/healthz
journalctl -u pbs-controller.service -n 100 --no-pager
```

## Windows and browser access

The desktop app uses Windows OpenSSH and WebView2. Prefer a key or SSH agent. Password sign-in is a fallback where the server permits it. The app saves settings to `%APPDATA%\PBS-Controller\config.json`. **Remember SSH password** saves the password separately in Windows Credential Manager after a successful connection. Avoid remembering a root password.

For a new host, the launcher shows the SHA256 host key fingerprints in a confirmation dialog that defaults to **No**. On the PBS console, read the public keys available for that host.

```sh
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
ssh-keygen -lf /etc/ssh/ssh_host_rsa_key.pub
ssh-keygen -lf /etc/ssh/ssh_host_ecdsa_key.pub
```

Match each displayed `SHA256:…` value to the console output for the same key type. Choose **Yes** only if they match. Only confirmed keys are written to `known_hosts`. Later connections use `StrictHostKeyChecking=yes` and refuse a changed key. Investigate any mismatch at the console before reconnecting.

After verifying the key change on the PBS console, run `ssh-keygen -R "[host]:port"` on the Windows machine to remove the old keys. For port 22, use the bare hostname instead (`ssh-keygen -R host`). Reconnect and confirm the new fingerprints as you would for a new host.

The launcher displays connection failures and lets you correct settings or retry in the app. A successful dashboard sign-in saves the API token in Windows Credential Manager for later launches. A tunnel-only key intentionally cannot open a remote shell. Existing configs using root continue to work.

The launcher enables service startup by default for `root`. Other SSH administrators can start an installed unit if they have permission to run `/usr/bin/sudo -n /usr/bin/systemctl --no-ask-password start pbs-controller.service` on PBS.

For browsers on another computer, create a tunnel:

```sh
ssh -N -T -L 8765:127.0.0.1:8765 pbs-tunnel@pbs
```

Open `http://127.0.0.1:8765`. For phones or permanent LAN use, put an authenticated HTTPS reverse proxy in front of loopback. Do not expose an unencrypted bearer-token API to the LAN/WAN.

The desktop opens after the controller's HTTP health endpoint responds through SSH. While the window is open, SSH stderr is drained into a bounded memory tail. If SSH exits, the launcher retries on the same local port with 1–30 second backoff. The UI's polling reconnects when SSH and the controller return. Closing the window stops supervision and SSH, leaving the backup running.

## Tunnel-only SSH account

Have an administrator provision a dedicated account such as `pbs-tunnel` and a separate SSH key. Do not give this account sudo privileges or membership in `pbs-controller`; obtain the API token separately through an administrator. The installer deliberately does not create SSH users. Put the dedicated public key in that account's `~/.ssh/authorized_keys` with these options on the **same line**:

```text
restrict,port-forwarding,permitopen="127.0.0.1:8765",command="/bin/false" ssh-ed25519 AAAA... workstation-pbs-tunnel
```

Use directory mode 0700 for `.ssh`, file mode 0600 for `authorized_keys`, and account ownership. The forced command denies shell/command sessions; `ssh -N -T` uses forwarding without a session. To restrict the entire account to local forwarding (including other keys), add an appropriate `Match User pbs-tunnel` block to sshd configuration with `AllowTcpForwarding local`, `PermitOpen 127.0.0.1:8765`, `AllowAgentForwarding no`, `X11Forwarding no`, `PermitTTY no`, and `ForceCommand /bin/false`. Validate sshd configuration before reloading it. Confirm a tunnel works and shell access is rejected. Root SSH remains supported where explicitly configured, but is not the default or recommended tunnel identity.

## First backup validation

1. Confirm the old nohup job has finished.
2. Start the backup from the GUI and watch output appear in `/var/log/run-pbs-job.log`.
3. Close the GUI, reopen it, and verify the current run and console resume.
4. Confirm status and exit code/signal: `systemctl show pbs-truenas-backup.service -p ActiveState -p Result -p ExecMainCode -p ExecMainStatus -p InvocationID -p ExecMainExitTimestamp`. `ExecMainCode=1` means an exit code; 2/3 mean a signal number. The UI displays signals such as SIGTERM separately.
5. Independently verify the snapshot in PBS. Process exit 0 alone is not archival integrity verification.

## Operations

- Backend logs: `journalctl -u pbs-controller.service -f`
- Transfer log: `tail -f /var/log/run-pbs-job.log`
- Manual start: `systemctl start --no-block pbs-truenas-backup.service`
- Manual stop: `systemctl stop --no-block pbs-truenas-backup.service` (queues a stop that interrupts transfer). GUI stop records `stopping` before queuing it, then `interrupted` when the unit ends. Systemd allows up to 45 seconds before killing remaining processes; the HTTP request does not wait for that timeout.
- Rotate token by replacing `PBS_CONTROLLER_TOKEN` with a fresh 32+-character random token in `/etc/pbs-controller/controller.env`, then restarting `pbs-controller.service`.
- Repeat the manual installation with the newer server archive. Existing token and SQLite history are preserved with additive schema migration. Restarting the controller does not affect a running backup in the separate unit.
- To disable GUI without changing the backup script: `systemctl disable --now pbs-controller.service`.

The controller checks unfinished history once per second, without requiring a browser. Rows track invocation identity/start time and use systemd's exit timestamp for completion. A start with no observed activation or pending systemd job fails after its grace period, initially 60 seconds. If a later manual invocation replaces the tracked metadata during a controller outage or observation gap, history records an unavailable outcome. Use one start path at a time because systemd exposes only its latest invocation. Signals and exit codes are distinct in both status and history.

## Transfer log rotation

Keep `/var/log/run-pbs-job.log` readable by the controller group (mode `0640`, owner `root:pbs-controller`). With `StandardOutput=append:`, systemd keeps the file handle open for the whole backup. Renaming the log and creating a replacement leaves the running backup writing to the rotated file. Rotate between runs when possible. For scheduled rotation during a run, use `copytruncate` to preserve the original file and permissions. A few lines can be lost between copying and truncating.

```text
/var/log/run-pbs-job.log {
    weekly
    rotate 4
    missingok
    notifempty
    copytruncate
}
```
