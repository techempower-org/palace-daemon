"""clients/hook.py resolves the daemon URL from hook_settings.json, else PALACE_DAEMON_URL, else localhost.

Flow 8db8cf5c (2026-12-14): hook_settings.json is per host and was never written on serialhub, gpu0 and gpu1, so
every save there went to http://localhost:8085, was refused, and waited in the replay journal from 11-17 on, while
Claude Code's settings.json set PALACE_DAEMON_URL on every host. These tests lock in the env fallback.

Run with::

    python -m unittest tests.test_hook_daemon_url -v
"""
import io
import os
import re
import sys
import unittest
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_CLIENTS = os.path.join(os.path.dirname(_HERE), "clients")
if _CLIENTS not in sys.path:
    sys.path.insert(0, _CLIENTS)

import hook  # noqa: E402


class TestDaemonUrl(unittest.TestCase):
    def _url(self, settings, env=None):
        environ = {k: v for k, v in os.environ.items() if k != "PALACE_DAEMON_URL"}
        if env is not None:
            environ["PALACE_DAEMON_URL"] = env
        with patch.dict(os.environ, environ, clear=True):
            return hook._daemon_url(settings)

    def test_settings_file_wins_over_env(self):
        self.assertEqual(self._url({"daemon_url": "http://file:8085"}, "http://env:8085"), "http://file:8085")

    def test_env_used_when_file_has_no_url(self):
        self.assertEqual(self._url({}, "http://env:8085"), "http://env:8085")

    def test_env_used_when_file_url_blank_or_not_a_string(self):
        for bad in ("", "   ", "/", " // ", None, 8085, ["http://x"]):
            with self.subTest(bad=bad):
                self.assertEqual(self._url({"daemon_url": bad}, "http://env:8085"), "http://env:8085")

    def test_env_used_when_settings_not_a_dict(self):
        self.assertEqual(self._url([], "http://env:8085"), "http://env:8085")

    def test_localhost_when_neither(self):
        self.assertEqual(self._url({}), "http://localhost:8085")
        self.assertEqual(self._url({}, "   "), "http://localhost:8085")

    def test_trailing_slash_and_space_stripped(self):
        self.assertEqual(self._url({}, " http://env:8085/ "), "http://env:8085")
        self.assertEqual(self._url({"daemon_url": "http://file:8085/"}), "http://file:8085")


class TestHandlersUseResolver(unittest.TestCase):
    """A real handler mines at the env URL when hook_settings.json names none."""

    def _drive_precompact(self, settings, env):
        calls = []

        def spy_post_mine(daemon_url, mine_dir, timeout=60, mode="convos", wing="", label="mine"):
            calls.append(daemon_url)
            return False, {"error": "stub"}

        environ = {k: v for k, v in os.environ.items() if k != "PALACE_DAEMON_URL"}
        environ["PALACE_DAEMON_URL"] = env
        data = {"session_id": "daemon-url-test", "transcript_path": "/nonexistent/daemon-url-test.jsonl"}
        with patch.dict(os.environ, environ, clear=True), \
             patch.object(hook, "_load_hook_settings", return_value=settings), \
             patch.object(hook, "_post_mine", spy_post_mine), \
             patch.object(hook, "_get_palace_stats", return_value={}), \
             patch.object(hook, "_get_mine_dir", return_value="/nonexistent/mine-dir"), \
             patch.object(hook, "_ingest_with_wake_and_journal", return_value=True), \
             patch.object(hook, "_detach_for_async_work", return_value=True), \
             patch.object(hook, "_desktop_notify"), \
             patch("sys.stdout", new=io.StringIO()):
            hook.hook_precompact(data, "claude-code")
        return calls

    def test_precompact_mines_at_env_url_without_settings_file(self):
        self.assertEqual(self._drive_precompact({}, "http://env-host:8085"), ["http://env-host:8085"])

    def test_precompact_settings_file_still_wins(self):
        self.assertEqual(self._drive_precompact({"daemon_url": "http://file-host:8085"}, "http://env-host:8085"),
                         ["http://file-host:8085"])

    def test_no_handler_reads_daemon_url_directly(self):
        """Every handler goes through _daemon_url: no other read of the key, no other localhost default."""
        with open(hook.__file__, encoding="utf-8") as f:
            src = f.read()
        self.assertEqual(re.findall(r"""settings\.get\(\s*["']daemon_url["']""", src),
                         ['settings.get("daemon_url"'], "only _daemon_url may read daemon_url")
        self.assertEqual(src.count("http://localhost:8085"), 2, "the docstring and DEFAULT_DAEMON_URL only")
        self.assertEqual(src.count("daemon_url = _daemon_url(settings)"), 5)


if __name__ == "__main__":
    unittest.main()
