#!/bin/bash
# Installs the systemd units and enables the daily run and the nightly stop.
# Starts no backup and does not touch Databasus.
set -euo pipefail

cd "$(dirname "$0")"
[ "$(id -u)" = 0 ] || { echo "Run as root."; exit 1; }
[ -f .env ] || { echo ".env is missing in $PWD."; exit 1; }
if systemctl is-active --quiet objectstore-backup.service ||
  [ "$(systemctl show objectstore-backup.service -p ActiveState --value)" = activating ]; then
  echo "A backup is running, try again when it is done."
  exit 1
fi

# Predecessors that were created by hand on db-backup.
systemctl stop objectstore-notstopp.timer 2>/dev/null || true
systemctl reset-failed objectstore-notstopp.service 2>/dev/null || true
rm -f /etc/systemd/system/objectstore-backup.service.d/sparsam.conf
rmdir /etc/systemd/system/objectstore-backup.service.d 2>/dev/null || true

install -m 644 systemd/*.service systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now objectstore-backup-stop.timer objectstore-backup.timer
systemctl list-timers --no-pager 'objectstore-*'
