"""GET /search/fast and POST /search/hybrid search the sanitized query and say so (Flow 6a099671).

Only the /mcp door (mempalace's ``tool_search``) ran ``sanitize_query``: /search/fast put ``q`` in its SQL as
given, and /search/hybrid reranked, and fell back to BM25, on the raw text. Fakes only: no database, no tool call.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main  # noqa: E402
from fastapi import HTTPException  # noqa: E402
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
    async def _run(self, q):
        bm25 = AsyncMock(return_value=list(HITS))
        with patch.object(main, "_check_auth"), patch.object(main, "bm25_fast", bm25):
            out = await main.search_fast(q=q, limit=5, wing=None, x_api_key=None)
        return out, bm25

    async def test_a_contaminated_query_is_searched_clean_and_reported(self):
        out, bm25 = await self._run(RAW)
        self.assertEqual(bm25.await_args.args[0], CLEAN)
        self.assertIsInstance(out, dict, "the response carries no sanitizer report")
        self.assertEqual(out["results"], HITS)
        self.assertIs(out["query_sanitized"], True)
        self.assertEqual(out["sanitizer"]["clean_query"], CLEAN)
        self.assertEqual(out["sanitizer"]["original_length"], len(RAW))
        self.assertNotIn("was_sanitized", out["sanitizer"])

    async def test_an_unchanged_query_still_answers_a_bare_list(self):
        out, bm25 = await self._run("pjsip registration")
        self.assertEqual(bm25.await_args.args[0], "pjsip registration")
        self.assertEqual(out, HITS)

    async def test_a_missing_sanitizer_refuses_and_never_searches_the_raw_query(self):
        with patch.dict(sys.modules, NO_SANITIZER), patch.object(main, "_check_auth"), \
                patch.object(main, "bm25_fast", AsyncMock(return_value=[])) as bm25:
            with self.assertRaises(HTTPException) as ctx:
                await main.search_fast(q="pjsip", limit=5, wing=None, x_api_key=None)
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertIn("sanitizer", ctx.exception.detail)
        bm25.assert_not_awaited()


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


class HookClient(unittest.TestCase):
    """clients/hook.py reads /search/fast: the bare list, and the object a changed query answers."""

    def _search(self, payload):
        spec = importlib.util.spec_from_file_location("hook_sanitize", os.path.join(_ROOT, "clients", "hook.py"))
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        resp = MagicMock(status=200)
        resp.read.return_value = json.dumps(payload).encode()
        resp.__enter__.return_value = resp
        with patch.object(hook, "_request_headers", return_value={}), \
                patch.object(hook.urllib.request, "urlopen", return_value=resp):
            return hook._search_fast("http://127.0.0.1:1", "q")

    def test_both_shapes_give_the_hits(self):
        self.assertEqual(self._search(HITS), HITS)
        self.assertEqual(self._search({"results": HITS, "query_sanitized": True, "sanitizer": {}}), HITS)

    def test_an_object_without_a_results_list_is_a_failure(self):
        self.assertIsNone(self._search({"error": "x"}))


if __name__ == "__main__":
    unittest.main()
