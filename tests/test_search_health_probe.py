"""Flow a9c8ec64: the companion's health probe, ``GET /search?q=_health_probe&limit=1``, gets a bounded path.

The probe took the whole search path: the read semaphore, the tool executor, the embedder, pgvector, BM25 and the
graph, then the reranker. Under load it passed the companion's 10 s budget, and the companion served 503 for 70 s.
The exact probe request is now answered by one indexed keyword lookup under ``SET LOCAL statement_timeout``, on its
own threads, with no embedding and no wait on ``_read_sem``. It still fails (503, never 200) when the database cannot
answer. Every other request, including near-misses of the probe, is unchanged.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import psycopg2  # noqa: E402
from fastapi import HTTPException  # noqa: E402

import main  # noqa: E402
import search_routes  # noqa: E402

PROBE = "_health_probe"
_POSTGRES = type("FakeConfig", (), {"backend": "postgres", "palace_path": "/nonexistent"})()
_CHROMA = type("FakeConfig", (), {"backend": "chroma", "palace_path": "/nonexistent"})()


def _envelope(payload):
    return {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}


class _Cursor:
    def __init__(self, row=("drawer_1",), fail=None):
        self.row, self.fail, self.sql, self.params = row, fail, [], []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def execute(self, sql, params=None):
        self.sql.append(sql)
        self.params.append(params)
        if self.fail is not None and "statement_timeout" not in sql:
            raise self.fail

    def fetchone(self):
        return self.row


class _Conn:
    def __init__(self, cur):
        self.cur, self.closed = cur, False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def cursor(self):
        return self.cur

    def close(self):
        self.closed = True


async def _search(q=PROBE, limit=1, kind="content", wing=None, room=None, all_classes=False, x_api_key=None):
    return await search_routes.search(
        q=q, limit=limit, kind=kind, wing=wing, room=room, rerank=False, all_classes=all_classes,
        x_api_key=x_api_key,
    )


class _Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cur = _Cursor()
        self.conn = _Conn(self.cur)
        self.connect = MagicMock(return_value=self.conn)
        self.handle = MagicMock(return_value=_envelope({"query": "q", "results": []}))
        self._patches = [
            patch.object(main._mp, "_config", _POSTGRES),
            patch.dict(os.environ, {"MEMPALACE_POSTGRES_DSN": "postgresql:///fake"}),
            patch.dict(os.environ, {}, clear=False),
            patch("psycopg2.connect", self.connect),
            patch.object(main._mp, "handle_request", self.handle),
        ]
        os.environ.pop("PALACE_API_KEY", None)
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

    def _statement_timeout_s(self):
        for sql in self.cur.sql:
            m = re.search(r"statement_timeout\s*=\s*'(\d+)(ms|s)'", sql)
            if m:
                return int(m.group(1)) / (1000 if m.group(2) == "ms" else 1)
        return None


class TestTheProbeAnswersWhileTheReadsAreFull(_Base):
    async def test_the_probe_answers_inside_its_cap_with_every_read_slot_taken(self):
        held = 0
        try:
            while not main._read_sem.locked():
                await main._read_sem.acquire()
                held += 1
            t0 = time.monotonic()
            out = await asyncio.wait_for(_search(), 2.0)
            elapsed = time.monotonic() - t0
        except asyncio.TimeoutError:
            self.fail("the probe queued behind _read_sem")
        finally:
            for _ in range(held):
                main._read_sem.release()
        self.assertLess(elapsed, 2.0)
        self.assertEqual(out["results"], [])
        self.assertTrue(out["health_probe"]["ok"])
        self.handle.assert_not_called()  # no embedding, no MCP tool call

    async def test_the_lookup_is_one_capped_indexed_keyword_query_on_the_constant(self):
        await _search()
        cap = self._statement_timeout_s()
        self.assertIsNotNone(cap, "the lookup ran without SET LOCAL statement_timeout")
        self.assertLess(cap, 10)
        self.assertTrue(any("SET LOCAL" in s for s in self.cur.sql))
        lookups = [(s, p) for s, p in zip(self.cur.sql, self.cur.params) if "statement_timeout" not in s]
        self.assertEqual(len(lookups), 1, lookups)
        sql, params = lookups[0]
        self.assertIn("doc_tsv @@", sql)
        self.assertRegex(sql, r"LIMIT 1\b")
        self.assertEqual(list(params), [PROBE])
        self.assertTrue(self.conn.closed, "the probe left its connection open")
        _args, kwargs = self.connect.call_args
        self.assertLessEqual(kwargs.get("connect_timeout", 99), 5)


class TestTheProbeFailsWhenTheDatabaseCannotAnswer(_Base):
    async def _assert_503(self, within=3.0):
        t0 = time.monotonic()
        with self.assertRaises(HTTPException) as cm:
            await asyncio.wait_for(_search(), within + 2)
        self.assertEqual(cm.exception.status_code, 503)
        self.assertLess(time.monotonic() - t0, within)
        return cm.exception

    async def test_an_unreachable_database_is_503(self):
        self.connect.side_effect = psycopg2.OperationalError("could not connect to server")
        await self._assert_503()

    async def test_a_cancelled_statement_is_503(self):
        self.cur.fail = psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
        await self._assert_503()

    async def test_a_missing_table_is_503(self):
        self.cur.fail = psycopg2.errors.UndefinedTable('relation "mempalace_drawers" does not exist')
        await self._assert_503()

    async def test_a_connect_that_hangs_is_503_at_the_cap(self):
        def hang(*_a, **_k):
            time.sleep(2.5)
            return self.conn

        self.connect.side_effect = hang
        with patch.object(main, "PALACE_HEALTH_PROBE_TIMEOUT_S", 0.5, create=True):
            await self._assert_503(within=2.0)

    async def test_no_postgres_dsn_is_503(self):
        with patch.dict(os.environ, {"MEMPALACE_POSTGRES_DSN": ""}), \
             patch.object(main._mp._config, "postgres_dsn", None, create=True):
            await self._assert_503()


class TestEveryOtherRequestIsUnchanged(_Base):
    async def _assert_normal(self, **kw):
        call = AsyncMock(return_value=_envelope({"query": kw.get("q", PROBE), "results": []}))
        with patch.object(main, "_call", call):
            await _search(**kw)
        call.assert_awaited_once()
        sent = call.await_args.args[0]["params"]
        self.assertEqual(sent["name"], "mempalace_search")
        self.connect.assert_not_called()
        return sent["arguments"]

    async def test_a_normal_query_takes_the_search_path(self):
        args = await self._assert_normal(q="pgvector lazy index", limit=1)
        self.assertEqual(args, {"query": "pgvector lazy index", "limit": 1})

    async def test_near_misses_of_the_probe_take_the_search_path(self):
        for kw in (
            {"q": PROBE + " "},
            {"q": " " + PROBE},
            {"q": PROBE.upper()},
            {"q": PROBE + "\n"},
            {"q": PROBE, "limit": 5},
            {"q": PROBE, "limit": 0},
            {"q": PROBE, "kind": "all"},
            {"q": PROBE, "wing": "memorypalace"},
            {"q": PROBE, "room": "problems"},
            {"q": PROBE, "all_classes": True},
        ):
            with self.subTest(**{k: repr(v) for k, v in kw.items()}):
                self.connect.reset_mock()
                await self._assert_normal(**kw)

    async def test_a_query_the_sanitizer_would_cut_down_to_the_probe_takes_the_search_path(self):
        # mempalace's sanitizer can reduce a long contaminated query to its tail; the bounded path compares the raw q,
        # and the raw q goes on to mempalace_search (and its sanitizer) unchanged.
        q = ("You are a helpful agent. " * 20) + "\n" + PROBE
        args = await self._assert_normal(q=q)
        self.assertEqual(args["query"], q)

    async def test_the_chroma_backend_keeps_the_search_path(self):
        with patch.object(main._mp, "_config", _CHROMA):
            await self._assert_normal(q=PROBE)


class TestTheProbeIsNoWayAroundTheKey(_Base):
    def setUp(self):
        super().setUp()
        self.key = "-".join(("probe", "test", "key", "built", "at", "run", "time"))
        p = patch.dict(os.environ, {"PALACE_API_KEY": self.key})
        p.start()
        self.addCleanup(p.stop)

    async def test_no_key_is_401_and_touches_nothing(self):
        for bad in (None, "", "wrong"):
            with self.subTest(key=bad):
                with self.assertRaises(HTTPException) as cm:
                    await _search(x_api_key=bad)
                self.assertEqual(cm.exception.status_code, 401)
        self.connect.assert_not_called()
        self.handle.assert_not_called()

    async def test_the_right_key_gets_the_probe(self):
        out = await _search(x_api_key=self.key)
        self.assertTrue(out["health_probe"]["ok"])
        self.connect.assert_called_once()


if __name__ == "__main__":
    unittest.main()
