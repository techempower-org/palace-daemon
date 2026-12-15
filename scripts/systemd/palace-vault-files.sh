#!/bin/bash
# The vault CLI's two runtime files that the needle checks (palace-secrets, secret-drawers) may write, and nothing
# else in the account's runtime dir: its host lock and its call ledger. Run as the checks owner, never as root, by
# palace-vault-files.service before each needle check (Requires=/After=) and by install-system-checks.sh.
#   palace-vault-files.sh <runtime dir>
# Each must be a regular file, never a symlink (a check's ReadWritePaths would follow one, and could make the cached
# session token writable in its sandbox): one that is a symlink or not a regular file is refused (exit 1, and the
# check does not start); a missing one is created 0600 with O_EXCL (noclobber), so a symlink planted meanwhile fails
# the create instead of being followed. An existing file is never truncated. No runtime dir: nothing to prepare (the
# checks then find the vault as it is).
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
done
