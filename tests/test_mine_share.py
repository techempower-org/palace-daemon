"""scripts/mine_share.py: mine the fleet share's transcripts that never reach this host otherwise (row ebd7f627).

Lane hosts copy ~/.claude/projects into <share>/<host>/<encoded launch dir>/<id>.jsonl. A stub daemon on
127.0.0.1 records what arrives. Claims:
  - only a settled top-level <id>.jsonl whose id has no transcript under the local projects dir is posted;
    probe launches under ~/.cache, subagent transcripts, symlinks and files still being written are not;
  - each post is one file, convos mode, blocking, with the wing the Stop hook would give that transcript here;
  - a file mined with rc 0 is not posted again until its size or mtime changes; a failure or a skip is
    retried next run, and a failure makes the exit 1;
  - --dry-run posts nothing and records nothing; --max caps the posts per run, oldest first.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))
sys.path.insert(0, str(_ROOT / "clients"))

import hook  # noqa: E402
import mine_share  # noqa: E402

KEY = "k" + "share" * 4  # built at run time
OLD = time.time() - 3 * 3600


class _Stub(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n))
        self.server.seen.append(body)
        status, doc = self.server.answer(body)
        raw = json.dumps(doc).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


class TestMineShare(unittest.TestCase):
    def setUp(self):
        self.srv = HTTPServer(("127.0.0.1", 0), _Stub)
        self.srv.seen = []
        self.srv.answer = lambda body: (200, {"returncode": 0, "stdout": "3 drawer(s).", "stderr": ""})
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))  # the sweep refuses a share path with a link in it
        self.home = self.root / "jp"
        for d in ("raven", "techempower-admin"):
            (self.home / "Projects" / d).mkdir(parents=True)
        self.local = self.home / ".claude" / "projects"
        self.local.mkdir(parents=True)
        self.share = self.root / "share"
        self.state = self.root / "state" / "mined.json"
        env = self.root / "env"
        env.write_text(f"PALACE_API_KEY={KEY}\nPALACE_DAEMON_URL=http://127.0.0.1:{self.srv.server_port}\n")
        for p in (patch.dict(os.environ, {"PALACE_DAEMON_ENV_FILE": str(env)}),
                  patch.object(Path, "home", return_value=self.home)):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop("NO_PROXY", None)
        os.environ.pop("no_proxy", None)

    # helpers
    def enc(self, launch: Path) -> str:
        return hook._encode_like_claude(str(launch))

    def put(self, host: str, launch: Path, name: str, *, mtime: float = OLD, data: str = '{"type":"user"}\n') -> Path:
        p = self.share / host / self.enc(launch) / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(data)
        os.utime(p, (mtime, mtime))
        return p

    def run_sweep(self, *extra: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        argv = ["mine_share.py", "--share", str(self.share), "--local", str(self.local), "--state", str(self.state),
                *extra]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = mine_share.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def posted(self) -> list[str]:
        return [b["dir"] for b in self.srv.seen]

    # claims
    def test_posts_only_share_only_settled_top_level_transcripts(self):
        raven = self.home / "Projects" / "raven"
        only = self.put("lane-a", raven, "aaaa.jsonl")
        # the same id synced here already: the hooks mine the local copy
        self.put("lane-a", raven, "bbbb.jsonl")
        (self.local / self.enc(raven)).mkdir()
        (self.local / self.enc(raven) / "bbbb.jsonl").write_text("{}\n")
        # a probe launch under ~/.cache, a subagent transcript, a symlink, a file still being written
        self.put("lane-b", self.home / ".cache" / "tmp" / "probe1", "cccc.jsonl")
        self.put("lane-b", raven, "dddd/subagents/agent-x.jsonl")
        link = self.share / "lane-b" / self.enc(raven) / "eeee.jsonl"
        link.symlink_to(only)
        self.put("lane-c", raven, "ffff.jsonl", mtime=time.time())
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.posted(), [str(only)])
        self.assertNotIn(KEY, out + err)

    def test_syncthing_conflict_copies_are_not_sessions(self):
        """Measured 2026-12-10: the 5 files that looked share-only were <id>.sync-conflict-*.jsonl copies of a session
        mined here; 32 of their 45,754 records were not in the main transcript. Mining them re-files the session."""
        raven = self.home / "Projects" / "raven"
        self.put("lane-a", raven, "aaaa.sync-conflict-20261124-094934-47EEU5P.jsonl")
        rc, _, err = self.run_sweep()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.srv.seen, [])

    def test_body_is_exactly_one_file_convos_no_background_with_the_hooks_wing(self):
        """Exact body: no 'background' field, so the daemon's MineBody default (False, blocking) applies. That the
        daemon then blocks is its own contract (tests of /mine), not proved here."""
        launch = self.home / "Projects" / "techempower-admin" / "scratch"
        p = self.put("lane-a", launch, "1234.jsonl")
        rc, _, err = self.run_sweep()
        self.assertEqual(rc, 0, err)
        want_wing = hook._launch_wing(str(self.local / self.enc(launch) / "1234.jsonl"))
        self.assertEqual(want_wing, "techempower_admin")
        self.assertEqual(self.srv.seen, [{"dir": str(p), "mode": "convos", "wing": want_wing}])

    def test_malformed_returncode_is_a_failure_and_not_recorded(self):
        """JSON false and 0.0 compare equal to 0 in Python (xreview r1 on #382)."""
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        for bad in (False, 0.0, None, "0"):
            with self.subTest(returncode=bad):
                self.srv.answer = lambda body, bad=bad: (200, {"returncode": bad, "stdout": "", "stderr": ""})
                self.assertEqual(self.run_sweep()[0], 1)
                self.assertFalse(self.state.exists())

    def test_a_key_echoed_by_the_daemon_is_not_printed(self):
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        self.put("lane-a", self.home / "Projects" / "raven", "bbbb.jsonl", mtime=OLD + 1)
        answers = iter([(200, {"returncode": 0, "stdout": f"ok {KEY}", "stderr": ""}),
                        (200, {"returncode": 2, "stdout": "", "stderr": f"bad {KEY}"})])
        self.srv.answer = lambda body: next(answers)
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 1)
        self.assertNotIn(KEY, out + err)
        self.assertIn("[PALACE_API_KEY]", out)
        self.assertIn("[PALACE_API_KEY]", err)

    def test_a_key_nested_in_any_answer_field_is_not_printed(self):
        """xreview r2 on #382: callers str() fields of any type, so the scrub must reach dicts, lists and keys."""
        raven = self.home / "Projects" / "raven"
        answers = {
            "success, list stdout": (200, {"returncode": 0, "stdout": ["ok", {"k": KEY}], "stderr": ""}),
            "skip, dict reason": (200, {"skipped": True, "reason": {KEY: [KEY]}}),
            "http 400, nested detail": (400, {"detail": {"message": KEY, "loc": [[KEY]]}}),
            "failure, dict stderr": (200, {"returncode": 5, "stdout": "", "stderr": {"tail": [KEY]}}),
            "malformed returncode": (200, {"returncode": KEY, "stdout": "", "stderr": ""}),
        }
        for i, (case, answer) in enumerate(answers.items()):
            with self.subTest(case=case):
                self.put("lane-a", raven, f"n{i}.jsonl", mtime=OLD + i)
                self.srv.answer = lambda body, a=answer: a
                rc, out, err = self.run_sweep()
                self.assertNotIn(KEY, out + err)
                self.assertIn("[PALACE_API_KEY]", out + err)

    def test_a_numeric_key_echoed_as_a_number_is_not_printed(self):
        """xreview r3 on #382: a key of digits comes back as a JSON number, which callers str() as well."""
        digits = "1" + "234567890" * 3
        (self.root / "env").write_text(f"PALACE_API_KEY={digits}\nPALACE_DAEMON_URL=http://127.0.0.1:{self.srv.server_port}\n")
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        self.put("lane-a", self.home / "Projects" / "raven", "bbbb.jsonl", mtime=OLD + 1)
        answers = iter([(200, {"returncode": 0, "stdout": int(digits), "stderr": ""}),
                        (200, {"returncode": 2, "stdout": "", "stderr": [int(digits)]})])
        self.srv.answer = lambda body: next(answers)
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 1)
        self.assertNotIn(digits, out + err)
        self.assertIn("[PALACE_API_KEY]", out)
        self.assertIn("[PALACE_API_KEY]", err)

    def test_a_key_of_another_shape_is_never_sent(self):
        """xreview r5 on #382: the output guarantee holds for token-shaped keys (20+ of [A-Za-z0-9_-]); any other
        key is refused before a request is built, so it is never sent and never needs redacting."""
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        for key in ("None", "[1, 2]", "1", "]x", "PALACE_API_KEY", "a" * 19, "has space in it but long enough"):
            with self.subTest(key=key):
                (self.root / "env").write_text(
                    f"PALACE_API_KEY={key}\nPALACE_DAEMON_URL=http://127.0.0.1:{self.srv.server_port}\n")
                rc, _, err = self.run_sweep()
                self.assertEqual(rc, 1)
                self.assertIn("not token-shaped", err)
        self.assertEqual(self.srv.seen, [])

    def test_redact_leaves_no_sent_key_in_any_text(self):
        """The argument in mine_source's comment, checked: random texts built from key pieces, marker pieces and
        brackets never keep a sent key after redact(), with two keys sent and one key containing the marker's run."""
        import random
        import mine_source
        rnd = random.Random(382)
        alpha = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
        keys = ["PALACE_API_KEY_PALACE_API", "".join(rnd.choice(alpha) for _ in range(24))]
        saved = list(mine_source._SENT_KEYS)
        mine_source._SENT_KEYS[:] = keys
        try:
            pieces = [mine_source.REDACTED, "[", "]", "PALACE_API_KEY", "_", "-", " "] + [
                k[i:j] for k in keys for i in range(0, len(k), 3) for j in (i + 5, len(k))]
            for _ in range(20000):
                text = "".join(rnd.choice(pieces + keys) for _ in range(rnd.randint(1, 12)))
                out = mine_source.redact(text)
                for k in keys:
                    self.assertNotIn(k, out, text)
        finally:
            mine_source._SENT_KEYS[:] = saved

    def test_a_cut_never_leaves_part_of_a_key(self):
        """Redaction runs before the tail cut: a key straddling the cut leaves no fragment."""
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        tail = mine_share.TAIL
        stdout = "y" * 50 + KEY + "z" * (tail - 8)   # cut raw, the last 8 characters of the key would survive
        self.srv.answer = lambda body: (200, {"returncode": 0, "stdout": stdout, "stderr": ""})
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 0, err)
        self.assertNotIn(KEY[-8:], out + err)

    def test_an_unreadable_share_is_one_line_and_exit_1(self):
        """The share is a soft NFS mount on the palace host: a server away is an I/O error, not a traceback."""
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        with patch.object(Path, "iterdir", side_effect=OSError(5, "Input/output error")):
            rc, _, err = self.run_sweep()
        self.assertEqual(rc, 1)
        self.assertIn("could not be read", err)
        self.assertIn("Input/output error", err)
        self.assertEqual(self.srv.seen, [])
        self.assertFalse(self.state.exists())

    def run_fresh(self, state: Path):
        """The script in a fresh process: no keys registered by earlier sweeps in this test process."""
        import subprocess
        env = {k: v for k, v in os.environ.items() if k not in ("NO_PROXY", "no_proxy")}
        env.update(HOME=str(self.home), PALACE_DAEMON_ENV_FILE=os.environ["PALACE_DAEMON_ENV_FILE"])
        return subprocess.run(
            [sys.executable, str(_ROOT / "scripts" / "mine_share.py"), "--share", str(self.share), "--local",
             str(self.local), "--state", str(state)], capture_output=True, text=True, env=env, timeout=60)

    def test_a_state_path_that_cannot_be_written_is_one_line_with_no_key(self):
        """xreview r7 on #382: --state an existing DIRECTORY whose name holds the key. The load warns, the POST
        succeeds, the save fails: one redacted line and exit 1, no traceback."""
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        state = self.root / KEY
        state.mkdir()
        p = self.run_fresh(state)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertNotIn(KEY, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        self.assertIn("not written", p.stderr)
        self.assertEqual(len(self.srv.seen), 1)

    def test_guarded_prints_an_uncaught_exception_by_type_only(self):
        """The last resort: the exception's text never reaches the output, registered key or not."""
        from mine_source import guarded

        def boom(argv):
            raise ValueError(f"/state/{KEY}/mined.json and an unregistered {'z' * 30}")

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = guarded(boom, [], "mine_share")
        self.assertEqual(rc, 1)
        self.assertIn("unexpected ValueError at test_mine_share.py:", err.getvalue())
        self.assertNotIn(KEY, err.getvalue())
        self.assertNotIn("z" * 30, err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(guarded(lambda a: (_ for _ in ()).throw(KeyboardInterrupt()), [], "x"), 130)

    def test_a_key_printed_before_the_first_post_is_redacted_in_a_fresh_process(self):
        """xreview r6 on #382: the key is registered before any variable line. A fresh process (no keys left over
        from earlier sweeps in this test process) whose unreadable state file's path contains the key."""
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        state = self.root / KEY / "mined.json"
        state.parent.mkdir()
        state.write_text("{not json")
        p = self.run_fresh(state)
        self.assertNotIn(KEY, p.stdout + p.stderr)
        self.assertIn("unreadable", p.stderr)
        self.assertIn("[PALACE_API_KEY]", p.stderr)
        self.assertEqual(len(self.srv.seen), 1, p.stderr)

    def test_an_io_error_on_the_first_directory_check_is_exit_1(self):
        """xreview r6 on #382: EIO at the initial is_dir() is a retry (1), not a traceback or a usage error (2)."""
        real_is_dir = Path.is_dir
        share = self.share

        def is_dir(p, *a, **kw):
            if p == share:
                raise OSError(5, "Input/output error")
            return real_is_dir(p, *a, **kw)

        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        with patch.object(Path, "is_dir", is_dir):
            rc, _, err = self.run_sweep()
        self.assertEqual(rc, 1)
        self.assertIn("could not be read", err)
        self.assertEqual(self.srv.seen, [])

    def test_share_root_must_be_absolute_and_link_free(self):
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        link = self.root / "share-link"
        link.symlink_to(self.share)
        for bad in (str(link), os.path.relpath(self.share)):
            with self.subTest(share=bad):
                rc, _, err = self.run_sweep("--share", bad)
                self.assertEqual(rc, 2)
                self.assertIn("no link", err)
        self.assertEqual(self.srv.seen, [])

    def test_linked_host_or_project_directories_are_not_walked(self):
        outside = self.root / "outside"
        real = self.put("lane-x", self.home / "Projects" / "raven", "aaaa.jsonl")
        os.rename(self.share / "lane-x", outside)
        (self.share / "lane-a").mkdir(parents=True)
        (self.share / "lane-a" / real.parent.name).symlink_to(outside / real.parent.name)
        (self.share / "lane-b").symlink_to(outside)
        rc, _, err = self.run_sweep()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.srv.seen, [])

    def test_wing_comes_from_the_hooks_path_whatever_local_is(self):
        """The 2026-12-10 control: --local outside ~/.claude/projects gave every file 'no wing'."""
        self.put("lane-a", self.home / "Projects" / "raven", "1234.jsonl")
        elsewhere = self.root / "empty-local"
        elsewhere.mkdir()
        rc, _, err = self.run_sweep("--local", str(elsewhere))
        self.assertEqual(rc, 0, err)
        self.assertEqual([b["wing"] for b in self.srv.seen], ["raven"])

    def test_mined_file_is_not_posted_again_until_it_changes(self):
        p = self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(len(self.srv.seen), 1)
        self.assertEqual(oct(self.state.stat().st_mode & 0o777), "0o600")
        # size alone (same mtime), then mtime alone (same size): either is a change (xreview r1 on #382)
        p.write_text('{"type":"user"}\n{"type":"assistant"}\n')
        os.utime(p, (OLD, OLD))
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(len(self.srv.seen), 2)
        os.utime(p, (OLD + 60, OLD + 60))
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(len(self.srv.seen), 3)
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(len(self.srv.seen), 3)

    def test_failure_is_exit_1_and_retried(self):
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        self.srv.answer = lambda body: (200, {"returncode": 3, "stdout": "", "stderr": "palace lock held"})
        rc, _, err = self.run_sweep()
        self.assertEqual(rc, 1)
        self.assertIn("aaaa", err)
        self.srv.answer = lambda body: (200, {"returncode": 0, "stdout": "", "stderr": ""})
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(len(self.srv.seen), 2)

    def test_skip_is_retried_and_not_a_failure(self):
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        self.srv.answer = lambda body: (200, {"skipped": True, "reason": "mining paused"})
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(len(self.srv.seen), 2)

    def test_an_oversized_transcript_queued_by_the_daemon_is_not_a_failure(self):
        """POST /mine answers 202 queued/oversized for a convos file over the mine chunk (the drain mines it in
        pieces): not a failure, and not recorded as a mine."""
        p = self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        self.srv.answer = lambda body: (202, {"queued": True, "reason": "oversized"})
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 0, err)
        self.assertIn("queued", out)
        self.assertNotEqual(json.loads(self.state.read_text()).get(str(p)), [p.stat().st_size, p.stat().st_mtime_ns])

    def test_queued_oversized_files_do_not_take_every_run(self):
        """xreview r2 on #436: a file the daemon queued is left to the drain for a while, so with more oversized
        files than --max the later candidates are reached the next run."""
        raven = self.home / "Projects" / "raven"
        big = [self.put(f"lane-{i}", raven, f"big{i}.jsonl", mtime=OLD + i) for i in range(2)]
        small = self.put("lane-z", raven, "small.jsonl", mtime=OLD + 100)
        self.srv.answer = lambda body: ((202, {"queued": True, "reason": "oversized"}) if "big" in body["dir"]
                                        else (200, {"returncode": 0, "stdout": "", "stderr": ""}))
        self.assertEqual(self.run_sweep("--max", "2")[0], 0)
        self.assertEqual(self.posted(), [str(b) for b in big])
        self.assertEqual(self.run_sweep("--max", "2")[0], 0)
        self.assertEqual(self.posted(), [str(b) for b in big] + [str(small)])

    def test_a_queued_file_is_asked_again_after_a_while_or_when_it_changes(self):
        """The record is not a mine: after QUEUED_RECHECK_S, or once the file changes, it is posted again (a
        drain that dropped it is retried; a drain that finished makes the repost a quick skip)."""
        p = self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        self.srv.answer = lambda body: (202, {"queued": True, "reason": "oversized"})
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(len(self.srv.seen), 1)
        with patch.object(mine_share, "_now", return_value=time.time() + mine_share.QUEUED_RECHECK_S + 60):
            self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(len(self.srv.seen), 2)
        p.write_text('{"type":"user"}\n{"type":"assistant"}\n')
        os.utime(p, (OLD, OLD))
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(len(self.srv.seen), 3)

    def test_dry_run_posts_and_records_nothing(self):
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        rc, out, _ = self.run_sweep("--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("aaaa", out)
        self.assertEqual(self.srv.seen, [])
        self.assertFalse(self.state.exists())

    def test_max_caps_posts_oldest_first(self):
        raven = self.home / "Projects" / "raven"
        newer = self.put("lane-a", raven, "new.jsonl", mtime=OLD + 100)
        older = self.put("lane-b", raven, "old.jsonl", mtime=OLD)
        self.assertEqual(self.run_sweep("--max", "1")[0], 0)
        self.assertEqual(self.posted(), [str(older)])
        self.assertEqual(self.run_sweep("--max", "1")[0], 0)
        self.assertEqual(self.posted(), [str(older), str(newer)])

    def test_missing_share_is_a_usage_error_not_a_silent_zero(self):
        rc, _, err = self.run_sweep("--share", str(self.root / "nope"))
        self.assertEqual(rc, 2)
        self.assertIn("nope", err)


if __name__ == "__main__":
    unittest.main()
