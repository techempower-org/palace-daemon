# palace-daemon (techempower-org fork)

**TechEmpower's production fork of [rboarescu/palace-daemon](https://github.com/rboarescu/palace-daemon)** (transferred from `jphein/palace-daemon` in May 2026)

[![version-shield](https://img.shields.io/badge/version-1.7.2-4dc9f6?style=flat-square&labelColor=0a0e14)](https://github.com/techempower-org/palace-daemon/releases) [![upstream-shield](https://img.shields.io/badge/upstream-1.5.1-7dd8f8?style=flat-square&labelColor=0a0e14)](https://github.com/rboarescu/palace-daemon/releases)
[![python-shield](https://img.shields.io/badge/python-3.12+-7dd8f8?style=flat-square&labelColor=0a0e14&logo=python&logoColor=7dd8f8)](https://www.python.org/)
[![license-shield](https://img.shields.io/badge/license-MIT-b0e8ff?style=flat-square&labelColor=0a0e14)](LICENSE)

---

Fork of [rboarescu/palace-daemon](https://github.com/rboarescu/palace-daemon), tracking `upstream/main` through the 2026-04-27 sync (upstream is at [v1.5.1](https://github.com/rboarescu/palace-daemon/commit/d0aabb9); this fork is at v1.7.2-with-unreleased-fork-work — the `/graph` endpoint, `/viz` status dashboard, auto-repair-on-startup, and post-merge deployment tooling that 1.7.2 captured, **plus** the substantial 2026-05-11 → 2026-05-15 reliability + hybrid-retrieval push captured under `[Unreleased]` in the CHANGELOG). Running in production since 2026-04-24, currently fronting the [techempower-org/mempalace](https://github.com/techempower-org/mempalace) **273k-drawer Postgres + pgvector + Apache AGE** palace on `<palace-host>:8085`. The bulk of the v1.5.0 daemon work (cold-start warmup, `/repair`, `/silent-save`, themed messages, `--palace` flag, MCP timeout) was contributed back to upstream as [PR #4](https://github.com/rboarescu/palace-daemon/pull/4); rboarescu cherry-picked the contents into upstream `main` directly as [`ef6ac03`](https://github.com/rboarescu/palace-daemon/commit/ef6ac03) on 2026-04-25 and closed the PR.

**2026-05-11 → 2026-05-17 fork-side push (unreleased, on `main`):** hybrid-retrieval endpoints (`POST /search/hybrid` + `POST /search/keyword` — vector ∪ tsvector-BM25 ∪ AGE-graph candidates, hybrid-reranked), `POST /cypher` + `POST /embed` for direct AGE / pgvector access, the `Stop`/`PreCompact` hook detach fix (fork + setsid + `dup2` all three FDs so claude's harness pipes can close), canonical-room boundary validation in `/memory`, and [`ops/scripts/deploy-palace-daemon.sh`](ops/scripts/deploy-palace-daemon.sh) — a one-shot deployer that replaces the previous syncthing-based mirror path. **New 2026-05-17**: `POST /search/age-fused` endpoint — Phase 5 of the multi-project AGE-integration plan (see [`techempower-org/palace-daemon#25`](https://github.com/techempower-org/palace-daemon/pull/25) and [companion mempalace PR #101](https://github.com/techempower-org/mempalace/pull/101)). Combines vector retrieval with AGE entity-overlap via RRF fusion — graph_only beats vector by +5pp R@5 on a 2026-05-17 [n=200 git-derived probe spike](https://github.com/techempower-org/multipass-structural-memory-eval/blob/feat/rlm-adapter/docs/benchmarks/2026-05-17-age-write-through-spike.md); fusion adds another +4pp on top. Full day-by-day in [CHANGELOG](CHANGELOG.md).

**2026-05-25 milestone — AGE knowledge-graph backfill complete.** The `/backfill-age` endpoint (commit [`b4016c6`](https://github.com/techempower-org/palace-daemon/commit/b4016c6)) finished its first full pass on the production palace. `mempalace_kg` is now populated with **89 Wings, 8 Rooms, 365,496 Drawers, and 263,982 Entities** — 629,575 nodes total, joined by **5,945,419 edges** (5.58M `Drawer-[:MENTIONS]->Entity` edges, 365k `Room-[:CONTAINS]->Drawer`, 3.1k `Wing-[:SHARED_VIA]->Wing` tunnel edges, 197 `Wing-[:CONTAINS]->Room`). 0 errors, ~61min wall clock, returncode 0. Graph-fused retrieval (`/search/age-fused`), entity-anchored `/cypher` queries, and the `mempalace_walk_palace` MCP tool now have real material to traverse — the +5pp R@5 graph-only lift from the 05-17 spike should reproduce against the full palace. See [CHANGELOG](CHANGELOG.md#milestone--2026-05-25--age-knowledge-graph-backfill-complete-629k-nodes--595m-edges) for the next-step roadmap.

**2026-05-28 milestone — canonical predicate vocabulary collapse.** The graph's `r.relation_type` vocabulary went from ~64k freeform LLM-derived strings to **40 canonicals + ~195 retained code-token raws** ([#75](https://github.com/techempower-org/palace-daemon/pull/75) / [#77](https://github.com/techempower-org/palace-daemon/pull/77) / [#85](https://github.com/techempower-org/palace-daemon/pull/85)). Migration applied to **1,761,790 RELATION edges**, mapping **755,034 (42.9%)** to a canonical and binning the rest as `'other'` (originals preserved as `raw_relation_type` for reversibility). Set-based postgres UPDATE on the AGE backing table at **~63k edges/sec** after per-cypher batches hit AdminShutdown at the 8th wave from MVCC dead-tuple bloat. GPU-accelerated embedding (`onnxruntime-gpu` on a 2080 Ti) gave ~65× speedup over CPU for the migration. The canonical-mapping modules now ship from mempalace (mempalace#290; palace-daemon [#87](https://github.com/techempower-org/palace-daemon/pull/87) reduced the local files to thin re-export shims, then [#90](https://github.com/techempower-org/palace-daemon/pull/90) retired the shims entirely). Stage-distinguished KG write-through logging ([#78](https://github.com/techempower-org/palace-daemon/pull/78) / [#83](https://github.com/techempower-org/palace-daemon/pull/83)) — the startup log now reports `MENTIONS=on/off` and `EXTRACTION_QUEUE=on/off` separately, so operators can tell which stage is active. Until this landed, the graph leg of `mempalace_search?candidate_strategy=hybrid` was effectively a no-op — most edges' `relation_type` appeared once. With the collapsed vocabulary, hybrid candidates can traverse a meaningful semantic surface; the latency + scorer-weight tuning that this exposes is tracked in [#80](https://github.com/techempower-org/palace-daemon/issues/80) and upstream-mirrored as [mempalace#291](https://github.com/techempower-org/mempalace/issues/291).

What this fork adds that you won't get from upstream yet: a **`GET /viz` status dashboard** (self-contained HTML page that fetches `/graph`, `/repair/status`, and `/health` in parallel and renders five panels — status strip with repair pulse, D3 force-directed knowledge graph, Mermaid wing/room hierarchy, tunnels list, wings bar chart — D3 + Mermaid via CDN, no static-file deps); a **`GET /graph` endpoint** (single-shot structural snapshot for SME-style consumers, ~0.4s on the 151K-drawer palace via direct read-only sqlite reads of `embedding_metadata` and `knowledge_graph.sqlite3` — vs. ~60-120s for the equivalent serial MCP composition under load); **`GET /list`** for query-free metadata browse by wing/room (wraps `mempalace_list_drawers`, the right path when `/search` would fall back to BM25 and ignore the wing filter); **`DELETE /memory/{id}` + `PATCH /memory/{id}`** REST CRUD over `mempalace_delete_drawer` / `mempalace_update_drawer` so curation UIs don't have to talk MCP just to fix a typo; **lifespan auto-migrate** of pre-3.3.4 Stop-hook checkpoints into `mempalace_session_recovery` on first restart post-upgrade (idempotent, ImportError-gated, env-overridable via `PALACE_AUTO_MIGRATE_CHECKPOINTS=0`); **auto-repair-on-startup** that detects degraded HNSW recall after restart and fires `/repair {mode:rebuild}` non-blocking in the background (workaround that bought time for the mempalace fork's `645ba20` integrity gate fix to land); the **`limit=` parameter actually being honored** (earlier versions silently capped at 5 due to a max_results→limit name mismatch the MCP tool's whitelist dropped); a **`scripts/deploy.sh`** that bundles `git push → wait for sync → systemctl restart → /health poll → verify-routes smoke test` into one command; **`scripts/verify-routes.sh`** as a curl-based smoke test for every public route; **`clients/palace-mode`** CLI for one-command local↔remote palace switching; **`clients/palace-mcp-dispatch.sh`** that picks daemon vs. in-process MCP based on `PALACE_DAEMON_URL`; and **`clients/mempal-fast.py`** — a stdlib-only Stop/PreCompact hook handler that POSTs to `/silent-save` without importing mempalace (so cold hook fires can't trigger ChromaDB's HNSW SIGSEGV class). Full list below.

[v1.7.2 release notes](CHANGELOG.md) · [PR #4 — upstream contribution](https://github.com/rboarescu/palace-daemon/pull/4) · [Discussion #5 — Postgres backend](https://github.com/rboarescu/palace-daemon/discussions/5) · [Discussion #6 — TS rewrite heads-up](https://github.com/rboarescu/palace-daemon/discussions/6) · [`docs/event-log-frame.md`](docs/event-log-frame.md) — daemon-as-view-coordinator architectural frame · [`docs/typescript-port-plan.md`](docs/typescript-port-plan.md) — TS rewrite planning artifact (no commitments, sections marked `[OPEN]`/`[LEANING]`/`[DECIDED]`)

## Open upstream PRs

Per [PR #4 issue comment](https://github.com/rboarescu/palace-daemon/pull/4#issuecomment-4321234194), rboarescu welcomed post-1.5.0 work as small separate PRs at whatever cadence works.

| PR | Status | Description |
|---|---|---|
| [#7](https://github.com/rboarescu/palace-daemon/pull/7) | OPEN, awaiting review | `fix: honor limit= on /search and /context` — two-line rename `max_results` → `limit` so the user-supplied value actually binds (the MCP tool's input_schema declares `limit`, so `max_results` was being silently dropped). |
| [#8](https://github.com/rboarescu/palace-daemon/pull/8) | OPEN, awaiting review | `feat: canonicalize Stop-hook topic at daemon boundary with warning log` — `_canonical_topic()` rewrites legacy synonyms (`"auto-save"` → `"checkpoint"`) on the `/silent-save` path and emits a warning so client-side drift is observable. Composes with upstream's `0060190` CHECKPOINT_TOPIC constant. |
| [#9](https://github.com/rboarescu/palace-daemon/pull/9) | OPEN, awaiting review | `chore(scripts): add verify-routes.sh smoke test` — curl-based smoke test for every public read-only route. Universal, no fork-mempalace dependencies. |
| [#10](https://github.com/rboarescu/palace-daemon/pull/10) | OPEN, awaiting review | `fix(clients): resolve mempalace-mcp.py via readlink, not absolute path` — bug fix: dispatcher in `clients/palace-mcp-dispatch.sh` as shipped in upstream `main` has a hardcoded `/home/jp/Projects/...` path (accidentally embedded during PR #4's extraction) and fails on every machine except mine. `+6/-1` `readlink -f` sibling resolution. |
| [#11](https://github.com/rboarescu/palace-daemon/pull/11) | OPEN, awaiting review | `docs: event-log frame — palace-daemon as materialized-view coordinator` — architectural reference doc (191 lines) articulating mempalace as Kleppmann-shaped (log + materialized views), the daemon as the view coordinator. Useful frame ahead of the multi-backend transition. |
| [#12](https://github.com/rboarescu/palace-daemon/pull/12) | OPEN, awaiting review | `fix(clients): remove embedded API key + URL defaults from palace-mode` — `clients/palace-mode` shipped with a `DEFAULT_URL` pointing at JP's homelab and a real hex `DEFAULT_KEY` (rotated, but still in upstream's source). Reads both from env, fails fast in `remote` mode if either is unset. |
| [#13](https://github.com/rboarescu/palace-daemon/pull/13) | OPEN, awaiting review | `feat: GET /graph — single-shot structural snapshot for SME-style consumers` — single endpoint returns wings + rooms-per-wing + tunnels + KG entities + triples + KG stats in ~0.4s on the canonical 151K palace; replaces the SME-style 60-120s serial MCP composition. Folds in the `/graph.tunnels` derive-from-`graph_stats.top_tunnels` fix so the response always agrees with `/stats.graph.tunnel_rooms`. Includes `docs/graph-endpoint.md`. `+495/-0`. |
| [#14](https://github.com/rboarescu/palace-daemon/pull/14) | OPEN, awaiting review | `chore(clients): add CHECKPOINT_TOPIC constant to mempal-fast.py` — mirrors the constant already in `clients/hook.py`. Symmetry refactor; both client paths now source the canonical topic value from a per-file constant rather than mixing inline + constant. `+8/-1`. |
| [#15](https://github.com/rboarescu/palace-daemon/pull/15) | OPEN, awaiting review | `feat: GET /viz — self-contained status dashboard` — single HTML page that fetches `/graph`, `/repair/status`, and `/health` and renders five panels (status strip, D3 KG, Mermaid wing/room tree, tunnels, wings bar). D3 + Mermaid via CDN, no new static-file plumbing. **Stacks on #13** because the page consumes `/graph`. |
| [#16](https://github.com/rboarescu/palace-daemon/pull/16) | OPEN, awaiting review | `feat: GET /list — query-free metadata browse by wing/room` — wraps `mempalace_list_drawers` so consumers can enumerate drawers in a wing without inventing an embeddable query (`/search` falls back to BM25 and ignores the wing filter when the query is non-embeddable). 34 lines of `main.py`. |
| [#17](https://github.com/rboarescu/palace-daemon/pull/17) | OPEN, awaiting review | `feat: DELETE /memory/{id} + PATCH /memory/{id}` — REST CRUD over `mempalace_delete_drawer` / `mempalace_update_drawer`. Both tools have been in mempalace since 3.x; this just exposes them over HTTP for curation UIs. 29 lines of `main.py`. |
| [#18](https://github.com/rboarescu/palace-daemon/pull/18) | OPEN, awaiting review | `feat(lifespan): auto-migrate Stop-hook checkpoints to recovery collection on startup` — calls `mempalace.migrate.migrate_checkpoints_to_recovery()` during lifespan startup so operators don't have to run the manual `mempalace repair --mode reorganize` after upgrading. ImportError-gated, env-overridable via `PALACE_AUTO_MIGRATE_CHECKPOINTS=0`. |

**Note:** PRs #8, #9, #10, #11, #12, #13 were each amended once on 2026-04-27 to address Copilot review feedback (force-pushed). Caught real bugs in several cases: PR #9's `/health` 503-hiding (curl `-sS` body grep masked HTTP status), PR #10's GNU-only `readlink -f` (failed on macOS), PR #13's rooms-from-wings-only logic bug (silent data loss on partial schema-drift) and `_read_sem`-bypass concurrency concern. Fixes also backported to fork main + deployed to production (`152e428`). PR #13 was rebased on 2026-04-30 to clear a `CHANGELOG.md` conflict with upstream's `b4aee82` patch sync; PRs #15–#18 followed the same day after the rebase cleared the way.

### Recently landed in upstream

- **[PR #4](https://github.com/rboarescu/palace-daemon/pull/4)** (cherry-picked into upstream `main` as [`ef6ac03`](https://github.com/rboarescu/palace-daemon/commit/ef6ac03), 2026-04-25, then closed): cold-start warmup, `/repair`, `/silent-save`, themed messages, `--palace` flag, MCP timeout. The bulk of the v1.5.0 daemon work originated here.

### Cross-repo coordination

The daemon depends on a tiny mempalace patch that's also in flight upstream:

- **[MemPalace/mempalace#1286](https://github.com/MemPalace/mempalace/pull/1286)** — `fix(mcp_server): log exception + retry once on _get_collection failure` (filed 2026-04-30, against `develop`). Currently applied locally as `patches/mcp_server_get_collection.patch` via [`scripts/apply_patches.sh`](scripts/apply_patches.sh) on every `pipx upgrade mempalace`. Once #1286 merges, the patch retires entirely (delete the file, drop the apply step from the upgrade workflow).
- **[MemPalace/mempalace#1142](https://github.com/MemPalace/mempalace/pull/1142)** — `docs: add RELEASING.md with mempalace-mcp pre-release check` (filed 2026-04-23, against `develop`). Process doc, no daemon dependency.

## Fork change queue

Everything the fork has ahead of upstream that hasn't been filed as a PR yet. Ranked from most PR-ready to least.

### Pending PRs — ready to file

_As of 2026-04-30, the queue is empty — every generalisable change ahead of `upstream/main` is now an open PR (#7 through #18). The remaining fork-only work is captured below under **Needs generalization before PR**._

### Needs generalization before PR

_All three previously-listed items (deploy.sh, palace-mode install, auto-repair-if-empty.sh) were generalized in #48 — they now read every host/path/auth value from env vars or an optional sourced config file, with portable defaults. Site-local values live in a gitignored `scripts/deploy.conf` (see `scripts/deploy.conf.example`)._

The remaining fork-only items that are not yet PR-able are tracked as separate issues.

## What this looks like in practice

The fork's `/graph` endpoint replaces what an SME-style adapter would otherwise compose by serially calling `list_wings` + `list_rooms × N` + `list_tunnels` + `kg_stats` over MCP:

```bash
$ time curl -sS -K <(PALACE_API_KEY=$KEY scripts/key-cfg.sh) https://<palace-url>/graph | jq '{
    wings: (.wings | length),
    pairs: ([.rooms[] | .rooms | length] | add),
    tunnels: (.tunnels | length),
    kg: {
      entities: (.kg_entities | length),
      triples:  (.kg_triples  | length),
      mentions: (.kg_mentions | length)
    }
  }'
{
  "wings": 36,
  "pairs": 165,
  "tunnels": 9,
  "kg": { "entities": 6, "triples": 1, "mentions": 5 }
}

real    0m0.876s
```

Deploy is a single command that catches sync-lag footguns (Syncthing-mirrored deployment between dev and prod hosts):

```bash
$ scripts/deploy.sh
▸ 1/5  push to origin           ✓ pushed 00ec6be → origin/main
▸ 2/5  wait for sync to the palace host ✓ remote at 00ec6be
▸ 3/5  restart palace-daemon    ✓ restart issued
▸ 4/5  wait for daemon health   ✓ healthy on v1.7.0 (after 3s)
▸ 5/5  smoke-test routes        ✓ all 12 routes verified

✦ deploy complete: 00ec6be on http://<palace-host>:8085
```

Local↔remote palace switching is one command:

```bash
$ palace-mode status
Mode: remote (http://<palace-host>:8085)

$ palace-mode local
→ local mode

$ palace-mode remote http://<palace-host>:8085
→ remote mode (PALACE_DAEMON_URL=http://<palace-host>:8085)
```

A Stop hook fires from any Claude Code session and routes through the daemon without ever loading mempalace locally:

```
[06:29:17] Daemon silent-save: queued=False count=14 (fast-path)
[06:29:17] Skipping auto-ingest: PALACE_DAEMON_URL set, daemon owns writes
```

The `/viz` dashboard is a single bookmark for live state — drawer count, repair pulse, KG, wing/room tree, tunnels:

```
https://<palace-url>/viz?key=$KEY&refresh=15
```

Auto-repair self-heals after a daemon restart that leaves HNSW empty (the false-positive quarantine cascade — pre-fix shape):

```
06:56:42  systemd: Starting palace-daemon...
06:56:45  Quarantined 3 stale HNSW segment(s) — ChromaDB will rebuild indexes
06:57:19  [auto-repair] daemon up after 15s
06:57:20  [auto-repair] DETECTED degraded HNSW recall: vector ranked 0
06:57:20  [auto-repair] kicking off /repair {mode:"rebuild"} in background — daemon stays available
```

After the mempalace-fork integrity-gate fix (`645ba20`) deployed alongside, the same restart now logs the post-fix shape and the auto-repair script exits no-op:

```
HNSW mtime gap 11165s on .../f360e835-... exceeds threshold but segment metadata file is intact — flush-lag, not corruption. Leaving in place.
HNSW mtime gap 11165s on .../02660268-... — Leaving in place.
HNSW mtime gap 11166s on .../4697d280-... — Leaving in place.
[auto-repair] HNSW recall looks healthy (no 'vector ranked 0' warning)
```

## Why this fork exists

The upstream daemon focused on **stability** — semaphore-coordinated reads/writes, mine isolation, MCP-safe API key auth. JP's fork extended that into **production deployment patterns**:

1. **Single-source-of-truth daemon for distributed Claude Code sessions.** Multiple Claude Code instances (different projects, different terminals, different machines) all routing through one daemon prevents the kind of concurrent-writer SQLite corruption that took down the canonical palace on 2026-04-24. The fork's daemon-strict mode (in [techempower-org/mempalace](https://github.com/techempower-org/mempalace)) plus this daemon's queue-and-drain plus `mempal-fast.py`'s no-import path together make that single-writer guarantee enforceable.

2. **Structural snapshots for evaluation frameworks.** When SME ([multipass-structural-memory-eval](https://github.com/M0nkeyFl0wer/multipass-structural-memory-eval)) needed a structural view of the palace for diagnostics, composing it serially over MCP timed out at 60-120s. The fork added `GET /graph` so an evaluator can pull wings, rooms, tunnels, KG entities, and KG triples in one HTTP roundtrip — sub-second on a 151K-drawer palace.

3. **Operational ergonomics.** `palace-mode` for switching local/remote, `deploy.sh` for the one-command release, `verify-routes.sh` for post-restart smoke testing — these are quality-of-life pieces for a daemon that's actually used day-to-day rather than just installed.

The architectural argument for why those pieces survive backend swaps (chroma → pgvector, etc.) is in [`docs/event-log-frame.md`](docs/event-log-frame.md).

## Architectural principles

1. **Single-writer enforced by design.** SQLite + Syncthing replication + multiple writers = corruption. The daemon is the only process that writes to the palace; clients route through it via HTTP/MCP. The fork's `mempal-fast.py` and `palace-mcp-dispatch.sh` make that property hold even for hooks and MCP servers.

2. **Direct sqlite reads for structural data.** `embedding_metadata` and `knowledge_graph.sqlite3` are read-only via `?mode=ro` URI for `/graph`. Bypasses the MCP read semaphore entirely, ~200× faster than the equivalent fan-out under load. Same pattern, different table, for the KG.

3. **Themed messages for save/repair lifecycle.** `messages.py` returns user-facing strings in `systemMessage` so a Claude Code Stop hook surfaces `✦ N memories woven into the palace` without the client knowing the internal save/queue state.

4. **Coordinated rebuild with queue-and-drain.** `/repair mode=rebuild` holds every read/write/mine semaphore slot during the destructive collection swap; `/silent-save` queues to `<palace>/palace-daemon-pending.jsonl` and replays automatically post-rebuild. No saves lost during a rebuild window.

5. **Deploy and verify are the same command.** `deploy.sh` exits non-zero on sync lag, restart failure, or any verify-routes regression. The default cadence for shipping a daemon change is push + restart + verify; if any step fails the deploy aborts, leaving the previous version running.

## Setup

### Requirements
- Python 3.12+
- mempalace ≥ 3.3.2 — the [fork](https://github.com/techempower-org/mempalace) is recommended if you want daemon-strict hook mode (single-writer enforcement) and the warnings/sqlite-fallback search path that aren't yet on `MemPalace/mempalace develop`. Stock mempalace works for everything else; the fork-only `migrate_checkpoints_to_recovery` lifespan call is `ImportError`-gated and degrades cleanly.
- For the local mempalace patch (`patches/mcp_server_get_collection.patch` — log + retry on `_get_collection` failure, in flight upstream as [#1286](https://github.com/MemPalace/mempalace/pull/1286)): re-apply with `scripts/apply_patches.sh` after each `pipx upgrade mempalace` until #1286 merges.

### Install

Uses [uv](https://github.com/astral-sh/uv) for venv + dependency install — faster than `pip` and doesn't require the `python3-venv` apt package (which isn't installed by default on Ubuntu 24.04).

```bash
git clone https://github.com/techempower-org/palace-daemon.git
cd palace-daemon
uv venv venv
uv pip install --python venv/bin/python -r requirements.txt
```

To run the test suite, install `requirements-dev.txt` instead: it adds the mempalace fork, whose
fork-only modules the tests import (#269).

<details>
<summary>pip fallback (if uv unavailable)</summary>

```bash
python3 -m venv venv          # requires apt install python3.12-venv on Ubuntu
source venv/bin/activate
pip install -r requirements.txt
```

uv is preferred; the stdlib `venv + pip` path is legacy and noted only for hosts that don't have uv installed.
</details>

### Run (manual)

```bash
# Default: port 8085, palace at $PALACE_PATH or ~/.mempalace/palace
python main.py

# Custom palace path + auth
PALACE_API_KEY=$(openssl rand -hex 32) python main.py --palace /srv/mempalace-data/palace
```

### Run (systemd system service — preferred)

```bash
sudo python3 -I scripts/systemd/install_daemon_unit.py
sudo systemctl enable --now palace-daemon
```

The installer makes the unit's root-owned env file, `/etc/palace-daemon/env`, from the account's
`~/.config/palace-daemon/env` when it is absent (a unit copied by hand would not start without it), backs up any unit
it replaces and reloads systemd; it never starts or restarts the daemon. Settings change in `palace-daemon.service`
by PR. The steps, the exit codes, the first move to `/etc` and its rollback are in
[docs/ops/palace-daemon-unit.md](docs/ops/palace-daemon-unit.md).

System unit is the only supported configuration. Per `CLAUDE.md` "Service Management" rule: `sudo systemctl [start|stop|restart] palace-daemon` is the canonical control path.

> [!CAUTION]
> **Never install BOTH the system unit AND a `~/.config/systemd/user/palace-daemon.service`.** Both run with `ExecStartPre=/usr/bin/fuser -k 8085/tcp` and will kill each other's listener in a cascade — the second instance's startup hook kills the first's listener, then the first restarts and kills the second. Restart counters in the hundreds within minutes is the symptom. If you have both, delete the user unit at `~/.config/systemd/user/palace-daemon.service` (along with any `.bak` siblings) and run `systemctl --user daemon-reload`.

The rerank model (FlashRank `ms-marco-TinyBERT-L-2-v2`) is kept in `PALACE_RERANK_CACHE_DIR`, by default `~/.cache/palace-daemon/flashrank` of the unit's `User=`. The daemon creates it with mode 0700. The daemon refuses that directory, and rerank stays off with the reason logged once, if it:
- already exists with group or other bits set;
- is owned by another user;
- is a symlink, or its path passes through one (use the real path), or the path is relative or has `..`;
- sits under a directory that another user could use to swap it: one not owned by root or the daemon's user, or one writable by group or other without the sticky bit;
- holds anything that leads out of it: a symlink, a file with a second hard link, or an entry another user owns or anyone can write;
- holds a model the daemon did not download itself, or one changed since: after its download the daemon records each file's sha256 and inode in `<model>.manifest.json`, and uses the model only while it matches. The ranker loads a fresh copy of it, hash-checked as it is written, never the cached files themselves. The manifest is the daemon's own record, an authority only while no one else could open it: see the deletion below for a cache others could reach;
- has a `.load.lock` held for more than `PALACE_RERANK_LOCK_WAIT_S` (default 300 s) by any holder, another daemon's slow load included.

Fix the directory (for example `chmod 700`), or point the variable elsewhere. Then restart the daemon (`sudo systemctl restart palace-daemon`): a failed load is not retried until a restart. FlashRank's own default is `/tmp`, which other users can write to. Let FlashRank download the model into the new directory on first use: a model copied or moved in is refused, since whoever held it before may still hold it open for writing. For that refusal, stop every daemon that shares the cache, delete the model directory, its manifest and any `<model>.zip` FlashRank left (a failed extraction keeps it), then start them all: a daemon that loads while the files go caches the failed check or copy and does not retry until it restarts. A `.load.lock` another user could have made is refused too: stop every daemon that shares the cache, then delete it (a daemon that recreates the lock while another still holds the old one clears that one's load directory). Do the same after fixing a directory that others could reach while it held the model: tightening its modes does not revoke a descriptor someone opened for writing meanwhile. A daemon stopped mid-download leaves only a `.load-*` directory, which the next load removes before downloading again; one stopped after the model was moved into the cache and before its manifest was written leaves a model without one, which is refused the same way.

> [!CAUTION]
> **Don't expose port 8085 without setting `PALACE_API_KEY`.** The `/mine` endpoint accepts arbitrary filesystem paths.

### Plugin client setup

Use `palace-mode install` to wire the [mempalace plugin](https://github.com/MemPalace/mempalace) cache to talk to this daemon (after pointing `PALACE_DAEMON_URL` at it):

```bash
export PALACE_DAEMON_URL=http://your-host:8085
export PALACE_API_KEY=...
./clients/palace-mode install
./clients/palace-mode verify
```

This installs `mempal-fast.py` as the Stop/PreCompact hook handler and `palace-mcp-dispatch.sh` as the MCP server command in the plugin cache. Idempotent — safe to re-run after plugin updates.

## API

| Route | Method | Purpose |
|---|---|---|
| `/health` | GET | Liveness + version + crash-loop state; returns 503 when `degraded` or `crash_loop` |
| `/search` | GET | Semantic search over `mempalace_drawers`; `limit=N`. (Stop-hook checkpoints live in `mempalace_session_recovery` — read via the `mempalace_session_recovery_read` MCP tool.) |
| `/search/hybrid` | POST | Hybrid search — vector + BM25 + graph in one ranked set (`candidate_strategy="hybrid"`) |
| `/search/keyword` | POST | BM25 keyword search over `mempalace_drawers.doc_tsv` with optional `wing`/`room` filters |
| `/search/age-fused` | POST | Vector + AGE graph fusion search with RRF merging |
| `/context` | GET | Same as `/search`, formatted for LLM prompts |
| `/list` | GET | Query-free metadata browse — wraps `mempalace_list_drawers`. `wing=…&room=…&limit=N&offset=N`, all optional |
| `/stats` | GET | Aggregate KG + graph + status counts |
| `/graph` | GET | Single-shot structural snapshot (wings, rooms, tunnels, KG) — see [`docs/graph-endpoint.md`](docs/graph-endpoint.md) |
| `/viz` | GET | Self-contained HTML status dashboard (D3 + Mermaid). Optional `?refresh=N`, `?key=…` |
| `/cypher` | POST | Run a Cypher query against the AGE knowledge-graph; returns aliased rows (no SQL wrapper needed) |
| `/embed` | POST | Embed a list of texts via the daemon's configured embedding function; returns vectors + dim + model |
| `/repair` | POST | Coordinate repair (`mode=light\|scan\|prune\|rebuild`). `?dry_run=true` changes nothing and starts no repair: prune answers `would_prune`, rebuild `would_rebuild_drawers`, light `would_clear_caches` |
| `/repair/status` | GET | Current repair state + pending-writes queue depth |
| `/silent-save` | POST | Stop-hook save path with queue-and-drain during rebuild. `?dry_run=true` neither writes nor queues and answers `would` (`write`, `queue` during a rebuild, or `held`), the wing and the entry's length |
| `/memory` | POST | Store a drawer with taxonomy enforcement (wing normalization + canonical room validation). `?dry_run=true` files nothing and answers `would_add` (wing, room, length) and `held` |
| `/memory/{id}` | DELETE | Drop a drawer — wraps `mempalace_delete_drawer`. `?dry_run=true` deletes nothing and answers `would_delete` (the drawer id and whether a delete would find it, read from the already-open collection) |
| `/memory/{id}` | PATCH | Update drawer `content` / `wing` / `room` (all optional in body) — wraps `mempalace_update_drawer`. `?dry_run=true` updates nothing and answers `would_update` (the fields, and whether the drawer is found, read as the DELETE preview reads it) and `held` (a hold on the target wing) |
| `/admin/refresh-rooms` | POST | Clear + eagerly rebuild the canonical rooms cache (after `mempalace rooms add`); returns `{refreshed, rooms, count}`. `?dry_run=true` re-reads the rooms, keeps the cache, and answers `would_refresh` with `added` / `removed` |
| `/mine` | POST | Bulk import a directory (validated absolute path only). `?dry_run=true` runs `mempalace mine --dry-run`, blocking, and answers `dry_run: true`; it never queues, a `background` dry run is a 400, and on a mempalace without `mempalace.jsonl_checkpoint` (every PyPI release) it is a 409 that runs nothing |
| `/mine/drain-state` | GET | `?path=<absolute path>&mode=convos`: the drain's state for that one path, `active` (claimed, or mining now), `pending` (queued, or owed back to the queue), `done` (a mine on record), `dropped` (owed nothing, or never queued) or `unknown` (a queue file could not be read), and `drawers`, the count filed under that path (`null` without postgres). `scripts/mine_share.py` reconciles a queued share copy whose file has gone with it (Flow 26367afd). A line stays `active` until its pass ends, a finished mine included, so that copy is held and asked again next run. Without postgres `drawers` is always `null`: the sweep then never releases a gone queued copy, holds it and exits 1 on every run ("no usable answer"), so run it against a postgres palace |
| `/watch` | GET | List directories the file-watcher is currently monitoring (configured via `PALACE_WATCH_DIRS`) |
| `/flush` | POST | Acknowledge the last silent checkpoint (`mempalace_memories_filed_away`, which removes its acknowledgement file). `?dry_run=true` reads it and keeps it: `would_acknowledge` |
| `/reload` | POST | Invalidate cached client + collection. `?dry_run=true` clears nothing and answers `would_clear` |
| `/backup` | POST | SQLite snapshot to a sibling file. `?dry_run=true` writes nothing and answers `would_backup.source_exists` (no path) |
| `/graph/structural-stats` | POST | Compute + cache the Cat 5/8 graph stats (heavy, refused under a bench lock). `?dry_run=true` computes nothing and answers `would_compute` (cached, refused by the bench lock) |
| `/backfill-age` | POST | Start the AGE backfill subprocess (postgres). `?dry_run=true` starts and probes nothing and answers `would_start`, `already_running`, `dsn_available` (never the DSN) and the child's `flags` |
| `/backfill-age/indexes` | POST | Build the AGE edge-endpoint indexes (postgres). `?dry_run=true` reads the catalog, runs no DDL, and answers `already_present` / `would_create` |
| `/mcp` | POST | MCP-protocol passthrough |

All endpoints honor `X-Api-Key` when `PALACE_API_KEY` is set.

**`dry_run` (#329).** Every route above that changes something takes `?dry_run=true`: it answers 200 with what the
call would do and changes nothing. The flag is exactly `true` or `false`, given once; anything else is a 422 that runs
nothing, answered after the auth check. A preview never returns drawer text, a server path or a secret. The seven
POST routes without a preview refuse a `dry_run` parameter in any spelling with a 422 that runs nothing (after the auth
check), so the flag is never silently ignored: `/mcp` (a tool passthrough that can write; a preview belongs to the
tool, not the proxy), and six that write nothing in the palace: `/search/hybrid`, `/search/keyword`,
`/search/age-fused`, `/cypher` (a READ ONLY transaction), `/embed` (computes vectors) and `/viz/session` (exchanges the
API key for a session cookie). The GETs read.

### The private collection

No route above reads `mempalace_private_drawers`. That table holds drawers of RFC 002 privacy class `sensitive`:
- phone calls filed by mempalace's `livekit-calls` adapter;
- session-transcript passages the convo miner marks as sensitive (mempalace #589, #590, #591; issue #588).

To read it, name it explicitly: `get_collection(palace, collection_name="mempalace_private_drawers")` in mempalace, or
SQL on the palace host. There, `palace-calls-mine.timer` (an hourly user unit) files new call records into it.

**What marks a passage sensitive:** the code defaults (a private-directory path, a call record's path or raw turn shape,
the transcription script's listening markers), plus `sensitive_markers` in `~/.mempalace/config.json`. Site-specific
names and the call-record signatures (`script_source`, `scripts_sha256`, the agent's disclosure line) live in the config,
not in either repo.

**What does not:** a bare call id such as `out-…` or `req-…`. Reports cite calls by id, so the id alone is not
sensitive; the record body is.

**How long a mark lasts:** a marked passage stays private until the next tool call rendered at column 0. A `>` turn
doesn't end it, because tool output can contain quoted lines. In a stretch of prose with no tool calls, everything
after a marker is filed privately. A passage once private stays private on every re-mine.

## Development

```bash
# Smoke-test the running daemon
PALACE_DAEMON_URL=http://localhost:8085 PALACE_API_KEY=... scripts/verify-routes.sh

# One-command deploy (push + sync-wait + restart + verify)
scripts/deploy.sh

# Switch local Claude Code sessions between modes
palace-mode {status,local,remote [URL],install,verify}

# Live integrity monitor — ANSI dashboard with alerts
python monitor.py --url http://<palace-host>:8085 --interval 5
```

### Scripts & tooling

| Script | Description |
|---|---|
| `scripts/deploy.sh` | One-command `git push → wait for sync → systemctl restart → /health poll → verify-routes` deploy. |
| `scripts/verify-routes.sh` | curl-based smoke test for every public route. |
| `clients/palace-mode` | Local↔remote palace switching (`status`, `local`, `remote [URL]`, `install`, `verify`). |
| `clients/mempalace-mcp.py` | stdio MCP proxy: bridges the MCP client to the daemon over HTTP. Honors `mcp_mode` (see below). |
| `clients/palace-mcp-dispatch.sh` | Picks daemon vs. in-process MCP based on `PALACE_DAEMON_URL`. |
| `clients/mempal-fast.py` | Stdlib-only Stop/PreCompact hook handler — POSTs to `/silent-save` without importing mempalace. |
| `monitor.py` | Standalone live integrity monitor. Polls `/health`, `/stats`, `/repair/status` and prints an ANSI dashboard with alerts for unreachable, degraded, drawer-count drops, and active repairs. Usage: `python monitor.py --url http://<palace-host>:8085 --interval 5` |

### `mcp_mode` — CLI-only mode (suppress the MCP tool surface)

The MCP tool surface costs ~9k tokens of schemas on every session start. The two
things you usually want to keep — **auto-save hooks** and **skills** — are
independent of the MCP server (hooks POST to the daemon directly; skills are
markdown loaded by the harness). So the tool surface can be made opt-in per
machine without losing either.

The stdio proxy (`clients/mempalace-mcp.py`) reads `mcp_mode` from
`~/.mempalace/config.json` once at startup, with the env var `PALACE_MCP_MODE`
as an ephemeral override (env beats file):

| `mcp_mode` | `tools/list` | `tools/call` | `initialize` / `ping` / `notifications/*` / `resources/list` / `prompts/list` |
|---|---|---|---|
| `all` (default, or unset/unknown) | forwarded — all tools present | forwarded | forwarded (unchanged) |
| `cli-only` | returns `{"tools": []}` without forwarding | rejected with JSON-RPC `-32601` | forwarded — server still shows ✓ Connected (with 0 tools) |

```jsonc
// ~/.mempalace/config.json
{ "mcp_mode": "cli-only" }
```

```bash
# Ephemeral override for one session
PALACE_MCP_MODE=cli-only claude
```

**Fail-open:** a missing file, missing key, unreadable/garbled config, or an
unknown value all resolve to `all` — a typo never silently kills the tool
surface. Only an explicit `cli-only` suppresses tools.

**Reload requirement:** MCP clients read `tools/list` once per session, so the
visible tool set (and the context savings) changes on the next `/mcp` reconnect
or harness restart, not mid-session. Re-enable by flipping `mcp_mode` back to
`all` (or removing the key) and reconnecting — no `claude mcp add` dance, no
manifest editing.

In `cli-only` mode drive the palace from the CLI: `mempalace
search/list/graph/cypher/wake-up/status/…`.

## Sources

- [rboarescu/palace-daemon](https://github.com/rboarescu/palace-daemon) — upstream
- [MemPalace/mempalace](https://github.com/MemPalace/mempalace) — the underlying memory system this daemon fronts
- [techempower-org/mempalace](https://github.com/techempower-org/mempalace) — the production fork of mempalace this daemon is paired with
- [multipass-structural-memory-eval](https://github.com/M0nkeyFl0wer/multipass-structural-memory-eval) — the SME framework whose palace-daemon adapter consumes `/graph`
- [Apache AGE](https://age.apache.org/) — graph extension for postgres, candidate KG view technology if mempalace's KG ever justifies it (currently doesn't)
- [pgvector](https://github.com/pgvector/pgvector) — vector extension for postgres, candidate semantic-search view technology under upstream MemPalace [#665](https://github.com/MemPalace/mempalace/pull/665)
- [D3.js](https://d3js.org/) + [Mermaid](https://mermaid.js.org/) — `/viz` dashboard rendering, both via CDN, no bundler / no static-asset deps
- Upstream PRs that informed `/viz`: [#1022](https://github.com/MemPalace/mempalace/pull/1022) (D3 KG viz, sangeethkc), [#393](https://github.com/MemPalace/mempalace/pull/393) (Mermaid in docs, jravas), [#431](https://github.com/MemPalace/mempalace/pull/431) (CLI stats, MiloszPodsiadly), [#256](https://github.com/MemPalace/mempalace/pull/256) (sync_status MCP, rusel95), [#601](https://github.com/MemPalace/mempalace/pull/601) (brief overview, mvanhorn) — synthesized, not cherry-picked
- Cross-repo PRs that retire local code paths if/when they merge: [MemPalace/mempalace#1286](https://github.com/MemPalace/mempalace/pull/1286) — log + retry on `_get_collection` failure (would retire `patches/mcp_server_get_collection.patch`)

## License

MIT — same as upstream.
