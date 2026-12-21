#!/usr/bin/env bash
# Prints a curl config that carries the palace API key as a header, for `curl -K <(scripts/key-cfg.sh) ...`.
# The key comes from PALACE_API_KEY in the environment, never from argv (argv is readable by every local user
# through /proc/<pid>/cmdline and ps). No key: nothing printed. A key holding a control character: refused,
# exit 2, nothing printed (a newline would start another config line; the curl reading this then sends no key).
set -u
KEY=${PALACE_API_KEY:-}
# The key reaches curl as a config read from a pipe (bash's printf is a builtin, so no process gets the key in
# its argv, which every local user can read through /proc/<pid>/cmdline and ps). Quotes and backslashes are
# escaped for curl's config syntax; no key, an empty config. A key holding a control character is refused before
# any curl runs (key_check, in this shell: a newline would start another config line, and a failure inside <( )
# would not stop the curl reading it); key_cfg prints nothing for one too. scripts/key-cfg.sh is the same code.
key_check() {
  case ${KEY:-} in
    *[[:cntrl:]]*) echo "refusing: PALACE_API_KEY holds a control character" >&2; return 1 ;;
  esac
}
key_cfg() {
  [ -n "${KEY:-}" ] || return 0
  key_check 2>/dev/null || return 0
  local k=${KEY//\\/\\\\}
  printf 'header = "x-api-key: %s"\n' "${k//\"/\\\"}"
}
key_check || exit 2
key_cfg
