#!/usr/bin/env bash
# Install the palace-nvme-endurance pair as SYSTEM units (run with sudo from the checks owner's account):
#   palace-nvme-smart.{service,timer}            root reader, 07:10, writes /run/palace-nvme-endurance/smart.json
#   palace-check-nvme-endurance.{service,timer}  the check, 07:15, User=<checks owner>, sandboxed
# The check's unit is rendered from its .in template with the invoking account (SUDO_USER) and its home.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 2; }
user="${SUDO_USER:?run through sudo from the checks owner account}"
home="$(getent passwd "$user" | cut -d: -f6)"
case "$user$home" in *[!A-Za-z0-9_./-]*) echo "refusing an unusual user or home" >&2; exit 2 ;; esac
dest=/etc/systemd/system
install -o root -g root -m 0644 "$here/palace-nvme-smart.service" "$here/palace-nvme-smart.timer" \
  "$here/palace-check-nvme-endurance.timer" "$dest/"
sed -e "s#@USER@#$user#g" -e "s#@HOME@#$home#g" "$here/palace-check-nvme-endurance.service.in" > "$dest/palace-check-nvme-endurance.service"
chmod 0644 "$dest/palace-check-nvme-endurance.service"
systemctl daemon-reload
systemctl enable --now palace-nvme-smart.timer palace-check-nvme-endurance.timer
sha256sum "$dest/palace-nvme-smart.service" "$dest/palace-check-nvme-endurance.service" | cut -c1-16
