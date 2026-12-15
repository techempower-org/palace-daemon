#!/usr/bin/env bash
# Install the palace lane's SYSTEM checks: every scripts/systemd/palace-check-<name>.service.in (or only the names
# given), run with sudo from the checks owner's account:
#   install-system-checks.sh                    every check with a .service.in template
#   install-system-checks.sh unit-drift ...     only these
# Each check is a system unit run as that account (User=), because on this host a user manager cannot build
# namespaces (kernel.apparmor_restrict_unprivileged_userns=1) and a user unit's ProtectSystem=/ProtectHome=/
# ReadWritePaths=/PrivateTmp= are silently skipped (#366; Flow 971f6aa7). In this order, and nothing is written
# until every check has passed steps 1-3:
#   1. preconditions: ~/.config/palace-checks/env names PALACE_CHECKS_DIR as the line dir the units may write (as
#      install-checks.sh requires); no drop-in dir exists for a check's unit or timer; if a check has user-unit copies,
#      the account's user manager answers (else nothing changes: the user units stay);
#   2. render each .service.in with the account, its home, uid and gid (@USER@/@HOME@/@UID@/@GID@), so no account
#      name is in this repo;
#   3. sandbox self-check of the TEMPLATE: a transient unit with the rendered unit's confining lines must refuse a
#      write to a path only ProtectHome= guards (in the home dir) and to one only ProtectSystem=strict guards (a dir
#      under /var/lib the account owns; not /var/tmp, which PrivateTmp= replaces), after the same writes succeeded as
#      the account unsandboxed (the positive control: else the refusal could be plain permissions); it must take a
#      write in each ReadWritePaths entry ("-" entries that are missing are skipped). A unit that lets the vault CLI
#      write (its ReadWritePaths name ~/.config/Bitwarden CLI) must also run scripts/checks/needle_probe.py in that
#      sandbox with the unit's EnvironmentFile: every configured needle loaded, and a fake key built at run time
#      redacted (counts and a boolean only);
#   4. install the rendered units and timers, daemon-reload, and prove the INSTALLED unit is the template: systemd
#      loads it from /etc/systemd/system with no drop-in (DropInPaths empty, for the service and the timer) and no
#      reload pending; the transient probe proves the template's sandbox, this proves nothing changes it;
#   5. per check, so a failure leaves exactly one of the user and system timers enabled, never both, never neither:
#      a. if it has user copies: disable --now the user timer; wait up to PALACE_INSTALL_WAIT_S (300 s) for a running
#         user run of the check to end, then stop it; confirm the user timer is disabled and inactive and the service
#         inactive, else re-enable the user timer and stop;
#      b. enable --now the system timer and confirm it is enabled and active, else disable it, re-enable the user
#         timer (if there was one), and stop;
#      c. only then remove the user unit, timer and wants link, and reload the user manager.
# nvme-endurance also installs its root producer, palace-nvme-smart.{service,timer} (07:10).
# The exact properties are pinned by tests/test_check_system_units.py and tests/test_nvme_endurance_units.py; the
# write probe does NOT catch a weakened ProtectSystem= that still makes /var/lib read-only (e.g. "full"): those tests do.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 2; }
user="${SUDO_USER:?run through sudo from the checks owner account}"
home="$(getent passwd "$user" | cut -d: -f6)"
uid="$(id -u "$user")"
gid="$(id -g "$user")"
group="$(id -gn "$user")"
case "$user$home$uid$gid$group" in *[!A-Za-z0-9_./-]*) echo "refusing an unusual user or home" >&2; exit 2 ;; esac
dest=/etc/systemd/system
userdir="$home/.config/systemd/user"
checks="$home/.local/state/checks"
envfile="$home/.config/palace-checks/env"
rt="/run/user/$uid"
py="$home/.local/share/palace-daemon/venv/bin/python"
needle_probe="$(cd "$here/../checks" && pwd)/needle_probe.py"
probe_name=.palace-check-sandbox-probe
wait_s="${PALACE_INSTALL_WAIT_S:-300}"
case "$wait_s" in *[!0-9]*|"") echo "PALACE_INSTALL_WAIT_S must be whole seconds" >&2; exit 2 ;; esac
die() { echo "install-system-checks: $*" >&2; exit 1; }

names=("$@")
if [ ${#names[@]} = 0 ]; then
  for f in "$here"/palace-check-*.service.in; do n="${f##*/palace-check-}"; names+=("${n%.service.in}"); done
fi
for n in "${names[@]}"; do
  case "$n" in *[!a-z0-9-]*|"") echo "install-system-checks: bad check name '$n'" >&2; exit 2 ;; esac
  [ -f "$here/palace-check-$n.service.in" ] && [ -f "$here/palace-check-$n.timer" ] \
    || { echo "install-system-checks: no palace-check-$n.service.in + .timer here" >&2; exit 2; }
done

# --- 1. preconditions ------------------------------------------------------------------------------------------------
[ -r "$envfile" ] || { echo "install-system-checks: $envfile is missing (docs/CHECKS.md)" >&2; exit 4; }
want="$(sed -n 's/^PALACE_CHECKS_DIR=//p' "$envfile" | tr -d '"')"
[ "$want" = "$checks" ] || { echo "install-system-checks: PALACE_CHECKS_DIR must be $checks (the units' writable line dir)" >&2; exit 4; }
for n in "${names[@]}"; do
  for d in "$dest/palace-check-$n.service.d" "$dest/palace-check-$n.timer.d"; do
    [ ! -e "$d" ] || die "$n: $d exists; a drop-in could change the sandbox the self-check proves: fold it into the template or remove it"
  done
done
um() { systemctl --user -M "$user@" "$@"; }
has_user_copy() { [ -e "$userdir/palace-check-$1.service" ] || [ -e "$userdir/palace-check-$1.timer" ] || [ -L "$userdir/timers.target.wants/palace-check-$1.timer" ]; }
for n in "${names[@]}"; do
  if has_user_copy "$n"; then
    um show -p Version >/dev/null 2>&1 \
      || die "the user manager of $user does not answer, and $n has user units to retire: nothing changed (the user units stay)"
    break
  fi
done

# Cleanup on every exit, an interruption included: the work dir, the /var/lib probe dir and every probe file.
work="$(mktemp -d)"
probe_dir=""
cleanup_files=()
cleanup() {
  rm -rf -- "${work:?}"
  [ -z "$probe_dir" ] || rm -rf -- "$probe_dir"
  [ ${#cleanup_files[@]} = 0 ] || rm -f -- "${cleanup_files[@]}"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

as_user() { runuser -u "$user" -- "$@"; }
# The dirs the units write, made by the account (every missing component is then its own, 0700).
as_user mkdir -p -m 0700 "$checks" "$home/.local/state/palace-secrets"
# The ProtectSystem-only outside path: a dir under /var/lib that the account owns.
probe_dir="$(mktemp -d /var/lib/palace-check-probe.XXXXXX)"
chown "$user:$group" "$probe_dir"

# --- 2. render -------------------------------------------------------------------------------------------------------
render() { sed -e "s#@USER@#$user#g" -e "s#@HOME@#$home#g" -e "s#@UID@#$uid#g" -e "s#@GID@#$gid#g" "$1"; }
needs_vault() { grep -q '^ReadWritePaths=.*Bitwarden CLI' "$1"; }
for n in "${names[@]}"; do
  render "$here/palace-check-$n.service.in" > "$work/palace-check-$n.service"
  ! grep -q '@[A-Z]*@' "$work/palace-check-$n.service" || die "$n: an unrendered @...@ placeholder is left"
done
# The vault CLI's two runtime files (its host lock and call ledger) are allowlisted one by one, so they must exist:
# made by the account if missing, never truncated (the unit's ExecStartPre does the same before every run, since
# /run/user is a tmpfs).
for n in "${names[@]}"; do
  if needs_vault "$work/palace-check-$n.service" && [ -d "$rt" ]; then
    as_user /bin/sh -c 'umask 077; touch -a "$1" "$2"' sh "$rt/vault-cli.lock" "$rt/vault-calls.log"
    break
  fi
done

# --- 3. sandbox self-check of the template ---------------------------------------------------------------------------
# The confining lines of a rendered unit, and its environment, as systemd-run properties (not Exec*).
sandbox_props() {
  grep -E '^(User|Environment|EnvironmentFile|UMask|LimitCORE|NoNewPrivileges|ProtectSystem|ProtectHome|PrivateTmp|PrivateNetwork|ProtectKernelTunables|ProtectKernelModules|ProtectControlGroups|CapabilityBoundingSet|ReadWritePaths)=' "$1" \
    | sed 's/^/-p\n/'
}
# The unit's ReadWritePaths entries, one per line, unquoted ("-" kept: the entry is optional).
rw_paths() { grep -E '^ReadWritePaths=' "$1" | cut -d= -f2- | xargs -n1 printf '%s\n'; }
# Each path gets one append-open (": >>": creates a missing file, never truncates); a line "w <path>" or "r <path>"
# per path goes to the result file, which is in the line dir (no result file = the line dir took no write).
PROBE='res=$1; shift; for f; do if ( : >> "$f" ) 2>/dev/null; then echo "w $f"; else echo "r $f"; fi; done > "$res"'

sandbox_selfcheck() {
  local unit="$1" n="$2" p ok=1 res="$checks/.palace-check-probe-result" marker="$checks/.palace-check-needle-probe"
  local -a outside=("$home/.local/state/$probe_name" "$probe_dir/$probe_name") inside=() P
  while IFS= read -r p; do
    case "$p" in -*) p="${p#-}"; [ -e "$p" ] || continue ;; esac
    if [ -d "$p" ]; then inside+=("$p/$probe_name"); cleanup_files+=("$p/$probe_name"); else inside+=("$p"); fi
  done < <(rw_paths "$unit")
  [ ${#inside[@]} -gt 0 ] || { echo "install-system-checks: $n has no writable path to probe" >&2; return 1; }
  cleanup_files+=("${outside[@]}" "$res" "$marker")
  # positive control: as the account, unsandboxed, both outside paths take the write
  rm -f -- "${outside[@]}"
  if ! as_user /bin/sh -c 'for f; do : >> "$f" || exit 1; done' sh "${outside[@]}" 2>/dev/null; then
    echo "install-system-checks: $n: positive control failed: the account cannot write ${outside[*]} unsandboxed, so a refusal in the sandbox would prove nothing" >&2
    return 1
  fi
  rm -f -- "${outside[@]}" "$res"
  mapfile -t P < <(sandbox_props "$unit")
  systemd-run --wait --quiet --collect -p StandardOutput=null -p StandardError=null "${P[@]}" \
    /bin/sh -c "$PROBE" sh "$res" "${outside[@]}" "${inside[@]}" || true
  [ -s "$res" ] || { echo "install-system-checks: $n: the probe wrote no result (the line dir took no write)" >&2; return 1; }
  for p in "${outside[@]}"; do
    grep -qxF "r $p" "$res" || { echo "install-system-checks: $n: SANDBOX FAILED: a write outside ReadWritePaths succeeded ($p)" >&2; ok=0; }
  done
  for p in "${inside[@]}"; do
    grep -qxF "w $p" "$res" || { echo "install-system-checks: $n: a write inside ReadWritePaths failed (${p%/"$probe_name"})" >&2; ok=0; }
  done
  rm -f -- "${outside[@]}" "$res"
  if [ "$ok" = 1 ] && needs_vault "$unit"; then
    rm -f -- "$marker"
    systemd-run --wait --quiet --collect -p StandardOutput=null -p StandardError=null "${P[@]}" \
      "$py" -I "$needle_probe" "$marker" || true
    local got; got="$(cat -- "$marker" 2>/dev/null || true)"
    rm -f -- "$marker"
    if [[ "$got" =~ ^needles=([1-9][0-9]*)\ configured=([0-9]+)\ control=1$ ]] && [ "${BASH_REMATCH[1]}" = "${BASH_REMATCH[2]}" ]; then
      echo "install-system-checks: $n: needles load in the sandbox ($got)"
    else
      echo "install-system-checks: $n: the needle probe failed in the sandbox (${got:-no result}): vault locked, or the vault CLI cannot write" >&2; ok=0
    fi
  fi
  [ "$ok" = 1 ] && echo "install-system-checks: $n: sandbox self-check ok (outside writes refused after the control took them; inside writes worked)"
  [ "$ok" = 1 ]
}
for n in "${names[@]}"; do
  sandbox_selfcheck "$work/palace-check-$n.service" "$n" || exit 1
done

# --- 4. install, and prove the installed unit is the template --------------------------------------------------------
for n in "${names[@]}"; do
  if [ "$n" = nvme-endurance ]; then
    install -o root -g root -m 0644 "$here/palace-nvme-smart.service" "$here/palace-nvme-smart.timer" "$dest/"
  fi
  install -o root -g root -m 0644 "$work/palace-check-$n.service" "$dest/palace-check-$n.service"
  install -o root -g root -m 0644 "$here/palace-check-$n.timer" "$dest/palace-check-$n.timer"
done
systemctl daemon-reload
for n in "${names[@]}"; do
  for u in "palace-check-$n.service" "palace-check-$n.timer"; do
    show="$(systemctl show "$u" -p FragmentPath -p DropInPaths -p NeedDaemonReload)"
    grep -qxF "FragmentPath=$dest/$u" <<<"$show" || die "$n: systemd does not load $u from $dest; the timers stay off"
    grep -qx "DropInPaths=" <<<"$show" || die "$n: $u has drop-ins ($(sed -n 's/^DropInPaths=//p' <<<"$show")); the timers stay off"
    grep -qx "NeedDaemonReload=no" <<<"$show" || die "$n: $u needs a daemon-reload; the timers stay off"
  done
done

# --- 5. one timer per check, never both, never neither ---------------------------------------------------------------
running() { case "$1" in active|activating|deactivating|reloading|refreshing) return 0 ;; *) return 1 ;; esac; }
user_back() { # re-enable the user timer after a failed step; says which state the check is left in
  if um enable --now "palace-check-$1.timer" >/dev/null 2>&1 && [ "$(um is-enabled "palace-check-$1.timer" 2>/dev/null)" = enabled ]; then
    echo "install-system-checks: $1: the user timer is enabled again; the system timer is off" >&2
  else
    echo "install-system-checks: $1: NEITHER TIMER IS ENABLED: enable palace-check-$1.timer (user) or rerun this" >&2
  fi
}
migrate() {
  local n="$1" tmr="palace-check-$1.timer" svc="palace-check-$1.service" copy=0 state waited=0
  has_user_copy "$n" && copy=1
  if [ "$copy" = 1 ]; then
    um disable --now "$tmr" >/dev/null 2>&1 || true
    while state="$(um is-active "$svc" 2>/dev/null || true)"; running "$state"; do
      if [ "$waited" -ge "$wait_s" ]; then
        echo "install-system-checks: $n: a user run is still $state after ${wait_s}s: stopping it" >&2
        um stop "$svc" >/dev/null 2>&1 || true
        break
      fi
      sleep 5; waited=$((waited + 5))
    done
    if running "$(um is-active "$svc" 2>/dev/null || true)" || running "$(um is-active "$tmr" 2>/dev/null || true)" \
       || [ "$(um is-enabled "$tmr" 2>/dev/null || true)" = enabled ]; then
      echo "install-system-checks: $n: the user timer or a user run would not stop" >&2
      user_back "$n"; return 1
    fi
  fi
  if ! systemctl enable --now "$tmr" >/dev/null 2>&1 || [ "$(systemctl is-enabled "$tmr" 2>/dev/null || true)" != enabled ] \
     || [ "$(systemctl is-active "$tmr" 2>/dev/null || true)" != active ]; then
    echo "install-system-checks: $n: the system timer did not come up" >&2
    systemctl disable --now "$tmr" >/dev/null 2>&1 || true
    if [ "$copy" = 1 ]; then user_back "$n"; else echo "install-system-checks: $n: no timer is enabled" >&2; fi
    return 1
  fi
  if [ "$copy" = 1 ]; then
    rm -f -- "$userdir/$svc" "$userdir/$tmr" "$userdir/timers.target.wants/$tmr"
    um daemon-reload >/dev/null 2>&1 || echo "install-system-checks: $n: user manager reload failed; its timer is disabled and stopped, so it cannot fire" >&2
    echo "install-system-checks: $n: the system timer is on; the user unit and timer are retired"
  else
    echo "install-system-checks: $n: the system timer is on"
  fi
}
for n in "${names[@]}"; do
  if [ "$n" = nvme-endurance ]; then
    systemctl enable --now palace-nvme-smart.timer >/dev/null 2>&1 || die "nvme-endurance: palace-nvme-smart.timer did not come up"
  fi
  migrate "$n" || exit 1
done

for n in "${names[@]}"; do sha256sum "$dest/palace-check-$n.service" | cut -c1-16; done
timers=(); for n in "${names[@]}"; do timers+=("palace-check-$n.timer"); done
systemctl list-timers --no-pager "${timers[@]}" 2>/dev/null || true
