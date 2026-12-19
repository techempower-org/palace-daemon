"""/viz follows a pending unprocessed breakdown: the page's own JavaScript, run under node.

The block between the BEGIN/END pending-follow-up markers in static/viz.html is run with fake timers, a fake
fetchJSON and a renderBackfill that records what the page would show. Skipped where node is not installed.
"""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

HTML = Path(__file__).resolve().parent.parent / "static" / "viz.html"
NODE = shutil.which("node")


def _page() -> str:
    return HTML.read_text(encoding="utf-8")


def _block() -> str:
    text = _page()
    return text[text.index("// BEGIN pending-follow-up"):text.index("// END pending-follow-up")]


HARNESS = r"""
const timers = []; let nextId = 1;
globalThis.setTimeout = (fn, ms) => { const t = { id: nextId++, fn, ms }; timers.push(t); return t.id; };
globalThis.clearTimeout = (id) => { const i = timers.findIndex(t => t.id === id); if (i >= 0) timers.splice(i, 1); };
let replies = []; const fetched = []; const rendered = [];
globalThis.fetchJSON = async (path) => {
  fetched.push(path);
  const r = replies.shift();
  if (r instanceof Error) throw r;
  return r;
};
globalThis.renderBackfill = (bf) => {
  rendered.push(bf && bf.breakdown_pending ? pendingLabel() : (bf ? bf.unprocessed_drawers : null));
};
/*BLOCK*/
async function drain(max) {
  let n = 0;
  while (timers.length && n < max) { const t = timers.shift(); await t.fn(); n++; }
  return n;
}
(async () => {
  const out = {};
  replies = [{ breakdown_pending: true }, { breakdown_pending: true },
             { breakdown_pending: false, unprocessed_drawers: 7 }];
  followPending({ breakdown_pending: true }, {});
  out.delays = timers.map(t => t.ms);
  out.case1_runs = await drain(100);
  out.case1_fetched = fetched.splice(0);
  out.case1_rendered = rendered.splice(0);
  out.case1_timers = timers.length;

  pendingFollow.tries = 0;
  replies = Array.from({ length: 40 }, () => ({ breakdown_pending: true }));
  followPending({ breakdown_pending: true }, {});
  out.case2_runs = await drain(100);
  out.case2_fetches = fetched.splice(0).length;
  out.case2_last = rendered.splice(0).pop();
  out.case2_timers = timers.length;

  pendingFollow.tries = 0;
  followPending({ breakdown_pending: false, unprocessed_drawers: 1 }, {});
  out.case3_timers = timers.length;

  replies = [new Error("503")];
  followPending({ breakdown_pending: true }, {});
  out.case4_runs = await drain(100);
  out.case4_rendered = rendered.splice(0);
  out.case4_timers = timers.length;

  pendingFollow.tries = 0;
  followPending({ breakdown_pending: true }, {});
  followPending({ breakdown_pending: true }, {});
  out.case5_timers = timers.length;

  // a re-read still on its way when a newer status is rendered (loadAll) must not overwrite it (#411 r2)
  timers.length = 0; pendingFollow.tries = 0; rendered.length = 0;
  let resolveSlow; const plainFetch = globalThis.fetchJSON;
  globalThis.fetchJSON = (path) => { fetched.push(path); return new Promise(r => { resolveSlow = r; }); };
  followPending({ breakdown_pending: true }, {});
  const slow = timers.shift().fn();                 // the re-read starts; its answer is deferred
  renderBackfill({ breakdown_pending: false, unprocessed_drawers: 9 });   // loadAll renders a newer status
  followPending({ breakdown_pending: false, unprocessed_drawers: 9 }, {});
  resolveSlow({ breakdown_pending: true });         // the older answer arrives last
  await slow;
  out.case6_rendered = rendered.splice(0);
  out.case6_timers = timers.length;
  globalThis.fetchJSON = plainFetch;
  console.log(JSON.stringify(out));
})();
"""


@unittest.skipIf(NODE is None, "node is not installed")
class TestPendingFollowUpUnderNode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        script = HARNESS.replace("/*BLOCK*/", _block())
        proc = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            raise AssertionError(f"node failed: {proc.stderr[-2000:]}")
        cls.out = json.loads(proc.stdout.strip().splitlines()[-1])

    def test_it_re_reads_the_status_every_5_s_until_the_breakdown_arrives(self):
        self.assertEqual(self.out["delays"], [5000])
        self.assertEqual(self.out["case1_runs"], 3)
        self.assertEqual(self.out["case1_fetched"], ["/backfill-age/status"] * 3)
        self.assertEqual(self.out["case1_rendered"], ["pending", "pending", 7])
        self.assertEqual(self.out["case1_timers"], 0)

    def test_it_gives_up_after_15_tries_and_says_refresh(self):
        self.assertEqual(self.out["case2_runs"], 15)
        self.assertEqual(self.out["case2_fetches"], 15)
        self.assertEqual(self.out["case2_last"], "pending, refresh to update")
        self.assertEqual(self.out["case2_timers"], 0)

    def test_nothing_is_scheduled_when_not_pending(self):
        self.assertEqual(self.out["case3_timers"], 0)

    def test_a_failed_re_read_stops_the_follow_up(self):
        self.assertEqual(self.out["case4_runs"], 1)
        self.assertEqual(self.out["case4_rendered"], [None])
        self.assertEqual(self.out["case4_timers"], 0)

    def test_a_second_start_replaces_the_timer(self):
        self.assertEqual(self.out["case5_timers"], 1)

    def test_an_older_re_read_never_overwrites_a_newer_status(self):
        # loadAll rendered 9 while a re-read was on its way; the re-read's older "pending" answer is dropped,
        # and it starts no timer of its own
        self.assertEqual(self.out["case6_rendered"], [9])
        self.assertEqual(self.out["case6_timers"], 0)


class TestLoadAllStartsTheFollowUp(unittest.TestCase):
    def test_load_all_resets_the_count_and_follows(self):
        text = _page()
        body = text[text.index("async function loadAll("):text.index('document.addEventListener("DOMContentLoaded"')]
        self.assertIn("pendingFollow.tries = 0;", body)
        self.assertIn("followPending(backfill, graph);", body)


if __name__ == "__main__":
    unittest.main()
