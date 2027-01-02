"""CHECK palace-key-exposure (Flow d9beede7): ~/.mempalace in a Syncthing folder or a realm-offsite include set is a
fail; the check fails blind when it cannot read a source, and its positive control must be seen. Fixtures are built
at run time; the Syncthing API is a local fake server."""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

CHECKS = Path(__file__).resolve().parent.parent / "scripts" / "checks"
sys.path.insert(0, str(CHECKS))
_spec = importlib.util.spec_from_file_location(
    "check_key_exposure", CHECKS / "key_exposure.py"
)
ke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ke)


class _Fake(http.server.BaseHTTPRequestHandler):
    body = b"[]"
    seen_key = None

    def do_GET(self):
        type(self).seen_key = self.headers.get("X-API-Key")
        self.send_response(200)
        self.end_headers()
        self.wfile.write(type(self).body)

    def log_message(self, *a):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        (self.home / ".mempalace").mkdir(parents=True, mode=0o700)
        (self.home / ".mempalace" / "config.json").write_text("{}")
        p = mock.patch.object(ke, "HOME", self.home)
        p.start()
        self.addCleanup(p.stop)
        self.target = self.home / ".mempalace"

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)


class Exposes(Base):
    def test_the_dir_an_ancestor_or_a_file_inside_is_exposure(self):
        for e in ("~/.mempalace", "~", str(self.home), "~/.mempalace/config.json", "/"):
            self.assertTrue(ke.exposes(e, self.target), e)

    def test_a_sibling_with_the_same_prefix_is_not(self):
        for e in ("~/.mempalace-old", "~/.mempalace.bak", "~/Projects", "~/.config"):
            self.assertFalse(ke.exposes(e, self.target), e)

    def test_a_symlink_that_resolves_into_the_dir_is_exposure(self):
        link = self.home / "innocent"
        link.symlink_to(self.target)
        self.assertTrue(ke.exposes(str(link), self.target))


class IncludeLists(Base):
    def test_entries_skip_comments_and_read_sqlite_paths(self):
        f = self.tmp / "h.include"
        f.write_text(
            "# c\n\nsqlite ~/.realmwatch/realm.db\nsqlite? ~/.mempalace/x.db\n~/srv\n"
        )
        self.assertEqual(
            ke.include_entries(f),
            ["~/.realmwatch/realm.db", "~/.mempalace/x.db", "~/srv"],
        )

    def test_a_missing_list_is_blind(self):
        with self.assertRaises(ke.Blind):
            ke.include_entries(self.tmp / "none.include")


class Judge(Base):
    def test_ok_names_its_counts(self):
        st, fact = ke.judge(
            [("projects", str(self.home / "Projects"))],
            {"h": ["~/srv"], "h-root": ["/etc"]},
            self.target,
            control=True,
        )
        self.assertEqual(st, "ok")
        self.assertIn(
            "0 of 1 Syncthing folders and 2 offsite include entries (sets h, h-root)",
            fact,
        )
        self.assertIn("control seen", fact)

    def test_a_folder_holding_it_fails_named(self):
        st, fact = ke.judge(
            [("home", str(self.home)), ("p", "/x")],
            {"h": []},
            self.target,
            control=True,
        )
        self.assertEqual(st, "fail")
        self.assertIn("Syncthing folder(s) home", fact)

    def test_an_include_entry_holding_it_fails_named(self):
        for entry in ("~", "~/.mempalace", "~/.mempalace/config.json"):
            st, fact = ke.judge(
                [],
                {"h": ["/etc", entry], "h-root": ["/etc"]},
                self.target,
                control=True,
            )
            self.assertEqual(st, "fail", entry)
            self.assertIn("offsite set(s) h", fact)

    def test_the_control_not_seen_is_a_fail_never_an_ok(self):
        st, fact = ke.judge([], {"h": ["/etc"]}, self.target, control=False)
        self.assertEqual(st, "fail")
        self.assertIn("control was not seen", fact)

    def test_the_real_control_is_seen_through_the_file_path(self):
        self.assertTrue(ke.control_seen(self.target, where=self.tmp / "lines"))
        self.assertEqual(
            [p.name for p in (self.tmp / "lines").iterdir()], []
        )  # its temp lists are gone

    def test_a_blind_matcher_fails_the_control(self):
        with mock.patch.object(ke, "exposes", return_value=False):
            self.assertFalse(ke.control_seen(self.target, where=self.tmp / "lines"))
            st, _ = ke.judge([], {"h": ["~"]}, self.target)
        self.assertEqual(st, "fail")


class Syncthing(Base):
    def serve(self, body: bytes):
        _Fake.body = body
        _Fake.seen_key = None
        srv = http.server.HTTPServer(("127.0.0.1", 0), _Fake)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def config(self, address: str, extra: str = "") -> Path:
        c = self.tmp / "config.xml"
        key = "fake" + "-api-" + "key"  # built at run time
        c.write_text(
            f'<configuration>{extra}<gui enabled="true" tls="false"><address>{address}</address>'
            f"<apikey>{key}</apikey></gui></configuration>"
        )
        return c

    def test_live_folders_come_from_the_api_not_the_defaults_template(self):
        port = self.serve(
            json.dumps([{"id": "projects", "path": "/home/x/Projects"}]).encode()
        )
        extra = '<defaults><folder id="" label="" path="~"></folder></defaults>'
        got = ke.syncthing_folders(self.config(f"127.0.0.1:{port}", extra))
        self.assertEqual(got, [("projects", "/home/x/Projects")])
        self.assertEqual(_Fake.seen_key, "fake" + "-api-" + "key")

    def test_a_non_loopback_gui_is_blind_and_the_key_is_not_sent(self):
        with self.assertRaises(ke.Blind):
            ke.syncthing_folders(self.config("10.0.6.107:8384"))

    def test_an_unreachable_or_odd_api_is_blind(self):
        with self.assertRaises(ke.Blind):
            ke.syncthing_folders(self.config("127.0.0.1:9"), timeout=2)
        port = self.serve(b'{"not": "a list"}')
        with self.assertRaises(ke.Blind):
            ke.syncthing_folders(self.config(f"127.0.0.1:{port}"))

    def test_a_missing_config_is_blind(self):
        with self.assertRaises(ke.Blind):
            ke.syncthing_folders(self.tmp / "nope.xml")


class Main(Base):
    def run_main(self, folders, sets_files):
        lines = self.tmp / "lines"
        with (
            mock.patch.object(ke, "syncthing_folders", return_value=folders),
            mock.patch.object(ke, "offsite_sets", return_value=sets_files),
            mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(lines)}),
            mock.patch.object(ke, "TARGET", self.target),
            mock.patch.object(sys, "argv", ["key_exposure.py"]),  # the unit's form, not the test runner's argv
        ):
            ke.main()
        return (lines / "palace-key-exposure.line").read_text()

    def test_ok_then_a_set_that_takes_home_goes_red(self):
        inc = self.tmp / "h.include"
        inc.write_text("~/srv\n")
        self.assertIn(
            "CHECK palace-key-exposure ok · ", self.run_main([], [("user", inc, False)])
        )
        inc.write_text("~/srv\n~\n")
        out = self.run_main([], [("user", inc, False)])
        self.assertTrue(out.startswith("CHECK palace-key-exposure fail · "), out)
        self.assertIn("offsite set(s) user", out)

    def test_an_unreadable_list_fails_blind(self):
        out = self.run_main([], [("user", self.tmp / "missing.include", False)])
        self.assertIn(
            "fail · cannot see: the user set's include list is unreadable", out
        )


class RoundOne(Base):
    """xreview #389 r1: redirects, path forms, strict resolution, decode errors, no host name in the line."""

    def test_a_redirect_is_not_followed_and_the_key_goes_nowhere(self):
        hits = []

        class Away(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.headers.get("X-API-Key"))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"[]")

            def log_message(self, *a):
                pass

        away = http.server.HTTPServer(("127.0.0.1", 0), Away)
        threading.Thread(target=away.serve_forever, daemon=True).start()
        self.addCleanup(away.shutdown)

        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header(
                    "Location", f"http://127.0.0.1:{away.server_address[1]}/elsewhere"
                )
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        with self.assertRaises(ke.Blind) as cm:
            ke.syncthing_folders(
                Syncthing.config(self, f"127.0.0.1:{srv.server_address[1]}")
            )
        self.assertIn("redirect", str(cm.exception))
        self.assertEqual(hits, [])

    def test_localhost_by_name_is_refused(self):
        with self.assertRaises(ke.Blind):
            ke.syncthing_folders(Syncthing.config(self, "localhost:8384"))

    def test_unsupported_entry_forms_are_blind(self):
        f = self.tmp / "u.include"
        for bad in ("relative/path", "~other/x", "./x", "sqlite db.sqlite"):
            f.write_text(f"/etc\n{bad}\n")
            with self.assertRaises(ke.Blind, msg=bad):
                ke.include_entries(f, "user")
        f.write_text("/etc\n~/srv\n")
        with self.assertRaises(ke.Blind):
            ke.include_entries(f, "root", absolute_only=True)

    def test_an_undecodable_list_is_blind(self):
        f = self.tmp / "b.include"
        f.write_bytes(b"/etc\n\xff\xfe\n")
        with self.assertRaises(ke.Blind):
            ke.include_entries(f, "user")

    @unittest.skipIf(os.geteuid() == 0, "root can search any directory")
    def test_a_path_through_a_directory_it_may_not_search_is_blind(self):
        locked = self.tmp / "locked"
        locked.mkdir()
        (locked / "link").symlink_to(self.target)
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        with self.assertRaises(ke.Blind):
            ke.exposes(str(locked / "link"), self.target)

    def test_a_symlink_loop_is_blind(self):
        a, b = self.tmp / "a", self.tmp / "b"
        a.symlink_to(b)
        b.symlink_to(a)
        with self.assertRaises(ke.Blind):
            ke.exposes(str(a / "x"), self.target)

    def test_a_path_not_yet_there_inside_the_dir_is_exposure(self):
        self.assertTrue(ke.exposes("~/.mempalace/mine_checkpoints/new.gz", self.target))

    def test_the_line_names_fixed_set_labels_never_the_host(self):
        inc = self.tmp / "h.include"
        inc.write_text("/etc\n")
        root = self.tmp / "r.include"
        root.write_text("/etc\n")
        out = Main.run_main(self, [], [("user", inc, False), ("root", root, True)])
        self.assertIn("(sets root, user)", out)
        self.assertNotIn(__import__("socket").gethostname().split(".")[0], out)

    def test_an_unexpected_error_replaces_an_old_ok_with_a_fail(self):
        lines = self.tmp / "lines"
        lines.mkdir()
        (lines / "palace-key-exposure.line").write_text(
            "CHECK palace-key-exposure ok · old\n"
        )
        with (
            mock.patch.object(ke, "syncthing_folders", side_effect=UnicodeError("x")),
            mock.patch.dict(os.environ, {"PALACE_CHECKS_DIR": str(lines)}),
            mock.patch.object(sys, "argv", ["key_exposure.py"]),
        ):
            ke.main()
        self.assertIn(
            "fail · check error (UnicodeError)",
            (lines / "palace-key-exposure.line").read_text(),
        )


class RoundTwo(Base):
    """xreview #389 r2: records end at \\n only; a run that does not finish leaves a fail; a dripping API is cut."""

    def test_a_vertical_tab_in_a_path_is_blind_not_two_entries(self):
        safe = self.tmp / "ke-safe\v"
        safe.mkdir()
        (safe / "etc").symlink_to(self.target)
        inc = self.tmp / "v.include"
        inc.write_bytes(f"{self.tmp}/ke-safe\v/etc\n".encode())
        out = Main.run_main(self, [], [("user", inc, False)])
        self.assertIn(
            "fail · cannot see: the user set lists a line with a control character", out
        )

    def run_stopped(self, result):
        lines = self.tmp / "lines"
        lines.mkdir(exist_ok=True)
        (lines / "palace-key-exposure.line").write_text(
            "CHECK palace-key-exposure ok · old\n"
        )
        env = {"PALACE_CHECKS_DIR": str(lines), "SERVICE_RESULT": result}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(sys, "argv", ["key_exposure.py", "--stopped"]),
        ):
            ke.main()
        return (lines / "palace-key-exposure.line").read_text()

    def test_a_timed_out_run_replaces_an_old_ok_with_a_fail(self):
        for result in ("timeout", "signal", "exit-code"):
            out = self.run_stopped(result)
            self.assertIn(
                f"fail · the run did not finish (SERVICE_RESULT={result})", out
            )

    def test_a_successful_run_keeps_its_own_line(self):
        self.assertEqual(
            self.run_stopped("success"), "CHECK palace-key-exposure ok · old\n"
        )

    def test_the_unit_runs_the_fallback(self):
        unit = (
            CHECKS.parent / "systemd" / "palace-check-key-exposure.service"
        ).read_text()
        self.assertIn("ExecStopPost=", unit)
        self.assertIn("key_exposure.py --stopped", unit)

    def test_a_dripping_api_is_cut_at_its_deadline(self):
        import time as _t

        class Drip(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                try:
                    for _ in range(40):
                        self.wfile.write(b" ")
                        self.wfile.flush()
                        _t.sleep(0.1)
                    self.wfile.write(b"[]")
                except OSError:
                    pass

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Drip)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        t0 = _t.monotonic()
        with self.assertRaises(ke.Blind) as cm:
            ke.syncthing_folders(
                Syncthing.config(self, f"127.0.0.1:{srv.server_address[1]}"), timeout=1
            )
        self.assertIn("deadline", str(cm.exception))
        self.assertLess(_t.monotonic() - t0, 3)


class RoundThree(Base):
    """xreview #389 r3: the deadline covers the headers too, not just the body."""

    def test_dripping_headers_are_cut_at_the_deadline(self):
        import socket as _s
        import time as _t

        lsn = _s.socket()
        lsn.bind(("127.0.0.1", 0))
        lsn.listen(1)
        stop = threading.Event()

        def drip():
            conn, _ = lsn.accept()
            conn.recv(4096)
            try:
                conn.sendall(b"HTTP/1.1 200 OK\r\n")
                while not stop.is_set():
                    conn.sendall(b"X-Drip: a\r\n")
                    _t.sleep(0.1)
            except OSError:
                pass
            finally:
                conn.close()

        threading.Thread(target=drip, daemon=True).start()
        self.addCleanup(stop.set)
        self.addCleanup(lsn.close)
        t0 = _t.monotonic()
        with self.assertRaises(ke.Blind) as cm:
            ke.syncthing_folders(
                Syncthing.config(self, f"127.0.0.1:{lsn.getsockname()[1]}"), timeout=1
            )
        self.assertIn("deadline", str(cm.exception))
        self.assertLess(_t.monotonic() - t0, 2.5)


if __name__ == "__main__":
    unittest.main()
