#!/bin/bash
# One request per connection. Never accept a unit name or command from the API.
set -eu
IFS= read -r -t 4 -n 6 action || exit 1
case "$action" in
  start|stop) /usr/bin/systemctl --no-ask-password "$action" --no-block pbs-truenas-backup.service ;;
  *) echo DENIED; exit 1 ;;
esac
echo OK
