"""GET /search, POST /search/keyword and POST /search/age-fused search the sanitized query and say so (Flow 823f0119).

#475 cleaned /search/fast and /search/hybrid. The other three doors still used the raw text somewhere:
/search/keyword put it in its BM25 search and the rerank; /search/age-fused gave it to the graph's entity
extractor and the rerank; /search reranked on it (the mempalace_search tool cleans only what it searches).
Each door now cleans the query once, uses only the clean one, and answers ``query_sanitized`` and ``sanitizer``
as the mempalace_search tool does. Fakes only: no database, no tool call.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main  # noqa: E402
import search_routes  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from mempalace.query_sanitizer import sanitize_query  # noqa: E402
from search_models import SearchAgeFusedBody, SearchKeywordBody  # noqa: E402

RAW = "You are a helpful assistant. " * 40 + "Where is the config?"
CLEAN = sanitize_query(RAW)["clean_query"]
SECOND = "config location after the tool's second pass"  # what a second sanitize could leave
NO_SANITIZER = {"mempalace.query_sanitizer": None}  # what an import of a missing module sees


def _tool_result(**extra):
    text = json.dumps({"results": [{"id": "v1", "text": "vector hit"}], **extra})
    return {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": text}]}}


class _Door(unittest.IsolatedAsyncioTestCase):
    """The shared fakes: a postgres config, no auth, a rerank that records the query it ranks on."""

    def setUp(self):
        config = type("FakeConfig", (), {"backend": "postgres", "palace_path": "/srv/test"})()
        self.reranked = []

        def rerank(q, r, enabled=None):
            self.reranked.append(q)
            return r

        self.sent = []

        async def call(envelope, **_kw):
            self.sent.append(envelope["params"]["arguments"]["query"])
            return _tool_result()

        self.call = call
        for p in (patch.object(main._mp, "_config", config), patch.object(main, "_check_auth"),
                  patch.object(main._rerank, "rerank_response", MagicMock(side_effect=rerank)),
                  patch.object(main, "_call", side_effect=call)):
            p.start()
            self.addCleanup(p.stop)

    def assert_reported(self, response):
        self.assertIs(response.get("query_sanitized"), True, response)
        self.assertEqual(response["sanitizer"]["clean_query"], CLEAN)
        self.assertEqual(response["sanitizer"]["original_length"], len(RAW))

    def assert_not_reported(self, response):
        self.assertNotIn("query_sanitized", response)
        self.assertNotIn("sanitizer", response)


class Search(_Door):
    async def _get(self, q):
        return await search_routes.search(q=q, limit=5, kind="all", wing=None, room=None, rerank=None,
                                           all_classes=False, x_api_key=None)

    async def test_a_changed_query_is_searched_and_reranked_clean(self):
        await self._get(RAW)
        self.assertEqual(self.sent, [CLEAN])
        self.assertEqual(self.reranked, [CLEAN])

    async def test_a_changed_query_is_reported(self):
        self.assert_reported(await self._get(RAW))

    async def test_an_unchanged_query_is_searched_as_given_and_not_reported(self):
        response = await self._get("pjsip registration")
        self.assertEqual(self.sent, ["pjsip registration"])
        self.assertEqual(self.reranked, ["pjsip registration"])
        self.assert_not_reported(response)

    async def test_a_missing_sanitizer_refuses_and_never_searches(self):
        with patch.dict(sys.modules, NO_SANITIZER):
            with self.assertRaises(HTTPException) as ctx:
                await self._get(RAW)
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(self.sent, [])


class SearchKeyword(_Door):
    def setUp(self):
        super().setUp()
        self.bm25_queries = []

        def bm25(query, dsn, **_kw):
            self.bm25_queries.append(query)
            return {"results": [{"id": "k1", "document": "keyword hit"}]}

        for p in (patch.dict(os.environ, {"MEMPALACE_POSTGRES_DSN": "postgresql://fake/none"}),
                  patch("mempalace.searcher._bm25_only_via_postgres", side_effect=bm25),
                  patch.object(search_routes, "_judged_hidden_ids", return_value=set())):
            p.start()
            self.addCleanup(p.stop)

    async def _post(self, q):
        return await search_routes.search_keyword(SearchKeywordBody(query=q), x_api_key=None, dry_run_given=False)

    async def test_a_changed_query_is_searched_and_reranked_clean(self):
        await self._post(RAW)
        self.assertEqual(self.bm25_queries, [CLEAN])
        self.assertEqual(self.reranked, [CLEAN])

    async def test_the_wider_refetch_searches_the_clean_query_too(self):
        with patch.object(search_routes, "_judged_hidden_ids", return_value={"k1"}), \
                patch.object(search_routes, "_drop_judged", side_effect=lambda r, dsn, limit: r):
            await self._post(RAW)
        self.assertEqual(self.bm25_queries, [CLEAN, CLEAN])

    async def test_a_changed_query_is_reported(self):
        self.assert_reported(await self._post(RAW))

    async def test_an_unchanged_query_is_searched_as_given_and_not_reported(self):
        response = await self._post("pjsip registration")
        self.assertEqual(self.bm25_queries, ["pjsip registration"])
        self.assert_not_reported(response)

    async def test_a_missing_sanitizer_refuses_and_never_searches(self):
        with patch.dict(sys.modules, NO_SANITIZER):
            with self.assertRaises(HTTPException) as ctx:
                await self._post(RAW)
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(self.bm25_queries, [])


class SearchAgeFused(_Door):
    def setUp(self):
        super().setUp()
        self.extracted = []

        def extractor(text):
            self.extracted.append(text)
            return []  # no entity: no graph query is made

        for p in (patch.object(main, "_load_age_extractor", return_value=extractor),
                  patch("mempalace.knowledge_graph_age.KnowledgeGraphAGE", MagicMock())):
            p.start()
            self.addCleanup(p.stop)

    async def _post(self, q, dsn=True, trace=True):
        env = {"MEMPALACE_POSTGRES_DSN": "postgresql://fake/none"} if dsn else {}
        with patch.dict(os.environ, env, clear=False):
            if not dsn:
                os.environ.pop("MEMPALACE_POSTGRES_DSN", None)
            return await search_routes.search_age_fused(SearchAgeFusedBody(query=q, include_trace=trace),
                                                        x_api_key=None, dry_run_given=False)

    async def test_a_changed_query_is_searched_extracted_and_reranked_clean(self):
        await self._post(RAW)
        self.assertEqual(self.sent, [CLEAN])
        self.assertEqual(self.extracted, [CLEAN])
        self.assertEqual(self.reranked, [CLEAN])

    async def test_a_changed_query_is_reported(self):
        self.assert_reported(await self._post(RAW))

    async def test_the_vector_only_fallback_reranks_clean_and_reports(self):
        response = await self._post(RAW, dsn=False)
        self.assertEqual(self.sent, [CLEAN])
        self.assertEqual(self.reranked, [CLEAN])
        self.assert_reported(response)

    async def test_the_vector_only_fallback_without_a_trace_reranks_clean_and_reports(self):
        # The fallback has a second return when no trace is asked for (mutant agefused-plain-fallback-no-report).
        response = await self._post(RAW, dsn=False, trace=False)
        self.assertEqual(self.sent, [CLEAN])
        self.assertEqual(self.reranked, [CLEAN])
        self.assertNotIn("trace", response)
        self.assert_reported(response)

    # CodeRabbit 5112320174 on #505: the mempalace_search tool sanitizes the cleaned query again, and a second pass
    # can change it. The vector hits are for the tool's query, so extraction, rerank and the report use that one
    async def _post_second_pass(self, dsn=True, trace=True):
        async def tool(envelope, **_kw):
            self.sent.append(envelope["params"]["arguments"]["query"])
            return _tool_result(sanitizer={"clean_query": SECOND, "method": "second-pass"})

        with patch.object(main, "_call", side_effect=tool):
            return await self._post(RAW, dsn=dsn, trace=trace)

    def assert_second_pass(self, response):
        self.assertEqual(self.sent, [CLEAN])
        self.assertEqual(self.reranked, [SECOND])
        self.assertIs(response.get("query_sanitized"), True, response)
        self.assertEqual(response["sanitizer"]["clean_query"], SECOND)
        self.assertEqual(response["sanitizer"]["clean_length"], len(SECOND))
        self.assertEqual(response["sanitizer"]["original_length"], len(RAW))

    async def test_the_tools_second_pass_is_extracted_reranked_and_reported(self):
        response = await self._post_second_pass()
        self.assertEqual(self.extracted, [SECOND])
        self.assert_second_pass(response)

    async def test_the_tools_second_pass_is_reranked_and_reported_on_the_traced_fallback(self):
        self.assert_second_pass(await self._post_second_pass(dsn=False))

    async def test_the_tools_second_pass_is_reranked_and_reported_on_the_plain_fallback(self):
        self.assert_second_pass(await self._post_second_pass(dsn=False, trace=False))

    async def test_an_unchanged_query_is_used_as_given_and_not_reported(self):
        response = await self._post("pjsip registration")
        self.assertEqual(self.extracted, ["pjsip registration"])
        self.assertEqual(self.reranked, ["pjsip registration"])
        self.assert_not_reported(response)

    async def test_a_missing_sanitizer_refuses_and_never_searches(self):
        with patch.dict(sys.modules, NO_SANITIZER):
            with self.assertRaises(HTTPException) as ctx:
                await self._post(RAW)
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.extracted, [])


if __name__ == "__main__":
    unittest.main()
