"""graph_stats: a single-flight TTL cache in front of the slow path (Flow fd306ee7).

pg-timeouts 2026-12-27 22:07 FAILed (60 kg-cypher timeouts, 2 diary inserts). In the 21:20-21:49 burst from
127.0.0.1, per-turn hook calls asked ``mempalace_graph_stats`` 124 times. Unlike ``kg_stats`` (#290, cached in
fast_intercept) it had no fast path and no cache: every call took a tool slot and ran the tool's full read. Now an
argument-free ``mempalace_graph_stats`` through ``_call`` (``/mcp``'s fall-through, ``/stats`` and ``/graph``) is
answered from one computation per ``PALACE_GRAPH_STATS_TTL`` seconds (default 120, 0 turns it off); callers that
arrive while it runs share it; an error is never cached.

Run with::

    python -m unittest tests.test_graph_stats_cache -v
"""
import asyncio
import json
import os
import sys
import threading
import unittest
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main  # noqa: E402


def _req(rid=1, arguments=None, tool="mempalace_graph_stats"):
    return {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
            "params": {"name": tool, "arguments": {} if arguments is None else arguments}}


class _Harness(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # getattr: on a daemon without the cache the behaviour tests below fail on their counts, not in setUp
        _clear = getattr(main, "_graph_stats_cache_clear", lambda: None)
        _clear()
        self.addCleanup(_clear)
        self.calls = []
        self.answer_error = False
        self.tool_error = None  # "payload", "isError" or "success": the tool reports its failure as a result
        self.success_key = False  # a good answer that also says "success": true
        self.gate = None  # a threading.Event the handler waits on, when set

        def _handle(request_dict):
            self.calls.append(request_dict["params"]["name"])
            if self.gate is not None:
                self.gate.wait(10)
            if self.answer_error:
                return {"jsonrpc": "2.0", "id": request_dict.get("id"),
                        "error": {"code": -32000, "message": "fake failure built for the test"}}
            if self.tool_error == "payload":
                return {"jsonrpc": "2.0", "id": request_dict.get("id"), "result": {"content": [
                    {"type": "text", "text": json.dumps({"error": "No palace found", "hint": "mempalace init"})}]}}
            if self.tool_error == "success":
                return {"jsonrpc": "2.0", "id": request_dict.get("id"), "result": {"content": [
                    {"type": "text", "text": json.dumps({"success": False, "total_rooms": 0})}]}}  # only success marks it
            if self.tool_error == "isError":
                return {"jsonrpc": "2.0", "id": request_dict.get("id"), "result": {"isError": True, "content": [
                    {"type": "text", "text": json.dumps({"total_rooms": 0})}]}}  # only isError marks it
            n = len(self.calls)
            good = {"success": True, "total_rooms": n} if self.success_key else {"total_rooms": n}
            return {"jsonrpc": "2.0", "id": request_dict.get("id"),
                    "result": {"content": [{"type": "text", "text": json.dumps(good)}]}}

        for p in (patch.object(main._mp, "handle_request", side_effect=_handle),
                  patch.dict(os.environ, {"PALACE_GRAPH_STATS_TTL": "120"})):
            p.start()
            self.addCleanup(p.stop)

    def _rooms(self, envelope):
        return json.loads(envelope["result"]["content"][0]["text"])["total_rooms"]


class TestGraphStatsCache(_Harness):
    async def test_a_repeat_within_the_ttl_runs_the_tool_once(self):
        first = await main._call(_req(rid=1))
        second = await main._call(_req(rid=2))
        self.assertEqual(self.calls, ["mempalace_graph_stats"], "the second call ran the tool again")
        self.assertEqual(self._rooms(second), self._rooms(first))
        self.assertEqual(second["id"], 2, "a cached answer carries the caller's own request id")

    async def test_concurrent_callers_share_one_computation(self):
        self.gate = threading.Event()
        tasks = [asyncio.ensure_future(main._call(_req(rid=i))) for i in range(6)]
        for _ in range(200):  # until the leader's worker is in the tool
            if self.calls:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        self.gate.set()
        answers = await asyncio.wait_for(asyncio.gather(*tasks), 10)
        self.assertEqual(self.calls, ["mempalace_graph_stats"], f"{len(self.calls)} computations for 6 callers")
        self.assertEqual([a["id"] for a in answers], list(range(6)))
        self.assertEqual({self._rooms(a) for a in answers}, {1})

    async def test_a_cancelled_waiter_does_not_cancel_the_shared_computation(self):
        """CodeRabbit nit on 0a856b18: the leader goes away (a client timeout) while another caller waits. The other
        caller still gets the answer under its own request id, the tool ran once, and the next call is a cache hit.
        Without the ``asyncio.shield`` the leader's cancel cancels the computation the other caller awaits."""
        self.gate = threading.Event()
        leader = asyncio.ensure_future(main._call(_req(rid=10)))
        for _ in range(200):  # until the leader's worker is in the tool
            if self.calls:
                break
            await asyncio.sleep(0.01)
        waiter = asyncio.ensure_future(main._call(_req(rid=11)))
        await asyncio.sleep(0.05)
        leader.cancel()
        await asyncio.sleep(0.05)
        self.gate.set()
        answer = await asyncio.wait_for(waiter, 10)
        self.assertTrue(leader.cancelled())
        self.assertEqual(answer["id"], 11)
        self.assertEqual(self._rooms(answer), 1)
        again = await main._call(_req(rid=12))
        self.assertEqual(self.calls, ["mempalace_graph_stats"], f"{len(self.calls)} computations, wanted 1")
        self.assertEqual(again["id"], 12)

    async def test_arguments_that_are_not_omitted_null_or_an_empty_dict_never_hit_the_cache(self):
        """CodeRabbit 5080738696 on 0a856b18: ``arguments`` of ``[]``, ``false``, ``0`` or ``""`` are falsy but are not
        the argument-free call. MemPalace's validator answers them -32602; served from a warm cache they got the cached
        success instead, so validation depended on the cache. They now reach the tool (and its validator) every time."""
        await main._call(_req(rid=1))  # warm the cache with the argument-free call
        for bad in ([], False, 0, "", "x", [1], 0.0):
            with self.subTest(arguments=bad):
                self.calls.clear()
                await main._call(_req(rid=2, arguments=bad))
                self.assertEqual(len(self.calls), 1, f"arguments={bad!r} was answered from the cache")

    async def test_control_omitted_null_and_empty_dict_arguments_hit_the_cache(self):
        await main._call(_req(rid=1))
        omitted = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mempalace_graph_stats"}}
        null = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "mempalace_graph_stats", "arguments": None}}
        for req in (omitted, null, _req(rid=4, arguments={})):
            with self.subTest(req=req["id"]):
                answer = await main._call(req)
                self.assertEqual(answer["id"], req["id"])
        self.assertEqual(self.calls, ["mempalace_graph_stats"])

    async def test_an_error_is_not_cached(self):
        self.answer_error = True
        bad = await main._call(_req(rid=1))
        self.assertIn("error", bad)
        self.answer_error = False
        good = await main._call(_req(rid=2))
        self.assertEqual(len(self.calls), 2, "the failure was served from the cache")
        self.assertIn("result", good)

    async def test_a_tool_level_error_is_not_cached(self):
        """Oracle N1 on #491 (8148932080): a tool reports its own failure as a result, not as a JSON-RPC error, with an
        ``error`` key in its payload (``{"error": "No palace found", ...}``), ``isError`` true, or ``"success": false``
        in its payload (CodeRabbit 5072883655). No form is served to the next caller: after the palace comes back, the
        next call reads it again."""
        for form in ("payload", "isError", "success"):
            with self.subTest(form=form):
                main._graph_stats_cache_clear()
                self.calls.clear()
                self.tool_error = form
                await main._call(_req(rid=1))
                self.tool_error = None
                good = await main._call(_req(rid=2))
                self.assertEqual(len(self.calls), 2, f"the tool-level failure ({form}) was served from the cache")
                self.assertEqual(self._rooms(good), 2)

    async def test_control_an_answer_saying_success_true_is_cached(self):
        """The success check reads the value: ``"success": true`` is a success and is cached like any other."""
        self.success_key = True
        await main._call(_req(rid=1))
        again = await main._call(_req(rid=2))
        self.assertEqual(self.calls, ["mempalace_graph_stats"])
        self.assertEqual(self._rooms(again), 1)

    async def test_a_caller_editing_its_answer_leaves_the_next_callers_alone(self):
        """Each caller gets a deep copy: an edit inside one answer's content is not in the cached envelope."""
        first = await main._call(_req(rid=1))
        first["result"]["content"][0]["text"] = "edited by caller 1"
        second = await main._call(_req(rid=2))
        self.assertEqual(self.calls, ["mempalace_graph_stats"])
        self.assertNotEqual(second["result"]["content"][0]["text"], "edited by caller 1")

    async def test_an_expired_entry_is_recomputed(self):
        await main._call(_req(rid=1))
        main._graph_stats_cache["at"] -= 121  # past the 120 s TTL
        again = await main._call(_req(rid=2))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self._rooms(again), 2)

    async def test_control_ttl_zero_turns_the_cache_off(self):
        with patch.dict(os.environ, {"PALACE_GRAPH_STATS_TTL": "0"}):
            await main._call(_req(rid=1))
            await main._call(_req(rid=2))
        self.assertEqual(len(self.calls), 2)

    async def test_control_ttl_zero_also_turns_off_the_single_flight(self):
        """With the cache off, callers that arrive together each run the tool, as before the cache."""
        with patch.dict(os.environ, {"PALACE_GRAPH_STATS_TTL": "0"}):
            self.gate = threading.Event()
            tasks = [asyncio.ensure_future(main._call(_req(rid=i))) for i in range(3)]
            for _ in range(200):  # until every caller that will run the tool is in it
                if len(self.calls) >= 3:
                    break
                await asyncio.sleep(0.01)
            self.gate.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
        self.assertEqual(len(self.calls), 3, "callers at TTL 0 shared one computation")

    async def test_control_a_call_with_arguments_is_not_cached(self):
        await main._call(_req(rid=1, arguments={"wing": "w"}))
        await main._call(_req(rid=2, arguments={"wing": "w"}))
        self.assertEqual(len(self.calls), 2)

    async def test_control_another_read_tool_is_not_cached(self):
        await main._call(_req(rid=1, tool="mempalace_list_tunnels"))
        await main._call(_req(rid=2, tool="mempalace_list_tunnels"))
        self.assertEqual(len(self.calls), 2)


class TestResultCacheable(unittest.TestCase):
    """Oracle delta read on #491 (8164806854): only a plain success is cached. A ``success`` value that is not exactly
    ``true`` (0, null, "false", "true" as text), and an answer with more than one content item (a second item may carry
    the failure), are not cached. A failure nested inside the payload cannot be told from data and is not looked for."""

    @staticmethod
    def _env(*payloads):
        return {"jsonrpc": "2.0", "id": 1,
                "result": {"content": [{"type": "text", "text": json.dumps(p)} for p in payloads]}}

    def test_a_success_value_other_than_true_is_not_cached(self):
        for value in (False, 0, None, "false", "true", 1, [], {}):
            with self.subTest(value=value):
                self.assertFalse(main._graph_stats_result_cacheable(self._env({"success": value, "total_rooms": 3})))

    def test_a_second_content_item_is_not_cached(self):
        self.assertFalse(main._graph_stats_result_cacheable(
            self._env({"total_rooms": 3}, {"error": "the second half failed"})))

    def test_control_a_plain_answer_and_success_true_are_cached(self):
        self.assertTrue(main._graph_stats_result_cacheable(self._env({"total_rooms": 3})))
        self.assertTrue(main._graph_stats_result_cacheable(self._env({"success": True, "total_rooms": 3})))


class TestGraphStatsCacheThroughMcp(_Harness):
    async def test_the_hook_shape_over_http_is_cached(self):
        """The burst's own door: ``POST /mcp`` tools/call, as the per-turn hooks send it."""
        from fastapi.testclient import TestClient

        with patch.object(main, "_check_auth"):
            client = TestClient(main.app)
            r1 = await asyncio.to_thread(client.post, "/mcp", json=_req(rid=11))
            r2 = await asyncio.to_thread(client.post, "/mcp", json=_req(rid=12))
        self.assertEqual((r1.status_code, r2.status_code), (200, 200))
        self.assertEqual(self.calls, ["mempalace_graph_stats"])
        self.assertEqual(r2.json()["id"], 12)


class TestTtlSetting(unittest.TestCase):
    def test_the_ttl_reads_a_number_and_falls_back_to_the_default(self):
        for raw, want in (("", 120.0), ("x", 120.0), ("-1", 0.0), ("0", 0.0), ("30", 30.0)):
            with self.subTest(raw=raw), patch.dict(os.environ, {"PALACE_GRAPH_STATS_TTL": raw}):
                self.assertEqual(main._graph_stats_ttl(), want)


if __name__ == "__main__":
    unittest.main()
