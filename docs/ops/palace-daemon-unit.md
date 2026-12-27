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
scripts read it as the account, and none of them changed. Only the clients' keys need to be in it:
`PALACE_API_KEY`, `PALACE_DAEMON_URL` and `MEMPALACE_POSTGRES_DSN`.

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

    sudo python3 scripts/systemd/install_daemon_unit.py [--expect Environment]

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

- The move to `/etc/palace-daemon/env` shows as an effective change in `EnvironmentFiles` (exit 3 with the restore
  command). That is the expected result of this one install; `--expect` accepts only `Environment` (Sen's #349
  ruling), so it is not waved through. It takes effect at the next restart.
- Restart only if the change needs one (an `Environment=` or `ExecStart=` change does). Never between 01:00 and
  03:00, the nightly dump.
- Run `systemctl --user start palace-check-unit-drift.service`. The line should read `ok`.

**Rollback:** `sudo python3 scripts/systemd/install_daemon_unit.py --restore <backup dir>`.

- It checks every manifest row first. Each backup copy must exist and match its recorded sha256, and a drop-in
  already back must have the same bytes. If any row fails, it changes nothing and exits 4.
- Otherwise it puts every file back (it removes the unit if it was `absent`) and reloads once. If that reload
  fails, it exits 6 with the files already back.
- It is safe to rerun.
