"""CHECK palace-secret-drawers gives its redactions to worker processes (Flow da26f153).

One process judged 6 of 46 wings in the run's 12 min (12-27: 116,325 of 255,916 drawers), nearly all of it in the
redactor. With workers the parent still reads the database, keeps the deadline and counts. The result must be the one
a single process gives, and a worker that dies or raises must never read as a clean run.

The real redactor, with HOME an empty directory (never this host's config or vault); every value is made up here and
the database is a stub. The clock is the real one: a worker cannot see a patched one.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import multiprocessing
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))

_spec = importlib.util.spec_from_file_location("check_secret_drawers", CHECKS / "secret_drawers.py")
sd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sd)

FAKE_KEY = "AK" + "IA" + "FAKE2345FAKE6789"
NOW = dt.datetime.now(dt.timezone.utc)
NEW, OLD = NOW.isoformat(), (NOW - dt.timedelta(hours=5)).isoformat()
LOADED = NOW - dt.timedelta(hours=1)  # the rules' load: NEW is after it, OLD before
MARK = "the drawer that breaks its worker"
HAVE_PSYCOPG = importlib.util.find_spec("psycopg") is not None  # asked before any test puts a stub in its place


def rows(n=950):
    """Made-up drawers of three wings: clean ones, hits in the text and in metadata, no text, metadata not sent."""
    for i in range(n):
        doc, meta = f"drawer {i} is clean", {"room": "code", "chunk_index": i, "aaak_source": f"entry {i % 7} " * 80}
        if i % 50 == 3:
            doc = f"key {FAKE_KEY} in drawer {i}"
        if i % 70 == 5:
            meta["note"] = FAKE_KEY
        if i % 90 == 7:
            doc = None
        if i % 110 == 9:
            meta = sd.TOO_BIG
        if i % 130 == 11:
            doc = "a value that was [redacted assignment] here"
        yield f"w{i % 3}", OLD if i % 7 == 0 else NEW, doc, meta


def split(n=230):
    """Split drawers: clean ones, a key cut in two, a gap, one over the size cap, one chunk alone."""
    for i in range(n):
        p, w = f"p{i:04d}", f"w{i % 3}"
        if i % 40 == 1:
            docs = [(0, f"key {FAKE_KEY[:9]}"), (1, f"{FAKE_KEY[9:]} end")]
        elif i % 40 == 2:
            docs = [(0, "one"), (1, "two"), (4, "five"), (5, "six")]
        elif i % 40 == 3:
            docs = [(0, sd.TOO_BIG), (1, sd.TOO_BIG)]
        elif i % 40 == 4:
            docs = [(0, "alone")]
        else:
            docs = [(0, f"part {i} "), (1, "and the rest"), (2, None)]
        for idx, doc in docs:
            yield p, idx, w, OLD if i % 3 == 0 else NEW, doc


class Base(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("MEMPALACE_", "XDG_", "PALACE_"))}
        p = mock.patch.dict(os.environ, {**env, "HOME": home.name}, clear=True)
        p.start()
        self.addCleanup(p.stop)
        from mempalace import redact as redactor

        self.redactor = redactor
        self.real = redactor.redact
        self.names = sd.credential_key(redactor)
        self.addCleanup(lambda: self.assertEqual(multiprocessing.active_children(), []))

    def workers(self, count=3, redact=None):
        """Workers with the real rules (or ``redact`` for a drawer's text)."""
        w = sd.Workers(count, sd.judges(redact or self.real, self.redactor.redact_metadatas, self.names))
        self.addCleanup(w.close)
        return w

    def window(self, source, workers=None, redact=None, **kw):
        progress = sd.WindowProgress()
        out = sd.scan_window(
            source, redact or self.real, LOADED, redact_metadatas=self.redactor.redact_metadatas, names=self.names,
            progress=progress, workers=workers, **kw,
        )  # fmt: skip
        return (*out, progress.late, progress.judged)

    def split(self, source, workers=None, redact=None, **kw):
        raw, older = sd.collections.Counter(), sd.collections.Counter()
        return sd.scan_split_drawers(source, redact or self.real, LOADED, raw, older, workers=workers, **kw), raw, older

    @staticmethod
    def never(*_a, **_k):
        raise AssertionError("judged in the parent")


class SameAnswer(Base):
    def test_the_window_scan_gives_what_one_process_gives(self):
        alone = self.window(rows())
        raw, older, unhashed, n, late, _judged = alone
        self.assertEqual((n, late), (950, False))
        self.assertTrue(unhashed and older)  # control: every kind of row is in the window
        kinds = {kind for _w, kind in raw}
        self.assertLessEqual({"aws", "other_metadata.aws", sd.UNSCANNED}, kinds)
        self.assertEqual(self.window(rows(), self.workers(), redact=self.never), alone)

    def test_the_split_pass_gives_what_one_process_gives(self):
        alone = self.split(split())
        (drawers, joined, unjoined), raw, older = alone
        self.assertTrue(drawers and joined and older)
        self.assertLessEqual({"gap", "too_big", "lone"}, set(unjoined))
        self.assertIn("straddle.aws", {kind for _w, kind in raw})
        self.assertEqual(self.split(split(), self.workers(), redact=self.never), alone)

    def test_one_set_of_workers_serves_both_passes(self):
        w = self.workers()
        self.assertEqual(self.window(rows(), w), self.window(rows()))
        self.assertEqual(self.split(split(), w), self.split(split()))

    def test_no_drawers_is_no_work(self):
        w = self.workers()
        self.assertEqual(self.window(iter(()), w)[3], 0)
        self.assertEqual(self.split(iter(()), w)[0], (0, 0, {}))


class Pages(Base):
    def test_a_page_is_bounded_in_jobs_and_in_characters(self):
        small = [("k", ("x",))] * (2 * sd.PAGE_JOBS + 1)
        self.assertEqual([len(p) for p in sd._pages(small)], [sd.PAGE_JOBS, sd.PAGE_JOBS, 1])
        large = [("k", ("x" * sd.PAGE_CHARS, None))] * 3
        self.assertEqual([len(p) for p in sd._pages(large)], [1, 1, 1])
        runs = [("k", ([["x" * sd.PAGE_CHARS, "y"]], None))] * 2
        self.assertEqual([len(p) for p in sd._pages(runs)], [1, 1])

    def test_the_stream_is_read_no_further_than_the_workers_can_take(self):
        """Memory holds a page for each worker and the one being filled, never the window."""
        read = 0

        def source():
            nonlocal read
            for i in range(5000):
                read += 1
                yield "w", NEW, "clean", None

        def slow(text):
            time.sleep(30)
            return text

        self.window(source(), self.workers(2, slow), deadline=time.monotonic() + 0.5)
        self.assertLessEqual(read, 3 * sd.PAGE_JOBS + 1)


class Broken(Base):
    def breaks(self, how):
        def redact(text):
            if MARK in text:
                how()
            return self.real(text)

        return redact

    def test_a_worker_that_dies_ends_the_run(self):
        for where in (0, 500, 949):  # the first page, one in the middle, the last
            source = [("w", NEW, MARK if i == where else "clean", None) for i in range(950)]
            with self.subTest(where=where), self.assertRaises(sd.WorkerFailed):
                self.window(iter(source), self.workers(3, self.breaks(lambda: os._exit(1))))

    def test_a_worker_that_dies_in_the_split_pass_ends_the_run(self):
        source = [("p", 0, "w", NEW, "a"), ("p", 1, "w", NEW, MARK)]
        with self.assertRaises(sd.WorkerFailed):
            self.split(iter(source), self.workers(2, self.breaks(lambda: os._exit(1))))

    def test_a_worker_dead_before_its_page_ends_the_run(self):
        w = self.workers(1)
        w.procs[0].kill()
        w.procs[0].join()
        with self.assertRaises(sd.WorkerFailed):
            self.window(rows(), w)

    def test_a_worker_that_raises_ends_the_run_and_its_text_is_not_said(self):
        def how():
            raise ValueError(f"near {FAKE_KEY}")

        with self.assertRaises(sd.WorkerFailed) as got:
            self.window(iter([("w", NEW, MARK, None)]), self.workers(2, self.breaks(how)))
        self.assertIn("ValueError", str(got.exception))
        self.assertNotIn(FAKE_KEY, str(got.exception))


class NotStarted(Base):
    def test_a_worker_that_cannot_start_leaves_none_behind(self):
        """The third of three fails to start: the two before it are killed and joined, and every pipe end is closed."""
        ctx, ends, procs = multiprocessing.get_context("fork"), [], []

        class Ctx:
            @staticmethod
            def Pipe():
                ends.extend(ctx.Pipe())
                return ends[-2:]

            @staticmethod
            def Process(**kw):
                procs.append(ctx.Process(**kw))
                if len(procs) == 3:
                    procs[-1].start = mock.Mock(side_effect=OSError("no more processes"))
                return procs[-1]

        with mock.patch.object(sd.multiprocessing, "get_context", return_value=Ctx), self.assertRaises(OSError):
            sd.Workers(3, {})
        self.assertEqual(multiprocessing.active_children(), [])
        self.assertEqual([p.exitcode is not None for p in procs], [True, True, False])
        self.assertEqual([end.closed for end in ends], [True] * 6)


class Deadline(Base):
    """A page still out at the deadline is not judged: not counted, not waited for."""

    def stuck(self, text):
        if MARK in text:
            time.sleep(60)
        return self.real(text)

    def test_the_window_stops_at_the_deadline_and_counts_only_answers(self):
        page = sd.PAGE_JOBS
        source = [("w1", NEW, "clean", None)] * page + [("w2", NEW, "clean", None)] * (page - 1) + [("w2", NEW, MARK, None)]
        start = time.monotonic()
        *_hits, n, late, judged = self.window(iter(source), self.workers(2, self.stuck), deadline=start + 2)
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual((n, late, dict(judged)), (page, True, {"w1": page}))

    def test_the_split_pass_counts_what_it_did_not_judge(self):
        page = sd.PAGE_JOBS
        docs = ["clean"] * page + [MARK] * page
        source = [(f"p{i:04d}", k, "w", NEW, d) for i, d in enumerate(docs) for k in (0, 1)]
        start = time.monotonic()
        (drawers, joined, unjoined), *_ = self.split(iter(source), self.workers(2, self.stuck), deadline=start + 2)
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual((drawers, joined, dict(unjoined)), (page, page, {"out_of_time": page}))

    def test_a_split_stream_not_read_to_its_end_is_said(self):
        source = [(f"p{i:04d}", k, "w", NEW, MARK) for i in range(20 * sd.PAGE_JOBS) for k in (0, 1)]
        (drawers, joined, unjoined), *_ = self.split(
            iter(source), self.workers(2, self.stuck), deadline=time.monotonic() + 1
        )
        self.assertEqual((drawers, joined, unjoined[sd.SPLIT_UNREAD]), (0, 0, 1))
        self.assertGreater(unjoined["out_of_time"], 0)


def no_clock(line):
    """The line without the minute its window starts at: two runs compared may stand on either side of a minute."""
    out, n = re.subn(r"\bfiled since \w{3} \d\d:\d\d\b", "filed since <then>", line)
    if not n:
        raise AssertionError(f"no window in the line: {line}")
    return out


class Body(Base):
    """body() with its workers, over a stub database."""

    def line(self, window, chunks=(), count=None, redact=None, seen=None, others=0):
        """The line body() writes. ``others``: the live threads it is told of (this test process may hold some that
        an earlier test left), None for the real count."""

        class Cur:
            rows = ()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def fetchall(self):
                return []

            def execute(self, sql, params=None):
                if "parent_drawer_id" in sql:
                    self.rows = [(*r[:4], None if r[4] is sd.TOO_BIG else r[4], r[4] is sd.TOO_BIG) for r in chunks]
                elif "mempalace_private_drawers" in sql:
                    self.rows = ()
                elif "document" in sql:
                    self.rows = [
                        (w, s, d, None if m is sd.TOO_BIG else m, m is sd.TOO_BIG, f"d{i:05d}")
                        for i, (w, s, d, m) in enumerate(window)
                    ]
                else:
                    self.rows = [r[:2] for r in window]
                return self

            def __iter__(self):
                return iter(self.rows)

        class Conn(Cur):
            def execute(self, sql, params=None):
                return Cur()

            def cursor(self, name=None):
                return Cur()

        def connect(*_a, **_k):
            if seen is not None:
                seen.append(len(multiprocessing.active_children()))
            return Conn()

        def daemon_sha():
            if seen is not None:
                seen.append(len(multiprocessing.active_children()))

        pg = type(sys)("psycopg")
        pg.connect = connect
        dsn = self.home / "env"
        dsn.write_text("MEMPALACE_POSTGRES_DSN=postgresql://u@h/db\n")
        buf = io.StringIO()
        with (
            mock.patch.dict(sys.modules, {"psycopg": pg}),
            mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(self.home), "PALACE_CHECKS_DSN_FILE": str(dsn)}),
            mock.patch.object(sd, "daemon_start", lambda: LOADED),
            mock.patch.object(sd, "daemon_redact_sha", daemon_sha),
            mock.patch.object(sd, "PROCESS_STARTED", time.monotonic()),
            mock.patch.object(sd, "WORKERS", sd.WORKERS if count is None else count),
            mock.patch.object(self.redactor, "redact", redact or self.real),
            mock.patch.object(sd, "_other_threads", sd._other_threads if others is None else lambda: others),
            contextlib.redirect_stdout(buf),
        ):
            self.assertEqual(sd.main(), 0)
        self.assertEqual(multiprocessing.active_children(), [])
        return buf.getvalue()

    def test_the_line_is_the_one_a_single_process_writes(self):
        window, chunks = list(rows()), list(split())
        alone = self.line(window, chunks, count=1)
        self.assertIn(" fail · ", alone)
        self.assertEqual(no_clock(self.line(window, chunks)), no_clock(alone))
        clean = [("w1", NEW, "clean", {"room": "code"})] * 5
        self.assertIn(" ok · ", self.line(clean))

    def test_the_workers_are_there_before_the_database_and_any_thread(self):
        """A fork copies an open connection, and a lock another thread holds: the daemon's /health is read on one."""
        seen, threads = [], []
        real = sd.Workers

        def made(*a):
            threads.append(threading.active_count())
            return real(*a)

        with mock.patch.object(sd, "Workers", made):
            self.line([("w1", NEW, "clean", None)], seen=seen)
        self.assertEqual(seen, [sd.WORKERS, sd.WORKERS])  # at the daemon's /health, and at connect()
        self.assertEqual(threads, [threading.active_count()])

    def test_another_live_thread_means_no_fork(self):
        """A lock that thread holds would stay locked in a worker: the run judges in this process, and says so."""
        window, chunks, done, err = list(rows()), list(split()), threading.Event(), io.StringIO()
        alone = self.line(window, chunks, count=1)
        thread = threading.Thread(target=done.wait, daemon=True)
        thread.start()
        try:
            with mock.patch.object(sd, "Workers", side_effect=AssertionError("forked")), contextlib.redirect_stderr(err):
                self.assertEqual(no_clock(self.line(window, chunks, others=None)), no_clock(alone))
        finally:
            done.set()
            thread.join()
        self.assertIn("judged in one process", err.getvalue())

    @unittest.skipUnless(HAVE_PSYCOPG, "psycopg 3 is not installed for this python, and the check imports it")
    def test_the_check_itself_has_one_thread_when_it_forks(self):
        """The control: the unit runs this file as a process of its own. If an import or the rules' load ever starts a
        thread, the workers are lost there, and the run is some three times slower: that must fail here."""
        code = (
            "import contextlib, secret_drawers as sd, psycopg\n"
            "from mempalace.redact import redact_metadatas\n"
            "with contextlib.suppress(Exception):\n"
            "    redact_metadatas(None)\n"
            "print(sd._other_threads())"
        )
        path = os.pathsep.join(filter(None, [str(CHECKS), os.environ.get("PYTHONPATH")]))
        got = subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "PYTHONPATH": path},
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual((got.returncode, got.stdout.strip()), (0, "0"), got.stderr)

    def test_a_dead_worker_fails_the_line(self):
        def redact(text):
            if MARK in text:
                os._exit(1)
            return self.real(text)

        out = self.line([("w1", NEW, "clean", None)] * 3 + [("w1", NEW, MARK, None)], redact=redact)
        self.assertIn("CHECK palace-secret-drawers fail · ", out)
        self.assertIn("a worker process died, so not every drawer was judged", out)

    def test_rules_that_cannot_load_still_name_the_reason(self):
        """12-04: after a reboot the line read "SecretPatternsUnavailable" for two hours; the vault was locked."""

        class SecretPatternsUnavailable(Exception):
            pass

        def locked(*_a, **_k):
            raise SecretPatternsUnavailable("made up")

        with (
            mock.patch.object(self.redactor, "redact_metadatas", locked),
            mock.patch("redact_needles.reason", lambda _text: "vault-locked-or-empty"),
        ):
            out = self.line([("w1", NEW, "clean", None)], redact=locked)
        self.assertIn(" fail · ", out)
        self.assertIn("SecretPatternsUnavailable (vault-locked-or-empty): unlock the vault", out)


if __name__ == "__main__":
    unittest.main()
