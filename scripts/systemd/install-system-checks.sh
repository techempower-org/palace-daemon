#!/usr/bin/env bash
# Install the palace lane's SYSTEM checks: every scripts/systemd/palace-check-<name>.service.in (or only the names
# given), run with sudo from the checks owner's account:
#   install-system-checks.sh                    every check with a .service.in template
#   install-system-checks.sh unit-drift ...     only these
# Each check is a system unit run as that account (User=), because on this host a user manager cannot build
# namespaces (kernel.apparmor_restrict_unprivileged_userns=1) and a user unit's ProtectSystem=/ProtectHome=/
# ReadWritePaths=/PrivateTmp= are silently skipped (#366; Flow 971f6aa7). In this order, and nothing is installed
# until every check has passed steps 1-3:
#   1. preconditions: the units' env file is /etc/palace-checks/env, root:root 0600 in a 0700 dir, because PID 1 reads
#      an EnvironmentFile as root and would follow a symlink the account planted in its home (Flow 01969745); when it
#      is absent, root_env.py makes it from ~/.config/palace-checks/env (a regular file the account owns, never a
#      symlink, no value printed), and an existing one is kept as it is, never overwritten (the only change before
#      step 4); it names PALACE_CHECKS_DIR as the line dir the units may write (as install-checks.sh requires); no drop-in dir exists for a check's unit or timer (or palace-vault-files); if a
#      check has user-unit copies, the account's user manager answers (else nothing changes: the user units stay);
#   2. render each .service.in with the account, its home, uid and gid (@USER@/@HOME@/@UID@/@GID@), so no account
#      name is in this repo. The two needle checks may write exactly two files in the runtime dir, the vault CLI's lock
#      and ledger: palace-vault-files.sh, as the account, refuses a symlink or a non-regular file at either name (a
#      ReadWritePaths entry would follow a symlink) and makes a missing one without following any (O_EXCL); their
#      units Require= palace-vault-files.service, which runs the same script before every run as the account (no
#      root step), from a root-owned 0755 copy in /usr/local/libexec/palace-checks (not the account's checkout);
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
#   5. per check, so that whatever fails, an interruption included, exactly one of the user and system timers is
#      left enabled (the check being moved is held in mig_n, and the exit trap rolls it back):
#      a. if it has user copies: disable --now the user timer; wait up to PALACE_INSTALL_WAIT_S (300 s) for a running
#         user run of the check to end, then stop it; confirm the user timer is disabled and inactive and the service
#         inactive. Every state comes from a query that answered with a known state: an error or an empty reply is
#         never read as "stopped" or "not enabled", it fails the step;
#      b. enable --now the system timer and confirm it is enabled and active;
#      c. the real unit's first run (as install-checks.sh does for a user check): start it, wait for it to end (up to
#         PALACE_INSTALL_RUN_CAP_S, 7500 s: palace-secrets runs about 45 min), and require Result=success; then wait
#         for PID 1's end-of-run message for that invocation and a CHECK-line count stable over 2 s (a stability
#         window, not a proof of the stream's end), and require exactly one "CHECK <name>" line in the journal for
#         that unit and InvocationID (journald's fields: the unit cannot set them), and the line file equal to it, read without following a link, newer than the start and not dated in
#         the future. This proves the real unit ran and wrote that line; it is no defence against a hostile checks
#         owner, which owns the line dir;
#      d. only then remove the user unit, timer and wants link, and reload the user manager.
#      Rollback (a failed step, an exit, a signal): disable --now the system timer and confirm it disabled and
#      inactive; stop the system service and wait for it to be inactive or failed (if it will not, say so); then
#      re-enable the user timer and confirm it enabled and active. If the system timer cannot be proven off, the user
#      timer stays off (never two enabled), loudly.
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
envfile="$home/.config/palace-checks/env"   # the account's copy: the source of the root copy, read once
sys_env=/etc/palace-checks/env              # what the system units load (EnvironmentFile=)
rt="/run/user/$uid"
py="$home/.local/share/palace-daemon/venv/bin/python"
needle_probe="$(cd "$here/../checks" && pwd)/needle_probe.py"
probe_name=.palace-check-sandbox-probe
vf=palace-vault-files.service
# palace-vault-files.service runs this root-owned copy, never the account's checkout (xreview #394 r3.1)
helper_dir=/usr/local/libexec/palace-checks
helper="$helper_dir/palace-vault-files.sh"
wait_s="${PALACE_INSTALL_WAIT_S:-300}"
run_cap="${PALACE_INSTALL_RUN_CAP_S:-7500}"
case "$wait_s$run_cap" in *[!0-9]*|"") echo "PALACE_INSTALL_WAIT_S and PALACE_INSTALL_RUN_CAP_S are whole seconds" >&2; exit 2 ;; esac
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
# Said up front: each check's first real run is waited for (step 5c), and palace-secrets' is long.
for n in "${names[@]}"; do
  case "$n" in
    palace-secrets) echo "install-system-checks: this install waits for each check's first real run; palace-secrets' takes about 45-50 min (cap ${run_cap}s)" ;;
    refile-zero) echo "install-system-checks: refile-zero's first run is a read-only dry run of the refile: up to PALACE_REFILE_BUDGET_S (40 min) for its slice, plus the window (cap ${run_cap}s)" ;;
  esac
done
# The line each check writes in the line dir (its NAME in scripts/checks; the integrity run writes the backup's).
line_of() {
  case "$1" in
    palace-backup|palace-backup-integrity) echo palace-backup.line ;;
    palace-secrets) echo palace-secrets.line ;;
    *) echo "palace-$1.line" ;;
  esac
}

# --- 1. preconditions ------------------------------------------------------------------------------------------------
python3 -I "$here/root_env.py" ensure --src "$envfile" --dest "$sys_env" --src-uid "$uid" \
  || { echo "install-system-checks: no root-owned $sys_env, and it could not be made from $envfile (docs/CHECKS.md)" >&2; exit 4; }
want="$(python3 -I "$here/root_env.py" get --dest "$sys_env" PALACE_CHECKS_DIR)" \
  || { echo "install-system-checks: $sys_env could not be read" >&2; exit 4; }
[ "$want" = "$checks" ] || { echo "install-system-checks: PALACE_CHECKS_DIR must be $checks (the units' writable line dir)" >&2; exit 4; }
for n in "${names[@]}"; do
  for d in "$dest/palace-check-$n.service.d" "$dest/palace-check-$n.timer.d" "$dest/$vf.d"; do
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

# --- the exit trap: clean up, and roll back a check caught mid-move ---------------------------------------------------
work="$(mktemp -d)"
probe_dir=""
cleanup_files=()
mig_n=""      # the check being moved: its user timer may be off and its system timer not yet proven
mig_copy=0    # 1 when it had a user timer to give back
cleanup() {
  local rc=$?
  trap '' HUP INT TERM
  set +e
  if [ -n "$mig_n" ]; then
    echo "install-system-checks: $mig_n: stopped mid-move (exit $rc): rolling back" >&2
    rollback "$mig_n" "$mig_copy"
    mig_n=""
    [ "$rc" != 0 ] || rc=1
  fi
  rm -rf -- "${work:?}"
  [ -z "$probe_dir" ] || rm -rf -- "$probe_dir"
  [ ${#cleanup_files[@]} = 0 ] || as_user rm -f -- "${cleanup_files[@]}"
  exit "$rc"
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
vault=0
for n in "${names[@]}"; do
  render "$here/palace-check-$n.service.in" > "$work/palace-check-$n.service"
  ! grep -q '@[A-Z]*@' "$work/palace-check-$n.service" || die "$n: an unrendered @...@ placeholder is left"
  needs_vault "$work/palace-check-$n.service" && vault=1
done
if [ "$vault" = 1 ]; then
  render "$here/$vf.in" > "$work/$vf"
  ! grep -q '@[A-Z]*@' "$work/$vf" || die "$vf: an unrendered @...@ placeholder is left"
  # The two runtime files the needle checks may write, regular files and never a symlink, made by the account if
  # missing: the same script palace-vault-files.service runs before every run.
  as_user /bin/bash "$here/palace-vault-files.sh" "$rt" \
    || die "the vault CLI's runtime files are not plain files (a symlink?): nothing installed"
fi

# --- 3. sandbox self-check of the template ---------------------------------------------------------------------------
# The confining lines of a rendered unit, and its environment, as systemd-run properties (not Exec*).
sandbox_props() {
  grep -E '^(User|Environment|EnvironmentFile|UMask|LimitCORE|NoNewPrivileges|ProtectSystem|ProtectHome|PrivateTmp|PrivateNetwork|ProtectKernelTunables|ProtectKernelModules|ProtectControlGroups|CapabilityBoundingSet|ReadWritePaths|ReadOnlyPaths)=' "$1" \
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
  as_user rm -f -- "${outside[@]}"
  if ! as_user /bin/sh -c 'for f; do : >> "$f" || exit 1; done' sh "${outside[@]}" 2>/dev/null; then
    echo "install-system-checks: $n: positive control failed: the account cannot write ${outside[*]} unsandboxed, so a refusal in the sandbox would prove nothing" >&2
    return 1
  fi
  as_user rm -f -- "${outside[@]}" "$res"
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
  as_user rm -f -- "${outside[@]}" "$res"
  if [ "$ok" = 1 ] && needs_vault "$unit"; then
    as_user rm -f -- "$marker"
    systemd-run --wait --quiet --collect -p StandardOutput=null -p StandardError=null "${P[@]}" \
      "$py" -I "$needle_probe" "$marker" || true
    local got; got="$(as_user cat -- "$marker" 2>/dev/null || true)"
    as_user rm -f -- "$marker"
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
proven=()
for n in "${names[@]}"; do
  if [ "$n" = nvme-endurance ]; then
    install -o root -g root -m 0644 "$here/palace-nvme-smart.service" "$here/palace-nvme-smart.timer" "$dest/"
  fi
  install -o root -g root -m 0644 "$work/palace-check-$n.service" "$dest/palace-check-$n.service"
  install -o root -g root -m 0644 "$here/palace-check-$n.timer" "$dest/palace-check-$n.timer"
  proven+=("palace-check-$n.service" "palace-check-$n.timer")
done
if [ "$vault" = 1 ]; then
  grep -qxF "ExecStart=$helper $rt" "$work/$vf" || die "$vf: its ExecStart is not $helper"
  install -d -o root -g root -m 0755 "$helper_dir"
  install -o root -g root -m 0755 "$here/palace-vault-files.sh" "$helper"
  install -o root -g root -m 0644 "$work/$vf" "$dest/$vf"
  proven+=("$vf")
fi
systemctl daemon-reload
for u in "${proven[@]}"; do
  show="$(systemctl show "$u" -p FragmentPath -p DropInPaths -p NeedDaemonReload)"
  grep -qxF "FragmentPath=$dest/$u" <<<"$show" || die "systemd does not load $u from $dest; the timers stay off"
  grep -qx "DropInPaths=" <<<"$show" || die "$u has drop-ins ($(sed -n 's/^DropInPaths=//p' <<<"$show")); the timers stay off"
  grep -qx "NeedDaemonReload=no" <<<"$show" || die "$u needs a daemon-reload; the timers stay off"
  case "$u" in
    palace-check-*.service)   # the first-run proof reads the line from the journal
      out="$(systemctl show "$u" -p StandardOutput --value)"
      case "$out" in journal|journal+console) ;; *) die "$u logs stdout to '$out', not the journal; the timers stay off" ;; esac ;;
  esac
done
if [ "$vault" = 1 ]; then
  # the helper the unit runs: root's, not writable by anyone else, and the reviewed script
  [ "$(stat -c '%U:%G %a' "$helper_dir")" = "root:root 755" ] || die "$helper_dir is not root's 0755; the timers stay off"
  [ "$(stat -c '%U:%G %a' "$helper")" = "root:root 755" ] || die "$helper is not root's 0755; the timers stay off"
  cmp -s "$here/palace-vault-files.sh" "$helper" || die "$helper differs from the repo's; the timers stay off"
fi

# --- 5. one timer per check, never both, never neither ---------------------------------------------------------------
# One known state from a unit-state query, else fail. is-active exits 3 for inactive and is-enabled 1 for disabled,
# so the exit code alone cannot say "answered": the reply must be one of systemd's words; an error or an empty reply
# (a manager that stopped answering) is never read as "stopped" or "not enabled".
state_of() { # <is-active|is-enabled> <um|systemctl> <unit>
  local out
  out="$("$2" "$1" "$3" 2>/dev/null)" || true
  case "$1:$out" in
    is-active:active|is-active:inactive|is-active:activating|is-active:deactivating|is-active:failed) ;;
    is-active:reloading|is-active:refreshing|is-active:maintenance) ;;
    is-enabled:enabled|is-enabled:enabled-runtime|is-enabled:linked|is-enabled:linked-runtime|is-enabled:alias) ;;
    is-enabled:masked|is-enabled:masked-runtime|is-enabled:static|is-enabled:indirect|is-enabled:disabled) ;;
    is-enabled:generated|is-enabled:transient|is-enabled:bad|is-enabled:not-found) ;;
    *) return 1 ;;
  esac
  printf '%s\n' "$out"
}
running() { case "$1" in active|activating|deactivating|reloading|refreshing) return 0 ;; *) return 1 ;; esac; }
down() { case "$1" in inactive|failed) return 0 ;; *) return 1 ;; esac; }
off() { case "$1" in disabled|not-found) return 0 ;; *) return 1 ;; esac; }

# The system timer, proven off: disabled and inactive. Once it is, the user timer may come back, whatever the service.
sys_timer_down() {
  local tmr="palace-check-$1.timer" s
  systemctl disable --now "$tmr" >/dev/null 2>&1 || { echo "install-system-checks: $1: could not disable the system timer" >&2; return 1; }
  s="$(state_of is-enabled systemctl "$tmr")" && off "$s" || return 1
  s="$(state_of is-active systemctl "$tmr")" && down "$s" || return 1
}
# The system service, proven stopped: a persistent timer can fire on enable, and stopping a timer does not stop the run
# it started. Down means inactive or failed; anything else (maintenance included) is waited for, then a failure.
sys_svc_down() {
  local svc="palace-check-$1.service" s waited=0
  systemctl stop "$svc" >/dev/null 2>&1 || { echo "install-system-checks: $1: could not stop the system service" >&2; return 1; }
  while :; do
    s="$(state_of is-active systemctl "$svc")" || { echo "install-system-checks: $1: systemd did not say whether $svc runs" >&2; return 1; }
    down "$s" && return 0
    [ "$waited" -lt 90 ] || { echo "install-system-checks: $1: the system service is still $s after 90s" >&2; return 1; }
    sleep 5; waited=$((waited + 5))
  done
}
# The user timer back on, proven enabled and active.
user_up() {
  local tmr="palace-check-$1.timer" s
  um enable --now "$tmr" >/dev/null 2>&1 || return 1
  s="$(state_of is-enabled um "$tmr")" && [ "$s" = enabled ] || return 1
  s="$(state_of is-active um "$tmr")" && [ "$s" = active ] || return 1
}
# Two timers is worse only if both are enabled: the user timer comes back as soon as the system timer is proven off,
# even if its service could not be proven stopped (said, with what to look at).
rollback() {
  local n="$1" copy="$2"
  if ! sys_timer_down "$n"; then
    echo "install-system-checks: $n: the system timer could not be proven disabled and inactive, so the user timer stays off (never two enabled): systemctl status palace-check-$n.timer" >&2
    return 1
  fi
  sys_svc_down "$n" \
    || echo "install-system-checks: $n: the system timer is off but its service could not be proven stopped: systemctl status palace-check-$n.service" >&2
  if [ "$copy" = 0 ]; then
    echo "install-system-checks: $n: rolled back to no timer: it had no user timer to restore; the system timer is off" >&2
  elif user_up "$n"; then
    echo "install-system-checks: $n: rolled back: the system timer is disabled and inactive; the user timer is enabled and active again" >&2
  else
    echo "install-system-checks: $n: NEITHER TIMER IS ENABLED: the system timer is off and the user timer did not come back: systemctl --user enable --now palace-check-$n.timer, or rerun this" >&2
  fi
}

# The real unit, run once in its sandbox: Result=success, and its line bound to this invocation by the journal.
# checklib.emit prints the line to stdout, which a system unit sends to the journal; journald (root) tags each entry
# with _SYSTEMD_UNIT and _SYSTEMD_INVOCATION_ID, which the unit cannot set. The journal of this unit and invocation
# must hold exactly one line "CHECK <name> ...", and the line file (read without following a symlink) must equal it
# byte for byte, be newer than the start and not be dated in the future. Each unit's entries are its own, so the
# backup and its integrity run, which write one line file, cannot prove each other. What this proves: the real unit
# ran and wrote that line. It is no defence against a hostile checks owner, which owns the line dir anyway.
# --no-block and a poll, so a signal is handled within 5 s (and the trap stops the run); InactiveEnterTimestamp changes
# when the run ends, also when this start joined a run the timer had just begun.
prove_run() {
  local n="$1" svc="palace-check-$1.service" line ref before show s res ie waited=0
  line="$checks/$(line_of "$n")"
  ref="$work/started-$n"
  : > "$ref"
  before="$(systemctl show "$svc" -p InactiveEnterTimestampMonotonic --value)" || die "$n: systemd did not answer for $svc"
  systemctl start --no-block "$svc" || die "$n: the first run of $svc could not be queued"
  echo "install-system-checks: $n: first run of $svc started; waiting for it to end (at most ${run_cap}s)"
  while :; do
    show="$(systemctl show "$svc" -p ActiveState -p Result -p InactiveEnterTimestampMonotonic)" || die "$n: systemd did not answer for $svc"
    s="$(sed -n 's/^ActiveState=//p' <<<"$show")"
    res="$(sed -n 's/^Result=//p' <<<"$show")"
    ie="$(sed -n 's/^InactiveEnterTimestampMonotonic=//p' <<<"$show")"
    [ -n "$s" ] || die "$n: systemd gave no state for $svc"
    if ! running "$s"; then
      [ "$ie" = "$before" ] || break
      [ -n "$(systemctl list-jobs --no-legend --no-pager "$svc" 2>/dev/null)" ] \
        || die "$n: the first run never started (a dependency failed?): journalctl -u $svc -u $vf"
    fi
    [ "$waited" -lt "$run_cap" ] || die "$n: the first run did not end within ${run_cap}s"
    sleep 5; waited=$((waited + 5))
  done
  [ "$res" = success ] || die "$n: the first run ended with Result=$res: journalctl -u $svc"
  local inv now name got want all fin k c prev
  name="$(line_of "$n")"; name="${name%.line}"
  inv="$(systemctl show "$svc" -p InvocationID --value)" || die "$n: systemd did not answer for $svc"
  [[ "$inv" =~ ^[0-9a-f]{32}$ ]] || die "$n: systemd gave no invocation id for the first run"
  # First the run's end as PID 1 logged it (its own fields UNIT= and INVOCATION_ID=, which only the manager sets on its
  # messages; on systemd 259 a oneshot's start job logs "Finished" (MESSAGE_ID 39f53479...) and the unit
  # "Deactivated successfully" (7ad2d189...)): the unit's processes are gone by then. Then a stability window: the
  # count of CHECK lines must be the same in two reads at least 2 s apart (within 30 s). journald ingests a unit's
  # stdout stream on its own schedule, so this is a stability window, not a proof that the stream reached its end.
  # Each query's output counts only after journalctl exited 0 (no match is an empty reply and 0; a read error is
  # nonzero, whatever it printed first). --sync stays best-effort; grep -c exits 1 on zero matches.
  k=0
  while :; do
    journalctl --sync >/dev/null 2>&1 || true
    fin="$(journalctl -o cat --no-pager _PID=1 "UNIT=$svc" "INVOCATION_ID=$inv" \
          MESSAGE_ID=39f53479d3a045ac8e11786248231fbf MESSAGE_ID=7ad2d189f7e94e70a38c781354912448)" \
      || die "$n: journalctl failed reading the end of invocation $inv"
    [ -z "$fin" ] || break
    [ "$k" -lt 30 ] || die "$n: systemd logged no end of invocation $inv within 30s"
    sleep 1; k=$((k + 1))
  done
  prev=-1; k=0
  while :; do
    all="$(journalctl -o cat --no-pager "_SYSTEMD_UNIT=$svc" "_SYSTEMD_INVOCATION_ID=$inv")" \
      || die "$n: journalctl failed reading the CHECK $name lines of invocation $inv"
    c="$(grep -c "^CHECK $name " <<<"$all" || true)"
    [ "$c" != "$prev" ] || break
    [ "$k" -lt 30 ] || die "$n: the count of CHECK $name lines for invocation $inv did not settle within 30s"
    prev="$c"; sleep 2; k=$((k + 2))
  done
  [ "$c" != 0 ] || die "$n: the journal holds no CHECK $name line for invocation $inv"
  [ "$c" = 1 ] || die "$n: the journal holds more than one CHECK $name line for invocation $inv"
  want="$(grep "^CHECK $name " <<<"$all")"
  [ ! -L "$line" ] && [ -f "$line" ] || die "$n: $line is not a regular file (a symlink?)"
  printf '%s\n' "$want" > "$work/want-$n"
  got="$work/got-$n"
  dd if="$line" of="$got" iflag=nofollow status=none 2>/dev/null || die "$n: $line could not be read without following a link"
  cmp -s "$got" "$work/want-$n" || die "$n: $line is not the line invocation $inv logged"
  [ "$line" -nt "$ref" ] || die "$n: the first run wrote no new $(line_of "$n") in $checks"
  now="$(date +%s)"
  [ "$(stat -c %Y -- "$line")" -le "$now" ] || die "$n: $(line_of "$n") is dated in the future"
  echo "install-system-checks: $n: the first run succeeded and wrote its line (invocation $inv)"
}

migrate() {
  local n="$1" tmr="palace-check-$1.timer" svc="palace-check-$1.service" s waited=0
  mig_copy=0
  has_user_copy "$n" && mig_copy=1
  mig_n="$n"   # from here a failure, an exit or a signal rolls this check back (the exit trap)
  if [ "$mig_copy" = 1 ]; then
    um disable --now "$tmr" >/dev/null 2>&1 || die "$n: the user timer would not disable"
    while :; do
      s="$(state_of is-active um "$svc")" || die "$n: the user manager did not say whether $svc runs"
      running "$s" || break
      if [ "$waited" -ge "$wait_s" ]; then
        echo "install-system-checks: $n: a user run is still $s after ${wait_s}s: stopping it" >&2
        um stop "$svc" >/dev/null 2>&1 || die "$n: the user run would not stop"
        s="$(state_of is-active um "$svc")" || die "$n: the user manager did not say whether $svc runs"
        break
      fi
      sleep 5; waited=$((waited + 5))
    done
    down "$s" || die "$n: the user run is $s, not stopped"
    s="$(state_of is-active um "$tmr")" || die "$n: the user manager did not say whether $tmr runs"
    down "$s" || die "$n: the user timer is $s"
    s="$(state_of is-enabled um "$tmr")" || die "$n: the user manager did not say whether $tmr is enabled"
    off "$s" || die "$n: the user timer is $s"
  fi
  systemctl enable --now "$tmr" >/dev/null 2>&1 || die "$n: the system timer did not come up"
  s="$(state_of is-enabled systemctl "$tmr")" && [ "$s" = enabled ] || die "$n: the system timer did not come up (${s:-no answer})"
  s="$(state_of is-active systemctl "$tmr")" && [ "$s" = active ] || die "$n: the system timer did not come up (${s:-no answer})"
  prove_run "$n"
  mig_n=""     # proven: the user copy may go
  if [ "$mig_copy" = 1 ]; then
    # as the account: root would follow a symlinked dir the account planted under its home
    as_user rm -f -- "$userdir/$svc" "$userdir/$tmr" "$userdir/timers.target.wants/$tmr"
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
  migrate "$n"
done

for n in "${names[@]}"; do sha256sum "$dest/palace-check-$n.service" | cut -c1-16; done
timers=(); for n in "${names[@]}"; do timers+=("palace-check-$n.timer"); done
systemctl list-timers --no-pager "${timers[@]}" 2>/dev/null || true
