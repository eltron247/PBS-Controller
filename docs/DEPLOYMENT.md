# Deployment and validation

## Prerequisites

- PBS/Debian with systemd and working executable `/usr/local/sbin/truenas-backup.sh`.
- Python 3 + venv, sudo and util-linux (`flock`): `apt-get install python3-venv sudo util-linux git`.
- Script credentials and mount paths accessible when run by root via systemd.
- Windows OpenSSH client with password or key/agent authentication, WebView2 Runtime for desktop.

## Handoff from nohup

The existing command is:

```sh
nohup /usr/local/sbin/truenas-backup.sh > /var/log/run-pbs-job.log 2>&1 & disown
tail -f /var/log/run-pbs-job.log
```

**Wait until the last legacy transfer completes.** Do not use `nohup` alongside unit-managed jobs. The installer does not stop existing jobs or change `truenas-backup.sh`.

## Windows setup and server test

1. Wait for any existing backup to finish. Launch the Windows app as your usual Windows user. A shortcut to the executable with the argument `--test-server` opens the connection form and runs the server test.
2. Confirm the PBS host and use `root` or an SSH administrator with passwordless sudo permission to install the bundled software. Keep controller port **8765** and select **Start or offer to install the controller**. Choose **Connect**.
3. For a missing controller, review the target host in the installation prompt and select **Yes**. The launcher uploads the matching server files over SSH and checks their digest before extraction. The installer checks the backup script and running transfers, installs missing `python3-venv` and `sudo` packages, and fetches Python dependencies. The host needs working Debian package sources and Python package access.
4. Setup creates the controller account, API and backup units, limited sudo rule and token described below. It enables and starts the API, then pairs the Windows account through Windows Credential Manager. A stopped controller only needs permission to start its unit. Tunnel-only accounts require an already running service.
5. **PBS Controller test passed** confirms SSH, the API health check and authenticated status for the TrueNAS backup unit. The test reports the current backup state and exits. It never submits a backup start or stop. Reopen the regular launcher for the dashboard.

## Manual installation

```sh
git clone https://github.com/eltron247/PBS-Controller.git
cd PBS-Controller
sudo bash deploy/install-pbs.sh
```

This places the server under `/opt/pbs-controller`, secret under `/etc/pbs-controller/controller.env`, service units under `/etc/systemd/system`, and run history at `/var/lib/pbs-controller/history.sqlite3`. Installed `controller` and `web` trees are replaced completely, excluding Python caches, with root:root ownership, directories 0755 and files 0644. The installer preserves `/var/log/run-pbs-job.log`, gives the controller group read access, enables and restarts the API service. **It does not start or stop a backup.** The token is printed only for first-time install; retrieve it later as root from the environment file.

The sudoers rule matches these exact two commands (including `--no-block` for stop):

```sudoers
pbs-controller ALL=(root) NOPASSWD: /usr/bin/systemctl start --no-block pbs-truenas-backup.service, /usr/bin/systemctl stop --no-block pbs-truenas-backup.service
```

Check API before any backup:

```sh
systemctl status pbs-controller.service
curl -fsS http://127.0.0.1:8765/healthz
journalctl -u pbs-controller.service -n 100 --no-pager
```

## Windows and browser access

The desktop app uses Windows OpenSSH and WebView2. On first use, enter the host and SSH username, then enter an SSH password or leave it blank to use a private key or agent. Password sign-in requires the server to allow SSH password authentication for that account. The app saves connection settings to `%APPDATA%\PBS-Controller\config.json`. **Remember SSH password** saves the password separately in Windows Credential Manager after the connection succeeds. OpenSSH automatically remembers a new host and rejects a changed key. The launcher displays connection failures and lets you correct settings or retry in the app. A successful dashboard sign-in saves the API token in Windows Credential Manager for later launches. A tunnel-only key intentionally cannot open a remote shell. Existing configs using root continue to work.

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
- Update source via `git pull` and rerun `sudo bash deploy/install-pbs.sh`. This replaces stale code and executes `systemctl enable pbs-controller.service` then `systemctl restart pbs-controller.service`. Existing token and SQLite history are preserved with additive schema migration. Restarting the controller does not affect a running backup in the separate unit.
- If configuring logrotate, ensure the new log file is readable by group `pbs-controller` (`create 0640 root pbs-controller`). Verify rotation behavior with a test run.
- To disable GUI without changing the backup script: `systemctl disable --now pbs-controller.service`.

The controller checks unfinished history once per second, without requiring a browser. Rows track invocation identity/start time and use systemd's exit timestamp for completion. A start with no observed activation or pending systemd job fails after its grace period, initially 60 seconds. If a later manual invocation replaces the tracked metadata during a controller outage or observation gap, history records an unavailable outcome. Use one start path at a time because systemd exposes only its latest invocation. Signals and exit codes are distinct in both status and history.
