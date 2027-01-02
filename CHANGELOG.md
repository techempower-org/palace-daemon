# Changelog

## Unreleased

### Fixed — *CHECK palace-refile-zero resumes a slice where its budget stopped it*

- The rotating slice is read in keyset pages until `PALACE_REFILE_BUDGET_S` (2400 s). Every run started again at
  the slice's lowest id, so a slice bigger than the budget stopped at the same place every week and its tail was
  never judged. A budget stop now keeps where it stopped (the table and the last judged id) for that slice in
  `palace-refile-zero.resume.json` in the line dir (0600, written in one step, no text, kept per
  `PALACE_REFILE_SLICES`), and the slice's next run starts after it. A run that reads the slice to its end clears
  it, so the run after starts at the top. A point that cannot be read, or names a table that is gone, starts at the
  top. The point moves only after the run's line is saved: a line that is not saved, a kill before the point is
  kept, or a read that fails partway leaves it where it was, so the next run judges those pages again and names
  their hits on a saved line. A point that cannot be kept, or cleared after a full read, is said on the line (a warn).
  The line says `the next run of this slice resumes there` or `read to its end, resumed where its last run stopped`;
  counts only, as before. Still a read-only session; the only file written is that one.
- `palace_secrets.refile_pages` and `refile_slice` take `start` and report `progress["resume"]`; `--refile --slice`
  is unchanged (it reads from the top).
- Tests: `tests/test_refile_slice_resume.py` (a fake clock that lets a set number of pages through, fakes only).

### Fixed — *`/search/fast` answers 503 with Retry-After when postgres cancels its statement at the cap*

- The BM25 query runs under a 5 s `statement_timeout`. Right after a restart the first search ran past it while
  startup work (the pending-mines drain, the room graph's first build) shared the database; postgres cancelled it and
  the route answered 500 (`GET /search/fast failed: QueryCanceled`), although nothing had failed and the next search
  answered 200. A cancelled statement (`QueryCanceled`, SQLSTATE 57014: the cap, or an operator's
  `pg_cancel_backend`) is now a 503 with `Retry-After: 5`, at startup or later; every other failure is still a 500,
  and the cap is unchanged. The daemon does not retry. Callers are unchanged: the mempalace CLI reports the error
  and exits 2 as before (no retry, no fallback; reading this 503 as "busy" there is a follow-up), and the
  auto-query hook fails open at its own 2 s deadline, so it never sees the 503. The `/search/hybrid` budget fallback
  still answers 504 when this query fails.
- Tests: `tests/test_search_fast_statement_cancel.py` (fakes: the 503 and its header, other driver errors and a
  connect failure still 500, the cap still set first, an in-process caller sees the 503) and
  `tests/test_search_fast_cancel_live.py` (a scratch postgres, `SEARCH_FAST_TEST_DSN`: a lock held by another session
  keeps the search past its cap; 503 after about 5 s, then 200 once the lock is gone).

### Added — *`/health` names the commit of the code the daemon runs*

- `/health` carries `code`: `{"palace_daemon": <sha>, "mempalace": <sha>}`, each the HEAD of the git checkout that
  tracks that code (`main.py`, and the imported `mempalace` package), read once at import next to `redact_sha`
  (`main._CODE_SHAS`). A deploy can be read back from the service; the trees on disk can move after the start.
- A part is `null` when it is in no checkout, when the checkout around it does not track it (a package installed into
  a venv that sits inside another checkout), when that checkout has no commit, or when git is missing, fails or a git
  call runs past its timeout. It never raises. The 2 s timeout is per git call, and each part makes up to two (is the
  file tracked, then HEAD), so a git that hangs can hold the start for up to about 8 s in all; the reads normally take
  some 20 ms. `GIT_*` variables are dropped, so the read is the file's own checkout. Commit shas only: no path, branch
  or environment value, since `/health` is open.
- Tests: `tests/test_health_code_shas.py` (real git repos in a temp dir; git missing, timing out or printing a non-sha;
  an untracked file inside another checkout; no git run during `/health`; no path in the payload).

### Fixed — *the refile judge counts a number as a code only with a cue word near it*

- The PIN rule replaces every digit run in a PIN word's window, so a re-file would "add" code spans that are dates,
  times, counts, flag values, revision, gate and form numbers and pieces of ids. The judge now reads each code span
  with the old text around it: a span of digits, or of a date-time's characters (digits, spaces and `T : . / -`), is a
  reason to re-file only when a cue word is near it, in the same sentence: with at most four words between the cue
  and the number ("the PIN for the gate is 4821"), or among the three words after it ("4821 is the pin"). The cues:
  pin, otp, code, passcode, passwd, password, pw, pass, account, acct, routing, card, cvv, ssn, member, policy,
  confirmation, token, secret, key, login, wifi, ssid; also plural or possessive, and as the last part of a compound,
  setting or camelCase name (`DB_PASSWORD=`, `doorPin`). A cue inside a longer word (`barcode`) is none. A raw
  escape such as `\n` between a cue and its number is one more word at most. A sentence end (". ", "! ", "? ", a blank
  line; not "no." or a cue's own period) closes the window. A one-digit value of a `CONSTANT_NAME=` whose last part is no cue is a flag, never a reason. With no cue, a
  row whose every new span is such a number is counted under `short or known shape` instead of being re-filed.
- The cue wins over the shape: a date written as a PIN is a reason. With no cue, a grouped number (two or more groups
  of three or four digits joined by a dash, a space, a slash or a dot: `4821-7734`, `1234/5678/9012`) and a run of
  13 to 19 digits that passes the Luhn check stay reasons, as does any key. A row that loses anything else is
  re-filed in full, as before. The short run in the index line and the timestamp id stay no reason.
- Tests: `tests/test_refile_dates_and_ids.py` (made-up text in each shape, the real redactor, an empty HOME).

### Fixed — *CHECK palace-pg-idle-backends warns on a transaction left idle past the age limit*

- The over-age count and the oldest age covered `state = 'idle'` only, so a backend idle in a transaction for days
  never warned, and `parse()` refused a row whose over-age count was above the idle count. Both now cover either idle
  state (`idle`, `idle in transaction%`), and the line says so: `…; idle or idle in transaction: oldest h h, n over
  24 h`.
- Pinned by tests, unchanged: a probe that exits non-zero or cannot start is a fail line and its output is never read;
  unset thresholds are 8 and 24; the body judges by the thresholds set, not the defaults; a bad threshold value is a
  fail line and nothing is queried.
- Tests: `tests/test_palace_checks.py` (`PgIdleBackends`).

### Fixed — *`canonical_migration.py` refuses an abbreviated option; `--app` no longer means `--apply`*

- The script's one parser kept argparse's default `allow_abbrev=True`, so `--a`, `--app` or `--appl` parsed as
  `--apply` and a dry run became a graph write; a prefix of `--i-have-a-backup`, `--drop-code-tokens` or
  `--remap-existing` widened a write the same way. It is now `allow_abbrev=False`: every option must be spelled in
  full, and a prefix exits 2 before the vocabulary is read.
- Tests: `tests/test_canonical_migration_args.py` (in-process; the read, mapper, plan and apply step patched).

### Fixed — *`--refile` refuses an abbreviated option; `--com` no longer means `--commit`* (Flow e1243f38)

- The `--refile` parser kept argparse's default `allow_abbrev=True`, so `--c`, `--com` or any prefix of `--commit` parsed as
  `--commit` and a mistyped dry run became a real redact write (Oracle pd#481 r1, Low, pre-existing). It is now
  `allow_abbrev=False`: every option must be spelled in full, and a prefix exits 2 before any DSN read or query.
- The other argparse parser under `scripts/checks/` (`mine_lag_build_indexes.py`) is unchanged: its write is the default
  and `--dry-run` the opt-in, so a prefix there can only reach the dry run or a bounded number.
- Tests: `tests/test_palace_secrets_refile.py` (`RefileCli`).

### Fixed — *`key_exposure.py` and `refile_zero.py` ran the whole check on `--help` or a typo*

- Both mains compared argv with `["--stopped"]` only, so `--help`, `-h` or any other argument ran the full check, the
  same fall-through `palace_secrets.py` had. A new `checklib.unit_argv()` lets through only the unit's two forms (no
  argument, and `--stopped` alone); `--help`/`-h` print usage on stdout and exit 0, and anything else names the first
  argument it does not know, prints usage on stderr and exits 2, before anything starts.
- The checks that never read argv still run on any argument; they are unchanged here.
- Tests: `tests/test_check_args_refused.py`, in-process, every entry point patched to fail if reached. The
  `tests/test_check_key_exposure.py` calls of `main()` now set the unit's argv instead of inheriting the test
  runner's.

### Fixed — *`palace_secrets.py --help` printed nothing and ran the full nightly check* (Flow 31d7d1dc)

- `main()` branched only on `--refile` and `--stopped`, so `--help`, `-h` or any typo ran the whole check (miner probe, shard
  scan, and the redact pass under `PALACE_SECRETS_REDACT=1`); it was run by hand with `--help` on 2026-12-27 07:44.
  `--help`/`-h` now print usage on stdout and exit 0. Any other argument the check does not know, `--stopped` followed by
  anything included, prints the argument and the usage on stderr and exits 2, before anything starts. `--refile …` still goes
  to its own parser, and the bare run and the unit's `--stopped` are unchanged.
- Tests: `tests/test_palace_secrets_args.py`, in-process, with the check's entry points patched to fail if reached.

### Fixed — *a mine over its time budget is dumped with its own signal, not with a tool that is not installed* (mempalace#548)

- The warning for a drain mine past `MEMPALACE_DRAIN_MINE_BUDGET_S` said to run `py-spy dump`, which is not in the
  daemon's venv. A current mempalace mine writes every thread's stack on SIGUSR1 and names the file in its phase
  record. The warning now gives that command and that file. It falls back to py-spy when the record does not show the
  dump is armed for this pid, because an unarmed mine is ended by the signal. It says to read `/mine/status` again
  right before the signal, since the mine may have ended meanwhile, and to signal that pid only.
- New [docs/ops/stuck-mine.md](docs/ops/stuck-mine.md): what to look at, how to take the stack, what to keep.
- Tests: `tests/test_drain_mine_heartbeat.py`.

### Fixed — *the rerank tests' bounded reload ends a stalled reload and leaves nothing running*

- `reload_bounded` in `tests/test_rerank_cache_dir.py` ran the reload in a thread and could only stop reads made after
  its limit: a read, an open or any other step that blocked kept the thread, and its patch of `rerank._check_inside`,
  alive past the test, where it broke the next test in the class (CodeRabbit 5054222630 and xreview r6 LOW 5 on #412).
  The reload now runs in a forked child that answers through a pipe and is killed if it has not answered by the
  limit; its patches live and die in the child, and the FIFO test needs no unblocking step. A child with no answer
  is killed at once, not after a 5 s grace join; the kill reaches its pid only, which is enough while the reload
  starts no process (review 8269148810 on #507).
- `tests/_rerank_support.py`: `rerank.cache_dir_path()` is the persistent cache root, not the directory FlashRank is
  given (each load gives it a fresh `.load-*` directory inside the root; xreview r6 LOW 6 on #412).
- Tests: a reload that stalls without reading fails at its limit, leaves `_check_inside` as it was, and leaves no
  thread or child behind; a stalled reload ends within its limit plus 2.5 s.

### Fixed — *`mempalace_mined`: `limit: 0` means all, and `page_size` / `after` page every source off the index* (mempalace#620)

- The CLI documents `mempalace mined --limit 0` as "show all"; the tool refused 0 ("limit must be positive"). It now
  means all, as omitting it does. A negative limit is still refused.
- `limit` never bounded the query: the whole `GROUP BY wing, source_file` ran under the tool's 10 s statement timeout
  and the per-wing cut came after, so on a large palace every call could time out. New `page_size` (1..5000) returns
  one keyset page of `(source_file, wing)` groups in source_file order, with `page: {size, returned, next_after}`;
  pass `next_after` as `after` for the next page (`None` on the last). That order is mempalace's source_file lookup
  index (`((metadata->>'source_file'), id)`), so a page reads only its own groups' drawers. `page_size` with `limit`
  is refused (a per-wing cut means nothing on a page), and so is `after` without `page_size`.
- Without `page_size` the query and the answer are as before.
- Order: unpaged, each wing's sources come by drawer count (most first). A page keeps `source_file` order, since
  drawer-count order needs every group, which is the aggregation paging avoids. A caller that wants drawer-count order
  across pages sorts after its last page. The tool description, the `page_size` description and the docstring say so.
- An empty final page (at an exact multiple of `page_size`) is the last: `returned: 0`, `next_after: None`.
- Tests: `tests/test_mined_paging.py`; `tests/test_mined_paging_live.py` (with `MINED_TEST_DSN`: every page together
  is the full listing, and a page's plan reads the index under its LIMIT with no sequential scan; run on a throwaway
  postgres 16). `tests/test_daemon_native_tools.py`'s refusal of 0 is now a refusal of -1.
- The mempalace CLI's `--limit 0` still says "only with --palace" until its side pages through `page_size`.

### Security — *`/search`, `/search/keyword` and `/search/age-fused` use only the sanitized query and say so* (Flow 823f0119)

- The three search doors #475 left: `POST /search/keyword` searched (and refetched, and reranked) the raw query;
  `POST /search/age-fused` gave it to the graph step's entity extractor and to the rerank; `GET /search` reranked on it.
  Their `mempalace_search` calls were already sanitized by the tool. Each door now runs `sanitize_query` once, through
  #475's `search_sanitize`, and nothing after it sees the raw query.
- A changed query is reported on the response as `query_sanitized: true` and `sanitizer`, as on `/search/hybrid`; on
  `/search/age-fused` that holds for the vector-only fallback too.
- A missing sanitizer refuses the search (503) before any search, extraction or tool call.
- The `mempalace_search` tool sanitizes the cleaned query again, and a second pass can change it. `/search/age-fused`
  now gives the extractor and the rerank the query the tool searched, and reports that one, on every answer (CodeRabbit
  on #505).
- `/search`'s health probe still compares the raw `q`, so a contaminated query the sanitizer cuts down to the probe takes
  the normal search path; that query now reaches `mempalace_search` cleaned (`tests/test_search_health_probe.py` says so).
- Tests: `tests/test_search_doors_sanitize.py`.

### Fixed — *the share sweep mines no session the palace holds under another path* (Flows 28b20196, 104ffdd8)

- `POST /mine` names its `outcome` in every answer. An oversized transcript the drain has finished, unchanged since,
  is answered `skipped` with `outcome: already_mined`; it used to be queued again each time, and dropped by the drain.
- `GET /status/source?any_path=true` adds `session_paths`: the drawer count of every source path with that file name.
  It steps through the distinct values of the `source_file` index at most once in ten minutes, and adds the paths the
  daemon mines in between. A failed lookup is a 503, and so is one asked while another runs: it never waits, so a
  plain `/status/source` is not held up. Without the flag nothing changes.
  The walk and the paths mined since it are read in one lock hold, so a prune between them cannot drop a path the walk
  lacks. `&exclude=<client path>` leaves that path out of `session_paths`, as sent and as `PALACE_DAEMON_PATH_MAP`
  stores it.
- `scripts/mine_share.py` skips a session that holds drawers under any other path (a differently encoded project dir,
  another host's share path), and records an `already_mined` copy as mined, so no other copy is. It names the copy in
  `exclude`, so the copy's own partial drawers never count as held elsewhere.
- Deploy: restart the daemon before the next sweep. A sweep that asks the older daemon about a copy with no record
  stops with exit 1, posts nothing and records nothing. A copy with its own record is refreshed as before: its check
  asks about its home path alone, which every daemon answers. Another path's count that fails after a cached walk
  is the lookup's 503 too, not a 500. The home path's own count failing is a 500, as on the plain route.

### Security — *`/search/fast` and `/search/hybrid` search the sanitized query and say so* (Flow 6a099671; Oracle M1 on mempalace#783)

- `GET /search/fast` put `q` in its SQL as given, and `POST /search/hybrid` reranked, and fell back to BM25, on the raw
  text (its tool call did sanitize). Both now run mempalace's `sanitize_query` first and use only the cleaned query.
- **`/search/hybrid` reports a changed query** as the `mempalace_search` tool does: `query_sanitized: true` and
  `sanitizer`. If the tool's own second pass changes the query again, `sanitizer.clean_query` names the one it searched,
  and the rerank uses that one.
- Whitespace trimmed at the ends is not reported, by mempalace's own rule.
- A query over 500 characters is sanitized on one of two threads of its own, so the event loop goes on meanwhile.
- **`/search/fast` still answers a bare list in every case** and reports a changed query in headers:
  `X-Palace-Query-Sanitized: 1`, and `X-Palace-Sanitizer` with the report's numbers as compact JSON. No header carries
  query text; counts that would take the headers over 1 KB are left out. An in-process caller that passes no `response`
  gets the hits without the report.
- **A missing sanitizer refuses the search** (503). The raw query is never searched in its place.
- `/search/keyword`, `/search/age-fused` and `/search` are covered by the entry above (Flow 823f0119).

### Added — *CHECK palace-pg-idle-backends: idle postgres client backends, nightly*

- `scripts/checks/pg_idle_backends.py` with `palace-check-pg-idle-backends.{service,timer}` (user units, 04:35): one
  read-only `pg_stat_activity` query in the database container gives client backends in total, idle, idle in
  transaction and active, the oldest idle age, and the count idle over `PG_IDLE_MAX_AGE_H` (24). It warns above
  `PG_IDLE_WARN_COUNT` (8) idle or on any backend idle over the age limit, and fails when the query cannot run.
- Why a check and not a cap: there is no pool to cap, and an idle backend's own memory measured 0-15 MiB (its resident
  size is the shared buffers, counted once per process). A connection left idle for a day is still worth seeing.
- Deploy: `scripts/systemd/install-checks.sh` installs the new timer with the others and runs it once.

### Fixed — *a queued save survives a drain that was cut off* (Flows 847f94a1, 0bae99f0)

- **The next drain takes back what an interrupted one left.** The drain of queued saves renames the pending file to
  `.processing`. After a crash or a cancel that file stayed there, and the next drain's rename replaced it, so saves
  their callers had been told were queued were lost. Now it is put back on the pending file first, older saves ahead; a
  line that is in both is filed once. If it cannot be put back, nothing is drained and both files stay.
- **`.processing` holds only what is still owed.** It is rewritten after each save that is filed or dropped, so a drain
  that is cut off does not file the whole batch again. A crash between a write and that rewrite files one save twice.
- **One drain at a time.** The rebuild flag is cleared before the drain, so two drains could overlap and share a batch.
- **A save appended during the rename is not lost.** The rename takes the appenders' lock; without it a `/silent-save`
  that had just opened the pending file wrote its line into `.processing` after the drain had read it.
- **A line that is not UTF-8 costs no other line.** The three files are handled as bytes and the drain quarantines that
  line alone. Before, one in the pending file stopped its whole batch, and one in `.requeue` could lose a requeue.
- Known limit, as before: the drain runs only after a rebuild, so a batch left behind by a crash waits for the next one.

### Fixed — *`bench-lock.sh status` reads the part of a hold the daemon reads* (Flow 00657d97)

- The daemon reads the first 65536 characters of a hold; status read the whole file, so a `wings:` line past that point
  showed as "writes held" while the daemon paused mining only. Status now reads the same characters, with `python3`
  (a cut in bytes would hide wings the daemon does hold in a file that is not plain ASCII). Without `python3` it says
  "wings not read" instead of showing the hold as mining-only. Status only reports; what the daemon refuses is unchanged.
- A hold that turns into a pipe between status's look and its read does not hang status, and an unreadable hold says why:
  "not a regular file", "permission denied" or "read error". "needs python3" is said only when there is none.
- A NUL byte in a hold shows as `�`, not a space: a space turned `wings<NUL>: money` into a wings line, which it is not for
  the daemon (CodeRabbit on #474).

### Hold visibility (Flow a930b6e9; the pd#464 Oracle round 2 lows)

Fail closed stays as Sen ruled (2026-12-26 10:51): while any hold file is unreadable, every wing write is refused with `wing_held` until the file is readable or removed. What changes is what an operator sees.

- `/health` carries `unreadable_holds`, a count of the holds the daemon cannot read. The authenticated `/mine/status` lists them by path (never their contents), the log line gives the path too, and `bench_lock_active`'s reason adds `unreadable=<path>,…`.
- `scripts/bench-lock.sh status` listing a broken-symlink `*.hold` as unreadable, and the refcount counting it as the daemon does, came with #464's merged head; this entry adds the two tests that pin it.
- A hold removed between the listing and the read is gone, not unreadable: only ENOENT on a name that no longer exists. A dangling symlink is still there and stays unreadable; every other error too.
- A `wings: *` line answers `all wings are held (<hold>): not written`, not "a hold is unreadable", and still refuses every write (`held_wings` keeps unreadable holds under their own key). A queued save it refuses stays queued, as before: the refusal says so with `keep_queued`, which an unreadable hold's refusal carries too.
- CodeRabbit on #499: a hold is read only when it is a regular file or a link to one. A pipe is unreadable and never makes the daemon wait. A hold removed during the scan is not named in the lock reason and does not pause mining. When the lock directory cannot be listed, `unreadable_holds` is `null` and the log says why, not `0` or `[]`.
- **Known limit (L7):** the held-wing drawer lookup for update and rate runs on its own executor (`_HOLD_EXECUTOR`) inside the write slot, and is given up after the tool timeout when one is set. It is outside the in-flight counter, and giving it up ends the wait but not the thread, so the slot can be freed while the thread runs. The reason is written at `_drawer_wing_of`.

### Fixed — *hook diary writes wait past the daemon's timeout, carry an idempotency key, and spool a real failure* (Flow 60c93fdc)

- 2026-12-27 21:43/21:48: two Stop-hook diary saves were logged FAILED during a statement-timeout burst. The hook
  waited 30 s on `/mcp`; the daemon gives a tool call 60 s (`PALACE_MCP_TOOL_TIMEOUT_SECONDS`). A real failure was
  only logged, never retried.
- `clients/hook.py`: both diary writes (the Stop checkpoint and the post-compact summary) go through
  `_save_diary_entry`. It waits `DIARY_WRITE_TIMEOUT_S` (75 s; the save runs in a detached child). It sends an
  `idempotency_key` (session, trigger, the hook's own timestamp); a mempalace that does not take the parameter
  (-32602) gets the write again without it. A transport error or timeout, a 5xx or `success: false` is spooled under
  `hook_state/diary_spool/` with its key. The save child's journal drain (and session start's spawned drain) replays
  it: a write that landed meanwhile is filed once, by the key, on a mempalace that takes it. After
  `DIARY_SPOOL_MAX_ATTEMPTS` (20) replays an entry is moved to `diary_spool/failed/`, never deleted and never replayed
  again by itself; moved back into `diary_spool/`, it is tried once more (the set-aside log line says so).
- The replay (review of pd#493): an entry waits `DIARY_SPOOL_MIN_AGE_S` (15 min) after its spool before a replay (a
  write that timed out may still land), and fresh entries do not use the per-drain cap. The replay has its own
  `DIARY_DRAIN_BUDGET_S` (120 s) after the journal drain's, so a journal backlog cannot starve it. Each send, the
  resend without the key included, starts only with `DIARY_SEND_MIN_S` (10 s) of it left and waits no longer than
  what is left; a send not made is no attempt. A spool that cannot be written is logged as not kept, and the save's
  failure line says whether the entry was spooled.
- Review round 3 (CodeRabbit on pd#493): a spool record is checked whole when read (`args` an object, `attempts` a
  count), so a malformed one is set aside and the entries after it still replay. The spool file is fsynced before
  its rename. With a deadline, one `/mcp` exchange is bounded as a whole (connect, headers and body) by a SIGALRM
  interval timer, so an answer that trickles in cannot hold the host drain lock past it.
- Review round 4 (CodeRabbit on pd#493): each send's exchange ends by its own wait, the drain's deadline only an
  upper bound, so an initial save (no deadline) and a replay (a 120 s deadline) both stop at the send's wait. The
  spool directory is fsynced after the rename; a failed directory sync is logged, and the entry it kept is still
  reported as spooled, its detail adding "dir sync failed, not crash-durable".
- Tests: `tests/test_hook_diary_spool.py` (stub daemon, no network; one loopback socket for the trickle). The diary fakes in
  `tests/test_hook_postcompact.py` and `tests/test_session_id_field.py` accept the `timeout=` keyword.

### Fixed — *a batch the mine drain cannot recover no longer stops it; carried counts survive by type (Flow 9f55e3a0)*

- Since #447 a drain whose recovery leaves `pending-mines.jsonl.processing` behind claims nothing (the claim would
  rename the live queue over it). A failure that clears (EMFILE) costs one pass; one that persists (EACCES, EIO, an
  outside change) stopped every mine, one warning every 20 s (Oracle delta4 L1 on #447, a mode-000 probe). After
  `_ORPHAN_PROCESSING_PASSES` (3) passes in a row that find it still there, the batch is renamed aside to
  `.processing.orphan-<ts>` (kept, never replayed or deleted: an operator reads it), the drain logs at ERROR and
  claims. This is the one case that gives up replay: the batch's queued mines run only when an operator re-queues
  them. The threshold counts passes, not time (about a minute of a persistent fault at the drain's cadence). A
  rename that fails claims nothing, as before. `/mine/status` gains `processing_wedge`: `stuck_passes`,
  `stuck_since`, `threshold`, `last_orphan`, `last_orphaned_at`.
- `.processing` kept an entry's original line when `json.loads(line) == entry`, which treats `true == 1` and
  `1.0 == 1`: a count the carry raised from `true` to 1 was written back as `true`, which reads as 0. The carried
  fields (`pieces`, `drain_deferrals`) are compared by type too (Oracle delta4 Info, CodeRabbit 5064671443).
- A `RecursionError` from the fallback `json.dumps(entry)` (a line nested near the limit parses in the dedup and fails
  a few frames deeper) escaped `_write_processing` after `_rebalance_claim` had removed `.merge`; the original line is
  now kept (CodeRabbit 5064671445).

### Fixed — *CHECK palace-secret-drawers finishes the window of a run that was cut* (Flow 74811eb2)

- A run stops at 12 min. The next one looked at a fresh 24 h only, so drawers the cut run had not reached could age out
  without ever being judged, and a later `ok` replaced the warning.
- A cut run now keeps its window and the last drawer up to which every one was judged, in
  `palace-secret-drawers.carried.json` in the line dir (0600; times, a wing and a drawer id, no text). The next run judges
  the rest of that window first, then its own. A backlog of several cut runs is worked off oldest first.
- The window is read by wing, `filed_at` and id, so one position covers every wing. Workers answer in any order: the
  position is the last drawer with no unanswered one before it, and a drawer judged after it is judged again.
- No drawer is counted twice in a run: a carried window ends where the run's own begins.
  The exception is a drawer whose time cannot be read, when two carried windows both reach it.
- A carried window that begins later than the run's own (the clock was set back) lies in the run's own whole. If that run
  is cut too, it keeps the later of the two ends.
- The line says `n drawers filed since … and n left by a cut run (filed since …)`, and a cut line says whether the rest is
  kept. Without a cut run it reads as before. A file that cannot be read is a **warn**, once; one that a finished
  run cannot update is a **warn** too.
- Only a run that stopped at its deadline leaves a window. One that failed, or that systemd killed, does not keep its own,
  and leaves the file as it was.
- Cost: a sort of the window. On a throwaway Postgres with 100,000 made-up drawers it added about 1 s to 4.6 s.
- Tests: `tests/test_secret_drawers_resume_cut_window.py`.

### Security — *system units load their env from root-owned /etc, never from the account's home* (raven 103 b; Flow 01969745)

- PID 1 reads a system unit's `EnvironmentFile=` as root before `User=` applies. `palace-daemon.service` named
  `/home/jp/.config/palace-daemon/env` and seven system checks (with refile-zero, which main added after this change was written) `@HOME@/.config/palace-checks/env`, files the account can
  swap for a symlink to anything root reads; with `Restart=always` the account only had to kill its own daemon. They
  now name `/etc/palace-daemon/env` and `/etc/palace-checks/env` (root:root 0600 in 0700 dirs).
- Both installers make the `/etc` file from the account's copy when it is absent (`scripts/systemd/root_env.py`:
  a regular file the account owns, O_NOFOLLOW, no value printed) and never overwrite an existing one. The account's
  `~/.config/palace-daemon/env` stays as its clients' copy (no reader changed); a key rotation updates both.
- `tests/test_unit_env_off_home.py` fails on any system unit that names an env file or credential under a home;
  the user units (outline/slack/calls/share mines, install-checks.sh's checks) stay allowed.
- Root never writes in the account's home: `install-system-checks.sh` deletes and reads its sandbox probe files
  through `as_user`, and the runbook's restore runs as the account (0600 also on an existing file). The test scans
  every command on an installer line, not only the first. `install_daemon_unit.py` says how many keys it copied.
- CodeRabbit on #471:
  - The move checks the root file's `PALACE_API_KEY` is not empty before the restart. An empty key turns the
    daemon's auth off. `root_env.py set` answers by exit code and prints no value; an `export` line counts as
    missing, as systemd ignores it. After the restart, a request without the key must answer 401.
  - The rollback restores the home file through a temp file, so a failed read leaves the file as it was.
  - The trim keeps the client's own overrides (`PALACE_MCP_MODE`, `PALACE_MCP_TIMEOUT`, `MEMPALACE_CONFIG`).
  - The installer loads `root_env.py` with bytecode writes off, so root writes no `__pycache__` in the checkout.
  - The test allows a credential path only under `/etc/` or the credential stores, so a home anywhere is caught.
  - The script scan reads a continued line whole, looks through wrappers, and sees a root `sh -c`, `eval`,
    `xargs` or `find -delete`.
  - `root_env.py` reads an env file with systemd's own rules, not line by line. A quoted value can run over lines,
    so a `PALACE_API_KEY=` line inside another key's quotes counts as missing. A file holding a NUL is refused. The
    test pins 44 cases recorded from systemd 255.
  - The runbook's intro names the client overrides the trim keeps. The trim checks each required name, not a count.
    Step 5 says a `000` means the daemon is not listening, and a key count is not taken as proof that a file is full.

### Added — *a `dry_run` preview on every other mutating route* (#329, Flow 1ab8da94)

- #418 gave `DELETE /memory/{id}`, `/repair` and `/mine` a `?dry_run=true` preview. The rest of the routes that change
  something now take it too, with #418's strict grammar: `POST /memory`, `PATCH /memory/{id}`, `POST /silent-save`,
  `/flush`, `/reload`, `/backup`, `/admin/refresh-rooms`, `/graph/structural-stats`, `/backfill-age` and
  `/backfill-age/indexes`. Each answers 200 with what the call would do: no tool dispatched, no file written or
  removed, no cache touched, no subprocess, no DDL. No preview returns drawer text, a server path or the DSN.
- `rooms.read_canonical_rooms()` is the uncached read `canonical_rooms()` now caches; the refresh-rooms preview uses
  it. `/backfill-age` builds its child's flags in one helper for the route and its preview.
- The seven POST routes without a preview (`/mcp`, `/cypher`, `/embed`, `/viz/session`, `/search/hybrid`,
  `/search/keyword`, `/search/age-fused`) refuse a `dry_run` parameter in any spelling with a 422 that runs nothing,
  after auth (nebula N1: `POST /mcp?dry_run=true` dispatched a real add-drawer write, the flag ignored).
- README: the route table names each preview, and a note names the seven routes that refuse the flag and why.
- Tests: `tests/test_dry_run_write_routes.py`, a preview and a control per route, the grammar on every one, and the
  refusal on the seven.

### Fixed — *CHECK palace-secret-drawers judges a repeated metadata string once per run* (Flow da26f153)

- Judging metadata as a write does (#478) took the check past its unit's 15 min: on a real 24 h window (192,742 drawers) it
  ran over 1800 s. Each call of the write path's functions costs about 0.2 ms however short the text, and a drawer holds
  some thirty strings, most of them the same as the last drawer's.
- `scan_window` now keeps the judgement of a string for the run, under its text and its whole place (its key, whether that
  is a top-level one, the keys above it), since the same value can be clean in one place and a hit in another. Every drawer
  that holds a hit is still counted. The last 65,536 used are kept in each worker, short and long together.
- A string over 512 characters with its key is judged once too, while it is clean: only a sha256 of both is kept. A split
  diary entry's whole text is copied onto each of its chunks (`aaak_source`), and on a real window judging it every time
  was 252 s of a 614 s scan. One with a hit is judged for each drawer.
- The redactions run in 4 worker processes (`WORKERS`), for the window scan and the split pass: one process judged 6 of 46
  wings of a 255,916-drawer window in the 12 min. The parent alone reads the database, keeps the deadline and counts. The
  workers are forked before the database connection and before any thread; if another Python thread is already
  running then, the run judges in one process and says so on stderr. A worker that dies or raises is a **fail**
  ("so not every drawer was judged"), and a page still out at the deadline counts as not judged. When one cannot start,
  those already started are stopped. The line is the one a single process writes. Cost: up to 4 cores at nice 10 while it runs, about 7 MB of memory a worker on made-up drawers.
- No rule is skipped: a write runs every rule on metadata, the PIN one too (`redact_metadatas` calls `redact()`), so the
  check does as well.
- A vault value that changes during a run is not looked for in the metadata strings already judged in that run.
- The warn line's step for an `ambiguous` chunk boundary is now "redact those drawers whole". It said to look at the
  chunk indices and sizes, which are in order there; that step stays for the other reasons.
- Measured on made-up drawers with 800-character texts: 11.7 → 1.4 ms each, so about 270 s for that window, not 2250.
- Tests: `tests/test_secret_drawers_window_time.py`; 50,000 drawers must be judged within 90 s (29 s measured).
  `tests/test_secret_drawers_workers.py`: the same answer as one process, a dead worker, the deadline inside a page.

### Fixed — *CHECK palace-secret-drawers judges metadata as a write does; it called clean drawers raw* (Flow 0346b107)

- The check ran the full `redact()` on each metadata string, with two exemptions of its own (a 64-hex `content_hash`, a
  space-free absolute `source_file`). A write goes through `mempalace.redact.redact_metadatas`, which also keeps a 64-hex
  `source_key`, a bundle's comma-joined digests, any digest under a `*_hash`/`*_sha256`-like key and a `source_path`. So a
  clean drawer with one of those was a **fail**: "raw secret-shaped run(s)" (`other_metadata.hex`). Each value is now judged
  by `redact_metadatas`, under its own key. A string inside a list has no key of its own, so it is judged by the full
  `redact()`, as a write judges it (`_redact_value` in mempalace.redact). `_EXEMPT_META` is gone. Keys are still judged
  by `redact()`.
- One place is stricter than a write: a write keeps any whole hex value under a `*_id` key, so a value it keeps under a key
  that names a credential (`webhook_id`, `api_key_id`, at any depth) is judged by the full `redact()` too. So is an id at
  any depth inside such a key (`{"webhooks": {"door": {"id": …}}}`) and a digest directly inside one; a deeper digest is
  not. The names are mempalace's own (`_CREDENTIAL_KEY`, techempower-org/mempalace#835), or a copy of them while the
  installed mempalace has none. A digest named for one (`secret_hash`, `token_sha256`) is left to the write's judgement.
- A token under `id`, `ids` or `drawer_id` stays clean on purpose: a write keeps it, since those hold generated ids.
- A provider key inside a `source_file` path is now reported; it was an accepted blind spot.
- Tests: `tests/test_secret_drawers_judges_metadata_like_writes.py` runs `body()` with the real redactor and an empty HOME.

### Fixed — *One changed drawer no longer leaves a whole night's hits raw* (Flow 5f5264de)

- The nightly palace-secrets redaction wrote all its hits in one transaction. A row that changed during the probe wait (up to
  20 minutes) failed all of them, and with two shards the same rows were read again two days later. When that transaction fails,
  each drawer is now tried in one of its own; none is started after 5 minutes. A split's chunks stay together, and so do a closet and the
  drawers it links to by a redacted `source_file`.
- The table and id of each hit not written are kept in `run/not-redacted.json` (0600, never any text). The next run reads those
  rows by id, whatever its shard. They are saved before the probe wait, so a run stopped there or in the write leaves its hits
  to the next one too, and the next run tries them before its own. A report-only run counts them and leaves the file
  alone.
- A list that cannot be read, wholly or in part, is a **fail** and is kept, never replaced by that night's; so is a hit
  whose id could not be saved. Redaction goes on either way. One run at a time writes the list (a lock), and it is on
  disk before it replaces the old one. Reading the carried rows, and the rows linked to a hit, has 60 s of its own
  when the scan used up its budget.
- The line is still a **fail** when a hit was not written. `--refile` is unchanged: a page is written whole or not at all.
- Tests: `tests/test_palace_secrets_nightly_retry.py`, an embedder that raises something other than `RuntimeError` included.
### Fixed — *`mempalace_graph_stats` is answered from a single-flight TTL cache* (Flow fd306ee7)

- CHECK pg-timeouts failed 2026-12-27 22:07 (60 kg-cypher and 2 diary-insert statement timeouts, 21:20-21:49). In that
  window `mempalace_graph_stats` ran 124 times, each a slow-path tool call: unlike `kg_stats` (#290) it had no fast path
  and no cache. An argument-free `mempalace_graph_stats` through `_call` (`/mcp`'s fall-through, `GET /stats`, `/graph`)
  is now computed once per `PALACE_GRAPH_STATS_TTL` seconds (default 120, `0` turns the cache off). Callers that arrive
  while it runs await the same computation; a failure is never cached (a JSON-RPC error, or a tool's own error result:
  `isError`, an `error` key in its payload, or `"success": false` there); each caller gets its own deep copy with its own id.
- Tests: `tests/test_graph_stats_cache.py`. `tests/test_save_lane.py` runs with the TTL at 0 (graph_stats is its parking
  read, one slot per call) and `tests/test_stats_intercept.py` clears the cache per test.

### Tests — *a real `/mine` preview, side by side with a real mine of the same directory* (Flow 370a9f55)

- `tests/test_mine_preview_output.py`: for projects, convos and session, one file filed by a real mine and one new, then
  a real preview and a real mine. Every line of the preview's stdout and stderr is a line the real mine printed (counts
  aside) or a documented addition naming a fixture file; a positive control proves the comparison flags an unknown line.
- `docs/MINE-PREVIEW-AUDIT.md` section 1 now reports the captured run instead of the source reading, with two
  corrections: a convos preview does **not** list a file already filed, and a session preview prints each file's drawer
  id (the path the audit had thought unreached) and `Wrote <n> session manifest drawers` though it writes nothing.

### Fixed — *`/search/age-fused` skips stop-word and hub entities before the graph lookup* (Flow fd306ee7)

- CHECK pg-timeouts failed 2026-12-27 22:07. In the 21:26-21:47 block 158 `/search/age-fused` calls ran (all from
  127.0.0.1; not the palace-auto-query hook, which never calls this route), some looking up stop words. The builtin
  extractor lowercases every capitalized word, and each query entity ran one unbounded
  `MATCH (d:Drawer)-[r:MENTIONS]->(e:Entity {name})`: an entity on a large share of the palace walked every one of its
  edges. A stop word (`AGE_FUSED_STOP_WORDS` in `search_routes.py`, matched in any case; it leaves out `may`, `will` and
  `us`, which are also names: May, Will, US) now never reaches the graph, and each lookup stops at
  `PALACE_AGE_FUSED_HUB_CAP` + 1 mention rows (MENTIONS edges, not drawers; default 1000). An entity that fills the cap
  is a hub and adds no graph hits. `trace.skipped_entities` names both kinds. `0` turns the cap off and the lookup is
  unbounded as before; stop words are still skipped and `trace.skipped_entities` is still returned.
- Tests: `tests/test_age_fused_hub_entities.py`.

### Fixed — *a `/mine` preview is refused on a mempalace that cannot keep its checkpoints aside* (Flow b2dc41c2)

- `POST /mine?dry_run=true` hands the miner a throwaway checkpoint store through `MEMPALACE_MINE_CHECKPOINT_DIR`, and only
  the fork's `mempalace.jsonl_checkpoint.checkpoint_dir()` reads it; no PyPI release has the module, and
  `requirements.txt` still allows them. A preview now answers **409** with the reason, before anything runs or any store
  is made, when that module does not import or has no `checkpoint_dir`; the import failure is logged. A plain mine is
  unchanged.
- Tests: `TestMineDryRun` in `tests/test_dry_run_routes.py` (module missing, module without the function, and two controls).

### Fixed — *an MCP `mempalace_mine` pauses on any hold, as every other mine does* (Flow dd1b5e86; Oracle r1 L8 on #464)

- `mempalace_mine` through `/mcp` was refused only when its own wing was held (#464). A mine into another wing still ran
  under a hold, a mining-only hold, a bench lock or `PALACE_DISABLE_AUTOMINE`, all of which pause POST /mine, the drain
  and the watcher. It now asks the same `_mine_pause_problem()`, before its slot and again inside it.
- The answer is `success: false, held: true, skipped: true` with the reason and an `error_code`: `mining_paused`, or
  `wing_held` as before when the mine's wing is held (or it names none while a wing is held). Nothing is queued: mine again
  once the hold is gone. A dry run pauses too, as it does on POST /mine.
- **Limit:** a mine that is already running when a hold appears finishes, as on the other paths.
- Tests: `tests/test_mcp_mine_honours_holds.py`; `tests/test_holds_bind_every_writer.py` no longer expects such a mine to run.

### Fixed — *the CHECK palace-secrets probe outranks the 5-pass escape, so a deep queue cannot outlast its wait* (Flow 31d7d1dc)

- `_drain_entry_priority` ranks the check's probe transcript -1, checked before the escape: wing `palace_probe` and a
  `dir` that is one `.jsonl` directly under the check's probe dir (`$PALACE_SECRETS_STATE_DIR/probe`, by default
  `~/.local/state/palace-secrets/probe`, as the check computes it; absolute and normalised). Any other `palace_probe`
  entry keeps its old rank 1. At 1 the probe sorted behind every
  entry deferred 5 passes (0): with 20 or more of those queued (the pass cap is 20) it was not in the pass at all, and a
  deep backlog could outlast `PROBE_WAIT_S`. It is now first in the pass behind 20/21/40/64 escaped entries, and first
  at a mine boundary behind a full escaped claim. The other classes keep their order (0 escape, 1 small mode, 2 hook
  convos, 3 re-mine tail).
- `/mine/status` `queued_by_priority` and `oldest_waiting_s` now carry a `"-1"` key for the probe; the check's lane text
  says `probe lane p-1`.
- Why the dir rule (Oracle on pd#482): any key holder can file wing `palace_probe`. When the wing alone ranked -1, 25
  such entries and 5 escaped ones with a batch of 20 took 0 of the 5 escaped; now all 5 are in the pass and the real
  probe is first. Near-miss wings (`palace`, `palace_probe2`, `PALACE_PROBE`) and the re-mine tail never rank -1.
- Residual, accepted: a key holder who posts dirs under the probe dir still ranks -1 (such a mine reads a file there or
  fails at once). A `palace_probe` drawer whose source file is under the probe dir is deleted by the check's cleanup on
  its next run.
- Tests: `tests/test_mine_queue.py` (`TestProbeWingDrainsFirst`, `TestQueueByPriority`),
  `tests/test_palace_checks.py` (lane text).

### Fixed — *the companion's search health probe gets a bounded path (Flow a9c8ec64)*

- `GET /search?q=_health_probe&limit=1` (the companion's probe, every 1–5 min) took the whole search path: `_read_sem`,
  the tool executor, the embedder, pgvector, BM25 and the graph, then the reranker. Under load it passed the
  companion's 10 s budget, and the companion served 503 for 70 s. That exact request (no filters, `kind=content`,
  postgres backend) is now one indexed keyword lookup on `doc_tsv` under `statement_timeout = '3s'`, on two
  threads of its own (`_SEARCH_PROBE_EXECUTOR`), never queued behind `_read_sem` and never embedded. The API key is checked first.
- It still fails honestly: a database that cannot connect, a missing table, a statement cancelled at its cap, or no
  answer within `PALACE_HEALTH_PROBE_TIMEOUT_S` (default 5) is a 503, never a 200. It does not prove that the embedder
  or the graph answer. Any near-miss (case, spaces, another limit, a filter) takes the normal search path unchanged.
- The worker ends at the request's deadline (CodeRabbit on pd#480): the lookup runs on an async psycopg2 connection the
  thread polls to `PALACE_HEALTH_PROBE_TIMEOUT_S` and then closes, so a backend that stops answering cannot hold both
  threads and make later probes time out without reaching the database. Not bounded: resolving a host name in the DSN.
- `PALACE_HEALTH_PROBE_TIMEOUT_S` that is 0, negative, nan, inf or not a number falls back to 5.
- A driver failure after connect (a statement cancelled at its cap, a lost connection, a missing table) is recorded in
  `/health` `db_errors`, once; before, only a connect failure was.
- The pool has its own name: the first cut reused `_PROBE_EXECUTOR`, which replaced the memcg probe's one-thread pool.
- The lookup (`_health_probe_lookup`) runs against the request's own deadline, fixed before submit: one a worker takes after
  its request was answered 503 returns at once instead of running a cap of its own (pd#480 Oracle r1). A test pins it
  to a `palace-search-probe` thread.

### Fixed — *CHECK palace-secret-drawers keeps a best-effort 12 min run deadline, so it writes its line inside the unit's 15 min* (Flow da26f153)

- The unit runs under `TimeoutStartSec=15min`, and a check systemd kills writes no line at all. Over a 24 h window of
  192,742 drawers (2026-12-27, nice 15) the deployed check took 1727 s and the #478 version went past 1800 s twice.
  `RUN_DEADLINE_S` (12 min), measured on the monotonic clock from the process's start, is now checked between rows: on
  every row the window count and the window scan fetch, before the window cut drops any. The split pass's
  `SPLIT_DEADLINE_S` is cut to it, so split time comes out of the run's budget. The deadline is best-effort: it cannot
  interrupt a fetch already in flight or one redaction; the 3 min left of the unit's 15 cover one 150 s statement timeout.
- At the first check between rows after the deadline, the run stops reading and still writes one line; a fetch or a
  redaction already in flight can delay that check (the 3 min slack to the 15 min unit covers one statement timeout). The
  line says how far the run got: drawers judged of the drawers in the window, and wings finished (a cheap count of the
  window by wing runs first, without the text). It is a warn at least, never ok; a raw hit found before the deadline still
  fails. When the count is cut, the scan is not started; when the window was cut, the split query is not sent and the
  line says the split drawers were not joined. A run that finishes in time prints the same line as before.
- #478 (metadata judged as a write does) was reverted with this change, its deploy held; it is back with the cheaper
  metadata judging above.
- Tests: `tests/test_secret_drawers_run_deadline.py` uses a fake clock that a fake redactor advances, and a stub psycopg.

### Fixed — *`--refile` judges metadata as a write does; it would have overwritten every `source_key`* (Flow 0346b107)

- The first live run of CHECK palace-refile-zero (2026-12-27 02:23) read red on every drawer written since 12-25: the refile
  ran the full `redact()` on each metadata string, while a write goes through `mempalace.redact.redact_metadatas`, which
  keeps a 64-hex `source_key` and skips the broad shapes on identity fields. `--refile --commit` would have replaced those
  keys with a placeholder. `judge_refile` now judges metadata values with `redact_metadatas` itself. Metadata keys are
  still judged (a write leaves them alone).
- `REFILE_EXEMPT_META`, `_full_value` and `full_redact_value` are gone: the write path's rules cover both exemptions. One
  change in effect: a space-free absolute `source_file` that holds a provider key is no longer passed over; the row is
  refused as `link`, as one with a space already was.
- Tests: `tests/test_refile_judges_metadata_like_writes.py` runs the real redactor with an empty HOME.

### Added — *`--refile --slice K/N`, `--skip-kind code` and `--full-wing W`* (Flow 0346b107)

- `palace_secrets.py --refile --slice K/N [--commit]` walks one slice of every drawer in keyset pages and writes page by page
  (`refile_pages`, which `refile_slice` now collects for the check). `--refile --since` holds its whole scope in memory, so a
  big wing or the whole palace was unbounded. K counts from 1, as the CHECK line prints it. Not with `--since`, `--until`,
  `--wing` or `--room`.
- `--skip-kind code` leaves alone a drawer that gains only `code` (the PIN pass); one that gains any other kind is written with
  the full redaction. `--full-wing W` exempts a wing, its rows counted on their own line. A split is kept or skipped whole:
  chunk by chunk, a PIN across a cut could lose one half and keep the other. Both work with `--since` too.
- The counts of a `--commit` run are now printed after the writes, and a run that fails part way prints them as `STOPPED early`.
- A second backup in the same second gets its own file (`-2`); it used to fail its batch.
- `redact_rows` writes a page in one transaction across tables, with every backup on disk before the first update. It committed
  table by table, so a failure could leave a split half written, and a rerun with `--skip-kind code` could skip the rest. A page
  that fails is now counted whole as failed, also when the embedder raises.
- A split the old writer may have left half written (one table's chunks done, the other's raw) shows as `part-redacted` and is
  never skipped as only code.
- A split is taken once per run by drawer: a chunk that changed after its split's page failed is no longer written alone.
- `of which code-only` is counted without `--skip-kind` too. Tests: `tests/test_refile_page_is_one_transaction.py`.

### Fixed — *CHECK palace-refile-zero suggests a bounded refile* (Flow 0346b107)

- Its next step was `--refile --since 2000-01-01`, which reads the whole palace into memory. A warn now names today's own slice
  (`--refile --slice K/N`: just what the check counted), a window hit the window's first day (`--since <date>`, with the
  `--wing` filters as before), and both when both are needed.
- Undated drawers no longer ask for a manual look: `--slice` reaches them.
- A drawer that gains only `code` no longer fails or warns: it is counted apart, as information, except in money, squire and
  ha. The check uses the refile's own rule, and its commands carry the new `--as-check`: `--skip-kind code` with that same
  wing list, which the check and the refile now read from one place (`FULL_WINGS`).
- The tests run the suggested commands over the same fake rows and compare what they would write with what was counted.

### Fixed — *CodeRabbit's round on #464: an unreadable hold no longer eats a queued save* (Flow a930b6e9)

- **The drain keeps what an unreadable hold refused.** `WingHeld.payload()` carries `unreadable: true` for the
  fail-closed refusal (an unreadable hold refuses every wing). `_drain_pending_writes` appends such an entry back to
  the pending file (not the quarantine, which is never replayed), so the next drain files it once the hold is
  readable; a named-wing hold still drops its entry, as before (the transcript is the source to re-mine). The drain
  runs only after a rebuild, so a requeued entry waits for the next one (no other retry trigger yet).
- **/silent-save checks the hold again before the durable enqueue**, inside the write slot: a hold written while the
  save waited no longer leaves a queue copy.
- **A requeue that fails part-way keeps what is owed (round 2, and the delta read's F1 and F2).** The append goes line
  by line, each synced; the lines it confirmed stay in the pending file once, and the rest go to
  `palace-daemon-pending.jsonl.requeue` (behind what an earlier failure left there), which the next drain puts back,
  all or none, before it renames the pending file. A line whose write or fsync fails is cut off again, so no half line
  is left for the next save to be glued onto, and none is in both files; if the cut fails too, the recovery skips a
  line the pending file already holds, and a drain that could file a save twice waits for the next one. An append
  after somebody's half line starts a new line. `/silent-save`'s own append goes through the same helper, now synced
  and under one lock with the cut. Only a rest that reached neither file is quarantined, never the confirmed prefix.
- **`.requeue` goes only after the pending file's copies are on disk, and the drain waits while it cannot be read**
  (review 6518714309). A line the pending file already holds may come from an append whose sync failed, so the recovery
  writes those bytes again in place and syncs them before it removes `.requeue`. A `.requeue` that cannot be read now
  stops the drain (the saves stay in the pending file until it can be read).
- **The lookup of a drawer's wing is bounded.** It runs inside the write slot, so it is given up after
  `PALACE_MCP_TOOL_TIMEOUT_SECONDS` (0 = no limit) and the write is refused as before when the wing cannot be read. It
  has its own threads (`palace-hold`, one per write slot): stalled lookups never use up the shared ones.
- **A named hold outranks an unreadable one for a queued save.** `refuse_if_held` returns the named refusal when a
  readable hold names the target wing, even while another hold file is unreadable (every other write is still
  refused, as `unreadable`): the drain drops the money save as before instead of putting its text back on disk.
- **A drawer's wing is read inside the write slot.** The check before the slot no longer resolves a drawer id
  through the live collection (a rebuild owns it until the slot is granted); the check inside the slot does, and
  still refuses a drawer in a held wing.
- **`bench-lock.sh status`** counts a broken symlink as a hold entry (the daemon cannot read it and refuses every wing
  write) in both hold loops, and labels its hold lines a local file check as the shell user (the daemon reads as its
  service user, the first 65536 characters).

### Security — *the exception-class name table closes once the daemon has started* (pd#428 WARN; Flow 0a796ee3)

`class_only_errors` tables the exception classes of the modules it trusts, so an exception's class name shown in a 500 body or log line comes from the table, never from the class. A module made at run time whose `__file__` named a real trusted file passed the file test, and could plant a class name before its first scan.

- A module's name and `__file__` are claims a run-time module can make true: it can be named `ftplib`, point at the real `ftplib.py`, and be put in `sys.modules` before ftplib is first imported. A first fix that asked the import system (`sys.meta_path`) to resolve the name to the same file did not stop that (xreview r1 on #454), and called arbitrary finders under the table's lock, so it was dropped.
- Admission is now a phase. `close_admission()` runs from the lifespan once startup is done: it scans what is loaded one last time and shuts the table. A module that appears later is never tabled, and its classes answer their nearest tabled base (`Exception` for a late stdlib error). `close_admission()` imports the drivers itself (xreview r2 on #454: nothing in startup is promised to have), scans and closes in one critical section; the daemon's own exception-defining modules are all imported at the top of `main`. A test in a fresh interpreter pins the driver classes' names after a close that nothing else prepared.
- Not closed: code that runs in the daemon's process before the close (at import, or in startup) is past this table's threat model. Cost: a lazily imported module's own exceptions show their base's name, and so do those of a module that is still importing at the close (the final scan skips it and does not retry). A scan already under way when the close runs holds the table's lock, which the close waits for (xreview r3 on #454).

### Fixed — *palace-secret-drawers: the /health read holds its deadline, and a skew that lasts fails (pd#458 r3 lows)*

- `_read_bounded` read with `stream.read(4096)`, which blocks until 4096 bytes or EOF, and urlopen's timeout is per
  recv: a server sending 1 byte every 2 s (Content-Length 30) held the check 58 s past its 10 s deadline, on the 200 and
  the 503 path. It now reads with `read1` (one recv per call) and checks the deadline between calls (Flow d1090708).
  Tested with a real local socket server that drips, not a faked clock.
- Under a known skew (the daemon's redactor sha is not the disk's) every hit reads "older", so a real skipped redaction
  stayed a warn with nothing paging. The warn now says how long the skew has lasted, and the line fails after
  `SKEW_FAIL_AFTER` (6 h) of the same pair of shas, hits or not. The age comes from a small state file
  (`palace-secret-drawers.skew`: the two shas and a time, in the check's own line dir, so it survives a restart of the
  check); a state that cannot be written reads "age unknown" and stays a warn. The dead `if skew:` branch of the failing
  line, and its stale comment, are gone: the scanners put no hit in `raw` under skew.
- Round 2 (Oracle r1 HOLD on #466): the deadline now bounds the WHOLE /health exchange. `urlopen` (connect, status line,
  headers) and the chunked framing were bounded only per recv, so a drip in any of them held the check 6 s past a 1.5 s
  deadline, and a server dripping forever until systemd killed the unit. The exchange runs on a daemon thread joined with
  the time left (an abandoned thread lives as long as a drip does, which is harmless: one call per run, and exit ends it; it writes no line; a real bug in the read (not OSError/ValueError/HTTPException) is raised on the main thread, not read as unknown); real-socket tests
  drip the status line, a header, the chunk-size line and a trailer. An unknown sha (a flaky /health) no longer deletes
  the skew state, so the clock is not restarted; the state write uses its own temp name; the fail line says
  "skew for over 6 h"; docs say it fails at the first run after 6 h (about a day with the 04:35 timer). Not fixed, by
  choice: L3 (an unwritable state dir reads "age unknown" and warns forever): it is visible in the line and the dir is
  the check's own, so a streak counter would need the very state that cannot be written.
- Tests: `tests/test_secret_drawers_health_deadline.py`.

### Fixed — *refile-zero round 2 (pd#463 Oracle r1)*

- A zero now means something: each run builds a fake secret and fails ("blind") unless the redactor takes it out (M1;
  changing only the label beside it, or only its case, does not count); a window that reads 0 rows warns "blind (window read 0 rows)".
  `body()` is tested with a mocked connection (unreachable DB, no DSN, class name only, the read-only setting sent
  before any measurement) (M2); that a live PostgreSQL session enforces the setting is not verified.
- Slice hits with no parsable `filed_at` are counted apart ("no filed_at: needs a manual look"): `--since` can never reach them (L1).
  ExecStopPost `--stopped` writes a fail line after a kill; the reads stay budgeted by `statement_timeout` and
  `PALACE_REFILE_BUDGET_S` (L2). When `palace-secret-drawers.skew` exists the next step says restart the daemon first (L4).
  The suggested `--wing` flag is dropped for a wing name that is not plain (L5), and the installer names this check.
- Round 2 (Oracle r2): the suggested `--wing` flag is offered only for a wing whose printed label is its name, so a
  secret-shaped wing name is never printed raw (N1); a redactor that cannot load (a locked vault) reports its class and
  vault hint, not "stopped matching" (N2); `main()` is tested with and without `--stopped` (N4); undated drawers say they
  need a manual look, since `--refile` has no flag that reaches them (N5); import order fixed (N6). The skew step
  ("restart palace-daemon first") takes effect with #466, which writes the state file it reads (N3).
- Not changed, by choice: L3 (a refused split counted again on each page where one of its chunks appears): a count on a
  line that already says "not a failure", and not worth the weight of de-duplicating it now.
- Round 3 (CodeRabbit on 245f2d92): the suggested command names every affected wing or none (a filter that left a wing
  out left its hits behind after `--commit`); it is kept within `line()`'s 200-character next field by dropping the
  filters, never cut mid-argument; all-undated hits say to inspect them manually, not to refile them by an id `--refile`
  has no selector for; and the receipt is written only after the line was saved (`checklib.saved()` says whether the
  last `emit()` saved it), so ExecStopPost replaces yesterday's line when today's could not be saved.
- CodeRabbit on f4fdbd6d: the suggested command binds each wing to its flag (`--wing=<name>`), so a wing that starts
  with a hyphen is not read as an option; the `body()` tests use a fake redactor, never the host's (a locked vault).

### Added — *CHECK palace-refile-zero: a nightly refile dry run that must read zero*

- `scripts/checks/refile_zero.py` (system unit + timer, daily 05:10): `palace_secrets.py --refile` as a dry run, judged by the same
  functions (`refile_scope`, the new `refile_slice`, `judge_refile`, `full_redactor`), in a read-only session. Every drawer filed in the
  trailing 26 h must read zero (**fail** otherwise); a rotating slice (md5(id) first byte mod 7 = the UTC day mod 7, the whole palace
  weekly, read in pages until a 2400 s budget) that does not is a **warn** with the `--refile` command to run, as is a slice
  not read to its end. Counts per wing and per kind only; refused splits are counted apart and are not a failure. Settings:
  `PALACE_REFILE_WINDOW_H`, `_SLICES`, `_BUDGET_S`. Why: 2026-12-26, a lane refiled 418 of 138,447 drawers that an older redactor had
  written, and nothing noticed when the rules grew (Flow 0346b107).
- `palace_secrets.py`: `refile_add_split_chunks` (taken out of `refile_scope`, unchanged), `slice_of`, `refile_slice`.
- Tests: `tests/test_refile_zero.py`; `tests/test_check_system_units.py` counts the new unit.

### Security — *a wing hold binds every writer* (Sen 2026-12-26 09:04, row b67aa239; follow-up to #459)

#459 kept the diary path out of a held wing; every other writer still filed into it. Sen's ruling: "a wing hold binds EVERY writer: POST /memory, add_drawer, the diary path and any upsert refuse a held wing with one named error, via bench_lock in ONE shared helper, not per endpoint; … the lead-run refile is the one flagged exception."

- **One helper**: `bench_lock.refuse_if_held(targets)` decides, given one list of spellings per wing a write files into or upserts in, and answers a `WingHeld` (one fixed message, `wing <w> is held (<holds>): not written`, naming the hold and never any text) or nothing. `bench_lock.wing_spellings` is now the one copy of #459's sanitize-then-slug rule (main.py kept it before).
- **One gate in main.py**, `_write_hold(tool, arguments)`, names the wings each write tool touches and is called in `_call` (the MCP door, POST and PATCH /memory, every internal caller) and in `/silent-save` and `_do_silent_save_write` (which the rebuild drain replays through). Gated tools:
  - `mempalace_add_drawer` and `mempalace_diary_write` (the wing given; a diary with none is filed in `wing_<agent>`);
  - `mempalace_update_drawer` (a move into a held wing, and any update of a drawer already in one) and `mempalace_rate_memory` (a metadata upsert). The drawer's wing is read through the update tool's own resolver, only while a hold names a wing; a drawer whose wing cannot be read is refused while any wing is held;
  - `mempalace_checkpoint` (every item's wing and its diary's, `wing_cursor-ide` by default);
  - `mempalace_rename_wing` (both sides);
  - `mempalace_mine` through MCP, which no mining pause reaches (the daemon's POST /mine, its drain and the watcher already pause for any hold). With no wing it takes its wings from the mining config, so it is refused while any wing is held.
- **One named error everywhere**: `held: true`, `error_code: "wing_held"` and the message. Each path keeps its status convention: the diary paths answer 200 (`/silent-save` with `held: true` and the error in `warnings`), an MCP tool a `success: false` result, and **POST and PATCH /memory 409** (the daemon's status for a request refused because of the bench lock or a conflicting state; 400 there means a malformed request).
- **Not gated, and why**: the delete tools and `mempalace_sync` remove drawers and file no text; the KG tools name no wing; the coordination tools (event, task, patch, artifact) write the logstream; `mempalace_rooms_remove` refuses while any drawer uses the room, so it changes no drawer.
- **The flagged exception**: `scripts/checks/palace_secrets.py --refile` writes through its own database connection (`redact_rows`) to take secrets out of drawers already filed, which are in the held wing; it never goes through the daemon or the helper, and a test holds it to that.
- A hold with no wings line still pauses mining only and blocks no writer; with no wing held, the gate reads nothing beyond the hold files.
- `scripts/bench-lock.sh status` shows a hold's wings as `writes held: …` (was `diary held: …`).
- A diary with no wing is checked under the wing the tool files it in, prefix included: agent `Wing Ops` is filed in `wing_wing_ops` (normalized `wing_ops`), and the gate checked `ops` (since #459).
- An unreadable hold is warned about again after a good read: the once-per-name set (#461) never cleared, so a hold that went unreadable a second time was silent (Oracle on #461). A hold that is gone leaves the set too (Oracle r1 L3 on #464).
- **Fail closed: while any hold file is unreadable, every wing write is refused with `wing_held` until the file is readable or removed (Sen 2026-12-26 10:51).** Its wings cannot be known, and it already pauses mining (the refcount counts it by name), so writes match mining. The error says a hold is unreadable and names it. A lock directory that cannot be read at all still lets writes through, as it lets mining through. `bench-lock.sh status` marks such a hold `unreadable: every wing write refused`; reading it there killed `status` before (sed exit 4 under `set -e`).
- **The wing checked is the wing as finally stored** (Oracle r1 M1 on #464): `/silent-save` and the drain replay gate the wing handed to `tool_diary_write`, after its last normalization. `SilentSaveBody` slugs the wing once and the write again, and `rooms.normalize_wing_slug` strips one `wing_` per pass, so `Wing Wing Money` passed a gate on `wing_wing_money` and was filed in `wing_money`.
- **More writers gated** (Oracle r1 on #464): `mempalace_create_tunnel` (it stores a free-text label on both endpoints: both wings are checked), and the daemon-native `mempalace_rooms_rename`, reached through `/mcp` outside `_call` (it cascades to every drawer in the room, in any wing, so it is refused while any wing is held).
- **Checked again inside the slot**: `_call` (the MCP door and POST/PATCH `/memory`) asks the gate a second time once it holds its concurrency slot, so a hold written while a call waited still refuses it, as `/silent-save` already did. A `/silent-save` refused that way inside its slot answers the same held response, not a 500 (CodeRabbit on #464).
- The refusal payload carries `warnings: []` and `errors: [<message>]`, as every write response does (CodeRabbit on #464).
- **Limit:** a hold refuses the writes that reach the gate after it is written. A write already past its in-slot check when the hold appears still completes (at most one tool call per slot, bounded by the tool timeout). Wait for in-flight writes before relying on a fresh hold.

### Security — *a hold that names wings keeps the diary path out of them* (ruling (a) on Flow da26f153)

On 2026-12-26 the money hold (`morpheus-palace-money-pin-hold.hold`) paused mining while the Stop hook's diary checkpoints kept writing into the held wing: 9355 of the 11573 runs the secret check counted were diary drawers, filed through `mempalace_diary_write`, which no hold reached.

- **A hold names its wings** with one line, `wings: money, sdp_spending` (`=` too, any case, comma or space separated). `bench_lock.held_wings()` reads every `.hold` in the lock directory; a hold with no wings line still pauses mining only, as before, and a `.marker` never names wings.
- **Both diary paths refuse a held wing before anything is written**: POST `/silent-save` answers 200 with `held: true`, `queued: false` and the reason in `warnings` and `systemMessage`; the MCP save tool (`mempalace_diary_write`, through `/mcp` or any internal `_call`) answers `success: false, held: true` before the save semaphore and the tool executor. The wing is the one the write names, else `wing_<agent>` (tool_diary_write's default); both sides are normalized (`wing_money`, `Money` and `money` meet).
- **Nothing is queued**: a queue would be one more copy of text the hold keeps out; the transcript stays the source to re-mine once the hold is lifted. A failure to read the holds lets the write through and is logged, as an unreadable lock lets mining through.
- `scripts/bench-lock.sh status` shows a hold's wings as `diary held: …`.
- The write itself checks too: `_do_silent_save_write` refuses a held wing, so the rebuild drain's replay of a save queued before the hold was written is dropped (logged, not quarantined: a quarantine would be one more copy of the text). Oracle r1 (2).
- The gate sees every spelling the write can be filed under: the name with control characters stripped as `sanitize_write_name` strips them before the store's shape check, and the raw name's slug. Before, "mo\x01ney" sent through MCP was filed in money while the gate saw mo_ney. Oracle r1 (1).
- An unreadable hold is logged by name (`bench_lock` logger) instead of skipped silently.
- Only the diary path: other writers (`/memory`, add_drawer) are not gated by wing.
- The gate sanitizes the unstripped name, as the tool does (cut at 256 characters, then strip), so a padded name (spaces, the wing, more spaces) cannot pass the gate and still be filed in the held wing; an unreadable hold is warned about once per name, not once per write. Oracle r2 on #459.

### Fixed — *CHECK palace-mine-lag: a cancel is the driver's class, the budget bounds each lookup, the line says what cancelled* (pd#446 follow-ups; Flow 386683a3, f352d13a, f4619207, d088772d)

- A cancelled lookup is recognised by `isinstance(exc, psycopg.errors.QueryCanceled)`, not by a class named `QueryCanceled`: a look-alike from anywhere else is a database failure. A cancel that is not the statement timeout (SQLSTATE 57014 also covers a user cancel) is not said to be "at 5 s": the line reads "N of M lookups cancelled (T at the 5 s statement timeout, not retried)".
- Each lookup runs under `statement_timeout = min(5 s, run budget left)`, so the last lookup cannot run its own 5 s past the 60 s budget, and none is started on a budget the SET used up. The budget stays soft (the SET round trip and result processing are outside the server's timeout), the line counts cancels by kind: at the 5 s timeout, cut by the run budget (to as little as X s), and other than the statement timeout (xreview r1/r2 on #452).
- Tests: a minority of unrun lookups with a fast median (the head counts every transcript, the budget suffix is on the line), `assess({}, ..., not_judged=N)`, and a real-driver test in `test_check_mine_lag_live.py` (`MINE_LAG_TEST_DSN`): a `pg_sleep` past a 100 ms timeout is cancelled and the next lookup on the same autocommit connection succeeds.

### Fixed — *CHECK palace-secret-drawers judges by the rules palace-daemon loaded* (row fee2d43c)

On 2026-12-26 the check failed with 11573 raw runs: it judges with the redactor on disk and took "since the rules loaded" from the daemon's start, but the daemon had run a pre-#812 redactor since 12-24 10:13 while the disk held #812 from 12-25 20:44, so every drawer the daemon filed under its older rules read as a writer that skipped redaction.

- **`/health` names `redact_sha`**: the sha256 of the `mempalace.redact` source the daemon imported, read once at import (`main._REDACT_SHA`; null when it cannot be read).
- **The check compares it** with the sha256 of the redact source it imported itself (`rules_since_for`). The same: since the daemon started, as before. Different: the daemon has not loaded the disk's rules, so every hit counts as older and the line warns `palace-daemon runs an older redactor than the disk …`, with the restart-and-refile step. Unknown (an older daemon, `/health` not answering): the daemon's start, as before.
- **Under a known skew every hit is older**, timed or untimed, in a row or across a chunk split, a drawer filed while the check scans included; a known skew stands when the daemon's start cannot be read; a failing line, should one arise, still leads with the skew and the restart step (CodeRabbit on #458).
- **`/health` is read bounded**: at most 64 KiB within one 10 s deadline; a 503 body (a degraded daemon) is read for its sha, any other HTTP error, a truncated, oversized or slow answer is unknown (Oracle r1/r2 on #458).
- Only `redact.py` is hashed: a change in another module the redactor imports is not seen. Config patterns and vault needles reload at run time and are not code.

### Security — *`palace_secrets.py --refile` re-files drawers with the full redact(), PIN pass included* (Flow da26f153)

On 2026-12-26 CHECK palace-secret-drawers failed: 11573 raw runs of kind `code` in 9474 diary drawers. The daemon had run a pre-#812 redactor since 12-24 10:13, while the disk has held mempalace #812 (the PIN pass) since 12-25 20:44. The hook's diary path files through the daemon, and the money mining hold does not cover it. palace-secrets' own redaction applies only the strong passes, so nothing could re-file those drawers under the PIN pass.

- **`scripts/checks/palace_secrets.py --refile --since ISO [--until ISO] [--wing W]… [--room R]… [--commit]`** reads the drawers of every table filed in the window. It judges each one with `mempalace.redact.redact()`, which runs every pass, the PIN pass included.
  - The judgement covers the document and every metadata string at any depth, dict keys included.
  - A `content_hash` of 64 hex characters and a `source_file` that is an absolute path with no blank stay as they are: the same two exempt shapes as palace-secret-drawers.
  - Probe-wing rows are left out.
- **Split drawers.** Every chunk of a split drawer that has one chunk in the window is read, whatever its date. The chunks are joined whole and redacted once.
  - Each placeholder is placed back on the chunks with palace-secret-drawers' `_place`. A run across a cut is hidden in every chunk it touches: the chunk where it starts gets the placeholder, and the others lose their part of it.
  - A split's chunks are found by `parent_drawer_id`, or by `parent_entry_id` alone (diary chunks from before both keys were stamped), in every table: a split whose chunks sit in both the shared and the private table is joined whole, and each chunk is written to its own table.
  - A split with a chunk missing or doubled is refused and counted as `incomplete`. A split whose chunks carry no `split_total` is refused as `no split_total`: nothing then shows that its last chunk exists. The writers since `split_total` (diary and add_drawer) always stamp it; 54057 older chunks have none (54047 shared, 10 private; measured 2026-12-26, none filed since 12-25), and those are left to another repair path.
  - A redaction that cannot be placed is refused and counted as `unplaced`, and so is one whose placement is ambiguous (periodic text, where a placeholder's possible span is wider than its certain one). No text that no redaction matched is ever cut.
- **Links.** A row, or a split, whose `source_file` the redaction would change is refused and counted as `link`. Closets and drawers link by `source_file`, and a window could change one side only; the nightly scan's `linked_rows` redacts both sides.
- **Window.** A naive `filed_at` is local time. The SQL prefilter starts at the window's start in local time, less 14 hours, so it admits every row the exact comparison admits, whatever offset `--since` is given in.
- **Writes.** It is a dry run unless `--commit`. With `--commit` it writes only through `redact_rows`: the rows are locked, each must still be the version judged (an md5 compare-and-set), a 0600 backup is taken, and each row is updated and re-embedded.
- **Output.** It prints counts only: rows read, rows that would change by wing and by kind, refused rows and splits by reason, and redacted/failed. A wing name a strong pass would take prints as `<wing name holds a secret shape>`, and an exception prints its class name only. It never prints a value or drawer text. It is never part of the nightly check: `--refile` is a lane's command for a window.

### Tests — *the `/mine` preview's write trace refuses an incomplete log; strace by absolute path* (Flow 26c5d004; CodeRabbit and xreview r6 on #453)

- **Incomplete audit log.** A line the audit hook could not write whole (a failed or short write) puts a byte in `<log>.failed`, opened before the hook is installed; `_assert_no_writes` then refuses the run, since a log missing lines proves no absence of writes. Before, the hook dropped the line and an installed-only log passed. Red: a child whose log hits its `RLIMIT_FSIZE` allowance after `installed`. The one case left: a write to the flag that fails as well.
- **strace by absolute path.** The availability probe and every traced run use the path `shutil.which("strace")` found, so an strace outside `/usr/bin:/bin` (the previews' `PATH`) no longer passes the probe and then fails to start. The path is made absolute, since `which` keeps a relative `PATH` entry (`tools/strace`) that no longer resolves once a run moves to its work dir (CodeRabbit 5056551893; red: a disposable strace under a relative entry came back as `tools/strace`). The traced `true` takes the same step, since an empty `PATH` entry made it the bare name `true`, which the strace child cannot find (CodeRabbit 5057213367).
- **Cancel fallback.** When the cancelled request's cleanup is released after the 10 s bound, the test now checks that the task ended, and cancels it again and says so if not.
- **Docs.** `docs/MINE-PREVIEW-AUDIT.md` §3 names the in-repo script instead of the scratch copies; the #329 entry says the snapshot limits are the snapshots', and that the write trace covers them.

### Tests — *`POST /mine?dry_run=true`: a write trace, a live HTTP cancel, the checkpoint-variable contract, an audit* (pd#418 WARNs; Flow 2890e52f, dfff6240, b2dc41c2, 370a9f55)

- **Write trace.** The real-miner preview tests compared HOME and the work tree before and after, which sees the final state only. The same previews now also run under a CPython audit hook (`tests/_write_audit/sitecustomize.py`, through `PYTHONPATH`) and, where `strace` works, `strace -f`; both must record no write, so a file made and removed or a write outside both trees is caught. A positive control (a child that writes and removes a file) proves both instruments see what the snapshots miss. Bytecode writes are switched off for these runs. A run counts only if the hook logged that it was installed in the miner (an empty log is not a pass); the strace filter covers the path-based calls and the descriptor-based metadata calls (`fchmod`, `fchown`, `ftruncate`, …), not writes through descriptors inherited at exec; a host without `strace` (or whose `strace` rejects the filter) says so per test; only the exact audit-log and `/dev/null` opens are exempt from the strace check (xreview r2 on #453); the killed-preview test's wait for the preview header is bounded (120 s) with a silent-child control, the missing-directory test requires the miner to name the source and finish a dry run of nothing, and the audit's claims are scoped to eligible readable files and to a kill after the header (xreview r3 on #453); the barrier is the convos preview's own header (a file's `[DRY RUN]` line no longer passes for it), the transcript line is looked for in all captured output, and a drain that never reached EOF fails the test instead of passing as an empty rest (xreview r4 on #453).
- **Live cancel over HTTP.** `tests/test_mine_preview_http_cancel.py` serves the app with uvicorn, posts a real preview whose child is a real process, cancels it the way a stopping daemon does, and proves the child is reaped (no `/proc` entry) and the throwaway store is removed.
- **Checkpoint variable.** `TestMinerHonoursTheCheckpointDirVariable` pins that the installed miner's store path is `MEMPALACE_MINE_CHECKPOINT_DIR`. `docs/MINE-PREVIEW-AUDIT.md` records that no inspected PyPI wheel from the `requirements.txt` floor (3.3.2) to 3.12.1 has the literal or a `jsonl_checkpoint` module (versions and sha256 are in `docs/mine-preview-wheel-matrix.md`, the search script is `scripts/mine-preview-wheel-matrix.py`): only the fork does. Open for the lane lead: raise the floor or refuse a preview on such a miner.
- **Output audit.** `docs/MINE-PREVIEW-AUDIT.md`: in the intentional stdout lines inspected in the miner's source (not a captured comparison; warnings, tracebacks and error text not audited), a preview adds the full basename and the room or memory types of files a real mine would skip as already filed; no code change (xreview r4 on #453).

### Security — *the rerank model is kept in a daemon-owned directory, not `/tmp`*

`rerank.py` built `flashrank.Ranker` without a `cache_dir`, so FlashRank used its default, `/tmp`, which every user on the host can write to. Anyone there could replace the model files the daemon loads.

- The ranker now gets `cache_dir=` `PALACE_RERANK_CACHE_DIR`, by default `~/.cache/palace-daemon/flashrank`. Each missing directory on the way is created with mode 0700, and only after the directory above it has passed the check below, so nothing is created under a directory that fails.
- A directory that already exists is used only if it is a real directory (not a symlink), owned by the daemon's user, with no group or other bits.
- **Threat model:** the path is the operator's (the variable, or the default under the daemon user's home); the adversary is another local user who wants the daemon to load their model.
- **The path as traversed:** it must be absolute with no `..`, and each component, from `/` down, is read with `lstat`: a symlink anywhere on the path is refused, even one the operator made (its owner, or whoever can write the directory it sits in, could repoint it after the check). Point the variable at the real directory. The default path has no symlink.
- Every directory above the cache must be owned by root or the daemon's user, and must not be writable by group or other unless it has the sticky bit, as `/tmp` does. From any other one another user could rename the cache, or a directory on the way, and put their own in its place. Once the chain passes, no other user can reach the cache by its path. That does not revoke a descriptor opened before a tree was moved in, hence the next rule.
- **Inside the cache:** nothing may lead out of it. Every entry must be a plain file or directory (no symlink: a model directory or file linked to `/tmp`, or a link where FlashRank stages its download), owned by the daemon's user, not writable by others, and no file may have a second hard link. Group bits inside are allowed (a download under umask 002 has them), because of the next rule. More than 1000 entries is refused.
- **A model is loaded only as this daemon recorded it** (review round 2; narrowed in round 7). After FlashRank downloads the model into the checked cache, the daemon records every file's size, sha256 and inode in `<model>.manifest.json` (0600, replaced atomically). A model directory already in the cache is used only if it matches that manifest exactly: the same files, bytes and inodes; and since round 6 the ranker loads a hash-checked fresh copy of it, never the cached files themselves. A copied or moved-in model is refused, and so is one written to, replaced or added to since. Modes cannot prove this: a group member who opened the old model in `/tmp` for writing keeps that descriptor through a move into the 0700 cache, and it still writes. Files the daemon created inside its own 0700 chain were never reachable by anyone else. The fix for a refusal is to stop every daemon that shares the cache, delete the model directory and its manifest, then start them all: the daemon downloads its own (a daemon that loads while the files go caches the failed check or copy until it restarts; CodeRabbit on bb1dacb9). What the manifest cannot prove (xreview r4 on #412): it is the daemon's own record, so it is an authority only in a cache whose files no one else could ever open. Where a model and its manifest were writable by others while they could open them, then tightened, a descriptor kept on each can write a forged model and a manifest that matches it, and the check cannot tell that tree from the daemon's download. For such a cache the documented deletion is the fix, not a check.
- **FlashRank 0.2.10** (the pinned version) touches nothing outside the directory it is given: it creates it if missing, downloads the model's zip into it only when the model's directory is absent, extracts it there, deletes the zip, and reads the model's files from it (`flashrank/Ranker.py` lines 77-104, 68 and 115-148). A test runs that real loader with the download answered from memory and records every file it opens through an audit hook.
- Otherwise the load fails like any other: rerank is off, the reason is logged once, and the load is not retried. The daemon never chmods anything it did not just download (below). The operator fixes the directory, then restarts the daemon (`sudo systemctl restart palace-daemon`); the log line says so.
- `rerank.check_cache_dir()` is the read-only check: it takes no lock and makes none, checks a `.load.lock` that is there as the loader does, and so can be stale while another daemon is loading. The live-test probe uses it too, so a model in a cache the loader would refuse, or one the check cannot read (`OSError`), makes those tests skip rather than run and fail. In the daemon a check that raises `OSError` is a load failure like a refusal: no ranker, logged once, not retried.
- **Review round 3 (CodeRabbit):** a manifest with any group or other bit is refused, not trusted (the daemon writes it 0600, so one others could have written records nothing); the manifest is written whole (a short `os.write` is continued); a fresh download has write-by-anyone taken off its own new entries and is checked as the next start will check it before it is recorded, so a download under umask 000 loads again instead of being refused and downloaded once more; the check, the download and the manifest run under a lock in the cache (`.load.lock`), so a second daemon of the same account sharing the cache cannot find a download that is not yet recorded; and `scripts/evals/rerank_determinism_probe.py` loads through `rerank._get_ranker()`, so its fresh-process reload is again the daemon's own first load. A cache that was reachable by others while it held the model needs the model directory and its manifest deleted too, not only its modes fixed: tightening does not revoke a descriptor opened for writing meanwhile. A daemon stopped between FlashRank's download and the manifest leaves a model without one: it is refused on the next start (fail closed), and the same deletion fixes it. Since round 6 that window is narrower: a stop during the download, or after it but before the rename into the cache, leaves only a `.load-*` directory, which the next load removes before downloading again; only a stop after the rename and before the manifest is written leaves a cached model without one.
- **Review round 4 (CodeRabbit):** before the lock only the chain to the cache is checked (the lock lives in the cache); what the cache holds is read only under the lock. A second daemon no longer sees the first one's download before it is tightened (or a staging file vanish mid-scan) and caches a load failure: it waits for the lock and loads the recorded model.
- **Review round 5 (CodeRabbit):** the lock file is checked before the loader waits on it (a regular file, the daemon's, 0600 at most, one link): a `.load.lock` another user made and holds in a cache that was exposed is refused, not waited on. The recovery for a refused cache names FlashRank's staged `<model>.zip` too: a failed extraction leaves it, and under umask 000 it is writable by anyone. The second-daemon test signals that the loader reached the lock instead of trusting a fixed wait.
- **Review round 6 (xreview r3; Sen 00:15):** descriptors kept on the cached model files from a time the cache was exposed no longer reach the loaded bytes, while the manifest stays trustworthy: the copy rereads the manifest, so descriptors kept on both the model and its manifest can still present a matching changed pair, and that cache is fixed by the deletion above (narrowed in round 9). The lock wait is bounded (`flock` with `LOCK_NB`, retried until `PALACE_RERANK_LOCK_WAIT_S`, default 300 s), so a lock held through a kept read-only descriptor fails the load closed instead of stalling it. FlashRank is never given the cache: each load makes a fresh directory in it (`.load-*`, new inodes no kept descriptor can reach). A recorded model is copied in with its bytes hashed as they are written and matched against the manifest, so a write to the cached files after the check never reaches the load; a missing model is downloaded into the fresh directory (a staged `<model>.zip` already in the cache is never written or read), recorded from those files, and then renamed into the cache. A fresh directory a crash left is removed by the next load, under the lock. The copy refuses at the first byte past a file's recorded size, before writing it, so a file grown (sparse) through a kept descriptor never becomes storage under the daemon's uid (CodeRabbit on b66990ee).
- **Review round 7 (xreview r4):** each lock sleep is capped at the time left, a wakeup late past the deadline makes no try, and since round 8 a lock acquired after the deadline on any try but the first is let go and the load fails closed (a 0.01 s wait used to sleep a whole 0.05 s poll and take a lock freed after the deadline); a zero wait still tries once. The manifest check walks the model by descriptor, never following a symlink at any level, opens each file non-blocking and refuses anything but a regular file before reading it (a FIFO put in a file's place used to block the load, under the lock, for ever), and reads no file the manifest does not name, and none more than one byte past its recorded size (a sparse growth used to be hashed to its new end); since round 8 the walk counts entries as it lists them, so a directory given many entries is not listed past the 1000-entry bound. The manifest itself is read from one descriptor: a regular file of the daemon's, 0600, one link, at most 1 MiB. The guarantee is stated as it holds: a model is loaded only as this daemon recorded it, and a cache that others could write while it held the model and its manifest is fixed by deleting both.
- **Review round 9 (CodeRabbit on bb1dacb9):** a recorded size must be an int of zero or more: a negative one passed the manifest's type check and reached `os.read` as an out-of-range count (`OverflowError`, which the probe did not catch); it is refused as a bad manifest. The round-6 claim about kept descriptors is narrowed to the model files, the manifest trusted. The recovery stops every daemon that shares the cache before the deletion, then starts them all.
- **Upgrading:** the model is not in the new directory yet. Let FlashRank download it on first use; a copy from `/tmp` is refused (it has no manifest).
- The live-rerank tests' probe (`tests/_rerank_support.py`) now looks in the same directory (`rerank.cache_dir_path()`), so it still asks whether the model `rerank.py` will load is present.
- Tests: `tests/test_rerank_cache_dir.py` uses a stand-in `flashrank` (no network, no model), except one class. It covers:
  - the ranker is given the directory;
  - the directories it creates are 0700 under umask 022, and none is created under a directory that fails;
  - an existing 0700 directory with a copied model is refused and left in place;
  - an existing directory of mode 0777, 0755, 0750 or 0701 is refused, left as it was, and the failure is cached;
  - another owner, and a symlink, are refused;
  - a symlink above the cache (even to a safe directory), a hop through a directory others can write, `..` and a relative path are refused;
  - inside the cache: a symlinked model directory or file, a link where the download is staged, a hard-linked file, a file anyone can write or another user owns, and more entries than the bound are refused; a tree moved in with a write descriptor still open is refused;
  - a check that raises `OSError`: no ranker, logged once, not retried; the probe reports it as unavailable;
  - FlashRank's real loader: every path Python opens, creates, renames (both paths), links or removes is inside the cache or under the allowlisted roots (the interpreter's prefixes and site-packages, and the repository); no socket is created; the model is downloaded only when missing; the download is recorded in a 0600 manifest; a model written to, replaced (same bytes, new inode) or added to after its download is refused; a download under umask 002 loads again. The ONNX session is stubbed, and reads made by native code are not seen by Python's audit hooks;
  - the probe looks where the ranker loads from;
  - round 3: a group-writable manifest is refused; a short write still records the whole manifest; a download under umask 000 loads again with nothing writable by anyone; the load holds the cache's lock; the determinism probe loads from the daemon's cache.
  - round 4: a second daemon waits for a download in progress and then loads it; nothing in the cache is read before the lock.
  - round 5: a lock file others can write, or one with a second hard link, is refused before waiting.
  - round 6: a lock held past the deadline fails closed; the probe checks an existing lock as the loader does and makes none; FlashRank is given a fresh directory in the cache; a write through a kept descriptor on the model files after the check never reaches the load (the manifest trusted); a write between the check and the copy is refused; a staged zip already in the cache is never opened; a fresh directory a crash left is removed; a file grown after the check is refused before its growth is copied.
  - round 7: a lock freed after the deadline is not taken, and no try follows a sleep that woke past it; a zero wait still tries once; a FIFO put in a recorded file's place before the fingerprint is refused without blocking; a file grown before the fingerprint is read only to its recorded size; a file added before it is refused unread.
  - round 8: a lock acquired past the deadline on a later try is let go, and a first try that takes long still holds; the walk stops at the entry bound without listing the rest; no more than one byte past a recorded size is read.
  - round 9: a negative recorded size is refused as a bad manifest; the grown-file copy writes no byte of that file past its recorded size, and its counter is seen to count; a bounded reload whose reads go on past its limit ends at the next read (a single read, an open or any other step that blocks was not ended: see the test-helper entry under Unreleased).
### Fixed — *a burst read that outlasts its bound keeps the wall-time rest*

- `_drain_settle_burst` checked the 30 s freshness bound before the read after a mine, an await of up to 4 s. A
  measurement 29 s old when asked and 32 s old when answered was settled as if fresh; the bound is now checked again
  after the read and the wall-time rest stands (Flow 12411088, palace-daemon#445 review r2).
- The comment on the read thread said at most one exists; the marker is set when the thread's work ends, a moment
  before its hand-off to the loop, so a new read may start while the old thread only finishes delivering. Reworded,
  with the window-average note (Flow 48530569, 1558da25).
- Tests: a read that advances the clock, a burst then quiet in one window, non-finite mine times, a pass ended by an
  exception, a late pause, a raising mine, a cancelled read waiter, a closed loop (Flows 1558da25, 04810b9a,
  8b43a74e), in `tests/test_drain_duty_cycle.py`.

### Fixed — *the mine drain after a rebuild runs alone*

- The background drainer checks for a rebuild only between passes, so a pass that began before a rebuild runs on.
  When the rebuild ended, `/repair` called `_drain_pending_mines()` directly, and two passes could share
  `.processing`. A `/mine` kick during that post-repair pass also started a second drainer, because the direct
  call was not the drainer task. The post-repair pass now waits out the running drainer and then runs as the
  drainer task (`_drain_pending_mines_alone`) (Flow cc518ac8, from palace-daemon#447's review).
- A `/mine` kick during that pass finds it running and returns, so when the pass ends with entries still queued it
  starts the background drainer itself; they no longer wait for the next kick (CodeRabbit on palace-daemon#449).
- The post-repair pass asks the background drainer to stop at its next pass boundary and waits out that one pass,
  never the whole loop: a debounced session entry kept the loop going for up to its 6 h interval, past the repair
  caller's timeout. The drainer also sleeps `_LOCK_REQUEUE_DELAY_S` after a pass that drained nothing while the
  queue remains, where it ran its 10,000-pass bound with no pause (CodeRabbit on palace-daemon#449).
- Tests: `tests/test_post_repair_drain_serialized.py`.

### Fixed — *a mining hold never ages out*

The bench lock reaped every marker in its refcount directory older than `PALACE_BENCH_LOCK_MAX_AGE_SECONDS` (6 h), which is right for a crashed bench and wrong for a hold. On 2026-12-24 a hold on mining unredacted transcripts, written as `<lane>-<why>.marker` at 10:31, was reaped at 16:31; the drain resumed and mined a held transcript until 16:48 (Flow f295c831; the drawers it filed were quarantined).

- A **hold** is a `<lane>-<why>.hold` file in the refcount directory (`.bench-active.lock/`), with the reason inside. While one exists mining stays paused, whatever its age; it is never reaped. Its owner removes it when the reason is gone.
- Benches are unchanged: `<pid>.marker`, aged and reaped as before, including beside a hold.
- The pause reason names the holds (`holds=<name>,...`), in the drain's and `POST /mine`'s log lines.
- `scripts/bench-lock.sh` counts a hold as live and never removes it, so the last bench's `release` leaves the directory and the pause; `status` lists each hold.
- Tests: `tests/test_bench_lock.py` `TestAHoldNeverAgesOut` (a week-old hold keeps mining paused and stays; a stale marker beside it is still reaped; the pause reason names it; without a hold the old rules stand) and `TestTheCliKeepsAHold` (status lists and keeps it; acquire then release leaves it).

### Fixed — *a deeply nested queue line is junk like any unreadable one*

- A queue line nested past the JSON parser's depth limit raises `RecursionError`, which the drain's handlers did not
  catch (they caught `ValueError`/`JSONDecodeError`). At a pass's start the pass ended with `.processing` in place and
  recovery re-queued the same line. At a boundary the merge file was removed with every arrival in it.
  `/mine/status` answered 500. Each place now treats it as bad JSON: quarantined at pass start, skipped at a
  boundary and in the status readers (Flow 8588c7cd, from palace-daemon#447's review).
- Tests: `tests/test_drain_rolling_claim.py` (`TestADeeplyNestedLineIsJunkToo`), `tests/test_mine_queue.py`.

### Added — *the drain mines a large transcript in pieces*

A first mine of a large transcript parsed and embedded all of it in one child: about 1 GB peak and 40+ minutes for a 50 MB file, while the palace write lock was held.

- A `convos` source larger than `PALACE_MINE_CHUNK_BYTES` (default 50 MB; 0 turns it off) is mined with `mempalace mine --max-new-bytes <that size>`. The miner parses about that many new bytes, files that prefix, checkpoints there and counts the file in the phase file's `partial_files`.
- A mine that ends partial saves no witness (the source is not mined yet) and goes back on the queue with a `pieces` count. A piece under way does not wait out `PALACE_MINE_MIN_INTERVAL_S`; a new Stop's entry still does. After 200 pieces the drain stops requeueing that entry and logs it; the next mine of the source continues from its checkpoint.
- The flag is passed only when the installed mempalace has the bounded read (`mempalace.jsonl_checkpoint.read_bounded`): an older miner exits 2 on an unknown flag. A phase record without `partial_files` reads as whole, as before.
- Not changed: `session` mode, and the memory and disk floors, which still gate each piece.
- Tests: `tests/test_drain_mine_pieces.py` (a fake miner that writes the phase record).

### Changed — *glibc malloc arenas capped at 2, not 8*

- 28 h after a restart (2026-12-22) the daemon held 2146 MiB of RSS + swap. Its 64 MiB-aligned arena heaps held
  255 MiB of that (12 %). Nine anonymous mappings over 64 MiB held 1217 MiB (57 %). On this 64-bit host an arena
  heap is at most 64 MiB (glibc's default; no `glibc.malloc.hugetlb` tunable is set), so those nine are not arena
  heaps. `smaps` alone does not say what made them (one large allocation, or adjacent mappings merged into one),
  and an arena cap need not shrink them.
- `MALLOC_ARENA_MAX=2` (was 8) in `palace-daemon.service`, installed with
  `scripts/systemd/install_daemon_unit.py --expect Environment` and a restart chosen separately. The value
  reaches the daemon, and the mine children it starts, only at its next start.
- The 11-20 bench of 2 arenas (8 threads × 15 searches) lowered RSS by about 9 %. The cost to watch: threads
  that allocate at the same time outside the GIL (the ONNX Runtime reranker and embedder, other native
  libraries, startup work) share fewer allocator locks, so `/search` throughput can drop or its latency rise.
  The same `smaps` split is read before and after, at equal age, with `/search` latency alongside.

### Added — *CHECK palace-roadmap-sync: the Roadmap Sync rule gets a mechanism*

- CLAUDE.md asks each session to leave its next steps in wing `palace_daemon`, room `planning`; nothing measured
  it, and on 2026-12-20 the newest drawer there was from 2026-05-29. A daily system-unit check now compares the
  newest drawer's `filed_at` there with the committer time of `main`'s head on GitHub and warns when main is
  more than 7 days ahead (`PALACE_ROADMAP_LAG_DAYS`). It is an activity heuristic: any drawer filed to that room
  resets it. Install with `sudo scripts/systemd/install-system-checks.sh roadmap-sync`.

### Fixed — *CHECK palace-mine-lag's session is really read-only*

- The check connects with autocommit and set psycopg's `read_only`, which applies only to the transactions
  psycopg starts; under autocommit a statement starts none, so the lookup ran in a writable session. It now sets
  `default_transaction_read_only = on` before any lookup (found by the review of #426, which had the same pattern).

### Fixed — *the mining memory floor reads only a finite number of GB >= 0*

- `PALACE_MINE_MIN_AVAIL_GB` was read with a bare `float()`. `NaN` parsed, compared false against every
  reading, and turned the floor off without a word; `inf` held every mine for good; a negative turned
  it off, though only 0 is documented as off. Now only a finite number >= 0 is taken (0 is still off).
  Anything else keeps the 4 GB default and is named once in a warning.
- The test package sets the floor to 0 outright (it used `setdefault`), so a floor exported in the
  caller's shell no longer makes the suite depend on the test host's free memory. The late-hold test
  now proves both reads happen, the second with the mine slot held.

### Changed — *CI builds its test venv from `requirements-dev.txt` (#269)*

- The tests workflow now runs `pip install -r requirements-dev.txt`, the file a developer uses.
  Its two workaround installs (`--no-deps chroma-hnswlib` and a `--no-deps --force-reinstall` of
  the fork) are gone: `chroma-hnswlib` has been in `requirements.txt` since 461eddd, and
  `requirements-dev.txt` names the fork. CI now tests the same install a developer gets.

### Fixed — *CHECK palace-redact-needles names the cause it measured*

- When the check could not ask the daemon (`GET /redact/needles` gave no answer in time, a bad
  answer, or the check had no key), it still reported `mining stopped … every palace write is
  refused` and told the owner to unlock the vault. On 2026-12-17 a 35 s daemon stall was reported
  that way.
- Now that case is a **warn**, `needles not measured: the probe could not ask the daemon (<code>)`,
  with a next step that names the daemon. Writes refused in the journal window are still a
  **fail**; with the journal unreadable too, the line says so instead of a count. The vault step is
  named only for a vault cause (or refused writes, which the journal names by vault item); a
  configuration or value cause (`config-invalid`, `value-too-short` …) names itself.

### Fixed — *the mine drain waits for memory, as it waits for disk*

- A drain mine of a 133 MB transcript held 1.4 GB, and its postgres backend 1.3 GB more, while the
  host had 3.3 GB available; the next drain child started the moment it ended (1.73 GB at one
  minute old), and the host began killing other jobs.
- The drain now checks `MemAvailable` before each entry and again at the spawn. Below
  `PALACE_MINE_MIN_AVAIL_GB` (default 4; 0 turns it off) it requeues the entry instead of spawning,
  as it does under the disk floor. Nothing is dropped; a mine already running finishes. An
  unreadable `/proc/meminfo` lets the mine go ahead.
- CHECK palace-mine-lag names the holds: `mines held for memory n time(s) in the last 24 h
  (queued, not dropped)`, and an ok line becomes a warn.
- A single pass over a very large transcript is not bounded yet; that needs an incremental mine on
  the mempalace side.

### Fixed — *a test venv built from the repo can run the suite (#269)*

- New `requirements-dev.txt`: `-r requirements.txt` plus the mempalace fork from
  `git+https://github.com/techempower-org/mempalace@main`. `requirements.txt` asks for `mempalace>=3.3.2`,
  which resolves to upstream on PyPI (3.12.0 on 2026-12-20), and upstream has neither
  `mempalace.kg_predicate_norm` nor `mempalace.knowledge_graph_age`, so 8 tests errored at import. The
  developer venvs had the fork installed editable, which hid it.
- `requirements.txt` is unchanged, so the deploy to the palace host installs what it did before. Moving
  production to the fork is a separate deploy decision.
- `chroma-hnswlib`, the other half of #269, was already declared in `requirements.txt` (461eddd).

### Added — *a `dry_run` preview on the destructive routes (#329)*

- `?dry_run=` takes exactly `true` or `false`, given once; absent is false. Any other spelling (`1`, `yes`,
  `on`, an empty value, the parameter twice) is a 422, and the route runs nothing. The flag's 422 comes after
  the route's auth check, so a malformed flag tells a request without a valid key nothing (FastAPI's own body
  validation still runs before any handler, as before). The flag is the last parameter, so a positional Python
  call keeps its old meaning.
- **What "writes nothing" covers:** no database row, palace file, checkpoint or lock file is written by the
  preview paths this PR adds. A preview still holds the read semaphore, and a `/mine` preview's subprocess is
  tracked so shutdown can stop it; both end with the request. A preview never opens the collection on a cold
  daemon: the DELETE and rebuild previews read only a collection that is already open.
- `DELETE /memory/{id}?dry_run=true` deletes nothing. It answers `{"dry_run": true, "would_delete":
  {"drawer_id", "found"}}`: whether a delete would find the drawer, never its text, metadata, wing, room or
  length. It reads through the collection the daemon already has open, captured once (mempalace's own drawer
  resolver, so a logical drawer's chunk group counts), never through the tool, whose getter could open one. On a
  cold daemon it reads nothing: `found: null`, `collection_open: false`. A failed read answers `found: null`,
  `read_failed: true`.
- `POST /repair?dry_run=true` writes no file and starts no repair. It holds a read slot only, never the repair
  lock, so it neither waits for a running repair nor marks one in progress, and it returns no server path.
  - `light` answers `would_clear_caches`.
  - `scan` answers `would_scan` and runs no scan (the scan writes `corrupt_ids.txt`).
  - `prune` counts the ids an existing `corrupt_ids.txt` lists (`would_prune`), and says the file's state
    (`scan_file`: `absent`, `present`, `not_a_regular_file` or `unreadable`). A symlink is never followed, and a
    FIFO, device or directory is never read (a FIFO would block).
  - `rebuild` answers the drawer count of the collection the daemon already has open
    (`would_rebuild_drawers`). On a cold daemon it answers `collection_open: false` and no count: opening the
    collection may initialize storage, and a preview is never the request that does that.
  - The mode is still validated: an unknown mode is a 400.
- `POST /mine?dry_run=true` passes `--dry-run` to `mempalace mine` and runs blocking; it answers `dry_run:
  true`.
  - Enforced, not only tested: the miner's checkpoint store for a preview is a fresh private directory
    (`MEMPALACE_MINE_CHECKPOINT_DIR`), removed afterwards, so a miner that honours the variable (the fork the
    daemon installs) cannot lock or prune the real store; a miner that ignores it is not confined by it (no
    inspected PyPI release honours it: `docs/MINE-PREVIEW-AUDIT.md` §3, open); and a preview never drops or reopens the daemon's chroma
    client (that reopen creates the collection when it is missing).
  - The preview owns its child: any exit from the wait, a cancelled request included, kills the child and waits
    for it before the store is removed. A store that cannot be removed is logged by error class and answered
    `scratch_store_removed: false`, not hidden.
  - It is never queued: not during a rebuild, and a `background` dry run is a 400 (before the pause gates are
    read).
  - A `source` mine refuses a preview (400): only the file modes' `--dry-run` is proven to write nothing.
  - It skips the rebuild queue (it never queues). The low-disk floor and the pause gates
    (`PALACE_DISABLE_AUTOMINE`, the bench lock) still answer `skipped`: none is waived on the no-write claim.
- Tests: `tests/test_dry_run_routes.py`.
  - Each route's preview is checked against its effects. The palace dir must be byte-for-byte unchanged,
    with no scan and no prune; the DELETE answer must hold no text; every other spelling must be a 422 that
    runs nothing.
  - Each route has a control that proves the same stubs see the mutation when `dry_run` is absent.
  - `TestRealDryRunMineWritesNothing` runs the command `/mine` builds (`_mine_command`, the route's own
    builder), the real `mempalace mine … --dry-run`, for `projects`, `convos` and `session`, with and without
    `--no-tunnels`; for `convos`, also with an existing checkpoint store whose checkpoint is past the prune age;
    and a preview of a missing directory, which must change nothing. The miner must report the
    fixture file it would mine, every file under a temporary HOME and the project tree must be unchanged, and
    no file may appear. In CI (`CI` set) a missing miner CLI fails the class instead of skipping it. It found
    a real write: a convos preview created the checkpoint store and pruned it (fixed in mempalace's
    jsonl_checkpoint; a preview's throwaway store now contains it either way). Also: a convos preview over a
    directory holding a file it cannot read (the miner leaves that file out when it lists the directory and
    previews the readable one), and a preview killed after its header, both changing nothing (xreview r5 on
    #453). The
    snapshots alone do not see writes made and removed within a run, or writes outside HOME and the work tree;
    the write trace (see *Tests — `POST /mine?dry_run=true`* above) covers those, within its own limits.

### Added — *`GET /session`: a session's drawers by an indexed `session_id` lookup (#240)*

- `GET /session?session_id=<id>[&limit=n]` returns every drawer and diary entry whose metadata carries that
  `session_id`, in filed order, in the `/source` envelope, with `page_full` when there may be more.
- It answers only when `mempalace_drawers_meta_session_id_idx` exists and is valid. Without it the lookup is a
  parallel sequential scan of every drawer (read-only `EXPLAIN`, 2026-12-20: cost 392,279), so the route answers
  503 naming the index instead of scanning. The index is not built yet; run-book:
  `docs/ops/mempalace-drawers-session-id-index.md`.
- The lookup asks for the `session_id` both as the sanitising writers store it (`mempalace.config.sanitize_session_id`:
  only `[A-Za-z0-9_-]`, cut at 128, with the same rules in a fallback when mempalace cannot be imported) and as
  given, stripped, for the writers that store it raw (the session-mode miner, the sweeper, the adapters). So
  `abc.def` finds both a stored `abcdef` and a stored `abc.def`, and an overlong id finds the cut one and the whole
  one. An id with nothing usable left, or the `unknown` placeholder (which the sanitising writers store as no
  key), is a 400 before the database, and so is a raw id longer than 1024 characters.
- `/silent-save` already passes `session_id` through on main (#419, #259), so this change no longer touches it.
- Tests: `tests/test_session_route.py`, `tests/test_session_route_oracle.py` (the 401s, the raw id, the index SQL).

### Fixed — *`/backfill-age/status` never waits for the unprocessed breakdown*

- The breakdown's anti-join reads every drawer. On a palace of 1.9M drawers (2.8 GB, larger than
  `shared_buffers`) it took 16.6 s with a cold page cache, so it hit its 10 s statement timeout. That
  failure was not cached, so every status call started the scan again and waited about 10 s for it.
- Now a status call never waits for the breakdown. It answers at once with the cached breakdown, or,
  while there is none (the first refresh still running, or the last one failed), without the three
  breakdown fields and with `breakdown_pending: true`. Once a breakdown is cached, the fields come
  back with `breakdown_pending: false`. A cached breakdown past its TTL (up to three TTLs) is served
  with a refresh running behind it; while that refresh runs, `breakdown_pending` is `true` beside the
  fields and their `breakdown_age_s`: pending means a newer breakdown is being read.
- The refresh runs in the background, one at a time (single-flight), with its own statement timeout,
  `PALACE_BACKFILL_BREAKDOWN_TIMEOUT_S` (60 s).
- A failed refresh is cached for `PALACE_BACKFILL_BREAKDOWN_FAILURE_TTL_S` (60 s): no new scan starts
  during that time, however many status calls arrive. The failure is logged by exception class only,
  at most once per that interval (30 s at least).
- `PALACE_BACKFILL_BREAKDOWN_TTL_S=0` now turns the breakdown off (no scan, no fields, no flag). It
  used to read the breakdown on every call.
- `bg_cache.TtlCache.peek()` is the new never-waiting read; `get()` is unchanged.
- A stop does not wait for a running scan. A scan's 60 s timeout is longer than systemd's
  `TimeoutStopSec` (30 s), so the lifespan shutdown stops the scans and waits at most 3 s for them:
  - A scan is tracked from before its connect, and its connect times out after 2 s (libpq's least), so a
    stop also waits for a scan that is still connecting.
  - Just before its statement a scan marks itself running, under the same lock the stop takes. Once a stop
    has begun, a scan that is not yet running never sends its statement, and a running one is cancelled
    (`connection.cancel()`, from a daemon thread).
  - PostgreSQL drops a cancel that arrives before the statement does, so the stop sends it again every
    0.2 s until the scan is gone.
  - A cancelled scan is a failed refresh like any other.
  - One scan per database. If a refresh task is cancelled while its scan runs on, the cache frees its key,
    but a second scan of the same database is refused (`ScanStillRunning`, a failed refresh held off for
    the failure TTL) until the first has closed its connection.
  - The scans run on daemon threads, not the default executor, whose threads interpreter exit joins. A
    scan the stop could not end (a cancel that never lands) is logged, with how many were connecting and
    running, and the exit does not wait for it.
- The viz page shows "pending" for unprocessed drawers while no breakdown is cached. It used to show 0.
  While the breakdown is pending it re-reads `/backfill-age/status` every 5 s, at most 15 times; after
  that it shows "pending, refresh to update". A re-read whose answer arrives after a newer status was
  rendered (a refresh of the page's data) is dropped, so an older status never replaces a newer one.

### Security — *CHECK palace-secret-drawers sees a secret cut in two by a chunk split*

mempalace split a drawer above `chunk_size` before its writes were redacted, one stored row at a time, so a secret across a cut reached the redactor as two fragments, each possibly too short for its rule, and was stored (techempower-org/mempalace#667). The check judged each row on its own and could not see it.

- **A split-drawer pass:** every split drawer (rows with `parent_drawer_id`, any age) is joined whole from its chunks and redacted once. A placeholder of the whole that covers source text the chunks, redacted one by one, leave raw is a straddle, counted per placeholder and named by its kind (`straddle.<kind>`); a placeholder already stored in the text is not raw text. The other direction, a chunk that alone matches more than the whole (a long run cut mid-way), leaks nothing and is not counted, so a repair that re-splits a drawer can clear the line; a match only a chunk has, elsewhere, takes nothing off the count. Where each placeholder stands in the source is found by placing the text between placeholders (copied verbatim, in order) twice, leftmost and rightmost, with `str.find`, no alignment search. Placement runs whenever the whole hides anything, also when the whole and the chunks render the same string: with unhashed placeholders equal output does not mean equal coverage (xreview r2: chunks `xaa|aay`, whole `xPaPy`, chunks `xPa` + `Py`, which is `ambiguous`). Coverage is kept as merged span unions queried by bisect, so the work after the redactions grows with the number of placeholders, not with the text times the placeholders. Every valid placement lies between the two, so each placeholder has a span it certainly hides and one it possibly hides: a certain straddle counts even in a run that is otherwise uncertain (a leak is never hidden behind `ambiguous`), and a placeholder that might hide raw text but cannot be shown to makes the run `ambiguous`, never clean. Where the two placements agree (all but one production drawer on 12-19) the spans are exact. Whole, not a window either side of each cut: a vault needle longer than any window, a secret across three chunks, and a join that merges a match are all seen (xreview r1 of #416).
- **One stream over both tables**, ordered by parent then index: 2 drawers had chunks in both the shared and the private table (12-19, disjoint indices), and two separately sorted streams would never have joined them, while the last shared row could have been joined to the first private one.
- **Coverage that is incomplete is said, never reported clean:** a drawer with a missing, non-numeric or repeated chunk index (no order to join in), a gap in its indices (the runs either side are joined), more than 1,048,576 characters of text (the database flags it and does not send the text), redactions that cannot be placed for certain (`ambiguous`), or reached after 12 minutes of the run is counted as `chunk boundaries not joined (…)`, a warning, said before the per-wing details. The deadline is checked on every row the stream delivers, before each run, inside a run after each redaction, and once more after the run's placement and comparison, so a run the deadline passes inside is never published as judged. That is a rule for the verdict, not a bound on the time: the work between two clock reads (one redaction of up to 1,048,576 characters, or a placement and comparison) is not interrupted, and the row scan before this pass is outside it; waiting for the server's next row is bounded by the query's statement_timeout. Past it the stream is closed rather than read to its end, and the rest is said unread (`N+ chunk boundaries`). A split drawer seen with only one chunk is counted as `lone`, and a run the deadline passes inside is `out_of_time` even when its redaction changed nothing; the deadline is checked from the first row on.
- **Dating:** a drawer, every run of it, is dated by its latest chunk across all its chunks; one with any unreadable `filed_at`, a naive one the platform cannot convert to local time included, counts as new. A straddle in a drawer filed before the rules loaded warns in its own words (`secret run(s) cut in two by a chunk split in drawers filed before the rules loaded`); it is not a rule added since. One filed since, or exactly when, the rules loaded fails.
- **Not seen:** a trailing chunk that was never filed: the split writer records no total to compare with, and a `chunk_total` in a split chunk's metadata is the miners' count of drawers per source file, copied from the drawer before it was split (12-19: the one split drawer that carries one, 2,382, holds both its chunks). It is not read as a split total. Also not seen: a secret long enough that one side of the cut was redacted on its own when stored: that chunk already holds a placeholder, and the short raw fragment beside it is text no rule can tell from any other. It is left to the mempalace repair, which re-redacts each split drawer from its original whole text.
- **The line** says how many split drawers and boundaries were joined (`joined`, not `joined whole`: a drawer with a gap is joined in part). It names wings (sanitized to `[A-Za-z0-9_.-]`, at most 48 characters: a wing name is data and is printed. Stated bound: a wing comes from a project directory or `mempalace.yaml`, never from drawer text, so the labels are kept readable rather than made opaque; a secret chosen as a wing name would be printed) and kinds, and counts; no drawer text, fragment or hash. The exception path prints the exception's class and, for `SecretPatternsUnavailable`, an allowlisted reason code.
- **Cost:** one more streamed statement, which the database must sort (`ORDER BY` over every chunk row, about 34 MB of text on 12-19), and a redaction of each split drawer whole, and in chunks only where the whole changes (about 0.5 MB/s with the production rules). Measured read-only on the production palace on 12-19, at a host load of 3 to 5: 347 s for the whole check with the production redactor (the 24-hour row scan 232 s, the split pass 110 s), so about 370 s inside the pass's 12-minute stop. In a matched pair with scratch configs, 243 s with the deployed redactor and 264 s with the next one (mempalace#746 and #748, the prefix probe on, a synthetic prefix file of production's list size). These are this palace's figures, not a bound: a palace that outgrows them gets a line that counts the drawers left as `out_of_time` and says the coverage is incomplete (these timings are observations, not a bound).
- Tests (`tests/test_palace_checks.py`): a stub straddle the row scan misses goes red; an older one warns in its own words; mixed, equal and missing stamps; a secret across three chunks; a needle longer than any window; a join that merges an existing match (counted as the whole's kind); a chunk-only match elsewhere takes nothing off the count; a whole that hides less in repeated text (`ababab`) is no straddle; an uncertain placement is `ambiguous`, while a certain straddle in the same run still counts; a 1.2 M-character repetitive drawer is judged in bounded time; every run of a gapped drawer is dated by its latest chunk; the query's too-big flag; the deadline between runs, inside a run and on every row, and the stream closed at it; equal redacted output with different coverage (`ambiguous`, never clean); overlapping chunk spans as a union; many large overlapping possible spans in bounded time (a cost guard: the old mask took 3.0 s on its larger form, so it is not a red test); a hit inside one chunk is that row's own; chunks of one drawer from both tables join; the last chunk of one drawer never joins the next; bad indices (repeated, missing, one missing among numbered ones) are counted, not raised, and a later drawer is still scanned; a gap; the size cap; the deadline; the production redactor sees a fake AWS key id cut 10 | 10 and cut across three chunks; and `body()` through the stub psycopg (SQL shape only: the stub records the statement and returns prepared rows, so it does not run the union, the conversions or streaming) sends one ordered union query, fails on the fake and counts the drawers joined when clean.

### Security — *log lines and DB-error records no longer carry the DSN or its password*

A driver error's message can quote the DSN, password included. About 40 places log such an error with its message or traceback (`_log.warning("...: %s", e)`, `_log.exception(...)`), and five `record_db_error` calls kept its text in the DB-error ring buffer unredacted.

- **`log_redaction.py`, a log record factory** (`logging.setLogRecordFactory`), installed once at import of `main`. Every record that is going to be emitted has the DSN and each spelling of its password replaced with `[REDACTED]`, in the message, the traceback (`exc_text`) and `stack_info`, before any filter or handler sees it.
  - **An output pass at `logging.Handler.format`:** every line a standard handler formats (`lastResort`, `StreamHandler`, uvicorn's) is redacted once more as text, with the current list and the patterns. It catches what a formatter builds beyond the record's message: uvicorn's access line laid out from its arguments (a password such as `HTTP/1.1` appears only there), `%(name)s`, `%(pathname)s`, `%(args)s` and fields added with `extra=` that a format string names. It reads the cached list, never rebuilds it, and never raises: a formatter that raises (a field it names whose `str()` raises, quoting the DSN) or a redaction that fails withholds the line, naming the error's class, so logging's own error report, which would print the exception, is never reached.
  - **Where it applies:** the daemon's loggers, uvicorn's handlers, and any logger or handler added later that formats through `Handler.format`. Until the first rerank the daemon's loggers have no handler and their WARNING and above reach `logging.lastResort` (stderr). FlashRank's `Ranker` calls `logging.basicConfig(INFO)` when it is first built, which adds a root stderr handler at INFO: from then on the daemon's INFO lines are written too, through that handler, and they are redacted the same way.
  - **Why not a filter:** a logger's filter does not see records propagated from a child, and `lastResort` is not on the root's handler list.
  - **Logging's configuration does not change:** this adds no handler and changes no level (FlashRank's does, above). A record with no secret in it is returned untouched (uvicorn's access formatter unpacks `record.args`). Otherwise the template's literal text and each argument are redacted in place, so the arguments keep their shape: a secret in a string argument, such as a request path, is redacted; a number or other argument whose rendering shows a secret becomes its redacted rendering under `%s` (`logger.warning("%d", int(password))` prints `[REDACTED]`). The one number kept as is, even when its digits spell the password, is uvicorn's access status (the program's own, and the formatter needs it as a number). A short password never eats a template's `%s`. If a secret shows only once the parts are joined, the message becomes the redacted text. A `uvicorn.access` record keeps its arguments, each secret-free, so the access line is still written; any other record drops them, since an argument checked alone loses the context a pattern needs (`password=`). A record whose message is clean but whose arguments hold a secret (`"%.0s"`) is treated the same way. A template that is not a string (an object whose `str()` is the template) keeps its arguments too. A record whose message cannot be formatted becomes a class-only line (see **Fails closed**). A record the DSN lookup itself makes (it can log) is redacted with the current list; the rebuild lock is not re-entrant, so the factory cannot recurse.
  - **Cost:** the needle list (the DSN and each spelling of its password, at any length) is built at most once a minute, not per record. The factory goes in first and the first list is built under the rebuild lock, so a record made meanwhile (the DSN provider's own warning, or another thread's) gets the patterns, never the plain factory; a refresh never makes a record wait. If a rebuild fails or finds no DSN, the last good list is kept and the failure is logged by class name only. If the lookup failed and there is no good list yet, a URI's userinfo password (to the last `@`) and a `password=` value (backslash escapes included) are replaced by pattern.
  - **Patterns too:** each record is also matched against a URI's userinfo password and a `password=` value (bare, single- or double-quoted, or an unterminated quote running to the end; a final lone backslash included, bare or quoted, and `password=\` alone), so a password the list does not know is still caught there; with no DSN (the provider failed or returned None) the patterns alone apply.
  - **Spellings:** the DSN's own (raw, percent-decoded, unescaped) plus percent-encoded (either hex case, with and without `/`), libpq-quoted, backslash-escaped and Python `repr`.
  - **Tracebacks:** `exc_text` is redacted whenever it is set; when a traceback shows a secret, `exc_info` is replaced by a `RedactedTraceback` carrying the redacted text, so a formatter that formats `exc_info` itself cannot rebuild it.
  - **Fails closed:** a message that cannot be formatted (`logger.error("%d", text)`) becomes a line naming the error's class with no arguments, so logging's error report never prints them; if redaction itself fails, the message, traceback and stack are withheld; if the record cannot even be built (a lone mapping argument whose truth test raises), a plain record with a class-only message stands in.
  - **Limits:** exact replacement, as in `record_db_error`; a 1- to 3-character password also rewrites ordinary text that contains it (the safe side); a new DSN is picked up within a minute. Not covered: a handler that writes a record's attributes without formatting through `Handler.format` (a custom `emit`, or a `format` override that does not call it), which would see `extra=` fields as set (they are added after the factory runs; no daemon code passes `extra=` as a keyword, and a test fails if a call does; that test does not see `extra` inside `**kwargs` or fields a `LoggerAdapter` adds); a record factory set later that does not call the one it replaces; an assignment to `logging.Handler.format` made after `install`; and an argument whose `__str__` changes between calls. Nothing in the daemon or uvicorn does these. As text, the output pass also redacts a number that spells the password, uvicorn's access status included (`200` becomes `[REDACTED]` in the line when the password is `200`; the record keeps the number).
- **The five DB-error records without secrets** (the MCP fast paths' status, taxonomy and list connects, the list query, and `/graph`'s wings-and-rooms connect) now pass `secrets=`.
- Tests: `tests/test_log_redaction.py` sends real failures through `lastResort`, a root handler as FlashRank's `basicConfig(INFO)` leaves it, uvicorn's formatters (passwords `0`, `s`, `200` and `HTTP/1.1`, and a template that is not a string) and a parent logger's handler, formatters that name `%(args)s` and `%(name)s`, and checks each of the five ring records.

### Security — *a driver error's message reaches no response body*

Follow-up to the class-only middleware: thirteen answers still copied an exception's message into what the caller receives, and a psycopg/psycopg2 message can quote the DSN and its password. Each now names the class with a fixed text. Status codes and JSON-RPC codes are unchanged: callers branch on the code, not the text.

| Where | Was | Now |
|---|---|---|
| `/mcp` daemon-native tool, generic failure (-32000) | `internal error: {e}` | `internal error (<Class>)` |
| `/mcp` tool call, an exception from the tool or from the HNSW auto-repair after it (-32000, two sites) | `str(e)` | `internal error (<Class>)` |
| `wake_up` tool (-32000) | `wake_up failed: {e}` | `wake_up failed (<Class>)` |
| failed fast intercept (-32004) | `fast path failed (<kind>: {str(exc)[:200]})` | `fast path failed (<kind>)` |
| `/list` fast path (503) | `/list fast path failed ({str(e)[:200]})` | `/list fast path failed (<Class>)` |
| `/cypher` connect failure (502) | `postgres connect failed: {e}` | `postgres connect failed (<Class>)` |
| `/cypher` generic driver error (502) | `str(e)` | `<Class>` |
| novelty result `reason` | `<Class>: {e}` | `<Class>` |
| structural stats `modularity_note` | `modularity computation failed: {e}` | `modularity computation failed (<Class>)` |
| `POST /backup` (500) | `Backup failed: {str(e)}` | `Backup failed (<Class>)` |
| `POST /repair` (500) | `repair failed: {e}` | `repair failed (<Class>)` |
| `GET /viz`, template missing (500) | `viz template missing: {e}` | `viz template missing (<Class>)` |

- `/cypher`'s server-side kinds (read-only 403, bad-query 400, timeout 504, shared-memory 507) keep the server's message, because the caller fixes the query from it. It comes from the server, not the connection string, and the DSN and its password are replaced in it as defense in depth (`class_only_errors.redacted`).
  - **Only when the server raised it:** a kind is matched by class, and a class says nothing about where an instance came from (one built in Python carries no SQLSTATE; psycopg 3 sets `sqlstate` on the class). The message is kept only when `diag.sqlstate` (or psycopg2's `pgcode` when there is no `diag`) is a five-character SQLSTATE; otherwise the answer carries the class name (`class_only_errors.server_message`).
- `status_snapshot`: the `SnapshotUnavailable` a cold caller raises now carries the class only (it carried `Type: message`), and so do its two fallback warnings; a failed background refresh logs one class-only line where it logged `_log.exception` (message and traceback text). `_error_text` is gone.
- **Logs:** the daemon-native tool failure and `/repair`'s failure logged with `_log.exception` (message and traceback text). They now log one class-only line like the middleware's: class, route, the chain's class names and where each was raised. The `/mcp` tool-call, `/backup` and `/viz` 500s log the same line. The `/list` fast path's warning and the structural stats' modularity warning name the class only.
- **`postgres.connect_postgres`** catches every psycopg2 error, not only `OperationalError`: an unparseable DSN raises `ProgrammingError`, whose message can quote the DSN, and it escaped to the caller's log. It now records it redacted and answers `postgres connection failed (ProgrammingError)` (-32004).
- **DB-error records:** the four in `fast_intercept` (fast status, taxonomy, list connect and list query) and the one in `kg_reader` now pass the DSN's secrets, like the others.
- **Exception groups:** the class-only description walks an `ExceptionGroup`'s members as well as cause and context, so a driver error raised inside a `TaskGroup` is named, and recorded redacted.
  - **Bounds:** the log line names at most 8 exceptions; the search for a driver error to record walks up to 256 (group members, causes and contexts), so a driver error past the 8th member is still recorded. A group with more than 256 exceptions ahead of it is not searched further.
  - **The walk is lazy:** a group's members are read as the walk reaches them, never copied, and at most four candidates per exception it may return are looked at (repeats included), so a group with a hundred thousand members costs what one with 256 does.
- The tests that pinned the old pass-through (`test_cypher_read_only`, `test_daemon_native_tools`, `test_fast_list`, `test_mcp_fast_intercept`) now assert the message is absent and the class present.
- **What an exception can do to the class-only text** (review round 4):
  - **Class names come from a table, never from the class.** The table holds the exception classes that the standard library, the listed packages (psycopg, psycopg2, starlette, uvicorn, fastapi, …) and the daemon's own modules hold at module level, each with the name it was held under when its module was first scanned (at startup, and again for a module that has grown since). A class is matched by identity, so no hook of the class or its metaclass runs. A later write to `__name__`, a forged `__module__` or `__qualname__`, a metaclass, or a class built at run time or inside a function cannot change what is shown: such a class answers its nearest base in the table, else `Exception`. (This replaces reading names from the class, which six review rounds kept finding ways around.)
  - **`BaseException` too.** The middleware catches it. A cancellation, `KeyboardInterrupt`, `SystemExit` or `GeneratorExit` (alone, or in a `BaseExceptionGroup`) still propagates, as a fresh instance with no message, cause, context or members, raised after the handler has ended so the original is not even its `__context__`. The whole group tree is searched (not the 256-exception diagnostic bound), reading each group's members as the interpreter stores them (an exact tuple, through `BaseExceptionGroup`'s own descriptor, so no subclass property or iterator runs), within a budget of 100,000 exceptions (a tuple longer than what is left counts at once); when several kinds are present, `KeyboardInterrupt` wins, then `SystemExit`, then cancellation, then `GeneratorExit`; a tree over the budget, or one that cannot be read, is a cancellation. `SystemExit` keeps a code of `None` or an int (read through `SystemExit`'s own descriptor); any other code becomes 1. Anything else is answered 500 by class. The middleware describes, logs and sends after its `except` block has ended, and a send that fails is logged by class (a cancellation there propagates), so neither a failed send nor a failing log handler carries the driver error into a printed traceback. `install()` also turns logging's own error report off (`logging.raiseExceptions = False`): about forty call sites log inside an `except` block, and a failing handler's report would print the exception being handled; a failing handler is now silent. The helpers that describe a failure contain a `BaseException` from a getter, and the snapshot's refresh thread catches `BaseException` too, so nothing reaches `threading.excepthook` (in that thread an interrupt never arrives and `SystemExit` only ends the thread, so catching them changes nothing else).
  - **`server_message` fails closed.** It shows the class only when the DSN or its secrets cannot be read, when there are none, or when the message cannot be read as text. The message and secrets are made exact `str` before `str.replace` runs, so a subclass's `replace` or `__str__` cannot skip the redaction.
  - **Frames:** a frame shows its file's base name and line only, for a real file under the daemon's or the interpreter's own directories (else `?`), for the last 12 frames, kept as the walk goes. No function name is shown: code compiled at run time names its function as it likes, and only the file can be checked.
  - **Not covered:** a password that is itself the name of an exception class those modules define; and a log handler that raises out of `emit` instead of calling `handleError`.
- Tests: `tests/test_class_only_hostile.py` covers each case above: run-time and str-subclass class names, a metaclass that lies or raises, `BaseExceptionGroup` with and without a cancellation, `SystemExit` with a text code, a failed DSN lookup or secret parse, a message whose `replace` does nothing, a run-time file and function named after the DSN, and a `BaseException` in the snapshot's refresh thread; and (round 5) classes claiming a trusted module, code compiled under a daemon file's name or a name that is no file, a send that fails while answering 500, a late cancellation or exit in a group larger than the diagnostic bound, an interrupt after a cancellation, and a plain `SystemExit()`. And for the table model, the review's round 6 examples: a name written after the table, a lying str subclass on a module-held class, a module first scanned after its class was renamed, a log handler whose write fails, an endless `exceptions` property, a group over the budget, a `SystemExit.code` property, a `BaseException` while reading, frames without function names, and the snapshot thread's failing refresh really running. Fake classes whose names tests check are defined at module level.
- Tests: `tests/test_class_only_response_bodies.py`, one or more per kind of site, each with a driver error quoting a per-run fake DSN and password, and checking the logs where the site logs. Run against the code before this change (main at this branch's base, measured), 29 of its 33 tests fail and 4 pass. The 4 pin what was already so: `connect_postgres`'s `OperationalError` answer (already by class) and three `/cypher` tests (a client-side instance of a server class answered by class, a server instance's message kept with the DSN replaced, only a real SQLSTATE counting as from the server). They guard against regressions; they are not evidence of this change. What shows each changed site's test can catch a regression is mutation, not the baseline: the PR's gate reports apply perturbations to the changed sites, each turning a test red.

### Fixed — *the session id travels as a field on every diary save (#259)*

The Stop hook's checkpoint and the post-compact summary carried the session id only inside the entry text (`AUTO-SAVE:<id>|…`, `COMPACTION:<id>|…`), and `/silent-save` dropped the `session_id` its body model accepts. So the drawers these saves wrote had no session id in their metadata, which is where a session index (#240) would look.

- Both hook payloads to `mempalace_diary_write` now send `session_id` as a field too. `/mcp` passes a tool's arguments through, and mempalace declares `session_id` in that tool's schema. The entry text keeps its prefix, and the stale comment ("the daemon's diary executor whitelists … and drops the rest") is gone.
- `/silent-save` passes `session_id` to `tool_diary_write`, so do saves replayed from the rebuild queue. An absent one is `""`, which mempalace does not store.
- These save paths never forward `"unknown"` as an id. It is the hook's filename fallback for a session with no usable id, and stored it would pool every such session under one name. So the hook omits the key, and `/silent-save` passes `""`. The entry text keeps its `AUTO-SAVE:unknown|` prefix, as before. Other `/mcp` callers' arguments are passed through as sent; this change does not filter them.
- This relies on the fork of mempalace, which declares `session_id` in `tool_diary_write` and in `mempalace_diary_write`'s schema. Upstream mempalace does not. Two tests read the installed mempalace itself (no stand-in): that `tool_diary_write` has a `session_id` parameter and that the tool's schema names it. So running on upstream fails in the tests rather than at every save.
- Tests: `tests/test_session_id_field.py` drives `hook_stop` and `hook_postcompact` to their diary write, and `_do_silent_save_write` with a stand-in `tool_diary_write`. They check what is forwarded, not the metadata mempalace stores; that part rests on the fork's own `tests/test_checkpoint_session_id.py`, which reads the stored id back.

### Fixed — *a per-request rerank test no longer downloads the model*

`tests/test_rerank_per_request.py::test_explicit_true_overrides_env_false` forces rerank on, so it went past the gate into the real ranker. With no model cached, FlashRank downloaded it from huggingface.co: on every CI run (an empty `/tmp`), and on any host without the model. That is a network call in a suite that promises none (#273), and the test was not gated by the live-model probe.

- The test now uses a stand-in ranker and a stand-in `RerankRequest`.
- It also checks what it only implied before: past the gate the ranker ran once, on the query, with `status: ok`.
- The real model stays covered by the live tests, which run only where it is cached.

### Security — *an exception that escapes a route is answered and logged by class name only*

A psycopg/psycopg2 error's message can quote connection details: the host, the user, and for a DSN the driver could not parse, the DSN with its password. Two paths put it where it should not be:

- **An exception that escaped a route** (for example a driver error from `GET /window`) reached uvicorn, which logs "Exception in ASGI application" with the full traceback, message included.
- **`/status/fast`, `/status/source` and `/search/fast`** answered their own 500 with `detail=str(e)`, so the message went into the response body.

Changes:

- **`class_only_errors.py`, a pure ASGI middleware**, the outermost of the app's middleware. It catches every `Exception` that the app's own handlers left and answers `500 {"detail": "Internal Server Error", "error_class": "<class>"}`. It logs one line on `palace-daemon.errors` with the method, the route template, the class names of the exception chain and where each was raised (file, line, function), and never a message, argument or traceback text. A driver error anywhere in the chain is recorded in the DB-error ring buffer with the DSN and its password replaced. The exception is not raised again, so uvicorn has nothing to log.
  - **Why not `@app.exception_handler`:** Starlette installs a handler keyed on `Exception` in `ServerErrorMiddleware`, which raises the exception again after the handler's response, so uvicorn still logs the traceback. A handler keyed on the driver classes matches only the outermost class, so a wrapper raised `from` a driver error still printed the driver's message in the chained traceback.
  - **The cost:** a failure that is not a DB error is logged without its message too; the frame locations say where it was raised.
  - A class name is used only when it is a plain identifier of at most 64 characters (a class made at run time can be named anything), else `Exception`; a class whose name cannot be read gives `Exception` too. If describing the failure raises anyway, the 500 still goes out and nothing reaches the server.
  - An error after the response has started cannot change the status: it is logged the same way and the response is cut short.
- **The three routes' own 500s** now carry the class name (`{"detail": "OperationalError"}`) and log the same line.
- **The DB-error records on the fast paths** (`/search/fast`'s connect, the MCP fast path and the daemon-native tools) now pass the DSN's secrets, as the backfill's do.
- **`postgres.connect_postgres`** (the connect behind `/window`, `/source` and the daemon-native tools) records its connect failure with the DSN's secrets too, and its `_DaemonToolError` now reads `postgres connection failed (<Class>)`: that text is the `/mcp` JSON-RPC error message, and the driver's message names the host, user and database and can quote the DSN. The JSON-RPC code (-32004, backend down) is unchanged. When the error escapes a route instead, the middleware answers and logs it by class.
- **One failure, one record:** `record_db_error` marks the exception it records, and the middleware does not record a driver error that is already marked, so a connect failure that `connect_postgres` recorded and that then escapes `/window` is counted once.
- **Unchanged:** `HTTPException` answers (the routes' 400s, 422s and 503s keep their messages), streaming responses, and the error counts.
- Tests: `tests/test_class_only_errors.py` starts a real uvicorn server in a thread (lifespan off) and sends real requests. It captures every log record (root and uvicorn loggers) and looks for a per-run fake password and the fake DSN in each formatted record, traceback text included, and in each response body. It fails on the previous `main.py`: the `/window` traceback and the three bodies carry the secret.

### Fixed — *`/backfill-age/status` and `/health` no longer stall every other request*

- **`GET /backfill-age/status` did its database work on the event loop**: the DSN lookup, a connect, two counts over 1.85M drawers, an anti-join over all of them (10 s cap) and a `pgrep`. While it ran, every other request waited. Measured on 2026-12-17 under backfill load, status took 0.4–3.1 s, and a `/health` sent during it waited up to 3.8 s.
  - All of that work now runs in worker threads.
  - The counts are cached for `PALACE_BACKFILL_STATUS_TTL_S` (30 s) and the unprocessed breakdown for `PALACE_BACKFILL_BREAKDOWN_TTL_S` (300 s).
  - Past its TTL an entry is still served at once, with its age, while one refresh runs behind it. Past three TTLs a poll waits for a fresh read instead, so counts that keep failing to refresh are not served forever.
  - A failed read is not cached, and the connection is now closed.
  - The response gains `counts_age_s` and `breakdown_age_s`. The two TTLs are independent, and `0` turns either cache off.
  - The counts and the breakdown are now separate reads, so they no longer come from one transaction snapshot; each carries its own age.
  - If the breakdown fails, the response keeps the counts and progress and leaves out `unprocessed_drawers`, `unprocessed_reason_codes` and `breakdown_age_s`. The failure is logged once by its refresh, not once per waiting poll.
  - `workers` is sampled on every poll, so it can be newer than the counts beside it.
- **`/health` waited for `docker stats --no-stream` on every call.** That call takes 1–2 s on the production host, so `/health` took 1.99 s and held one of the four fast-pool workers each time.
  - The memcg reading is now refreshed at most once per `PALACE_MEMCG_TTL_S` (30 s), on its own one-thread pool, and `/health` never awaits it.
  - `postgres_memcg` carries its `probed_at`. It is omitted until the first reading lands, as it already was on a probe failure.
- **`GET /window` and `GET /source` ran their queries on the event loop.** On the production palace a bounded `/window` is two parallel sequential scans of about 8.4 s each: the page, and the count of drawers with no `filed_at` (nothing indexes `metadata->>'filed_at'`). Measured on 2026-12-17, every bounded call took 18.4–19.3 s, and the whole daemon waited for it.
  - Both routes now query on their own pool (`PALACE_WINDOW_WORKERS`, 2 by default, 1–8), so a burst of listings queues there.
  - That queue is bounded: page queries running plus 4 waiting per worker (10 by default). One more gets `503` with `Retry-After: 10`. A slot is freed when its query ends, or when the query is dropped before it starts because its caller went away.
  - The no-`filed_at` count is cached per wing for `PALACE_WINDOW_MISSING_TTL_S` (300 s), with the same rules as the status counts, for at most 64 wings. That halves a bounded `/window`. The response gains `excluded_no_filed_at_age_s`. When a count is refused at the in-flight limit (below) and none is young enough to serve, `excluded_no_filed_at` is `null` and the listing still answers.
  - The page scan itself needs an index on `filed_at`, which is not part of this change.
  - Unchanged from before: a driver exception on `/window` or `/source` is not caught by the route, so its text can reach the server's request traceback in the daemon's error log (not the client). It is not redacted there.
- **Shared rules (`bg_cache.py`).**
  - One read per key at a time, in a worker thread.
  - At most 8 distinct keys are read at once per cache. A read for one more key is refused, not queued: a caller holding a value inside three TTLs gets that value with its age; one without gets the refusal. A running read is never evicted.
  - A read outlives a caller that disconnects, and its failure is always logged by the daemon: redacted, at most once per key per TTL (30 s at least) while the key is among the last 64 that failed. Nothing is left for asyncio to print raw.
  - Callers that joined one failed read share its exception, and the status handler logs it once, not once per caller.
  - Durations (`PALACE_*_TTL_S`) that are unreadable, NaN, infinite or negative fall back to their default, so bad input can neither stop the daemon from starting nor make a cache permanent. `PALACE_WINDOW_WORKERS` falls back to its default when unreadable, NaN, infinite or fractional, and is otherwise clamped to 1–8, so a negative value means 1.
- Tests: `tests/test_status_off_loop.py`, `tests/test_window_off_loop.py`, `tests/test_bg_cache.py`.

### Fixed — *the backfill priority test reads the parent's niceness before the spawn*

`tests/test_backfill_low_priority.py` computed the child's expected niceness from `os.nice(0)` read after the route had run, so a spawn that reniced the daemon itself would have moved the expectation with it. The parent's niceness is now read once before any spawn; the child must be at that +10 (capped at 19), and the parent must still be at it afterwards. The #401 entry's wording is corrected from "nice 10" to "niceness +10, capped at 19": `nice -n 10` adds 10 to the parent's niceness, it does not set 10.

At parent nice 19 the CPU check could not fail: `min(19, nice + 10)` is 19, which a child that only inherits its niceness also has. That case now skips the CPU check with that reason, as a subtest, and still checks the I/O class; below 19 it is strict (equal to the expectation and above the parent). A second test runs it at nice 19 in a child interpreter and checks the skip is reported, not a pass; and `main._low_priority` without its `nice -n 10` turns the check red at parent nice 10.

### Fixed — *backfill hardening after the DSN change: the DSN replaced in the DB-error preview, a bounded and cancellation-safe probe*

- **DB-error preview:** `record_db_error` takes the secrets to replace, and `/backfill-age`'s two `psycopg2.connect` failure paths pass the DSN and its password spellings. They are replaced before the 200-character cut, so a cut cannot leave a piece of one. This is exact replacement of the strings supplied: a spelling the driver re-encodes, escapes or only partly quotes is not covered. The preview is kept in memory only; nothing returns it today.
- **Probe output is capped:** the capability probe's stdout is read in chunks and refused past 64 KiB ("printed too much"), so a misbehaving module cannot make the daemon buffer output until the timeout.
- **Probe reaping is drained, bounded and survives a second cancel:** the killed probe's leftover stdout is read and discarded while its exit is awaited, since asyncio's `wait()` also waits for the pipe, and a pipe paused with a full buffer (the reader stopped at the cap, or was cancelled) never reaches EOF. The reap is bounded at 10 s; past that the probe's pipes are closed and the kind is logged. It runs behind `asyncio.shield`, so a second cancel during the reap does not abandon it; the cancel is re-raised afterwards.
- Tests (`tests/test_backfill_dsn_not_in_argv.py`):
  - **Side files:** the stand-in child writes its argv and environment to files instead of relaying them, so the route's 200/100-line output trim cannot hide them. A test with 400 extra variables covers it.
  - **`sitecustomize`:** a `sitecustomize` on `PYTHONPATH` never runs in the probe or the child. It replaces the `PYTHONSTARTUP` check, which proved nothing under `-m`.
  - **Probe cap:** output over the cap is refused at the cap, not the timeout; output just under it is read whole. A probe whose stdout is paused with a full buffer when the reader gives up is still reaped within the bound; one whose grandchild holds stdout open is cut off at the reap bound, with its pipes closed.
  - **Cancellation:**
    - a second cancel during the reap still awaits the probe;
    - a smoke test (Linux, /proc) cancels a real probe across its launch (0 to 40 event-loop turns and 5 to 200 ms), and no child is left behind, running or zombie.
  - **DB-error preview:** a secret straddling the cut is fully replaced, and the status handler records a connect error quoting the DSN without it.
  - **The failing-marker end-to-end test** kills and awaits any child a route started while its patches are still on, in a `finally`, so a failed assertion cannot skip it.

### Fixed — *the secret-drawers check names multi-word redaction kinds*

`scripts/checks/secret_drawers.py` matched placeholders with a one-word kind (`[a-z]+`), so every
`[redacted vault listed]` was reported as kind "unknown". `PLACEHOLDER` and the SQL pattern
`HASHED_SQL` now take kinds of one or more lowercase words (`[a-z]+(?: [a-z]+)*`). The ignore list
(`kind:sha8` items, space-separated) writes a multi-word kind with underscores: `vault_listed:<sha8>`.

### Security — *the backfill child gets the Postgres DSN in its environment, not in argv*

- **`POST /backfill-age` no longer passes `--dsn <DSN>` to `mempalace.backfill_age`.** argv is readable by every local user through `/proc/<pid>/cmdline` and `ps`, and the DSN carries the database password. The child now gets it as `MEMPALACE_POSTGRES_DSN` in its environment.
  - **Environment:** the DSN moves from argv to the child's environment. The child's environment is otherwise unchanged from before: it inherits the daemon's, which a process of the same user can read anyway, so deployment settings such as libpq's `PG*` variables, a service and OpenSSL's `SSL_CERT_FILE` / `SSL_CERT_DIR` reach it as before. `PYTHON*` import control is neutralised by `-I`. The daemon's own `os.environ` is untouched. The probe gets the same environment without the DSN.
  - **Isolated mode:** the child runs as `python -I -m mempalace.backfill_age`. The daemon runs from its checkout, and a plain `-m` would put that directory first on `sys.path`.
  - **Version probe:** the route asks a probe child, started with the same interpreter, `-I` and environment (minus the DSN), whether its `mempalace.backfill_age` exposes `DSN_ENV`. So the probe and the backfill import the same module, and an upgraded mempalace is seen without a daemon restart. Any probe failure gives a 503 and starts nothing: a launch error, a missing or different marker, a raising lookup, an import error, a crash, a timeout (the probe is killed and reaped), or stdout that is not exactly one JSON object (any non-whitespace output besides the JSON object fails it). The probe is killed if still running and always awaited, including when the request is cancelled mid-probe. The route never falls back to the argv form. The probe's stderr is discarded and only the failure's kind is logged.
  - **What is guaranteed:** the DSN is not in the child's argv. Keeping it out of the child's output is the child's job: `mempalace.backfill_age` prints only an exception's class name (and a psycopg SQLSTATE) on failure, never its text.
  - **Defense in depth, best-effort:** child output (stdout and stderr), the spawn error and the status handler's own enrichment warning get exact replacement of the DSN and its password before they are stored or logged. If the status enrichment fails before a DSN is known (the config lookup itself), only the exception's class is logged. Best-effort: whole-DSN and password replacement, with no guarantee for transformed spellings. The password is found by libpq's rules: the URI userinfo up to the first `@` (never past a `/`), every query `password=` read after the userinfo (key percent-decoded), and a key/value `password=` from a libpq-style tokenizer (a keyword may follow a quoted value directly; quoted or bare values, backslash escapes). Each is replaced raw, percent-decoded and unescaped. There is no partial matching, so a fragment of the password is not caught; library log records from the child are not covered.
  - **Not covered:** a mempalace changed between the probe and the spawn; a process of the same user reading the DSN from the child's environment, as it can read the daemon's own.
  - Operator scripts that take `--dsn` by hand (`scripts/bench_window.py`, `scripts/canonical_migration.py`) are unchanged.
- Tests: `tests/test_backfill_dsn_not_in_argv.py` has 33 tests.
  - **Route, with a stand-in child:** a fake DSN reaches the route through the config, not the daemon's environment. The stand-in prints each argv element hex-encoded, so the check reads what the child received rather than what survived relay replacement. The tests check, with a percent-encoded password so the decoded spelling is distinct, that no argv element holds the DSN or its password (raw or decoded, as an element or inside one), that the child runs with `-I`, that the child's DSN matches (a SHA-256, never the value), that the child's exec-time environment equals the daemon's plus `MEMPALACE_POSTGRES_DSN` with nothing dropped while `os.environ` is unchanged, that `PGSSLMODE`, `PGSSLROOTCERT=system`, `SSL_CERT_FILE`, `SSL_CERT_DIR`, `PGSERVICE` and `PGSERVICEFILE` each arrive with their values, that the probe gets the daemon's environment without the DSN, and that a refusal starts nothing.
  - **`-I`, end to end through the route with a real interpreter:** a `PYTHONPATH` holding a shadow `mempalace` and a `PYTHONSTARTUP` script in the daemon's environment have no effect (the probe says yes, the child runs the installed package, the startup script never runs).
  - **Redaction:** stand-in children print the DSN, its raw password and its percent-decoded password to stdout and stderr, exit 3, or hang until killed. The state, `/backfill-age/status` and the logs show `[REDACTED]` and no secret, as does a spawn failure that quotes the DSN.
  - **Password spellings, by libpq's rules:** a query-string password in the status warning; repeated query passwords; a percent-encoded query key; the userinfo ending at the first `@`; a key/value password with an escaped space; a key/value password straight after a quoted value; a query password after a `?` in the userinfo; libpq's own parser as the oracle for 10 DSN shapes (skips without psycopg); a fragment of the password is left alone.
  - **Probe, against a real interpreter** from a throwaway virtualenv holding a fake `mempalace`: the marker present, missing, different or raising; an import error quoting a fake password (no secret logged); non-JSON output. A `mempalace` package in the working directory shadows neither the probe nor the child. Output printed before the JSON is a refusal. End to end, each failing marker gives a 503 with no spawn, the probe's own warning in the log, and no secret in the detail or logs; so do a probe that hangs past a short timeout (refused within 3 s; an instrumented stand-in shows kill() called and wait() awaited, and a real process is reaped), a probe that cannot be launched (an OSError or a RuntimeError quoting the DSN; checked after yielding to the loop with the spawn patch still active), and a request cancelled mid-probe (the probe killed and awaited, the lock released, nothing started). A config lookup that raises with the password in its message logs only its class.

### Fixed — *a backfill child runs at mine-child priority: idle I/O class, niceness +10 (capped at 19)*

- **`POST /backfill-age` now starts `mempalace.backfill_age` through `main._low_priority`**, the same wrapper every `/mine` and drain-mine child already gets. Before, it was the one mine-like spawn outside it and ran at the daemon's own I/O priority. `PALACE_MINE_LOW_PRIORITY=0` turns it off for the backfill too.
  - The daemon process itself is not lowered, so `/search` keeps the unit's priority.
  - The environment is unchanged: the backfill child keeps the daemon's own environment plus the DSN (above). The mine children's allowlist (`main._mine_child_env`) is deliberately not applied to it, because an allowlist drops TLS settings.
- Tests: `tests/test_backfill_low_priority.py` starts a real child through the route handler. A stand-in prints its own I/O class, niceness and a few chosen environment names. The tests check that the child is idle and its niceness is the parent's +10 (capped at 19), that the parent's class and niceness, both read before the spawn, are unchanged, that the child keeps names an allowlist would drop, and that the switch turns the priority off.

### Added — *the tail a session wrote after its last hook reaches the palace (Flow b459078a)*

- **Why.** A session on another host mines its transcript on every Stop hook, but the daemon mines the copy that has synced so far. Bytes that arrive after the last Stop were never queued again. Measured on the production palace host on 2026-12-16: 53 of 564 mined transcripts had grown since their last mine and been quiet for 15 min or more, 7.5 MB in all. The median was 690 bytes each, which is the session's last turn.
- **A periodic pass, off by default** (`PALACE_REMINE_TAIL=1` turns it on). Every `PALACE_REMINE_INTERVAL_S` (600 s) it reads the daemon's witness map. It does not walk the tree. It picks the transcripts whose size, mtime or inode no longer match what their last mine read and that have had no write for `PALACE_REMINE_QUIET_S` (1800 s). The mtime is the source host's, because sync keeps it, so a late tail is eligible as soon as it lands.
- **It queues, it never mines.** At most `PALACE_REMINE_MAX_FILES` (5) files and `PALACE_REMINE_MAX_BYTES` (256 MiB) of file size go to the pending-mines queue in one pass, at priority 3, behind every hook entry; the escape after 5 deferrals still applies. The drain mines them under all of its own rules: one mine at a time, the re-mine cooldown, the miner's cap, the pause switches and the witness update. The pass skips a round while hook mines are queued or the drain is running.
- **The gates a hook mine would meet are checked again at queue time:** the transcript suffix, an absolute path with no traversal, at least 100 bytes, not a symlink, and `_mineable_path_problem` for the mode. Being mined once is not enough, because rules can change after the mine.
- **The witness records more.** The drain now stores the request's `wing`, `extract` and `tunnels`, and the file's inode, in each witness. While the pass is on, the unchanged check also compares the inode when one is recorded, so a file renamed into place with the same size and mtime is mined, not skipped. Off, the check is unchanged: size and mtime only. A witness written before this change takes its wing from its drawers, but only when every drawer of that file is in one wing. Otherwise it is skipped and counted as `no_wing` or `wing_ambiguous`.
- **A shrunk or replaced file** is queued once. The miner's reconcile deletes the drawers the new read no longer produces. The witness then matches, and a 1 h backoff keeps a failing file from being queued every pass.
- **`GET /mine/status` gains `remine`:** the last pass's counts and its skip reasons, with no paths.
- **The byte budget is not a hard cap.** When the first eligible file alone is larger than `PALACE_REMINE_MAX_BYTES`, it goes in a pass of its own: one oversized file can exceed the pass budget (the miner's own size cap still applies to it). The pass after it goes on from that file, so the files behind it are not starved.
- **After the CodeRabbit review (pd#403, review 6428723961):**
  - only one regular file is a target; a witnessed transcript that became a directory, or anything other than a file, is counted `excluded`. The drain refuses a re-mine entry that is no longer one regular file, so a re-mine never becomes a directory mine;
  - a request someone made always beats the pass's inferred one for the same target: a hook line replaces a re-mine entry the drain already holds, and a newer re-mine line never supersedes a queued hook line, also when both arrive in one claim boundary. The witness also keeps the request's `limit`, and the re-mine entry carries it;
  - the legacy-wing lookup is asked on every pass, never cached (a cached failure kept a tail out until a restart; a cached wing could outlive a move of its drawers). The selection holds one read slot, so `_exclusive_palace` never runs while a lookup does;
  - a failed mine starts its 1 h backoff at the failure, not at queue time;
  - entries written before an append failure are still held and drained;
  - `remine.skipped_reason` is a fixed code (`paused: disk_floor`, `paused: mining_paused`, `paused: rebuild`, `queue busy`), never a reason's text, which can name a path.
- **Rollback condition.** A daemon from before this change reads a re-mine entry as an ordinary one: it translates the daemon-side path a second time and runs it at hook priority. Before downgrading, set `PALACE_REMINE_TAIL=0` and let the drain empty the queue (`palace-daemon-pending-mines.jsonl` and its `.processing` hold no line with `"origin": "remine"`), or remove those lines from `palace-daemon-pending-mines.jsonl` with the daemon stopped. Where the client path mapping is the identity, a second translation changes nothing.
- Tests: `tests/test_remine_tail.py`, `tests/test_remine_tail_review.py`.

### Fixed — *a fresh install resolves `tokenizers` below 1.0*

- **`requirements.txt` pins `tokenizers<1.0`.** tokenizers 1.0.0 (released 2026-12-15) has no `Tokenizer.enable_truncation`, which chromadb 1.5.9's built-in ONNX embedder calls, so the first CI run that resolved it errored in `tests.test_chromadb_metadata_recovery`. The production venv runs 0.23.1. Lift the pin when chromadb supports tokenizers 1.x.

### Added — *`/search/hybrid` reports its stage timings and can answer within a budget (#284)*

- **Every `/search/hybrid` response carries `timings_ms`** (`hybrid`, `queue`, `compute`, `rerank`, `total`), and the same numbers go to the log (`/search/hybrid timings: …`). A degraded answer carries `fast` in place of `rerank`, and logs `/search/hybrid degraded to bm25-fast: <reason> (…)` instead.
  - `queue` is the wait for a read slot and a tool thread; `compute` is mempalace's embed, vector, BM25, graph and fusion stages as one figure (`_call` stamps them on a per-call `box`). Under a mine drain, that log line says whether the 24 s went to waiting, computing or reranking.
  - Still open on #284: the per-stage split inside mempalace (embed / vector / bm25 / fusion). `include_trace` carries per-source counts, not latencies.
- **Optional `budget_ms` in the body.** If the hybrid leg has not answered by then, or the daemon refuses it as busy (-32003) or timed out (-32001), the route answers from BM25 `/search/fast` with `"degraded": "bm25-fast"` and the reason in `warnings`.
  - The fallback has no vector leg, no graph leg and no rerank. A room-scoped request is filtered by room in the BM25 SQL, before the limit (`bm25_fast`; `/search/fast` itself still takes no room).
  - If the fallback also fails, the route returns 504. Without `budget_ms`, behaviour is unchanged.
  - Past the budget, a hybrid call whose worker is already running is abandoned, not cancelled (`asyncio.shield`): it keeps its read-semaphore slot as a call with no budget would, so a wave of budgeted calls cannot run more hybrid threads than `PALACE_MAX_READ_CONCURRENCY`, and callers without a budget keep queueing behind them. A call still queued for a read slot holds nothing and is cancelled, and so is one whose client goes away while it is queued.

### Added — *CHECK palace-rss-step: a jump in the daemon's memory alerts (#323)*

- **`scripts/checks/rss_step.py`** (`palace-check-rss-step.timer`, every 5 min) reads the daemon's MainPID and its `VmRSS` + `VmSwap`, and compares them with the previous sample from the same pid.
  - **fail** on a step of 2 GiB or more (`PALACE_RSS_STEP_GIB`), or when no daemon process can be read; **warn** at 4 GiB or more (`PALACE_RSS_WARN_GIB`; MemoryHigh is 5G), and for 6 h after a step by the same process.
  - Swap counts: above MemoryHigh, RSS alone falls while the process grows.
  - On 2026-11-04 RSS went 1.19 → 5.38 GB between two samples 5 minutes apart; the only instrument was a hand-run log read after the restart. The other three #323 items shipped in #324 (save lane), #325 (no slow-path fallback) and #326 (stuck-worker log).
- Tests: `RssStep` in `tests/test_palace_checks.py`.

### Changed — *transcript mines read the disk less: idle I/O class, and session manifests re-mined at most every 6 h*

- Measured on familiar, 2026-12-12 09:25: io PSI was at 50-60% while palace-daemon read 30-48 MB/s. Its own threads read 0 B. The reads came from reaped mine children, each re-reading a whole session jsonl: 479 MB for one, 279 MB for another.
- **Mine children run at `ionice -c3`** (idle class), not `-c2 -n7`. `nice -n 10` stays. The daemon's own /search and API reads keep best-effort priority. familiar's disks all run mq-deadline with `prio_aging_expire` 10000 ms, which promotes an idle request after that wait. That mitigates starvation but does not bound how long a mine takes, and another scheduler may ignore the class. `PALACE_MINE_LOW_PRIORITY=0` still turns the prefix off.
- **Session mode has its own re-mine interval.** `PALACE_MINE_SESSION_MIN_INTERVAL_S` defaults to 21600 (6 h); 0 turns it off. A non-numeric, infinite or NaN value falls back to the default, in both settings. Each Stop queues a transcript in both convos and session modes, and the session pass re-read the whole file about 40 s after the convos pass, just to rewrite one manifest drawer. That was half the transcript reads. Convos keeps `PALACE_MINE_MIN_INTERVAL_S` (1800). This throttles session re-mines to at most one per interval. It is not a freshness bound: queue backlog and mine time add to the lag. A deferred entry stays queued. A search on 2026-12-12 found no code that reads a manifest's `ended_at` as liveness.

### Added — *`palace-share-mine.timer`: transcripts that reach the palace host only through the fleet share*

- `scripts/mine_share.py` walks `<share>/<host>/<encoded launch dir>/<id>.jsonl` (default `/srv/fleet/transcripts`) and posts to `/mine` each settled, top-level transcript whose id has no copy under the palace host's own `~/.claude/projects`.
  - One file per POST, convos mode, blocking, under the wing the Stop hook would give it (`hook._launch_wing`: one rule, one copy).
  - The POST is `mine_source.post_body`, now shared: the key read quietly, loopback only, no proxy, no redirect.
  - Output guarantee for both clients: every line goes out through `say()`, which redacts the final text, and `post_body` sends only a token-shaped key (20+ of `[A-Za-z0-9_-]`), which makes that redaction complete. The reasoning is in `mine_source.py`, and a randomised test checks it.
  - Skipped: `~/.cache` probe launches, subagent transcripts, symlinks, Syncthing conflict copies, and files changed in the last hour.
  - A file mined with rc 0 is recorded by size and mtime (state 0600 in the unit's `StateDirectory`) and not posted again until it changes.
- **Conflict copies are not sessions.** Measured 2026-12-10: the 5 files that looked share-only were `<id>.sync-conflict-*.jsonl` copies of one session already mined. 32 of their 45,754 records were missing from its main transcript; mining them would have re-filed the whole session five times. With them skipped, the share held no transcript the palace host lacks. The timer is the guard for the day a host's sync stops covering `~/.claude`.
- Install on the palace host: `install -m 0644 scripts/systemd/palace-share-mine.{service,timer} ~/.config/systemd/user/`, then `systemctl --user daemon-reload && systemctl --user enable --now palace-share-mine.timer`.

### Changed — *CHECK palace-nvme-endurance follows the replaced drive*

- familiar's root NVMe was replaced on 2026-12-04 (the worn KXG50ZNV256G, 95 % used, by a KINGSTON SNV3S1000G, 0 % used). `MODEL` names the new drive; the old model now fails closed like any other. The write counter restarts lower, so the check's epoch rule starts a new history on its own.

### Changed — *judged-parent indexes; the install script's show diff stops reporting noise*

- **Indexes:** `mempalace_drawers` gets `((metadata->>'parent_drawer_id'))` and `((metadata->>'parent_entry_id'))` (2026-11-21, 10 MB each).
  - The search path's judged-parent lookup walked the primary key over all 1.5 M rows for missing ids, until the 30 s timeout cancelled it: 104 cancellations in 24 h.
  - A search that hit both keys waited 64.7 s. Afterwards: 2.3 s.
  - Run-book: `docs/ops/mempalace-drawers-parent-id-indexes.md`.
  - New rule there: **every expression index is followed by ANALYZE on its table, then the plan check.** Without statistics, the planner kept the primary-key walk.
- **`install_daemon_unit.py` show diff:** the 11-21 deploy exited 3 on differences that weren't changes. The diff now:
  - compares dependency lists (After, Requires, …) as sets, since a reload reorders them;
  - compares Exec* commands by path, argv and flags, without the last run's pid, times and status, which a reload resets;
  - keeps every value of a key that `systemctl show` repeats (one ExecStartPre line per command). Before, only the last one was compared.
  - On the real 11-21 files it now reports `Environment` alone.

### Fixed — *the shipped unit is the installed unit: drop-ins folded in, and a CHECK for drift*

- **`palace-daemon.service` now carries the settings that lived only in the palace host's drop-ins,** with the values that were in force:
  - `MemoryHigh=5G`, `MemoryMax=6G`, `MemorySwapMax=3G`, `OOMPolicy=continue` and `RequiresMountsFor=/home/jp/Projects`.
  - A stale comment about a 2 G cap is gone.
  - On 2026-11-21 the installed unit was a May copy under seven drop-ins plus two `systemctl set-property` overrides. #345's watchdog had to ship as an eighth drop-in, and the installed unit lacked the repo's `PALACE_RERANK_MODEL` pin (equal to the code default, so ranking was unaffected).
- **`CHECK palace-unit-drift`** (`scripts/checks/unit_drift.py`, a daily user timer) compares the installed unit file with this repo's byte for byte, names any drop-in loaded on top, and flags a pending daemon-reload.
  - Its first run on the old install: `fail · … differs from the repo's in 61 line(s); 9 drop-in(s) on top`.
- **`scripts/systemd/install_daemon_unit.py`** installs the repo unit. It moves every drop-in, from both drop-in directories, into a dated backup with a manifest, then runs `daemon-reload` only, never a restart.
  - It diffs `systemctl show` before and after and exits 3 on any effective change. `Environment` counts as one unless named with `--expect`.
  - If the reload fails, it restores from the backup and exits 5. A rerun runs a pending reload.
  - It writes through a private temp file. Each backup directory gets a unique name, and a missing unit is recorded as `absent`.
  - It refuses a symlinked unit or drop-in, and an `--expect` key other than `Environment`.
  - `--restore <dir>` checks every backup copy against its manifest sha256, and every conflict, before changing anything, then puts everything back, removes an `absent` unit, and reloads once. It is safe to rerun.
- **Install run-book:** `docs/ops/palace-daemon-unit.md` covers the backup, the `systemctl show` diff, no drop-ins, and no `set-property`.
  - `set-property` writes under `/etc/systemd/system.control/`, and the check names those overrides separately.
- Tests: `FoldedDropIns` in `tests/test_service_unit.py` and `UnitDrift` in `tests/test_palace_checks.py`.

### Changed — *mempalace_drawers gets a (wing, id) index for the wing-only page*

- **The index:** `CREATE INDEX CONCURRENTLY mempalace_drawers_wing_id_idx ON mempalace_drawers (wing, id)`, built 2026-11-21 in 1 min (125 MB). It serves `WHERE wing = $1 AND id > $2 ORDER BY id LIMIT n`, which the 11-18 (wing, room, id) index can't.
  - That shape had 34 statement-timeout cancellations in 48 h, all in busy hours.
  - A deep page now reads about 1,000 buffers in 2–6 ms. Without the index it read up to 15,465 buffers and took up to 456 ms.
  - Run-book: `docs/ops/mempalace-drawers-wing-id-index.md`.
- **`docs/ops/manual-vacuum.md`:** an idle I/O class set with `ionice` only works when the disk's scheduler honours priority classes. On `none`, `ionice -p` reads back `idle`, but nothing enforces it. On 2026-11-21 the palace database's disk used `none`.

### Added — *a manual VACUUM the role's 30 s statement_timeout cannot cancel*

- **Run-book:** `docs/ops/manual-vacuum.md`. A hand-run `VACUUM`, `REINDEX` or index build first runs `SET statement_timeout = 0`, for that session only and never through `ALTER ROLE`. It reads the setting back, and it runs the postgres backend at idle I/O.
  - The page also covers reading bloat when the stats have been reset: `n_live_tup` reads 0, so use `reltuples`.
  - Why: on 2026-11-21, five of seven VACUUMs in a plain session were cancelled at 30 s. Rerun with the timeout lifted, the drawers table took 63 min.
- **`scripts/checks/palace_vacuum.py`** writes `CHECK palace-vacuum`. It runs on demand, with no timer.
  - It sets the timeout and confirms it reads `0` with `SHOW statement_timeout` before any VACUUM. Names that aren't plain `schema.table` are refused.
  - The line is `warn` if a table still has autovacuum off.
  - It replaces the 2026-11-17 one-shot, which lived outside the repo.

### Fixed — *the unit arms the hang watchdog*

- **Watchdog:** `palace-daemon.service` sets `WatchdogSec=180` and `NotifyAccess=main`.
  - `sd_watchdog.watchdog_loop` has pinged `WATCHDOG=1` (after the collection probe on the fast executor) since #101.
  - The unit never set `WatchdogSec`, though, and `Type=simple` drops notifications without `NotifyAccess`, so a hung daemon stayed "active".
  - On 2026-11-19 it stayed hung for 7 h.
- **Restart storms end:** `StartLimitBurst=5` in `StartLimitIntervalSec=14400` (4 h); every kind of storm ends with the unit failed.
  - A hang while running: each cycle is 190 s (`WatchdogSec` 180 + `RestartSec=10`), so it stops after about 16 min.
  - A hang during startup: each cycle is 790 s (the 600 s startup feed + 190 s), so it stops after about 66 min.
  - A hang mid-rebuild: each cycle is 1990 s (the 1800 s rebuild stall budget + 190 s), so it stops after about 166 min.
  - The longest possible cycle spends both feeds in one activation: 600 + 1800 + a 60 s tick + 190 = 2650 s. Five of them are about 3.7 h, inside the window.
  - A unit test asserts five of that sum (from `sd_watchdog.FEED_BOUNDS_S`) fit in the window.
- **What feeds it:**
  - Normally, the daemon's own loopback `GET /health` answering (200, or 503 while Postgres is down).
  - During a `mode=rebuild` repair, a line printed by the rebuild within `PALACE_REBUILD_STALL_S` (default and maximum 1800 s) and a loopback `GET /repair/status` answering. A rebuild that goes silent is ended, where before it pinged forever. Missing or malformed progress counts as silent since the rebuild began.
  - During startup, a plain thread that a blocking lifespan step cannot starve. It feeds for at most 600 s; a cold start measures 3–8 s.
- `tests/test_service_unit.py` reads the shipped unit: the watchdog is armed, notifications reach systemd, and restart follows an abort.
- **Not in this change: a malloc arena cap.**
  - 12 h after a restart at 381 MB, the daemon held 6.8 GB of anonymous memory (RSS + swap), 4.8 GB of it in 131 glibc per-thread 64 MB arenas.
  - `MALLOC_ARENA_MAX=2` was measured on 8 threads × 15 searches, four arms per setting. It lowered RSS by about 9%.
  - Its throughput spread within a setting (0.6–0.7/s) was wider than the gap between settings, so the benchmark could not rule out a hot-path cost.
  - The memory growth is its own row, with `MALLOC_ARENA_MAX=8`, a `malloc_trim(0)` after each index build, and jemalloc as candidates.

### Added: *CHECK palace-backup*

- `scripts/checks/palace_backup.py`, with units `palace-check-palace-backup.{service,timer}` (daily 03:10) and `palace-check-palace-backup-integrity.{service,timer}` (Sunday 03:40).
  - Daily it reads the newest nightly database dump: its age, its size, the change from the dump before, how many are kept, and the dump unit's last result and timer.
  - Weekly it decompresses the newest dump end to end and requires pg_dump's closing line.
- The dump had no CHECK line before (Flow f1f8d214).
- `PALACE_BACKUP_DIR` goes in `~/.config/palace-checks/env`.

### Changed — *mempalace_drawers gets a (wing, room, id) index: the 45 s room page now takes 0.15 s*

The wing/room page query (`WHERE wing = $1 AND room = $2 ORDER BY id LIMIT n`) walked the primary key and
filtered row by row. On an 84,629-drawer room it took 45.4 s, past the role's 30 s statement timeout. On
2026-11-18 at 23:05, `CREATE INDEX CONCURRENTLY mempalace_drawers_wing_room_id_idx ON mempalace_drawers (wing,
room, id)` was built in 1 min (141 MB), load-guarded, with the building backend in the idle I/O class.

The same page now takes 4.5 ms warm and 146 ms cold. Timeouts of that shape went from 73 in the 48 h before the
build to 0 in the 12 h after. Rollback is `DROP INDEX CONCURRENTLY`. Runbook, measurements and the shape that is
still not covered (paging by wing alone): docs/ops/mempalace-drawers-wing-room-id-index.md.

### Changed — *upstream rboarescu/palace-daemon is archived; this fork is canonical*

Upstream's README marks it **archived on 2026-09-05** ("superseded by upstream MemPalace… kept for reference only;
final tag `v1.8.2-final`"). Its last 44 commits fall into three groups:
- our own PRs, upstreamed from this fork (#7–#14 and #16–#18, by jphein);
- ChromaDB/HNSW workarounds that don't apply to this fork's postgres backend;
- an unrelated TV feature.
The backend-independent fixes are already here: constant-time auth (`hmac`), detached Stop/PreCompact hooks
(`setsid`), and the `tool_result` filter.

A trial merge gave 16 conflicted files (33 hunks in `main.py` alone), for no functional gain. So upstream/main
(4c473c8) is recorded as merged with `git merge -s ours`: upstream's history becomes an ancestor and **this tree
is unchanged**. If upstream ever revives, revert that merge commit and merge for real.

### Changed — *mempalace-db on PG 16.15, port 5433 bound to loopback only*

`mempalace-db:0.2` (#310) is now live: PostgreSQL 16.10 → 16.15, pgvector 0.8.7, AGE 1.6.0. Port 5433 is bound to
`127.0.0.1` and `[::1]` only. Docker's port publishing bypassed ufw, so postgres had been reachable from the LAN.
A 6.5 h conntrack sample found no LAN client apart from a test connection. Runbook, before/after table and
rollback: docs/ops/mempalace-db-0.2-and-loopback.md.

### Changed — *a transcript is re-mined at most every 30 min*

On familiar on 2026-10-21 the drainer spawned 381 mines in 13 h. 45 of them were of one
33,443-chunk transcript, some only 20–30 s apart. Each re-mine refreshes every chunk's metadata
with a non-HOT UPDATE that writes all eight drawer indexes, HNSW included (mempalace#575).
Measured that afternoon, that was most of the NVMe read and WAL load.

A `convos`/`session` target mined successfully less than `PALACE_MINE_MIN_INTERVAL_S` ago
(default 1800) is now requeued instead of mined:
- it isn't dropped, so the newest exchanges land at most one interval late;
- `projects` mines (memory dirs) are never deferred;
- a success records `mined_at` beside the witness;
- `0` turns it off;
- the deferral log is limited to one line per target per 10 min.

The suite runs with it off (`tests/__init__.py`), and `tests/test_drain_remine_debounce.py`
covers it. This is the bandage; the fix at the source is mempalace#575.

### Added — *mining waits for disk space*

On familiar on 2026-10-21 02:50, root was at 95% with 13 GB free, and the files
growing were the palace DB's (a mine was running). Below `PALACE_MINE_MIN_FREE_GB`
(default 8) free on `PALACE_MINE_FREE_PATH` (default `/var/lib/mempalace-db`,
falling back to `/`):
- the drain requeues each entry instead of spawning it. Entries aren't
  quarantined, and they run once space is freed. One warning per 5 min.
- a blocking `POST /mine` returns `skipped` with the reason. Background (hook)
  mines are still queued.
- the watcher's auto-mine skips the tick.

A mine already running finishes. A floor of `0` turns the check off. The suite
runs with it off (`tests/__init__.py`), and `tests/test_mine_disk_floor.py`
covers it.

### Changed — *spawned mines run at low I/O and CPU priority*

Found on familiar 2026-10-20 22:40: a drain mine of a 20,569-chunk transcript ran
while the NVMe was 80–90% busy, and realm.db on the same disk held a write lock
for 16.7 s (realmwatch-e5). All three mine spawn sites (drain replay, startup
auto-mine, `/mine`) now prefix the argv with `ionice -c2 -n7 nice -n 10`. Both
tools exec the command, so the tracked pid is still the mine's. Most of a
mine's I/O happens inside postgres, which this doesn't reach; it covers the
mine's own reads, writes and embedding CPU. `PALACE_MINE_LOW_PRIORITY=0` turns
it off, and a missing tool is skipped. The suite runs with it off
(`tests/__init__.py`) because many tests read the target from a fixed argv
position; `tests/test_mine_low_priority.py` covers the prefix.

### Fixed — *#299: `GET /stats` reached `tool_kg_stats` through `_call`, bypassing the fast intercept*

Found on the deployed daemon 2026-09-18 (1d9e351e, `/health` 1.0 s, `/status/fast`
0.34 s): `GET /stats` did not answer within 30 s under mine load. py-spy showed six
`palace-tool_N` threads parked in `knowledge_graph_age.stats` via
`mcp_server.tool_kg_stats`, reached through `handle_request` directly — the day's
six `mempalace stats` / `GET /stats` probes. #287's intercept lived only in the
`/mcp` HTTP handler; `/stats` fans out three **internal** `_call`s and `/graph`
one, and `_call` went straight to the tool executor. #286's mechanism, second door.
#287 held — `/health`, `/status/fast` and the watchdog were unaffected and the pool
stayed bounded — so the blast radius was "stats hangs", not an outage.

**Fixed in `_call`, not in `handle_request`.** `handle_request` is upstream
mempalace code and the fast payloads are daemon SQL; `_call` is the lowest
daemon-side point every internal tool call passes through, so the intercept there
covers `/stats`, `/graph` and any future caller. The `/mcp` handler's inline rule and
runner are factored into `_fast_intercept_fn` (the ONE eligibility rule, #286's
"regardless of arguments" included) and `_run_fast_intercept` (off-loop run, cold/
cached log line, #108 db-error recording, fall-through on failure), and both doors
use them — so the HTTP door and the internal door cannot disagree about which tools
are answered from SQL. The intercept runs BEFORE `_sem_for`, the in-flight ceiling
and the tool executor: none of them is needed for a SQL count, and all of them are
what a parked `tool_kg_stats` exhausts. The log line now names its door
(`/mcp fast path:` / `_call fast path:`).

`tests/test_stats_intercept.py` (13) models `handle_request` as parked on the KG
lock for the two interceptable tools and asserts on which code RUNS, never on wall
clock: `/stats` completes and `handle_request` is handed `mempalace_graph_stats`
only (the py-spy assertion at the seam); `/graph`'s exact `kg_stats` request is
intercepted; arguments do not send `kg_stats` to the lock from the internal door
either; `/mcp` and `/stats` return the same payload; failure falls through; the flag
off means slow path for all; an intercepted call takes no in-flight slot and logs
no `slow path` line. Four AST tests close the door for good: every
`handle_request` site in the repo is `_call` or a `ping`, `_call` consults the rule
before the semaphore, `mcp_proxy` uses the same rule, and the tool→payload table
exists in exactly one place. On the unmodified base the five behavioural tests time
out and the AST tests fail for the missing rule.

### Fixed — *#293: drain priority was per-pass, so a small mine waited a full pass*

#261 sorts `projects`-mode entries first, but only when a batch is claimed, and a
pass is serial and non-preemptible. Measured on the deployed daemon 2026-09-18:

| | |
|---|---|
| `.processing` claimed | 05:35:52 — 20 entries (projects 1 · convos 11 · session 8) |
| 7 `docs/specs` mines POSTed | 07:12–07:17 → **1h37m after the claim** |
| those entries in flight | **0** |
| live queue | 178 → 181 in ~37 min (growing) |
| one transcript mine | ≥ 427 s, still running |
| one pass (20 serial) | **≥ 2.2 h** — a floor, not a mean |

The claim is now a **bounded rolling priority queue**: after each mine, newly
queued entries are merged into the remaining claim, re-sorted, and the best
`cap − mines_consumed` kept. A priority-1 arrival waits **at most one mine**.

**Absorb by replacement, never by addition.** A boundary may swap a not-yet-run
entry for a better arrival; it may never grow the pass. #261's cap still bounds a
pass, and that has its own test rather than being assumed — if a boundary could
add, "at most one pass" would become unbounded.

**Deferrals are written once, at the end of the pass.** Writing them at the
boundary looked equivalent and was not: a deferred entry is re-absorbed by the
next boundary and re-deferred at every one after, so its `drain_deferrals`
counter climbs several times within a single pass and it reaches #261's escape
threshold — at which point the backlog outranks the very `projects` mines this
change exists to promote. #260's own tests caught it.

**Holding them in memory is only safe if the disk holds them too.** The first
cut said `.processing` carried the held deferrals and did not: each boundary
rewrote it to the remainder plus *that boundary's* displaced, so the initial
over-cap set and every earlier boundary's displaced existed only in a Python
list until pass end. Review reproduced it — cap 2, six queued, a
`CancelledError` during mine 2 (what a systemd stop is): **four of five lost on
the head, zero on the base.** On the deployed daemon that is 26–160
already-202'd mines gone on any restart inside a ≥ 2.2 h pass, and
`/mine/status` under-reporting by that many for the whole pass. `.processing`
is now rewritten at every boundary — the budget-exhausted one included — to the
remainder **plus everything the pass holds**, so a restart recovers all of it
(#244). Consequently `processing` in `/mine/status` legitimately **exceeds the
cap** mid-pass: it is the remainder plus every deferral the pass will write
back. The test that let this through asserted only "never lists a completed
mine" — a check built to catch WRONG is blind to MISSING. It is now two-sided:
`{pending} ∪ {.processing} == {not yet run}` at every boundary, plus a
cancel-mid-pass test with `LOST == ∅` that is green on the base.

**The rename never protected an append that was already open.** `/mine`
appends from a worker thread; a thread that opened `pending` before the
boundary's rename and wrote after the read+remove lost its line — reproduced by
deterministic interleaving. The base ran that window once per pass; the
rolling claim runs it `cap` times per pass. One `flock` (`pending.lock`) is
now shared by the appender and both renames; a boundary waits for an in-flight
append instead of orphaning it. Held for microseconds.

Two smaller hardenings from the same review: valid JSON that is not an object
(`42`, `null`, `[]`) is skipped at a boundary instead of raising inside the
merge after the merge file was already removed (which discarded every valid
arrival with it), and quarantined at pass start instead of ending the pass
with `.processing` in place (which recovery re-queued, stalling the drainer on
the same line forever).

`/mine/status` gains `last_boundary_merge_at`, `arrivals_absorbed_this_pass`
and `arrivals_absorbed_last_pass`, so the mechanism is visible without reading
code. Two counters, not one: the drainer loops back-to-back on a never-empty
queue, so a single counter zeroed at pass start only ever read "this pass so
far" and a finished pass's total was never observable. `last` is a snapshot
taken when the pass ends.

Measured: the boundary merge costs **2.5–3.6 ms** with a 500-line pending file
and 20 owned entries — against a transcript mine's ≥ 427 s floor, i.e. ~0.0008%
of one mine.

`tests/test_drain_rolling_claim.py` (16) asserts the **order of targets handed to
the mine runner**, never timing. On the unmodified base the headline test fails
with the arrival never running at all — `['/d0','/d1','/d2','/d3','/d4','/d5']`
— which is the reported symptom exactly.

**Out of scope, deliberately:** de-duplicating transcript re-mines (#414), a
separate small-mode lane, and shrinking the batch. This fixes **latency**, not
throughput — the queue still grows faster than it drains.

### Performance — *#290: `mempalace_kg_stats` cost ~9.6 s in a "sub-millisecond" fast path*

The fast intercept ran three exact `count(*)` queries over the AGE backing
tables. Measured on the live palace 2026-09-18 (read-only):

| query | time | rows |
|---|---:|---:|
| `count(*) "Entity"` | 40.7 ms | 1,461,223 |
| `count(*) "RELATION"` | 247.5 ms | 2,060,900 |
| **`count(*) "MENTIONS"`** | **27,622 ms** | **51,539,744** |
| `EXISTS "MENTIONS"` | **0.5 ms** | — |

**The MENTIONS count was the entire cost, and the payload never returns it.** It
is used for one thing: deciding whether `"MENTIONS"` belongs in
`relationship_types`. `read_kg_postgres_stats(exact_mentions=False)` answers that
with `EXISTS` and omits the `mentions` key — omitted rather than zeroed, so a
consumer that needs the number (`/ontology` asserts it) raises instead of reading
a wrong one. The default is unchanged for every existing caller.

That count also exceeds the 30 s `statement_timeout` under load, and the failure
is swallowed inside `read_kg_postgres_stats` — so the call could return with
**all three counts lost** and only a root-logger warning to show for it (one of
the 19 sites in #292, invisible in the daemon's own stream).

On top of the cheap query, a **TTL cache behind a single-flight lock**
(`PALACE_KG_STATS_TTL`, default 120 s, `0` disables): a repeat call is free and N
concurrent cold callers cost **one** query, verified by counting at the seam with
8 threads rather than inferring from wall clock. **Exactness is preserved** — the
cache stores the real counts. `pg_class.reltuples` was #290's other suggestion and
is deliberately not used: the cold query was made cheap instead, so there is
nothing to trade accuracy for.

`/mcp` now logs which path it took — `"/mcp fast path: tool=… cold|cached in N ms"`.
#290's complaint was that the journal carried only `/mcp slow path:` lines, so an
intercepted-but-slow call was indistinguishable from one never intercepted.

`tests/test_kg_stats_cache.py` (10) drives the producer and the consumer
together: the SQL actually issued on both paths, the cache and its single flight,
and the real `/mcp` route for the envelope *and* the log line. All four guards are
mutation-verified. The copy guard initially **survived** its mutant — the test
poked the cold result, which is already a copy — and was rewritten to poke what a
*cached* read returned.

Three existing suites now reset the cache in `setUp`: it is process-global, so a
payload cached by an earlier test stayed warm and their patched payloads were
never consulted.

**Only successful payloads are cached — and a failed count no longer produces a
payload at all.** Removing the 27.6 s trigger did not remove the mechanism:
`read_kg_postgres_stats` caught a count failure, logged to the **root** logger,
and fell through to build a result from the initialised zeros. A
`statement_timeout` therefore returned `entities: 10, triples: 0, mentions: 0` —
indistinguishable from a real graph that looks like that — and once cached, that
was served for the whole TTL.

It returns **`None`** now, which is already this function's signal for "could not
answer": the fast intercept raises, `/mcp` falls to the slow path, `/graph` falls
back to the MCP-derived payload. **Partial truth is deliberately no longer
preserved** — the old result had no way to say which of its counts were real, and
a confident wrong number is worse than an honest gap. A raised failure also
**invalidates** a previously cached success rather than hiding behind it, and a
genuinely empty graph (zeros with no failure) remains a valid cacheable answer —
that is the negative control.

The count failure now logs on `palace-daemon.kg_reader` instead of the root
logger, so it is visible in the daemon's own stream. That is one of #292's 19
sites, routed here because #290 requires the failure to surface; the other 14 in
this file remain #292's.

### Fixed — *#289: two warnings wrote to the root logger, not the daemon's*

The daemon logs through `palace-daemon` (`main._log`) and `palace-daemon.rooms`
(`rooms._log`). Two sites still called `logging.warning(...)` on the **root**
logger: `main.py`'s "POST /mine produced no output" and `rooms.py`'s
`canonical_rooms` fallback — the sole signal that room validation has silently
stopped validating. #288 fixed the sibling at `rooms.present_rooms`; these are
the two that remained, and `rooms.py` already had `_log` at module scope, so
both were one line each.

Nothing was lost: with no root handler these fall to `lastResort` → stderr →
the journal under systemd. But they bypass the daemon's handlers and formatter
and are **absent from the stream anyone greps for daemon messages**, which is
where you look when room validation has quietly degraded.

`tests/test_daemon_logger_routing.py` (5 tests) attaches a capture to
`palace-daemon` **only** and drives each warning through its real path — the
rooms fallback with the backend forced to postgres and `psycopg2.connect`
raising, and `POST /mine` through the real handler with an empty-output
subprocess, mirroring `test_mine_tunnels_flag.py`.

The negative control is the load-bearing half: one test asserts a **root**
`logging.warning` does **not** reach that handler. A capture that sees
everything would make "the record arrived" true wherever it was logged, and
every other assertion here would be vacuous. Mutation-verified in both
directions — reverting either site to `logging.warning` turns exactly its own
assertion red and no other.

Records are matched by message content, never by line number: #289 cites
`main.py:3631`, and the fix moves it.

### Fixed — *#285: a `room` filter may name any room that EXISTS, not only a canonical one*

`GET /list?wing=2g&room=diary` answered **400 "room 'diary' is not in the
canonical set"** while the daemon was serving those very drawers: the same
request without the filter returned 200 with all 50 rows `room=diary`.
Measured against production: **79,889 drawers — 8.6% of 924,568, across 8
non-canonical rooms — were unreachable by room filter**, `diary` alone 38,781
(12,274 of them in `2g`). The refused path was also the cheap one: the 400
came back in 0.011 s while the unfiltered fallback an operator is pushed
toward took 57.6 s for 50 rows.

The cause is structural rather than a wrong constant. `rooms.py` already
splits read from write for **wings** — `normalize_wing_slug` (write) vs
`normalize_wing_filter` (read) — and its docstring explains why a filter and
a write cannot share one rule. **Rooms never got that split.**
`validate_room_or_raise` is the write rule, and `#179` generalized it into
`room_validator_dep` and wired it into the read endpoints, so "only canonical
rooms may be CREATED" started being enforced on reads, where it means "data
that exists may not be read".

`validate_room_filter_or_raise` is the read counterpart: canonical passes, a
room that holds drawers passes, and a room that exists nowhere still raises
400 — which is what the check was built for ("fast-feedback room validation
vs an empty-result silent surprise from a typo"). `room=diaryy` still fails
fast; `room=diary` no longer does. The 400's `valid_rooms` now lists what is
actually queryable rather than the canonical seven, which had been
advertising a list that excluded the largest room in the palace.

Existence is corpus-wide, not per-wing: per-wing would 400
`?wing=2g&room=references` when `2g` merely holds none, turning a legitimate
empty result into an error — the same defect in a new coat.

**Writes are untouched.** `POST /memory` and `PATCH /memory/{id}` keep the
canonical-only rule, which is what stops the non-canonical set from growing,
and a test pins it. `search_models._canon_room` was shared by all four body
models, so loosening that one helper — the tempting one-line fix — would have
opened the write path and converted a read bug into a data-quality bug; the
three search bodies now use `_canon_room_filter` and `MemoryBody` does not.

The lookup (`SELECT DISTINCT room`, 152 ms for 15 rows over 924,568 drawers)
is cached, consulted only on the non-canonical path, and **re-read once on a
miss before refusing** — the present set grows when mempalace's miner writes
straight to postgres, so there is no write hook to invalidate on and any TTL
would be a window in which real data is refused.

It **fails open**: when the corpus cannot be read, the filter passes. The
costs are asymmetric — a false pass returns an empty page, a false refusal
makes existing data unreachable, which is the bug. This is deliberately
unlike `canonical_rooms()`, which falls back to the spec's seven: refusing
when unsure is right for a write guard and wrong for a read filter. For the
same reason the lookup keys on `MEMPALACE_POSTGRES_DSN` alone, as the
daemon's other postgres readers do, rather than on mempalace's
`_config.backend` — that resolves a backend from a palace path and answers
"chroma" in any process lacking the daemon's own environment, which would
have silently deleted the typo protection instead of failing loudly.

### Added — *#474: `POST /mine` `tunnels` field — skip the whole-wing derived-graph rebuild on small targets*

Every projects-mode mine recomputes the wing's derived graph after the drawers
land — topic tunnels, hallways, entity tunnels — however few files changed.
Measured on the palace host: a 31-file (148 KB) memory sweep spent **29+ min of
CPU and 1.6–4.1 GB RSS** in that block, wrote zero drawers in that window, and
held the exclusive mine lock throughout, with twelve more sweeps queued behind
it. The cost scales with the wing (37K drawers), not with the change.

`mempalace mine --no-tunnels` (mempalace#478) skips it; this wires it to the
daemon. `MineBody` gains `tunnels`, and both the direct and drain paths append
`--no-tunnels` when the answer is no. The drain logs when it skips, so an
operator can see why a rebuild did not happen.

The field is **tri-state** (`true` / `false` / omitted) rather than a bool
defaulting to true. The drain needs to choose for obviously-small targets — a
single file, or a `.claude/projects/*/memory` sweep — but must not override a
caller who explicitly asked for tunnels, and a plain `bool = true` cannot tell
"wants tunnels" from "said nothing". Omitted means "you decide"; explicit means
"do this". Queued mines carry the caller's own value, not a derived one: the
payload records what was asked, and the drain re-derives at replay time against
the path as it is then.

The drain's failure log now prints the last `error:` line (or the tail) of a
failed mine's stderr instead of `stderr[:300]`. The case that matters is
version skew: an older mempalace rejects `--no-tunnels` with exit 2 and the
drain quarantines the entry correctly, but argparse prints its usage block
first and `error: unrecognized arguments: --no-tunnels` at roughly offset 556
— so the one line naming the cause was the one line never shown.

Note for the follow-up (#474 item 2): the 29 minutes is **not** the 993 MB
`hallways.json`. Measured on katana, a 900K-record/396 MB hallways file parses
in 3.1 s and writes in 8.4 s — about 37 s per mine at the production size. The
time is `create_tunnel` doing a full load **and** atomic rewrite of
`tunnels.json` on every call, from inside the per-entity and per-wing loops:
100 tunnels 0.61 s, 1000 tunnels 11.5 s, 2000 tunnels 37.9 s, with per-tunnel
cost rising linearly with tunnels already on disk — O(n²), ≈16 min at 10K
tunnels. Batching that persist is the real fix and is tracked separately; this
change is the skip.

### Added — *#252: `POST /mine` accepts a single non-`.jsonl` file in projects mode*

A mine target was a directory or a single `.jsonl` conversation file. That
covers transcripts, which the Stop/PreCompact hooks post one at a time, and
nothing else — so refreshing ONE curated document meant posting the whole
project directory and holding the palace write lock for the length of that
walk. The corpus that surfaced this (`2g`) is 111 MB, and the measured worst
case for a whole-project mine on this palace is 6 hours (mempalace#414/#426).

Why it matters (mempalace#451): palace search kept returning the transcript
copy of a claim that `2g/CLAUDE.md` had since refuted. The indexed copy of
the card was filed 2026-09-01; the claim landed in the file on 09-03 and the
REFUTED banner on 09-05, so the indexed chunk contained neither. Transcripts
are mined continuously; curated project docs are mined only by a manual
whole-directory run that nobody makes on a tree that size. Targeted re-index
is the cheap fix — and it needs the daemon to accept the file.

`projects` mode now accepts a single non-transcript regular file. Three
guards stay: the suffix must be one mempalace's own `READABLE_EXTENSIONS`
contains (imported lazily from the miner, so the daemon cannot accept a file
the miner would then silently drop — one whitelist, not two); it must not be
`.jsonl`; and the file must be under `_MINE_MAX_SINGLE_FILE_BYTES` (50 MB; a
50 MB text file chunks into the same lock-hold this exists to avoid).
`convos` and `session` are unchanged: directory or `.jsonl` only.

The `.jsonl` exclusion is not redundant with the whitelist — `.jsonl` is IN
`READABLE_EXTENSIONS`, deliberately, so a tree walk keeps picking transcripts
up. Without the exclusion a NAMED transcript posted in projects mode passed
the gate, got a 202, spawned the subprocess, and died at `mempalace mine`'s
own exit 2 (mempalace#455) — visible only in the daemon log, where a clean
400 was available. A directory containing transcripts is still a normal
projects mine. The gate is now `_mineable_path_problem`, which
returns the reason rather than a bool, so the 400 body names the actual
problem instead of a generic "not a directory or a .jsonl transcript";
`_is_mineable_path(path, mode=...)` is the bool wrapper and keeps its old
default. The drain applies the identical gate, and now validates `mode`
before it (the gate's answer depends on the mode).

Needs mempalace#455 (`mempalace mine <file> --mode projects`) on the host's
mempalace — the drain builds exactly that command.
### Added — *#252: `/search/fast` passes drawer provenance through (`created_at`, `source_mtime`, `chunk_index`)*

`/search/fast` built its hit dicts from a drawer's `metadata` but kept only
`source_file` and `tags`. A caller could not tell a freshly-mined curated
document from a months-old copy of the same claim quoted inside a transcript.

Measured case (mempalace#451): `2g/CLAUDE.md` was indexed on 2026-09-01 at
14:13; the claim it now refutes was added to the file on 09-03 and the REFUTED
banner on 09-05. Every search hit for that claim was the transcript copy, and
nothing in the response said the curated card predated both edits.

The three keys already exist in `metadata` — this only stops dropping them.
`created_at` is `filed_at` (the miner's key) with `added_at` as the older
fallback, matching what `mempalace.searcher` names the same value on its own
hits, so a `/search/fast` hit and a `/search/keyword` hit can be compared
without a per-route key map. Missing keys are emitted as `null` rather than
omitted, so callers can read them unconditionally. No SQL change (`metadata`
was already selected), no change to the existing fields.

### Added — *Cat 7b: `POST /backfill-age/indexes` — AGE edge-endpoint indexes for hybrid/age-fused graph-walk latency*

`/search/hybrid` p50 was ~3-5× `/search` and `/search/keyword` (measured
2026-05-30 on prod familiar: vector 626ms, union 429ms, **hybrid 2064ms**,
p95 5.6s). Profiling traced the entire delta to AGE graph-walk Cypher that the
hybrid candidate-merger and `/search/age-fused`'s `_age_lookup` issue per query
entity. AGE only btree-indexes a label table's own `id`, never the `start_id` /
`end_id` graphid columns the edge walks join on — so every per-entity lookup
parallel-seq-scans the whole edge table (MENTIONS 6.69M rows, RELATION 1.92M
rows). `EXPLAIN ANALYZE` showed a full `Parallel Seq Scan on "MENTIONS"` even
when the Entity filter matched one row; ~5.8s cold for a hot entity, × N entities.

New operator-triggered route installs the four missing edge-endpoint indexes
(`idx_mentions_end_id`, `idx_mentions_start_id`, `idx_relation_start_id`,
`idx_relation_end_id`) with `CREATE INDEX CONCURRENTLY IF NOT EXISTS` — no table
lock against live reads, idempotent (present indexes are skipped). Validated on a
synthetic 3.17M-edge AGE graph: the MENTIONS seq scan flips to a `Bitmap Index
Scan` (planner cost 13855 → 831; cold wall-clock 320ms → 206ms at half-prod
scale, widening at prod's 2× scale). Auth-gated, postgres-only (503 on chroma).
Companion `scripts/age_graph_indexes.sql` for offline application; full profile
in `docs/perf/2026-05-30-hybrid-graph-walk-latency.md`. These indexes belong in
`mempalace.backfill_age` long-term (tracked as upstream follow-up); this route is
the bridge until that lands. No silent startup DDL — operator action only.

### Added — *#190: hard auto-mine kill-switch + bench-mode that frees the mining model*

`PALACE_DISABLE_AUTOMINE` (env, truthy) hard-disables all mining for the
process lifetime — gating both the watcher's `_internal_mine` AND `POST
/mine` (the hook-driven path that actually disrupted benches; the #104
advisory lock only gated the watcher). `POST /mine` returns a 200
skipped-response when disabled (or when `.bench-active.lock` is present),
so conversation-mining hooks no-op instead of retrying.

`scripts/bench-lock.sh` now toggles full **bench mode** in one command:
`acquire` touches the lock (runtime mining-gate, no daemon restart) **and**
stops `llama-server-extractor` (the ~3.3 GiB Phi-4-mini mining model);
`release` reverses both. On the 15 GiB host the extractor + daemon +
postgres + bench load tips earlyoom into a postgres kill-loop that
silently zeroes the bench — and the model is dead weight while mining is
paused anyway. Model management is best-effort + guarded
(`PALACE_EXTRACTOR_SERVICE`, `PALACE_BENCH_MANAGE_EXTRACTOR=0`).

### Added — *#189: per-request rerank toggle for ablation benches*

Search endpoints (`/search`, `/search/hybrid`, `/search/keyword`,
`/search/age-fused`) accept an optional `rerank` override — `?rerank=`
query param on GET `/search`, a `rerank` body field on the POST models.
`None` defers to `PALACE_RERANK_ENABLED` (unchanged); `true`/`false`
forces the cross-encoder on/off for that request only, so SME's rerank-on
vs rerank-off legs run in a single pass without mutating daemon-global env
state concurrent callers share. The response `rerank` block now carries
`enabled` + `enabled_source` (`"env"`|`"per-request"`) so callers confirm
which path ran.

### Changed — *#101 #3: search route handlers extracted to search_routes.py*

The five MCP-backed search endpoints moved onto an `APIRouter` in
`search_routes.py` (mounted via `app.include_router`). main.py: 3533 →
3106 lines. Handlers resolve core symbols (`_call`, `_unwrap`,
`_search_args`, `_mp`, `_rerank`, `_load_age_extractor`) via lazy `import
main` so the test suite's patches stay effective with tests unmodified.

### Fixed — *#193: deploy.sh config-drift check aborted the deploy on a transient psql failure*

The #122 drift check ran `psql ... SHOW <setting>` without a `|| echo ""`
guard, so under `set -euo pipefail` a transient query failure (e.g. "the
database system is shutting down" during a DB bounce, exit 2) aborted the
whole deploy *before the restart* while every earlier step reported
success. Added the guard so a failed informational check degrades to skip.

### Added — *#179 complete: wing/room canonicalization enforced at every input boundary*

The 11-call-site canonicalization *convention* is now a structural
*invariant*. Every surface that accepts a wing or room canonicalizes it
at the request-parse / input-parse layer, so a handler body can no
longer receive a non-canonical value (closes the #174/#175/#177/#178
asymmetric-contract bug class):

| Surface | Mechanism | PR |
|---|---|---|
| `GET /search`, `/list`, `/search/fast` | FastAPI `Depends()` | #180 |
| `POST /search/keyword`, `/search/hybrid`, `/search/age-fused` | pydantic body models | #181 |
| `POST /backfill-age` | `BackfillAgeBody` | #182 |
| `POST /silent-save` | `SilentSaveBody` | #183 |
| `POST /mine` | `MineBody` | #184 |
| `POST /memory` | `MemoryBody` | #186 + #187 |
| `PALACE_WATCH_DIRS` (watcher) | `parse_watch_dirs` | #188 |

Empty-wing semantics are intentionally per-surface (encoded per model):
`/memory`→`"unknown"`, `/silent-save`→`""`+warning, `/mine`→`"general"`,
`/backfill-age`→`None` (filter), watcher→path-basename. A new
regression suite (`tests/test_write_surface_models.py`, 21 tests) locks
in this matrix so a future "unify these" refactor fails loudly.

### Fixed — *#187: `MemoryBody` skipped default coercion (validate_default)*

Pydantic v2 skips field validators on *default* values. `MemoryBody`'s
first deploy (#186) omitted `validate_default=True`, so a `POST /memory`
with no `room` arrived as `""` instead of coercing to `"discoveries"` —
mempalace then rejected it ("room is empty after sanitization"). Caught
by a live-curl probe immediately after deploy; the test suite missed it
because no test exercised `POST /memory` with a missing-room body (that
gap is now closed). Fix: `model_config = {"validate_default": True}`.

### Fixed — *#185: deploy.sh restarted on stale source without a freshness check*

The "remote is not a git checkout — assuming mirrored deploy" branch
restarted the daemon with no verification the Syncthing/rsync mirror
had received the push. A dead Syncthing daemon on the host let a deploy
restart on stale source while `/health` + verify-routes reported
success. Fix: compare a sha256 digest of the git-tracked `.py` sources
(local vs host) before restarting; on mismatch retry once after
`PALACE_SYNC_GRACE` then **fail closed**. Scoped to `git ls-files
'*.py'` — a raw `find` never matches (local `.claude/worktrees/` copies,
host venv with 100k+ `.py`).

### Fixed — */cypher maps postgres errors to structured HTTP responses*

Pre-fix the /cypher endpoint only translated `ReadOnlySqlTransaction`
into a structured error; every other postgres-side failure (DiskFull
from shared memory, statement_timeout, Cypher syntax error, schema
mismatch) escaped as a generic HTTP 500 "Internal Server Error" with
no useful body.

Surfaced today by the 1.86M-row Cypher walks in `read_kg_postgres`
hitting `psycopg2.errors.DiskFull` and producing opaque ASGI
exceptions in journalctl.

Fix: catch the broader `psycopg2.Error` and map to specific HTTP codes
with structured bodies the caller can branch on:

| Postgres exception | HTTP | error tag | hint |
|---|---:|---|---|
| `OutOfMemory` (shared memory) | 507 | `shared-memory-exhausted` | CTE-bound the MATCH before joining |
| `QueryCanceled` (statement_timeout) | 504 | `timeout` | Tighten the query, retry |
| `SyntaxError` / `UndefinedColumn` / `UndefinedTable` / `UndefinedFunction` | 400 | `bad-query` | Postgres error message in body |
| `ReadOnlySqlTransaction` | 403 | `read-only` | (unchanged) |
| Other `psycopg2.Error` | 502 | `postgres-error` | Stringified cause |

All paths roll back the transaction so a retry on the same connection
stays healthy. New tests pin all five mappings.

### Fixed — *#160: replace AGE Cypher walks in `/graph` with CTE-bounded direct SQL*

`/graph`'s `kg_triples` and `kg_mentions` arrays have been silently
returning `[]` since 1.8.2 (visible after PR #159 added logging) —
AGE's Cypher engine materializes the full match set in postgres
shared memory before applying `LIMIT`, which exhausts `shared_buffers`
on the production-scale corpus (1.86M RELATION + 6.4M MENTIONS):

```
read_kg_postgres: RELATION query failed: could not resize shared memory segment ...
read_kg_postgres: MENTIONS query failed: current transaction is aborted, ...
```

Fix: replace the three Cypher walks in `read_kg_postgres` with direct
SQL on the AGE label tables, using a CTE to bound the edge scan
*before* joining to Entity/Drawer for property lookup:

```sql
WITH rel_sample AS (
    SELECT id, start_id, end_id, properties
    FROM mempalace_kg."RELATION"
    LIMIT %s
)
SELECT
    (a.properties::json->>'name')::text AS subject,
    (r.properties::json->>'relation_type')::text AS predicate,
    (b.properties::json->>'name')::text AS object,
    r.properties::json->>'confidence' AS confidence
FROM rel_sample r
JOIN mempalace_kg."Entity" a ON a.id = r.start_id
JOIN mempalace_kg."Entity" b ON b.id = r.end_id
```

`SET search_path = ag_catalog, public` resolves the graphid `=`
operator (lives in `ag_catalog`, isn't on the default path).
`SET statement_timeout = '10s'` bounds per-query cost.

The output shape is preserved exactly. The existing
`tests/test_graph_wings_dispatch.py::TestReadKgPostgresAGE` was
updated to mock the new psycopg2 path instead of the Cypher path.

### Fixed — *log silent exception swallowers in kg_reader + rooms*

Applies the lesson from #157 across the codebase: `try/except: pass`-style
swallowers in data-query paths now `logging.warning` the swallowed
exception. Same recovery behavior (empty/default fallback), but the
underlying failure is now visible in `journalctl` rather than disappearing.

Sites updated (kg_reader.py + rooms.py):

- `read_wings_rooms_postgres` — wing/room count fallback
- `read_kg_postgres` — KnowledgeGraphAGE init, Entity / RELATION / MENTIONS
  Cypher queries (3 separate swallowers)
- `read_kg_postgres_stats` — backing-table count fallback
- `rooms.canonical_rooms` — postgres lookup fallback

Discovered while validating #158: the `/graph` endpoint's `kg_triples`
and `kg_mentions` arrays have been silently returning `[]` even though
`kg_stats` reports 1.86M triples + 6.4M mentions exist. The underlying
cause (postgres shared-memory exhaustion on unbounded AGE Cypher walks)
is a separate scaling problem filed as a follow-up — but the logging
fix means future similar regressions will be visible immediately.

Safe-cleanup swallowers (e.g. `kg.close()` in `finally`) left alone —
those are correct as-is.

### Fixed — *#157: fix `/search/age-fused` AGE Cypher syntax that returned n_graph=0*

While validating #150's hydration fix, found that the graph half of
RRF fusion has been completely silent — `n_graph=0` for every query,
even ones with obvious entity overlap (e.g. "MemPalace", "ChromaDB").

Root cause: the daemon's Cypher used
``RETURN d.id AS id, r.count AS count`` which AGE rejects with
``syntax error at or near "AS"`` (multi-AS RETURN with a relationship
property is unsupported in AGE 1.5). The per-entity try/except in
``_age_lookup`` silently swallowed every SyntaxError, leaving
``graph_hits_by_drawer`` empty.

Fix: use ``RETURN d.id AS drawer_id, properties(r) AS edge_props``
which returns the full edge property map as a single column. Python
extracts ``count`` from that map; missing/null falls back to 1.

Also: the inner try/except now ``logging.warning`` the swallowed
error so future Cypher-syntax regressions don't hide for weeks.

Validation note: AGE has 5 case variants of `mempalace` (`mempalace`,
`MemPalace`, `Mempalace`, `MEMPALACE`, `memPalace`) but only the
lowercased variant has any MENTIONS edges — the extractor's lowercase
output IS the correct match. The case-mismatch hypothesis in #157's
original filing was incorrect; the real bug was the Cypher syntax.

### Fixed — *#150: hydrate graph-only hits in `/search/age-fused` + restore vector ranking*

JP filed this after a LongMemEval rerun showed `/search/age-fused`
returning ~5.5× narrower context per question than `/search` default
(457 vs 2539 mean context_chars, with QA-acc dropping 60% → 17%).

Root cause was actually **two bugs** in `search_age_fused`:

1. **Graph-only hits had no text.** When a drawer matched via graph
   entity overlap but not via vector, the handler emitted a stub
   `{"id": did, "document": None, ...}` with no `text` field. Bench
   consumers received empty context for those hits.

2. **Vector ranks were always None.** The line
   `vec_ranks = {hit.get("id"): i for i, hit in enumerate(vec_hits)}`
   looked up the wrong field — `mempalace_search` returns hits keyed
   by `drawer_id`, not `id`. Every vector hit collapsed onto the same
   `None` key, leaving `vec_ranks = {None: last_index}` and effectively
   disabling the vector half of RRF fusion.

Fix:

- `vec_ranks` and `vec_by_id` now fall back to `hit.get("drawer_id")`
  when `hit.get("id")` is None, so vector hits are tracked correctly.
- Graph-only drawer IDs are batch-fetched from `mempalace_drawers` in
  a single `WHERE id = ANY(...)` query and emitted with the same
  `{drawer_id, text, wing, room, topic, source_file, created_at}`
  shape as `/search`. If hydration fails (postgres bounced), the
  handler falls back to the historic minimal-stub shape.
- New test file `tests/test_search_age_fused_hydration.py` (3 tests)
  pins both the hydration contract and the fallback path.

### Fixed — *#154: protect palace-daemon from userland `earlyoom` SIGTERM*

The mysterious `Shutting down` mid-deploy that broke smoke tests on
2026-05-28 was traced to userland `earlyoom` (not systemd, not the
daemon itself). When familiar's system-wide memory dropped below
earlyoom's default 10% threshold during a `/graph` call (daemon RSS
spikes to ~1.4 GiB walking 406k drawers + 1.1M AGE entities),
earlyoom picked the daemon as the highest-scoring SIGTERM victim
("badness 706, VmRSS 1440 MiB").

Fix: `OOMScoreAdjust=-500` in `palace-daemon.service`. This lowers the
daemon's `/proc/$pid/oom_score` (verified: was 706+, now 336) so
earlyoom selects other processes when system memory pressure rises.
The cgroup `MemoryMax=2G` drop-in still caps daemon memory; this just
prevents preemption by the system-wide killer.

Applied to familiar via `/etc/systemd/system/palace-daemon.service.d/
oom.conf` drop-in for the running install. New installs pick up the
adjustment from the in-repo unit file.

### Refactored — *#101 twelfth slice: extract wing-slug + canonical-rooms to `rooms.py`*

Moved `_normalize_wing_slug` (~10 LOC), `_canonical_rooms` (~35 LOC),
and the module-level `_canonical_rooms_cache` mutable to a new
`rooms.py` (~85 LOC total). main.py re-exports the two functions under
their original `_`-prefixed names.

The cache lives in `rooms.py` now (not main). The /admin/refresh-rooms
endpoint, /memory + /search validators, and daemon_tools.invalidate_rooms_cache
all touch the live binding via the module reference, not main's
re-exported alias (module-level attribute writes don't propagate
through `from rooms import ... as ...`).

Test sites that mutated `main._canonical_rooms_cache` directly (~12
sites across 3 test files) were updated to mutate
`rooms._canonical_rooms_cache`. `patch.object(main, "_canonical_rooms", ...)`
sites were left alone — they work because `_canonical_rooms` is called
only from main's namespace and the re-exported binding is what gets
patched.

main.py: 3428 → 3384 lines. Cumulative #101 today: 12 slices,
~1370 LOC out of main.

## 1.9.1 — 2026-05-28

Three interlocking arcs landed this afternoon, all closing internal-quality issues without changing the public HTTP/MCP surface:

1. **#101 main.py decomposition continued** — 7 more slices (kg_reader from JP's #134, daemon_tools, fast_intercept, crash_loop, auth, rebuild_progress, path_map) brought main.py from 3995 at session start (post-1.9.0 release) to **3428 lines (-14%)**. Cumulative across all 11 slices: 4751 → 3428 (-28%). The pattern is now well-documented across 11 sister modules. Re-exports under `_`-prefixed names keep every call site and test working without edits. The wing/room canonical-rooms cluster is intentionally deferred — its mutable-state pattern across 18 test sites would require an invasive test rewrite for marginal gain.
2. **#136 shutdown fixes (full chain)** — Every deploy this morning SIGKILL-escalated at systemd's TimeoutStopSec because the lifespan flush had no inner timeout, child `mempalace` subprocesses were leaked across restart, and uvicorn's pre-lifespan wait was unbounded. PR #137 wraps the flush with `asyncio.wait_for(timeout=10s)`. PRs #138/#139 track every spawned mine subprocess in `app.state.active_mines` so the lifespan handler can SIGTERM/SIGKILL them cleanly. PR #141 caps uvicorn's `timeout_graceful_shutdown=15s`. Production: 30s SIGKILL escalations → 2-5s clean shutdowns.
3. **/health + tools/list semantic fixes** — PR #145 augments `/mcp` `tools/list` with descriptors for the 6 daemon-native tools added by #96, so MCP clients can discover them via the standard handshake (40 tools now vs 34). PR #146 stops returning HTTP 503 for `crash_loop=True` when the daemon is actually serving fine — the signal stays in the response body for observability but no longer triggers monitoring auto-restart cascades during rapid-deploy days.

Test count: 495 → 504 (+9 across 2 new test files).

### Refactored — *#101 eleventh slice: extract path-map translation to `path_map.py`*

Moved `_PATH_MAP_USE_ENV`, `_parse_path_map`, `_translate_client_path`
(~60 lines) into a dedicated module. Pure env+string logic, no FastAPI
or mempalace deps. Re-exports under `_`-prefixed names so the 4 call
sites in main.py (`/mine`, `/silent-save`, the watcher's
`parse_watch_dirs` translator, the silent-save validator) and the 3
test files (`test_path_translation.py`, `test_mine_backend_aware.py`,
`test_mine_queue.py`) keep working unchanged.

main.py: 3482 → 3428 lines.

### Refactored — *#101 tenth slice: extract rebuild progress capture to `rebuild_progress.py`*

Moved the stdout-capturing buffer that powers `/repair/status` progress
reporting (~115 lines: `_REBUILD_RE_*` regexes, `_make_rebuild_progress_state`,
`_RebuildProgressBuffer` class, `_capture_rebuild_progress`
contextmanager) into a dedicated module. Pure logic — no FastAPI deps,
no mempalace deps beyond the stdout-capture contract documented in
upstream `MemPalace/mempalace#1485`. Re-exports under `_`-prefixed names.

main.py: 3551 → 3482 lines.

### Fixed — *#143: `/health` no longer returns 503 just because crash_loop=True*

The `crash_loop` signal is informational — it means the daemon has been
restarted several times in the configured window (default 3 in 10min).
It does NOT mean the daemon is broken. Today's #101 deploy session
triggered the detector and produced a 503 even while the daemon was
serving 200s to every other endpoint, exactly the false-positive shape
JP filed in #143.

Fix: `/health` returns 503 only when `palace_ok=False` (the daemon
truly can't serve). A `crash_loop=True` reading with `palace_ok=True`
now returns 200 with the informational fields populated, so
monitoring tools can read `restart_count` without auto-restarting the
service.

Status semantic table:

| palace_ok | crash_loop | HTTP | status |
|---|---|---|---|
| true | false | 200 | ok |
| true | true | 200 | ok ← was 503 crash_loop |
| false | * | 503 | degraded |

### Fixed — *#140: `/mcp` tools/list now includes the 6 daemon-native tools*

The daemon-native tools added by #96 (`mempalace_rooms_list/add/rename/remove`,
`mempalace_mined`, `mempalace_wakeup`) were reachable via `tools/call` but
invisible to MCP clients that discover capabilities via the standard
`tools/list` handshake. Without this fix, every MCP consumer (Claude
Code, Claude Desktop, etc.) saw the pre-#96 count of 34 tools and would
have to hardcode the new tool names to use them.

Fix: `/mcp`'s `mcp_proxy` now intercepts `method == "tools/list"`,
forwards to upstream mempalace, then merges in
`daemon_tools.DAEMON_NATIVE_TOOL_DESCRIPTORS` (6 entries with full
MCP-spec name/description/inputSchema) before returning. Duplicate
names from upstream are skipped defensively.

### Refactored — *#101 ninth slice: extract auth helpers to `auth.py`*

Moved the four auth helpers (`_check_auth`, `_mint_viz_token`,
`_valid_viz_token`, `_check_viz_auth`) plus the three /viz cookie
constants (`_VIZ_COOKIE_NAME`, `PALACE_VIZ_SESSION_TTL_SECONDS`,
`PALACE_VIZ_COOKIE_SECURE`) into a dedicated `auth.py`. main.py
re-exports under the original `_`-prefixed names.

One test edit: `tests/test_viz_session_auth.py::test_expired_token_rejected`
patches the TTL constant to a negative value to verify expiry rejection.
With the constant now living in `auth.py`, the test patches
`auth.PALACE_VIZ_SESSION_TTL_SECONDS` instead of `main.*`. The other 15
tests in the file work unchanged via the re-exports.

main.py: 3600 → 3551 lines.

### Refactored — *#101 eighth slice: extract crash-loop detection to `crash_loop.py`*

Moved the crash-loop detection (~60 lines: `_record_restart`,
`_crash_loop_state`, `_CRASH_LOOP_*` constants, `_RESTART_HISTORY_PATH`,
`_STARTUP_MONOTONIC`) into a dedicated module. Pure file-based state,
no FastAPI deps. Re-exports under the original `_`-prefixed names so
the lifespan handler and `/health` endpoint keep working.

The `STARTUP_MONOTONIC` reference timestamp is now captured at
`crash_loop.py`'s module-load time, which happens during `main.py`'s
import — preserving the "time since daemon process started" semantics
used by the auto-recovery logic.

main.py: 3617 → 3600 lines. Cumulative #101 today: ~1150 lines
extracted across eight slices. main.py is now 24% smaller than at
session start.

### Fixed — *#136 problem (B), follow-up: extend active-mine tracking to /mine, /backfill-age, and drain*

The initial #136(B) fix tracked subprocesses spawned by the watcher's
auto-mine path. Inspection of familiar's journal showed the watcher
isn't actually running there — so the `mempalace` children that were
getting SIGKILL'd by systemd must have come from the user-initiated
spawn sites:

- POST `/mine` (`_run_mine_subprocess`)
- POST `/backfill-age` (`_run_backfill`)
- `_drain_pending_mines` (called post-rebuild from /repair)

All three now register their `asyncio.subprocess.Process` with the
same `app.state.active_mines` set the auto-mine path uses, so the
lifespan shutdown sees them too. `getattr(..., None)` guards the
at-startup drain that runs before lifespan startup completes.

### Fixed — *#136 problem (B): track + terminate auto-mine subprocesses on lifespan shutdown*

The lifespan handler now tracks each spawned `mempalace mine` subprocess
in `app.state.active_mines` (a set of `asyncio.subprocess.Process`
handles), and on shutdown sends each one SIGTERM, waits briefly, then
SIGKILLs any stragglers — *before* the FastAPI/uvicorn teardown returns.

Without this, in-flight mines were left for systemd to clean up via
the cgroup boundary at `TimeoutStopSec`, producing journal noise like
`Killing process N (mempalace) with signal SIGKILL` on every deploy
that happened to land while a mine was running.

The total cleanup budget is configurable via
`PALACE_MINE_SHUTDOWN_TIMEOUT_S` (default 3s). Companion to the flush
timeout in #137 — together they close both halves of #136.

### Fixed — *#136: bound shutdown flush so the daemon doesn't blow past systemd's TimeoutStopSec*

The lifespan shutdown handler called `mempalace_memories_filed_away` via
the internal `_call` wrapper, which has its own 60s timeout via
`PALACE_MCP_TOOL_TIMEOUT_SECONDS`. systemd's `TimeoutStopSec` for the
service is **30s**, so a hung flush could exceed the systemd budget and
force `SIGKILL` escalation — we saw exactly this pattern 3× today
during the #101 refactor deploys.

Fix: wrap the shutdown flush in an outer `asyncio.wait_for(timeout=10s)`
that's safely below `TimeoutStopSec`. New env var
`PALACE_SHUTDOWN_FLUSH_TIMEOUT_S` (default 10) for operator override.
On timeout we log and continue teardown rather than letting systemd
hammer the daemon mid-checkpoint.

This addresses problem (A) from #136. Problem (B) — auto-mine
subprocess cleanup — is a larger change deferred to a follow-up.

### Refactored — *#101 sixth slice: extract /mcp fast-intercept payloads to `fast_intercept.py`*

Moved the two /mcp fast-intercept payload wrappers (`_fast_mcp_status_payload`
and `_fast_mcp_kg_stats_payload`, ~55 lines) into a new `fast_intercept.py`.
main.py re-exports both under their original names so the /mcp dispatcher
and the 12 tests in `test_mcp_fast_intercept.py` keep working unchanged.

Both wrappers internally call helpers that still live in main.py
(`_fast_status_payload` for SQL counts, `_read_kg_postgres_stats` for AGE
backing-table counts). The unit tests patch those helpers via
`patch.object(main, ...)` — to keep the tests untouched, the new module
uses the function-local `import main` trick (same pattern as
`daemon_tools.invalidate_rooms_cache` in #131): the helper is resolved
at call time through main's namespace, so the patches still intercept.

main.py is now 3955 lines, down from 3995. Cumulative #101 extraction
across 2026-05-28: ~810 lines moved out via bench_lock.py (#126),
canaries.py (#127), db_errors.py (#128), postgres.py (#129),
daemon_tools.py (#131), fast_intercept.py (this PR).

### Refactored — *#101 fifth slice: extract daemon-native MCP tools to `daemon_tools.py`*

Moved ~270 lines (`_normalize_room_name`, `_invalidate_rooms_cache`, the
six `_fast_mcp_*` tool handlers, and the `_DAEMON_NATIVE_TOOLS` registry)
out of main.py into a new `daemon_tools.py` module. main.py keeps the
old `_`-prefixed names alive via re-exports so the /mcp fast-intercept
dispatcher and the 33 tests in `test_daemon_native_tools.py` keep working
without edits.

The tricky bit was `invalidate_rooms_cache()` — it mutates
`main._canonical_rooms_cache` (a module-level cache held in main.py
because the populator helper still lives there). A top-level
`from main import ...` would form an import cycle (main imports
daemon_tools at module-load time). The fix is a function-local
`import main` inside `invalidate_rooms_cache`: Python resolves the
name at call time, by which point both modules are fully loaded, so
the cycle is harmless.

main.py is now 3995 lines, down from 4263. Combined with the four
earlier slices (`bench_lock.py` #126, `canaries.py` #127,
`db_errors.py` #128, `postgres.py` #129) this brings the total
extracted from main.py to ~755 lines across 2026-05-28. All 495 tests
+ 20 subtests pass; 1 skipped (longstanding).

### Fixed — *raise mempalace-db cgroup memory limit, codify the container's config (#102, familiar.realm.watch#50)*

The `mempalace-db` postgres container was running with a 3 GiB cgroup
memory limit while postgres itself was configured with `shared_buffers=4GB`
— mathematically impossible. Postgres OOMed 5+ times in one hour on
2026-05-28 under writethrough load; kernel logs show `shmem-rss` climbing
to 1854 MiB inside the cgroup before each kill.

Three problems compounded:

1. **shared_buffers (4 GiB) > cgroup ceiling (3 GiB).** Postgres maps
   shared_buffers as shmem and can never page in its full declared region.
2. **Per-backend RSS at ~240 MiB × 10 idle connections = ~2.4 GiB** sat on
   top of any shared region postgres did manage to allocate.
3. **AGE traversal + writethrough peaks** pushed total demand past the
   ceiling under any concurrent load — and the kg_triple_worker holding
   8 long-lived connections via `--db-pool-size=8` keeps this load
   present whenever extraction is running.

The container had no compose file or systemd unit in this repo — it was
started ad-hoc via `docker run` during the 2026-05-24 disks → familiar
migration, so the cgroup limit lived only in the running container's
state and couldn't be reviewed or version-controlled.

This PR adds `mempalace-db/` as a first-class directory in the repo:

- `Dockerfile` + `init.sql` (verbatim from the previously-undocumented
  `/opt/mempalace-db/` on familiar)
- `docker-compose.yml` with `mem_limit: 6g` + `memswap_limit: 6g`, the
  data bind mount on familiar's local SSD, and a healthcheck
- `postgresql.conf` overlay sized for the 6 GiB cgroup:
  `shared_buffers` 4 GB → 2 GB and `effective_cache_size` 12 GB → 6 GB
  (the planner was being told to assume a 12 GiB page cache that the
  15 GiB familiar host could never provide alongside llama-server and
  the rest of the stack)
- `README.md` documenting the zero-downtime `docker update --memory=6g`
  one-liner for live application, and the maintenance-window sequence
  for the postgresql.conf changes (which require a restart)

The 6 GiB ceiling is chosen against familiar's 15 GiB host total: leaves
~7 GiB for llama-server (3.1 GiB RSS for Phi-4-mini), palace-daemon
(~1 GiB), familiar-api, mempalace-kg-extract, and the OS. Going to 8 GiB
would be safer for postgres but starves the rest of the stack — revisit
if host RAM grows or shared_buffers is raised again.

JP applies the change (zero-downtime memory bump first, postgres restart
for the conf changes scheduled into a maintenance window). The PR does
not touch the live container.

Closes [#102](https://github.com/techempower-org/palace-daemon/issues/102).
Pairs with [techempower-org/familiar.realm.watch#50](https://github.com/techempower-org/familiar.realm.watch/issues/50).

## 1.8.4 — 2026-05-27

### Fixed — *watchdog no longer starves the systemd keepalive during a rebuild*

`_watchdog_loop` is health-gated: it withholds `WATCHDOG=1` whenever the
palace `_get_collection()` probe returns `None` or throws, so a genuinely
wedged daemon gets killed and restarted by systemd. But a `mode=rebuild`
repair holds `_exclusive_palace()` with the client/collection caches
nulled for the entire operation (6-9h on a large palace — see the
`/repair` handler). During that window the probe returns `None`, so the
health-gate would withhold the keepalive and systemd would **SIGABRT the
daemon mid-rebuild** — the most destructive possible moment for a kill.

The loop now detects `in_progress + mode == "rebuild"` and sends
`WATCHDOG=1` **unconditionally**, skipping the probe entirely. Outside a
rebuild (and for non-rebuild repairs like `light`/`scan`/`prune`, which
don't null the caches) the original health-gated behavior is preserved.

This is currently **latent** on our deployment — the `palace-daemon.service`
unit ships without `WatchdogSec=`, so the loop doesn't run — but it is a
footgun: adding a watchdog timer (a natural hardening step for a
`Restart=always` service) would otherwise turn every long rebuild into a
kill. Mirrors the philosophy of upstream `0315d97`, adapted to this fork's
differently-structured (health-gated) loop.

Triage notes for the rest of the upstream watchdog/stats batch:
`c61f2ba` (serialize `/stats` tool calls) targets chroma's HNSW SIGBUS
under concurrent reads and is **N/A** on the postgres backend (serializing
would only add latency); the crash-loop detection from `aa9320d` (#21) is
**already present** here, with auto-recovery that upstream lacks.

## 1.8.3 — 2026-05-27

### Fixed — *`/mine` no longer corrupts the chroma log store (#29)*

`POST /mine` spawns `mempalace mine` as a subprocess, which opens its
**own** ChromaDB `PersistentClient` on the palace path while the daemon
already holds one. ChromaDB 1.x's Rust backend cannot tolerate two
`PersistentClient` instances on the same path — in- *or* cross-process —
and the log store corrupts (`Failed to pull logs from the log store`).
The mine then *appears* to succeed (200 OK, CPU spike) but persists zero
drawers; recovery needs `mempalace repair`.

`/mine` is now **backend-aware**:

- **postgres** (our deployment) — **unchanged**. Postgres handles
  concurrent connections natively, so the dual-client corruption cannot
  occur. The subprocess still runs under `_mine_sem`, exactly as before.
- **chroma** — guarded *lock-and-reopen* choreography so only one
  `PersistentClient` touches the files at any instant:
  1. Enter `_exclusive_palace()` — hold every read/write/mine slot so no
     daemon-mediated work races the mine.
  2. **Deterministically release** the daemon's client via
     `close_palace()` — drops the mcp caches *and* calls the real
     `PersistentClient.close()`, releasing chromadb's Rust-side SQLite
     file lock synchronously. (A bare cache drop would leak the lock
     until GC — see mempalace#262 — leaving a stale client locking the
     path when the subprocess opens it, reproducing the corruption.)
  3. Spawn the subprocess — now the sole client.
  4. Reopen the daemon's client in a `finally`, so it is always restored
     even if the mine fails. If the reopen itself throws, caches stay
     `None` and the next request lazily reopens (self-heal); logged
     `CRITICAL`.

This is a proper upstream fix for chroma users (issue filed by the
upstream maintainer); it does not affect the postgres deployment, which
was never susceptible. The deeper fix — mining in-process through the
daemon's single client — is deferred to mempalace#261 (injectable
backend for `miner.mine()`); this guard is the correct interim fix and
remains valid as a fallback.

- **New env knob `PALACE_CHROMA_FLUSH_SECONDS`** (default `0.0`):
  optional settle margin after the deterministic close, for very large
  palaces. `0` relies on the synchronous `close_palace()`.
- **Refactor**: the client-teardown sequence (previously duplicated in
  shutdown and auto-repair) is now a single `_drop_chroma_client(close)`
  helper. `close=True` releases the Rust lock (the new mine path);
  `close=False` keeps the legacy cache-only drop (shutdown, auto-repair).
- **Stale-comment fix**: the shutdown teardown's "no clean close()
  (chroma#5868)" note was outdated — chroma 1.5.x does expose
  `Client.close()`. Shutdown deliberately keeps the cache-only path
  (the process is exiting); the comment now says why.

## 1.8.2 — 2026-05-25

### Changed — *`/graph` splits RELATION triples and MENTIONS edges*

**Breaking change to `/graph` response shape.** 1.8.0–1.8.1 labelled
the Drawer→Entity `MENTIONS` edges as "triples" — both in the
`kg_triples` list and in `kg_stats.triples`. A triple is an
entity→entity *semantic fact* (the `RELATION` label); a mention is a
*provenance link* from a drawer to an entity it names. They are not
the same thing, and the live corpus makes the conflation obvious — ~1
RELATION row vs. ~5.66M MENTIONS edges. Reporting 5.66M "triples"
overstated the size of the actual knowledge graph by six orders of
magnitude.

- **New response field `kg_mentions`**: drawer→entity rows projected
  from `MATCH (d:Drawer)-[r:MENTIONS]->(e:Entity)`. Shape:
  `{subject: drawer-id, predicate: "MENTIONS", object: entity-id,
  source_file: etype, confidence, valid_from: null, valid_to: null}`.
- **`kg_triples` is now real triples only**: projects
  `MATCH (a:Entity)-[r:RELATION]->(b:Entity)` with
  `predicate = r.relation_type`. Returns the ~1 RELATION row in the
  current corpus rather than the 5.66M mentions stream.
- **`kg_stats` schema change**:
  `{entities, triples, mentions, relationship_types}`. Dropped
  `current_facts` / `expired_facts` (`RELATION`-only concepts that
  hard-zeroed under the MENTIONS-dominated AGE backend anyway).
  `relationship_types` is now derived from non-empty counts —
  `["RELATION", "MENTIONS"]` when both are populated, `["MENTIONS"]`
  in the current corpus.
- **Limit semantics**: `?limit=N` now caps entities (×1), triples
  (×2), and mentions (×2). The mentions sample on `/graph?limit=1`
  is intentionally tiny — the field is for debug previews; bulk
  consumers should hit `POST /cypher` directly.
- **Frontend**: `static/viz.html` `renderKGStats` reads
  `entities/triples/mentions` straight from `kg_stats` (the AGE
  backing-table totals) instead of sizing arrays. The D3 force graph
  concatenates `kg_triples ∪ kg_mentions`; the existing
  `idIndex.has(subject) && idIndex.has(object)` filter naturally
  drops MENTIONS rows (drawer ids aren't in the entity index) so
  RELATION continues to dominate the visualization without a
  special case.
- **Test coverage**: `tests/test_graph_wings_dispatch.py` updated to
  13 tests — `TestReadKgPostgresAGE` now stubs three Cypher queries
  (entities / RELATION / MENTIONS) and asserts the 3-tuple return;
  `TestReadKgStatsAGE` covers the new flat schema and adds a new
  test for the empty-RELATION case (current corpus state) where
  `relationship_types` correctly excludes the empty label.

Consumers (SME's `MemPalaceDaemonAdapter`, the local viz dashboard,
ad-hoc `jq` over `/graph`) need to update field references:
`kg_stats.current_facts/expired_facts` → gone; new `kg_mentions`
list available; `kg_triples` will look ~empty until the RELATION
pipeline is wired up. The fork's `/graph` is the only mempalace
deployment carrying these fields, so the blast radius is limited
to JP's downstream consumers.

## 1.8.1 — 2026-05-25

### Fixed — *`GET /graph` `kg_stats` now reflects live AGE counts*

Cosmetic but misleading follow-up to 1.8.0. `/graph` migrated the
`kg_entities`/`kg_triples` lists to AGE but still pulled `kg_stats` from
the legacy `mempalace_kg_stats` MCP tool, which counts the near-empty
`RELATION` table. Result: a `/graph` response that listed 500 sampled
entities and 1,000 sampled MENTIONS edges but reported
`kg_stats.triples: 1` — the single leftover `RELATION` row.

- **AGE-backed stats under `MEMPALACE_BACKEND=postgres`**:
  `_read_kg_postgres_stats` SELECT-counts the AGE backing label tables
  directly through `kg._conn`:

      SELECT count(*) FROM mempalace_kg."Entity"
      SELECT count(*) FROM mempalace_kg."MENTIONS"

  Cypher (`MATCH ()-[r:MENTIONS]->() RETURN count(r)`) is the obvious
  shape but it materializes the full 5.58M-edge scan through AGE's
  agtype wrapper, which exhausts Postgres shared memory
  (`could not resize shared memory segment to 67108864 bytes`).
  Counting the backing table reaches the same answer at SQL-table-scan
  speed (the visibility map allows an index-only count). AGE preserves
  identifier case, so the quoted-identifier table names are required.

  Projection: `{entities, triples, current_facts, expired_facts: 0,
  relationship_types: ["MENTIONS"]}`. `expired_facts` is hard-zero —
  the daemon doesn't carry temporal expiry on MENTIONS edges (it was a
  `RELATION`-table concept under the chroma KG).

- **Dispatcher**: `_read_kg_stats_direct` returns the AGE payload under
  postgres and `None` under chroma. `None` keeps the legacy MCP path
  authoritative for chroma palaces rather than forcing the AGE branch.

- **`/graph` wiring**: the gather block now fans out a third direct task
  (`kg_stats_direct_task`) alongside wings/rooms and KG entities/triples.
  Final field is `kg_stats_age or _unwrap(kg_stats_resp) or {}` —
  postgres palaces get live AGE counts, chroma palaces get the MCP tool,
  unreachable AGE degrades to the MCP fallback rather than crashing.

- **Test coverage**: 4 new tests in `tests/test_graph_wings_dispatch.py`
  pin the projection, the no-DSN degrade-to-None branch, Cypher-failure
  degrade-to-zero, and the chroma/postgres dispatch split. Stubs
  `KnowledgeGraphAGE` via `sys.modules` injection — no live Postgres
  needed.

Verified live on familiar: `kg_stats` now reports the real entity +
MENTIONS counts; sampled `kg_entities`/`kg_triples` lists stay
consistent with the headline figures.

## 1.8.0 — 2026-05-25

### Changed — *`GET /graph` KG section migrated from sqlite to live Apache AGE*

Resolves roadmap item #3 from the [2026-05-25 backfill
milestone](#milestone--2026-05-25--age-knowledge-graph-backfill-complete-629k-nodes--595m-edges)
("Switch `GET /graph`'s KG section from `knowledge_graph.sqlite3` to a
live AGE `MATCH ... RETURN ...`"). Before this release, `/graph` served
the legacy `~/.mempalace/knowledge_graph.sqlite3` snapshot — a stale
shadow that holds a handful of `RELATION` rows from the pre-backfill
write-through path. The live KG (264k entities, 5.58M `MENTIONS` edges)
has lived in Postgres + Apache AGE since the 2026-05-25 backfill, so
consumers were getting the wrong picture.

- **AGE-backed KG read under `MEMPALACE_BACKEND=postgres`**:
  `_read_kg_postgres` now drives two Cypher queries via
  `KnowledgeGraphAGE._run_cypher` (the same internal path `POST /cypher`
  and `POST /search/age-fused` use):

      MATCH (e:Entity) RETURN e.name AS name LIMIT $n

      MATCH (d:Drawer)-[r:MENTIONS]->(e:Entity)
      RETURN d.id AS subject, e.name AS object,
             r.count AS count, r.etype AS etype,
             r.confidence AS confidence
      LIMIT $n

  The MENTIONS projection lands in the `kg_triples` slot with the
  existing keys preserved: `subject=drawer.id`, `predicate="MENTIONS"`,
  `object=entity.name`, `confidence=r.confidence`, `source_file=r.etype`
  (re-used as the entity-type tag), `valid_from`/`valid_to`=null
  (MENTIONS edges are atemporal).
- **New `?limit=N` query param on `GET /graph`** (default 500, max
  50000): caps the entity-row count and applies 2× this to triples.
  The full 264k-entity / 5.58M-edge graph is too large for a single
  response — callers needing more should query AGE directly via
  `POST /cypher`. The chroma sqlite branch also honors the limit so
  /graph stays bounded under either backend.
- **Response shape unchanged**: all six top-level keys (`wings`,
  `rooms`, `tunnels`, `kg_entities`, `kg_triples`, `kg_stats`) keep
  their existing schema; SME's `MemPalaceDaemonAdapter` and the `/viz`
  D3 force-graph need no client-side change.
- **Tests**: two new cases in `tests/test_graph_wings_dispatch.py`
  (`TestReadKgPostgresAGE`) stub `KnowledgeGraphAGE` to pin the Cypher
  text, the `LIMIT $n` bindings, and the row → response-key projection.
- **Docs**: `docs/graph-endpoint.md` updated — the "2026-05-25 update"
  pending-migration banner is replaced by a "shipped in 1.8.0"
  historical note documenting the new `limit` parameter.

### Added — *`/backfill-age/status` exposes unprocessed-drawer breakdown*

`GET /backfill-age/status` now returns two additional keys, `unprocessed_drawers` (int) and `unprocessed_reason_codes` (dict, nonzero buckets only), exposing drawers present in `mempalace_drawers` but missing from the AGE backfill checkpoint. Buckets — `added_during_run` / `added_after_run` / `pre_run_unmarked` / `no_filed_at` — distinguish "expected gap from a streaming-cursor snapshot pre-dating new ingest" (the dominant cause on a healthy palace) from "rows the run failed to mark" (which warrants log review). Diagnosis on the live palace: 1,676 `added_during_run` + 1 `added_after_run`, all storyvox ingest landing during the backfill window. Backed by a single CTE+anti-join query with `SET LOCAL statement_timeout='10s'`. Tests in `tests/test_backfill_unprocessed.py`.

## [Unreleased]

### Refactored — 2026-05-28 — *extract direct-SQL KG/wings readers to `kg_reader.py` (seventh slice of #101)*

Seventh slice of the main.py refactor. The read-only direct-SQL helpers behind `/graph` and the `/mcp` `mempalace_kg_stats` fast-intercept — `_kg_path`, `_chroma_path`, `_read_wings_rooms_postgres`, `_read_wings_rooms_direct`, `_read_kg_postgres`, `_read_kg_postgres_stats`, `_read_kg_stats_direct`, `_read_kg_direct` — are now in `kg_reader.py`. **~435 lines extracted; main.py drops from 3955 to 3520.**

- `kg_reader.py` (505 LOC) exports `kg_path()`, `chroma_path()`, `read_wings_rooms_postgres()`, `read_wings_rooms_direct()`, `read_kg_postgres()`, `read_kg_postgres_stats()`, `read_kg_stats_direct()`, `read_kg_direct()`, plus a private `_config()` accessor that lazy-imports `mempalace.mcp_server` to avoid the load-time cycle (same trick `postgres.py` uses for `db_errors`).
- `main.py` re-exports under the `_`-prefixed names so existing call sites + tests that `main._read_kg_*` / `main._kg_path` / `main._chroma_path` keep working.
- `tests/test_graph_wings_dispatch.py` updated: 13 patch sites rewritten from `patch.object(main, "_mp")` + `patch.object(main, "_read_*")` to `patch.object(kg_reader, "_config", return_value=_Cfg(...))` + `patch.object(kg_reader, "read_*", …)`. Required because the intra-module dispatchers (`read_wings_rooms_direct` → `read_wings_rooms_postgres`, `read_kg_direct` → `read_kg_postgres`, `read_kg_stats_direct` → `read_kg_postgres_stats`) call their helpers via `kg_reader`'s namespace, bypassing main's re-exports — same dynamic the postgres slice (4th) hit.
- `tests/test_mcp_fast_intercept.py` and `tests/test_backfill_unprocessed.py` unchanged — the fast-intercept tests patch `main._read_kg_postgres_stats` which is consumed by `_fast_mcp_kg_stats_payload` (in the freshly-extracted `fast_intercept.py` per slice 6, which lazy-imports back into main), and the backfill test exercises `_backfill_unprocessed_breakdown` (deliberately kept in main.py, different concern — backfill state, not KG-read).
- Issue #130 filed for a dead `total_sources = 0` assignment in `_fast_mcp_mined`, spotted while surveying the daemon-tools cluster pre-pivot — out of scope for this slice per "file issues, don't fix in refactor PRs".
- 495 tests pass / 1 skipped — same baseline as the prior slices. No regressions.

Cumulative #101 progress: ~1350 lines extracted from main.py across seven slices (bench_lock.py, canaries.py, db_errors.py, postgres.py, daemon_tools.py, fast_intercept.py, kg_reader.py). main.py at 3520 lines — closing in on the issue's 2000-line target. Largest remaining cohesive clusters: `/backfill-age` route + helpers (~250 LOC), `/repair` route (~160 LOC), `_call` retry-on-HNSW dispatch (~100 LOC), auth/viz-session helpers (~70 LOC).

### Refactored — 2026-05-28 — *extract postgres helpers to `postgres.py` (fourth slice of #101)*

Fourth slice of the main.py refactor. The postgres-connection helpers (`_DaemonToolError`, `_RPC_*` codes, `_postgres_dsn`, `_require_postgres`, `_connect_postgres`) — used by every daemon-native MCP tool — are now in `postgres.py`. ~95 lines extracted.

- `postgres.py` exports `_DaemonToolError`, `_RPC_INVALID_PARAMS`/`_RPC_BACKEND_DOWN`/`_RPC_INTERNAL`, `postgres_dsn()`, `require_postgres()`, `connect_postgres()`.
- `main.py` re-exports under the `_`-prefixed names existing call sites use.
- 3 test files updated via sed: `patch.object(main, "_postgres_dsn", …)` → `patch.object(postgres, "postgres_dsn", …)` (24 patches across `test_daemon_native_tools.py`, `test_db_error_integration.py`, `test_observability_hooks.py`).
- `connect_postgres` now uses a lazy `import db_errors` inside the OperationalError catch (avoids circular import at module-load time).

Cumulative #101 progress: **~470 lines extracted from main.py across four slices** (bench_lock.py, canaries.py, db_errors.py, postgres.py). The daemon-native MCP tools themselves (`_fast_mcp_rooms_*`, `_fast_mcp_mined`, `_fast_mcp_wakeup`, the `_DAEMON_NATIVE_TOOLS` dispatch table) remain in main.py for now — they touch the `/mcp` route handler closely and want their own coordinated extract if the file size keeps growing.

### Refactored — 2026-05-28 — *extract DB-error ring buffer to `db_errors.py` (third slice of #101)*

Third slice of the main.py refactor. The DB-error observability ring buffer (#97/#99/#108/#110) — bounded deque, lock, classifier, recorder, summarizer — is now in `db_errors.py`. ~125 lines extracted; tests pass *unchanged* (71 affected tests all green on first try) because:

- The deque + lock are module-level objects shared by reference; tests that mutate `main._DB_ERROR_LOG.clear()` or `main._DB_ERROR_LOG.append(...)` reach the same underlying object via the re-export.
- The intra-module call from `record_db_error` to `classify_db_error` now lives inside `db_errors.py`'s namespace, but no test patches `_classify_db_error`, so the re-export is sufficient.

Cleanest slice in the refactor sequence — no test churn at all.

Cumulative #101 progress: ~375 lines extracted from main.py across three slices (bench_lock.py, canaries.py, db_errors.py). Remaining slice candidates: postgres helpers (`_postgres_dsn` / `_require_postgres` / `_connect_postgres`) — kept in main.py for now because they're heavily test-mocked via `patch.object(main, "_postgres_dsn", …)` and moving them requires updating ~10+ test patches.

### Refactored — 2026-05-28 — *extract startup canaries to `canaries.py` (second slice of #101)*

Second slice of the main.py → multi-module refactor (#101). The mempalace freshness canary (#92/#116) and postgres-memcg pressure canary (#97) are now in `canaries.py` — 4 functions, ~165 lines, single concern (passive startup observability via journalctl).

- `canaries.py` exports `newest_mempalace_mtime()`, `log_mempalace_canary()`, `postgres_memcg_status()`, `log_postgres_memcg_canary()`.
- `main.py` re-exports under the `_`-prefixed names existing call sites use (`from canaries import log_mempalace_canary as _log_mempalace_canary` etc.).
- 2 test files (`test_mempalace_canary.py`, `test_observability_hooks.py`) updated: `patch.object(main, "_postgres_memcg_status", …)` → `patch.object(canaries, "postgres_memcg_status", …)` and similar for `_newest_mempalace_mtime`. The intra-module call from `log_*_canary` to the helper doesn't go through `main`'s namespace, so the patch must target the new module directly.
- 495 tests pass, no regressions.

Cumulative #101 progress: ~250 lines extracted from `main.py` across two PRs (#126 bench-lock, this slice). Next slices remain: postgres helpers (`_postgres_dsn` / `_connect_postgres`) + DB-error ring buffer (`_record_db_error`) — these are coupled via the OperationalError-recording pattern and want a coordinated extract.

### Added — 2026-05-28 — *`scripts/deploy.sh` detects mempalace-db config drift (#122)*

After #117 merged postgres tuning + a 6 GiB cgroup ceiling, the running container kept its old 3 GiB limit + 4 GB `shared_buffers` until manually applied. The deploy script reported "✓ deploy complete" all the while, masking the persistent OOM risk.

`deploy.sh` now adds an optional step (fires when `mempalace-db/docker-compose.yml` exists) that:

- Reads `mem_limit:` from `docker-compose.yml` and compares to the container's actual `HostConfig.Memory`. Mismatch → loud warning with the exact `docker update --memory=... mempalace-db` command (zero-downtime fix).
- Compares the committed `postgresql.conf`'s `shared_buffers` + `effective_cache_size` against the running settings (`SHOW <name>`). Mismatch → warning with the recreate command for the next maintenance window.

Both checks are observational — the script doesn't auto-recreate (per `mempalace-db/README.md`'s "schedule alongside a maintenance window" policy). The warnings make the drift visible so operators don't deploy code that depends on tuning that hasn't actually taken effect.

This closes the gap that #117's deploy hit: postgres config files merged but unapplied, with continued OOMs invisible to the deploy script's smoke test.

Closes [#122](https://github.com/techempower-org/palace-daemon/issues/122). The legacy-container detection question (#123) remains open for follow-up.

### Fixed — 2026-05-28 — *`scripts/deploy.sh` verifies deployed VERSION matches local main.py (#119)*

Today's 1.9.0 deploy reported "✓ deploy complete" with the daemon still on `VERSION = 1.8.4`. Cause: Syncthing on familiar was idle, so the restart happened on stale code; the script's `/health` check only verified availability, not which code answered.

`deploy.sh` now extracts `VERSION` from `main.py` (the same file the daemon imports) and compares to the daemon's reported `/health.version` after restart. Mismatch → loud warning with a pointer to `scripts/rsync-palace-daemon.sh` (#114). The script doesn't fail on mismatch (some legitimate cases want a slow deploy through multiple daemon restarts), but the warning is impossible to miss in the terminal output.

Also tightened the `/health` poll so it parses the body even on 503 — useful during crash_loop windows where the daemon's response is still JSON, just with a non-2xx status.

Closes [#119](https://github.com/techempower-org/palace-daemon/issues/119).

### Fixed — 2026-05-28 — *mempalace canary walks the package tree instead of reading __init__.py (#116)*

The 1.9.0 deploy verification surfaced a false-positive WARN from `_log_mempalace_canary`:

```
mempalace canary: /home/jp/Projects/memorypalace/mempalace/__init__.py
(mtime 2026-05-22T08:40:13, age 6.1d, warn-threshold 24.0h) — stale
```

But `searcher.py` (May 28) and `cross_encoder_rerank.py` (May 28) were fresh — `__init__.py` was just untouched in today's PRs. The canary's choice of file made it a poor signal for whole-package freshness.

New `_newest_mempalace_mtime()` helper walks the mempalace package directory and reports the newest `.py` file's mtime. The log line now names the newest file's basename so operators can confirm which module triggered the freshness signal:

```
mempalace canary: newest .py = searcher.py (mtime 2026-05-28T09:16:10, age 2.1h, warn-threshold 24.0h)
```

14 tests in `tests/test_mempalace_canary.py` (was 10, +4 for the tree-walk helper covering missing __file__, empty walk, multi-file mtime selection, and subdirectory recursion).

Closes [#116](https://github.com/techempower-org/palace-daemon/issues/116).

`deploy.sh` now extracts `VERSION` from `main.py` (the same file the daemon imports) and compares to the daemon's reported `/health.version` after restart. Mismatch → loud warning with a pointer to `scripts/rsync-palace-daemon.sh` (#114). The script doesn't fail on mismatch (some legitimate cases want a slow deploy through multiple daemon restarts), but the warning is impossible to miss in the terminal output.

Also tightened the `/health` poll so it parses the body even on 503 — useful during crash_loop windows where the daemon's response is still JSON, just with a non-2xx status.

Closes [#119](https://github.com/techempower-org/palace-daemon/issues/119).

### Added — 2026-05-28 — *`scripts/rsync-palace-daemon.sh` — backup deploy for the daemon itself (#114)*

Companion to `scripts/rsync-mempalace.sh` (#95). Today's 1.9.0 deploy exposed the gap: `scripts/deploy.sh` push + restart succeeded, but Syncthing on familiar was idle with a 6-day-old palace-daemon snapshot, so the daemon restarted on the old `VERSION = "1.8.4"` code. Manual `rsync -az --delete` from katana → familiar unblocked the deploy. This script automates that fallback path so the next Syncthing failure doesn't require ad-hoc shell.

Mirrors `rsync-mempalace.sh`'s shape exactly: same `deploy.conf` env knobs, same step counter, same exclude list (plus `.claude/` for palace-daemon's local agent state). Auto-detects local dir via `git rev-parse --show-toplevel` so it works from any subdirectory.

Closes [#114](https://github.com/techempower-org/palace-daemon/issues/114).

## 1.9.0 — 2026-05-28

### Release theme — *canonical predicate vocabulary collapse + the deploy/observability scaffolding around it*

The 2026-05-28 work covered four interlocking arcs:

1. **Canonical predicate vocabulary collapse** (#75 / #77 / #85, plus mempalace #290 / #292 / #293 / #295) — the production RELATION edge vocabulary went from ~64k freeform LLM strings to 40 canonicals + ~195 retained code-token raws. Migration applied to 1.76M edges at ~63k edges/sec via set-based postgres UPDATE on the AGE backing table. GPU-accelerated MiniLM embedding (onnxruntime-gpu on a 2080 Ti) for ~65× speedup over CPU. Latency half of #80 closed via mempalace#292's directional-cypher fix (~100× faster hybrid call: 3.3 s p50 → 1.5 s live).

2. **Daemon-native MCP tools for daemon-strict mode** (#93 / closes mempalace#285 / closes #89) — six new tools (`mempalace_rooms_{list,add,rename,remove}`, `mempalace_mined`, `mempalace_wakeup`) that close the gap where the mempalace CLI's `cmd_rooms`/`cmd_wakeup`/`cmd_mined` were opening local ChromaDB clients and silently breaking under daemon-strict mode. Companion `_connect_postgres()` helper introduces BACKEND_DOWN error mapping that the observability work then leans on.

3. **Deploy resilience** (#92) — three-part response to the morning Syncthing outage that left 1.5 hours of mempalace work undeployed: `scripts/rsync-mempalace.sh` (backup deploy), startup mempalace canary log line, Syncthing keepalive systemd timer.

4. **DB-error observability + postgres OOM canary** (#97 / #108 / #110) — bounded ring buffer in `/health.db_errors` populated from every daemon-side postgres path, plus `postgres_memcg` field + startup canary log so the next OOM is visible in journal before the cgroup limit bites.

Plus a long tail of smaller fixes: shim retirement (#89/#90), `.pth` installer retirement (#88), README catch-up (#91), deploy-conf loud-failure (#100), bench-active lock for benches (#104), `fusion_mode` passthrough (#105), Stop-hook canonical-topic forwarding, CLI rooms-routing, kg-extract worker retry, and 27+ tests across 7 new test files.

Net: **+~3000 lines on main, +480 tests** (was 396 → 480 at end of day).

### Added — 2026-05-28 — *db_errors ring buffer also populated from /search/keyword + /graph + /backfill-age/status (#110)*

Follow-up to #108. Three more HTTP endpoint paths used direct `psycopg2.connect` without recording on `OperationalError`:

- **`/search/keyword`** (~main.py:2737) — the BM25 keyword endpoint
- **`/graph`** wing/room count helper (~main.py:2982) — outer try/except degraded gracefully but swallowed the OperationalError unrecorded
- **`/backfill-age/status`** (~main.py:3985) — same shape as `/graph`'s swallowing pattern

All three now wrap the `psycopg2.connect(dsn, ...)` call in a try/except that calls `_record_db_error(e)` and re-raises. The outer graceful-degradation behaviour is preserved.

No new tests; the wrap-and-record pattern is identical to #108's `test_connect_failure_records_error` which already pins the behaviour.

Closes [#110](https://github.com/techempower-org/palace-daemon/issues/110).

### Added — 2026-05-28 — *`bench-active.lock` pauses auto-mine during external bench runs (#104)*

External bench runs (SME LongMemEval, candidate-strategy ablation, etc.) drive the daemon hard. The WatcherService-spawned auto-mine running concurrently with the bench contributed to today's morning postgres OOMs (#97, #102) and the daemon SIGTERM cycle root-caused upstream. This lands a file-lock contract so the bench runner can pause auto-mine without restarting the daemon (which would be catastrophic mid-bench).

- **Lock file**: default `<palace_data_dir>/.bench-active.lock`; override via `PALACE_BENCH_LOCK_PATH`.
- **Daemon behavior**: `WatcherService._internal_mine` checks `_bench_lock_active()` at every spawn. If present and fresh, the daemon **skips** spawning a new mine and logs a single INFO line (`watcher: auto_mine_paused (reason=...)`). Doesn't fail; just defers until the next watch event after the bench finishes.
- **Stale-lock auto-cleanup**: a lock older than `PALACE_BENCH_LOCK_MAX_AGE_SECONDS` (default 6 h) is ignored, so a crashed bench can't wedge auto-mine indefinitely.
- **`scripts/bench-lock.sh`** — operator/bench-runner CLI:
  ```
  scripts/bench-lock.sh acquire    # touch the lock
  scripts/bench-lock.sh release    # remove the lock
  scripts/bench-lock.sh status     # present/absent + age
  ```
  Picks the lock path the same way the daemon does (`PALACE_BENCH_LOCK_PATH` env, else `$PALACE_DATA/.bench-active.lock`, else `/srv/mempalace-data/palace/.bench-active.lock`).
- **9 tests** in `tests/test_bench_lock.py` covering path resolution (env override, default, fallback when `_mp._config` is unavailable), lock detection (present/absent), stale-lock auto-ignore, custom max-age override + non-numeric fallback, and graceful degradation on unreadable paths.

Closes [#104](https://github.com/techempower-org/palace-daemon/issues/104). The companion change on the SME side (touch the lock around each bench run) is tracked upstream.

### Added — 2026-05-28 — *`/search/hybrid` accepts `fusion_mode` (#105)*

mempalace#162 (merged as #295) added `fusion_mode="rrf"` as an opt-in alongside the default convex blend in `search_memories`. The internal A/B finding favors convex on a 3K-drawer local palace, but the corpus-level test that matters needs the production 402K-drawer palace. This adds the daemon-side surface so callers can pass `fusion_mode` through `/search/hybrid`:

```json
POST /search/hybrid
{
  "query": "...",
  "fusion_mode": "rrf"   // optional; "convex" default
}
```

Forward-compatible: the daemon accepts and forwards `fusion_mode` via the existing `mempalace_search` MCP envelope. End-to-end effect is gated on **mempalace#302** (companion change adding `fusion_mode` to the MCP input schema + threading through `tool_search` to `search_memories()`). Until that lands, the value is dropped by mempalace's MCP whitelist — the daemon-side accept/validate is in place so when mempalace#302 ships, no further palace-daemon change is needed.

6 tests in `tests/test_search_hybrid_fusion_mode.py` covering: omitted (not forwarded), convex (forwarded), rrf (forwarded), invalid string (400), non-string (400), and explicit null (treated as omitted).

Closes [#105](https://github.com/techempower-org/palace-daemon/issues/105).

### Fixed — 2026-05-28 — *db_errors ring buffer populated from fast-status path + fast-intercept fallback (#108)*

#99 landed the DB-error ring buffer and `_connect_postgres()` records, but three daemon-side paths still touched postgres without recording on failure: `_fast_status_payload` (direct `psycopg2.connect`), the `/mcp` fast-intercept fallback (caught generic `Exception` without classification), and `/status/fast` (calls through `_fast_status_payload`). Net effect: a postgres flap could leave `/health.db_errors.by_pattern` empty while the daemon logged the warning, undercutting the observability promise of #97/#99.

- `_fast_status_payload` now wraps `psycopg2.connect()` with a try/except that calls `_record_db_error(e)` on `OperationalError`, then re-raises so existing callers keep their behaviour.
- The `/mcp` fast-intercept's `except Exception` clause now checks for `psycopg2.OperationalError` and records when matched (mirroring the pattern from `/mcp`'s daemon-native dispatch).
- 5 tests in `tests/test_db_error_integration.py` covering both records-on-error paths and the negative cases (missing DSN, non-DB errors) that should *not* populate the buffer.

No behavioural change beyond the ring buffer being populated more completely; HTTP status codes, fallback paths, and log messages are all preserved.

Closes [#108](https://github.com/techempower-org/palace-daemon/issues/108).

### Added — 2026-05-28 — *DB-error observability + postgres memcg pressure canary (#97)*

Today's morning OOM cluster (postgres killed twice inside its docker memcg at 08:57 + 09:19 PDT, surfaced as 26+ `OperationalError: connection is closed` events) was invisible to `/health` — the daemon process stayed up while in-flight queries returned errors. Same silent-failure-under-healthy-surface shape #92 was filed to close, just for the postgres dependency. Three hooks land here so the next time it happens the operator sees it.

- **DB-error ring buffer + `/health` summary.** Every `psycopg2.OperationalError` caught by `_connect_postgres()` or the `/mcp` daemon-native-tools dispatch is classified by surface message and recorded into a bounded deque (max 1000 entries, ~100 KB ceiling). The `/health` response now carries a `db_errors` block:
  ```json
  "db_errors": {
    "total_last_window": 0,
    "window_seconds": 300,
    "by_pattern": {},
    "newest_ts": null
  }
  ```
  Pattern buckets: `in_recovery` / `connection_closed` / `server_closed` / `connection_lost` / `connect_failed` / `timeout` / `other` — matches what the 2026-05-28 journal grep cataloged. Lock-guarded for thread-safe snapshots under concurrent error recording.
- **Postgres memcg pressure canary at startup.** Lifespan logs the postgres container's docker stats: INFO below threshold, WARNING above. Threshold tunable via `PALACE_POSTGRES_MEMCG_WARN_PERCENT` (default 75 %; today's OOMs happened at 81 % sustained so 75 gives ~5-15 min lead time).
- **Postgres memcg in `/health`.** `/health` adds a `postgres_memcg` block (`{container, usage, limit, percent, probed_at}`) when docker stats succeeds. Probe is bounded at 2 s with defensive guards against null fields and TypeError; failure modes degrade gracefully (field omitted, `/health` stays green).
- **Container name override** via `PALACE_POSTGRES_CONTAINER` (default `mempalace-db`), threaded through canary → probe.
- **33 tests** in `tests/test_observability_hooks.py` covering pattern classification (8 cases including `connect_failed` for psycopg2's "connection refused"), ring-buffer windowing + bounding + truncation, docker-stats happy path + 4 failure modes + null-field guards, canary INFO/WARN/skip flows, env-threading, tz-aware UTC timestamps, lock presence, and the `_connect_postgres()` → `_record_db_error()` integration.

Closes [#97](https://github.com/techempower-org/palace-daemon/issues/97); the postgres-memcg-tuning question (raising the cgroup limit so the OOM doesn't happen in the first place) is a separate concern, not addressed here.

### Added — 2026-05-28 — *deploy-resilience: rsync backup + drift canary + Syncthing keepalive (#92)*

The 2026-05-28 Syncthing outage (clean exit at 07:55 PDT, no auto-restart, ~1.5 h of mempalace work undeployed before anyone noticed) exposed three gaps in the deploy story. This change closes all three.

- **`scripts/rsync-mempalace.sh`** — backup deploy path mirroring `scripts/deploy.sh`'s shape. Pushes the local mempalace tree to the deploy host via rsync (`--delete`, `--exclude __pycache__/`, etc.), restarts the daemon, polls `/health`, optionally runs `scripts/verify-routes.sh`. Same env-var + config-file knobs (`PALACE_HOST`, `PALACE_API_KEY`, `MEMPALACE_LOCAL_DIR`, `MEMPALACE_REMOTE_DIR`, etc.) so the existing `scripts/deploy.conf` works unchanged.
- **Daemon-startup drift canary** — `main.py` now logs the deployed `mempalace/__init__.py`'s mtime + age on every restart:
  - INFO when fresh (`mempalace canary: /path (mtime YYYY-MM-DDTHH:MM:SS, age 5.0h, warn-threshold 24.0h)`)
  - **WARNING** when stale beyond the threshold, with a pointer to `scripts/rsync-mempalace.sh`
  - Threshold tunable via `PALACE_CANARY_WARN_HOURS` (default 24)
  - Defensive: missing `__file__` / `getmtime` failure / non-numeric env → log skip, never crash startup
  - 10 tests in `tests/test_mempalace_canary.py` covering fresh / stale / threshold / fallback / failure modes
- **`scripts/syncthing-keepalive/`** — templated systemd unit + timer that probes `syncthing@<user>.service` every 5 minutes and starts it if clean-exited. `Restart=on-failure` on the Syncthing unit wouldn't have caught today's exit (status=0); the keepalive overlay does without modifying the upstream Syncthing unit. README in the directory walks through installation on familiar.

The three together convert silent staleness into a journal-grep-able signal (canary) backed by a working recovery path (rsync) and proactive watchdog (keepalive). See [#92](https://github.com/techempower-org/palace-daemon/issues/92) for the original gap analysis.

### Added — 2026-05-28 — *daemon-native MCP tools for rooms / wakeup / mined (#93)*

Six new daemon-native tools that close the gap mempalace's CLI hit under daemon-strict mode. The CLI commands `mempalace rooms list/add/rename/remove`, `mempalace wake-up`, and `mempalace mined` all opened a local ChromaDB client and silently broke once the local palace was retired. They now route through `/mcp` to the daemon, which is the single writer to the postgres backend.

| Tool | Args | Returns |
|---|---|---|
| `mempalace_rooms_list` | `{}` | `[{name, description, added_at}]` — empty list when the table doesn't exist (`UndefinedTable`) |
| `mempalace_rooms_add` | `{name, description?}` | `{action: "added"\|"updated", name}` — uses the `xmax=0` system column |
| `mempalace_rooms_rename` | `{old, new}` | `{old, new, affected_drawers}` — cascades via the existing `ON UPDATE CASCADE` FK |
| `mempalace_rooms_remove` | `{name}` | `{name, removed: bool}` — refuses with `error.data.referencing_drawers` if any drawer references the room |
| `mempalace_mined` | `{wing?, limit?}` | grouped `{sources_by_wing, wing_filter, total_wings, total_sources}` |
| `mempalace_wakeup` | `{wing?}` | `{text, tokens, wing}` — delegates to `mempalace.layers.MemoryStack().wake_up(wing=...)` |

**Implementation notes:**
- Hangs off the existing `/mcp` fast-intercept dispatch; the new `_DAEMON_NATIVE_TOOLS` table is additive.
- JSON-RPC error codes: `-32602` (invalid params), `-32004` (custom: backend down), `-32000` (internal). CLI consumer can branch on failure mode.
- Connection pattern matches `_fast_status_payload()`: `psycopg2.connect(dsn, connect_timeout=3)` + `SET LOCAL statement_timeout` + tight `try/finally`.
- All rooms-mutating tools invalidate the in-process `_canonical_rooms_cache` after success.
- 29 tests in `tests/test_daemon_native_tools.py` covering happy/sad paths for every handler.

Companion mempalace work: [mempalace#285](https://github.com/techempower-org/mempalace/issues/285). Once that ships, the CLI commands will pick these up automatically through `_call_daemon_mcp()`.

### Added — 2026-05-28 — *canonical predicate vocabulary mapping for the RELATION edge type*

Collapses the production graph's predicate vocabulary from ~64k freeform
LLM-derived strings to **40 canonicals + ~195 retained code-token raws**.
Until this landed, the graph leg of `mempalace_search?candidate_strategy=hybrid`
was effectively a no-op — most edges' `relation_type` appeared once,
so traversal couldn't find paths.

Migration applied to the production palace on 2026-05-28 covered
**1,761,790 RELATION edges**, mapping **755,034 (42.9%)** to a canonical
and binning **997,519** as `'other'`. The remaining edges already carried
acceptable code-token raws and were left intact.

**The arc, by PR:**

- **#75** — write seam: new `kg_canonical_writepass` module, guarded by
  the default-OFF `MEMPALACE_KG_CANONICAL_WRITETHROUGH` env knob. Every
  new KG triple now goes through the canonicalizer at write time, so the
  vocabulary stops growing freeform. Includes a dry-run migration tool
  (`scripts/canonical_migration.py`) that emits a remap plan from the
  current edges' `relation_type` distribution.
- **#77** — migration `--apply`: replaces the SystemExit stub with a
  real direct-SQL UPDATE on the AGE backing table. Set-based remap with
  a TEMP `predicate_mapping` table joined into a single
  `UPDATE mempalace_kg."RELATION" ... FROM predicate_mapping` —
  **~63k edges/sec** on the production palace. Per-cypher remap (the
  obvious-but-wrong shape) was previously degrading exponentially due to
  MVCC dead-tuple accumulation; we hit AdminShutdown at batch 8 before
  pivoting. Preserves the original `relation_type` under
  `raw_relation_type` so the migration is idempotent and reversible.
- **#85** — batched `CanonicalMapper.map_predicates(list)` for bulk
  callers — the migration tool was the immediate beneficiary, but any
  future code that needs to map many predicates at once now has a
  proper interface rather than a Python loop over single-string maps.

**Embedding-based mapping path** (used during the production migration):
GPU-accelerated MiniLM-L6 ONNX via `onnxruntime-gpu` on a 2080 Ti gave
~65× faster batched embedding than CPU. Threshold 0.45 cosine. A 30/30
A/B test against the CanonicalMapper short-circuit confirmed batched
output matched single-call output exactly.

### Added — 2026-05-28 — *stage-distinguished KG write-through logging*

Closes [#76](https://github.com/techempower-org/palace-daemon/issues/76).
The single `MEMPALACE_KG_WRITETHROUGH` log line conflated two
independent stages — inline `MENTIONS` extraction and the
extraction-queue path. Operators couldn't tell which was on/off from
the startup log.

- **#78** — startup logs each stage distinctly:
  `KG write-through stages: MENTIONS=on (MEMPALACE_KG_WRITETHROUGH); EXTRACTION_QUEUE=off (MEMPALACE_KG_EXTRACTION_QUEUE)`.
  Truthy spellings (`1`/`true`/`yes`/`on` case-insensitive) accepted;
  everything else (including blank/None) reads as `OFF`. 9 tests + 20
  subtests covering both-on, silent-OFF, all truthy variants, blank/None
  safety.
- **#83** — env-value safety: defends against non-string values (`True`,
  `42`) flowing through `os.environ`-shaped overrides by coercing to
  `str(...)` before `.strip()`. Gemini-flagged on #78; fixed without
  changing observable behaviour.

### Changed — 2026-05-28 — *canonical-mapping modules ship from mempalace*

Closes the loop on the PYTHONPATH-strip footgun. Until 2026-05-28, the
KG write-through worker's bare `from kg_canonical_writepass import ...`
silently fell to an identity-fallback because mempalace's
`_strip_leaked_pythonpath_from_sys_path()` (a defensive ABI-hygiene
measure against multi-Python compiled-extension contamination) removed
palace-daemon's source dir from `sys.path` whenever it had been added
via PYTHONPATH. The workaround was a `.pth` file in the venv's
`site-packages` (since `.pth` entries are added through site-init, not
PYTHONPATH).

- **mempalace#290** ports `kg_canonical_writepass`, `kg_canonical_vocab`,
  and `kg_predicate_norm` into the mempalace package itself — they
  resolve via the editable install, not by sys.path discovery, so the
  strip doesn't touch them.
- **#87** reduces the in-repo files to thin re-export shims
  (`from mempalace.kg_canonical_writepass import *`) so historical bare
  imports keep working. New code is expected to import
  package-qualified directly.

### Removed — 2026-05-28 — *`.pth` installer workaround for the PYTHONPATH-strip*

With the canonical-mapping modules now shipping from mempalace
(see above), the `.pth`-into-venv workaround is no longer needed.
**#88** deletes `scripts/install-canonical-pth.sh` and the call from
both `scripts/deploy.sh` and `scripts/auto-repair-if-empty.sh`. Net 201
deletions, 2 insertions. Also fixes a latent
`[ "$RUN_VERIFY" = "1" ] && TOTAL=6` no-op in `deploy.sh` (the .pth
step had silently bumped base `TOTAL` to 6, making the verify-bumps
clause a no-op) by switching to symmetric `+1` arithmetic matching the
existing `PRE_RESTART_HOOK` conditional. Resolves the workaround
side of [#79](https://github.com/techempower-org/palace-daemon/issues/79).

### Removed — 2026-05-28 — *canonical-mapping shim modules (kg_canonical_writepass / kg_canonical_vocab / kg_predicate_norm)*

Closes [#89](https://github.com/techempower-org/palace-daemon/issues/89). The three thin re-export shims from #87 (`from mempalace.kg_canonical_writepass import *`, etc.) are now retired. The bare top-level imports they preserved had no remaining callers in palace-daemon's tree or in mempalace itself (audited 2026-05-28); the shim's "slated for removal once all callers migrate" comment was the last gate.

- Six callers rewritten to package-qualified imports: `tests/test_kg_canonical_vocab.py`, `tests/test_kg_canonical_writepass.py`, `tests/test_kg_predicate_norm.py`, `scripts/canonical_migration.py`, `scripts/canonical_vocab_report.py`, `scripts/predicate_norm_report.py`.
- The tests' `sys.path` hack (`sys.path.insert(0, _ROOT)`) is no longer needed and is removed alongside the imports.
- Shim files deleted: `kg_canonical_writepass.py`, `kg_canonical_vocab.py`, `kg_predicate_norm.py`.
- Behaviour verified by re-running the 56 affected tests against the new imports — pass-rate identical, since the shims were already a no-op `*` re-export.

### Milestone — 2026-05-25 — *AGE knowledge-graph backfill complete (629k nodes / 5.95M edges)*

The `/backfill-age` endpoint (added in commit `b4016c6`) finished its first
full pass on the 273k-drawer production palace. The AGE graph at
`mempalace_kg` is now fully populated and graph-fused retrieval has real
material to traverse.

**Final stats** (from `GET /backfill-age/status` after the run):

- `drawers_seen`: 364,394
- `drawers_skipped_checkpoint`: 352,951 (idempotent resume — most rows were
  already processed in earlier partial runs by parallel workers)
- `entities_added`: 142,315 (this run; cumulative entity total: 263,982)
- `errors`: 0
- `wall_clock_s`: 3,660.9 (~61 min)
- `returncode`: 0
- `progress_pct`: 100.0

**AGE graph shape now visible** (via `POST /cypher`):

| Layer | Nodes | Edges (outgoing) |
|---|---|---|
| Wing | 89 | 197 `CONTAINS` (→ Room), 3,139 `SHARED_VIA` (tunnel edges) |
| Room | 8 (canonical taxonomy) | 365,481 `CONTAINS` (→ Drawer) |
| Drawer | 365,496 | 5,576,602 `MENTIONS` (→ Entity) |
| Entity | 263,982 | — (leaves) |
| **Total** | **629,575** | **5,945,419** |

What this unlocks now that the graph is populated:

- **`POST /search/age-fused`** (Phase 5, shipped 2026-05-17) — the vector ⊕
  AGE entity-overlap RRF fusion path was effectively vector-only against an
  empty graph for the first week. With 5.58M `MENTIONS` edges live, the
  graph-only candidate set is now meaningful. The +5pp R@5 graph-only lift
  on the n=200 git-derived probe spike should reproduce against the full
  palace — re-running the [age-write-through-spike eval](https://github.com/techempower-org/multipass-structural-memory-eval/blob/feat/rlm-adapter/docs/benchmarks/2026-05-17-age-write-through-spike.md)
  is the next planning item.
- **`POST /cypher`** — entity-anchored Cypher queries are now production-
  viable. `MATCH (d:Drawer)-[:MENTIONS]->(e:Entity {name:'familiar'})
  RETURN d` returns real candidate sets, not empty rows.
- **`mempalace_walk_palace`** (MCP tool) — wing/room/entity walks at
  depth 2–3 return non-trivial subgraphs.
- **`GET /graph`** still uses the legacy sqlite KG path; switching it to
  read from AGE is a pending follow-up (sqlite KG is now a stale shadow of
  the AGE state).

**Roadmap follow-ups**:

1. Investigate the 4-drawer discrepancy (`total=364,398` vs `seen=364,394`)
   — likely NULL-content or unicode rows the entity extractor rejected.
   Probably surface as a counter in `/backfill-age/status`.
2. Re-run the age-fused eval against the full palace and capture lift
   numbers in a new benchmark doc under `multipass-structural-memory-eval`.
3. Switch `GET /graph`'s KG section from `knowledge_graph.sqlite3` to a
   live AGE `MATCH (e:Entity) RETURN e LIMIT N` (the daemon already has
   the cypher path internally).
4. Caddy reverse proxy at `palace.jphe.in` returned 502 during this session
   while the daemon was healthy on `localhost:8085` — investigate whether
   upstream timeout / health check is tripping during long-running graph
   queries.

### Added — 2026-05-24 — *Gzip-NCD novelty scoring at drawer write time*

Implements [#45](https://github.com/techempower-org/palace-daemon/issues/45),
derived from the True Memory paper (arXiv:2605.04897, Section 5.3).

- **New module `novelty.py`** — pure-stdlib gzip-NCD scorer. Computes
  Normalized Compression Distance between incoming drawer content and a
  rolling window of recent drawers in the same wing/room. No model deps
  — uses Python's `gzip.compress()` as the scoring function.
- **Wired into `POST /memory`**: novelty scoring runs in parallel with
  the drawer write via `asyncio.gather`, adding zero latency to the
  write path. The response gains a `novelty` block with
  `{enabled, novelty_score, window_size, most_similar_index, status}`.
- **Tag, not a gate**: all drawers are stored regardless of score. The
  `novelty_score` (0=duplicate, 1=novel) is informational metadata for
  downstream retrieval boosting or curation UIs.
- **Toggle**: `PALACE_NOVELTY_ENABLED` env var (default: `"true"`). Read
  live per-request. Window size: `PALACE_NOVELTY_WINDOW` (default: `20`).
- **Graceful fallback**: if the list-drawers call fails, returns
  `novelty_score=1.0` with `status=failed` — the write succeeds either
  way.
- **Tests**: 27 cases in `tests/test_novelty.py` covering NCD math,
  env-var gating, window configuration, edge cases, and async
  integration with mocked `_call`.

### Added — 2026-05-24 — *FlashRank cross-encoder reranking (spike)*

Spike for [techempower-org/familiar.realm.watch#43](https://github.com/techempower-org/familiar.realm.watch/issues/43).
All four `/search*` endpoints now run a neural-rerank pass after
hybrid retrieval and before the response leaves the daemon.

- **New module `rerank.py`** — lazy-loaded singleton FlashRank ranker
  (`ms-marco-TinyBERT-L-2-v2`, ~4 MB ONNX, CPU-friendly). Cached for the
  daemon's lifetime; ~90–100 ms cold load, ~15–40 ms per request for
  n ≤ 20 hits.
- **Endpoints touched**: `/search`, `/search/hybrid`, `/search/keyword`,
  `/search/age-fused`. The reranker pulls `text` (or `document` for
  graph-only stubs) from each hit, scores against the query, and reorders
  in place. Graph-only stubs with no rerankable text sink to the tail.
- **Response contract preserved**: same `results` list, same per-hit
  fields. Each hit gains a `rerank_score` float (numpy scalars coerced
  to JSON-safe Python floats). A new `rerank` block attaches to the
  response with `{enabled, model, n_input, n_reranked, latency_ms, status}`.
- **Toggle**: `PALACE_RERANK_ENABLED` env var (default: `"true"`). Read
  live per-request so operators can flip via systemd `Environment=` +
  restart without a code change. Model override: `PALACE_RERANK_MODEL`.
- **Graceful fallback**: import failure, missing model, or a ranker
  exception during the request all return the original ordering plus
  `status=failed` + reason. The endpoint never hard-errors on rerank
  trouble.
- **Tests**: 15 cases in `tests/test_rerank.py` covering env-var gating,
  empty/None input, graph-stub handling, response-shape preservation,
  load-failure fallback, and a live smoke test against the real ONNX
  model (auto-skipped when `flashrank` isn't installed).
- **Requirements**: `flashrank>=0.2.10` added to `requirements.txt`.

### Added — 2026-05-23 — *Crash-loop detection + `monitor.py`*

Cherry-picked from upstream (`rboarescu/palace-daemon`, implements
[#21](https://github.com/rboarescu/palace-daemon/issues/21)):

- **Crash-loop detection**: tracks restart timestamps in
  `~/.cache/palace-daemon/restart_history.json`. If 3+ restarts occur
  within a 600s rolling window, `/health` returns
  `{"status": "crash_loop", ...}` with HTTP 503.
- **`monitor.py`**: standalone live dashboard that polls `/health`,
  `/stats`, and `/repair/status`. ANSI terminal UI with alerts on
  unreachable, degraded, drawer-count drops, and active repairs.
- Retired `patches/mcp_server_get_collection.patch` — the retry-on-
  cache-failure logic was absorbed into mempalace 3.3.5's
  `_get_collection_chroma` backend.
- **Crash-loop extras** (completes #21 spec): configurable thresholds
  via `PALACE_CRASH_LOOP_THRESHOLD_COUNT`, `_SECONDS`, and
  `_RECOVERY_SECONDS` env vars; auto-exit degraded after 30min clean
  uptime; desktop-notify via `notify-send` on crash-loop detection.
- **Verified backups**: `/backup` now runs `PRAGMA integrity_check` and
  a smoke retrieval on the snapshot; returns `{integrity, smoke_test,
  rows_sampled, status}`.
- **`_READ_TOOLS` sync**: added `mempalace_list_tags`,
  `mempalace_memories_filed_away`, `mempalace_walk_palace`; sorted
  alphabetically; synced against mempalace 3.3.5.
- **Unified routing audit**: all client write paths verified to route
  through daemon HTTP API — no bypasses found.
- **`monitor.py` docs**: added Scripts & tooling table to README.

### Changed — 2026-05-22 — *`/admin/refresh-rooms` response now includes `count`*

Clears the existing `TODO` at `main.py:1488`. The endpoint already
existed (added with the canonical-room validation in Phase 1D,
2026-05-14) but the inline comment still flagged it as outstanding
and the response lacked a count. This change:

- Drops the stale `(TODO)` comment.
- Sharpens the docstring to spell out the cache-clear-then-eager-
  rebuild sequence and reaffirm the single `X-API-Key` auth model
  (no separate admin token — palace-daemon has 27 endpoints, all
  routed through `_check_auth`).
- Adds a `count` field to the JSON response (`{refreshed, rooms,
  count}`) so callers can verify shape without re-counting.
- Adds `tests/test_admin_refresh_rooms.py` — 7 regression tests
  covering cache-clear-before-rebuild ordering, response shape,
  POST-only routing, and `X-API-Key` auth (correct/wrong/missing).

### Added — 2026-05-17 — *`/search/age-fused` endpoint: vector ⊕ AGE graph fusion*

Phase 5 of the multi-project AGE-integration plan (Phases 1-4 + 6 land on
`techempower-org/mempalace:feat/age-kg-parity`). Adds a new POST endpoint
that combines mempalace's vector retrieval with AGE entity-overlap on the
write-through knowledge graph populated by `mempalace.kg_writethrough` +
`mempalace.backfill_age`. Returns RRF-merged results so callers that want
graph-aware retrieval don't have to fuse client-side.

- `POST /search/age-fused` — body: `{query, wing?, room?, limit, graph_top_k,
  fusion_k, include_trace}`. Pipeline:
  1. Vector retrieval via existing `mempalace_search` MCP path (over-fetches
     so RRF has more candidates).
  2. Query entity extraction — tries `sme.extractors.regex.extract` first,
     falls back to `mempalace.kg_writethrough._builtin_regex_extractor`.
  3. AGE lookup — `MATCH (d:Drawer)-[r:MENTIONS]->(e:Entity {name})` for
     each query entity; sum `r.count` per drawer.
  4. RRF fusion — combines vector + graph ranks via `1 / (k + rank)`.
  5. Returns hits with `matched_via ∈ {vector, graph, both}` and `rrf_score`.
- Graceful degradation: missing `MEMPALACE_POSTGRES_DSN` → vector-only with
  warning trace. Empty AGE graph / no extractable entities → vector-only.
  Per-entity Cypher errors → skip that entity, continue.
- `_load_age_extractor()` — cached extractor loader; SME's regex extractor
  preferred for richer two-pass capture, mempalace's builtin as fallback.

Cited from `techempower-org/multipass-structural-memory-eval@28ae3f1`: the
AGE write-through spike on n=200 git-derived probes showed graph-only beats
vector by +5pp R@5 and fusion adds another +4pp on top (file-level vectors).
This endpoint lands that retrieval pattern in production code path, gated
behind the new endpoint so vector-only behavior on the default `/search`
is preserved.

Caveats:
- 503 when `MEMPALACE_BACKEND` is not `postgres`.
- Graph-only hits return a minimal stub (`document=None`); callers fetch
  full drawers via `/memory/{id}` if they need the body.

### Added — 2026-05-15 — *woven warnings/errors pipeline (mempalace#86 daemon side)*

Propagates the new `warnings: list[str]` / `errors: list[str]` fields that
mempalace#86 introduces on drawer-write responses through the daemon's
HTTP surface, and surfaces them inline in the themed `systemMessage` line
that the hook already emits.

- `messages.ensure_warnings_fields(payload)` — shape-normalizer used by
  `/memory` and `/silent-save` to guarantee `warnings` and `errors`
  arrays are present on every write response, even when paired with an
  older mempalace that doesn't emit them. Graceful degradation: no
  crash, just empty lists.
- `messages.save_ok(count, themes, warnings, errors)` — leading glyph now
  reflects the actual outcome: `✦` clean / `⚠` warning / `✕` failed.
  Warning and error texts render on an indented secondary line so they
  read naturally inside the existing chain output.
- `clients/hook.py` — `_theme_save_ok`, `_theme_save_fail`, and
  `_theme_precompact_save` all parse the new fields out of the response
  and render the same `glyph + chain + indented-note` shape. Helper
  functions `_extract_inner` and `_split_outcome` factor the parsing so
  the JSON-RPC envelope and the already-unwrapped `/memory` shape both
  feed the same renderer.
- Tests at [`tests/test_warnings_pipeline.py`](tests/test_warnings_pipeline.py)
  cover the normalizer, the themed `save_ok` body, and the hook renderers
  for each of clean / warn / error.

Visible outcome: when a Stop-hook write hits a non-canonical room (or
HNSW rebuild rejects the write, or any other warning condition mempalace
chooses to surface), the user sees:

```
⚠ Saved with warning — palace → wing:X → room:sessions → drawer:abc@08:48
    room 'diary' is not canonical (canonical: sessions). accepted as-is.
```

instead of the previous silent-failure-then-discover-it-days-later pattern.

### Fixed — 2026-05-15 — *`/graph` wing counts stale after postgres cutover*

`/graph` was reporting wing/room drawer counts from the legacy
`chroma.sqlite3` snapshot even when `MEMPALACE_BACKEND=postgres`. Under
postgres the chroma file is a frozen pre-migration store that no longer
receives writes, so counts ratchet down to whatever was present at
cutover and never refresh — `familiar_realm_watch` reported 25 drawers
in `/graph` against 235 live in postgres (~10× stale).

`_read_wings_rooms_direct` now dispatches by `_mp._config.backend`:
under postgres it runs two cheap `GROUP BY` queries against the indexed
`wing` and `(wing, room)` columns of `mempalace_drawers` (~150 ms each
on the canonical 270K-drawer palace, well under the previous chroma
direct-read budget — small enough to compute live on every call rather
than cache). Under chroma the original sqlite path is preserved.
`_read_kg_direct` also short-circuits to empty under postgres backend
(the live KG is in AGE; the sibling sqlite is the same kind of
pre-migration leftover) so `/graph.kg_entities` no longer surfaces
frozen snapshot data.

Tests at `tests/test_graph_wings_dispatch.py` pin the dispatch and
verify the chroma sqlite path is never opened under postgres.

### Added — 2026-05-13 / 2026-05-14 — *hybrid retrieval endpoints + postgres-direct surface*

After the [techempower-org/mempalace](https://github.com/techempower-org/mempalace) substrate cutover to Postgres + pgvector + Apache AGE landed (2026-05-13/14), the daemon needed to expose the new backend's capabilities over HTTP. Four endpoints added, all postgres-backend-gated (return 503 if `MEMPALACE_BACKEND=chroma`):

- **`POST /search/hybrid`** — vector ∪ BM25 ∪ AGE graph-expanded candidates, hybrid-reranked. Routes through `mempalace.searcher.search_memories(candidate_strategy="hybrid")`. Accepts `query`, optional `wing`, optional `room` (validated against `mempalace_canonical_rooms`), `limit` (1..100), `include_trace` for per-source counts + latencies. Each hit gets a `matched_via` field naming the source (`vector` / `bm25_postgres` / `graph_seeded` / `graph_ner`).
- **`POST /search/keyword`** — postgres-native BM25 only. `tsvector` query via `plainto_tsquery` + ILIKE fallback for underscore identifiers (the `pg_advisory_xact_lock` class of identifier that `to_tsquery` tokenizes wrong). Cheaper than `/search/hybrid` when the caller wants only lexical matches; mirrors the chromadb-era `_bm25_only_via_sqlite` semantics.
- **`POST /cypher`** — direct AGE graph query path. Takes a Cypher string + optional params, returns serialized rows. Behind `PALACE_DAEMON_API_KEY` like every write endpoint. Enables knowledge-graph tooling that needs to traverse the graph without going through MCP.
- **`POST /embed`** — direct embedding endpoint. Wraps `mempalace.embedding.get_embedding_function()` to return vectors for arbitrary text. Used by upstream tools (familiar-side reflection writers, multipass eval adapters) that need stable embeddings without owning an ONNX runtime.

`/memory` now normalizes wing slug (the Phase 1A migration that landed in mempalace) and validates room against the canonical 7-room set at the boundary — returns 400 with the valid set if the caller misuses one.

### Added — 2026-05-14 / 2026-05-15 — *deploy-palace-daemon.sh; broader operational tooling*

- **[`ops/scripts/deploy-palace-daemon.sh`](ops/scripts/deploy-palace-daemon.sh)** — one-shot deployer. Rsyncs to `/var/tmp/palace-daemon-src` (avoiding /tmp tmpfs full conditions that bit us once), then sudo-rsyncs into `/mnt/raid/projects/palace-daemon/`, pip installs requirements into the existing venv at `~/.local/share/palace-daemon/venv`, `systemctl restart palace-daemon`, then polls `/health` until ready. Replaces the previous syncthing-based "edit on katana, syncthing mirrors to disks" deploy flow.
- **Why deploy-script instead of syncthing**: 2026-05-14 03:33 UTC, syncthing produced a `main.sync-conflict-*.py` against disks's older copy, and during conflict resolution the `.git` directory on katana ended up missing `HEAD` + `config` with `objects/` holding unresolvable deltas. Recovered via fresh clone; `~/Projects/.stignore` now globally excludes `.git` to prevent recurrence. Documented in mempalace memory note `reference_pgvector_lazy_index_race.md` adjacent. The takeaway: syncthing is not a deploy primitive for git-tracked work.

### Operational notes — 2026-05-14

- **`PALACE_MAX_WRITE_CONCURRENCY` bumped 1 → 2** (`79a3949`) and hook default `mine_timeout_s` 30 → 60 — concurrent mines from multiple Claude sessions were occasionally timing out under the postgres backend's `CREATE INDEX` window. Raised the cap once the mempalace-side `pg_advisory_xact_lock` fix (mempalace fork commit `4566f8a`) made the lazy-index race deterministic.
- **Remote URL** migrated from `jphein/palace-daemon` to `techempower-org/palace-daemon`. Old jphein URLs redirect but emit a push warning.

### Fixed — 2026-05-11 / 2026-05-12 operational debugging session

A long debugging session against the disks palace surfaced (and fixed)
six structural issues in palace-daemon. Documented here grouped by issue
number for easy navigation.

- **`clients/hook.py` never sent `X-API-Key`** (1a843ca). Daemon was
  configured with `PALACE_API_KEY` but the hook built every `/mcp` and
  `/mine` request with only `Content-Type`. Every hook save 401'd while
  the broad `except Exception` logged "daemon unreachable", actively
  misdirecting diagnosis. Added `_request_headers()` helper that pulls
  from env; split `HTTPError` from `URLError` so 4xx/auth failures
  no longer impersonate transport failures.

- **`#7` `clients/mempalace-mcp.py` had the same swallow pattern**
  (009694b). Caught `urllib.error.URLError` as "Daemon unreachable" —
  HTTPError is a subclass of URLError, so 401s silently surfaced as
  "unreachable" via the same trap. Split into explicit HTTPError handler
  with code+reason in the message.

- **`#8` ChromaDB SIGTERM corruption** (e714c76). Chromadb 1.5.x
  PersistentClient has no clean `close()` (chroma-core/chroma#5868).
  systemd SIGTERM was killing the daemon mid-flush, leaving the HNSW
  segment in partial-flush corruption (non-empty `data_level0.bin`,
  missing index metadata file). Lifespan shutdown now: cancels the
  watchdog task with timeout, drops cached client+collection refs,
  `gc.collect()`, then `await asyncio.sleep(2.0)` to give chromadb
  background flush threads a chance to finish before exit. Stop time
  dropped from 30s SIGKILL to 2.3s clean shutdown.

- **`#9` `/repair?mode=rebuild` deadlocked indefinitely** (053a36c).
  `rebuild_index()` instantiates a fresh `ChromaBackend()` →
  `PersistentClient` against the same palace path, but the daemon's
  cached `PersistentClient` was still holding the sqlite filelock.
  The new client waited forever. Cache is now cleared (with gc + 0.5s
  sleep) BEFORE invoking `rebuild_index` so the new client can acquire
  the filelock cleanly.

- **`#10` Silent degradation when `hnswlib` is absent** (255cace).
  ChromaDB has no error path for missing hnswlib — it falls back to
  brute-force on in-memory batches with no log line, and the persistence
  layer (which needs `hnswlib.Index.save_index`) becomes unreachable so
  no segment files ever get written. We burned ~2 hours diagnosing
  partial-flush symptoms before realizing the venv was missing the dep.
  Added an import-time guard that exits with a clear install instruction
  pointing at `chroma-hnswlib` (chroma's binary fork, easier to install
  than the source-only `hnswlib`).

- **`#11` Recursive `/mcp` self-call** (938dd2f). The daemon hosts
  mempalace's MCP server in-process via `_call()`. When
  `PALACE_DAEMON_URL` was present in the daemon's environment — which
  routinely happens if `EnvironmentFile=` is shared with hook/client
  tools that DO need it — mempalace's `_daemon_strict()` returned True
  and forwarded every `/mcp` envelope back to the daemon. Recursive
  self-call until `_DAEMON_FORWARD_TIMEOUT_DEFAULT=120` fired.
  Pinned `Environment=PALACE_DAEMON_STRICT=0` in the unit so the
  in-process path is taken regardless of what the EnvironmentFile
  contains. `/health` dropped from 30-60s timeout to 280ms.

### Test — 2026-05-12

- **`#6` Regression tests for hook.py auth + error classification**
  (058c268). `tests/test_hook_auth.py` — 9 unit tests covering
  `_request_headers()` (env present/absent/whitespace), `_post_mcp` /
  `_post_mine` outgoing headers, and the HTTPError-vs-URLError log
  message split. Uses `unittest.mock` to intercept `urllib.request.urlopen`
  and inspect captured Request objects. Locks in the post-`1a843ca` behavior
  so the silent-auth-failure pattern can't regress.

### Maintenance
- `patches/mcp_server_get_collection.patch` reduced to just the "log exception + retry once on cache failure" slice. The `hnsw:num_threads=1` enforcement portion landed upstream via `_pin_hnsw_threads()` in `mempalace/mcp_server.py` and is no longer carried locally. Daemon behaviour is unchanged. The remaining slice is filed upstream as [MemPalace/mempalace#1286](https://github.com/MemPalace/mempalace/pull/1286); once that merges the patch retires entirely.

### Docs
- `docs/typescript-port-plan.md` — planning artifact for the prospective TypeScript port (no commitments; sections marked `[OPEN]`/`[LEANING]`/`[DECIDED]`). Triggered by Ben's 2026-04-21 Discord note that the next canonical mempalace is being rewritten in TS, plus the architectural argument in `docs/event-log-frame.md` that the daemon's role (materialized-view coordinator over the event log) is naturally portable.
- `docs/hook-routing-fix.md` — added a `Status: SHIPPED` header pointing at `62425e3` (2026-04-24, when `clients/hook.py` was added) and clarifying that `clients/mempal-fast.py` is the simpler successor for cases that don't need the full approval/mine flow.
- README — four new rows in the **Open upstream PRs** table for PRs [#15](https://github.com/rboarescu/palace-daemon/pull/15) (`/viz`), [#16](https://github.com/rboarescu/palace-daemon/pull/16) (`/list`), [#17](https://github.com/rboarescu/palace-daemon/pull/17) (`DELETE/PATCH /memory`), and [#18](https://github.com/rboarescu/palace-daemon/pull/18) (lifespan auto-migrate), all filed 2026-04-30. PR #13 was also rebased onto `upstream/main` on 2026-04-30 to clear a `CHANGELOG.md` conflict with upstream's `b4aee82` patch sync — branch state went `CONFLICTING` → `MERGEABLE / CLEAN`. **Pending PRs queue** (under "Fork change queue") is now empty: every generalisable change ahead of `upstream/main` is an open PR.

## [1.7.2] - 2026-04-27

### Pulled in from upstream/main (rboarescu's v1.5.1, sync 2026-04-27)
- **`_get_collection` silent failures** — exceptions now logged (palace path + error) instead of silently returning `None`.
- **Stale collection cache self-healing** — `_get_collection` retries once after clearing all caches on failure; the incident that required a manual daemon restart now self-heals on the next tool call.
- **HNSW `num_threads=1` enforced on every open** — `_get_collection` calls `collection.modify()` after every open, merging the metadata in. ChromaDB 1.5.x does not persist HNSW metadata across reopens (issue #1161); without this, every cache clear silently re-enabled parallel inserts and risked SIGSEGV under concurrent writes.
- **`/health` reflects actual palace state** — previously returned HTTP 200 `ok` even when the collection was broken. Now calls `_get_collection()` and returns HTTP 503 `degraded` if the palace is unavailable.
- **Systemd watchdog** — daemon sends `READY=1` on startup and `WATCHDOG=1` every `WatchdogSec/2` seconds via `sd_notify` (stdlib-only). Watchdog pings are gated on a live `_get_collection()` check; if the palace goes dark, the watchdog goes silent and systemd restarts the daemon. `palace-daemon.service` updated: `Type=notify`, `NotifyAccess=main`, `WatchdogSec=120`.
- **Startup warmup opens the collection** — lifespan warmup calls `_get_collection(create=True)` directly instead of `ping`, so `num_threads=1` is applied before `_warn_if_hnsw_threads_unset` runs at startup.
- **`PALACE_MAX_READ_CONCURRENCY` / `PALACE_MAX_WRITE_CONCURRENCY` env vars** — split out from `PALACE_MAX_CONCURRENCY` for finer control. Set `PALACE_MAX_WRITE_CONCURRENCY=1` to serialize writes (mitigates issue #1161).
- **`--force` flag and self-healing startup** — automatically clears stale processes on the target port. Our fork's existing `ExecStartPre=fuser -k` accomplishes the same thing belt-and-suspenders.
- **Toast-injection revert** — `a64244c` reverted MCP-breaking toast injection, kept REST endpoint toasts.

### Fork-side notes
- Naming collision: this fork released its own v1.5.1 (`b4b39fc`, kind= filter + `_canonical_topic` + verify-routes.sh + limit= bug fix) before upstream tagged v1.5.1 with the content above. The two v1.5.1's cover different work; our fork's history kept its v1.5.1 entry below for posterity.
- Note: PR #4 was *closed* on the upstream side rather than merged via the GitHub UI — rboarescu cherry-picked the contents into upstream `main` directly as `ef6ac03` and closed the PR. Our README phrasing ("merged via PR #4") will be tightened in a follow-up.

## [1.7.1] - 2026-04-27

### Removed
- **`kind=` query parameter on `/search` and `/context`**. Companion to mempalace fork's [`7ba28dc`](https://github.com/jphein/mempalace/commit/7ba28dc) retiring the read-side `kind=` filter machinery. After the Phase A–E checkpoint collection split (mempalace) all Stop-hook auto-save checkpoints live in the dedicated `mempalace_session_recovery` collection; verified empirically on the canonical 151K-drawer palace (763 checkpoints in recovery, 0 in `mempalace_drawers`). The filter was filtering nothing.
- `_VALID_KINDS` constant and the kind validation in `_search_args`.
- `kind=`-related probes from `scripts/verify-routes.sh`.
- Recovery checkpoint reads remain available via mempalace's `mempalace_session_recovery_read` MCP tool.

## [1.7.0] - 2026-04-26

### Added
- **`GET /viz`** — self-contained status dashboard. Single HTML page that fetches `/graph`, `/repair/status`, and `/health` in parallel and renders five panels: status strip (version, drawer count, repair pulse, pending writes), D3 force-directed knowledge graph, wing/room hierarchy (Mermaid tree), wings bar chart, tunnels list with click-to-highlight. D3 + Mermaid loaded via CDN, no static-file deps. Optional `?refresh=N` for auto-refresh, `?key=…` for ergonomic auth bookmarking.
- Inspired by upstream MemPalace PRs #1022 (sangeethkc — D3 KG viz), #393 (jravas — Mermaid diagrams), #431 (MiloszPodsiadly — CLI stats), #256 (rusel95 — sync_status MCP), #601 (mvanhorn — brief overview). None cherry-picked; the page consumes the daemon's own `/graph` endpoint so it benefits from the direct-sqlite optimization (sub-second on 151K drawers) and stays decoupled from upstream's evolution.
- Security: all wing/room/entity names from `/graph` enter the DOM via `textContent` / safe `setAttribute`, never `innerHTML`. Mermaid labels pass through a `_/` sanitizer that strips `[`, `]`, `"`, `<`, `>`, `|`, `` ` `` to avoid breaking the parser. CDN-loaded D3 + Mermaid are the only third-party scripts.
- HTML template at `static/viz.html`; cached at module load. New endpoint defined alongside `/graph` in `main.py`.
- Added `GET /viz` probe to `scripts/verify-routes.sh`.

## [1.6.0] - 2026-04-25

### Added
- **`GET /graph`** — single-shot structural snapshot for SME-style consumers. Mirrors `/stats`'s `asyncio.gather` shape but adds a parallel `mempalace_list_rooms` fan-out per wing and a direct read-only sqlite read of `knowledge_graph.sqlite3`. Replaces what an adapter would otherwise compose serially over HTTP — on the 151K-drawer canonical palace `list_wings` alone takes ~30s, so a serial composition costs minutes.
- Response shape: `{ "wings": {...}, "rooms": [{"wing", "rooms"}], "tunnels": [...], "kg_entities": [...], "kg_triples": [...], "kg_stats": {...} }`.
- KG read uses URI-mode `?mode=ro` so the daemon can never accidentally write that file. Schema differences across mempalace versions tolerated via per-query `OperationalError` catch.
- Added `GET /graph` probe to `scripts/verify-routes.sh`.

### Notes
- Spec: `docs/graph-endpoint.md`. Coordinates with `multipass-structural-memory-eval` (SME) — adapter prefers `/graph` once daemon ≥ 1.6.0 and falls back to MCP composition otherwise.
- `_kg_path()` derives KG location from `_mp._config.palace_path` (sibling to `chroma.sqlite3`), so non-default deployments (`PALACE_PATH=/mnt/raid/...`) work unchanged.

## [1.5.1] - 2026-04-25

### Added
- **`/search` and `/context` accept `kind=` query param** mirroring the `mempalace_search` MCP tool's input_schema enum. Three values: `content` (default, excludes Stop-hook auto-save checkpoints), `checkpoint` (only checkpoints, recovery/audit), `all` (no filter, pre-2026-04-25 behavior). Backed by jphein/mempalace commit `8d02835`'s read-side filter. End-to-end validated against the 151K-drawer canonical palace: same query returned 5 CHECKPOINT-shaped diary entries with `kind=all` vs. 5 substantive content drawers with `kind=content`. Invalid values return 400.
- **`_canonical_topic()` helper** in `_silent_save_write`. Rewrites legacy synonyms (currently `"auto-save"` → `"checkpoint"`) at the daemon boundary with a warning log line, so client-side topic drift can't silently leak into palace metadata. Defense-in-depth on top of the per-client canonical-topic constants in `clients/hook.py` and `clients/mempal-fast.py`.
- **`scripts/verify-routes.sh`** — curl-based smoke test that exercises every public route post-deploy. Designed for manual `systemctl --user restart palace-daemon` validation, not CI (depends on a live palace).

### Fixed
- **`/search` and `/context` now actually honor `limit=`.** Earlier versions passed `max_results` to the `mempalace_search` MCP tool, but the tool's input_schema declares `limit` — `mempalace.mcp_server.handle_request` then silently dropped the unknown key via its schema-property whitelist (line 1677), and *every* response was capped at the default 5 regardless of what the user asked for. Confirmed against running v1.5.0. Renamed to `limit` so the user-supplied value actually binds.

### Notes
- The `/search` filter is a daemon-side wrapper around the read-side filter that lives in `mempalace.searcher`. It works because the daemon imports the fork's mempalace at `/mnt/raid/projects/memorypalace`. Upstream MemPalace doesn't have the `kind=` parameter on `mempalace_search` yet — fork PR pending. Until that lands, this daemon needs the fork checked out as its mempalace install. **Update 2026-04-27:** retired in fork v1.7.1; structural fix made it inert.

## [1.5.0] - 2026-04-24

### Added
- **`POST /repair`** — coordinates repairs with daemon-mediated traffic. Four modes:
  - `light` — clears client/collection caches; next open re-runs `quarantine_stale_hnsw()`. Cheap, non-blocking for other callers.
  - `scan` — runs `mempalace.repair.scan_palace` under a read slot, returns the count of corrupt IDs found.
  - `prune` — runs `mempalace.repair.prune_corrupt` under a write slot; the cross-process flock in `ChromaCollection` already serializes this against live writers.
  - `rebuild` — destructive collection swap (`delete_collection` + `create_collection` are *outside* the flock, so a naked rebuild concurrent with any writer silently loses writes). Holds every read/write/mine semaphore slot during the rebuild window to prevent daemon-mediated writes from racing the swap.
- **`POST /silent-save`** — HTTP path for Claude Code Stop-hook silent saves. Normal ops: writes a diary checkpoint via `tool_diary_write` under the write semaphore. During `/repair mode=rebuild`: appends the payload to `<palace_parent>/palace-daemon-pending.jsonl` and returns a themed "held in trust" message. The queue drains automatically once the rebuild completes.
- **`GET /repair/status`** — current repair state + pending-writes queue depth.
- **Themed messages** — `messages.py` centralizes user-facing strings for save, save-queued, repair-begin, repair-complete, and drain-fail paths. Saves use `✦`; palace ops use `◈`.

### Notes
- The rebuild coordination is daemon-scoped: external `mempalace repair rebuild` CLI invocations still race against any other process's writes because `delete_collection` / `create_collection` are backend-level operations that the `ChromaCollection` flock does not protect. For safe concurrent rebuilds, route through the daemon.
- Fork's `mempalace/hooks_cli.py` opt-in: set `PALACE_DAEMON_URL` (and optionally `PALACE_API_KEY`) and silent Stop-hook saves will POST to the daemon, picking up the queue-and-drain behavior and themed messages. Unset or unreachable → falls through to the legacy direct-write path with no behavior change.

## [1.4.5] - 2026-04-25

### Changed
- **`clients/hook.py` — time-based and session-end saves**
  - `TIME_SAVE_INTERVAL` (300 s) was defined but never used; now wired in as a second independent save trigger in `hook_stop`. Saves fire if ≥5 min have elapsed with any unsaved exchanges, regardless of the 15-exchange count gate.
  - New `force_on_stop` setting (default `true`) adds a third trigger: saves whenever `since_last > 0` and at least `force_min_interval` seconds (default 60 s) have passed since the last save. Captures session-end stops that fall below the exchange-count threshold.
  - `force_min_interval` is now configurable via `hook_settings.json` (falls back to hardcoded `FORCE_MIN_INTERVAL = 60`).
  - `hook_session_start` seeds `{session_id}_last_save_ts` at session open so the first Stop of a new session doesn't spuriously fire the time trigger.
  - `hook_session_start` now prunes state files older than 7 days from `~/.mempalace/hook_state/` to prevent unbounded accumulation.
  - Module docstring updated to list all four `hook_settings.json` keys (`force_on_stop`, `force_min_interval` added).
  - Diary auto-save entries now embed the trigger reason (`hook.count`, `hook.time`, `hook.force`).

## [1.4.2] - 2026-04-24

### Fixed
- **Backup connection leak** — `POST /backup` now wraps both SQLite connections (`src`/`dst` and `check`) in `try/finally` blocks so they are always closed even when backup or integrity check fails.
- **World-writable lock file** — daemon lock file moved from `/tmp/palace-daemon-{port}.lock` to `~/.cache/palace-daemon/daemon-{port}.lock` (directory created with mode `0o700`).
- **`/mine` path traversal** — `POST /mine` now validates that `dir` is an absolute path with no `..` components, exists, and is a directory. Rejects invalid input with 400 before spawning a subprocess.
- **HNSW retry on write ops** — auto-repair retry in `_call()` is now restricted to `_READ_TOOLS`; write ops get a diagnostic hint instead of a retry that could produce duplicate drawers.
- **`bootstrap.sh` silent scp failure** — each `scp` call now has an explicit `|| { echo ...; exit 1; }` guard with a descriptive error message.

### Changed
- **`POST /backup` dir permissions** — backup directory created with `mode=0o700` instead of default umask.
- **`/mine` param validation** — `mode` validated against `{convos, projects}`, `extract` against `{exchange, general}`, `limit` coerced to `int` with clear 400 errors.
- **`bootstrap.sh` env overrides** — `ARTEMIS_HOST` and `ARTEMIS_CLIENTS_PATH` are now overridable via environment variables (defaults unchanged).
- **Debug scripts** — `rebuild_v3.py`, `refresh_index.py`, `repair_rebuild_surgical.py`, `stress_test.py`, `purge_wings.py` moved to `scripts/`; `main.py.bak` deleted.
- **`palace-daemon.service`** — `ExecStartPre` stale-lock path updated to match new lock location (`~/.cache/palace-daemon/daemon-8085.lock`).

## [1.4.1] - 2026-04-24

### Added
- **`purge_wings.py`** — offline SQLite-based wing purge utility; bypasses ChromaDB entirely to safely bulk-delete drawers when HNSW is stale or corrupt. Deletes in 500-item batches, backs up before changes, clears HNSW segment dirs so daemon rebuilds a clean index on next start.

### Changed
- `palace-daemon.service` hardened with two `ExecStartPre` guards: `fuser -k 8085/tcp` clears any stale process holding the port; `rm -f /tmp/palace-daemon-8085.lock` removes a stale lock file. Both prefixed with `-` so they're no-ops when nothing is blocking.
- README systemd section updated: system service is now the recommended install for always-on hosts; user service demoted to desktops/dev only. Added `WARNING` callout against installing both (causes crash-loop collision on port 8085).
- Bumped `VERSION` to `1.4.1`.

### Fixed
- Removed 10,828 rogue drawers mined from `~/.` and `~/palace-daemon/` by the old `mempalace hook run` fallback. Palace reduced from 11,632 → 685 real drawers. Vector index rebuilt via `mempalace repair`.
- Resolved dual user+system service collision that caused crash-loop on `systemctl restart palace-daemon`.

## [1.4.0] - 2026-04-24

### Added
- **`clients/hook.py`** — stdlib-only hook runner replacing `mempalace hook run`. Routes all mine operations through `POST /mine` on palace-daemon; never spawns mempalace as a subprocess. If daemon is unreachable, passes through silently with no fallback to direct DB access.
- **`clients/bootstrap.sh`** — one-command client setup script. Copies `mempalace-mcp.py` and `hook.py` from Artemis and wires them into Claude Code, Gemini CLI, VSCode, Cursor, or JetBrains. Clients need no mempalace install — both files are stdlib-only.
- **`docs/hook-routing-fix.md`** — permanent plan document capturing the hook routing fix design, constraints, and verification steps.

### Changed
- `~/.claude/settings.json` and `~/.gemini/settings.json` hook commands updated to use `hook.py` instead of `mempalace hook run`.
- `~/.mempalace/hook_settings.json` `daemon_url` normalised to `http://localhost:8085` (was `10.0.0.5:8085`) on Artemis.
- `README.md` — expanded Clients section: remote client table, `hook.py` usage and behaviour, `hook_settings.json` field reference, per-tool hook configs, `bootstrap.sh` usage.

### Security
- Mine operations now require explicit user approval via block response before executing; no implicit auto-mine on session stop.
- `MEMPAL_DIR` is the only mine trigger; transcript directory fallback removed.

## [1.3.0] - 2026-04-24

### Added
- **Auto-Healing HNSW Index** — daemon now automatically detects "Internal error: Error finding id", quarantines stale index segments via `quarantine_stale_hnsw`, and retries the request seamlessly.
- **Silent Save / Flush** — implemented automatic memory checkpointing on daemon shutdown via `lifespan` and added a manual `POST /flush` endpoint.
- **Port-Specific Locking** — lock files are now dynamic (`/tmp/palace-daemon-{port}.lock`), allowing parallel instances (e.g., production and shadow/test palace) on the same host.
- **Chaos Test Suite** — added `chaos_test.py` for high-concurrency validation and index corruption simulation.

### Changed
- Updated `README.md` with "Shadow Palace" testing workflow and new API endpoints.
- Improved logging for auto-repair events to provide better visibility during recovery.
- Bumped internal version to 1.3.0.

## [1.2.0] - 2026-04-23

### Added
- **Daemon Instance Locking** — implemented fcntl-based file lock (`/tmp/palace-daemon.lock`) to prevent multiple daemon instances from running concurrently
- **Graceful Shutdown** — added SIGINT/SIGTERM handlers to ensure clean exits and reduce risk of stale SQLite locks during restarts
- **Hardened Service** — `palace-daemon.service` now enforces explicit environment paths (`MEMPALACE_PALACE`) to prevent path ambiguity

### Changed
- **"Daemon-Only" Policy** — removed the direct fallback mode in `mempalace-mcp.py`. The client now exits with an error if the daemon is unreachable. This prevents "split-brain" scenarios and potential database corruption from concurrent process access.
- Improved HNSW stale index detection to catch more internal error variations and provide specific recovery commands.

### Security & Stability
- Added high-visibility warnings against accessing the database over network mounts (NFS/Samba) which caused `SQLITE_IOERR` in previous versions.

## [1.1.2] - 2026-04-23

### Added
- `POST /backup` endpoint — performs atomic, verified SQLite backups with integrity checks
- `POST /reload` endpoint — clears internal client cache to refresh the database index
- Self-healing hints — the daemon now detects "Internal error: Error finding id" during searches and provides actionable advice

### Fixed
- `palace-daemon.service` — port conflict handling: added `ExecStartPre=-/usr/bin/fuser -k 8085/tcp` to ensure port 8085 is free before starting
- Improved service reliability by adding `KillMode=mixed` to `palace-daemon.service`
- `main.py` — added `VERSION` constant and exposed it in `/health`

### Changed
- Updated documentation with API references for new endpoints and clearer systemd instructions

## [1.1.1] - 2026-04-22

### Fixed
- `clients/mempalace-mcp.py` — SyntaxError on startup: `--api-key` argument
  used `default=API_KEY` before `global API_KEY` declaration; changed default
  to `None` so the client actually starts

## [1.1.0] - 2026-04-22

### Added
- `PALACE_MAX_CONCURRENCY` env var (default 4) — tunes read concurrency at runtime
- `clients/mempalace-mcp.py` fallback mode — if the daemon is unreachable at
  startup, falls back to importing `mempalace.mcp_server` in-process instead
  of exiting, so Claude Code keeps working when the daemon is down

### Changed
- Replaced `asyncio.Lock()` with three semaphores for concurrent access control:
  - `_read_sem(N)` — up to N concurrent read-only ops (search, query, stats, …)
  - `_write_sem(N//2)` — up to N//2 concurrent write ops (add, kg mutations, …)
  - `_mine_sem(1)` — one mine job at a time, independent of reads/writes
- `/mine` now uses `_mine_sem` only — long import jobs no longer block read or
  write traffic (requires mempalace ≥3.3.2 for internal mine locking)
- `/health` bypasses all semaphores — always responds immediately even under
  full load, safe for load balancers and monitoring
- `/stats` fans out its three sub-calls with `asyncio.gather()` — response time
  cut to roughly one third of the previous sequential implementation

## [1.0.0] - 2026-04-21

### Added
- `POST /mcp` — full MCP JSON-RPC proxy endpoint
- `GET /health` — daemon + palace status
- `GET /search` — semantic search over palace drawers
- `GET /context` — alias for /search, named for LLM tool prompts
- `POST /memory` — store a drawer (wing, room, content)
- `GET /stats` — wing/room counts, KG stats
- `POST /mine` — run `mempalace mine` under the global asyncio.Lock,
  serializing bulk imports against live queries
- Optional API key auth via `PALACE_API_KEY` env var (`X-Api-Key` header)
- Configurable host, port, palace path via CLI args or env vars
- `clients/mempalace-mcp.py` — zero-dependency stdio MCP proxy for remote clients
- systemd service unit (`palace-daemon.service`)
