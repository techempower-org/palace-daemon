"""Flow b459078a: re-mine a transcript's tail after its session ends.

A session on another host mines its transcript on each Stop hook, but the daemon mines the copy that has
synced so far. Bytes that arrive after the last Stop were never queued again. The pass reads the daemon's
witness map, picks transcripts whose file no longer matches what their last mine read, and queues them
at the lowest priority for the drain. Every file here is built at runtime in a temp dir; no palace is
opened and no miner runs (the spawn is stubbed).
"""

import asyncio
import json
import os
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import main
import remine_tail

OLD = time.time() - 7200  # an mtime well past the quiet window


def _write(path, text, mtime=OLD):
    with open(path, "w") as f:
        f.write(text)
    os.utime(path, (mtime, mtime))


def _append(path, text, mtime=OLD):
    with open(path, "a") as f:
        f.write(text)
    os.utime(path, (mtime, mtime))


def _witness(path, **extra):
    st = os.stat(path)
    return {"size": st.st_size, "mtime": st.st_mtime, "ino": st.st_ino, "mined_at": OLD, **extra}


LINE = '{"type":"user","message":{"role":"user","content":"%s"}}\n'


class TestConfig(unittest.TestCase):
    def test_off_unless_switched_on(self):
        self.assertFalse(remine_tail.config_from_env({}).enabled)
        self.assertFalse(remine_tail.config_from_env({"PALACE_REMINE_TAIL": "yes"}).enabled)
        self.assertTrue(remine_tail.config_from_env({"PALACE_REMINE_TAIL": "1"}).enabled)

    def test_bad_values_fall_back_never_unbounded(self):
        for raw in ("inf", "nan", "lots", "-1"):
            with self.subTest(raw=raw):
                cfg = remine_tail.config_from_env(
                    {"PALACE_REMINE_MAX_FILES": raw, "PALACE_REMINE_MAX_BYTES": raw, "PALACE_REMINE_INTERVAL_S": raw}
                )
                self.assertTrue(1 <= cfg.max_files <= 5)
                self.assertTrue(1 <= cfg.max_bytes <= 256 * 1024 * 1024)
                self.assertGreaterEqual(cfg.interval_s, 60.0)

    def test_backoff_is_at_least_an_hour(self):
        self.assertEqual(remine_tail.Config(interval_s=600).backoff_s, 3600.0)
        self.assertEqual(remine_tail.Config(interval_s=7200).backoff_s, 21600.0)


class TestSelect(unittest.TestCase):
    """The pure selection: which keys a pass queues, and why the others wait."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = remine_tail.Config(enabled=True, quiet_s=1800, max_files=5, max_bytes=1 << 30, scan_s=5)
        self.ps = remine_tail.PassState()
        self.lookups = []

    def tearDown(self):
        self.tmp.cleanup()

    def _tx(self, name, text=LINE % "hello" * 3):
        path = os.path.join(self.tmp.name, name)
        _write(path, text)
        return path

    def _select(self, state, **kw):
        lookup_result = kw.pop("lookup_result", ("w", None))

        def lookup(path):
            self.lookups.append(path)
            return lookup_result

        kw.setdefault("problem", lambda p, m: None)
        kw.setdefault("over_cap", lambda p: False)
        wing_lookup = kw.pop("lookup", None) or lookup
        return remine_tail.select(state, self.cfg, self.ps, wing_lookup=wing_lookup, **kw)

    def test_a_grown_quiet_transcript_is_chosen_once_then_not_again(self):
        path = self._tx("a.jsonl")
        state = {f"{path}::convos": _witness(path, wing="proj")}
        targets, c = self._select(state)
        self.assertEqual(targets, [])  # unchanged: nothing to do
        _append(path, LINE % "the last turn")
        targets, c = self._select(state)
        self.assertEqual([(t.path, t.mode, t.wing) for t in targets], [(path, "convos", "proj")])
        self.assertEqual((c["stale"], c["queued"]), (1, 1))
        # The drain's successful mine writes a new witness: the next pass finds nothing.
        state[f"{path}::convos"] = _witness(path, wing="proj")
        targets, c = self._select(state)
        self.assertEqual((targets, c["stale"]), ([], 0))

    def test_a_file_still_being_written_is_left_to_its_hooks(self):
        path = self._tx("live.jsonl")
        state = {f"{path}::convos": _witness(path, wing="w")}
        _append(path, LINE % "x", mtime=time.time() - 60)
        targets, c = self._select(state)
        self.assertEqual(targets, [])
        self.assertEqual(c["skipped"]["quiet"], 1)

    def test_late_bytes_with_an_old_source_mtime_are_eligible_at_once(self):
        # Syncthing keeps the source host's mtime, so a tail that lands late already looks quiet.
        path = self._tx("late.jsonl")
        state = {f"{path}::convos": _witness(path, wing="w")}
        _append(path, LINE % "x", mtime=time.time() - 1900)
        targets, _ = self._select(state)
        self.assertEqual(len(targets), 1)

    def test_an_excluded_path_is_never_queued(self):
        path = self._tx("private.jsonl")
        state = {f"{path}::convos": _witness(path, wing="w")}
        _append(path, LINE % "x")
        for _ in range(3):
            targets, c = self._select(state, problem=lambda p, m: "refused by a rule added after the mine")
            self.assertEqual(targets, [])
        self.assertEqual(c["skipped"]["excluded"], 1)

    def test_a_symlink_is_never_queued(self):
        real = self._tx("real.jsonl")
        link = os.path.join(self.tmp.name, "link.jsonl")
        os.symlink(real, link)
        rec = _witness(real, wing="w")
        rec["size"] -= 1
        targets, c = self._select({f"{link}::convos": rec})
        self.assertEqual(targets, [])
        self.assertEqual(c["skipped"]["excluded"], 1)

    def test_over_the_miners_cap_is_skipped_and_counted(self):
        path = self._tx("huge.jsonl")
        state = {f"{path}::convos": _witness(path, wing="w")}
        _append(path, LINE % "x")
        targets, c = self._select(state, over_cap=lambda p: True)
        self.assertEqual((targets, c["skipped"]["over_cap"]), ([], 1))

    def test_a_missing_file_is_counted(self):
        path = self._tx("gone.jsonl")
        state = {f"{path}::convos": _witness(path, wing="w")}
        os.unlink(path)
        targets, c = self._select(state)
        self.assertEqual((targets, c["skipped"]["missing"]), ([], 1))

    def test_projects_and_unknown_modes_are_not_this_passes_business(self):
        path = self._tx("notes.md")
        rec = _witness(path, wing="w")
        rec["size"] += 5
        targets, c = self._select({f"{path}::projects": rec, "garbage": {}, f"{path}::bogus": rec})
        self.assertEqual((targets, c["scanned"]), ([], 0))

    def test_both_modes_are_queued_separately(self):
        path = self._tx("b.jsonl")
        state = {f"{path}::convos": _witness(path, wing="w"), f"{path}::session": _witness(path, wing="w")}
        _append(path, LINE % "x")
        targets, _ = self._select(state)
        self.assertEqual(sorted(t.mode for t in targets), ["convos", "session"])

    def test_shrink_and_replace_are_each_chosen_once(self):
        shrunk = self._tx("shrunk.jsonl", LINE % "one" * 10)
        replaced = self._tx("replaced.jsonl", LINE % "two" * 4)
        state = {
            f"{shrunk}::convos": _witness(shrunk, wing="w"),
            f"{replaced}::convos": _witness(replaced, wing="w"),
        }
        _write(shrunk, LINE % "one" * 2)
        before = os.stat(replaced)
        tmp = replaced + ".tmp"
        _write(tmp, LINE % "two" * 4, mtime=before.st_mtime)  # same size and mtime, new inode
        os.replace(tmp, replaced)
        self.assertNotEqual(os.stat(replaced).st_ino, before.st_ino)
        targets, _ = self._select(state)
        self.assertEqual(sorted(os.path.basename(t.path) for t in targets), ["replaced.jsonl", "shrunk.jsonl"])
        remine_tail.hold(self.ps, targets, self.cfg)
        targets, c = self._select(state)
        self.assertEqual((targets, c["skipped"]["backoff"]), ([], 2))

    def test_backoff_ends_when_the_file_changes_or_the_time_passes(self):
        path = self._tx("c.jsonl")
        state = {f"{path}::convos": _witness(path, wing="w")}
        _append(path, LINE % "x")
        now = [1000.0]
        targets, _ = self._select(state, clock=lambda: now[0])
        remine_tail.hold(self.ps, targets, self.cfg, clock=lambda: now[0])
        self.assertEqual(self._select(state, clock=lambda: now[0])[0], [])
        _append(path, LINE % "more")  # it grew again: no longer the file that was queued
        targets, _ = self._select(state, clock=lambda: now[0])
        self.assertEqual(len(targets), 1)
        remine_tail.hold(self.ps, targets, self.cfg, clock=lambda: now[0])
        self.assertEqual(self._select(state, clock=lambda: now[0])[0], [])
        now[0] += self.cfg.backoff_s + 1  # unchanged, but held long enough: try again
        self.assertEqual(len(self._select(state, clock=lambda: now[0])[0]), 1)

    def test_at_most_max_files_and_no_file_starves(self):
        state = {}
        for i in range(12):
            p = self._tx(f"f{i:02}.jsonl")
            state[f"{p}::convos"] = _witness(p, wing="w")
            _append(p, LINE % "x")
        seen = []
        for _ in range(3):
            targets, c = self._select(state)
            self.assertLessEqual(len(targets), 5)
            seen += [os.path.basename(t.path) for t in targets]
            remine_tail.hold(self.ps, targets, self.cfg)
        self.assertEqual(sorted(seen), [f"f{i:02}.jsonl" for i in range(12)])

    def test_the_byte_budget_holds_and_one_big_file_goes_alone(self):
        self.cfg = remine_tail.Config(enabled=True, quiet_s=1800, max_files=5, max_bytes=1000, scan_s=5)
        small = [self._tx(f"s{i}.jsonl", "x" * 300 + "\n") for i in range(4)]
        big = self._tx("z-big.jsonl", "y" * 5000 + "\n")
        state = {}
        for p in small + [big]:
            state[f"{p}::convos"] = _witness(p, wing="w")
            _append(p, "\n")
        targets, _ = self._select(state)
        self.assertEqual(len(targets), 3)  # 3 x 302 bytes fit in 1000; the fourth does not
        self.assertLessEqual(sum(t.size for t in targets), 1000)
        remine_tail.hold(self.ps, targets, self.cfg)
        targets, _ = self._select(state)
        self.assertEqual([os.path.basename(t.path) for t in targets], ["s3.jsonl"])
        remine_tail.hold(self.ps, targets, self.cfg)
        targets, _ = self._select(state)
        self.assertEqual([os.path.basename(t.path) for t in targets], ["z-big.jsonl"])

    def test_the_scan_stops_at_its_time_budget_and_resumes_there(self):
        state = {}
        for i in range(6):
            p = self._tx(f"t{i}.jsonl")
            state[f"{p}::convos"] = _witness(p, wing="w")
            _append(p, LINE % "x")
        ticks = iter(range(1000))
        self.cfg = remine_tail.Config(enabled=True, quiet_s=1800, max_files=50, max_bytes=1 << 30, scan_s=3.5)
        targets, c = self._select(state, clock=lambda: float(next(ticks)))
        first = [os.path.basename(t.path) for t in targets]
        self.assertLess(len(first), 6)
        self.assertIsNotNone(self.ps.resume_at)
        remine_tail.hold(self.ps, targets, self.cfg)
        ticks = iter(range(1000))
        targets, _ = self._select(state, clock=lambda: float(next(ticks)))
        self.assertTrue(set(os.path.basename(t.path) for t in targets).isdisjoint(first))

    def test_a_legacy_witness_takes_its_wing_from_its_drawers_each_pass(self):
        path = self._tx("legacy.jsonl")
        rec = _witness(path)  # no wing: written before the drain recorded one
        state = {f"{path}::convos": rec}
        _append(path, LINE % "x")
        targets, _ = self._select(state, lookup_result=("from_drawers", None))
        self.assertEqual([t.wing for t in targets], ["from_drawers"])
        self._select(state)
        self.assertEqual(len(self.lookups), 2)  # never cached (CodeRabbit on pd#403: a cached answer goes stale)

    def test_an_ambiguous_or_missing_wing_is_counted_never_guessed(self):
        for result, reason in ((None, "wing_ambiguous"), (None, "no_wing")):
            with self.subTest(reason=reason):
                self.ps = remine_tail.PassState()
                path = self._tx(f"{reason}.jsonl")
                state = {f"{path}::convos": _witness(path)}
                _append(path, LINE % "x")
                targets, c = self._select(state, lookup=lambda p, r=reason: (None, r))
                self.assertEqual((targets, c["skipped"][reason]), ([], 1))


class _DrainFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.queue = os.path.join(self.tmp.name, "pending-mines.jsonl")
        self.src = os.path.join(self.tmp.name, "session.jsonl")
        _write(self.src, LINE % "first" * 5)
        self.spawned = []
        self._patches = [
            patch.dict(os.environ, {"PALACE_MINE_MIN_INTERVAL_S": "1800"}),
            patch.object(main, "_pending_mines_path", return_value=self.queue),
            patch.object(main, "_mine_disk_floor_problem", return_value=None),
            patch.object(main, "_mine_pause_problem", return_value=None),
            patch.object(main, "_kick_mine_drain", MagicMock()),
            patch.object(main, "_LOCK_REQUEUE_DELAY_S", 0),
            patch.object(main, "_REMINE_STATE", remine_tail.PassState()),
            patch.object(main, "_mine_drain_task", None),
        ]
        for p in self._patches:
            p.start()
        main._deferral_logged_at.clear()
        self.cfg = remine_tail.Config(enabled=True, quiet_s=1800, max_files=5, max_bytes=1 << 30, scan_s=5)

    async def asyncTearDown(self):
        for p in self._patches:
            p.stop()
        self.tmp.cleanup()

    async def _spawn(self, *args, **kwargs):
        self.spawned.append(list(args))
        proc = MagicMock()
        proc.communicate = AsyncMock(return_value=(b"", b""))
        proc.wait = AsyncMock(return_value=0)
        proc.returncode = 0
        proc.pid = 4242
        return proc

    async def _drain(self):
        with patch("asyncio.create_subprocess_exec", side_effect=self._spawn):
            await main._drain_pending_mines()

    def _entries(self):
        if not os.path.exists(self.queue):
            return []
        with open(self.queue) as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def _mined(self, path):
        return [a for a in self.spawned if path in a]

    async def _hook_mine(self, wing="proj", **extra):
        """The session's last Stop hook: queue it and let the drain mine the copy as it is."""
        with patch.object(main, "_translate_client_path", side_effect=lambda p: p):
            await main._enqueue_pending_mine({"dir": self.src, "wing": wing, "mode": "convos", **extra})
            await self._drain()
        rec = main._load_mined_state()[main._mined_state_key(self.src, "convos")]
        rec["mined_at"] = OLD  # long enough ago for the cooldown
        state = main._load_mined_state()
        state[main._mined_state_key(self.src, "convos")] = rec
        main._save_mined_state(state)


class TestThroughTheDrain(_DrainFixture):
    async def test_the_tail_that_arrived_after_the_last_hook_is_mined_once(self):
        await self._hook_mine()
        self.assertEqual(len(self._mined(self.src)), 1)
        _append(self.src, LINE % "the conclusion, synced after the last Stop")

        status = await main._remine_pass(self.cfg)
        self.assertEqual(status["queued"], 1)
        [entry] = self._entries()
        self.assertEqual(entry["origin"], "remine")
        self.assertEqual(entry["payload"], {"dir": self.src, "wing": "proj", "mode": "convos"})
        await self._drain()
        self.assertEqual(len(self._mined(self.src)), 2)
        cmd = self._mined(self.src)[-1]
        self.assertEqual(cmd[cmd.index("--wing") + 1], "proj")

        # The witness now matches the file: the next pass queues nothing and nothing more is mined.
        status = await main._remine_pass(self.cfg)
        self.assertEqual((status["queued"], status["stale"]), (0, 0))
        await self._drain()
        self.assertEqual(len(self._mined(self.src)), 2)

    async def test_the_witness_records_what_was_asked_and_the_inode(self):
        await self._hook_mine(extract="exchange", tunnels=False)
        rec = main._load_mined_state()[main._mined_state_key(self.src, "convos")]
        self.assertEqual(
            (rec["wing"], rec["extract"], rec["tunnels"], rec["ino"]),
            ("proj", "exchange", False, os.stat(self.src).st_ino),
        )
        _append(self.src, LINE % "tail")
        await main._remine_pass(self.cfg)
        [entry] = self._entries()
        self.assertEqual(entry["payload"]["extract"], "exchange")
        self.assertIs(entry["payload"]["tunnels"], False)

    async def test_an_excluded_path_is_never_queued(self):
        await self._hook_mine()
        _append(self.src, LINE % "tail")
        with patch.object(main, "_mineable_path_problem", return_value="a rule added after the mine"):
            status = await main._remine_pass(self.cfg)
        self.assertEqual((status["queued"], status["skipped"]["excluded"]), (0, 1))
        self.assertEqual(self._entries(), [])

    async def test_the_hook_gates_apply_at_queue_time(self):
        tiny = os.path.join(self.tmp.name, "tiny.jsonl")
        _write(tiny, "{}\n")
        text = os.path.join(self.tmp.name, "notes.txt")
        _write(text, "x" * 500)
        for path in (tiny, text, "relative.jsonl", os.path.join(self.tmp.name, "..", "up.jsonl")):
            with self.subTest(path=os.path.basename(path)):
                self.assertIsNotNone(main._remine_path_problem(path, "convos"))
        self.assertIsNone(main._remine_path_problem(self.src, "convos"))

    async def test_it_never_runs_while_hook_mines_are_queued(self):
        await self._hook_mine()
        _append(self.src, LINE % "tail")
        await main._enqueue_pending_mine({"dir": self.src, "wing": "proj", "mode": "convos"})
        status = await main._remine_pass(self.cfg)
        self.assertEqual(status["skipped_reason"], "queue busy")
        self.assertEqual([e.get("origin") for e in self._entries()], [None])

    async def test_it_never_runs_while_the_drain_is_running(self):
        await self._hook_mine()
        _append(self.src, LINE % "tail")
        running = asyncio.get_running_loop().create_future()
        with patch.object(main, "_mine_drain_task", running):
            status = await main._remine_pass(self.cfg)
        running.cancel()
        self.assertEqual(status["skipped_reason"], "queue busy")
        self.assertEqual(self._entries(), [])

    async def test_the_cooldown_still_applies(self):
        await self._hook_mine()
        state = main._load_mined_state()
        state[main._mined_state_key(self.src, "convos")]["mined_at"] = time.time() - 60
        main._save_mined_state(state)
        _append(self.src, LINE % "tail")
        await main._remine_pass(self.cfg)
        await self._drain()
        self.assertEqual(len(self._mined(self.src)), 1)  # deferred, not mined
        self.assertEqual([e.get("origin") for e in self._entries()], ["remine"])  # requeued, not dropped

    async def test_pause_switches_skip_the_whole_pass(self):
        await self._hook_mine()
        _append(self.src, LINE % "tail")
        with patch.object(main, "_mine_pause_problem", return_value="bench-active.lock present"):
            status = await main._remine_pass(self.cfg)
        self.assertTrue(status["skipped_reason"].startswith("paused"))
        self.assertEqual(self._entries(), [])

    async def test_its_entries_run_after_hook_entries(self):
        self.assertEqual(main._drain_entry_priority({"origin": "remine", "payload": {"mode": "convos"}}), 3)
        self.assertEqual(main._drain_entry_priority({"payload": {"mode": "convos"}}), 2)
        self.assertEqual(
            main._drain_entry_priority({"origin": "remine", "drain_deferrals": 5, "payload": {}}), 0
        )

    async def test_its_path_is_not_translated_again(self):
        await self._hook_mine()
        _append(self.src, LINE % "tail")
        await main._remine_pass(self.cfg)
        with patch.object(main, "_translate_client_path", side_effect=lambda p: "/elsewhere" + p):
            await self._drain()
        self.assertEqual(len(self._mined(self.src)), 2)

    async def test_a_replaced_file_is_not_skipped_as_unchanged(self):
        # The inode is part of the unchanged check only while the pass is on (Oracle r1 M1 on pd#403).
        env = patch.dict(os.environ, {"PALACE_REMINE_TAIL": "1"})
        env.start()
        self.addCleanup(env.stop)
        await self._hook_mine()
        st = os.stat(self.src)
        tmp = self.src + ".new"
        with open(self.src) as f:
            body = f.read()
        _write(tmp, body, mtime=st.st_mtime)
        os.replace(tmp, self.src)
        status = await main._remine_pass(self.cfg)
        self.assertEqual(status["queued"], 1)
        await self._drain()
        self.assertEqual(len(self._mined(self.src)), 2)

    async def test_off_starts_no_task_and_on_starts_one(self):
        with patch.dict(os.environ, {"PALACE_REMINE_TAIL": ""}):
            self.assertIsNone(main._start_remine_task())
        with patch.dict(os.environ, {"PALACE_REMINE_TAIL": "1"}):
            task = main._start_remine_task()
        self.assertIsNotNone(task)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_status_reports_the_last_pass(self):
        await self._hook_mine()
        _append(self.src, LINE % "tail")
        await main._remine_pass(self.cfg)
        with patch.object(main, "_check_auth", return_value=None):
            body = await main.mine_status(x_api_key=None)
        self.assertEqual(body["remine"]["queued"], 1)
        self.assertNotIn(self.src, json.dumps(body["remine"]))


if __name__ == "__main__":
    unittest.main()
