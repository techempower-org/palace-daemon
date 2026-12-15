#!/bin/bash
# The vault CLI's two runtime files that the needle checks (palace-secrets, secret-drawers) may write, and nothing
# else in the account's runtime dir: its host lock and its call ledger.
#   palace-vault-files.sh <runtime dir>
# install-system-checks.sh installs this file root-owned 0755 as /usr/local/libexec/palace-checks/palace-vault-files.sh
# (never run from the account's checkout, which the account could rewrite: xreview #394 r3.1), and runs it as the
# account before its probes; palace-vault-files.service runs the installed copy, as the account, before each needle
# check (the checks Require= it), because /run/user is a tmpfs and the files are gone after a reboot.
# Each name must be a regular file owned by the account, never a symlink (a check's ReadWritePaths would follow one):
# anything else is refused (exit 1, and the check does not start). A missing one is created 0600 with noclobber (an
# O_EXCL create), so a symlink planted meanwhile fails the create instead of being followed. An existing file is
# never truncated. No runtime dir: nothing to prepare (the checks then find the vault as it is).
set -eu
d="${1:?usage: palace-vault-files.sh <runtime dir>}"
[ -d "$d" ] || exit 0
umask 077
set -C
for f in "$d/vault-cli.lock" "$d/vault-calls.log"; do
  if [ -L "$f" ] || { [ -e "$f" ] && [ ! -f "$f" ]; }; then
    echo "palace-vault-files: refusing: $f is a symlink or not a regular file" >&2
    exit 1
  fi
  [ -e "$f" ] || : > "$f"
  if [ -L "$f" ] || [ ! -f "$f" ] || [ ! -O "$f" ]; then
    echo "palace-vault-files: refusing: $f is not a regular file owned by this account" >&2
    exit 1
  fi
done
