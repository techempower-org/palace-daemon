# `POST /mine?dry_run=true`: what a preview discloses, and what confines it

Written 2026-12-25 for the four WARNs Sen cut from palace-daemon#418 round 5 (Flow 2890e52f, 370a9f55, b2dc41c2,
dfff6240). Read against `techempower-org/mempalace` main at `9eefa8f` and the PyPI wheels named below.

## 1. Does a preview disclose anything a normal mine's output does not? (Flow 370a9f55)

`/mine` returns the child's stdout and stderr verbatim for both. Compared from the miner source
(`mempalace/miner.py`, `mempalace/convo_miner.py`; **inferred from reading the print paths, not from a captured
side-by-side run**):

| Output | Normal mine | Preview |
| --- | --- | --- |
| Header: wing, source, file count, palace path, device | printed | printed, plus `DRY RUN -- nothing will be filed` |
| Per file | `+ [i/n] <basename, first 50 chars> +<drawers>` for each file it filed | `[DRY RUN] <basename> -> room:<room> (<n> drawers)`; convos in `general` mode: `-> <n> memories (<type>:<count>, …)` |
| Files already filed | skipped, **nothing printed** | **listed**: a preview bypasses the already-mined check |
| Footer | files processed, skipped, drawers filed, room counts | the same fields |
| stderr | warnings and tracebacks | the same code paths |

What a preview adds, among the intentional output lines inspected (the stdout summary paths named below; warnings,
tracebacks and error text were not examined):

- the **full basename** (a normal mine cuts it at 50 characters);
- the **room (or memory types) a file would get**, for files a normal mine would skip as already filed. A normal mine
  prints a room only in the end-of-run room counts, over files it filed;
- every eligible, readable file the miner selects in the directory, mined before or not (an unreadable one is left
  out).

In those inspected lines neither run prints file text or a path below the directory the caller named; stderr is
returned verbatim and was not audited, so a warning or traceback could carry more. One more preview line exists in
`convo_miner.py` (a `[DRY RUN] <name> → <drawer_id> (<n> exchanges)` form, in a function the `mempalace mine` path does
not appear to reach; not traced), and a drawer id is derived from the file, not secret. The caller who
can run a preview can run the real mine on the same directory, which stores the content itself, so the preview's
extra lines are not a new capability. **No code change follows from this audit.** Not checked: a captured
side-by-side run on a real palace; the older miners in section 3 (their print paths were not read).

## 2. Write trace: the snapshots see the final state only (Flow 2890e52f)

`TestRealDryRunMineWritesNothing` compared HOME and the work tree before and after a real preview. A file made and
removed, or a write outside both trees, leaves no difference there. The same tests now also run the preview under

- a CPython audit hook (`tests/_write_audit/sitecustomize.py`, loaded through `PYTHONPATH`): every `open` for write,
  `os.mkdir`, `os.remove`, `os.rename`, `os.chmod`, `os.link`, `sqlite3.connect`, `shutil.*` of the preview and of any
  Python child, logged as it happens, to a file outside both trees; bytecode writes are switched off
  (`PYTHONDONTWRITEBYTECODE=1`) so none is hidden among them;
- `strace -f` on the whole process tree, where `strace` works: the path-based write calls (opens judged by their
  flags, `unlink*`, `rename*`, `mkdir*`, `link*`, `symlink*`, `mknod*`, `utimensat`, `setxattr` and `removexattr`
  families, `truncate`) and the descriptor-based metadata calls (`fchmod`, `fchown`, `ftruncate`, `fallocate`,
  `copy_file_range`, `fsetxattr`, `fremovexattr`), as listed in `_STRACE_CALLS` in `tests/test_dry_run_routes.py`.
  A write through a descriptor inherited at exec is outside this list. A host without a usable `strace` skips that
  half; each real-preview test then writes a line to stderr saying it was watched by the audit hook only. CI is not
  required to have `strace` (wiring that is a workflow change, left to the lane lead).

A run counts only if the audit hook says it was installed in at least one interpreter of the miner (an
`installed` line in its log; a run where no interpreter loaded it fails the test instead of passing on an empty
log). That does not cover every Python child: a child started with `-I` or `-S` skips `sitecustomize`, and its
writes are seen only by `strace` (where usable) and the before/after snapshots.
Both must be empty for `projects`, `convos`, `session`, tunnels on, an old checkpoint store, an unreadable
transcript, a killed preview (audit only) and a missing directory. The positive control
(`TestWriteTraceSeesWhatSnapshotsMiss`): a child that writes a file and removes it, in HOME and outside both trees,
leaves the snapshots identical, and both instruments record both writes and both removals.

The seed of the old-checkpoint test is a real, saving read; it runs before the trace starts and is not part of the
traced preview. The audit hook sees Python-level calls only (native code such as sqlite3 writing through its C layer
is seen as the `sqlite3.connect` event, not as writes); `strace` covers that, so a host without it has the weaker
half only.

## 3. Which mempalace releases honour `MEMPALACE_MINE_CHECKPOINT_DIR`? (Flow b2dc41c2)

The preview gives the miner a fresh private directory through this variable and removes it afterwards. An
environment variable confines nothing for a miner that does not read it. `requirements.txt` asks for
`mempalace>=3.3.2`. Every PyPI wheel from 3.3.2 to 3.12.1 was downloaded (no dependencies installed) and its
`.py` files searched (`scripts/mine-preview-wheel-matrix.py`; its output is `docs/mine-preview-wheel-matrix.md`):

| Release | Reads `MEMPALACE_MINE_CHECKPOINT_DIR` | Has `jsonl_checkpoint` (the store) | `--dry-run` for `mine` |
| --- | --- | --- | --- |
| 3.3.2 – 3.12.1 (17 releases) | **no** | **no** | yes (text present in `cli`/`miner`/`convo_miner` or the `cli` package) |
| `techempower-org/mempalace` main (version string 3.11.0, ahead of PyPI) | **yes**, in `mempalace/jsonl_checkpoint.py` `checkpoint_dir()` | yes (used by `convo_miner`, `normalize`, `vault_scrub`) | yes |

Observed: no literal `MEMPALACE_MINE_CHECKPOINT_DIR` and no `jsonl_checkpoint` module or reference in any inspected
wheel (the file names, versions and sha256 of the wheels, and the script that did the search, are
`docs/mine-preview-wheel-matrix.md` and `scripts/mine-preview-wheel-matrix.py`; rerun the script to reproduce). A
search of `.py` text shows the absence of that literal and that module, not that no release builds the variable name
dynamically, delegates elsewhere or has another checkpoint mechanism.

So:

- on an **upstream PyPI release** the variable is not read by any text the search can see, and no `jsonl_checkpoint`
  module is there for it to confine; whether such a miner has some other store a preview could write to is **not**
  established. The writes of such a miner were not traced by this audit: only the fork's miner is run by the tests;
- the daemon's own tests and CI install the **fork** (`tests.yml` says so), which is what honours the variable, and
  `TestMinerHonoursTheCheckpointDirVariable` pins that against the installed miner (the variable is the store path;
  unset, it is the default under HOME);
- `mempalace>=3.3.2` still lets pip resolve an upstream release the preview's confinement does not apply to, so
  `/mine?dry_run=true` now refuses with a 409 (and runs nothing, makes no store) when the installed mempalace has no
  `mempalace.jsonl_checkpoint` with a `checkpoint_dir` (`_miner_confines_preview_checkpoints` in `main.py`; tests in
  `TestMineDryRun`). A plain mine is unchanged. What the probe sees is the module and the function, not that the
  function reads the variable: that is `TestMinerHonoursTheCheckpointDirVariable`'s, against the installed miner.

## 4. A live preview cancelled over HTTP (Flow dfff6240)

`tests/test_mine_preview_http_cancel.py` serves `main.app` with uvicorn on a loopback socket, posts a real
`POST /mine?dry_run=true`, and runs a real child (a Python that records its pid in the throwaway store and sleeps).
The cancel is the one a stopping daemon makes: `should_exit`, then uvicorn cancels the request task after its
graceful-shutdown timeout. Before the cancel the test sees the child running (`/proc/<pid>`) and the store present;
afterwards the child has no `/proc` entry (reaped, not a zombie) and the store is gone. The test requires that the
client recorded an answer or an error and that it was not a 200 (it was a 500 in the runs made; the test does not pin
500). Linux only: it needs `/proc`. A client that merely closes its socket does **not** cancel the handler under uvicorn (nothing in `/mine` polls
`is_disconnected`), so that case is not a cancellation of the preview and is not covered.
