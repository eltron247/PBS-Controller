# PBS Controller

A small, self-hosted controller for an existing TrueNAS → Proxmox Backup Server ingest script. Run the backup from a Windows desktop window **or** a web browser, and watch the same live console in the same window. The backup continues if either UI disconnects.

For first-time setup from Windows, open [Windows desktop application](#windows-desktop-application). The launcher includes the server installer.

## What it does

- Starts `/usr/local/sbin/truenas-backup.sh` through a dedicated systemd service. **Does not modify the backup script or its transfer logic.**
- Shows running/idle/failed status, elapsed time, exit codes or signals (such as SIGTERM), and real-time `/var/log/run-pbs-job.log`.
- Supports safe duplicate-start prevention, confirmed stop, reconnect, run history, and log download.
- Shared HTML/JavaScript interface for web and a Windows WebView2 desktop wrapper.
- Controller API requires an access token and listens on **127.0.0.1 only** by default.

## Manual installation on PBS (Debian/Proxmox Backup Server)

**Do not install or start a second backup while your old nohup job is still running.** Wait for it to finish, confirm the existing backup works, and make a copy of the script/configuration.

For manual setup, download the **PBS-Controller-Linux** artifact from the same CI run, unzip it on your workstation and copy `pbs-server.tar.gz` to PBS. From a new, private directory on PBS, run as root

```sh
tar xzf pbs-server.tar.gz
bash deploy/install-pbs.sh
```

The installer creates an unprivileged `pbs-controller` service account, installs the bundled backend, the backup systemd unit and a local socket limited to starting and stopping that unit. **It never starts a backup during installation.** The random token is in `/etc/pbs-controller/controller.env` (readable by root and the service group). The manual installer displays it once.

Check service status:

```sh
systemctl status pbs-controller.service
systemctl status pbs-truenas-backup.service
```

## Browser

From a Windows terminal (with an SSH key configured):

```powershell
ssh -N -T -L 8765:127.0.0.1:8765 pbs-tunnel@pbs
```

Then visit `http://127.0.0.1:8765`, enter the token from the installer, and use the GUI. The SSH process must stay connected while you use the browser. For access from a phone or elsewhere on the network, configure an **authenticated HTTPS reverse proxy** to `127.0.0.1:8765` on the PBS host. Do not bind the controller API directly to a public/network interface without TLS and access controls.

Prefer a dedicated `pbs-tunnel` SSH account and key restricted to forwarding to `127.0.0.1:8765`; see [tunnel account setup](docs/DEPLOYMENT.md#tunnel-only-ssh-account). The installer does not create SSH users. Existing root SSH configurations still work.

## Windows desktop application

Open the latest successful [Controller CI run on `main`](https://github.com/eltron247/PBS-Controller/actions/workflows/ci.yml?query=branch%3Amain), download `PBS-Controller-Windows` under **Artifacts**, and extract the ZIP. Double-click `PBS-Controller.exe` to open the app. The EXE bundles Python and the desktop dependencies. Windows OpenSSH and the WebView2 Runtime are required.

Enter the actual PBS hostname or IP address and SSH username. The launcher skips SSH configuration files, so SSH aliases and custom configuration settings do not apply. Prefer an SSH key or agent and leave **SSH password** blank. Password sign-in is a fallback if the server allows it. **Remember SSH password** saves the password in Windows Credential Manager after a successful connection. Avoid saving a root password. If the connection fails, the app reopens the settings form. You can also use **Connection → Reconnect with different settings**.

For a new host and port, the launcher shows the SSH key types and SHA256 fingerprints before signing in. On the PBS console, run the commands for all displayed key types.

```sh
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
ssh-keygen -lf /etc/ssh/ssh_host_rsa_key.pub
ssh-keygen -lf /etc/ssh/ssh_host_ecdsa_key.pub
```

Check the host and port, then compare every SHA256 fingerprint by key type. Leave **No** selected if any fingerprint differs or cannot be verified. **Yes** saves the keys in `~/.ssh/known_hosts` for the launcher and manual OpenSSH connections. Known hosts need no prompt. OpenSSH refuses a changed key. Verify the change independently with the PBS administrator before updating the saved keys.

After verifying the key change on the PBS console, run `ssh-keygen -R "[host]:port"` on the Windows machine to remove the old keys. For port 22, use the bare hostname instead (`ssh-keygen -R host`). Reconnect and confirm the new fingerprints as you would for a new host.

For a new installation, use an SSH key for `root` or an administrator with passwordless sudo for the setup and service commands. Keep **Controller port** at **8765** and check **Start or offer to install or repair the controller**. When the service is missing, confirm the host and choose **Yes** to install and start it. The launcher pairs the Windows account with the controller. The EXE includes the Linux runtime for x86-64 PBS (Debian 12 or newer). Root setup and backup control work without internet, sudo or system Python on PBS. The existing executable `/usr/local/sbin/truenas-backup.sh` is required. Wait for any existing transfer to finish first.

If the controller fails to start or stays unreachable after startup, review the host in **Repair PBS Controller?** and choose **Yes** to reinstall the bundled service. Repair checks for an active backup, preserves the backup script, log, history and valid pairing token, and verifies authenticated status before opening the dashboard.

The launcher starts an installed service if needed. When connecting to an existing controller for the first time, enter its API token if prompted. Windows Credential Manager remembers the token for that connection. Opening the dashboard does not start a backup. See [installation and server test](docs/DEPLOYMENT.md#windows-setup-and-server-test).

GitHub Actions builds the EXE on pull requests and pushes to `main`. It tests the Linux bundle offline with systemd, embeds that bundle and checks the packaged app opens its setup. For a local Windows build, first extract the matching **PBS-Controller-Linux** artifact into `build/` so it contains `pbs-server.tar.gz`. Then run these commands from the repository root

```powershell
py -m pip install pyinstaller -r desktop/requirements.txt
py desktop/build.py
pwsh -File desktop/Test-WindowsExecutable.ps1 dist/PBS-Controller.exe
```

## CLI fallback

After installation, use **the same systemd unit** from SSH:

```sh
systemctl start --no-block pbs-truenas-backup.service
tail -f /var/log/run-pbs-job.log
```

Using the old `nohup ... & disown` command *bypasses* systemd's duplicate-run protection. Do not run it alongside controller-managed jobs.

## Logs, history, and progress

The GUI streams appended console text, using byte offsets to resume after reconnect, and keeps the latest 500,000 characters in the display; download the log for the full run. It exposes server-observed run state and exit codes or signals. It **does not fabricate** percentage, throughput, or ETA. If the original script does not emit those details, the console is the authoritative progress source. Recent controller-initiated run history is stored in `/var/lib/pbs-controller/history.sqlite3`; it is not a history of every past backup.

History is reconciled every second while the API runs, even without connected clients. Rows are bound to systemd invocation identity and start time, and completion times come from systemd. A start that never activates within 60 seconds fails with "Unit did not start". If systemd's retained invocation has been replaced during an observation gap, the controller reports an unavailable outcome instead of borrowing a manual run's result.

For upgrades, repeat the manual installation with the new offline archive. This replaces the bundled runtime and restarts the controller, preserving the token and history. A running backup continues under its separate unit.

The existing log file is preserved and appended to. Prefer rotating between runs. If rotation must occur during a run, use logrotate with `copytruncate`. A few lines can be lost between copying and truncating. The backup unit uses `StandardOutput=append:` and systemd keeps the file handle open for the whole run. Renaming the active file would send further output to the rotated file and reset the controller’s byte offsets at the original path. Check log size periodically.

## Security / constraints

- Access token is a randomly generated bearer secret. Never paste it into an issue or commit it. In a browser, it is stored in session storage. The Windows app also saves it for the current Windows user in Credential Manager.
- The FastAPI service runs unprivileged. Privileged actions are limited to two allowlisted systemctl commands; no arbitrary shell execution API exists.
- Confirmed stop records `stopping` before queuing `systemctl stop --no-block`; systemd allows up to 45 seconds to terminate the control group. The run then records `interrupted`. This **can interrupt and invalidate an in-progress backup**; use only when necessary.
- Responses include a strict same-origin Content Security Policy, `nosniff`, and `no-referrer` headers.
- A backup being marked `completed` means the script exited 0, **not** that PBS snapshot verification has run.
- Do not assume this guards against unrelated scripts invoking the same backup path outside systemd. Migrate all manual starts to the systemd unit.
- The systemd unit is configured to run as root with `HOME=/root`, matching the existing root-shell workflow; validate that the script's credentials and environment work as expected before relying on it.

See [architecture](docs/ARCHITECTURE.md) and [deployment notes](docs/DEPLOYMENT.md).
