"""The nightly palace-secrets write: one drawer that cannot be written fails alone, and the next run tries it first.

Its hits were one page, all or nothing: a row that changed during the probe wait (up to 20 minutes) left every hit of
that night raw, and with two shards a day passed before the same rows were read again (Flow 5f5264de, Oracle on pd#477).
body() runs for real on the fake tables of test_refile_page_is_one_transaction, whose transaction rolls back.
"""

from __future__ import annotations

import collections
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_refile_page_is_one_transaction as page  # noqa: E402

psec, TOKEN, SHARED, PRIVATE = page.psec, page.TOKEN, page.SHARED, page.PRIVATE
CLOSETS = "mempalace_closets"
MARK = "[redacted token sha256:0a1b2c3d]"


def strong(text, _passes, _placeholder):
    n = (text or "").count(TOKEN)
    return (text or "").replace(TOKEN, MARK), collections.Counter({"token": n} if n else {})


def ids_in(shard, count, prefix="d"):
    """Drawer ids of one of two shards, in id order."""
    return sorted([i for i in (f"{prefix}{n:03d}" for n in range(200)) if psec.slice_of(i, 2) == shard][:count])


class Conn(page.Conn):
    closed = False

    def __init__(self, **tables):
        closets = tables.pop(CLOSETS, [])
        super().__init__(**tables)
        self.data[CLOSETS] = {did: [w, doc, meta, 1] for did, w, doc, meta in closets}

    def close(self):
        pass

    def execute(self, sql, params=None):
        table = next((t for t in psec.TABLES if f" {t} " in f"{sql} "), None)
        picked = None
        if "mod(get_byte" in sql:
            last, n, k, limit = params
            picked = [i for i in sorted(self.data[table]) if i > last and psec.slice_of(i, n) == k][:limit]
        elif "'source_file' = ANY" in sql:
            links, last, limit = params
            rows = self.data[table]
            picked = [i for i in sorted(rows) if i > last and rows[i][2].get("source_file") in links][:limit]
        elif "id = ANY" in sql and "FOR UPDATE" not in sql:
            picked = [i for i in sorted(self.data[table]) if i in params[0]]
        elif table == CLOSETS:
            return self._closets(sql, params)
        if picked is None:
            return super().execute(sql, params)
        res = mock.MagicMock()
        res.fetchall.return_value = [self._row(table, i) for i in picked]
        return res

    def _closets(self, sql, params):
        """The parent knows two tables: lend it the closets under a name it knows."""
        real = self.data[PRIVATE]
        self.data[PRIVATE] = self.data[CLOSETS]
        try:
            return super().execute(sql.replace(CLOSETS, PRIVATE), params)
        finally:
            self.data[PRIVATE] = real


class Nightly(page.Case):
    def setUp(self):
        super().setUp()
        self.lines, self.during_wait = [], lambda: None
        self.shard = 0
        for p in (
            mock.patch.dict(os.environ, {"PALACE_SECRETS_REDACT": "1"}),
            mock.patch.object(psec, "TABLES", (CLOSETS, PRIVATE, SHARED)),
            mock.patch.object(psec, "SHARDS", 2),
            mock.patch.object(psec, "today_shard", lambda: self.shard),
            mock.patch.object(psec, "strong_redact", strong),
            mock.patch.object(psec, "probe_start", lambda key, pdir: ({}, None, None)),
            mock.patch.object(psec, "probe_wait", lambda *a: self.during_wait() or ("not measured", "stub")),
            mock.patch.object(psec, "entity_scan", lambda *a: (0, 0, 0, 0)),
            mock.patch.object(psec, "probe_cleanup", lambda *a: 0),
            mock.patch.object(psec, "emit", lambda name, text: self.lines.append(text)),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.pending = self.state / "run" / "not-redacted.json"

    def night(self, conn, shard=0, during_wait=None):
        """One run: (its line, its stderr)."""
        self.shard, self.during_wait = shard, during_wait or (lambda: None)
        self.pg.connect.return_value = conn
        err = io.StringIO()
        with redirect_stderr(err):
            psec.body()
        out = self.lines[-1]
        self.assertNotIn(TOKEN, out + err.getvalue())
        return out, err.getvalue()

    def owe(self, *rows):
        self.pending.parent.mkdir(parents=True, exist_ok=True)
        self.pending.write_text(json.dumps([list(r) for r in rows]))

    def owed(self):
        return sorted(tuple(x) for x in json.loads(self.pending.read_text()))

    @staticmethod
    def raw(conn):
        return sorted(i for rows in conn.data.values() for i, r in rows.items() if TOKEN in r[1])

    @staticmethod
    def rows(ids, **meta):
        return [(i, "w", f"x {TOKEN}", dict(meta)) for i in ids]


def bump(conn, table, did):
    """Someone else writes the row between the scan and the redaction."""
    return lambda: conn.data[table][did].__setitem__(3, 9)


class OneDrawerFailsAlone(Nightly):
    def test_a_row_that_changed_since_the_scan_leaves_only_itself_raw(self):
        a, b, c = ids_in(0, 3)
        conn = Conn(**{SHARED: self.rows([a, b]), PRIVATE: self.rows([c])})
        out, _err = self.night(conn, during_wait=bump(conn, SHARED, b))
        self.assertEqual(self.raw(conn), [b])
        self.assertIn("2 redacted, 1 NOT redacted", out)
        self.assertTrue(out.startswith("CHECK palace-secrets fail"), out)
        self.assertEqual(self.owed(), [(SHARED, b)])

    def test_a_split_across_tables_stays_whole(self):
        p, q, d = ids_in(0, 3)
        half = {"parent_drawer_id": "p", "split_total": 2}
        conn = Conn(**{SHARED: self.rows([p], **half) + self.rows([d]), PRIVATE: self.rows([q], **half)})
        out, _err = self.night(conn, during_wait=bump(conn, PRIVATE, q))
        self.assertEqual(self.raw(conn), sorted([p, q]))
        self.assertIn("1 redacted, 2 NOT redacted", out)
        self.assertEqual(self.owed(), sorted([(SHARED, p), (PRIVATE, q)]))

    def test_a_closet_and_its_drawers_keep_their_link(self):
        c, d, other, plain = ids_in(0, 4)
        link = {"source_file": f"/x/{TOKEN}.md"}
        for changed, table in ((d, SHARED), (c, CLOSETS)):
            with self.subTest(table):
                conn = Conn(
                    **{
                        CLOSETS: self.rows([c], **link),
                        SHARED: self.rows([d], **link) + self.rows([other, plain], source_file="/x/a.md"),
                    }
                )
                self.night(conn, during_wait=bump(conn, table, changed))
                self.assertEqual(self.raw(conn), sorted([c, d]))
                self.assertEqual(conn.data[CLOSETS][c][2]["source_file"], link["source_file"])

    def test_rows_that_only_share_an_unchanged_file_are_not_held_back(self):
        a, b = ids_in(0, 2)
        conn = Conn(**{SHARED: self.rows([a, b], source_file="/x/a.md")})
        self.night(conn, during_wait=bump(conn, SHARED, a))
        self.assertEqual(self.raw(conn), [a])

    def test_a_split_and_a_link_that_share_a_row_are_one_unit(self):
        a, b, c = ids_in(0, 3)
        split, link = {"parent_drawer_id": "p"}, {"source_file": f"/x/{TOKEN}.md"}
        conn = Conn(
            **{SHARED: self.rows([a], **split) + self.rows([b], **link) + self.rows([c], **split, **link)}
        )
        self.night(conn, during_wait=bump(conn, SHARED, a))
        self.assertEqual(self.raw(conn), [a, b, c])

    def test_a_merge_of_two_units_draws_in_no_other_row(self):
        def hit(did, **meta):
            return (SHARED, did, "w", "x", meta, {}, ())

        split, link = {"parent_drawer_id": "p"}, {"source_file": f"/x/{MARK}.md"}
        found = [hit("a", **split), hit("b", **link), hit("c"), hit("d", **split, **link), hit("e"), hit("f", **split)]
        units = psec._write_units(found)
        self.assertEqual(sorted(sorted(r[1] for r in u) for u in units), [["a", "b", "d", "f"], ["c"], ["e"]])
        # the unit merged away had a second key: a later row with that key still finds its unit
        other = {"parent_drawer_id": "q"}
        found = [hit("a", **split), hit("b", **other, **link), hit("c", **split, **link), hit("d", **other)]
        self.assertEqual([sorted(r[1] for r in u) for u in psec._write_units(found)], [["a", "b", "c", "d"]])

    def test_an_update_that_fails_every_time_fails_its_drawer_only(self):
        a, b = ids_in(0, 2)
        conn = Conn(**{SHARED: self.rows([a, b])})

        def boom(_table, did):
            if did == a:
                raise ValueError(TOKEN)

        conn.on_update = boom
        self.night(conn)
        self.assertEqual(self.raw(conn), [a])

    def test_an_embedder_that_raises_on_one_text_fails_that_drawer_only(self):
        a, b = ids_in(0, 2)
        conn = Conn(**{SHARED: self.rows([b]) + [(a, "w", f"poison {TOKEN}", {})]})

        def embed(docs):
            if any("poison" in d for d in docs):
                raise ValueError(TOKEN)  # not a RuntimeError: an embedder raises what it likes
            return [[0.0] for _ in docs]

        self.embed = embed
        out, _err = self.night(conn)
        self.assertEqual(self.raw(conn), [a])
        self.assertIn("1 redacted, 1 NOT redacted", out)

    def test_a_night_with_no_trouble_is_one_transaction(self):
        conn = Conn(**{SHARED: self.rows(ids_in(0, 3))})
        out, _err = self.night(conn)
        self.assertIn("3 redacted;", out)
        self.assertEqual(conn.events.count("begin"), 1)
        self.assertEqual(self.owed(), [])

    def test_the_second_try_stops_at_its_time_limit(self):
        ids = ids_in(0, 5)
        conn = Conn(**{SHARED: self.rows(ids)})
        clock = [0.0]

        def slow(docs):
            clock[0] += 200
            if len(docs) > 1:
                raise OSError("down")
            return [[0.0] for _ in docs]

        self.embed = slow
        with mock.patch.object(psec.time, "monotonic", lambda: clock[0]), mock.patch.object(
            psec, "RETRY_BUDGET_S", 300, create=True
        ):
            out, err = self.night(conn)
        self.assertIn("2 redacted, 3 NOT redacted", out)
        self.assertEqual([i for _t, i in self.owed()], self.raw(conn))
        self.assertIn("3 rows not tried again", err)

    def test_a_lost_connection_ends_the_second_try(self):
        conn = Conn(**{SHARED: self.rows(ids_in(0, 4))})

        def lost(_table, _did):
            conn.closed = True
            raise OSError("server closed the connection")

        conn.on_update = lost
        out, _err = self.night(conn)
        self.assertEqual(conn.events.count("begin"), 1)
        self.assertIn("0 redacted, 4 NOT redacted", out)
        self.assertEqual(len(self.owed()), 4)


class CarriedToTheNextRun(Nightly):
    def test_a_failed_row_is_redacted_by_the_next_run_whatever_its_shard(self):
        a, b = ids_in(0, 2)
        conn = Conn(**{SHARED: self.rows([a, b])})
        self.night(conn, during_wait=bump(conn, SHARED, b))
        self.assertEqual(self.raw(conn), [b])
        out, _err = self.night(conn, shard=1)
        self.assertEqual(self.raw(conn), [])
        self.assertIn("1 hits in drawers", out)
        self.assertEqual(self.owed(), [])

    def test_a_carried_row_of_todays_shard_is_counted_once(self):
        (a,) = ids_in(0, 1)
        conn = Conn(**{SHARED: self.rows([a])})
        self.night(conn, during_wait=bump(conn, SHARED, a))
        out, _err = self.night(conn, shard=0)
        self.assertIn("1 hits in drawers", out)
        self.assertIn("1 redacted;", out)

    def test_a_carried_closet_brings_the_drawer_it_links_to(self):
        c, d = ids_in(0, 2)
        link = {"source_file": f"/x/{TOKEN}.md"}
        conn = Conn(**{CLOSETS: self.rows([c], **link), SHARED: self.rows([d], **link)})
        self.owe((CLOSETS, c))
        self.night(conn, shard=1)  # neither row is in today's shard
        self.assertEqual(self.raw(conn), [])

    def test_a_carried_row_that_is_gone_or_clean_is_dropped(self):
        a, b = ids_in(0, 2)
        conn = Conn(**{SHARED: [(b, "w", "clean", {})]})
        self.owe((SHARED, a), (SHARED, b))
        out, _err = self.night(conn, shard=1)
        self.assertIn("0 hits in drawers", out)
        self.assertEqual(self.owed(), [])

    def test_a_run_that_stops_before_the_write_leaves_its_hits_to_the_next(self):
        a, b = ids_in(0, 2)
        conn = Conn(**{SHARED: self.rows([a, b])})

        def stop():
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.night(conn, during_wait=stop)
        self.assertEqual(self.owed(), [(SHARED, a), (SHARED, b)])
        self.night(conn, shard=1)
        self.assertEqual(self.raw(conn), [])

    def test_a_scan_that_fails_keeps_what_was_owed(self):
        (a,) = ids_in(0, 1)
        conn = Conn(**{SHARED: self.rows([a])})
        self.owe((SHARED, a))
        with mock.patch.object(psec, "scan", side_effect=OSError("no")):
            out, _err = self.night(conn, shard=1)
        self.assertIn("scan failed", out)
        self.assertEqual(self.owed(), [(SHARED, a)])

    def test_a_report_only_run_counts_the_carried_row_and_keeps_it(self):
        (a,), (b,) = ids_in(0, 1), ids_in(1, 1)
        conn = Conn(**{SHARED: self.rows([a, b])})
        self.owe((SHARED, a))
        with mock.patch.dict(os.environ, {"PALACE_SECRETS_REDACT": ""}):
            out, _err = self.night(conn, shard=1)
        self.assertIn("2 hits in drawers", out)
        self.assertEqual(self.raw(conn), sorted([a, b]))
        self.assertEqual(self.owed(), [(SHARED, a)])

    def test_the_file_holds_ids_only_and_is_private(self):
        (a,) = ids_in(0, 1)
        conn = Conn(**{SHARED: self.rows([a])})
        self.night(conn, during_wait=bump(conn, SHARED, a))
        self.assertEqual(json.loads(self.pending.read_text()), [[SHARED, a]])
        self.assertEqual(self.pending.stat().st_mode & 0o777, 0o600)

    def test_a_file_that_cannot_be_used_is_said_and_never_reaches_sql(self):
        (a,) = ids_in(0, 1)
        self.pending.parent.mkdir(parents=True)
        for text in ("{", "7", '[["pg_authid; --", "x"]]', f'[["{SHARED}", 7]]', f'[["{SHARED}"]]', "[7]"):
            with self.subTest(text):
                conn = Conn(**{SHARED: self.rows([a])})
                self.pending.write_text(text)
                out, err = self.night(conn)
                self.assertIn("1 redacted;", out)
                self.assertIn("not-redacted.json", err)
                self.assertEqual(self.owed(), [])

    def test_a_file_that_cannot_be_written_does_not_stop_the_redaction(self):
        (a,) = ids_in(0, 1)
        conn = Conn(**{SHARED: self.rows([a])})
        self.pending.mkdir(parents=True)  # a directory in its place
        _out, err = self.night(conn)
        self.assertEqual(self.raw(conn), [])
        self.assertIn("not-redacted.json", err)


if __name__ == "__main__":
    unittest.main()
