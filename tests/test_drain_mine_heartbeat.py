"""A running drain mine is observable (techempower-org/mempalace#548).

On 2026-09-18 a drainer-spawned transcript mine waited 11 h 26 m at ~0 % CPU
and left no log line anywhere, because the drainer only awaited communicate().
These tests drive `_communicate_with_heartbeat` with a REAL subprocess and a
heartbeat and budget shrunk to fractions of a second. They check that it:

- returns the same (stdout, stderr) as communicate(),
- logs a heartbeat naming the target with a CPU delta while the mine runs,
- warns once, and only once, past the wall-clock budget, and never kills,
- reports the live mine in the shared state that /mine/status serves,
  then clears it.
"""
import asyncio
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

import main


def _spawn(code):
    return asyncio.create_subprocess_exec(
        sys.executable, "-c", code,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )


class DrainMineHeartbeat(unittest.TestCase):
    def run_with_env(self, code, beat, budget, observe=None):
        env = {"MEMPALACE_DRAIN_HEARTBEAT_S": str(beat), "MEMPALACE_DRAIN_MINE_BUDGET_S": str(budget)}

        async def go():
            proc = await _spawn(code)
            seen = {}
            if observe:
                async def peek():
                    await asyncio.sleep(observe)
                    seen.update(dict(main._ACTIVE_MINE_STATE))
                peeker = asyncio.ensure_future(peek())
            result = await main._communicate_with_heartbeat(proc, "/t/target.jsonl")
            if observe:
                await peeker
            return proc, result, seen

        with patch.dict(os.environ, env), self.assertLogs(main._log.name, level="INFO") as logs:
            proc, result, seen = asyncio.run(go())
        return proc, result, seen, logs.output

    def test_returns_what_communicate_returns(self):
        with patch.dict(os.environ, {"MEMPALACE_DRAIN_HEARTBEAT_S": "5"}):
            async def go():
                proc = await _spawn("import sys; print('out'); print('err', file=sys.stderr)")
                return await main._communicate_with_heartbeat(proc, "/t/x")
            stdout, stderr = asyncio.run(go())
        self.assertEqual(stdout.strip(), b"out")
        self.assertEqual(stderr.strip(), b"err")
        self.assertEqual(main._ACTIVE_MINE_STATE, {}, "state must clear after the mine ends")

    def test_heartbeat_names_the_target_and_reports_cpu(self):
        _, _, _, out = self.run_with_env("import time; time.sleep(0.9)", beat=0.25, budget=60)
        beats = [line for line in out if "still running /t/target.jsonl" in line]
        self.assertGreaterEqual(len(beats), 2, out)
        self.assertTrue(all("CPU s since last beat" in b for b in beats), beats)

    def test_budget_warns_exactly_once_and_does_not_kill(self):
        proc, _, _, out = self.run_with_env("import time; time.sleep(1.2)", beat=0.2, budget=0.3)
        warnings = [line for line in out if "over its" in line and line.startswith("WARNING")]
        self.assertEqual(len(warnings), 1, out)
        self.assertIn("py-spy dump --pid", warnings[0])
        self.assertEqual(proc.returncode, 0, "the mine must run to completion, not be killed")

    def test_live_state_is_served_then_cleared(self):
        _, _, seen, _ = self.run_with_env("import time; time.sleep(1.0)", beat=0.2, budget=0.3, observe=0.7)
        self.assertEqual(seen.get("target"), "/t/target.jsonl")
        self.assertGreater(seen.get("elapsed_s", -1) + 1, 0)
        self.assertTrue(seen.get("over_budget"), seen)
        self.assertEqual(main._ACTIVE_MINE_STATE, {})

    def test_bad_env_values_fall_back_to_defaults(self):
        for raw in ("abc", "-5", "0"):
            with patch.dict(os.environ, {"X_TEST_S": raw}):
                self.assertEqual(main._env_seconds("X_TEST_S", 300.0), 300.0)

    def test_drainer_uses_the_heartbeat_wrapper(self):
        """The call site, not just the helper: a revert to bare communicate() fails here."""
        with open(main.__file__, encoding="utf-8") as f:
            src = f.read()
        self.assertIn("await _communicate_with_heartbeat(\n", src)
        self.assertIn("proc, directory, phase_file", src)

    def test_drainer_hands_the_mine_a_phase_file(self):
        """The spawn passes MEMPALACE_MINE_PHASE_FILE, and the file is removed afterwards."""
        with open(main.__file__, encoding="utf-8") as f:
            src = f.read()
        spawn_env = "_spawn_mine(cmd, {_MINE_PHASE_ENV: phase_file})"
        self.assertIn(spawn_env, src)
        self.assertIn("_drop_mine_phase_file(phase_file)", src)
        spawn = src.index(spawn_env)
        self.assertIn("except BaseException:", src[spawn:spawn + 400],
                      "a failed spawn must drop the private directory")

    def test_phase_file_lives_in_a_private_directory(self):
        path = main._new_mine_phase_file()
        parent = os.path.dirname(path)
        try:
            self.assertEqual(os.stat(parent).st_mode & 0o777, 0o700)
            self.assertNotEqual(parent, tempfile.gettempdir())
            self.assertFalse(os.path.exists(path), "the mine, not the daemon, creates the file")
            with open(path, "w") as f:
                f.write("{}")
            with open(path + ".99.tmp", "w") as f:  # a write the mine left half-done
                f.write("{")
        finally:
            main._drop_mine_phase_file(path)
        self.assertFalse(os.path.exists(parent), "the whole directory is removed")

    def test_drop_never_removes_a_directory_it_did_not_make(self):
        shared = tempfile.mkdtemp(prefix="not-ours-")
        bystander = os.path.join(shared, "someone-elses.log")
        with open(bystander, "w") as f:
            f.write("keep me")
        try:
            main._drop_mine_phase_file(os.path.join(shared, "phase.json"))
            self.assertTrue(os.path.exists(bystander), "a foreign directory must survive")
        finally:
            shutil.rmtree(shared, ignore_errors=True)
        self.assertEqual(main._MINE_PHASE_ENV, "MEMPALACE_MINE_PHASE_FILE")


# A stand-in mine that writes its phase file the way mempalace.mine_phase does.
_PHASE_WRITER = """
import json, os, sys, time
path = sys.argv[1]
def put(rec):
    with open(path + ".tmp", "w") as f:
        json.dump(rec, f)
    os.replace(path + ".tmp", path)
now = time.time()
put({"phase": "file", "since": now - 42, "updated": now, "pid": os.getpid(),
     "file": 3, "files_total": 7, "chunks": 120})
time.sleep(0.9)
"""


# One that armed its stack dump, and says so. It outlives the budget by far, so a slow start still ends in a warning
# that comes after the record.
_ARMED_MINE = """
import json, os, sys, time
path = sys.argv[1]
with open(path + ".tmp", "w") as f:
    json.dump({"phase": "file", "since": time.time(), "pid": os.getpid(),
               "stack_file": path + ".stack", "stack_signal": "SIGUSR1"}, f)
os.replace(path + ".tmp", path)
time.sleep(4)
"""


class DrainMinePhase(unittest.TestCase):
    def run_mine(self, code, phase_file, args=(), budget=0.4):
        env = {"MEMPALACE_DRAIN_HEARTBEAT_S": "0.25", "MEMPALACE_DRAIN_MINE_BUDGET_S": str(budget)}
        seen = {}

        async def go():
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-c", code, *args,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )

            async def peek():
                await asyncio.sleep(0.6)
                seen.update(dict(main._ACTIVE_MINE_STATE))

            peeker = asyncio.ensure_future(peek())
            await main._communicate_with_heartbeat(proc, "/t/target.jsonl", phase_file)
            await peeker

        with patch.dict(os.environ, env), self.assertLogs(main._log.name, level="INFO") as logs:
            asyncio.run(go())
        return logs.output, seen

    def test_a_mine_that_can_dump_its_stack_is_dumped_by_signal(self):
        """py-spy is not in the daemon's venv; the mine writes its own stack on SIGUSR1 and its record says where."""
        path = main._new_mine_phase_file()
        try:
            out, seen = self.run_mine(_ARMED_MINE, path, args=(path,), budget=2)
        finally:
            main._drop_mine_phase_file(path)
        [warning] = [line for line in out if line.startswith("WARNING") and "over its" in line]
        self.assertIn(f"`kill -USR1 {seen['pid']}`", warning)
        self.assertIn(f"{path}.stack", warning)
        self.assertNotIn("py-spy", warning)

    def test_the_signal_advice_says_to_look_again_first_and_to_signal_one_process(self):
        """The warning is read later than it is written: by then the mine may be gone and its pid another's."""
        rec = {"phase": "file", "pid": 7, "stack_file": "/p/phase.json.stack", "stack_signal": "SIGUSR1"}
        before, after = main._stack_dump_advice(7, rec, "/p/phase.json").split("`kill -USR1 7`")
        self.assertIn("/mine/status", before)
        self.assertIn("pid 7", before)
        self.assertIn("stack_file /p/phase.json.stack", before)
        self.assertIn("that pid only, never its process group", after)
        self.assertIn("then read the stack_file", after)

    def test_a_mine_that_did_not_arm_the_dump_is_never_signalled(self):
        """Unarmed, SIGUSR1 ends the mine: only a record of this pid that names this mine's own file will do."""
        armed = {"phase": "file", "pid": 7, "stack_file": "/p/phase.json.stack", "stack_signal": "SIGUSR1"}
        self.assertIn("`kill -USR1 7`", main._stack_dump_advice(7, armed, "/p/phase.json"))
        for what, rec, phase_file in (
            ("no record", None, "/p/phase.json"),
            # The name "no file" would format to, so only the check for a missing phase file refuses it.
            ("no phase file", {**armed, "stack_file": "None.stack"}, None),
            ("no stack file", {**armed, "stack_file": None}, "/p/phase.json"),
            ("another stack file", {**armed, "stack_file": "/q/x.stack"}, "/p/phase.json"),
            ("another signal", {**armed, "stack_signal": "SIGTERM"}, "/p/phase.json"),
            ("another pid", {**armed, "pid": 1}, "/p/phase.json"),
        ):
            with self.subTest(what):
                self.assertEqual(main._stack_dump_advice(7, rec, phase_file), "`py-spy dump --pid 7`")

    def test_beat_and_budget_warning_name_the_phase(self):
        path = main._new_mine_phase_file()
        try:
            out, seen = self.run_mine(_PHASE_WRITER, path, args=(path,))
        finally:
            main._drop_mine_phase_file(path)
        beats = [line for line in out if "still running" in line]
        self.assertTrue(beats, out)
        self.assertIn("phase file for 4", beats[-1])  # since = now - 42 s
        self.assertIn("file 3/7, 120 chunks", beats[-1])
        warnings = [line for line in out if line.startswith("WARNING")]
        self.assertEqual(len(warnings), 1, out)
        self.assertIn("phase file", warnings[0])
        self.assertEqual((seen.get("phase") or {}).get("phase"), "file", seen)

    def test_absent_phase_file_reads_as_unknown(self):
        path = main._new_mine_phase_file()
        self.assertFalse(os.path.exists(path), "the mine, not the daemon, creates the file")
        try:
            out, seen = self.run_mine("import time; time.sleep(0.7)", path)
        finally:
            main._drop_mine_phase_file(path)
        beats = [line for line in out if "still running" in line]
        self.assertTrue(beats and all(b.endswith("phase ?") for b in beats), out)
        self.assertIsNone(seen.get("phase"))

    def test_unreadable_or_foreign_records_are_ignored(self):
        path = main._new_mine_phase_file()
        try:
            for body in ("{not json", "[1, 2]", '{"phase": 7}'):
                with open(path, "w") as f:
                    f.write(body)
                self.assertIsNone(main._read_mine_phase(path), body)
        finally:
            main._drop_mine_phase_file(path)
        self.assertIsNone(main._read_mine_phase(None))
        self.assertEqual(main._describe_mine_phase({"phase": "open"}), "phase open")
        # json.load accepts Infinity; int(inf) raises OverflowError, which
        # must not escape into the heartbeat loop and cancel communicate().
        for since in (float("inf"), float("nan"), "soon"):
            self.assertEqual(main._describe_mine_phase({"phase": "file", "since": since}), "phase file")


class LastMine(unittest.TestCase):
    """The mine that ended is kept for /mine/status as `last_mine` (mempalace#618)."""

    def setUp(self):
        main._LAST_MINE_STATE.clear()
        self.addCleanup(main._LAST_MINE_STATE.clear)

    def end_mine(self, code, phase_body=None):
        path = main._new_mine_phase_file()
        self.addCleanup(main._drop_mine_phase_file, path)
        if phase_body is not None:
            with open(path, "w", encoding="utf-8") as f:
                f.write(phase_body)

        async def go():
            proc = await _spawn(code)
            return await main._communicate_with_heartbeat(proc, "/t/last.jsonl", path)

        with patch.dict(os.environ, {"MEMPALACE_DRAIN_HEARTBEAT_S": "5"}):
            asyncio.run(go())
        return dict(main._LAST_MINE_STATE)

    def test_a_finished_mine_is_recorded_with_its_drawer_count(self):
        last = self.end_mine("pass", '{"phase": "done", "since": 1, "drawers_filed": 7}')
        self.assertEqual(last["source"], "/t/last.jsonl")
        self.assertEqual(last["rc"], 0)
        self.assertEqual(last["drawers_added"], 7)
        self.assertEqual(last["phase"], "done")
        self.assertTrue(last["at"] >= last["started_at"], last)
        self.assertGreaterEqual(last["elapsed_s"], 0)

    def test_a_failed_mine_is_recorded_too_with_its_exit_code(self):
        last = self.end_mine("import sys; sys.exit(3)")
        self.assertEqual(last["rc"], 3)
        self.assertIsNone(last["drawers_added"], "no phase file: no count, not a zero")
        self.assertIsNone(last["phase"])

    def test_a_count_that_is_not_an_integer_is_not_reported(self):
        for body in ('{"phase": "done", "drawers_filed": true}', '{"phase": "done", "drawers_filed": "7"}',
                     '{"phase": "done", "drawers_filed": 7.5}', '{"phase": "hallways"}'):
            self.assertIsNone(self.end_mine("pass", body)["drawers_added"], body)

    def test_the_next_mine_replaces_the_record(self):
        self.end_mine("pass", '{"phase": "done", "drawers_filed": 7}')
        last = self.end_mine("import sys; sys.exit(1)")
        self.assertEqual((last["rc"], last["drawers_added"]), (1, None), "no field may survive from the mine before")

    def test_the_live_state_still_clears(self):
        self.end_mine("pass")
        self.assertEqual(main._ACTIVE_MINE_STATE, {})

    def test_zero_drawers_is_reported_as_zero(self):
        self.assertEqual(self.end_mine("pass", '{"phase": "done", "drawers_filed": 0}')["drawers_added"], 0)

    def test_the_count_the_mine_itself_writes_is_the_one_recorded(self):
        """The child writes its phase file while it runs, as a real mine does; the record reads its LAST write."""
        path = main._new_mine_phase_file()
        self.addCleanup(main._drop_mine_phase_file, path)
        code = (
            "import json, sys, time\n"
            "p = sys.argv[1]\n"
            "for phase, n in (('file', 2), ('hallways', 5), ('done', 5)):\n"
            "    open(p, 'w').write(json.dumps({'phase': phase, 'since': time.time(), 'drawers_filed': n}))\n"
            "    time.sleep(0.05)\n"
        )

        async def go():
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-c", code, path,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            return await main._communicate_with_heartbeat(proc, "/t/child.jsonl", path)

        with patch.dict(os.environ, {"MEMPALACE_DRAIN_HEARTBEAT_S": "5"}):
            asyncio.run(go())
        last = dict(main._LAST_MINE_STATE)
        self.assertEqual((last["source"], last["phase"], last["drawers_added"]), ("/t/child.jsonl", "done", 5))

    def test_a_cancelled_wrapper_keeps_the_previous_record(self):
        self.end_mine("pass", '{"phase": "done", "drawers_filed": 7}')
        before = dict(main._LAST_MINE_STATE)

        async def go():
            proc = await _spawn("import time; time.sleep(30)")
            task = asyncio.ensure_future(main._communicate_with_heartbeat(proc, "/t/cancelled.jsonl"))
            await asyncio.sleep(0.3)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            finally:
                proc.kill()
                await proc.wait()

        with patch.dict(os.environ, {"MEMPALACE_DRAIN_HEARTBEAT_S": "5"}):
            asyncio.run(go())
        self.assertEqual(main._LAST_MINE_STATE, before, "a cancelled mine must not overwrite the last one that ended")
        self.assertEqual(main._ACTIVE_MINE_STATE, {}, "the live state still clears")


if __name__ == "__main__":
    unittest.main()
