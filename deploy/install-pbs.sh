#!/usr/bin/env bash
# Run as root on PBS. Does not launch the backup job.
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Run this installer as root." >&2
  exit 1
fi

SRC="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
APP=/opt/pbs-controller
ENV_DIR=/etc/pbs-controller
STATE=/var/lib/pbs-controller
LOG=/var/log/run-pbs-job.log
BACKUP=/usr/local/sbin/truenas-backup.sh
UNIT_DIR=/etc/systemd/system
CONTROL_UNITS=(pbs-controller-control.socket pbs-controller-control@.service)

if [[ ! -f "$BACKUP" || ! -x "$BACKUP" ]]; then
  echo "Expected executable backup script at $BACKUP. No service files installed." >&2
  exit 1
fi

# First-time desktop setup and manual upgrades share the same installation lock.
exec 9>/run/lock/pbs-controller-install.lock
flock -n 9 || { echo "Another PBS Controller installation is running." >&2; exit 1; }
if [[ "${1:-}" == --first-install ]]; then
  # Only the final pairing response goes to stdout.
  exec 3>&1
  exec > /dev/null
  state="$(systemctl show --property=LoadState --value pbs-controller.service || true)"
  if [[ "$state" != not-found || -e "$UNIT_DIR/pbs-controller.service" || -L "$UNIT_DIR/pbs-controller.service" ]]; then
    echo "The controller unit already exists or systemd is unavailable. Reconnect to check it." >&2
    exit 1
  fi
  for unit in pbs-truenas-backup.service "${CONTROL_UNITS[@]}"; do
    if [[ -L "$UNIT_DIR/$unit" ]] || { [[ -e "$UNIT_DIR/$unit" ]] && ! cmp -s "$SRC/deploy/$unit" "$UNIT_DIR/$unit"; }; then
      echo "A different $unit already exists. Setup stopped." >&2
      exit 1
    fi
  done
  if pgrep -f '(^|[[:space:]])/usr/local/sbin/[t]ruenas-backup\.sh([[:space:]]|$)' >/dev/null; then
    echo "A TrueNAS backup is running. Wait for it to finish and retry setup." >&2
    exit 1
  elif [[ $? != 1 ]]; then
    echo "Could not check for a running TrueNAS backup." >&2
    exit 1
  fi
fi

if [[ ! -x "$SRC/server/pbs-api" || ! -d "$SRC/server/_internal" ]]; then
  echo "Missing offline server runtime. Use the complete PBS-Controller-Linux archive or the Windows launcher." >&2
  exit 1
fi
if [[ "$(uname -m)" != x86_64 ]]; then
  echo "The bundled controller requires x86-64 Linux. Detected $(uname -m)." >&2
  exit 1
fi
install -d -m 0755 -o root -g root "$APP"
staging="$(mktemp -d "$APP/.install.XXXXXXXX")"
trap 'rm -rf -- "$staging"' EXIT
cp -a --no-preserve=ownership "$SRC/server" "$staging/server"
# Test the actual bundled imports on the target filesystem before changing any units.
"$staging/server/pbs-api" --check

if [[ ! -e "$LOG" ]]; then
  install -m 0640 -o root -g root /dev/null "$LOG"
fi

if ! id -u pbs-controller >/dev/null 2>&1; then
  useradd --system --user-group --home-dir "$STATE" --shell /usr/sbin/nologin pbs-controller
fi
install -d -m 0750 -o root -g pbs-controller "$ENV_DIR"
install -d -m 0750 -o pbs-controller -g pbs-controller "$STATE"
# Preserve prior log; grant read permission to controller group.
chgrp pbs-controller "$LOG"
chmod 0640 "$LOG"

if [[ ! -e "$ENV_DIR/controller.env" ]]; then
  TOKEN="$(od -An -N32 -tx1 /dev/urandom | tr -d '[:space:]')"
  [[ ${#TOKEN} == 64 ]] || exit 1
  printf 'PBS_CONTROLLER_TOKEN=%s\n' "$TOKEN" > "$staging/controller.env"
  install -m 0640 -o root -g pbs-controller "$staging/controller.env" "$ENV_DIR/controller.env"
  if [[ "${1:-}" != --first-install ]]; then
    echo "Controller access token (save this securely):"
    echo "$TOKEN"
  fi
else
  echo "Preserving existing controller token at $ENV_DIR/controller.env"
fi
chown root:pbs-controller "$ENV_DIR/controller.env"
chmod 0640 "$ENV_DIR/controller.env"

if [[ -e "$APP/server" ]]; then
  mv -- "$APP/server" "$staging/previous"
fi
mv -- "$staging/server" "$APP/server"
install -m 0644 -o root -g root "$SRC/deploy/control.sh" "$APP/control.sh"
for unit in pbs-truenas-backup.service "${CONTROL_UNITS[@]}" pbs-controller.service; do
  install -m 0644 -o root -g root "$SRC/deploy/$unit" "$UNIT_DIR/$unit"
done

systemctl daemon-reload
systemctl enable pbs-controller.service
systemctl restart pbs-controller.service
if [[ "${1:-}" == --first-install ]]; then
  sed -n 's/^PBS_CONTROLLER_TOKEN=/PBS_PAIRING=/p' "$ENV_DIR/controller.env" >&3
  exit 0
fi
echo
echo "Installed. Controller listens only at http://127.0.0.1:8765 on PBS."
echo "No backup has been started."
echo "Check: systemctl status pbs-controller.service"
echo "For web access from a workstation: ssh -N -T -L 8765:127.0.0.1:8765 pbs-tunnel@pbs"
if [[ -z "${TOKEN:-}" ]]; then
  echo "To view the existing token as root: cat $ENV_DIR/controller.env"
fi
