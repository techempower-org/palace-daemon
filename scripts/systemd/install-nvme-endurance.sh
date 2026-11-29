#!/usr/bin/env bash
# Install the palace-nvme-endurance pair as SYSTEM units (run with sudo from the checks owner's account):
#   palace-nvme-smart.{service,timer}            root reader, 07:10, writes /run/palace-nvme-endurance/smart.json
#   palace-check-nvme-endurance.{service,timer}  the check, 07:15, User=<checks owner>, sandboxed
# The check's unit is rendered from its .in template with the invoking account (SUDO_USER) and its home. Before the
# timers are enabled, a transient unit with the rendered unit's exact sandbox properties must fail a write outside
# its ReadWritePaths and succeed one inside (review #366 r2): a sandbox that silently does nothing stops the install.
# What the probe catches, measured as root (review #366 r3 note 4): removing ProtectHome= (the outside probe is under
# the home dir, and systemd leaves /home, /root and /run/user to ProtectHome= even under ProtectSystem=strict) or
# ReadWritePaths= (the inside write fails). It does NOT catch removing or weakening ProtectSystem=; the exact-property
# test in tests/test_nvme_endurance_units.py is what catches that, and every other property.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 2; }
user="${SUDO_USER:?run through sudo from the checks owner account}"
home="$(getent passwd "$user" | cut -d: -f6)"
case "$user$home" in *[!A-Za-z0-9_./-]*) echo "refusing an unusual user or home" >&2; exit 2 ;; esac
dest=/etc/systemd/system
checks="$home/.local/state/checks"
install -d -o "$user" -g "$(id -gn "$user")" -m 0755 "$checks"

rendered="$(mktemp)"; trap 'rm -f -- "${rendered:?}"' EXIT
sed -e "s#@USER@#$user#g" -e "s#@HOME@#$home#g" "$here/palace-check-nvme-endurance.service.in" > "$rendered"

# The sandbox lines of the rendered unit, as systemd-run properties (everything that confines it; not ExecStart).
sandbox_props() {
  grep -E '^(User|UMask|LimitCORE|NoNewPrivileges|ProtectSystem|ProtectHome|PrivateTmp|PrivateNetwork|ProtectKernelTunables|ProtectKernelModules|ProtectControlGroups|CapabilityBoundingSet|ReadWritePaths)=' "$1" \
    | sed 's/^/-p\n/'
}
sandbox_selfcheck() {
  local unit="$1" outside="$home/.local/state/.palace-nvme-sandbox-probe" inside="$checks/.palace-nvme-sandbox-probe"
  rm -f -- "$outside" "$inside"
  mapfile -t P < <(sandbox_props "$unit")
  systemd-run --wait --quiet --collect "${P[@]}" /bin/sh -c "touch '$outside' 2>/dev/null; touch '$inside'" || true
  local ok=1
  [ -e "$outside" ] && { echo "install-nvme-endurance: SANDBOX FAILED: a write outside ReadWritePaths succeeded" >&2; ok=0; }
  [ -e "$inside" ] || { echo "install-nvme-endurance: a write inside ReadWritePaths failed" >&2; ok=0; }
  rm -f -- "$outside" "$inside"
  [ "$ok" = 1 ] && echo "install-nvme-endurance: sandbox self-check ok (outside write refused, inside write worked)"
  [ "$ok" = 1 ]
}
sandbox_selfcheck "$rendered" || exit 1

install -o root -g root -m 0644 "$here/palace-nvme-smart.service" "$here/palace-nvme-smart.timer" \
  "$here/palace-check-nvme-endurance.timer" "$dest/"
install -o root -g root -m 0644 "$rendered" "$dest/palace-check-nvme-endurance.service"
systemctl daemon-reload
systemctl enable --now palace-nvme-smart.timer palace-check-nvme-endurance.timer
sha256sum "$dest/palace-nvme-smart.service" "$dest/palace-check-nvme-endurance.service" | cut -c1-16
