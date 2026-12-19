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
SERVICE=pbs-controller.service
UNIT=$UNIT_DIR/$SERVICE
CONFIG=$ENV_DIR/controller.env
SUDOERS=/etc/sudoers.d/pbs-controller
mode=${1:-manual}
case "$mode" in
  manual|--first-install|--repair) ;;
  *) echo "Unknown setup mode." >&2; exit 1 ;;
esac

if [[ ! -f "$BACKUP" || ! -x "$BACKUP" ]]; then
  echo "Expected executable backup script at $BACKUP. No service files installed." >&2
  exit 1
fi

# First-time desktop setup and manual upgrades share the same installation lock.
exec 9>/run/lock/pbs-controller-install.lock
flock -n 9 || { echo "Another PBS Controller installation is running." >&2; exit 1; }
if [[ "$mode" != manual ]]; then
  # Only the final pairing response goes to stdout.
  exec 3>&1
  exec > /dev/null
  state="$(systemctl show --property=LoadState --value pbs-controller.service || true)"
  if [[ "$mode" == --first-install ]]; then
    if [[ "$state" != not-found || -e "$UNIT" || -L "$UNIT" ]]; then
      echo "The controller unit already exists or systemd is unavailable. Reconnect to check it." >&2
      exit 1
    fi
  else
    # Recognize this project's offline and legacy units even if ExecStart is broken.
    if [[ ! "$state" =~ ^(loaded|bad-setting|error)$ || ! -f "$UNIT" || -L "$UNIT" ]] ||
       ! grep -Fxq 'WorkingDirectory=/opt/pbs-controller' "$UNIT" ||
       ! grep -Fxq 'User=pbs-controller' "$UNIT" ||
       ! grep -Fxq 'EnvironmentFile=/etc/pbs-controller/controller.env' "$UNIT"; then
      echo "Repair stopped. The controller service is masked, missing or unrecognized." >&2
      exit 1
    fi
    for path in "$APP" "$APP/server" "$APP/control.sh" "$ENV_DIR" "$CONFIG" "$LOG" "$STATE"; do
      if [[ -L "$path" ]]; then
        echo "Repair will not replace a symbolic link at $path." >&2
        exit 1
      fi
    done
    for path in "$CONFIG" "$APP/control.sh" "$LOG"; do
      if [[ -e "$path" && ! -f "$path" ]]; then
        echo "Expected a regular file at $path. Repair stopped." >&2
        exit 1
      fi
    done
  fi
  for unit in pbs-truenas-backup.service "${CONTROL_UNITS[@]}"; do
    if [[ -L "$UNIT_DIR/$unit" ]] || { [[ -e "$UNIT_DIR/$unit" ]] && ! cmp -s "$SRC/deploy/$unit" "$UNIT_DIR/$unit"; }; then
      echo "A different $unit already exists. Setup stopped." >&2
      exit 1
    fi
  done
fi

check_backup_idle() {
  if [[ "$mode" == --repair ]]; then
    local active
    active="$(systemctl show --property=ActiveState --value pbs-truenas-backup.service || true)"
    if [[ "$active" != inactive && "$active" != failed ]]; then
      echo "Repair stopped. Wait until the backup unit is idle." >&2
      exit 1
    fi
  fi
  if pgrep -f '(^|[[:space:]])/usr/local/sbin/[t]ruenas-backup\.sh([[:space:]]|$)' >/dev/null; then
    echo "A TrueNAS backup is running. Wait for it to finish and retry setup." >&2
    exit 1
  elif [[ $? != 1 ]]; then
    echo "Could not check for a running TrueNAS backup." >&2
    exit 1
  fi
}
if [[ "$mode" != manual ]]; then check_backup_idle; fi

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
rollback=0
new_server=0
saved=("$APP/control.sh" "$CONFIG" "$UNIT" "$UNIT_DIR/pbs-controller-control.socket"
       "$UNIT_DIR/pbs-controller-control@.service")
if [[ ! -e "$UNIT_DIR/pbs-truenas-backup.service" ]]; then
  saved+=("$UNIT_DIR/pbs-truenas-backup.service")
fi
finish() {
  if (( rollback )); then
    echo "Repair failed. Restoring the previous controller files." >&2
    systemctl stop "$SERVICE" || true
    if (( new_server )); then mv -- "$APP/server" "$staging/failed"; fi
    if [[ -e "$staging/previous" ]]; then mv -- "$staging/previous" "$APP/server"; fi
    for path in "${saved[@]}"; do
      if [[ -f "$staging/saved/${path##*/}" ]]; then
        cp -a -- "$staging/saved/${path##*/}" "$path"
      else
        rm -f -- "$path"
      fi
    done
    systemctl daemon-reload
  fi
  rm -rf -- "$staging"
}
trap finish EXIT
cp -a --no-preserve=ownership "$SRC/server" "$staging/server"
# Test the actual bundled imports on the target filesystem before changing any units.
"$staging/server/pbs-api" --check

if [[ "$mode" == --repair ]]; then
  if "$staging/server/pbs-api" --probe; then
    echo "The controller is responding now. Reconnect without reinstalling." >&2
    exit 1
  elif [[ $? != 45 ]]; then
    echo "Cannot check controller health. Repair stopped." >&2
    exit 1
  fi
  check_backup_idle
  mkdir "$staging/saved"
  for path in "${saved[@]}"; do
    if [[ -e "$path" ]]; then cp -a -- "$path" "$staging/saved/"; fi
  done
  # Stop a crash loop and clear systemd's start rate limit. Never stop the backup.
  if [[ "$state" == loaded ]]; then systemctl stop "$SERVICE"; fi
  rollback=1
fi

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

if [[ ! -e "$CONFIG" ]] || { [[ "$mode" == --repair ]] && ! grep -Eq '^PBS_CONTROLLER_TOKEN=[!-~]{32,1024}$' "$CONFIG"; }; then
  TOKEN="$(od -An -N32 -tx1 /dev/urandom | tr -d '[:space:]')"
  [[ ${#TOKEN} == 64 ]] || exit 1
  if [[ -f "$CONFIG" ]]; then
    sed '/^PBS_CONTROLLER_TOKEN=/d' "$CONFIG" > "$staging/controller.env"
    echo >> "$staging/controller.env"
  fi
  printf 'PBS_CONTROLLER_TOKEN=%s\n' "$TOKEN" >> "$staging/controller.env"
  install -m 0640 -o root -g pbs-controller "$staging/controller.env" "$CONFIG"
  if [[ "$mode" == manual ]]; then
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
new_server=1
install -m 0644 -o root -g root "$SRC/deploy/control.sh" "$APP/control.sh"
install_backup_unit() {
  local shipped="$SRC/deploy/pbs-truenas-backup.service" installed="$UNIT_DIR/pbs-truenas-backup.service"
  if [[ "$mode" == manual && ( -e "$installed" || -L "$installed" ) ]]; then
    if [[ -L "$installed" || ! -f "$installed" ]] || ! cmp -s "$shipped" "$installed"; then
      echo "Warning: keeping local $installed. Review the shipped unit at $shipped." >&2
      return 0
    fi
  elif [[ "$mode" == --repair && -f "$installed" ]]; then
    return 0
  fi
  install -m 0644 -o root -g root "$shipped" "$installed"
}

cleanup_legacy() {
  local path
  if [[ -e "$SUDOERS" || -L "$SUDOERS" ]]; then
    if [[ -f "$SUDOERS" && ! -L "$SUDOERS" ]] && cmp -s "$SUDOERS" - <<'EOF'
pbs-controller ALL=(root) NOPASSWD: /usr/bin/systemctl start --no-block pbs-truenas-backup.service, /usr/bin/systemctl stop --no-block pbs-truenas-backup.service
EOF
    then
      rm -- "$SUDOERS"
    else
      echo "Warning: keeping $SUDOERS. Review local sudo permissions." >&2
    fi
  fi
  for path in "$APP/venv" "$APP/controller" "$APP/web"; do
    if [[ ! -L "$APP" && -d "$path" && ! -L "$path" ]]; then
      rm -rf -- "$path"
    fi
  done
}

install_backup_unit
for unit in "${CONTROL_UNITS[@]}" pbs-controller.service; do
  install -m 0644 -o root -g root "$SRC/deploy/$unit" "$UNIT_DIR/$unit"
done

systemctl daemon-reload
if [[ "$mode" == --repair ]]; then
  systemctl reset-failed "$SERVICE" "${CONTROL_UNITS[0]}" || true
else
  systemctl enable "$SERVICE"
fi
if ! systemctl restart "$SERVICE" || ! "$APP/server/pbs-api" --wait-ready ||
   ! systemctl is-active --quiet "$SERVICE"; then
  echo "Controller restart or local API health check failed on port 8765." >&2
  if [[ "$mode" == --repair ]]; then exit 1; fi
  exit 44
fi
if [[ "$mode" == --repair ]]; then
  systemctl enable "$SERVICE"
  rollback=0
fi
if [[ "$mode" != --first-install ]]; then cleanup_legacy; fi
if [[ "$mode" != manual ]]; then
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
