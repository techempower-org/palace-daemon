"""/search/fast against a real postgres: a statement cancelled at its cap answers 503 with Retry-After.

Needs a scratch postgres: set ``SEARCH_FAST_TEST_DSN`` to run; skipped otherwise. Everything happens in a throwaway
schema dropped afterwards. Another session holds an ACCESS EXCLUSIVE lock on ``mempalace_drawers`` while a search
runs, which stands for startup work keeping the first search past its 5 s ``statement_timeout`` (the real case was
a restart, with the pending-mines drain and the room graph's first build sharing the database). Postgres cancels the
statement with a real QueryCanceled. It proves:

- the search answers 503 with a Retry-After header, not 500, after about the cap (never much longer: no retry loop);
- once the lock is gone the same search answers 200 with the hit.
"""
from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

DSN = os.environ.get("SEARCH_FAST_TEST_DSN")
SCHEMA = "search_fast_cancel_test"

try:
    import psycopg2
    from fastapi.testclient import TestClient

    HAVE_DEPS = True
except ImportError:  # pragma: no cover
    HAVE_DEPS = False


def _with_search_path(dsn: str) -> str:
    """``dsn`` with this test's schema first on the search path, in URI or key=value form."""
    if "://" in dsn:
        return dsn + ("&" if "?" in dsn else "?") + f"options=-csearch_path%3D{SCHEMA}"
    return dsn + f" options='-csearch_path={SCHEMA}'"


@unittest.skipUnless(DSN and HAVE_DEPS, "set SEARCH_FAST_TEST_DSN and install psycopg2 and fastapi")
class SearchFastCancelLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        admin = psycopg2.connect(DSN)
        admin.autocommit = True
        with admin.cursor() as c:
            c.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            c.execute(f"CREATE SCHEMA {SCHEMA}")
            c.execute(
                f"CREATE TABLE {SCHEMA}.mempalace_drawers (id text PRIMARY KEY, wing text, room text, "
                "metadata jsonb, document text, "
                "doc_tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', document)) STORED)"
            )
            c.execute(
                f"INSERT INTO {SCHEMA}.mempalace_drawers (id, wing, room, metadata, document) VALUES "
                "('drawer_fake_01', 'fakewing', 'general', '{\"source_file\": \"/fake/a.md\"}', "
                "'the lantern in the north tower')"
            )
        admin.close()

    @classmethod
    def tearDownClass(cls):
        admin = psycopg2.connect(DSN)
        admin.autocommit = True
        with admin.cursor() as c:
            c.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        admin.close()

    def setUp(self):
        import main

        self.main = main
        for p in (
            patch.dict(os.environ, {"MEMPALACE_POSTGRES_DSN": _with_search_path(DSN)}),
            patch.object(main, "_check_auth", lambda *_a, **_k: None),
        ):
            p.start()
            self.addCleanup(p.stop)

    def search(self):
        return TestClient(self.main.app).get("/search/fast", params={"q": "lantern", "limit": 3})

    def test_a_search_blocked_past_its_cap_answers_503_then_200_when_free(self):
        holder = psycopg2.connect(DSN)
        locked = threading.Event()
        try:
            with holder.cursor() as c:
                c.execute(f"LOCK TABLE {SCHEMA}.mempalace_drawers IN ACCESS EXCLUSIVE MODE")
            locked.set()
            t0 = time.monotonic()
            response = self.search()
            elapsed = time.monotonic() - t0
        finally:
            holder.rollback()
            holder.close()
        self.assertTrue(locked.is_set())
        self.assertEqual(response.status_code, 503, response.text)
        self.assertIn("QueryCanceled", response.json()["detail"])
        retry_after = response.headers.get("retry-after")
        self.assertTrue(retry_after and retry_after.isdigit() and int(retry_after) > 0, retry_after)
        self.assertGreaterEqual(elapsed, 4.5, "the statement must have run to its 5 s cap")
        self.assertLess(elapsed, 15, "one statement, one cap: no retry loop")

        response = self.search()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([hit["id"] for hit in response.json()], ["drawer_fake_01"])


if __name__ == "__main__":
    unittest.main()
