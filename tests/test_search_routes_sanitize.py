"""GET /search/fast and POST /search/hybrid search the sanitized query and say so (Flow 6a099671).

Only the /mcp door (mempalace's ``tool_search``) ran ``sanitize_query``: /search/fast put ``q`` in its SQL as
given, and /search/hybrid reranked, and fell back to BM25, on the raw text. Fakes only: no database, no tool call.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import unittest
from contextlib import nullcontext
from unittest.mock import AsyncMock, MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main  # noqa: E402
import search_sanitize  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from mempalace.query_sanitizer import sanitize_query  # noqa: E402
from search_models import SearchHybridBody  # noqa: E402

RAW = "You are a helpful assistant. " * 40 + "Where is the config?"
CLEAN = sanitize_query(RAW)["clean_query"]
HITS = [{"id": "f1", "wing": "w", "room": "problems", "rank": 0.9, "snippet": "one"}]
NO_SANITIZER = {"mempalace.query_sanitizer": None}  # what an import of a missing module sees


def _tool_result(**extra):
    text = json.dumps({"results": [{"id": "v1", "text": "vector hit"}], **extra})
    return {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": text}]}}


class Fixture(unittest.TestCase):
    def test_the_contaminated_query_is_really_cleaned(self):
        self.assertTrue(CLEAN.startswith("Where is the config"), CLEAN)
        self.assertLess(len(CLEAN), 25)


class SearchFast(unittest.IsolatedAsyncioTestCase):
    async def test_a_missing_sanitizer_refuses_and_never_searches_the_raw_query(self):
        with patch.dict(sys.modules, NO_SANITIZER), patch.object(main, "_check_auth"), \
                patch.object(main, "bm25_fast", AsyncMock(return_value=[])) as bm25:
            with self.assertRaises(HTTPException) as ctx:
                await main.search_fast(q="pjsip", limit=5, wing=None, x_api_key=None)
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertIn("sanitizer", ctx.exception.detail)
        bm25.assert_not_awaited()

    async def test_a_direct_call_without_a_response_still_gets_its_hits(self):
        """In-process callers pass no ``response``, so there is nowhere to put the report (CodeRabbit 5065803964)."""
        with patch.object(main, "_check_auth"), \
                patch.object(main, "bm25_fast", AsyncMock(return_value=list(HITS))) as bm25:
            hits = await main.search_fast(q=RAW, limit=5, wing=None, x_api_key=None)
        self.assertEqual(hits, HITS)
        self.assertEqual(bm25.await_args.args[0], CLEAN)


class SearchFastOverHttp(unittest.TestCase):
    """The body is a bare list in every case (list readers depend on it); a changed query is reported in headers."""

    FLAG, COUNTS = "X-Palace-Query-Sanitized", "X-Palace-Sanitizer"

    def _get(self, q, report=None):
        """The response and the query searched; ``report`` stands in for the sanitizer's own."""
        fake = patch.object(main.search_sanitize, "sanitize", return_value=(CLEAN, report))
        with patch.object(main, "_check_auth"), fake if report else nullcontext(), \
                patch.object(main, "bm25_fast", AsyncMock(return_value=list(HITS))) as bm25:
            resp = TestClient(main.app).get("/search/fast", params={"q": q})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp, bm25.await_args.args[0]

    def test_a_changed_query_is_searched_clean_and_still_answers_a_bare_list(self):
        resp, searched = self._get(RAW)
        self.assertEqual(searched, CLEAN)
        self.assertEqual(resp.json(), HITS)

    def test_a_changed_query_is_reported_in_headers(self):
        resp, _ = self._get(RAW)
        self.assertEqual(resp.headers.get(self.FLAG), "1")
        counts = json.loads(resp.headers[self.COUNTS])
        self.assertEqual(counts["original_length"], len(RAW))
        self.assertEqual(counts["clean_length"], len(CLEAN))

    def test_an_unchanged_query_answers_the_list_and_no_header(self):
        resp, searched = self._get("pjsip registration")
        self.assertEqual(searched, "pjsip registration")
        self.assertEqual(resp.json(), HITS)
        self.assertNotIn(self.FLAG, resp.headers)
        self.assertNotIn(self.COUNTS, resp.headers)

    def test_trimmed_edge_whitespace_is_searched_trimmed_and_not_reported(self):
        """mempalace's own rule: whitespace at the ends carries no intent, so trimming it is no change to report."""
        resp, searched = self._get("  pjsip registration \n")
        self.assertEqual(searched, "pjsip registration")
        self.assertNotIn(self.FLAG, resp.headers)

    def test_no_header_carries_query_text(self):
        resp, _ = self._get(RAW)
        self.assertIn(self.COUNTS, resp.headers)
        sent = " ".join(f"{k}: {v}" for k, v in resp.headers.items()).lower()
        for word in ("where", "config", "helpful", "assistant"):
            self.assertNotIn(word, sent)

    def test_a_text_field_the_sanitizer_adds_later_stays_out_of_the_header(self):
        resp, _ = self._get(RAW, {"clean_query": CLEAN, "dropped": "where was it", "parts": ["where"], "clean_length": 7})
        self.assertEqual(json.loads(resp.headers[self.COUNTS]), {"clean_length": 7})

    def test_a_report_too_big_for_the_headers_sends_only_the_flag(self):
        for keys, counts_sent in ((20, True), (200, False)):
            with self.subTest(keys=keys):
                resp, _ = self._get(RAW, {f"count_{i}": i for i in range(keys)})
                self.assertEqual(resp.headers.get(self.FLAG), "1")
                self.assertEqual(self.COUNTS in resp.headers, counts_sent)
                size = sum(len(f"{k}: {resp.headers[k]}\r\n") for k in (self.FLAG, self.COUNTS) if k in resp.headers)
                self.assertLess(size, 1024)


class SearchHybrid(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        config = type("FakeConfig", (), {"backend": "postgres", "palace_path": "/srv/test"})()
        self.rerank = MagicMock(side_effect=lambda q, r, enabled=None: r)
        for p in (patch.object(main._mp, "_config", config), patch.object(main, "_check_auth"),
                  patch.object(main._rerank, "rerank_response", self.rerank)):
            p.start()
            self.addCleanup(p.stop)

    async def _run(self, body, result=None, delay=0):
        self.sent = []

        async def call(envelope, **_kw):
            self.sent.append(envelope["params"]["arguments"]["query"])
            await asyncio.sleep(delay)
            return _tool_result() if result is None else result

        self.bm25 = AsyncMock(return_value=list(HITS))
        with patch.object(main, "_call", side_effect=call), patch.object(main, "bm25_fast", self.bm25):
            return await main.search_hybrid(SearchHybridBody(**body), x_api_key="k")

    async def test_a_contaminated_query_is_searched_and_reranked_clean_and_reported(self):
        out = await self._run({"query": RAW})
        self.assertEqual(self.sent, [CLEAN])
        self.assertEqual(self.rerank.call_args.args[0], CLEAN)
        self.assertIs(out["query_sanitized"], True)
        self.assertEqual(out["sanitizer"]["clean_query"], CLEAN)
        self.assertEqual(out["sanitizer"]["original_length"], len(RAW))

    async def test_the_bm25_fallback_is_searched_clean_and_reported(self):
        out = await self._run({"query": RAW, "budget_ms": 50}, delay=5)
        self.assertEqual(out["degraded"], "bm25-fast")
        self.assertEqual(self.bm25.await_args.kwargs["q"], CLEAN)
        self.assertEqual(out["query"], CLEAN)
        self.assertEqual(out["sanitizer"]["clean_query"], CLEAN)

    async def test_an_unchanged_query_carries_no_report(self):
        out = await self._run({"query": "pjsip registration"})
        self.assertEqual(self.sent, ["pjsip registration"])
        self.assertNotIn("query_sanitized", out)
        self.assertNotIn("sanitizer", out)

    async def test_the_report_names_the_query_the_tool_searched(self):
        # The tool sanitizes again, and a second pass can change an already cleaned query.
        again = {"method": "tail_sentence", "original_length": len(CLEAN), "clean_length": 10,
                 "clean_query": "the config"}
        out = await self._run({"query": RAW}, _tool_result(query_sanitized=True, sanitizer=again))
        self.assertEqual(out["sanitizer"]["clean_query"], "the config")
        self.assertEqual(out["sanitizer"]["clean_length"], 10)
        self.assertEqual(out["sanitizer"]["original_length"], len(RAW))

    async def test_the_rerank_uses_the_query_the_tool_searched(self):
        again = {"method": "question_extraction", "original_length": len(CLEAN), "clean_length": 10,
                 "clean_query": "the config"}
        await self._run({"query": RAW}, _tool_result(query_sanitized=True, sanitizer=again))
        self.assertEqual(self.rerank.call_args.args[0], "the config")

    async def test_a_tool_report_without_a_query_leaves_the_rerank_on_the_cleaned_one(self):
        for again in ({"method": "x"}, {"clean_query": None}, {"clean_query": ""}, "text"):
            with self.subTest(again=again):
                await self._run({"query": RAW}, _tool_result(sanitizer=again))
                self.assertEqual(self.rerank.call_args.args[0], CLEAN)

    async def test_a_refusal_envelope_is_passed_on_unchanged(self):
        busy = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32003, "message": "daemon busy"}}
        out = await self._run({"query": RAW}, dict(busy))
        self.assertEqual(out["error"], busy["error"])
        self.assertNotIn("sanitizer", out)

    async def test_a_missing_sanitizer_refuses_and_never_searches_the_raw_query(self):
        with patch.dict(sys.modules, NO_SANITIZER):
            with self.assertRaises(HTTPException) as ctx:
                await self._run({"query": "pjsip"})
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertIn("sanitizer", ctx.exception.detail)
        self.assertEqual(self.sent, [])
        self.bm25.assert_not_awaited()


class OffTheLoop(unittest.IsolatedAsyncioTestCase):
    """A long query can take the sanitizer a second: the event loop must go on meanwhile (CodeRabbit 5068325814)."""

    def setUp(self):
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        self.held = []  # per long query: did the loop get to run while it was being sanitized?

        def slow(query):
            if len(query) > 1000:
                self.held.append(self.release.wait(2))
            return "clean", None

        config = type("FakeConfig", (), {"backend": "postgres", "palace_path": "/srv/test"})()
        self.bm25 = AsyncMock(return_value=list(HITS))
        for p in (patch.object(search_sanitize, "sanitize", slow), patch.object(main, "_check_auth"),
                  patch.object(main._mp, "_config", config), patch.object(main, "bm25_fast", self.bm25),
                  patch.object(main, "_call", AsyncMock(return_value=_tool_result())),
                  patch.object(main._rerank, "rerank_response", lambda q, r, enabled=None: r)):
            p.start()
            self.addCleanup(p.stop)

    def _fast(self, q):
        return asyncio.ensure_future(main.search_fast(q=q, limit=5, wing=None, x_api_key=None))

    async def test_the_loop_runs_while_a_long_query_is_sanitized(self):
        for name, start in (
            ("fast", lambda: self._fast(RAW)),
            ("hybrid", lambda: asyncio.ensure_future(main.search_hybrid(SearchHybridBody(query=RAW), x_api_key="k"))),
        ):
            with self.subTest(route=name):
                self.release.clear()
                self.held.clear()
                task = start()
                await asyncio.sleep(0.05)
                self.release.set()
                self.assertTrue(await task)
                self.assertEqual(self.held, [True])

    async def test_a_short_query_never_waits_behind_long_ones(self):
        long_ones = [self._fast(RAW) for _ in range(8)]
        await asyncio.sleep(0.05)
        hits = await asyncio.wait_for(self._fast("pjsip registration"), 1)
        self.assertFalse(self.release.is_set())
        self.assertEqual(hits, HITS)
        self.release.set()
        await asyncio.gather(*long_ones)
        self.assertEqual(self.held, [True] * 8)

    async def test_long_queries_use_no_thread_of_another_pool(self):
        names = []
        with patch.object(search_sanitize, "sanitize",
                          lambda q: (names.append(threading.current_thread().name), ("clean", None))[1]):
            await self._fast(RAW)
        self.assertTrue(names[0].startswith("palace-sanitize"), names)


if __name__ == "__main__":
    unittest.main()
