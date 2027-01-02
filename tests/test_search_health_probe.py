"""Flow a9c8ec64: the companion's health probe, ``GET /search?q=_health_probe&limit=1``, gets a bounded path.

The probe took the whole search path: the read semaphore, the tool executor, the embedder, pgvector, BM25 and the
graph, then the reranker. Under load it passed the companion's 10 s budget, and the companion served 503 for 70 s.
The exact probe request is now answered by one indexed keyword lookup under ``SET LOCAL statement_timeout``, on its
own threads, with no embedding and no wait on ``_read_sem``. (Since the CodeRabbit round the cap is a plain
``SET statement_timeout`` on an async connection the worker polls to the probe's deadline.) It still fails (503, never 200) when the database cannot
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

    def poll(self):  # an async connection that is always ready
        return psycopg2.extensions.POLL_OK

    def fileno(self):
        return -1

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
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)
        # CodeRabbit 5066515345: after the env patches start, so their cleanup restores a key the runner had set.
        os.environ.pop("PALACE_API_KEY", None)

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
        self.assertIsNotNone(cap, "the lookup ran without a statement_timeout")
        self.assertLess(cap, 10)
        self.assertIn("statement_timeout", self.cur.sql[0], "the cap must be set before the lookup runs")
        lookups = [(s, p) for s, p in zip(self.cur.sql, self.cur.params) if "statement_timeout" not in s]
        self.assertEqual(len(lookups), 1, lookups)
        sql, params = lookups[0]
        self.assertIn("doc_tsv @@", sql)
        self.assertRegex(sql, r"LIMIT 1\b")
        self.assertEqual(list(params), [PROBE])
        self.assertTrue(self.conn.closed, "the probe left its connection open")
        _args, kwargs = self.connect.call_args
        self.assertLessEqual(kwargs.get("connect_timeout", 99), 5)
        self.assertEqual(kwargs.get("async_"), 1, "a blocking connection outlives the probe's deadline")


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

    def _recorded(self):
        return main._db_errors_summary()["total_last_window"]

    async def test_each_driver_failure_is_recorded_once_for_health(self):
        # CodeRabbit 5067999971: only a connect failure reached the db_errors ring; a statement cancelled at its
        # cap, a lost connection or a missing table went to client_detail, which records nothing.
        cases = (
            ("statement cancelled", "cur", psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")),
            ("connection lost", "cur", psycopg2.OperationalError("server closed the connection unexpectedly")),
            ("missing table", "cur", psycopg2.errors.UndefinedTable('relation "mempalace_drawers" does not exist')),
            ("connect refused", "connect", psycopg2.OperationalError("could not connect to server")),
        )
        for name, where, exc in cases:
            with self.subTest(name):
                self.cur.fail, self.connect.side_effect = None, None
                if where == "cur":
                    self.cur.fail = exc
                else:
                    self.connect.side_effect = exc
                before = self._recorded()
                await self._assert_503()
                self.assertEqual(self._recorded() - before, 1)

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
        # so this one takes the search path. Since Flow 823f0119 the door sends the cleaned query on to mempalace_search.
        from mempalace.query_sanitizer import sanitize_query

        q = ("You are a helpful agent. " * 20) + "\n" + PROBE
        args = await self._assert_normal(q=q)
        self.assertNotEqual(sanitize_query(q)["clean_query"], q)
        self.assertEqual(args["query"], sanitize_query(q)["clean_query"])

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


class TestTheProbeHasItsOwnThreads(unittest.TestCase):
    # CodeRabbit 5066515336: a second module-level _PROBE_EXECUTOR replaced the memcg probe's one-thread pool.
    def test_the_search_probe_pool_is_not_the_memcg_pool_or_the_fast_pool(self):
        self.assertEqual(main._PROBE_EXECUTOR._max_workers, 1)
        search_pool = getattr(main, "_SEARCH_PROBE_EXECUTOR", None)
        self.assertIsNotNone(search_pool)
        self.assertIsNot(search_pool, main._PROBE_EXECUTOR)
        self.assertIsNot(search_pool, main._FAST_EXECUTOR)


class TestTheLookupRunsOnTheSearchPool(_Base):
    # Oracle pd#480 r1 row G2: the pool test above compares two objects; a lookup submitted to _PROBE_EXECUTOR
    # (the memcg probe's one thread) stayed green. The connect runs inside _lookup, so its thread is the lookup's.
    async def test_the_lookup_runs_on_a_palace_search_probe_thread(self):
        import threading

        names = []
        self.connect.side_effect = lambda *a, **k: names.append(threading.current_thread().name) or self.conn
        out = await _search()
        self.assertTrue(out["health_probe"]["ok"])
        self.assertEqual(len(names), 1)
        self.assertTrue(names[0].startswith("palace-search-probe"), names)

    # Oracle pd#480 r1 (1), optional: the worker's deadline started when a thread picked the job up. A queued job is
    # cancelled when wait_for gives up, but one a worker takes in the moment before that cancel lands ran a full cap
    # more after its request had been answered 503. The deadline is now the request's, fixed before submit.
    def test_a_lookup_whose_request_deadline_has_passed_never_connects(self):
        lookup = getattr(main, "_health_probe_lookup", None)
        self.assertIsNotNone(lookup)
        with self.assertRaises(main._HealthProbeDeadline):
            lookup("postgresql:///fake", time.monotonic() - 0.01)
        self.connect.assert_not_called()

    async def test_the_lookup_gets_the_request_deadline_fixed_before_submit(self):
        seen = []
        real = getattr(main, "_health_probe_lookup", None)
        self.assertIsNotNone(real)

        def spy(dsn, deadline):
            seen.append(deadline - time.monotonic())
            return real(dsn, deadline)

        with patch.object(main, "_health_probe_lookup", spy), patch.object(main, "PALACE_HEALTH_PROBE_TIMEOUT_S", 2.0):
            await _search()
        self.assertEqual(len(seen), 1)
        self.assertLessEqual(seen[0], 2.0)
        self.assertGreater(seen[0], 1.0)


class _StalledPostgres:
    """A local TCP server that finishes the postgres startup handshake, then never answers a query.

    It stands for a backend that has accepted the connection and stopped responding, which statement_timeout
    (enforced by that backend) cannot end. ``connections`` counts the probes that reached it. With
    ``answer=True`` it answers instead: the SET, then one row for the lookup (simple query protocol, which
    psycopg2 uses); ``queries`` counts the queries it answered."""

    def __init__(self, answer=False):
        self.answer, self.queries = answer, 0
        import socket
        import threading

        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self.port = self._sock.getsockname()[1]
        self.dsn = f"host=127.0.0.1 port={self.port} user=probe dbname=probe sslmode=disable"
        self.connections = 0
        self._clients = []
        self._closed = False
        threading.Thread(target=self._serve, daemon=True).start()

    @staticmethod
    def _msg(kind, body):
        import struct

        return kind + struct.pack("!I", len(body) + 4) + body

    def _serve(self):
        import struct

        while not self._closed:
            try:
                c, _ = self._sock.accept()
            except OSError:
                return
            self._clients.append(c)
            self.connections += 1
            try:
                n = struct.unpack("!I", c.recv(4))[0]
                c.recv(n - 4)
                out = self._msg(b"R", struct.pack("!I", 0))
                for k, v in (("client_encoding", "UTF8"), ("server_version", "16.0"),
                             ("standard_conforming_strings", "on"), ("integer_datetimes", "on"),
                             ("DateStyle", "ISO, MDY")):
                    out += self._msg(b"S", k.encode() + b"\0" + v.encode() + b"\0")
                out += self._msg(b"K", struct.pack("!II", 1, 2)) + self._msg(b"Z", b"I")
                c.sendall(out)
                if self.answer:
                    self._answer(c)
            except OSError:
                continue  # the client side reads whatever comes next and gets nothing

    def _answer(self, c):
        import struct

        while True:
            head = c.recv(5)
            if len(head) < 5:
                return
            kind, n = head[:1], struct.unpack("!I", head[1:])[0]
            body = b""
            while len(body) < n - 4:
                body += c.recv(n - 4 - len(body))
            if kind != b"Q":
                return  # Terminate, or anything this fake does not speak
            self.queries += 1
            if b"statement_timeout" in body:
                c.sendall(self._msg(b"C", b"SET\0") + self._msg(b"Z", b"I"))
                continue
            field = b"id\0" + struct.pack("!IhIhih", 0, 0, 25, -1, -1, 0)
            row = b"drawer_1"
            c.sendall(self._msg(b"T", struct.pack("!h", 1) + field)
                      + self._msg(b"D", struct.pack("!hI", 1, len(row)) + row)
                      + self._msg(b"C", b"SELECT 1\0") + self._msg(b"Z", b"I"))

    def close(self):
        self._closed = True
        for c in [self._sock] + self._clients:
            try:
                c.close()
            except OSError:
                pass


class TestAStalledLookupFreesItsWorker(unittest.IsolatedAsyncioTestCase):
    # CodeRabbit 5066515339: wait_for answered 503 but left the thread blocked in the lookup, so two stalls held
    # both workers and every later probe timed out in the queue without reaching the database.
    async def test_three_stalled_probes_each_reach_the_database_and_leave_the_pool_free(self):
        srv = _StalledPostgres()
        self.addCleanup(srv.close)
        with patch.object(main._mp, "_config", _POSTGRES), \
             patch.dict(os.environ, {"MEMPALACE_POSTGRES_DSN": srv.dsn}), \
             patch.object(main, "PALACE_HEALTH_PROBE_TIMEOUT_S", 0.5):
            for i in range(3):
                t0 = time.monotonic()
                with self.assertRaises(HTTPException) as cm:
                    await asyncio.wait_for(main.search_health_probe(), 5.0)
                elapsed = time.monotonic() - t0
                self.assertEqual(cm.exception.status_code, 503)
                # the deadline's 503, not a protocol error: the handshake passed and the lookup went unanswered
                self.assertIn("no answer in", str(cm.exception.detail))
                self.assertGreaterEqual(elapsed, 0.45, i)
                self.assertLess(elapsed, 2.0, i)
                await asyncio.sleep(0.3)  # the worker's own deadline is the probe's; give it a beat to unwind
            self.assertEqual(srv.connections, 3, "a later probe never reached the database")
            pool = getattr(main, "_SEARCH_PROBE_EXECUTOR", main._PROBE_EXECUTOR)
            free = pool.submit(lambda: "free")
            self.assertEqual(free.result(timeout=2.0), "free")


class TestTheRealDriverPathAnswers(unittest.IsolatedAsyncioTestCase):
    # The fakes above stand in for psycopg2; this runs the real async driver against a local server that answers.
    async def test_an_answering_server_is_a_200_with_a_match(self):
        srv = _StalledPostgres(answer=True)
        self.addCleanup(srv.close)
        with patch.object(main._mp, "_config", _POSTGRES), \
             patch.dict(os.environ, {"MEMPALACE_POSTGRES_DSN": srv.dsn}):
            out = await asyncio.wait_for(main.search_health_probe(), 5.0)
        self.assertTrue(out["health_probe"]["ok"])
        self.assertTrue(out["health_probe"]["matched"])
        self.assertEqual(srv.queries, 2)  # the SET, then the lookup


class TestTheTimeoutSetting(unittest.TestCase):
    # CodeRabbit body item (main.py:5469): 0, a negative number or nan made every probe a 503 or no cap at all.
    def test_a_value_that_is_not_a_positive_finite_number_falls_back_to_5s(self):
        parse = getattr(main, "_health_probe_timeout_s", None)
        self.assertIsNotNone(parse)
        for raw in ("0", "-1", "nan", "inf", "-inf", "abc", "", None):
            with self.subTest(raw=raw):
                self.assertEqual(parse(raw), 5.0)
        self.assertEqual(parse("2.5"), 2.5)
        self.assertEqual(parse(" 7 "), 7.0)


if __name__ == "__main__":
    unittest.main()
