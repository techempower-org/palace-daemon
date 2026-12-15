#!/usr/bin/env bash
# Install the palace lane's SYSTEM checks: every scripts/systemd/palace-check-<name>.service.in (or only the names
# given), run with sudo from the checks owner's account:
#   install-system-checks.sh                    every check with a .service.in template
#   install-system-checks.sh unit-drift ...     only these
# Each check is a system unit run as that account (User=), because on this host a user manager cannot build
# namespaces (kernel.apparmor_restrict_unprivileged_userns=1) and a user unit's ProtectSystem=/ProtectHome=/
# ReadWritePaths=/PrivateTmp= are silently skipped (#366; Flow 971f6aa7). For each check, in this order:
#   1. render its .service.in with the invoking account (SUDO_USER), its home and uid (@USER@/@HOME@/@UID@), so no
#      account name is in this repo;
#   2. sandbox self-check: a transient unit with the rendered unit's exact confining properties must FAIL a write
#      outside its ReadWritePaths and SUCCEED one inside each of them (a "-" path that is missing is skipped); a unit
#      that lets the vault CLI write (its ReadWritePaths name ~/.config/Bitwarden CLI) must also load mempalace.redact's
#      patterns in that sandbox (the needles; nothing is printed or logged). Any failure stops the install before a
#      file is written;
#   3. install the rendered unit and its timer into /etc/systemd/system, daemon-reload, enable --now the timers;
#   4. only then retire the check's user-unit copies, if any: disable --now the user timer and remove the user unit
#      and timer files, so one check never runs twice.
# nvme-endurance also installs its root producer, palace-nvme-smart.{service,timer} (07:10).
# What the write probe catches, measured as root (review #366 r3 note 4): removing ProtectHome= (the outside probe is
# under the home dir, and systemd leaves /home, /root and /run/user to ProtectHome= even under ProtectSystem=strict) or
# a ReadWritePaths= entry (its inside write fails). It does NOT catch removing or weakening ProtectSystem=; the
# exact-property tests (tests/test_check_system_units.py, tests/test_nvme_endurance_units.py) catch that and every
# other property.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 2; }
user="${SUDO_USER:?run through sudo from the checks owner account}"
home="$(getent passwd "$user" | cut -d: -f6)"
uid="$(id -u "$user")"
group="$(id -gn "$user")"
case "$user$home$uid" in *[!A-Za-z0-9_./-]*) echo "refusing an unusual user or home" >&2; exit 2 ;; esac
dest=/etc/systemd/system
userdir="$home/.config/systemd/user"
checks="$home/.local/state/checks"
probe_name=.palace-check-sandbox-probe

names=("$@")
if [ ${#names[@]} = 0 ]; then
  for f in "$here"/palace-check-*.service.in; do n="${f##*/palace-check-}"; names+=("${n%.service.in}"); done
fi
for n in "${names[@]}"; do
  case "$n" in *[!a-z0-9-]*|"") echo "install-system-checks: bad check name '$n'" >&2; exit 2 ;; esac
  [ -f "$here/palace-check-$n.service.in" ] && [ -f "$here/palace-check-$n.timer" ] \
    || { echo "install-system-checks: no palace-check-$n.service.in + .timer here" >&2; exit 2; }
done

# The dirs the units write: made 0700 for the account when missing (an existing dir keeps its mode).
for d in "$checks" "$home/.local/state/palace-secrets"; do
  [ -d "$d" ] || install -d -o "$user" -g "$group" -m 0700 "$d"
done

work="$(mktemp -d)"; trap 'rm -rf -- "${work:?}"' EXIT
render() { sed -e "s#@USER@#$user#g" -e "s#@HOME@#$home#g" -e "s#@UID@#$uid#g" "$1"; }

# The confining lines of a rendered unit, as systemd-run properties (everything that confines it, and the
# environment the vault probe needs; not ExecStart).
sandbox_props() {
  grep -E '^(User|Environment|UMask|LimitCORE|NoNewPrivileges|ProtectSystem|ProtectHome|PrivateTmp|PrivateNetwork|ProtectKernelTunables|ProtectKernelModules|ProtectControlGroups|CapabilityBoundingSet|ReadWritePaths)=' "$1" \
    | sed 's/^/-p\n/'
}
# The unit's ReadWritePaths entries, one per line, unquoted ("-" kept: the entry is optional).
rw_paths() { grep -E '^ReadWritePaths=' "$1" | cut -d= -f2- | xargs -n1 printf '%s\n'; }

sandbox_selfcheck() {
  local unit="$1" n="$2" outside="$home/.local/state/$probe_name" p ok=1
  local -a inside=() P
  while IFS= read -r p; do
    case "$p" in -*) p="${p#-}"; [ -d "$p" ] || continue ;; esac
    inside+=("$p/$probe_name")
  done < <(rw_paths "$unit")
  [ ${#inside[@]} -gt 0 ] || { echo "install-system-checks: $n has no writable path to probe" >&2; return 1; }
  rm -f -- "$outside" "${inside[@]}"
  mapfile -t P < <(sandbox_props "$unit")
  systemd-run --wait --quiet --collect -p StandardOutput=null -p StandardError=null "${P[@]}" \
    /bin/sh -c 'touch "$1" 2>/dev/null; shift; for f; do touch "$f"; done' sh "$outside" "${inside[@]}" || true
  [ -e "$outside" ] && { echo "install-system-checks: $n: SANDBOX FAILED: a write outside ReadWritePaths succeeded" >&2; ok=0; }
  for p in "${inside[@]}"; do
    [ -e "$p" ] || { echo "install-system-checks: $n: a write inside ReadWritePaths failed (${p%/"$probe_name"})" >&2; ok=0; }
  done
  rm -f -- "$outside" "${inside[@]}"
  if [ "$ok" = 1 ] && grep -q '^ReadWritePaths=.*Bitwarden CLI' "$unit"; then
    # The needles load in this sandbox: the vault CLI can write what it must (exit status by a marker in the line
    # dir; output to null, so no error text reaches the journal).
    local marker="$checks/.palace-check-vault-probe"
    rm -f -- "$marker"
    systemd-run --wait --quiet --collect -p StandardOutput=null -p StandardError=null "${P[@]}" \
      /bin/sh -c '"$1" -I -c "from mempalace import redact; redact.patterns()" && touch "$2"' sh \
      "$home/.local/share/palace-daemon/venv/bin/python" "$marker" || true
    if [ -e "$marker" ]; then rm -f -- "$marker"
    else echo "install-system-checks: $n: mempalace.redact's patterns did not load in the sandbox (vault locked, or the vault CLI cannot write)" >&2; ok=0; fi
  fi
  [ "$ok" = 1 ] && echo "install-system-checks: $n: sandbox self-check ok (outside write refused, inside writes worked)"
  [ "$ok" = 1 ]
}

for n in "${names[@]}"; do
  render "$here/palace-check-$n.service.in" > "$work/palace-check-$n.service"
  if grep -q '@[A-Z]*@' "$work/palace-check-$n.service"; then
    echo "install-system-checks: $n: an unrendered @...@ placeholder is left" >&2; exit 1
  fi
done
for n in "${names[@]}"; do
  sandbox_selfcheck "$work/palace-check-$n.service" "$n" || exit 1
done

timers=()
for n in "${names[@]}"; do
  if [ "$n" = nvme-endurance ]; then
    install -o root -g root -m 0644 "$here/palace-nvme-smart.service" "$here/palace-nvme-smart.timer" "$dest/"
    timers+=(palace-nvme-smart.timer)
  fi
  install -o root -g root -m 0644 "$work/palace-check-$n.service" "$dest/palace-check-$n.service"
  install -o root -g root -m 0644 "$here/palace-check-$n.timer" "$dest/palace-check-$n.timer"
  timers+=("palace-check-$n.timer")
done
systemctl daemon-reload
systemctl enable --now "${timers[@]}"

# Retire the user-unit copies of exactly these checks (after the system timers are on, so no run is lost).
retired=0
for n in "${names[@]}"; do
  svc="palace-check-$n.service" tmr="palace-check-$n.timer"
  [ -e "$userdir/$svc" ] || [ -e "$userdir/$tmr" ] || [ -L "$userdir/timers.target.wants/$tmr" ] || continue
  systemctl --user -M "$user@" disable --now "$tmr" >/dev/null 2>&1 \
    || echo "install-system-checks: $n: the user manager did not answer; removing its user files anyway" >&2
  rm -f -- "$userdir/$svc" "$userdir/$tmr" "$userdir/timers.target.wants/$tmr"
  echo "install-system-checks: $n: user unit and timer retired"
  retired=1
done
[ "$retired" = 0 ] || systemctl --user -M "$user@" daemon-reload >/dev/null 2>&1 || true

for n in "${names[@]}"; do sha256sum "$dest/palace-check-$n.service" | cut -c1-16; done
systemctl list-timers "${timers[@]}" --no-pager
