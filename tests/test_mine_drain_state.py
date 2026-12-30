"""GET /mine/drain-state: the drain's state for ONE source path (Flow 26367afd; pd#437 r1 #3, CodeRabbit on 1f3745ff).

scripts/mine_share.py records a copy the daemon answered 202 (queued for its drain). When that share file goes away,
the sweep must know whether the drain still owes the copy, filed it, or dropped it, instead of guessing from the
file's absence. The answer for one path and mode:

  - ``active``: a line in ``.processing`` (the claimed batch, including the mine in flight);
  - ``pending``: a line on the live queue, or one the running pass owes back to it (held in memory until the pass
    ends);
  - ``done``: none of those, and a successful mine of it on record (the mined-state witness);
  - ``dropped``: none of those: the drain owes it nothing (a failed mine's line is quarantined, a gone file's line
    is skipped without a trace, and a path never queued reads the same);
  - ``unknown``: a queue file that is there could not be read, so its lines cannot be ruled out (#344 r4: an
    unreadable queue is never an empty one).

``drawers`` is the count filed under that exact daemon-side path (the drain files them there), ``null`` when the
daemon has no postgres backend or the count failed. The path is translated as the drain translates a queue line's
``dir``, so the read and the write agree (CLAUDE.md, write/read symmetry).

Run with::

    python -m unittest tests.test_mine_drain_state -v
"""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from fastapi import HTTPException  # noqa: E402

import main  # noqa: E402


def _line(path, mode="convos", wing="w", **extra):
    return json.dumps({"payload": {"dir": path, "wing": wing, "mode": mode}, "enqueued_at": "2026-12-28T00:00:00",
                       **extra}) + "\n"


class _Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.queue = os.path.join(self.tmp.name, "pending-mines.jsonl")
        self.translate = lambda p: p
        for p in (patch.object(main, "_pending_mines_path", return_value=self.queue),
                  patch.object(main, "_translate_client_path", side_effect=lambda p: self.translate(p)),
                  patch.object(main, "_postgres_dsn", return_value=None),
                  patch.object(main, "_LOCK_REQUEUE_DELAY_S", 0),
                  patch.dict(os.environ, {"PALACE_API_KEY": ""})):
            p.start()
            self.addCleanup(p.stop)
        main._DRAIN_PASS_LINES.clear()

    def write(self, path, *lines):
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(lines)

    def witness(self, key, **rec):
        with open(main._mined_state_path(), "w", encoding="utf-8") as f:
            json.dump({key: {"size": 1, "mtime": 1.0, **rec}}, f)

    async def ask(self, path, mode="convos", key=None):
        return await main.mine_drain_state(path=path, mode=mode, x_api_key=key)


class TestTheStates(_Base):
    async def test_a_line_on_the_live_queue_is_pending(self):
        self.write(self.queue, _line("/s/a.jsonl"))
        self.assertEqual(await self.ask("/s/a.jsonl"), {"state": "pending", "drawers": None})

    async def test_a_line_in_processing_is_active_and_wins_over_the_live_queue(self):
        self.write(self.queue + ".processing", _line("/s/a.jsonl"))
        self.assertEqual((await self.ask("/s/a.jsonl"))["state"], "active")
        self.write(self.queue, _line("/s/a.jsonl"))
        self.assertEqual((await self.ask("/s/a.jsonl"))["state"], "active")

    async def test_a_mine_on_record_is_done(self):
        self.witness("/s/a.jsonl::convos", mined_at=time.time())
        self.assertEqual((await self.ask("/s/a.jsonl"))["state"], "done")

    async def test_a_witness_with_no_mine_time_is_not_done(self):
        for at in (None, "yesterday", True):
            with self.subTest(at=at):
                self.witness("/s/a.jsonl::convos", mined_at=at)
                self.assertEqual((await self.ask("/s/a.jsonl"))["state"], "dropped")

    async def test_no_trace_is_dropped(self):
        self.assertEqual((await self.ask("/s/a.jsonl"))["state"], "dropped")

    async def test_another_path_or_mode_is_not_this_one(self):
        self.write(self.queue, _line("/s/a.jsonl"), _line("/s/b.jsonl", mode="projects"))
        self.witness("/s/c.jsonl::projects", mined_at=time.time())
        self.assertEqual((await self.ask("/s/a.jsonl", mode="projects"))["state"], "dropped")
        self.assertEqual((await self.ask("/s/b.jsonl"))["state"], "dropped")
        self.assertEqual((await self.ask("/s/b.jsonl", mode="projects"))["state"], "pending")
        self.assertEqual((await self.ask("/s/c.jsonl"))["state"], "dropped")
        self.assertEqual((await self.ask("/s/a"))["state"], "dropped")

    async def test_a_line_without_a_mode_is_a_convos_line(self):
        self.write(self.queue, json.dumps({"payload": {"dir": "/s/a.jsonl", "wing": "w"}}) + "\n")
        self.assertEqual((await self.ask("/s/a.jsonl"))["state"], "pending")

    async def test_lines_that_are_not_entries_are_passed_over(self):
        self.write(self.queue, "not json\n", "42\n", "[]\n", '{"payload": "x"}\n', '{"payload": {"dir": 7}}\n',
                   "[" * 100000 + "\n", _line("/s/a.jsonl"))
        self.assertEqual((await self.ask("/s/a.jsonl"))["state"], "pending")
        self.assertEqual((await self.ask("/s/b.jsonl"))["state"], "dropped")

    async def test_a_queue_file_that_cannot_be_read_is_unknown_never_dropped(self):
        for name in ("", ".processing"):
            with self.subTest(file=name or "live"):
                os.mkdir(self.queue + name)  # there, and not readable as a file
                try:
                    self.assertEqual((await self.ask("/s/a.jsonl"))["state"], "unknown")
                    self.witness("/s/a.jsonl::convos", mined_at=time.time())
                    self.assertEqual((await self.ask("/s/a.jsonl"))["state"], "unknown")
                finally:
                    os.rmdir(self.queue + name)
                    os.remove(main._mined_state_path())

    async def test_a_line_found_in_the_other_file_still_counts_when_one_cannot_be_read(self):
        os.mkdir(self.queue + ".processing")
        self.addCleanup(os.rmdir, self.queue + ".processing")
        self.write(self.queue, _line("/s/a.jsonl"))
        self.assertEqual((await self.ask("/s/a.jsonl"))["state"], "pending")


class TestThePathIsReadAsTheDrainReadsIt(_Base):
    async def test_a_client_path_is_translated_on_both_sides(self):
        self.translate = lambda p: p.replace("/client/", "/srv/")
        self.write(self.queue, _line("/client/a.jsonl"))
        self.witness("/srv/b.jsonl::convos", mined_at=time.time())
        self.assertEqual((await self.ask("/client/a.jsonl"))["state"], "pending")
        self.assertEqual((await self.ask("/srv/a.jsonl"))["state"], "pending")
        self.assertEqual((await self.ask("/client/b.jsonl"))["state"], "done")

    async def test_a_remine_line_already_holds_the_daemon_side_path(self):
        self.translate = lambda p: p.replace("/client/", "/srv/")
        self.write(self.queue, _line("/client/z.jsonl", origin=main._REMINE_ORIGIN))
        self.assertEqual((await self.ask("/client/z.jsonl"))["state"], "dropped")  # read as /srv/z.jsonl: not it
        self.write(self.queue, _line("/srv/z.jsonl", origin=main._REMINE_ORIGIN))
        self.assertEqual((await self.ask("/client/z.jsonl"))["state"], "pending")

    async def test_drawers_are_counted_at_the_daemon_side_path(self):
        self.translate = lambda p: p.replace("/client/", "/srv/")
        seen = []

        def count(path, connect):
            seen.append(path)
            return 4

        with patch.object(main, "_postgres_dsn", return_value="dsn"), \
                patch.object(main._instruments, "drawer_count", side_effect=count):
            out = await self.ask("/client/a.jsonl")
        self.assertEqual(out, {"state": "dropped", "drawers": 4})
        self.assertEqual(seen, ["/srv/a.jsonl"])

    async def test_a_count_that_fails_is_null_not_an_error(self):
        with patch.object(main, "_postgres_dsn", return_value="dsn"), \
                patch.object(main._instruments, "drawer_count", side_effect=RuntimeError("down")), \
                self.assertLogs(main._log, "WARNING") as logs:
            out = await self.ask("/s/a.jsonl")
        self.assertEqual(out, {"state": "dropped", "drawers": None})
        self.assertIn("RuntimeError", "\n".join(logs.output))


class TestTheInput(_Base):
    async def test_a_path_that_is_not_absolute_or_climbs_is_refused(self):
        for bad in ("s/a.jsonl", "/s/../a.jsonl", ""):
            with self.subTest(path=bad), self.assertRaises(HTTPException) as cm:
                await self.ask(bad)
            self.assertEqual(cm.exception.status_code, 422)

    async def test_a_mode_the_drain_does_not_run_is_refused(self):
        with self.assertRaises(HTTPException) as cm:
            await self.ask("/s/a.jsonl", mode="everything")
        self.assertEqual(cm.exception.status_code, 422)

    async def test_auth_comes_first(self):
        with patch.dict(os.environ, {"PALACE_API_KEY": "k" * 20}):
            for path in ("/s/a.jsonl", "relative"):
                with self.subTest(path=path), self.assertRaises(HTTPException) as cm:
                    await self.ask(path, key="wrong")
                self.assertEqual(cm.exception.status_code, 401)

    async def test_over_http_a_request_with_no_path_is_refused_by_auth_first(self):
        """CodeRabbit 5087713630 on pd#495: with ``path`` required in the signature, FastAPI answered 422 before
        _check_auth ran. Through the app's routing: no key and no path is 401; the right key and no path is 422."""
        from fastapi.testclient import TestClient

        key = "test-only-" + "k" * 24
        with patch.dict(os.environ, {"PALACE_API_KEY": key}):
            client = TestClient(main.app)
            self.assertEqual(client.get("/mine/drain-state").status_code, 401)
            self.assertEqual(client.get("/mine/drain-state", params={"mode": "convos"}).status_code, 401)
            self.assertEqual(client.get("/mine/drain-state", headers={"x-api-key": "wrong"}).status_code, 401)
            r = client.get("/mine/drain-state", headers={"x-api-key": key})
            self.assertEqual(r.status_code, 422, r.text)
            self.assertIn("path must be absolute", r.text)


class TestWhileAPassRuns(_Base):
    """The pass moves a line from ``.processing`` to memory at each boundary and writes it out at the pass's end;
    meanwhile the route must still find it."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.src = os.path.join(self.tmp.name, "s1.jsonl")
        with open(self.src, "w", encoding="utf-8") as f:
            f.write('{"type": "user"}\n')
        await main._enqueue_pending_mine({"dir": self.src, "wing": "w", "mode": "convos"})
        self.during = []

    def spawn(self, rc, stderr=b""):
        async def _spawn(*args, **kwargs):
            self.during.append(main._drain_state_for(self.src, "convos"))
            proc = MagicMock()
            proc.communicate = AsyncMock(return_value=(b"", stderr))
            proc.returncode = rc
            return proc
        return patch("asyncio.create_subprocess_exec", side_effect=_spawn)

    def at_pass_end(self):
        real = main._drain_write_pass_lines

        def wrapped(*a, **k):
            self.during.append(main._drain_state_for(self.src, "convos"))
            return real(*a, **k)
        return patch.object(main, "_drain_write_pass_lines", side_effect=wrapped)

    async def test_the_mine_in_flight_is_active_then_done(self):
        with self.spawn(0):
            await main._drain_pending_mines()
        self.assertEqual(self.during, ["active"])
        self.assertEqual((await self.ask(self.src))["state"], "done")
        self.assertEqual(main._DRAIN_PASS_LINES, {})

    async def test_a_line_owed_back_to_the_queue_is_pending_before_it_is_written(self):
        with self.spawn(1, b"mempalace: palace /p is held by PID 42 (mine)"), self.at_pass_end():
            await main._drain_pending_mines()
        self.assertEqual(self.during, ["active", "pending"])
        self.assertEqual((await self.ask(self.src))["state"], "pending")
        self.assertEqual(main._DRAIN_PASS_LINES, {})

    async def test_a_failed_mine_is_dropped_before_and_after_its_quarantine(self):
        with self.spawn(2, b"boom"), self.at_pass_end():
            await main._drain_pending_mines()
        self.assertEqual(self.during, ["active", "dropped"])
        self.assertEqual((await self.ask(self.src))["state"], "dropped")

    async def test_a_gone_file_is_dropped_by_the_drain_and_reads_dropped(self):
        os.remove(self.src)
        with self.spawn(0):
            await main._drain_pending_mines()
        self.assertEqual(self.during, [], "a gone file was mined")
        self.assertEqual((await self.ask(self.src))["state"], "dropped")


if __name__ == "__main__":
    unittest.main()
