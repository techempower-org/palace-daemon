"""session_id travels as a field on both diary write routes (palace-daemon#259).

* ``clients/hook.py`` — the Stop auto-save and post-compact
  ``mempalace_diary_write`` payloads carry ``session_id`` (sanitized, no
  ``"unknown"`` fallback; the key is omitted when nothing usable survives),
  and the entry text keeps its ``AUTO-SAVE:``/``COMPACTION:`` prefix.
* ``main._do_silent_save_write`` — forwards ``session_id`` to
  ``tool_diary_write`` so ``/silent-save`` behaves like ``/mcp``.

Run with::

    python -m pytest tests/test_diary_session_id.py -q
"""
import asyncio
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
_CLIENTS = os.path.join(_ROOT, "clients")
for _p in (_ROOT, _CLIENTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import hook  # noqa: E402


def _diary_ok():
    return True, {"result": {"content": [{"text": json.dumps({"success": True})}]}}


class TestDiarySessionFields(unittest.TestCase):
    def test_clean_id_passes_through(self):
        self.assertEqual(hook._diary_session_fields({"session_id": "abc-123_X"}),
                         {"session_id": "abc-123_X"})

    def test_strips_disallowed_chars(self):
        self.assertEqual(hook._diary_session_fields({"session_id": "a/b.c d"}),
                         {"session_id": "abcd"})

    def test_missing_id_omits_key(self):
        self.assertEqual(hook._diary_session_fields({}), {})

    def test_nothing_usable_omits_key_not_unknown(self):
        # The filename fallback "unknown" must never become the field value.
        self.assertEqual(hook._diary_session_fields({"session_id": "../.."}), {})
        self.assertEqual(hook._diary_session_fields({"session_id": ""}), {})


class TestPostCompactSendsSessionId(unittest.TestCase):
    def _run(self, data):
        post_calls = []

        def fake_post(daemon_url, tool, params):
            post_calls.append((tool, params))
            return _diary_ok()

        with patch.object(hook, "_log"), \
             patch.object(hook, "_output"), \
             patch.object(hook, "_detach_for_async_work", return_value=True), \
             patch.object(hook, "_project_wing", return_value="memorypalace"), \
             patch.object(hook, "_post_mcp", side_effect=fake_post), \
             patch.object(hook, "_desktop_notify"):
            hook.hook_postcompact(data, "claude-code")
        return post_calls

    def test_field_and_entry_text(self):
        calls = self._run({"session_id": "sess-pc1", "transcript_path": "/x.jsonl",
                           "trigger": "manual", "compact_summary": "summary"})
        tool, params = calls[0]
        self.assertEqual(tool, "mempalace_diary_write")
        self.assertEqual(params["session_id"], "sess-pc1")
        self.assertTrue(params["entry"].startswith("COMPACTION:sess-pc1|manual|"))

    def test_missing_session_id_omits_field(self):
        calls = self._run({"transcript_path": "/x.jsonl", "trigger": "auto",
                           "compact_summary": "summary"})
        _, params = calls[0]
        self.assertNotIn("session_id", params)
        # The entry text keeps its filename-fallback form.
        self.assertTrue(params["entry"].startswith("COMPACTION:unknown|auto|"))


class TestStopAutoSaveSendsSessionId(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="hook-sid-")
        self._orig_state = hook.STATE_DIR
        hook.STATE_DIR = Path(self._tmp)
        fd, self._transcript = tempfile.mkstemp(prefix="sid-tr-", suffix=".jsonl")
        os.close(fd)
        with open(self._transcript, "w") as f:
            for i in range(hook.SAVE_INTERVAL + 2):
                f.write(json.dumps({"message": {"role": "user", "content": f"t{i}"}}) + "\n")
                f.write(json.dumps({"message": {"role": "assistant", "content": f"r{i}"}}) + "\n")

    def tearDown(self):
        hook.STATE_DIR = self._orig_state
        shutil.rmtree(self._tmp, ignore_errors=True)
        os.unlink(self._transcript)

    def _run(self, session_id):
        post_calls = []

        def fake_post(daemon_url, tool, params):
            post_calls.append((tool, params))
            return _diary_ok()

        with patch.object(hook, "_log"), \
             patch.object(hook, "_load_hook_settings", return_value={"silent_save": True}), \
             patch.object(hook, "_get_mine_dir", return_value=None), \
             patch.object(hook, "_project_wing", return_value="palace_daemon"), \
             patch.object(hook, "_get_palace_stats", return_value={}), \
             patch.object(hook, "_detach_for_async_work", return_value=True), \
             patch.object(hook, "_post_mcp", side_effect=fake_post), \
             patch.object(hook, "_ingest_with_wake_and_journal", return_value=False), \
             patch.object(hook, "_desktop_notify"), \
             patch("sys.stdout", new=io.StringIO()):
            hook.hook_stop({"session_id": session_id, "stop_hook_active": False,
                            "transcript_path": self._transcript}, "claude-code")
        return [p for t, p in post_calls if t == "mempalace_diary_write"]

    def test_field_and_entry_text(self):
        diary = self._run("sess-stop1")
        self.assertEqual(len(diary), 1)
        self.assertEqual(diary[0]["session_id"], "sess-stop1")
        self.assertTrue(diary[0]["entry"].startswith("AUTO-SAVE:sess-stop1|"))

    def test_unusable_session_id_omits_field(self):
        diary = self._run("///")
        self.assertEqual(len(diary), 1)
        self.assertNotIn("session_id", diary[0])


class TestSilentSaveForwardsSessionId(unittest.TestCase):
    def _call(self, payload):
        import main
        captured = {}

        def fake_tool_diary_write(**kwargs):
            captured.update(kwargs)
            return {"success": True}

        fake_mod = types.SimpleNamespace(tool_diary_write=fake_tool_diary_write)
        with patch.dict(sys.modules, {"mempalace.mcp_server": fake_mod}):
            result = asyncio.run(main._do_silent_save_write(payload))
        self.assertTrue(result.get("success"))
        return captured

    def test_session_id_forwarded(self):
        kw = self._call({"entry": "e", "wing": "palace_daemon", "session_id": "s-1"})
        self.assertEqual(kw["session_id"], "s-1")
        self.assertEqual(kw["entry"], "e")

    def test_absent_session_id_not_passed(self):
        kw = self._call({"entry": "e", "wing": "palace_daemon", "session_id": None})
        self.assertNotIn("session_id", kw)


if __name__ == "__main__":
    unittest.main()
