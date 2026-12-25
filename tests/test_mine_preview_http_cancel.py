"""A live ``POST /mine?dry_run=true`` cancelled over real HTTP (palace-daemon#418 WARN, Flow dfff6240).

The unit tests in ``test_dry_run_routes.py`` cancel the handler's coroutine with a fake child. This one goes through
the real route stack: uvicorn serves ``main.app`` on a loopback socket, an HTTP client posts a preview, and the child
is a real process (a Python that records its pid in the preview's throwaway checkpoint store and then sleeps). The
request is then cancelled the way a stopping daemon cancels it: the server is told to exit, and uvicorn cancels the
tasks still in flight after its graceful-shutdown timeout. Proven: the child was running and its store existed when
the cancel landed (the positive control: the instrument could see both), and afterwards the child is gone (reaped:
no ``/proc/<pid>`` entry, not a zombie) and the throwaway store is removed. Linux only (``/proc``).

Run with::

    python -m unittest tests.test_mine_preview_http_cancel -v
"""
import os
import signal
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import AsyncMock, patch

import httpx
import uvicorn

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main  # noqa: E402

# the preview's "miner": publishes its pid atomically (write, then rename) where the daemon put its checkpoint
# store, then runs until killed
_CHILD = (
    "import os, time\n"
    "store = os.environ['MEMPALACE_MINE_CHECKPOINT_DIR']\n"
    "tmp = os.path.join(store, 'pid.tmp')\n"
    "with open(tmp, 'w') as f:\n"
    "    f.write(str(os.getpid()))\n"
    "os.rename(tmp, os.path.join(store, 'pid'))\n"
    "time.sleep(600)\n"
)


def _wait_for(pred, seconds, what):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        got = pred()
        if got:
            return got
        time.sleep(0.05)
    raise AssertionError(f"timed out after {seconds} s waiting for {what}")


def _alive(pid):
    return os.path.exists(f"/proc/{pid}")


@unittest.skipUnless(os.path.isdir("/proc/self"), "needs Linux /proc to see the child")
class TestMinePreviewCancelledOverHttp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        with open(os.path.join(self.dir, "notes.md"), "w", encoding="utf-8") as fh:
            fh.write("# sample built for the test\n")
        self.stores = []
        self.pid = None
        self.client = None
        self.outcome = {}
        real_mkdtemp = tempfile.mkdtemp

        def _record_store(*a, **k):
            path = real_mkdtemp(*a, **k)
            if k.get("prefix") == "mine-preview-ckpt-":
                self.stores.append(path)
            return path

        for p in (
            patch.object(main, "_translate_client_path", side_effect=lambda p: p),
            patch.object(main, "_check_auth", side_effect=lambda *_a, **_k: None),
            patch.object(main, "_automine_disabled", return_value=(False, "")),
            patch.object(main, "_bench_lock_active", return_value=(False, "")),
            patch.object(main, "_await_needles", new=AsyncMock(return_value=None)),
            patch.object(main, "_mine_disk_floor_problem", return_value=None),
            patch.object(main, "_mine_command", side_effect=lambda *a, **k: [sys.executable, "-c", _CHILD]),
            patch.object(main._mp, "_config", types.SimpleNamespace(backend="postgres", palace_path=self.dir)),
            patch.object(main.tempfile, "mkdtemp", side_effect=_record_store),
        ):
            p.start()
            self.addCleanup(p.stop)
        orig_repair = dict(main._repair_state)
        main._repair_state["in_progress"] = False

        def _restore_repair():
            main._repair_state.clear()
            main._repair_state.update(orig_repair)

        self.addCleanup(_restore_repair)
        config = uvicorn.Config(main.app, host="127.0.0.1", port=0, lifespan="off", log_level="warning",
                                timeout_graceful_shutdown=1)
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        # registered before anything can fail: stop the server, require it to stop, kill the child if a failed
        # assertion left it running, and only then restore the shared state (cleanups run last-in-first-out)
        self.addCleanup(self._stop_everything)
        self.thread.start()
        _wait_for(lambda: self.server.started, 30, "the server to start")
        self.port = self.server.servers[0].sockets[0].getsockname()[1]

    def _stop_everything(self):
        self.server.should_exit = True
        self.thread.join(30)
        if self.client is not None:
            self.client.join(30)
        # only after a failure above: never leave the sleeper behind. The pid may not have been read by the test
        # (a timed-out wait), so look at the store once more, and reap it if it is our child
        pid = self.pid
        if pid is None:
            try:
                pid = self._published_pid()
            except (OSError, ValueError):
                pid = None
        if pid is not None and _alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, os.WNOHANG)  # not our child process (the daemon's): reaped by init; harmless here
            except (ProcessLookupError, ChildProcessError):
                pass
        self.assertFalse(self.thread.is_alive(), "the server thread did not stop")
        if self.client is not None:
            self.assertFalse(self.client.is_alive(), "the client request thread did not end")

    def _post(self):
        try:
            r = httpx.post(f"http://127.0.0.1:{self.port}/mine?dry_run=true",
                           json={"dir": self.dir, "mode": "projects", "wing": "w"}, timeout=60)
            self.outcome["status"] = r.status_code
        except httpx.HTTPError as exc:  # the server went away under the request
            self.outcome["error"] = type(exc).__name__

    def _published_pid(self):
        if not self.stores:
            return None
        path = os.path.join(self.stores[0], "pid")  # renamed into place: whole or absent
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as fh:
            return int(fh.read())

    def test_a_cancelled_live_preview_reaps_its_child_and_removes_its_store(self):
        client = self.client = threading.Thread(target=self._post, daemon=True)
        client.start()
        self.pid = _wait_for(self._published_pid, 30, "the preview's child to publish its pid")
        pid, store = self.pid, self.stores[0]
        # the positive control: before the cancel the instrument sees a running child and a store
        self.assertTrue(_alive(pid), "the preview's child was not running when cancelled")
        self.assertTrue(os.path.isdir(store), "the throwaway store was missing while the child ran")
        self.assertEqual(self.outcome, {}, "the request ended before it was cancelled")

        self.server.should_exit = True  # uvicorn cancels the request task after timeout_graceful_shutdown
        client.join(30)
        self.thread.join(30)

        self.assertFalse(client.is_alive(), "the client never got an answer or an error")
        self.assertFalse(self.thread.is_alive(), "the server did not stop")
        self.assertTrue(self.outcome, "the client recorded neither a status nor an error")
        self.assertNotEqual(self.outcome.get("status"), 200, "the cancelled preview answered as if it had finished")
        _wait_for(lambda: not _alive(pid), 15, "the child to be gone")
        self.assertFalse(_alive(pid), "the child outlived its cancelled request (or is a zombie)")
        self.assertFalse(os.path.exists(store), "the throwaway store was left behind")


if __name__ == "__main__":
    unittest.main()
