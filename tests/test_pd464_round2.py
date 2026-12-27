"""CodeRabbit's second round on pd#464 (Flow a930b6e9), head 0b4d6be0.

Inline 5063201136 (a failed requeue append quarantines the whole batch: the written prefix is in both files, the
unwritten suffix is never replayed), inline 5063201131 (an unreadable hold must not hide a named-wing match, or a
held save is requeued as text on disk), review 6517581923 (a drawer's wing is read from the live collection before
the write slot; the hook marker; the backlog retry).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest import mock

import bench_lock
import main
from tests.test_holds_bind_every_writer import _AsyncCM, _LockDir, _Reached
from tests.test_pd464_coderabbit_round import _unreadable


class TheCollectionIsReadInsideTheSlot(_LockDir):
    """The pre-slot check must not resolve a drawer id through the live collection: a rebuild owns it until the slot
    is granted (at base these calls waited for the slot before touching the store)."""

    def _run(self, tool, arguments, drawer_wing):
        events: list[str] = []

        def read(drawer_id):
            events.append("read")
            return drawer_wing

        req = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        with (
            mock.patch.object(main, "_sem_for", return_value=_AsyncCM(lambda: events.append("slot"))),
            mock.patch.object(main._mp, "handle_request", side_effect=_Reached(tool)),
            mock.patch.object(main, "_drawer_wing_of", side_effect=read, create=True),
        ):
            out = asyncio.run(main._call(req))
        return events, out

    def test_update_drawer_reads_the_drawers_wing_only_after_the_slot(self):
        self.hold()
        events, _ = self._run("mempalace_update_drawer", {"drawer_id": "d1", "content": "y"}, "palace_nemotron")
        self.assertEqual(events[:1], ["slot"], events)

    def test_rate_memory_reads_the_drawers_wing_only_after_the_slot(self):
        self.hold()
        events, _ = self._run("mempalace_rate_memory", {"drawer_id": "d1", "useful": True}, "palace_nemotron")
        self.assertEqual(events[:1], ["slot"], events)

    def test_a_drawer_in_a_held_wing_is_still_refused_in_the_slot(self):
        self.hold()
        events, out = self._run("mempalace_update_drawer", {"drawer_id": "d1", "content": "y"}, "money")
        payload = json.loads(out["result"]["content"][0]["text"])
        self.assertTrue(payload["held"])
        self.assertEqual(events, ["slot", "read"])


class ANamedHoldOutranksAnUnreadableOne(_LockDir):
    def test_a_target_a_named_hold_names_is_refused_as_named(self):
        self.hold()
        _unreadable(self.dir)
        got = bench_lock.refuse_if_held([bench_lock.wing_spellings("money")])
        self.assertIsNotNone(got)
        self.assertFalse(got.payload().get("unreadable"))

    def test_another_wing_is_still_refused_as_unreadable(self):
        self.hold()
        _unreadable(self.dir)
        got = bench_lock.refuse_if_held([bench_lock.wing_spellings("palace_nemotron")])
        self.assertTrue(got.payload().get("unreadable"))

    def test_a_wing_that_cannot_be_known_is_refused_as_unreadable(self):
        self.hold()
        _unreadable(self.dir)
        got = bench_lock.refuse_if_held([[bench_lock.ANY_WING]])
        self.assertTrue(got.payload().get("unreadable"))

    def test_only_an_unreadable_hold_is_still_unreadable(self):
        _unreadable(self.dir)
        got = bench_lock.refuse_if_held([bench_lock.wing_spellings("money")])
        self.assertTrue(got.payload().get("unreadable"))


class _Drain(_LockDir):
    def setUp(self):
        super().setUp()
        self.pending = Path(self.tmp.name) / "pending_writes.jsonl"
        self.tool = mock.Mock(return_value={"success": True, "entry_id": "d1"})
        for p in (
            mock.patch("mempalace.mcp_server.tool_diary_write", self.tool),
            mock.patch.object(main, "_pending_writes_path", return_value=str(self.pending)),
        ):
            p.start()
            self.addCleanup(p.stop)

    def entry(self, wing, text):
        return json.dumps({"payload": {"wing": wing, "entry": text, "agent_name": "c"}})

    def files(self):
        return sorted(p.name for p in Path(self.tmp.name).iterdir() if p.name.startswith("pending_writes"))


class TheDrainDropsAMoneySaveWhateverElseIsHeld(_Drain):
    def test_a_money_save_is_dropped_when_an_unreadable_hold_stands_too(self):
        self.hold()
        _unreadable(self.dir)
        self.pending.write_text(self.entry("money", "held text") + "\n", encoding="utf-8")
        asyncio.run(main._drain_pending_writes())
        self.assertFalse(self.pending.exists() and self.pending.read_text().strip(), "the held text is back on disk")
        self.assertEqual([f for f in self.files() if "failed" in f], [])

    def test_a_save_in_an_unheld_wing_is_still_requeued(self):
        self.hold()
        _unreadable(self.dir)
        line = self.entry("palace_nemotron", "queued text")
        self.pending.write_text(line + "\n", encoding="utf-8")
        asyncio.run(main._drain_pending_writes())
        self.assertEqual(self.pending.read_text().strip(), line)


class AFailedRequeueAppendKeepsWhatIsOwed(_Drain):
    """The append goes line by line: the lines it confirmed stay in the pending file once, and the rest go to a
    recovery file the next drain puts back, never to the quarantine."""

    def setUp(self):
        super().setUp()
        _unreadable(self.dir)
        self.lines = [self.entry("palace_nemotron", f"text {i}") for i in range(3)]
        self.pending.write_text("\n".join(self.lines) + "\n", encoding="utf-8")

    def drain_with_a_failing_append(self):
        real_open = open
        pending = str(self.pending)

        class Flaky:
            """The pending file in append mode: the second write fails, as a full disk would."""

            def __init__(self, fh):
                self.fh, self.writes = fh, 0

            def write(self, text):
                self.writes += 1
                if self.writes == 2:
                    raise OSError(28, "No space left on device")
                return self.fh.write(text)

            def writelines(self, lines):
                for ln in lines:
                    self.write(ln)

            def __getattr__(self, name):
                return getattr(self.fh, name)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.fh.close()
                return False

        def fake_open(file, mode="r", *args, **kw):
            fh = real_open(file, mode, *args, **kw)
            return Flaky(fh) if str(file) == pending and "a" in mode else fh

        with mock.patch.object(main, "open", fake_open, create=True):
            asyncio.run(main._drain_pending_writes())

    def test_the_confirmed_prefix_is_not_duplicated_and_the_suffix_is_kept(self):
        self.drain_with_a_failing_append()
        pending = [ln for ln in self.pending.read_text().splitlines() if ln.strip()]
        recovery = Path(str(self.pending) + ".requeue")
        kept = pending + ([ln for ln in recovery.read_text().splitlines() if ln.strip()] if recovery.exists() else [])
        self.assertEqual(sorted(kept), sorted(self.lines), f"every owed save exactly once: {self.files()}")
        self.assertEqual([f for f in self.files() if "failed" in f], [], "nothing quarantined")

    def test_the_next_drain_replays_all_three_once_the_hold_is_gone(self):
        self.drain_with_a_failing_append()
        (self.dir / "x-why.hold").rmdir()
        asyncio.run(main._drain_pending_writes())
        self.assertEqual(self.tool.call_count, 3)
        self.assertEqual(sorted(c.kwargs.get("entry") or c.args[-1] for c in self.tool.call_args_list)[:1], ["text 0"])
        self.assertEqual([f for f in self.files() if f != "pending_writes.jsonl"], [])

    def test_when_the_recovery_file_cannot_be_written_only_the_unconfirmed_rest_is_quarantined(self):
        real = main._atomic_write_lines

        def no_recovery_file(path, lines):
            if str(path).endswith(".requeue"):
                raise OSError(28, "No space left on device")
            return real(path, lines)

        with mock.patch.object(main, "_atomic_write_lines", side_effect=no_recovery_file):
            self.drain_with_a_failing_append()
        quarantined = [p for p in Path(self.tmp.name).iterdir() if "failed" in p.name]
        self.assertEqual(len(quarantined), 1, self.files())
        self.assertEqual(sorted(quarantined[0].read_text().splitlines()), sorted(ln for ln in self.lines[1:]))
        self.assertEqual(self.pending.read_text().splitlines(), [self.lines[0]])
