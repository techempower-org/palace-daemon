"""Hook diary writes: a 75 s wait, an idempotency key, and a spool that replays a real failure (Flow 60c93fdc).

2026-12-27 21:43/21:48: two Stop-hook diary saves were logged FAILED by the hook while the daemon was in a
statement-timeout burst. The hook waited 30 s on /mcp, but the daemon itself gives a tool call 60 s
(PALACE_MCP_TOOL_TIMEOUT_SECONDS), so a slow write that still landed read as a failure, and a write that really failed
was only logged. Now:

1. ``mempalace_diary_write`` waits ``DIARY_WRITE_TIMEOUT_S`` (75 s, past the daemon's 60 s). The save runs in a
   detached child, so nobody waits on it.
2. Every write carries an ``idempotency_key`` the hook chooses (session, trigger, its own timestamp). The tool files a
   key once; a second write under it is a success that files nothing. An older mempalace that rejects the unknown
   parameter gets the write again without it.
3. A save that really fails (transport error or timeout, 5xx, success=false) is spooled under STATE_DIR with its key and
   replayed by the save child's drain. A replay of a write that landed meanwhile files nothing, by the key.

The daemon here is a stub in place of ``urlopen``: no network, no production writes.

Run with::

    python -m unittest tests.test_hook_diary_spool -v
"""

import ast
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_CLIENTS = os.path.join(os.path.dirname(_HERE), "clients")
if _CLIENTS not in sys.path:
    sys.path.insert(0, _CLIENTS)

import hook  # noqa: E402

URL = "http://palace.invalid:8085"


class _Resp:
    status = 200

    def __init__(self, obj):
        self._body = json.dumps(obj).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeDaemon:
    """Stands in for ``urllib.request.urlopen`` against /mcp ``mempalace_diary_write``.

    ``answer_at`` is when the daemon answers, in seconds: the write lands first, and a client timeout shorter than
    that sees a timeout after the row exists (the 21:43 shape). ``mode``: ok, refused, 5xx, false. ``knows_key``: False
    is a mempalace without the parameter (it answers -32602, as protocol.py does for an unknown argument).
    """

    def __init__(self):
        self.requests = []
        self.timeouts = []
        self.rows = {}  # idempotency key (or entry id) -> entry id
        self.answer_at = 0.1
        self.mode = "ok"
        self.knows_key = True

    def writes(self):
        return [r["params"]["arguments"] for r in self.requests]

    def __call__(self, req, timeout=None):
        body = json.loads(req.data)
        self.requests.append(body)
        self.timeouts.append(timeout)
        if self.mode == "refused":
            raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        if self.mode == "5xx":
            raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, None)
        args = body["params"]["arguments"]
        if "idempotency_key" in args and not self.knows_key:
            return _Resp({"jsonrpc": "2.0", "id": body.get("id"), "error": {
                "code": -32602, "message": "Unknown parameter 'idempotency_key' for tool mempalace_diary_write"}})
        if self.mode == "false":
            inner = {"success": False, "error": "fake tool failure built for the test"}
        else:
            key = args.get("idempotency_key")
            if key and key in self.rows:
                inner = {"success": True, "entry_id": self.rows[key], "duplicate": True}
            else:
                eid = f"diary_w_{len(self.rows)}"
                self.rows[key or eid] = eid
                inner = {"success": True, "entry_id": eid}
        if timeout is not None and self.answer_at > timeout:
            raise TimeoutError("timed out")  # the row landed; the client gave up first
        return _Resp({"jsonrpc": "2.0", "id": body.get("id"),
                      "result": {"content": [{"type": "text", "text": json.dumps(inner)}]}})


def _mkdtemp_preferred(prefix):
    for var in ("TMPDIR", "XDG_RUNTIME_DIR"):
        base = os.environ.get(var)
        if base:
            try:
                return tempfile.mkdtemp(prefix=prefix, dir=base)
            except OSError:
                continue
    return tempfile.mkdtemp(prefix=prefix)


class _Harness(unittest.TestCase):
    def setUp(self):
        self._tmp = _mkdtemp_preferred("hook-diary-spool-")
        self.addCleanup(shutil.rmtree, self._tmp, True)
        orig = {"STATE_DIR": hook.STATE_DIR, "PENDING_DIR": hook.PENDING_DIR, "_DETACHED": hook._DETACHED}
        self.addCleanup(lambda: [setattr(hook, k, v) for k, v in orig.items()])
        hook.STATE_DIR = Path(self._tmp)
        hook.PENDING_DIR = hook.STATE_DIR / "pending"
        hook._DETACHED = True
        self.daemon = _FakeDaemon()
        for p in (patch.object(hook.urllib.request, "urlopen", side_effect=self.daemon),
                  patch.object(hook, "_daemon_healthy", return_value=True),
                  patch.object(hook, "_log")):
            p.start()
            self.addCleanup(p.stop)

    def args(self, session="s-1", trigger="stop", ts="2026-12-27T21:43:00.000001"):
        return {"agent_name": "claude", "entry": f"AUTO-SAVE:{session}|12.msgs|21:43|hook.{trigger}",
                "topic": "checkpoint", "wing": "w", "session_id": session,
                "idempotency_key": hook._diary_idempotency_key(session, trigger, ts)}

    def spooled(self):
        d = hook._diary_spool_dir()
        return sorted(d.glob("*.json")) if d.is_dir() else []


class TestDiaryWait(_Harness):
    def test_a_daemon_answering_at_40s_is_a_success_not_failed(self):
        self.daemon.answer_at = 40
        ok, _ = hook._save_diary_entry(URL, self.args())
        self.assertTrue(ok, "a write the daemon answers at 40 s (inside its own 60 s) read as FAILED")
        self.assertEqual(self.spooled(), [])
        self.assertGreaterEqual(self.daemon.timeouts[0], 61, "the hook waits less than the daemon's 60 s")

    def test_control_other_mcp_calls_keep_their_30s(self):
        hook._post_mcp(URL, "mempalace_diary_read", {"agent_name": "claude"})
        self.assertEqual(self.daemon.timeouts, [30])


class TestIdempotencyKey(_Harness):
    def test_the_key_is_session_trigger_and_the_hooks_own_time(self):
        k = hook._diary_idempotency_key("s-1", "stop", "2026-12-27T21:43:00.000001")
        self.assertEqual(k, hook._diary_idempotency_key("s-1", "stop", "2026-12-27T21:43:00.000001"))
        self.assertNotEqual(k, hook._diary_idempotency_key("s-1", "precompact", "2026-12-27T21:43:00.000001"))
        self.assertNotEqual(k, hook._diary_idempotency_key("s-1", "stop", "2026-12-27T21:43:00.000002"))
        self.assertNotEqual(k, hook._diary_idempotency_key("s-2", "stop", "2026-12-27T21:43:00.000001"))
        self.assertIn("s-1", k)

    def test_the_write_carries_the_key(self):
        a = self.args()
        hook._save_diary_entry(URL, a)
        self.assertEqual(self.daemon.writes()[0]["idempotency_key"], a["idempotency_key"])

    def test_an_older_mempalace_that_rejects_the_key_gets_the_write_without_it(self):
        self.daemon.knows_key = False
        ok, _ = hook._save_diary_entry(URL, self.args())
        self.assertTrue(ok)
        self.assertEqual(["idempotency_key" in w for w in self.daemon.writes()], [True, False])
        self.assertEqual(len(self.daemon.rows), 1)
        self.assertEqual(self.spooled(), [])

    def test_both_diary_sites_write_through_the_one_helper(self):
        tree = ast.parse(Path(hook.__file__).read_text())
        direct = [(f.name, n.lineno) for f in ast.walk(tree) if isinstance(f, ast.FunctionDef) and f.name != "_write_diary"
                  for n in ast.walk(f) if isinstance(n, ast.Call)
                  and getattr(n.func, "id", None) == "_post_mcp" and n.args[1:2]
                  and isinstance(n.args[1], ast.Constant) and n.args[1].value == "mempalace_diary_write"]
        self.assertEqual(direct, [], f"diary writes that skip the wait, the key and the spool at lines {direct}")
        callers = {f.name for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)
                   for n in ast.walk(f) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_save_diary_entry"}
        self.assertTrue({"hook_stop", "hook_postcompact"} <= callers, callers)


class TestSpool(_Harness):
    def test_a_transport_failure_is_spooled_with_its_key(self):
        self.daemon.mode = "refused"
        a = self.args()
        ok, detail = hook._save_diary_entry(URL, a)
        self.assertFalse(ok)
        self.assertIn("refused", detail.lower())
        files = self.spooled()
        self.assertEqual(len(files), 1)
        self.assertEqual(json.loads(files[0].read_text())["args"], a)

    def test_a_5xx_and_a_success_false_are_spooled(self):
        for mode, session in (("5xx", "s-5"), ("false", "s-f")):
            with self.subTest(mode=mode):
                self.daemon.mode = mode
                ok, _ = hook._save_diary_entry(URL, self.args(session=session))
                self.assertFalse(ok)
        self.assertEqual(len(self.spooled()), 2)

    def test_a_failed_save_is_replayed_once_and_lands_once(self):
        self.daemon.mode = "refused"
        hook._save_diary_entry(URL, self.args())
        self.daemon.mode = "ok"
        self.assertEqual(hook._drain_diary_spool(URL, None), 1)
        self.assertEqual(len(self.daemon.rows), 1)
        self.assertEqual(self.spooled(), [])
        before = len(self.daemon.requests)
        hook._drain_diary_spool(URL, None)
        self.assertEqual(len(self.daemon.requests), before, "an empty spool still posted")

    def test_a_replay_of_a_save_that_landed_meanwhile_files_nothing(self):
        self.daemon.answer_at = 200  # past even the 75 s wait: the row lands, the hook sees a timeout
        ok, _ = hook._save_diary_entry(URL, self.args())
        self.assertFalse(ok)
        self.assertEqual(len(self.daemon.rows), 1)
        self.assertEqual(len(self.spooled()), 1)
        self.daemon.answer_at = 0.1
        hook._drain_diary_spool(URL, None)
        self.assertEqual(len(self.daemon.rows), 1, "the replay filed the entry a second time")
        self.assertEqual(self.spooled(), [])

    def test_a_replay_that_fails_again_stays_spooled_and_counts(self):
        self.daemon.mode = "refused"
        hook._save_diary_entry(URL, self.args())
        hook._drain_diary_spool(URL, None)
        files = self.spooled()
        self.assertEqual(len(files), 1)
        self.assertEqual(json.loads(files[0].read_text())["attempts"], 1)

    def test_an_entry_past_its_attempts_is_set_aside_never_deleted(self):
        self.daemon.mode = "false"
        hook._save_diary_entry(URL, self.args())
        for _ in range(hook.DIARY_SPOOL_MAX_ATTEMPTS):
            hook._drain_diary_spool(URL, None)
        self.assertEqual(self.spooled(), [])
        aside = list((hook._diary_spool_dir() / "failed").glob("*.json"))
        self.assertEqual(len(aside), 1)

    def test_the_save_childs_drain_replays_the_spool(self):
        self.daemon.mode = "refused"
        hook._save_diary_entry(URL, self.args())
        self.daemon.mode = "ok"
        self.assertTrue(hook._maybe_drain_journal(URL))
        self.assertEqual(self.spooled(), [])
        self.assertEqual(len(self.daemon.rows), 1)

    def test_control_a_successful_save_spools_nothing(self):
        ok, _ = hook._save_diary_entry(URL, self.args())
        self.assertTrue(ok)
        self.assertEqual(self.spooled(), [])
        self.assertEqual(len(self.daemon.requests), 1)


if __name__ == "__main__":
    unittest.main()
