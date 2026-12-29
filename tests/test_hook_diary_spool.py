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

    venv/bin/python -m pytest tests/test_hook_diary_spool.py -v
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
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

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
        self.log = MagicMock()
        for p in (patch.object(hook.urllib.request, "urlopen", side_effect=self.daemon),
                  patch.object(hook, "_daemon_healthy", return_value=True),
                  patch.object(hook, "_log", self.log),
                  # the replay waits DIARY_SPOOL_MIN_AGE_S after a spool (CodeRabbit 5071074988); these tests replay
                  # at once, and TestReplayTiming runs the real value
                  patch.object(hook, "DIARY_SPOOL_MIN_AGE_S", 0, create=True)):
            p.start()
            self.addCleanup(p.stop)

    def args(self, session="s-1", trigger="stop", ts="2026-12-27T21:43:00.000001"):
        return {"agent_name": "claude", "entry": f"AUTO-SAVE:{session}|12.msgs|21:43|hook.{trigger}",
                "topic": "checkpoint", "wing": "w", "session_id": session,
                "idempotency_key": hook._diary_idempotency_key(session, trigger, ts)}

    def spooled(self):
        d = hook._diary_spool_dir()
        return sorted(d.glob("*.json")) if d.is_dir() else []

    def put(self, name, spooled_at, attempts=0, session="s-1"):
        """A spool entry written directly, under a chosen name and spool time."""
        d = hook._diary_spool_dir()
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(json.dumps({"args": self.args(session=session), "attempts": attempts,
                                          "spooled_at": spooled_at}))
        return d / name

    def logged(self):
        return "\n".join(str(c.args[0]) for c in self.log.call_args_list if c.args)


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


class TestSpoolFailureIsReported(_Harness):
    """CodeRabbit 5071074983: a spool that could not be written was still reported "spooled for replay"."""

    def test_a_spool_that_cannot_be_written_is_said_not_spooled(self):
        hook._diary_spool_dir().parent.mkdir(parents=True, exist_ok=True)
        hook._diary_spool_dir().write_text("a file where the spool dir goes")  # mkdir fails
        self.daemon.mode = "refused"
        ok, detail = hook._save_diary_entry(URL, self.args())
        self.assertFalse(ok)
        self.assertIn("NOT spooled", detail)
        self.assertNotIn("spooled for replay", detail)
        self.assertNotIn("in this log line", self.logged())

    def test_a_spooled_failure_says_so(self):
        self.daemon.mode = "refused"
        ok, detail = hook._save_diary_entry(URL, self.args())
        self.assertFalse(ok)
        self.assertIn("spooled for replay", detail)
        self.assertEqual(len(self.spooled()), 1)

    def test_no_caller_claims_a_spool_on_its_own(self):
        tree = ast.parse(Path(hook.__file__).read_text())
        claims = sorted({f.name for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)
                         for n in ast.walk(f) if isinstance(n, ast.Constant) and isinstance(n.value, str)
                         and "spooled for replay" in n.value})
        self.assertEqual(claims, ["_save_diary_entry"], "a caller says 'spooled for replay' without knowing")


class TestReplayTiming(_Harness):
    """CodeRabbit 5071074988: an entry is replayed no sooner than DIARY_SPOOL_MIN_AGE_S after it was spooled, whatever
    the host drain's marker says; a younger one is kept, and it does not use the drain's per-drain cap."""

    def setUp(self):
        super().setUp()
        p = patch.object(hook, "DIARY_SPOOL_MIN_AGE_S", 900)
        p.start()
        self.addCleanup(p.stop)

    def test_a_fresh_entry_is_kept_for_a_later_drain(self):
        self.daemon.mode = "refused"
        hook._save_diary_entry(URL, self.args())
        self.daemon.mode = "ok"
        before = len(self.daemon.requests)
        self.assertEqual(hook._drain_diary_spool(URL, None), 0)
        self.assertEqual(len(self.daemon.requests), before, "a fresh entry was replayed at once")
        files = self.spooled()
        self.assertEqual(len(files), 1)
        self.assertEqual(json.loads(files[0].read_text())["attempts"], 0)

    def test_an_entry_past_the_minimum_age_is_replayed(self):
        self.put("e.json", (datetime.now() - timedelta(seconds=901)).isoformat())
        self.assertEqual(hook._drain_diary_spool(URL, None), 1)
        self.assertEqual(self.spooled(), [])

    def test_a_spool_time_that_cannot_be_read_or_lies_ahead_never_strands_an_entry(self):
        for i, at in enumerate(("not a time", None, 12, (datetime.now() + timedelta(days=2)).isoformat())):
            with self.subTest(at=at):
                self.put(f"e{i}.json", at, session=f"s-{i}")
                self.assertEqual(hook._drain_diary_spool(URL, None), 1)
                self.assertEqual(self.spooled(), [])

    def test_fresh_entries_do_not_use_the_per_drain_cap(self):
        fresh = datetime.now().isoformat()
        for i in range(3):
            self.put(f"a{i}.json", fresh, session=f"s-{i}")
        self.put("z.json", (datetime.now() - timedelta(hours=1)).isoformat(), session="s-old")
        with patch.object(hook, "DIARY_SPOOL_MAX_PER_DRAIN", 2):
            self.assertEqual(hook._drain_diary_spool(URL, None), 1)
        self.assertEqual([f.name for f in self.spooled()], ["a0.json", "a1.json", "a2.json"])


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class TestReplayDeadline(_Harness):
    """CodeRabbit 5071074979: the spool replay had the journal's deadline, which a journal backlog could use up. nebula
    N3: the deadline was checked only between entries, and one entry could wait 75 s twice. Now the replay has its own
    deadline, and every send (the resend without the key too) starts only with DIARY_SEND_MIN_S left and waits no
    longer than what is left. A send the deadline stops is not an attempt: the entry is kept as it was."""

    def setUp(self):
        super().setUp()
        self.clock = _Clock()
        p = patch.object(hook, "_monotonic", self.clock, create=True)
        p.start()
        self.addCleanup(p.stop)
        self.put("e.json", (datetime.now() - timedelta(hours=1)).isoformat())

    def test_the_replay_has_its_own_deadline_after_the_journal(self):
        hook.PENDING_DIR.mkdir(parents=True, exist_ok=True)
        (hook.PENDING_DIR / "t.jsonl").write_text("{}\n")

        def journal_uses_it_all(url, n, deadline):
            self.clock.t = deadline + 1  # the journal drain ran to its deadline
            return 0

        with patch.object(hook, "_drain_locked", side_effect=journal_uses_it_all), \
                patch.object(hook, "DRAIN_BUDGET_S", 0.0):  # the journal's deadline is spent the moment it is set
            self.assertTrue(hook._maybe_drain_journal(URL))
        self.assertEqual(self.spooled(), [], "the journal's spent deadline stopped the diary replay")
        self.assertEqual(len(self.daemon.rows), 1)

    def test_no_send_starts_without_its_minimum_time_left(self):
        deadline = self.clock.t + hook.DIARY_SEND_MIN_S - 1
        self.assertEqual(hook._drain_diary_spool(URL, deadline), 0)
        self.assertEqual(self.daemon.requests, [])
        self.assertEqual(json.loads(self.spooled()[0].read_text())["attempts"], 0)

    def test_a_send_waits_no_longer_than_the_time_left(self):
        deadline = self.clock.t + 40
        self.assertEqual(hook._drain_diary_spool(URL, deadline), 1)
        self.assertLessEqual(self.daemon.timeouts[0], 40)

    def test_the_resend_without_the_key_checks_the_deadline_too(self):
        self.daemon.knows_key = False
        real = self.daemon.__call__

        def slow(req, timeout=None):
            self.clock.t += 75  # the first send took its whole wait
            return real(req, timeout)

        deadline = self.clock.t + 80
        with patch.object(hook.urllib.request, "urlopen", side_effect=slow):
            self.assertEqual(hook._drain_diary_spool(URL, deadline), 0)
        self.assertEqual(len(self.daemon.requests), 1, "the resend started with 5 s left")
        self.assertEqual(json.loads(self.spooled()[0].read_text())["attempts"], 0, "a send not made counted")

    def test_control_a_drain_with_time_left_replays(self):
        self.assertEqual(hook._drain_diary_spool(URL, self.clock.t + 200), 1)


class TestSetAsideEntries(_Harness):
    """nebula N2: an entry set aside after DIARY_SPOOL_MAX_ATTEMPTS replays is kept in failed/ and never replayed
    again by itself. The log line says how to put it back, and an entry put back is replayed."""

    def test_the_set_aside_line_says_how_to_put_it_back(self):
        self.daemon.mode = "false"
        hook._save_diary_entry(URL, self.args())
        for _ in range(hook.DIARY_SPOOL_MAX_ATTEMPTS):
            hook._drain_diary_spool(URL, None)
        line = [ln for ln in self.logged().split("\n") if "set aside" in ln][-1]
        self.assertIn("move it back", line)

    def test_an_entry_moved_back_is_replayed(self):
        self.daemon.mode = "false"
        hook._save_diary_entry(URL, self.args())
        for _ in range(hook.DIARY_SPOOL_MAX_ATTEMPTS):
            hook._drain_diary_spool(URL, None)
        aside = next((hook._diary_spool_dir() / "failed").glob("*.json"))
        os.replace(aside, hook._diary_spool_dir() / aside.name)
        self.daemon.mode = "ok"
        self.assertEqual(hook._drain_diary_spool(URL, None), 1)
        self.assertEqual(self.spooled(), [])
        self.assertEqual(len(self.daemon.rows), 1)


class TestMalformedSpoolRecords(_Harness):
    """CodeRabbit 5083514802 (Major): a readable record with bad fields (``"args": null``, ``"attempts": "bad"``)
    raised out of the drain, so one bad a.json stopped a valid z.json from replaying. The whole record is checked
    inside the guarded read: a malformed one is set aside and the drain goes on."""

    def test_a_malformed_record_is_set_aside_and_the_next_one_replays(self):
        good = {"args": self.args(session="s-z"), "attempts": 0, "spooled_at": "2026-12-27T21:43:00"}
        for bad in ({"args": None, "attempts": 0}, {"args": self.args(), "attempts": "bad"},
                    {"args": self.args(), "attempts": True}, {"args": self.args(), "attempts": -1},
                    {"args": "not a dict", "attempts": 0}, {"attempts": 0}, ["a", "list"]):
            with self.subTest(bad=bad):
                d = hook._diary_spool_dir()
                shutil.rmtree(d, ignore_errors=True)
                d.mkdir(parents=True)
                (d / "a.json").write_text(json.dumps(bad))
                (d / "z.json").write_text(json.dumps(good))
                self.daemon.mode = "ok"
                before = len(self.daemon.requests)
                self.assertEqual(hook._drain_diary_spool(URL, None), 1)
                self.assertEqual([f.name for f in self.spooled()], [])
                self.assertEqual(sorted(f.name for f in (d / "failed").glob("*.json")), ["a.json"])
                sent = [r["params"]["arguments"]["session_id"] for r in self.daemon.requests[before:]]
                self.assertEqual(sent, ["s-z"], "the malformed record was sent, or the valid one was not")

    def test_control_a_record_without_attempts_is_not_malformed_it_is_written_with_them(self):
        d = hook._diary_spool_dir()
        d.mkdir(parents=True)
        self.daemon.mode = "refused"
        hook._save_diary_entry(URL, self.args())
        rec = json.loads(self.spooled()[0].read_text())
        self.assertIs(type(rec["attempts"]), int)
        self.assertIsInstance(rec["args"], dict)


class TestSpoolFileIsSynced(_Harness):
    """CodeRabbit 5083514795: the spool file was renamed into place unsynced, so a power loss could leave it empty
    and the write it kept could not replay. It is flushed and fsynced before the rename, as the journal writer does;
    an fsync error propagates, so the save says NOT spooled."""

    def test_fsync_comes_before_the_rename(self):
        order = []
        real_fsync, real_replace = os.fsync, os.replace
        with patch.object(hook.os, "fsync", side_effect=lambda fd: (order.append("fsync"), real_fsync(fd))[1]), \
                patch.object(hook.os, "replace", side_effect=lambda a, b: (order.append("replace"), real_replace(a, b))[1]):
            self.daemon.mode = "refused"
            ok, detail = hook._save_diary_entry(URL, self.args())
        self.assertFalse(ok)
        self.assertIn("spooled for replay", detail)
        self.assertEqual(order[:2], ["fsync", "replace"], order)

    def test_an_fsync_error_is_not_spooled_and_leaves_no_temp_file(self):
        with patch.object(hook.os, "fsync", side_effect=OSError(5, "Input/output error")):
            self.daemon.mode = "refused"
            ok, detail = hook._save_diary_entry(URL, self.args())
        self.assertFalse(ok)
        self.assertIn("NOT spooled", detail)
        self.assertEqual(self.spooled(), [])
        self.assertEqual(list(hook._diary_spool_dir().glob(".spool-*")), [])

    def test_the_spool_directory_is_synced_after_the_rename(self):
        """CodeRabbit 5090256572: the rename itself was not made durable, so a power loss could leave only the
        .spool-*.tmp name, which no drain reads. The spool directory is fsynced after os.replace."""
        import stat

        order = []
        real_fsync, real_replace = os.fsync, os.replace

        def fsync(fd):
            order.append("dir-fsync" if stat.S_ISDIR(os.fstat(fd).st_mode) else "fsync")
            return real_fsync(fd)

        with patch.object(hook.os, "fsync", side_effect=fsync), \
                patch.object(hook.os, "replace", side_effect=lambda a, b: (order.append("replace"), real_replace(a, b))[1]):
            self.daemon.mode = "refused"
            ok, detail = hook._save_diary_entry(URL, self.args())
        self.assertFalse(ok)
        self.assertIn("spooled for replay", detail)
        self.assertEqual(order, ["fsync", "replace", "dir-fsync"], order)

    def test_a_directory_sync_error_still_reports_the_entry_it_kept(self):
        """The rename has happened: the entry is in the spool and the next drain replays it. Saying NOT spooled would
        be false, so the save says spooled and the log names the unsynced directory."""
        import stat

        real_fsync = os.fsync

        def fsync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(5, "Input/output error")
            return real_fsync(fd)

        with patch.object(hook.os, "fsync", side_effect=fsync):
            self.daemon.mode = "refused"
            ok, detail = hook._save_diary_entry(URL, self.args())
        self.assertFalse(ok)
        self.assertIn("spooled for replay", detail)
        self.assertEqual(len(self.spooled()), 1)
        logged = " ".join(str(c.args[0]) for c in hook._log.call_args_list)
        self.assertIn("directory sync failed", logged)
        # the save's own detail says so too, not only the log (CodeRabbit 5091955325)
        self.assertIn("not crash-durable", detail)

    def test_control_a_synced_spool_says_nothing_of_durability(self):
        self.daemon.mode = "refused"
        ok, detail = hook._save_diary_entry(URL, self.args())
        self.assertIn("spooled for replay", detail)
        self.assertNotIn("crash-durable", detail)


class TestTotalDeadline(unittest.TestCase):
    """CodeRabbit 5083514791: urlopen(timeout=) bounds each socket operation, not the exchange, so an answer that
    trickles in kept the replay (and the host drain lock) past its deadline. With a deadline the exchange is bounded
    as a whole: connect, headers and body. A real socket here; no daemon."""

    def setUp(self):
        import socket
        import threading

        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.addCleanup(self.srv.close)
        self.port = self.srv.getsockname()[1]
        self.stop = threading.Event()
        self.addCleanup(self.stop.set)
        self.trickle = True
        self.refuse_key_first = False  # the first answer: an older mempalace's prompt -32602 for the key

        def serve():
            first = True
            while not self.stop.is_set():
                try:
                    conn, _ = self.srv.accept()
                except OSError:
                    return
                answer_one(conn, refuse=first and self.refuse_key_first)
                first = False

        def answer_one(conn, refuse):
            import time as _t

            with conn:
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                head, _, rest = buf.partition(b"\r\n\r\n")
                n = int([ln.split(b":")[1] for ln in head.split(b"\r\n") if ln.lower().startswith(b"content-length")][0])
                while len(rest) < n:
                    rest += conn.recv(4096)
                if refuse:
                    body = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                        "code": -32602,
                        "message": "Unknown parameter 'idempotency_key' for tool mempalace_diary_write"}}).encode()
                else:
                    body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [
                        {"type": "text", "text": json.dumps({"success": True, "entry_id": "diary_w_0"})}]}}).encode()
                try:
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                                 b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n")
                    for i in range(len(body)):
                        if self.stop.is_set():
                            return
                        conn.sendall(body[i:i + 1])
                        if self.trickle and not refuse:
                            _t.sleep(0.05)
                except OSError:
                    return

        threading.Thread(target=serve, daemon=True).start()
        p = patch.object(hook, "DIARY_SEND_MIN_S", 0.05)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(hook, "_log")
        p.start()
        self.addCleanup(p.stop)

    def args(self):
        return {"agent_name": "claude", "entry": "x", "topic": "checkpoint", "wing": "w", "session_id": "s-1",
                "idempotency_key": "k"}

    def test_an_answer_that_trickles_in_is_cut_at_the_deadline(self):
        import time as _t

        t0 = _t.monotonic()
        ok, detail = hook._write_diary(f"http://127.0.0.1:{self.port}", self.args(), _t.monotonic() + 0.5)
        took = _t.monotonic() - t0
        self.assertFalse(ok, detail)
        self.assertLess(took, 2.0, f"the exchange ran {took:.1f}s past a 0.5s deadline")

    def test_the_keyless_resend_is_cut_at_the_same_deadline(self):
        """nebula r3 on pd#493: an older mempalace refuses the key at once, and the resend without it trickles in.
        The resend is bounded by the same total deadline as the first send, not only per socket operation."""
        import time as _t

        self.refuse_key_first = True
        t0 = _t.monotonic()
        ok, detail = hook._write_diary(f"http://127.0.0.1:{self.port}", self.args(), _t.monotonic() + 0.5)
        took = _t.monotonic() - t0
        self.assertFalse(ok, detail)
        self.assertLess(took, 2.0, f"the keyless resend ran {took:.1f}s past a 0.5s deadline")
        self.assertIn("deadline", detail)

    def _cut_at_the_send_wait(self, deadline_after):
        """With DIARY_WRITE_TIMEOUT_S at 0.5 s, a trickled answer (about 5 s) must be cut near 0.5 s."""
        import time as _t

        with patch.object(hook, "DIARY_WRITE_TIMEOUT_S", 0.5):
            t0 = _t.monotonic()
            deadline = None if deadline_after is None else _t.monotonic() + deadline_after
            ok, detail = hook._write_diary(f"http://127.0.0.1:{self.port}", self.args(), deadline)
            took = _t.monotonic() - t0
        self.assertFalse(ok, detail)
        self.assertLess(took, 2.0, f"the send ran {took:.1f}s past its own 0.5s wait")
        self.assertIn("deadline", detail)  # cut by the deadline, not failed at once (CodeRabbit 5091955333)

    def test_an_initial_save_is_cut_at_its_own_wait(self):
        """CodeRabbit 5085444660: an initial save has no drain deadline, so nothing bounded the exchange as a whole."""
        self._cut_at_the_send_wait(None)

    def test_a_replay_is_cut_at_its_own_wait_before_the_drain_deadline(self):
        """CodeRabbit 5085444660: a replay armed the timer from the drain deadline (up to 120 s), not its 75 s wait."""
        self._cut_at_the_send_wait(30.0)

    def test_the_keyless_resend_of_an_initial_save_is_cut_at_its_own_wait(self):
        self.refuse_key_first = True
        self._cut_at_the_send_wait(None)

    def test_a_cut_off_answer_is_a_transport_failure_not_an_unparsed_success(self):
        """The body parse catches any exception as an unparsed 200; the deadline must not be one of them."""
        import time as _t

        ok, body = hook._post_mcp(f"http://127.0.0.1:{self.port}", "mempalace_diary_write", self.args(), timeout=5,
                                  deadline=_t.monotonic() + 0.5)
        self.assertFalse(ok, body)
        self.assertIn("deadline", body["error"])

    def test_control_a_prompt_answer_lands_and_leaves_no_alarm_armed(self):
        import signal
        import time as _t

        self.trickle = False
        before = signal.getsignal(signal.SIGALRM)
        ok, detail = hook._write_diary(f"http://127.0.0.1:{self.port}", self.args(), _t.monotonic() + 5)
        self.assertTrue(ok, detail)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
        self.assertIs(signal.getsignal(signal.SIGALRM), before)


if __name__ == "__main__":
    unittest.main()
