"""/search/age-fused skips stop-word and hub entities (Flow fd306ee7).

pg-timeouts 2026-12-27 22:07 FAILed on 60 kg-cypher timeouts. In the 21:20-21:49 burst, 158 age-fused searches ran,
some on stop-word entities. The builtin extractor lowercases every capitalized word ("The", "What", "When"), and
each query entity runs one unbounded ``MATCH (d:Drawer)-[r:MENTIONS]->(e:Entity {name: ...})``: an entity that
names a large share of the palace walks every one of its MENTIONS edges. Now:

- a stop word never reaches the graph (no Cypher for it);
- every entity's lookup is bounded at the hub cap plus one row (``PALACE_AGE_FUSED_HUB_CAP``), and an entity that
  fills it is a hub: it adds no graph hits, since an entity on that many drawers ranks nothing;
- the trace names the skipped entities.

Run with::

    python -m unittest tests.test_age_fused_hub_entities -v
"""
import json
import os
import re
import sys
import unittest
from unittest.mock import MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main  # noqa: E402
import search_routes  # noqa: E402


class _E:
    def __init__(self, name):
        self.name = name


class _FakeKG:
    """Records each Cypher lookup; answers with ``rows_for[name]`` drawers, cut at the query's LIMIT as AGE would."""

    def __init__(self, rows_for):
        self.rows_for = rows_for
        self.queries = []

    def _run_cypher(self, query, params, fetch=True):
        self.queries.append((query, dict(params)))
        rows = [(f"{params['ename']}-{i}", {"count": 1}) for i in range(self.rows_for.get(params["ename"], 0))]
        m = re.search(r"\bLIMIT\s+(\d+)", query)
        return rows[: int(m.group(1))] if m else rows

    def _unwrap_agtype(self, x):
        return x

    def close(self):
        pass


class TestAgeFusedSkipsStopWordsAndHubs(unittest.IsolatedAsyncioTestCase):
    async def _search(self, entities, rows_for, cap=None):
        from search_models import SearchAgeFusedBody

        async def fake_call(req):  # the vector half finds nothing: every hit is the graph's
            return {"jsonrpc": "2.0", "id": 1, "result": {
                "content": [{"type": "text", "text": json.dumps({"results": []})}]}}

        kg = _FakeKG(rows_for)
        env = {"MEMPALACE_POSTGRES_DSN": "postgres://fake"}
        if cap is not None:
            env["PALACE_AGE_FUSED_HUB_CAP"] = str(cap)
        with patch.object(main, "_check_auth"), \
                patch.object(main, "_call", side_effect=fake_call), \
                patch.dict(os.environ, env), \
                patch.object(main, "_load_age_extractor", return_value=lambda q: [_E(n) for n in entities]), \
                patch("mempalace.knowledge_graph_age.KnowledgeGraphAGE", return_value=kg), \
                patch.object(main._mp, "_config", MagicMock(backend="postgres")), \
                patch("psycopg2.connect", side_effect=RuntimeError("no hydration in this test")), \
                patch.object(main._rerank, "rerank_response", side_effect=lambda q, r, enabled=None: r):
            resp = await main.search_age_fused(
                SearchAgeFusedBody(query="q", limit=50, graph_top_k=50, include_trace=True), x_api_key=None)
        return resp, kg

    def _looked_up(self, kg):
        return [p["ename"] for _, p in kg.queries]

    def _hit_ids(self, resp):
        return {h.get("id") or h.get("drawer_id") for h in resp["results"]}

    async def test_a_stop_word_entity_never_reaches_the_graph(self):
        resp, kg = await self._search(["the", "what", "pgvector"], {"the": 3, "what": 3, "pgvector": 2})
        self.assertEqual(self._looked_up(kg), ["pgvector"], "a stop word was looked up in the graph")
        self.assertEqual(self._hit_ids(resp), {"pgvector-0", "pgvector-1"})
        self.assertEqual(sorted(resp["trace"]["skipped_entities"]["stop_word"]), ["the", "what"])

    async def test_a_stop_word_in_any_case_or_padding_never_reaches_the_graph(self):
        """Oracle N4 on #492: the list is lowercase and the extractor lowercases today, but a caller's entity may not be:
        "The", "WHAT" and " what " are stop words too."""
        resp, kg = await self._search(["The", "WHAT", " what ", "pgvector"], {"pgvector": 2})
        self.assertEqual(self._looked_up(kg), ["pgvector"], "a stop word in another case was looked up")
        self.assertEqual(resp["trace"]["skipped_entities"]["stop_word"], ["The", "WHAT", " what "])

    async def test_names_that_are_also_function_words_are_looked_up(self):
        """Oracle N2 on #492: "May" and "Will" (people) and "US" (the country) read, once lowercased, as words the list
        must not hold: they are looked up like any entity."""
        _, kg = await self._search(["may", "will", "us"], {"may": 1, "will": 1, "us": 1})
        self.assertEqual(self._looked_up(kg), ["may", "will", "us"])

    async def test_the_orders_query_runs_no_cypher_for_what_and_still_runs_a_real_entity(self):
        """The lead's case from the burst: "what is the api" -> no lookup for 'what'; 'api' still runs."""
        resp, kg = await self._search(["what", "api"], {"what": 9, "api": 3})
        self.assertEqual(self._looked_up(kg), ["api"])
        self.assertEqual(self._hit_ids(resp), {"api-0", "api-1", "api-2"})

    async def test_every_lookup_is_bounded_at_the_cap_plus_one(self):
        _, kg = await self._search(["pgvector"], {"pgvector": 2}, cap=40)
        (query, _), = kg.queries
        self.assertRegex(query, r"\bLIMIT 41\b", "the entity lookup is unbounded")

    async def test_a_hub_entity_adds_no_graph_hits(self):
        resp, kg = await self._search(["hub", "pgvector"], {"hub": 500, "pgvector": 2}, cap=40)
        self.assertEqual(self._looked_up(kg), ["hub", "pgvector"])
        self.assertEqual(self._hit_ids(resp), {"pgvector-0", "pgvector-1"}, "a hub entity's drawers were fused")
        self.assertEqual(resp["trace"]["skipped_entities"]["hub"], ["hub"])

    async def test_control_an_entity_exactly_at_the_cap_is_kept(self):
        resp, _ = await self._search(["edge"], {"edge": 40}, cap=40)
        self.assertEqual(len(self._hit_ids(resp)), 40)
        self.assertEqual(resp["trace"]["skipped_entities"], {"stop_word": [], "hub": []})

    async def test_control_cap_zero_turns_the_hub_check_off(self):
        """``PALACE_AGE_FUSED_HUB_CAP=0``: no LIMIT and no hub skip (the old lookup); stop words still skip."""
        resp, kg = await self._search(["the", "hub"], {"the": 3, "hub": 500}, cap=0)
        self.assertEqual(self._looked_up(kg), ["hub"])
        self.assertNotRegex(kg.queries[0][0], r"\bLIMIT\b")
        self.assertEqual(len(self._hit_ids(resp)), 50)  # limit=50 of the hub's 500


class TestHubCapSetting(unittest.TestCase):
    def test_the_cap_reads_a_whole_number_and_falls_back_to_the_default(self):
        for raw, want in (("", search_routes.AGE_FUSED_HUB_CAP_DEFAULT), ("abc", search_routes.AGE_FUSED_HUB_CAP_DEFAULT),
                          ("-3", search_routes.AGE_FUSED_HUB_CAP_DEFAULT), ("0", 0), ("250", 250)):
            with self.subTest(raw=raw), patch.dict(os.environ, {"PALACE_AGE_FUSED_HUB_CAP": raw}):
                self.assertEqual(search_routes._age_fused_hub_cap(), want)


if __name__ == "__main__":
    unittest.main()
