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
import math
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

    def do_GET(self):  # noqa: N802
        from urllib.parse import parse_qs, urlsplit

        u = urlsplit(self.path)
        q = parse_qs(u.query)
        path = q.get("path", [""])[0]
        self.server.gets.append((u.path, path))
        if u.path == "/mine/drain-state":
            self.server.drain_modes.append(q.get("mode", [""])[0])
            status, doc = self.server.drain(path)
        else:
            status, doc = self.server.status(path)
        raw = json.dumps(doc).encode()
        self.send_response(status)
        if status in (301, 302, 307):
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/elsewhere")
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
        self.srv.gets = []
        self.srv.drain_modes = []
        self.srv.status = lambda path: (200, {"path": path, "exists": False, "drawers": 0})
        # the drain's answer for a gone queued copy (Flow 26367afd): by default it owes nothing and filed nothing
        self.srv.drain = lambda path: (200, {"state": "dropped", "drawers": 0})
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

    def recorded(self) -> dict:
        """The state's entries (each check is recorded too, under _checks; a mine is its path)."""
        return json.loads(self.state.read_text()) if self.state.exists() else {}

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
        p = self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        for bad in (False, 0.0, None, "0"):
            with self.subTest(returncode=bad):
                self.srv.answer = lambda body, bad=bad: (200, {"returncode": bad, "stdout": "", "stderr": ""})
                self.assertEqual(self.run_sweep()[0], 1)
                self.assertNotIn(str(p), self.recorded())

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
        """xreview r7 on #382: a state file that cannot be written, in a directory whose name holds the key (here
        read-only, so the load finds nothing and the first save fails). One redacted line and exit 1, no traceback;
        since Flow 58796d03 the first save is the first-seen stamp's, before any check, so nothing is asked or
        posted."""
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        d = self.root / KEY
        d.mkdir()
        d.chmod(0o500)
        self.addCleanup(d.chmod, 0o700)
        p = self.run_fresh(d / "mined.json")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertNotIn(KEY, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        self.assertIn("not written", p.stderr)
        self.assertEqual(len(self.srv.gets), 0)
        self.assertEqual(len(self.srv.seen), 0)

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
        from earlier sweeps in this test process) whose unreadable state file's path contains the key. Since #435 an
        unreadable state stops the run, after that line."""
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        state = self.root / KEY / "mined.json"
        state.parent.mkdir()
        state.write_text("{not json")
        p = self.run_fresh(state)
        self.assertNotIn(KEY, p.stdout + p.stderr)
        self.assertIn("unreadable", p.stderr)
        self.assertIn("[PALACE_API_KEY]", p.stderr)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(len(self.srv.seen), 0, p.stderr)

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
        self.assertEqual(list(self.recorded()["_checks"]["aaaa.jsonl"]), ["asked"])  # a mined session keeps its time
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

    # The palace already holds the session (2026-12-23, Flow 26ac2563): a transcript moved off this host after its
    # drawers were confirmed left its id with no local file, and the sweep re-mined lane hosts' stale copies of it
    # under share paths (27994 duplicate drawers from one, 64305 from another; three more copies of a third queued).

    def test_a_session_with_drawers_at_its_own_transcript_path_is_not_posted(self):
        raven = self.home / "Projects" / "raven"
        self.put("lane-a", raven, "aaaa.jsonl")
        own = str(self.local / self.enc(raven) / "aaaa.jsonl")
        self.srv.status = lambda path: (200, {"path": path, "exists": False, "drawers": 91930 if path == own else 0})
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.posted(), [])
        self.assertIn(("/status/source", own), self.srv.gets)
        self.assertIn("aaaa", out)
        self.assertIn("91930", out)
        self.assertNotIn(KEY, out + err)

    def test_one_copy_of_a_session_per_run(self):
        raven = self.home / "Projects" / "raven"
        older = self.put("lane-a", raven, "aaaa.jsonl", mtime=OLD)
        self.put("lane-b", raven, "aaaa.jsonl", mtime=OLD + 100)
        self.put("lane-c", raven, "aaaa.jsonl", mtime=OLD + 200)
        rc, _, err = self.run_sweep()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.posted(), [str(older)])

    def test_a_session_mined_from_another_hosts_copy_is_not_posted_again(self):
        raven = self.home / "Projects" / "raven"
        first = self.put("lane-a", raven, "aaaa.jsonl")
        self.assertEqual(self.run_sweep()[0], 0)
        self.put("lane-b", raven, "aaaa.jsonl", mtime=OLD + 100)
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.posted(), [str(first)])
        self.assertIn(str(first), out)

    def test_a_copy_queued_for_the_drain_keeps_other_copies_of_its_session_from_being_posted(self):
        """#435 rebased on #436: the drain files a queued copy's drawers under its share path, which the drawer
        check (the session's own transcript path) does not see; the queued record is what keeps another host's copy
        from being mined as well."""
        raven = self.home / "Projects" / "raven"
        first = self.put("lane-a", raven, "aaaa.jsonl")
        self.srv.answer = lambda body: (202, {"queued": True, "reason": "oversized"})
        self.assertEqual(self.run_sweep()[0], 0)
        self.put("lane-b", raven, "aaaa.jsonl", mtime=OLD + 100)
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.posted(), [str(first)])
        self.assertIn(f"this session is queued for the daemon's drain from {first}", out)

    def test_a_copy_with_its_own_record_is_refreshed_when_it_changes_whatever_other_copies_were_mined(self):
        """CodeRabbit on 2a0aa18e: a state from before this sweep knew sessions can hold a record for two copies of
        one session; each must not veto the other, or neither is ever mined again when it changes."""
        raven = self.home / "Projects" / "raven"
        a = self.put("lane-a", raven, "aaaa.jsonl")
        b = self.put("lane-b", raven, "aaaa.jsonl", mtime=OLD + 100)
        rec = {str(p): [p.stat().st_size, p.stat().st_mtime_ns] for p in (a, b)}
        # both copies were mined, so drawers are under each path: their receipts are renewed, not dropped (58796d03)
        self.srv.drain = lambda path: (200, {"state": "done", "drawers": 3})
        self.state.parent.mkdir(parents=True)
        self.state.write_text(json.dumps(rec))
        b = self.put("lane-b", raven, "aaaa.jsonl", mtime=OLD + 200, data='{"type":"user"}\n{"type":"assistant"}\n')
        rc, _, err = self.run_sweep()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.posted(), [str(b)])

    def test_a_check_is_recorded_at_the_time_it_returned_not_when_the_run_began(self):
        """CodeRabbit on 2a0aa18e: posts before a check can block for hours; a record stamped with the run's start
        would end the failure backoff (or a held session's wait) that much early."""
        raven = self.home / "Projects" / "raven"
        self.put("lane-a", raven, "s0.jsonl", mtime=OLD)
        self.put("lane-b", raven, "s1.jsonl", mtime=OLD + 1)
        clock = [time.time()]

        def long_mine(body):
            clock[0] += 2.5 * 3600  # the mine before s1's check takes 2.5 h
            return 200, {"returncode": 0, "stdout": "", "stderr": ""}

        self.srv.answer = long_mine
        self.srv.status = lambda path: (500, {"detail": "slow"}) if "s1" in path else (200, {"drawers": 0})
        with patch.object(mine_share, "_now", side_effect=lambda: clock[0]):
            start = clock[0]
            self.assertEqual(self.run_sweep()[0], 1)
            clock[0] = start + mine_share.FAIL_BACKOFF_S + 60  # 3 h after the run began, 30 min after s1's check
            self.run_sweep()
        self.assertEqual([Path(p).name for _, p in self.srv.gets].count("s1.jsonl"), 1)

    def test_a_retry_with_every_session_backed_off_after_a_failed_check_still_exits_1(self):
        """CodeRabbit on 2a0aa18e: the unit retries a failed run in 10 minutes; a retry that finds every session
        backed off must not exit 0 and clear the failed result while the drawer checks still cannot be made."""
        raven = self.home / "Projects" / "raven"
        self.put("lane-a", raven, "aaaa.jsonl")
        self.srv.status = lambda path: (500, {"detail": "slow"})
        self.assertEqual(self.run_sweep()[0], 1)
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 1, out + err)
        self.assertEqual(len(self.srv.gets), 1)
        self.assertIn("deferred", out)

    def test_a_session_backed_off_after_a_failed_check_keeps_the_run_failed_when_the_post_cap_ends_the_loop(self):
        """CodeRabbit on 24eca6da: with --max 1, a session mined before the backed-off one reaches the post cap,
        and the loop ended before the backed-off session was counted, so the retry exited 0 and cleared the fail."""
        raven = self.home / "Projects" / "raven"
        self.put("lane-a", raven, "aaaa.jsonl", mtime=OLD)
        self.put("lane-b", raven, "bbbb.jsonl", mtime=OLD + 1)
        self.srv.status = lambda path: ((500, {"detail": "slow"}) if "aaaa" in path
                                        else (200, {"path": path, "exists": False, "drawers": 0}))
        self.assertEqual(self.run_sweep("--max", "1", "--max-checks", "1")[0], 1)  # aaaa fails, bbbb waits (cap)
        rc, out, err = self.run_sweep("--max", "1", "--max-checks", "1")  # bbbb first now, mined: the post cap
        self.assertEqual(len(self.posted()), 1)
        self.assertEqual(rc, 1, out + err)
        self.assertIn("deferred 1", out)

    def test_a_session_backed_off_after_a_failed_check_keeps_the_run_failed_when_the_check_cap_ends_the_loop(self):
        """CodeRabbit on 24eca6da: the drawer-check cap could end the loop before a backed-off session too."""
        raven = self.home / "Projects" / "raven"
        self.put("lane-a", raven, "aaaa.jsonl", mtime=OLD)
        self.put("lane-b", raven, "bbbb.jsonl", mtime=OLD + 1)
        self.put("lane-c", raven, "cccc.jsonl", mtime=OLD + 2)
        self.srv.status = lambda path: ((500, {"detail": "slow"}) if "aaaa" in path
                                        else (200, {"path": path, "exists": True, "drawers": 4}))
        self.assertEqual(self.run_sweep("--max-checks", "1")[0], 1)  # aaaa fails; the cap stops at bbbb
        rc, out, err = self.run_sweep("--max-checks", "1")  # bbbb held (skipped), the cap stops at cccc
        self.assertIn("drawer-check cap", out)
        self.assertEqual(rc, 1, out + err)
        self.assertIn("deferred 1", out)

    def test_a_drawer_check_whose_answer_cannot_be_read_is_recorded_as_failed(self):
        """CodeRabbit on 24eca6da: an error answer whose body read fails (a reset, a timeout) raised out of
        mine_source._call, and a truncated body raises IncompleteRead, which is not an OSError: the check must be a
        recorded failure, not an exception that ends the run with nothing recorded."""
        import http.client
        import urllib.error
        import urllib.request

        class _Body:
            def __init__(self, exc):
                self.exc = exc

            def read(self, *a):
                raise self.exc

            def close(self):
                pass

        class _Ok(_Body):
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def opener_raising(how):
            class _Opener:
                def open(self, req, timeout=None):
                    if how == "error-body":
                        raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, _Body(ConnectionResetError()))
                    if how == "error-body-truncated":
                        raise urllib.error.HTTPError(req.full_url, 502, "boom", {},
                                                     _Body(http.client.IncompleteRead(b"{")))
                    if how == "ok-body-reset":
                        return _Ok(ConnectionResetError())
                    if how == "ok-body-timeout":
                        return _Ok(TimeoutError())
                    return _Ok(http.client.IncompleteRead(b'{"drawers"'))
            return lambda *a, **k: _Opener()

        # ok-body-reset/-timeout: xreview r1 #1 on 1f3745ff (CodeRabbit too): an OSError reading a 200's body
        for how in ("error-body", "error-body-truncated", "ok-body-truncated", "ok-body-reset", "ok-body-timeout"):
            with self.subTest(how=how):
                if self.state.exists():
                    self.state.unlink()
                self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
                with patch.object(urllib.request, "build_opener", opener_raising(how)):
                    rc, _, err = self.run_sweep()
                self.assertEqual(rc, 1)
                self.assertIn("aaaa", err)
                self.assertIs(self.recorded()["_checks"]["aaaa.jsonl"].get("failed"), True)
                self.assertEqual(self.posted(), [])

    def test_a_backed_off_session_that_is_no_longer_a_candidate_keeps_the_run_failed(self):
        """xreview r1 #4 on 1f3745ff: the exit-1 count read only this run's candidates, so a session whose file went
        unsettled (rewritten) or away after its check failed let the retry exit 0 while it was still backed off."""
        raven = self.home / "Projects" / "raven"
        for how in ("unsettled", "removed"):
            with self.subTest(how=how):
                if self.state.exists():
                    self.state.unlink()
                f = self.put("lane-a", raven, "aaaa.jsonl")
                self.srv.status = lambda path: (500, {"detail": "slow"})
                self.assertEqual(self.run_sweep()[0], 1)
                if how == "unsettled":
                    os.utime(f, None)  # just written: not settled, so not a candidate this run
                else:
                    f.unlink()
                self.srv.status = lambda path: (200, {"path": path, "exists": False, "drawers": 0})
                rc, out, err = self.run_sweep()
                self.assertEqual(rc, 1, out + err)
                self.assertIn("deferred 1", out)
                with self.later(mine_share.FAIL_BACKOFF_S + 60):
                    self.assertEqual(self.run_sweep()[0], 0)  # the backoff ends, and so does its failure

    def queue_then_remove(self, host="lane-a", mtime=OLD):
        """A copy the daemon answers 202 (queued for its drain), then its share file goes away."""
        f = self.put(host, self.home / "Projects" / "raven", "aaaa.jsonl", mtime=mtime)
        self.srv.answer = lambda body: (202, {"queued": True, "reason": "oversized"})
        self.assertEqual(self.run_sweep()[0], 0)
        f.unlink()
        self.srv.answer = lambda body: (200, {"returncode": 0, "stdout": "3 drawer(s).", "stderr": ""})
        return f

    def drain_asks(self):
        return [p for u, p in self.srv.gets if u == "/mine/drain-state"]

    def test_a_gone_queued_copy_the_drain_dropped_with_no_drawers_releases_its_siblings(self):
        """xreview r1 #3 on 1f3745ff (CodeRabbit too): a queued record for a gone share file no longer blocks the
        session's other copies for ever, and now only on the drain's word (Flow 26367afd): it owes the copy
        nothing and filed no drawers under its path. The record goes; the sibling is mined."""
        first = self.queue_then_remove()
        second = self.put("lane-b", self.home / "Projects" / "raven", "aaaa.jsonl", mtime=OLD + 100)
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.posted(), [str(first), str(second)])
        self.assertEqual(self.drain_asks(), [str(first)])
        self.assertEqual(self.srv.drain_modes, ["convos"])
        self.assertNotIn(str(first), self.recorded())
        self.assertIn("released", out)
        self.run_sweep()
        self.assertEqual(self.drain_asks(), [str(first)], "a released record was asked about again")

    def test_a_gone_queued_copy_with_no_sibling_yet_is_released_for_the_one_that_comes(self):
        first = self.queue_then_remove()
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertNotIn(str(first), self.recorded())
        second = self.put("lane-b", self.home / "Projects" / "raven", "aaaa.jsonl", mtime=OLD + 100)
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(self.posted(), [str(first), str(second)])

    def test_a_gone_queued_copy_the_drain_still_owes_keeps_holding(self):
        """pending (on the queue, or owed back to it), active (claimed or mining) or unknown (a queue file it could
        not read): the copy may still be filed, so its siblings wait and the record stays to be asked again."""
        for state in ("pending", "active", "unknown"):
            with self.subTest(state=state):
                self.srv.seen.clear()
                self.srv.gets.clear()
                if self.state.exists():
                    self.state.unlink()
                first = self.queue_then_remove()
                self.put("lane-b", self.home / "Projects" / "raven", "aaaa.jsonl", mtime=OLD + 100)
                self.srv.drain = lambda path, st=state: (200, {"state": st, "drawers": 0})
                rc, out, err = self.run_sweep()
                self.assertEqual(rc, 0, out + err)
                self.assertEqual(self.posted(), [str(first)])
                self.assertIsInstance(self.recorded()[str(first)], dict)
                self.assertIn(state, out)
                self.run_sweep()
                self.assertEqual(self.drain_asks(), [str(first)] * 2, "a held record is asked again each run")
                self.srv.drain = lambda path: (200, {"state": "dropped", "drawers": 0})

    def test_a_gone_queued_copy_the_drain_filed_drawers_for_is_a_mined_copy(self):
        """The drain filed drawers under the share path (done, or dropped part way through its pieces): the session
        is in the palace from that copy, so the record becomes a mined one, its siblings stay out, and it is not
        asked about again (pd#437 limit 1: releasing it would mine the session twice)."""
        for state, n in (("done", 3), ("dropped", 5)):
            with self.subTest(state=state):
                self.srv.seen.clear()
                self.srv.gets.clear()
                if self.state.exists():
                    self.state.unlink()
                first = self.queue_then_remove()
                self.put("lane-b", self.home / "Projects" / "raven", "aaaa.jsonl", mtime=OLD + 100)
                self.srv.drain = lambda path, st=state, k=n: (200, {"state": st, "drawers": k})
                rc, out, err = self.run_sweep()
                self.assertEqual(rc, 0, out + err)
                self.assertEqual(self.posted(), [str(first)])
                self.assertIsInstance(self.recorded()[str(first)], list)
                self.assertIn("was mined", out)
                self.run_sweep()
                self.assertEqual(self.drain_asks(), [str(first)], "a record turned mined was asked about again")
                self.srv.drain = lambda path: (200, {"state": "dropped", "drawers": 0})

    def test_every_gone_queued_copy_the_drain_dropped_releases(self):
        """queued -> gone -> queued -> gone: the one-release bound (xreview r2 #2 on b8cf2af6) is no longer needed,
        since a release now means the drain filed nothing from that copy; the third copy is mined, once."""
        a = self.queue_then_remove()
        self.srv.answer = lambda body: (202, {"queued": True, "reason": "oversized"})
        b = self.put("lane-b", self.home / "Projects" / "raven", "aaaa.jsonl", mtime=OLD + 100)
        self.assertEqual(self.run_sweep()[0], 0)
        b.unlink()
        c = self.put("lane-c", self.home / "Projects" / "raven", "aaaa.jsonl", mtime=OLD + 200)
        self.srv.answer = lambda body: (200, {"returncode": 0, "stdout": "3 drawer(s).", "stderr": ""})
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.posted(), [str(a), str(b), str(c)])
        self.run_sweep()
        self.assertEqual(self.posted(), [str(a), str(b), str(c)])

    def test_a_drain_answer_that_cannot_be_used_holds_and_fails_the_run(self):
        """No answer, or one that does not say: the copy keeps holding (no guess either way) and the run exits 1."""
        for status, doc in ((500, {"detail": "x"}), (404, {"detail": "Not Found"}), (200, None), (200, ["dropped"]),
                            (200, {"state": "gone", "drawers": 0}), (200, {"state": "dropped"}),
                            (200, {"state": "dropped", "drawers": None}), (200, {"state": "dropped", "drawers": True}),
                            (200, {"state": "dropped", "drawers": -1}), (200, {"state": "done", "drawers": 2.0})):
            with self.subTest(status=status, doc=doc):
                self.srv.seen.clear()
                if self.state.exists():
                    self.state.unlink()
                first = self.queue_then_remove()
                self.put("lane-b", self.home / "Projects" / "raven", "aaaa.jsonl", mtime=OLD + 100)
                self.srv.drain = lambda path, s_=status, d=doc: (s_, d)
                rc, out, err = self.run_sweep()
                self.assertEqual(rc, 1, out + err)
                self.assertEqual(self.posted(), [str(first)])
                self.assertIsInstance(self.recorded()[str(first)], dict)
                self.assertIn("aaaa", err)
                self.srv.drain = lambda path: (200, {"state": "dropped", "drawers": 0})

    def test_a_hold_state_with_a_count_that_cannot_be_used_holds_and_fails_the_run(self):
        """CodeRabbit 5087713641 on pd#495: pending, active or unknown with a missing, null, negative or boolean
        count is an answer that cannot be used, so the run exits 1 (the record still holds) as it does for a
        dropped one; with a usable count the hold exits 0 (the test above)."""
        bad = ({}, {"drawers": None}, {"drawers": -1}, {"drawers": True})
        for state in ("pending", "active", "unknown"):
            for extra in bad:
                with self.subTest(state=state, doc=extra):
                    self.srv.seen.clear()
                    if self.state.exists():
                        self.state.unlink()
                    first = self.queue_then_remove()
                    self.put("lane-b", self.home / "Projects" / "raven", "aaaa.jsonl", mtime=OLD + 100)
                    self.srv.drain = lambda path, st=state, e=extra: (200, {"state": st, **e})
                    rc, out, err = self.run_sweep()
                    self.assertEqual(rc, 1, out + err)
                    self.assertEqual(self.posted(), [str(first)])
                    self.assertIsInstance(self.recorded()[str(first)], dict)
                    self.assertIn("aaaa", err)
                    self.srv.drain = lambda path: (200, {"state": "dropped", "drawers": 0})

    def test_a_dry_run_asks_the_drain_and_writes_nothing(self):
        first = self.queue_then_remove()
        second = self.put("lane-b", self.home / "Projects" / "raven", "aaaa.jsonl", mtime=OLD + 100)
        on_disk = self.state.read_bytes()
        rc, out, err = self.run_sweep("--dry-run")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("would mine", out)
        self.assertEqual(self.state.read_bytes(), on_disk)
        self.assertEqual(self.drain_asks(), [str(first)])
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.posted(), [str(first), str(second)])

    def test_a_dry_run_without_a_key_holds_without_asking(self):
        first = self.queue_then_remove()
        self.put("lane-b", self.home / "Projects" / "raven", "aaaa.jsonl", mtime=OLD + 100)
        gets = len(self.srv.gets)  # the queueing run above asked once
        with patch.object(mine_share, "load_key", return_value=None):
            rc, out, err = self.run_sweep("--dry-run")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.srv.gets[gets:], [])
        self.assertIn("is queued for the daemon's drain", out)
        self.assertIsInstance(self.recorded()[str(first)], dict)

    def test_a_release_that_cannot_be_saved_stops_the_run_before_any_check_or_post(self):
        """Flow f435a822, kept: the reconciled state is saved before anything that depends on it; if that save
        fails, the run stops failed after the drain's answer and before any drawer check or post, and the
        record is still there for a later run."""
        first = self.queue_then_remove()
        self.put("lane-b", self.home / "Projects" / "raven", "aaaa.jsonl", mtime=OLD + 100)
        gets, posts = len(self.srv.gets), len(self.srv.seen)
        on_disk = self.state.read_bytes()
        with patch.object(mine_share, "_save_state", side_effect=OSError(28, "No space left on device")) as save:
            rc, out, err = self.run_sweep()
        self.assertEqual(rc, 1, out + err)
        self.assertIn("not written", err)
        self.assertEqual(self.srv.gets[gets:], [("/mine/drain-state", str(first))])
        self.assertEqual(len(self.srv.seen), posts)
        self.assertEqual(self.state.read_bytes(), on_disk)
        self.assertEqual(save.call_count, 1)
        self.assertNotIn(str(first), save.call_args.args[1])

    def test_a_queued_copy_whose_share_file_cannot_be_read_still_holds_back_its_siblings(self):
        """Sen 00:1x / CodeRabbit: only a file that is gone releases; a stat that fails otherwise is no proof."""
        raven = self.home / "Projects" / "raven"
        first = self.put("lane-a", raven, "aaaa.jsonl")
        self.srv.answer = lambda body: (202, {"queued": True, "reason": "oversized"})
        self.assertEqual(self.run_sweep()[0], 0)
        first.unlink()  # not walked as a candidate; only the release check stats its path, and that stat fails
        self.put("lane-b", raven, "aaaa.jsonl", mtime=OLD + 100)
        real_stat = os.stat

        def stat(path, *a, **k):
            if str(path) == str(first):
                raise PermissionError(13, "Permission denied")
            return real_stat(path, *a, **k)

        with patch.object(mine_share.os, "stat", stat):
            _, out, _ = self.run_sweep()
        self.assertEqual(self.posted(), [str(first)])
        self.assertIn("is queued for the daemon's drain", out)
        self.assertEqual(self.drain_asks(), [], "a file that is not gone is not reconciled")

    def test_a_drawer_count_the_daemon_cannot_give_is_not_a_mine(self):
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        self.srv.status = lambda path: (500, {"detail": "postgres down"})
        rc, _, err = self.run_sweep()
        self.assertEqual(rc, 1)
        self.assertEqual(self.posted(), [])
        self.assertIn("aaaa", err)
        self.srv.status = lambda path: (200, {"path": path, "exists": False, "drawers": 0})
        self.assertEqual(self.run_sweep()[0], 1)  # backed off: not asked, not posted, still failed (CodeRabbit)
        self.assertEqual(self.posted(), [])
        with patch.object(mine_share, "_now", return_value=time.time() + mine_share.FAIL_BACKOFF_S + 60):
            self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(len(self.posted()), 1)

    def test_a_count_that_is_not_a_count_is_a_failure_not_a_mine(self):
        for doc in ({"drawers": True}, {"drawers": -1}, {"drawers": 3.0}, {"drawers": "3"}, {"exists": True}, None,
                    ["drawers", 3]):
            with self.subTest(doc=doc):
                self.srv.seen.clear()
                if self.state.exists():
                    self.state.unlink()
                self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
                self.srv.status = lambda path, d=doc: (200, d)
                rc, _, err = self.run_sweep()
                self.assertEqual(rc, 1)
                self.assertEqual(self.posted(), [])
                self.assertIn("aaaa", err)

    def test_an_unreachable_daemon_stops_the_run_at_the_first_check(self):
        raven = self.home / "Projects" / "raven"
        for i in range(5):
            self.put(f"lane-{i}", raven, f"s{i}.jsonl", mtime=OLD + i)
        import socket

        with socket.socket() as sk:  # a loopback port nothing listens on
            sk.bind(("127.0.0.1", 0))
            dead = sk.getsockname()[1]
        env = Path(os.environ["PALACE_DAEMON_ENV_FILE"])
        env.write_text(f"PALACE_API_KEY={KEY}\nPALACE_DAEMON_URL=http://127.0.0.1:{dead}\n")
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 1)
        self.assertEqual(err.count("daemon unreachable"), 1)
        self.assertNotIn(KEY, out + err)
        # xreview r1 #2 on 1f3745ff: the attempted check is recorded, so that session backs off and the next run
        # asks another one
        checks = self.recorded()["_checks"]
        self.assertEqual(list(checks), ["s0.jsonl"])
        self.assertIs(checks["s0.jsonl"].get("failed"), True)
        self.assertEqual(err.count("daemon unreachable"), 1)
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 1)
        self.assertEqual(sorted(self.recorded()["_checks"]), ["s0.jsonl", "s1.jsonl"])

    def test_a_daemon_without_its_postgres_backend_stops_the_run_and_backs_off_no_session(self):
        """CodeRabbit on b8cf2af6: a 503 from /status/source says the daemon has no postgres backend, which holds for
        every session; one answer stops the run failed and gives no session a check record or a backoff, so all of
        them are asked once the backend is back."""
        raven = self.home / "Projects" / "raven"
        for i in range(5):
            self.put(f"lane-{i}", raven, f"s{i}.jsonl", mtime=OLD + i)
        self.srv.status = lambda path: (503, {"detail": "postgres backend not configured"})
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 1)
        self.assertEqual(len(self.srv.gets), 1)
        self.assertEqual(self.posted(), [])
        self.assertEqual(self.recorded().get("_checks", {}), {})
        self.assertIn("postgres", err)
        self.srv.status = lambda path: (200, {"path": path, "exists": False, "drawers": 0})
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.posted()), 5)

    def test_a_per_session_refusal_of_a_check_does_not_stop_the_run(self):
        """The guard for the 503 stop: a 422 is about one path, so the run asks the next session."""
        raven = self.home / "Projects" / "raven"
        for i in range(3):
            self.put(f"lane-{i}", raven, f"s{i}.jsonl", mtime=OLD + i)
        self.srv.status = lambda path: (422, {"detail": "path"}) if path.endswith("s0.jsonl") else \
            (200, {"path": path, "exists": False, "drawers": 0})
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 1)
        self.assertEqual(len(self.srv.gets), 3)
        self.assertEqual(sorted(Path(p).name for p in self.posted()), ["s1.jsonl", "s2.jsonl"])

    def test_a_check_refused_before_sending_is_not_recorded_as_asked(self):
        """xreview r1 #2 on 1f3745ff: an off-host daemon URL refuses before anything is sent; that is no check, so
        no session gets a check record or a backoff from it."""
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        env = Path(os.environ["PALACE_DAEMON_ENV_FILE"])
        env.write_text(f"PALACE_API_KEY={KEY}\nPALACE_DAEMON_URL=http://192.0.2.10:8085\n")
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 1)
        self.assertIn("loopback", err)
        self.assertEqual(self.srv.gets, [])
        self.assertEqual(self.recorded().get("_checks", {}), {})
        self.assertNotIn(KEY, out + err)

    def _flip_env_after_first_post(self, text: str):
        env = Path(os.environ["PALACE_DAEMON_ENV_FILE"])

        def answer(body):
            env.write_text(text)  # the env changes mid-run, after the preflight passed
            return 200, {"returncode": 0, "stdout": "3 drawer(s).", "stderr": ""}

        self.srv.answer = answer

    def test_a_check_refused_after_the_preflight_is_not_recorded_as_asked(self):
        """xreview r2 #1 on b8cf2af6 (Sen 00:3x): the preflight passes, then the daemon URL turns off-host mid-run.
        The next check is refused before sending: the run exits 1 and records nothing for that session."""
        raven = self.home / "Projects" / "raven"
        self.put("lane-a", raven, "s0.jsonl", mtime=OLD)
        self.put("lane-b", raven, "s1.jsonl", mtime=OLD + 10)
        self._flip_env_after_first_post(f"PALACE_API_KEY={KEY}\nPALACE_DAEMON_URL=http://192.0.2.10:8085\n")
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 1, out + err)
        self.assertEqual(len(self.srv.gets), 1)
        self.assertEqual(set(self.recorded().get("_checks", {})), {"s0.jsonl"})
        self.assertIn("loopback", err)
        self.assertNotIn(KEY, out + err)

    def test_a_check_refused_when_the_key_goes_after_the_preflight_is_not_recorded_as_asked(self):
        raven = self.home / "Projects" / "raven"
        self.put("lane-a", raven, "s0.jsonl", mtime=OLD)
        self.put("lane-b", raven, "s1.jsonl", mtime=OLD + 10)
        self._flip_env_after_first_post(f"PALACE_DAEMON_URL=http://127.0.0.1:{self.srv.server_port}\n")
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 1, out + err)
        self.assertEqual(len(self.srv.gets), 1)
        self.assertEqual(set(self.recorded().get("_checks", {})), {"s0.jsonl"})

    def test_a_post_refused_after_the_preflight_stops_the_run_failed(self):
        """the same refusal on the POST (the check went out, the post did not): exit 1, the session is not mined.
        Receipts are keyed by the transcript's full share path, so that is the key checked (Flow 66271cca, xreview r3
        #5 on #437: the share dir is never a key, so an assertion on it passed whatever was written); the check that
        did go out keeps its record."""
        raven = self.home / "Projects" / "raven"
        s0 = self.put("lane-a", raven, "s0.jsonl", mtime=OLD)
        env = Path(os.environ["PALACE_DAEMON_ENV_FILE"])

        def status(path):
            env.write_text(f"PALACE_API_KEY={KEY}\nPALACE_DAEMON_URL=http://192.0.2.10:8085\n")
            return 200, {"path": path, "exists": False, "drawers": 0}

        self.srv.status = status
        before = time.time()
        rc, out, err = self.run_sweep()
        self.assertEqual(rc, 1, out + err)
        self.assertEqual(self.posted(), [])
        state = self.recorded()
        self.assertNotIn(str(s0), state)
        self.assertEqual([k for k in state if not k.startswith("_")], [])
        self.assertEqual(set(state.get("_checks", {})), {"s0.jsonl"})
        # the empty check's record exactly as written before the POST (xreview r1 on #440): only its time
        record = state["_checks"]["s0.jsonl"]
        self.assertEqual(set(record), {"asked"}, record)
        self.assertGreaterEqual(record["asked"], before)
        self.assertLessEqual(record["asked"], time.time())

    def test_a_backoff_that_ends_during_the_run_does_not_fail_it(self):
        """xreview r2 #3 on b8cf2af6 (Sen 00:3x): deferred is counted again at the end of the run, so a backoff
        that has ended by then no longer forces exit 1."""
        # the backoff ends 90 s into the run: after the check (60 s), before the mine's answer (120 s), so only a
        # count taken after the last request passes (xreview r1 on #442: one taken right after the check did too)
        rc, out, record, t0, clock = self._run_with_a_check_and_a_mine_of_60_s_each(mine_share.FAIL_BACKOFF_S - 90)
        self.assertTrue(mine_share._backed_off(record, t0), "the backoff must hold when the run starts")
        self.assertTrue(mine_share._backed_off(record, t0 + 60), "and still after the check")
        self.assertFalse(mine_share._backed_off(record, clock[0]), "and be over when the run ends")
        self.assertEqual(rc, 0, out)

    def _run_with_a_check_and_a_mine_of_60_s_each(self, failed_ago: float):
        """Flow f435a822 (xreview r3 #6 on #437): a fixed clock that only the requests move, 60 s for the drawer
        check and 60 s for the mine, so the run's own reads of the clock (however many) do not decide when a
        backoff ends. A failed check recorded `failed_ago` seconds before the run, for a session that is not a
        candidate; the one candidate holds no drawers, so it is checked and then mined."""
        raven = self.home / "Projects" / "raven"
        self.put("lane-a", raven, "s0.jsonl")
        t0 = time.time()
        clock = [t0]

        def status(path):
            clock[0] += 60
            return 200, {"path": path, "exists": False, "drawers": 0}

        def answer(body):
            clock[0] += 60
            return 200, {"returncode": 0, "stdout": "3 drawer(s).", "stderr": ""}

        self.srv.status = status
        self.srv.answer = answer
        record = {"asked": t0 - failed_ago, "failed": True}
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps({"_checks": {"gone.jsonl": record}}))
        with patch.object(mine_share, "_now", side_effect=lambda: clock[0]):
            rc, out, err = self.run_sweep()
        self.assertEqual((len(self.srv.gets), len(self.srv.seen)), (1, 1))
        self.assertEqual(clock[0], t0 + 120)
        return rc, out + err, record, t0, clock

    def test_a_backoff_that_lasts_the_run_still_fails_it(self):
        rc, out, record, t0, clock = self._run_with_a_check_and_a_mine_of_60_s_each(60)
        self.assertTrue(mine_share._backed_off(record, t0))
        self.assertTrue(mine_share._backed_off(record, clock[0]))
        self.assertEqual(rc, 1, out)
        self.assertIn("deferred 1", out)

    def test_drawer_checks_are_capped_per_run(self):
        raven = self.home / "Projects" / "raven"
        for i in range(4):
            self.put(f"lane-{i}", raven, f"s{i}.jsonl", mtime=OLD + i)
        self.srv.status = lambda path: (500, {"detail": "slow"})
        rc, out, _ = self.run_sweep("--max-checks", "2")
        self.assertEqual(rc, 1)
        self.assertEqual(len(self.srv.gets), 2)
        self.assertIn("drawer-check cap", out)
        self.assertEqual(self.posted(), [])

    def later(self, seconds: float):
        return patch.object(mine_share, "_now", return_value=time.time() + seconds)

    def test_a_held_session_is_not_asked_about_again_for_a_while_through_any_copy(self):
        raven = self.home / "Projects" / "raven"
        self.put("lane-a", raven, "aaaa.jsonl")
        self.srv.status = lambda path: (200, {"path": path, "drawers": 5})
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(len(self.srv.gets), 1)
        # another host's copy of the same session is not asked about either, changed or not
        self.put("lane-b", raven, "aaaa.jsonl", mtime=OLD + 50)
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(len(self.srv.gets), 1)
        with self.later(mine_share.HELD_RECHECK_S + 60):
            self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(len(self.srv.gets), 2)
        self.assertEqual(self.posted(), [])

    def test_a_session_whose_drawers_went_away_is_mined_again(self):
        """held -> not held (xreview r2 on #435): the held record expires; the next check finds no drawers and the
        session is mined, from whichever copy is oldest now, even if the one first checked is gone."""
        raven = self.home / "Projects" / "raven"
        first = self.put("lane-a", raven, "aaaa.jsonl", mtime=OLD)
        self.srv.status = lambda path: (200, {"path": path, "drawers": 5})
        self.assertEqual(self.run_sweep()[0], 0)
        first.unlink()
        second = self.put("lane-b", raven, "aaaa.jsonl", mtime=OLD + 50)
        self.srv.status = lambda path: (200, {"path": path, "drawers": 0})
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(self.posted(), [])  # still within the recheck window
        with self.later(mine_share.HELD_RECHECK_S + 60):
            self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(self.posted(), [str(second)])

    def test_failing_checks_do_not_starve_later_sessions(self):
        """More failing sessions than the cap (xreview r2 on #435): a failed one backs off, so the next run's
        checks reach the sessions after it."""
        raven = self.home / "Projects" / "raven"
        for i in range(4):
            self.put(f"lane-{i}", raven, f"s{i}.jsonl", mtime=OLD + i)
        self.srv.status = lambda path: (500, {"detail": "slow"})
        self.assertEqual(self.run_sweep("--max-checks", "2")[0], 1)
        self.assertEqual(self.run_sweep("--max-checks", "2")[0], 1)
        asked = [Path(p).name for _, p in self.srv.gets]
        self.assertEqual(asked, ["s0.jsonl", "s1.jsonl", "s2.jsonl", "s3.jsonl"])

    def test_checks_rotate_through_every_session_across_expiries(self):
        """Eight sessions that always fail and one healthy one after them, cap 2, hourly runs past each backoff
        (xreview r3 on #435): the healthy one is reached and mined."""
        raven = self.home / "Projects" / "raven"
        for i in range(8):
            self.put(f"lane-{i}", raven, f"bad{i}.jsonl", mtime=OLD + i)
        good = self.put("lane-z", raven, "good.jsonl", mtime=OLD + 100)
        self.srv.status = lambda path: ((200, {"path": path, "drawers": 0}) if path.endswith("good.jsonl")
                                        else (500, {"detail": "slow"}))
        for hour in range(8):
            with self.later(hour * 3600 + 1):
                self.run_sweep("--max-checks", "2")
            if self.posted():
                break
        self.assertEqual(self.posted(), [str(good)])

    def test_a_check_recorded_in_the_future_does_not_last_for_ever(self):
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps({"_checks": {"aaaa.jsonl": {"held": 5, "asked": time.time() + 10 ** 9}}}))
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(len(self.srv.gets), 1)
        self.assertEqual(len(self.posted()), 1)

    def test_sessions_whose_mines_fail_after_an_empty_check_do_not_starve_later_ones(self):
        """xreview r4 on #435: a check that finds no drawers is a check too. When the mine after it fails, the
        session goes behind the ones not yet asked, so a later healthy session is reached."""
        raven = self.home / "Projects" / "raven"
        for i in range(2):
            self.put(f"lane-{i}", raven, f"bad{i}.jsonl", mtime=OLD + i)
        good = self.put("lane-z", raven, "good.jsonl", mtime=OLD + 100)
        self.srv.answer = lambda body: ((200, {"returncode": 0, "stdout": "", "stderr": ""})
                                        if body["dir"].endswith("good.jsonl")
                                        else (200, {"returncode": 3, "stdout": "", "stderr": "palace lock held"}))
        for hour in range(3):
            with self.later(hour * 3600 + 1):
                self.run_sweep("--max-checks", "2")
            if str(good) in self.posted():
                break
        self.assertIn(str(good), self.posted())

    def test_a_future_check_time_does_not_put_a_session_behind_the_others_for_ever(self):
        """xreview r4 on #435: a time in the future counts as never asked for the order too, not only for the
        windows, so two sessions failing every run cannot keep a healthy one with such a time last."""
        raven = self.home / "Projects" / "raven"
        for i in range(2):
            self.put(f"lane-{i}", raven, f"bad{i}.jsonl", mtime=OLD + i)
        good = self.put("lane-z", raven, "good.jsonl", mtime=OLD + 100)
        future = time.time() + 10 ** 9
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps({"_checks": {"good.jsonl": {"held": 5, "at": future, "asked": future}}}))
        self.srv.status = lambda path: ((200, {"path": path, "drawers": 0}) if path.endswith("good.jsonl")
                                        else (500, {"detail": "slow"}))
        for run in range(4):
            with self.later(run * (mine_share.FAIL_BACKOFF_S + 60) + 1):
                self.run_sweep("--max-checks", "2")
            if self.posted():
                break
        self.assertEqual(self.posted(), [str(good)])

    def test_a_state_file_that_cannot_be_read_stops_a_real_run(self):
        """xreview r4 on #435: starting empty would forget which sessions were mined from which copy and post
        their other copies again. A real run stops (exit 1, nothing asked or posted, the file left as it is); a
        dry run goes on and says so."""
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        self.state.parent.mkdir(parents=True, exist_ok=True)
        for bad in ("{not json", "[1, 2]"):
            with self.subTest(state=bad):
                self.state.write_text(bad)
                rc, _, err = self.run_sweep()
                self.assertEqual(rc, 1)
                self.assertIn("state", err)
                self.assertEqual(self.srv.gets, [])
                self.assertEqual(self.posted(), [])
                self.assertEqual(self.state.read_text(), bad)
        rc, out, err = self.run_sweep("--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("would mine", out)
        self.assertEqual(self.posted(), [])

    def test_a_mined_session_that_keeps_changing_does_not_starve_one_never_asked(self):
        """xreview r5 on #435: a mined session keeps its check time, so when its file changes again it goes behind
        the sessions not yet asked instead of winning the oldest-file tie every run."""
        raven = self.home / "Projects" / "raven"
        a = self.put("lane-a", raven, "aaaa.jsonl", mtime=OLD)
        b = self.put("lane-b", raven, "bbbb.jsonl", mtime=OLD + 100)
        for run in range(3):
            with self.later(run * 3600 + 1):
                self.run_sweep("--max", "1")
            if str(b) in self.posted():
                break
            a.write_text(a.read_text() + '{"type":"assistant"}\n')  # a changes, its mtime still the older one
            os.utime(a, (OLD, OLD))
        self.assertIn(str(b), self.posted())

    def test_new_sessions_arriving_every_run_do_not_starve_one_asked_before(self):
        """A session never asked is ordered by when its file settled (its mtime), not ahead of everything: one
        asked earlier is checked again before sessions that arrived after that check, so a stream of new
        sessions cannot hold it back for ever."""
        raven = self.home / "Projects" / "raven"
        self.put("lane-a", raven, "aaaa.jsonl", mtime=OLD)
        self.srv.status = lambda path: ((500, {"detail": "slow"}) if path.endswith("aaaa.jsonl")
                                        else (200, {"path": path, "drawers": 5}))
        base = time.time()
        step = mine_share.FAIL_BACKOFF_S + 60
        for run in range(3):
            if run:
                self.put(f"lane-n{run}", raven, f"new{run}.jsonl", mtime=base + run * step - 2 * 3600)
            with self.later(run * step + 1):
                self.run_sweep("--max-checks", "1")
        asked_a = [p for _, p in self.srv.gets if p.endswith("aaaa.jsonl")]
        self.assertGreaterEqual(len(asked_a), 2, self.srv.gets)

    def test_the_drawer_check_keeps_the_key_on_this_host(self):
        self.put("lane-a", self.home / "Projects" / "raven", "aaaa.jsonl")
        env = Path(os.environ["PALACE_DAEMON_ENV_FILE"])
        with self.subTest("off-host url: nothing sent"):
            env.write_text(f"PALACE_API_KEY={KEY}\nPALACE_DAEMON_URL=http://192.0.2.10:8085\n")
            rc, out, err = self.run_sweep()
            self.assertEqual(rc, 1)
            self.assertEqual(self.srv.gets, [])
            self.assertIn("loopback", err)
            self.assertNotIn(KEY, out + err)
        env.write_text(f"PALACE_API_KEY={KEY}\nPALACE_DAEMON_URL=http://127.0.0.1:{self.srv.server_port}\n")
        with self.subTest("a redirect is not followed"):
            if self.state.exists():
                self.state.unlink()
            self.srv.status = lambda path: (307, {})
            rc, _, _ = self.run_sweep()
            self.assertEqual(rc, 1)
            self.assertEqual([g[0] for g in self.srv.gets], ["/status/source"])
        with self.subTest("a key echoed in the answer is not printed"):
            if self.state.exists():
                self.state.unlink()
            self.srv.status = lambda path: (500, {"detail": f"bad key {KEY}", "drawers": KEY})
            rc, out, err = self.run_sweep()
            self.assertEqual(rc, 1)
            self.assertNotIn(KEY, out + err)
        self.assertEqual(self.posted(), [])

    def test_missing_share_is_a_usage_error_not_a_silent_zero(self):
        rc, _, err = self.run_sweep("--share", str(self.root / "nope"))
        self.assertEqual(rc, 2)
        self.assertIn("nope", err)


class TestFirstSeenOrder(unittest.TestCase):
    """Flow 58796d03 (xreview r6 at ecc1f511 on #435): a session never asked was ordered by its file's mtime, and a
    copy keeps its old mtime, so new copies with older mtimes, arriving faster than --max-checks per run, went first
    for as long as they kept coming. Now the order is one persisted clock: when a session was last asked, or else
    when this sweep first saw a copy of it (state["_first_seen"], apart from the check records)."""
    setUp = TestMineShare.setUp
    enc = TestMineShare.enc
    put = TestMineShare.put
    run_sweep = TestMineShare.run_sweep
    posted = TestMineShare.posted
    recorded = TestMineShare.recorded


    def later(self, seconds: float):
        return patch.object(mine_share, "_now", return_value=time.time() + seconds)

    def test_copies_with_older_mtimes_arriving_later_do_not_go_before_a_waiting_session(self):
        raven = self.home / "Projects" / "raven"
        self.put("lane-x", raven, "xxxx.jsonl", mtime=OLD)
        self.put("lane-w", raven, "wwww.jsonl", mtime=OLD + 100)
        self.srv.status = lambda path: (200, {"path": path, "drawers": 5})  # every session held: nothing posted
        with self.later(1):
            self.run_sweep("--max-checks", "1")
        self.assertEqual([p for _, p in self.srv.gets if p.endswith("wwww.jsonl")], [], "w was asked in run 0")
        for run in (1, 2):
            self.put(f"lane-n{run}", raven, f"new{run}.jsonl", mtime=OLD - 1000 * run)
            with self.later(run * 3600 + 1):
                self.run_sweep("--max-checks", "1")
            if [p for _, p in self.srv.gets if p.endswith("wwww.jsonl")]:
                break
        self.assertTrue([p for _, p in self.srv.gets if p.endswith("wwww.jsonl")],
                        f"a stream of older-mtime copies held the waiting session: {self.srv.gets}")

    def test_the_first_seen_time_is_kept_and_goes_when_the_session_leaves_the_share(self):
        raven = self.home / "Projects" / "raven"
        self.put("lane-x", raven, "xxxx.jsonl", mtime=OLD)
        w = self.put("lane-w", raven, "wwww.jsonl", mtime=OLD + 100)
        self.srv.status = lambda path: (200, {"path": path, "drawers": 5})
        with self.later(1):
            self.run_sweep("--max-checks", "1")
        self.assertNotIn("wwww.jsonl", self.recorded()["_checks"], "w was asked")
        first = self.recorded()["_first_seen"]["wwww.jsonl"]
        with self.later(3600):
            self.run_sweep("--max-checks", "0")
        self.assertEqual(self.recorded()["_first_seen"]["wwww.jsonl"], first, "restamped on a later run")
        w.unlink()
        with self.later(7200):
            self.run_sweep("--max-checks", "0")
        self.assertNotIn("wwww.jsonl", self.recorded()["_first_seen"], "a session gone from the share kept its time")

    def test_a_first_seen_time_in_the_future_is_restamped(self):
        raven = self.home / "Projects" / "raven"
        self.put("lane-w", raven, "wwww.jsonl", mtime=OLD)
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps({"_first_seen": {"wwww.jsonl": time.time() + 10 ** 9}}))
        with self.later(1):
            self.run_sweep("--max-checks", "0")
        self.assertLessEqual(self.recorded()["_first_seen"]["wwww.jsonl"], time.time() + 60)

    def test_a_first_seen_time_that_is_not_finite_is_restamped(self):
        """nebula r1 nit 2 on #496: NaN (``nan > now`` is false) and -inf were kept, so the session's place in the
        order was undefined, or first for ever. Only a finite time that is not in the future is kept."""
        raven = self.home / "Projects" / "raven"
        self.put("lane-w", raven, "wwww.jsonl", mtime=OLD)
        for bad in (float("nan"), float("-inf"), float("inf")):
            with self.subTest(bad=bad):
                self.state.parent.mkdir(parents=True, exist_ok=True)
                self.state.write_text(json.dumps({"_first_seen": {"wwww.jsonl": bad}}))
                with self.later(1):
                    self.run_sweep("--max-checks", "0")
                at = self.recorded()["_first_seen"]["wwww.jsonl"]
                self.assertTrue(math.isfinite(at), at)
                self.assertLessEqual(at, time.time() + 60)

    def test_a_time_that_is_not_finite_is_no_usable_time_for_the_order_or_an_age(self):
        now = time.time()
        for bad in (float("nan"), float("-inf"), float("inf")):
            with self.subTest(bad=bad):
                self.assertEqual(mine_share._last_asked({"s": {"asked": bad}}, "s", now, 5.0), 5.0)
                self.assertEqual(mine_share._age(now, bad), float("inf"))
        self.assertEqual(mine_share._last_asked({"s": {"asked": now - 9}}, "s", now, 5.0), now - 9)  # control
        self.assertEqual(mine_share._age(now, now - 9), 9)

    def test_a_dry_run_records_no_first_seen_time(self):
        self.put("lane-w", self.home / "Projects" / "raven", "wwww.jsonl", mtime=OLD)
        self.run_sweep("--dry-run", "--max-checks", "0")
        self.assertFalse(self.state.exists())


class TestReceiptRenewal(unittest.TestCase):
    """Flow 58796d03, the receipt half (CodeRabbit (b) on pd#435): a mined record is a receipt, and it vetoed every
    other copy of its session, and itself, for ever, with no renewal against the drawers it stands for. Now a
    receipt whose session has a copy in the share is renewed every RECEIPT_RENEW_S against the drawers under its
    path (GET /mine/drain-state): drawers there, renewed; none, and the drain owes nothing, dropped, so the session
    can be mined again; no usable answer, it holds and the run exits 1."""
    setUp = TestMineShare.setUp
    enc = TestMineShare.enc
    put = TestMineShare.put
    run_sweep = TestMineShare.run_sweep
    posted = TestMineShare.posted
    recorded = TestMineShare.recorded


    def later(self, seconds: float):
        return patch.object(mine_share, "_now", return_value=time.time() + seconds)

    def mine_one(self):
        raven = self.home / "Projects" / "raven"
        a = self.put("lane-a", raven, "aaaa.jsonl")
        rc, _, err = self.run_sweep()
        self.assertEqual((rc, self.posted()), (0, [str(a)]), err)
        b = self.put("lane-b", raven, "aaaa.jsonl", mtime=OLD + 50)
        return a, b

    def drain_gets(self):
        return [p for u, p in self.srv.gets if u == "/mine/drain-state"]

    def test_a_receipt_whose_drawers_are_gone_is_dropped_and_the_session_mined_again(self):
        a, b = self.mine_one()
        self.srv.drain = lambda path: (200, {"state": "done", "drawers": 0})
        with self.later(mine_share.RECEIPT_RENEW_S + 60):
            rc, out, err = self.run_sweep()
        self.assertEqual(rc, 0, out + err)
        self.assertIn(str(a), self.drain_gets())
        self.assertEqual(len(self.posted()), 2, "the session was not mined again")
        self.assertIn("receipt", out)

    def test_a_receipt_whose_drawers_are_there_is_renewed_and_vetoes_as_before(self):
        a, b = self.mine_one()
        self.srv.drain = lambda path: (200, {"state": "done", "drawers": 12})
        with self.later(mine_share.RECEIPT_RENEW_S + 60):
            rc, out, err = self.run_sweep()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.posted(), [str(a)])
        asked = len(self.drain_gets())
        self.assertEqual(asked, 1)
        with self.later(mine_share.RECEIPT_RENEW_S + 3600):
            self.run_sweep()
        self.assertEqual(len(self.drain_gets()), asked, "a receipt renewed an hour ago was asked again")

    def test_a_receipt_is_not_asked_about_before_it_is_due(self):
        self.mine_one()
        with self.later(mine_share.RECEIPT_RENEW_S - 3600):
            self.run_sweep()
        self.assertEqual(self.drain_gets(), [])

    def test_a_renewal_with_no_usable_answer_holds_the_receipt_and_fails_the_run(self):
        a, b = self.mine_one()
        for doc in ((500, {"detail": "slow"}), (200, {"state": "done"}), (200, {"state": "done", "drawers": True})):
            with self.subTest(doc=doc):
                self.srv.drain = lambda path, doc=doc: doc
                with self.later(mine_share.RECEIPT_RENEW_S + 60):
                    rc, out, err = self.run_sweep()
                self.assertEqual(rc, 1, out + err)
                self.assertEqual(self.posted(), [str(a)])
                self.assertEqual(self.recorded()[str(a)], [a.stat().st_size, a.stat().st_mtime_ns])

    def test_a_receipt_the_drain_may_still_refile_is_held_not_dropped(self):
        a, b = self.mine_one()
        self.srv.drain = lambda path: (200, {"state": "pending", "drawers": 0})
        with self.later(mine_share.RECEIPT_RENEW_S + 60):
            rc, out, err = self.run_sweep()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.posted(), [str(a)])
        self.assertIn(str(a), self.recorded())

    def test_a_receipt_with_no_copy_in_the_share_is_not_asked_about(self):
        a, b = self.mine_one()
        a.unlink()
        b.unlink()
        with self.later(mine_share.RECEIPT_RENEW_S + 60):
            self.run_sweep()
        self.assertEqual(self.drain_gets(), [])

    def test_renewals_are_capped_per_run(self):
        raven = self.home / "Projects" / "raven"
        for i in range(3):
            self.put(f"lane-{i}", raven, f"s{i}.jsonl", mtime=OLD + i)
        self.assertEqual(self.run_sweep()[0], 0)
        self.assertEqual(len(self.posted()), 3)
        self.srv.drain = lambda path: (200, {"state": "done", "drawers": 4})
        with self.later(mine_share.RECEIPT_RENEW_S + 60):
            rc, out, _ = self.run_sweep("--max-renewals", "2")
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.drain_gets()), 2)

    def test_a_dry_run_asks_and_writes_nothing(self):
        a, b = self.mine_one()
        before = self.state.read_text()
        self.srv.drain = lambda path: (200, {"state": "done", "drawers": 0})
        with self.later(mine_share.RECEIPT_RENEW_S + 60):
            rc, out, _ = self.run_sweep("--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn(str(a), self.drain_gets())
        self.assertEqual(self.state.read_text(), before)
        self.assertEqual(self.posted(), [str(a)])


if __name__ == "__main__":
    unittest.main()
