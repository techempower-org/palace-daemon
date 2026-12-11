"""/api/version serves the realm-sigil contract (status.realm.watch CHECK sigil-coverage, JP 2026-11-17).

Contract: unauthenticated like /health; JSON whose ``version`` reads "<Name> · <hash>" for this tree's commit,
with ``hash``, ``branch``, ``dirty`` and ``repo``; nothing about the palace itself.

    venv/bin/python -m pytest tests/test_api_version.py -v
"""
from __future__ import annotations

import json
import os
import re
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main  # noqa: E402


class ApiVersionTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_sigil_contract_for_this_commit(self):
        resp = await main.api_version()
        body = json.loads(resp.body)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(body["name"], "palace-daemon")
        self.assertRegex(body["version"], r"^.+ · [0-9a-f]{7,40}$")
        self.assertTrue(body["version"].endswith("· " + body["hash"]))
        self.assertEqual(body["repo"], "https://github.com/techempower-org/palace-daemon")
        self.assertEqual(resp.headers.get("cache-control"), "no-store")
        self.assertIsInstance(body["dirty"], bool)
        self.assertGreaterEqual(body["uptime"], 0)

    def test_the_hash_is_this_tree_not_a_placeholder(self):
        self.assertNotEqual(main._GIT["hash"], "dev")   # a git checkout: the build hash must be real
        self.assertRegex(main._GIT["hash"], r"^[0-9a-f]{7,40}$")

    def test_the_route_takes_no_api_key(self):
        route = next(r for r in main.app.routes if getattr(r, "path", "") == "/api/version")
        self.assertNotIn("x_api_key", {p.name for p in route.dependant.header_params})

    def test_over_http_with_no_key_it_answers_the_contract(self):
        # xreview r1 on #333: the route through the app's routing and middleware, not the function, with no key.
        from fastapi.testclient import TestClient

        # With a key configured, as in production: the auth checks read PALACE_API_KEY at request time.
        saved = os.environ.get("PALACE_API_KEY")
        os.environ["PALACE_API_KEY"] = "test-only-" + "k" * 24
        self.addCleanup(
            lambda: os.environ.__setitem__("PALACE_API_KEY", saved)
            if saved is not None else os.environ.pop("PALACE_API_KEY", None))
        r = TestClient(main.app).get("/api/version")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(r.headers.get("cache-control"), "no-store")
        self.assertEqual(body["name"], "palace-daemon")
        self.assertEqual(body["hash"], main._GIT["hash"])
        self.assertEqual(body["branch"], main._GIT["branch"])
        self.assertIsInstance(body["dirty"], bool)
        self.assertRegex(body["started"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(body["description"], "MemPalace HTTP daemon")
        self.assertEqual(body["realm"], "fantasy")
        self.assertEqual(body["repo"], "https://github.com/techempower-org/palace-daemon")
        self.assertTrue(body["version"].endswith("· " + body["hash"]))
        self.assertGreaterEqual(body["uptime"], 0)
        # positive control: a keyed route (/stats calls _check_auth) refuses the same keyless request, so this
        # client does reach the auth wall and the 200 above is not a client that bypasses it
        self.assertIn(TestClient(main.app).get("/stats").status_code, (401, 403))

    def test_outside_a_checkout_the_hash_is_dev_and_dirty(self):
        orig = main.subprocess.run

        def fail(*a, **k):
            raise FileNotFoundError("git")
        main.subprocess.run = fail
        try:
            facts = main._git_facts()
        finally:
            main.subprocess.run = orig
        self.assertEqual(facts, {"hash": "dev", "branch": "unknown", "dirty": True})

    def test_a_status_that_cannot_be_read_is_dirty_never_clean(self):
        # xreview r1 on #333: status failing (or timing out) while rev-parse works must not read as a clean tree.
        orig = main.subprocess.run

        for exc in (main.subprocess.TimeoutExpired(["git"], 5), main.subprocess.CalledProcessError(128, ["git"])):
            def fake(argv, *a, _exc=exc, **k):
                if "status" in argv:
                    raise _exc
                return orig(argv, *a, **k)
            main.subprocess.run = fake
            try:
                facts = main._git_facts()
            finally:
                main.subprocess.run = orig
            self.assertTrue(facts["dirty"], type(exc).__name__)
            self.assertEqual(facts["hash"], main._GIT["hash"])


if __name__ == "__main__":
    unittest.main()
