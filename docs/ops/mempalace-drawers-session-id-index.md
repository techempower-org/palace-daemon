# mempalace_drawers (metadata->>'session_id') index

A schema change on the production palace for `GET /session` (#240). **Not built yet.** Like the 11-18 and 11-21
indexes, it is built by hand in a window the fleet lead has given a go for; this page is the run-book.

## Why

`GET /session?session_id=<id>` returns every drawer and diary entry carrying that `session_id` metadata key, in
filed order. Its query:

    SELECT d.id, d.wing, d.room, d.document, d.metadata, (d.metadata->>'filed_at') AS filed_at
    FROM mempalace_drawers d WHERE d.metadata->>'session_id' = $1
    ORDER BY (d.metadata->>'filed_at') ASC NULLS LAST, d.id ASC LIMIT $2

The metadata GIN index serves `@>`, not `->>`. A read-only `EXPLAIN` on 2026-12-20, before the index: `Parallel
Seq Scan on mempalace_drawers d`, cost 392,279, filter on `metadata->>'session_id'`. That is the 30 s statement
timeout, so the route refuses (503, naming this index) until the index is present and valid. It never scans.

The order is `filed_at, id`, not `id` alone, on purpose: an `ORDER BY id LIMIT n` lets the planner choose a
primary-key walk with a filter, the scan the index exists to avoid (mempalace's 2026-11-24 `source_file` lesson).

## Change

    SET statement_timeout = 0;   -- this session only; see manual-vacuum.md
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

- `/silent-save` passes its body's `session_id` to `tool_diary_write` (from #240; before that it was dropped).
- `mempalace_diary_write` and `mempalace_checkpoint` over MCP do not declare `session_id` in their input schemas,
  so MCP clients cannot set it yet. That threading is in techempower-org/mempalace, not here.
