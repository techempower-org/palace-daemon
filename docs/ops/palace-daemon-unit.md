# Installing palace-daemon.service

The unit in this repo is the unit on the palace host, byte for byte, with nothing on top. `CHECK palace-unit-drift`
([CHECKS.md](../CHECKS.md)) compares them every day at 07:05.

## The env file: two copies

The unit loads its secrets from **`/etc/palace-daemon/env`**, root:root `0600` in a root:root `0700` directory. It
used to load `~/.config/palace-daemon/env`. PID 1 reads an `EnvironmentFile=` as root before `User=` applies, so a
file the account can replace with a symlink let the account have root read any file into the daemon's environment,
or log a rejected line of it to the journal. Killing its own daemon was enough, because `Restart=always` re-reads
the file about 10 s later (raven 103 b, Flow 01969745). `tests/test_unit_env_off_home.py` fails on any system unit
in this repo that names an env file or credential under a home.

The account keeps **`~/.config/palace-daemon/env`** as its own client copy. The MCP wrapper, hooks, checks and
scripts read it as the account, and none of them changed. Only what the clients read needs to be in it:
`PALACE_API_KEY`, `PALACE_DAEMON_URL` and `MEMPALACE_POSTGRES_DSN`, plus any client override it already holds
(`PALACE_MCP_MODE`, `PALACE_MCP_TIMEOUT`, `MEMPALACE_CONFIG`: the MCP wrapper exports them to the bridge). Trim it to
those **only as the last step of the move**, below ([The move to /etc, in order](#the-move-to-etc-in-order)).

**A key rotation updates both files:** `/etc/palace-daemon/env` (as root, `sudoedit`; then restart the daemon in a
quiet window) and `~/.config/palace-daemon/env` (as the account). The installer makes the `/etc` file only when it
is absent and never overwrites it, so a rotation done only in the home copy never reaches the daemon.

## Change a setting

Edit `palace-daemon.service` here, by PR, then install it (below). Do not add a drop-in, and do not run
`systemctl set-property`:

- A drop-in under `/etc/systemd/system/palace-daemon.service.d/` shows in the check as `warn … drop-in(s) on top`.
  A dated trial is allowed (for example a 24 h allocator trial); fold it into the unit or remove it when the trial
  ends.
- `systemctl set-property palace-daemon …` writes a drop-in under **`/etc/systemd/system.control/`**, a directory
  that is easy to miss. On 2026-11-21 two lived there: `50-MemoryMax.conf` (8G) and `50-MemorySwapMax.conf` (3G). The 8G
  override only lost to the 6G cap because another drop-in happened to sort after it. Running `set-property` again
  would silently bring it back. The check names these as `(set-property)`.

## Install

On the palace host, from the synced tree after it is aligned to `main`:

    sudo python3 -I scripts/systemd/install_daemon_unit.py [--expect Environment]

00. If `/etc/palace-daemon/env` is absent, it makes it from the `User=` account's `~/.config/palace-daemon/env`
    (`scripts/systemd/root_env.py`). The source must be a regular file the account owns; it is never followed
    through a symlink, and no value is printed. An existing `/etc` file is kept as it is, and is refused (exit 7,
    nothing changed) if it is a symlink or anything but root's `0600` file in root's `0700` dir. This step runs even
    when the unit already matches, so the daemon always has its file before its next start.
0. It refuses to start, changing nothing, in two cases:
   - `--expect` names any key but `Environment` (exit 2);
   - the unit or a drop-in is a symlink (exit 3, named), because a backup would restore it as a plain file.
1. If the installed unit already matches and no drop-in exists, it does nothing, except that it runs a pending
   daemon-reload.
2. Otherwise it makes `/var/backups/palace-daemon-unit/palace-daemon-unit-<date>-<time>-<random>/`, containing:
   - the whole `systemctl show` output from before;
   - the old unit (copied);
   - every drop-in, moved, under its original path. That covers both
     `/etc/systemd/system/palace-daemon.service.d/` and `/etc/systemd/system.control/palace-daemon.service.d/`;
   - `MANIFEST.tsv`, the listing. It says `absent` when there was no unit before.
3. It writes the repo unit and runs `systemctl daemon-reload`. **It never restarts the daemon.** If the reload fails,
   it restores everything from the backup it just made and exits 5.
4. It diffs `systemctl show` before and after. Only the unit's source, `Documentation` and the live counters may
   change unannounced. Any other key is an effective change, `Environment` included (it takes effect at the next
   start). A key named with `--expect` is printed as expected; any other key makes it print the restore command and
   exit 3.
   - On 2026-11-21 the install was expected to change `Environment` and nothing else. The repo pins
     `PALACE_RERANK_MODEL`; the old unit didn't, and the pinned value is the code's default.

Then:

- Restart only if the change needs one (an `Environment=` or `ExecStart=` change does). Never between 01:00 and
  03:00, the nightly dump.
- Run `systemctl --user start palace-check-unit-drift.service`. The line should read `ok`.

## The move to /etc, in order

The first install of the unit that loads `/etc/palace-daemon/env` is a move, done once, in an announced window, in
this order. Each step must pass before the next one. No step prints a value.

1. **Install.** `sudo python3 -I scripts/systemd/install_daemon_unit.py`. Expect **exit 3**, and read the message:
   it must name `EnvironmentFiles` as the only effective change. `--expect` accepts only `Environment` (Sen's #349
   ruling), so this change is not waved through. Exit 3 has a second meaning: a unit or drop-in that is a symlink is
   refused, and nothing changed. If the message says that, or names any other key, stop; after an effective change,
   run the `--restore` it prints. Exit 7 means the `/etc` copy was refused (named), and nothing changed.
2. **Stat the /etc files, no values.**
   `sudo stat -c '%n %U:%G %a' /etc/palace-daemon /etc/palace-daemon/env` must print `root:root 700` for the dir and
   `root:root 600` for the file, and `sudo test -s /etc/palace-daemon/env` must succeed.
3. **Compare key names, never values.** The two files must hold the same names:

       diff <(sudo sed -n 's/^[[:space:]]*\([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p' /etc/palace-daemon/env | sort) \
            <(sed -n 's/^[[:space:]]*\([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p' ~/.config/palace-daemon/env | sort)

   No output. An `/etc` file that existed before the install is kept, not refreshed: if a name differs, fix the
   `/etc` file with `sudoedit` before going on.

   Then check that the key is not empty, by exit code (it prints no value):
   `sudo python3 -I -B scripts/systemd/root_env.py set --dest /etc/palace-daemon/env PALACE_API_KEY` must exit 0.
   An empty `PALACE_API_KEY=` turns the daemon's auth off, and the daemon listens on every address. Exit 5 means the
   key is empty or missing. It reads the file as systemd does: an `export PALACE_API_KEY=` line counts as missing
   (systemd ignores it), and so does a `PALACE_API_KEY=` line inside another key's quoted value, which systemd reads
   across lines. Fix the `/etc` file with `sudoedit` and check again before the restart.
4. **One restart, in the window** (never 01:00–03:00): `sudo systemctl restart palace-daemon`. Then
   `systemctl show palace-daemon -p EnvironmentFiles` names `/etc/palace-daemon/env`.
5. **Health and auth.** `/health` answers 200, and one authenticated request succeeds. A request **without** the key
   is refused:
   `curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8085/mcp -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'`
   answers `401`: auth is on. `000` means nothing answered: the daemon is not listening (it did not come up), so read
   `journalctl -u palace-daemon` and do not go on. Any other code means auth is off: stop the daemon and fix the key
   before anything else.
6. **Trim the home copy, last.** Only now cut `~/.config/palace-daemon/env` to what the account's clients read:
   `PALACE_API_KEY`, `PALACE_DAEMON_URL` and `MEMPALACE_POSTGRES_DSN`, plus any client override it already held
   (`PALACE_MCP_MODE`, `PALACE_MCP_TIMEOUT`, `MEMPALACE_CONFIG`: the MCP wrapper exports them to the bridge). Check
   names only:

       sed -n 's/^[[:space:]]*\([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p' ~/.config/palace-daemon/env \
           | grep -vxE 'PALACE_API_KEY|PALACE_DAEMON_URL|MEMPALACE_POSTGRES_DSN|PALACE_MCP_MODE|PALACE_MCP_TIMEOUT|MEMPALACE_CONFIG'

   prints nothing, and each required name is there:

       for k in PALACE_API_KEY PALACE_DAEMON_URL MEMPALACE_POSTGRES_DSN; do grep -qE "^[[:space:]]*$k=" ~/.config/palace-daemon/env || echo "missing: $k"; done

   prints nothing. (A count of matching lines would pass a file that holds one of them three times.)
7. Run `systemctl --user start palace-check-unit-drift.service`. The line should read `ok`.

> [!WARNING]
> **After step 6 the home copy is no longer a full env file.**
>
> - A `--restore` puts back the old unit, which loads the home file. Put the full file back in the home **first**,
>   or the daemon's next start (any crash, under `Restart=always`) runs without every setting that was only in it.
>   Run it **as the account**, so root only reads `/etc` and never writes in the home (root would follow a
>   symlinked directory the account put there):
>   `(set -o pipefail; umask 077; sudo cat /etc/palace-daemon/env | cat > ~/.config/palace-daemon/env.new) && test -s ~/.config/palace-daemon/env.new && chmod 600 ~/.config/palace-daemon/env.new && mv ~/.config/palace-daemon/env.new ~/.config/palace-daemon/env || rm -f ~/.config/palace-daemon/env.new`.
>   It writes a temp file and replaces the home file only after a read that succeeded and was not empty, so a
>   failed `sudo cat` leaves the trimmed file as it was. (`umask` sets the mode of a new file only; the `chmod`
>   makes an existing temp file 0600 too.)
>   Then check names only: `grep -c '=' ~/.config/palace-daemon/env` prints the same number as
>   `sudo grep -c '=' /etc/palace-daemon/env`.
> - **Never rebuild a lost `/etc/palace-daemon/env` from the trimmed home copy.** The installer copies whatever the
>   home file holds when `/etc` is absent and reports success; it cannot tell a trimmed file from a full one. It
>   does say how many keys it copied (`made from … (N keys)`), but a count cannot prove a file full: 3 to 6 is what a
>   trimmed copy holds, and a full file of 6 keys or fewer shows the same. Whatever the count, restore the full file
>   from the vault or a backup with `sudoedit`, and only then run the installer.

**Rollback:** `sudo python3 -I scripts/systemd/install_daemon_unit.py --restore <backup dir>`. After the move's step 6,
read the warning above first.

- It checks every manifest row first. Each backup copy must exist and match its recorded sha256, and a drop-in
  already back must have the same bytes. If any row fails, it changes nothing and exits 4.
- Otherwise it puts every file back (it removes the unit if it was `absent`) and reloads once. If that reload
  fails, it exits 6 with the files already back.
- It is safe to rerun.
