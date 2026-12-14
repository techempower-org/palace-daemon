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
        ):
            ke.main()
        return (lines / "palace-key-exposure.line").read_text()

    def test_ok_then_a_set_that_takes_home_goes_red(self):
        inc = self.tmp / "h.include"
        inc.write_text("~/srv\n")
        self.assertIn(
            "CHECK palace-key-exposure ok · ", self.run_main([], [("h", inc)])
        )
        inc.write_text("~/srv\n~\n")
        out = self.run_main([], [("h", inc)])
        self.assertTrue(out.startswith("CHECK palace-key-exposure fail · "), out)
        self.assertIn("offsite set(s) h", out)

    def test_an_unreadable_list_fails_blind(self):
        out = self.run_main([], [("h", self.tmp / "missing.include")])
        self.assertIn("fail · cannot see: include list", out)


if __name__ == "__main__":
    unittest.main()
