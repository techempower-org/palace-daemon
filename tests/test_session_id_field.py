"""The session id travels as a field on every diary save (#259), not only inside the entry text.

#240's session index needs something to index: the Stop hook's checkpoint, the post-compact summary and /silent-save
each carry ``session_id`` to ``tool_diary_write``, which stores it in the drawer's metadata. The entry text keeps
its ``AUTO-SAVE:<id>|…`` / ``COMPACTION:<id>|…`` prefix as before.
"""

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "clients"))
import hook  # noqa: E402

import main  # noqa: E402


def _diary_ok():
    return True, {"result": {"content": [{"text": json.dumps({"success": True})}]}}


class TestTheHookSendsTheSessionId(unittest.TestCase):
    def setUp(self):
        self.posts = []

        def fake_post(daemon_url, tool, params, **kw):  # a diary write passes timeout= (Flow 60c93fdc)
            self.posts.append((tool, params))
            return _diary_ok()

        self.fake_post = fake_post
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _diary_params(self):
        diary = [p for t, p in self.posts if t == "mempalace_diary_write"]
        self.assertEqual(len(diary), 1, self.posts)
        return diary[0]

    def test_the_stop_checkpoint_carries_session_id(self):
        with patch.object(hook, "STATE_DIR", Path(self.tmp.name)), \
             patch.object(hook, "_count_human_messages", return_value=40), \
             patch.object(hook, "_read_last_save_ts", return_value=0), \
             patch.object(hook, "_write_last_save_ts"), \
             patch.object(hook, "_load_hook_settings", return_value={"silent_save": True}), \
             patch.object(hook, "_get_mine_dir", return_value=None), \
             patch.object(hook, "_get_palace_stats", return_value={}), \
             patch.object(hook, "_project_wing", return_value="memorypalace"), \
             patch.object(hook, "_output"), \
             patch.object(hook, "_log"), \
             patch.object(hook, "_detach_for_async_work", return_value=True), \
             patch.object(hook, "_post_mcp", side_effect=self.fake_post), \
             patch.object(hook, "_ingest_with_wake_and_journal", return_value=MagicMock()), \
             patch.object(hook, "_maybe_drain_journal"), \
             patch.object(hook, "_desktop_notify"):
            hook.hook_stop({"session_id": "sess-259", "transcript_path": "/nonexistent.jsonl"}, "claude-code")
        params = self._diary_params()
        self.assertEqual(params["session_id"], "sess-259")
        self.assertTrue(params["entry"].startswith("AUTO-SAVE:sess-259|"))

    def test_the_post_compact_summary_carries_session_id(self):
        with patch.object(hook, "_log"), \
             patch.object(hook, "_output"), \
             patch.object(hook, "_detach_for_async_work", return_value=True), \
             patch.object(hook, "_project_wing", return_value="memorypalace"), \
             patch.object(hook, "_post_mcp", side_effect=self.fake_post), \
             patch.object(hook, "_desktop_notify"):
            hook.hook_postcompact({
                "session_id": "sess-259c",
                "transcript_path": "/nonexistent.jsonl",
                "trigger": "manual",
                "compact_summary": "a summary",
            }, "claude-code")
        params = self._diary_params()
        self.assertEqual(params["session_id"], "sess-259c")
        self.assertTrue(params["entry"].startswith("COMPACTION:sess-259c|"))


    def test_a_missing_id_omits_the_field_on_both_paths(self):
        # the hook's "unknown" is a filename fallback, not an id: storing it would pool every id-less session under
        # one name (the fork's own TestUnknownPlaceholderRejected covers mempalace's side; this test does not).
        # The entry text keeps the fallback, as before
        with patch.object(hook, "STATE_DIR", Path(self.tmp.name)), \
             patch.object(hook, "_count_human_messages", return_value=40), \
             patch.object(hook, "_read_last_save_ts", return_value=0), \
             patch.object(hook, "_write_last_save_ts"), \
             patch.object(hook, "_load_hook_settings", return_value={"silent_save": True}), \
             patch.object(hook, "_get_mine_dir", return_value=None), \
             patch.object(hook, "_get_palace_stats", return_value={}), \
             patch.object(hook, "_project_wing", return_value="memorypalace"), \
             patch.object(hook, "_output"), \
             patch.object(hook, "_log"), \
             patch.object(hook, "_detach_for_async_work", return_value=True), \
             patch.object(hook, "_post_mcp", side_effect=self.fake_post), \
             patch.object(hook, "_ingest_with_wake_and_journal", return_value=MagicMock()), \
             patch.object(hook, "_maybe_drain_journal"), \
             patch.object(hook, "_desktop_notify"):
            hook.hook_stop({"transcript_path": "/nonexistent.jsonl"}, "claude-code")
            hook.hook_postcompact({"transcript_path": "/nonexistent.jsonl", "trigger": "manual",
                                   "compact_summary": "s"}, "claude-code")
        diary = [p for t, p in self.posts if t == "mempalace_diary_write"]
        self.assertEqual(len(diary), 2, self.posts)
        for params in diary:
            self.assertNotIn("session_id", params)
        self.assertTrue(diary[0]["entry"].startswith("AUTO-SAVE:unknown|"))
        self.assertTrue(diary[1]["entry"].startswith("COMPACTION:unknown|"))


class TestSilentSavePassesTheSessionId(unittest.TestCase):
    def _write(self, payload):
        got = {}

        def fake_tool_diary_write(**kwargs):
            got.update(kwargs)
            return {"success": True}

        import mempalace.mcp_server as mcp_server

        with patch.object(mcp_server, "tool_diary_write", fake_tool_diary_write):
            result = asyncio.run(main._do_silent_save_write(payload))
        return got, result

    def test_session_id_reaches_tool_diary_write(self):
        got, result = self._write({"entry": "AUTO-SAVE:s|1.msgs", "wing": "w", "topic": "checkpoint",
                                   "agent_name": "session-hook", "session_id": "sess-259s"})
        self.assertTrue(result["success"])
        self.assertEqual(got["session_id"], "sess-259s")

    def test_the_unknown_fallback_is_an_empty_one(self):
        got, _ = self._write({"entry": "e", "wing": "w", "topic": "checkpoint", "agent_name": "session-hook",
                              "session_id": "unknown"})
        self.assertEqual(got["session_id"], "")

    def test_no_session_id_is_an_empty_one(self):
        # tool_diary_write's own default: an empty session id is not stored
        got, _ = self._write({"entry": "e", "wing": "w", "topic": "checkpoint", "agent_name": "session-hook",
                              "session_id": None})
        self.assertEqual(got["session_id"], "")


class TestTheInstalledMempalaceTakesIt(unittest.TestCase):
    """The contract the two paths rely on, checked against the mempalace that is installed (no stand-in): the fork
    declares session_id in tool_diary_write and in mempalace_diary_write's schema. Upstream mempalace does not, and
    the daemon needs the fork anyway (its fork-only modules); on upstream these fail here rather than every save
    failing in production."""

    def test_tool_diary_write_takes_session_id(self):
        import inspect

        from mempalace.mcp_server import tool_diary_write

        self.assertIn("session_id", inspect.signature(tool_diary_write).parameters)

    def test_the_diary_write_schema_declares_session_id(self):
        from mempalace.mcp_server import TOOLS

        self.assertIn("session_id", TOOLS["mempalace_diary_write"]["input_schema"].get("properties", {}))


if __name__ == "__main__":
    unittest.main()
