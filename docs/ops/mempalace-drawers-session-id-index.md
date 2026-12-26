# mempalace_drawers (metadata->>'session_id') index

A schema change on the production palace for `GET /session` (#240). **Not built yet.** Like the 11-18 and 11-21
indexes, it is built by hand in a window the fleet lead has given a go for; this page is the run-book.

## Why

`GET /session?session_id=<id>` returns every drawer and diary entry carrying that `session_id` metadata key, in
filed order. Its query:

    SELECT d.id, d.wing, d.room, d.document, d.metadata, (d.metadata->>'filed_at') AS filed_at
    FROM mempalace_drawers d WHERE d.metadata->>'session_id' IN ($1, $2)
    ORDER BY (d.metadata->>'filed_at') ASC NULLS LAST, d.id ASC LIMIT $3

`$1` is the id as the sanitising writers store it, `$2` the id as given (stripped), for the writers that store it
raw (see "What writes the key"). The expression index serves the `IN`.

The metadata GIN index serves `@>`, not `->>`. A read-only `EXPLAIN` on 2026-12-20, before the index: `Parallel
Seq Scan on mempalace_drawers d`, cost 392,279, filter on `metadata->>'session_id'`. That is the 30 s statement
timeout, so the route refuses (503, naming this index) until the index is present and valid. It never scans.

The order is `filed_at, id`, not `id` alone, on purpose: an `ORDER BY id LIMIT n` lets the planner choose a
primary-key walk with a filter, the scan the index exists to avoid (mempalace's 2026-11-24 `source_file` lesson).

## Change

    SET statement_timeout = 0;   -- this session only; see manual-vacuum.md
    SET lock_timeout = '30s';    -- fail fast behind a running VACUUM or DDL instead of waiting without bound
    CREATE INDEX CONCURRENTLY mempalace_drawers_meta_session_id_idx ON public.mempalace_drawers ((metadata->>'session_id'));
    ANALYZE public.mempalace_drawers;

- The name follows mempalace's lookup-index convention (`lookup_index_name`: `<table>_meta_<key>_idx`), so if
  `session_id` joins `LOOKUP_INDEX_KEYS` upstream, `mempalace lookup-indexes` finds this index valid and leaves it.
  That upstream entry is also what would give a fresh palace the index at create time.
- Same guard, give-up time (00:55, clear of the 02:15 dump), idle I/O class and INVALID-leftover handling as the
  [(wing, id) index](mempalace-drawers-wing-id-index.md).
- **ANALYZE is part of the change**, not optional: an expression index has no statistics until it runs, and the
  planner may ignore it ([parent-id indexes](mempalace-drawers-parent-id-indexes.md)).
- Today almost no rows carry the key, so the index should be small, like the parent-id ones (10 MB each).

## Done when

1. In a fresh session the index is valid and ready:
   `SELECT indisvalid AND indisready FROM pg_index WHERE indexrelid = to_regclass('mempalace_drawers_meta_session_id_idx');`
2. A plain `EXPLAIN` of the query above uses `mempalace_drawers_meta_session_id_idx` (Index or Bitmap Index Scan).
3. `curl -s -H "X-API-Key: …" 'http://127.0.0.1:8085/session?session_id=<a real id>'` answers 200, not 503.

## Rollback

    DROP INDEX CONCURRENTLY IF EXISTS public.mempalace_drawers_meta_session_id_idx;

`GET /session` then answers 503 again; nothing else reads the index.

## What writes the key

- Sanitised (`mempalace.config.sanitize_session_id`: `[A-Za-z0-9_-]` only, cut at 128, `unknown` stored as no
  key): `tool_diary_write`, which `/silent-save` reaches with its body's `session_id` (already on main: #419,
  #259; `main.py` `_do_silent_save_write`), and the MCP tools `mempalace_diary_write`, `mempalace_checkpoint` and
  `mempalace_add_drawer`, whose input schemas declare `session_id` (mempalace `mcp_server/schemas.py`).
- Raw, as given: the session-mode convo miner (the transcript's file stem), the sweeper (the transcript's
  `sessionId`) and the opencode, warp and hermes adapters. Claude Code transcript stems are already in the
  sanitised charset (0 of 1927 outside it, the Oracle's census on 2026-12-26), so for them both forms are the same.
