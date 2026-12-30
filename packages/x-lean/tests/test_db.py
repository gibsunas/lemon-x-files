#!/usr/bin/env python3
"""Tests for the SQLite/Postgres DB adapter and claim SQL translation."""

import pathlib
import sys
import tempfile
import types
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import coordinator  # noqa: E402
import db  # noqa: E402
import mirror_store  # noqa: E402
import runner  # noqa: E402


class FakeCursor:
    def __init__(self, log):
        self.log = log

    def execute(self, sql, params=None):
        self.log.append((sql, params))
        return self

    def executemany(self, sql, seq):
        self.log.append((sql, list(seq)))
        return self

    def close(self):
        pass


class FakeRaw:
    def __init__(self):
        self.log = []

    def cursor(self, cursor_factory=None, **kwargs):
        return FakeCursor(self.log)

    def commit(self):
        self.log.append(("commit", None))

    def rollback(self):
        self.log.append(("rollback", None))

    def close(self):
        self.log.append(("close", None))


class DbTest(unittest.TestCase):
    def test_sqlite_translation_is_identity(self):
        sql = "insert or ignore into plan values (?, ?, ?, ?)"
        self.assertEqual(db.translate(sql, "sqlite"), sql)

    def test_postgres_translation_of_positional_and_named_params(self):
        self.assertEqual(db.translate("select * from plan where id = ?", "postgres"),
                         "select * from plan where id = %s")
        self.assertEqual(db.translate("insert into witness values (:id, :module)", "postgres"),
                         "insert into witness values (%(id)s, %(module)s)")

    def test_postgres_translation_of_ignore_and_replace(self):
        self.assertEqual(
            db.translate("insert or ignore into commit_record values (?, ?, ?)", "postgres"),
            "insert into commit_record values (%s, %s, %s) on conflict do nothing",
        )
        self.assertEqual(
            db.translate("begin immediate", "postgres"), "begin",
        )
        up = db.translate(
            """insert or replace into scan_range (range_id, plan_id, status)
               values (?, ?, ?)""", "postgres",
        )
        self.assertIn("on conflict (range_id) do update set", up)
        self.assertIn("plan_id = excluded.plan_id", up)
        self.assertIn("status = excluded.status", up)
        self.assertNotIn("range_id = excluded.range_id", up)

    def test_pg_adapter_runs_schema_and_translates_statements(self):
        fake_psycopg2 = types.ModuleType("psycopg2")
        extras = types.ModuleType("psycopg2.extras")
        extras.RealDictCursor = object
        fake_psycopg2.extras = extras
        raw = FakeRaw()
        fake_psycopg2.connect = lambda dsn: raw
        old = {k: sys.modules.get(k) for k in ("psycopg2", "psycopg2.extras")}
        sys.modules["psycopg2"] = fake_psycopg2
        sys.modules["psycopg2.extras"] = extras
        try:
            con = db.connect("postgresql://user@localhost/xlean")
            self.assertEqual(con.backend, "postgres")
            con.execute("insert or ignore into plan values (?, ?, ?, ?)", ("p", "g", 8, "t"))
            con.commit()
            self.assertTrue(any("bigserial primary key" in s for s, _ in raw.log))
            self.assertTrue(any("on conflict do nothing" in s for s, _ in raw.log))
            self.assertTrue(any(s == "commit" for s, _ in raw.log))
            con.close()
        finally:
            for k, v in old.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

    def test_pg_adapter_supports_psycopg3(self):
        fake = types.ModuleType("psycopg")
        rows = types.ModuleType("psycopg.rows")
        rows.dict_row = object
        fake.rows = rows
        raw = FakeRaw()
        fake.connect = lambda dsn: raw
        old = {k: sys.modules.get(k) for k in ("psycopg", "psycopg.rows", "psycopg2")}
        sys.modules["psycopg"] = fake
        sys.modules["psycopg.rows"] = rows
        sys.modules.pop("psycopg2", None)
        try:
            con = db.connect("postgresql://user@localhost/xlean")
            self.assertEqual(con.backend, "postgres")
            con.execute("insert or ignore into commit_record values (?, ?, ?)", ("u", "s", "n"))
            con.commit()
            self.assertTrue(any("on conflict do nothing" in s for s, _ in raw.log))
            con.close()
        finally:
            for k, v in old.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

    def test_postgres_claims_use_skip_locked(self):
        raw = FakeRaw()

        class PGProbe:
            backend = "postgres"

            def execute(self, sql, params=()):
                raw.log.append((db.translate(sql, "postgres"), params))
                return self

            def commit(self):
                pass

            def rollback(self):
                pass

            def fetchall(self):
                return []

        coordinator.next_task(PGProbe(), "p1", "r0")
        self.assertTrue(any("for update skip locked" in s for s, _ in raw.log))

    def test_dict_rows_do_not_break_count_queries(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "dict.db"
            init = mirror_store.connect(path)
            init.close()
            raw = sqlite3.connect(str(path))
            raw.row_factory = sqlite3.Row

            class DictCursor:
                def __init__(self, cur):
                    self._cur = cur

                def fetchone(self):
                    row = self._cur.fetchone()
                    return dict(row) if row is not None else None

                def fetchall(self):
                    return [dict(r) for r in self._cur.fetchall()]

                def __iter__(self):
                    return iter(self.fetchall())

                @property
                def rowcount(self):
                    return self._cur.rowcount

            class DictCon:
                backend = "sqlite"

                def __init__(self, conn):
                    self._con = conn

                def execute(self, sql, params=()):
                    return DictCursor(self._con.execute(sql, params))

                def executemany(self, sql, seq):
                    return DictCursor(self._con.executemany(sql, seq))

                def commit(self):
                    self._con.commit()

                def rollback(self):
                    self._con.rollback()

            con = DictCon(raw)
            try:
                units = [{"unit_id": "U%d" % i, "module": "M.U%d" % i,
                          "expected_sha256": "%064x" % (i + 1)} for i in range(4)]
                coordinator.make_plan(con, "p1", "g" * 64, 1, ["r0"], units)
                packet = coordinator.next_task(con, "p1", "r0")
                res = [{"unit_id": u["unit_id"], "sha256": u["expected_sha256"]}
                       for u in packet["units"]]
                mirror_store.record_coverage(con, [
                    {"declaration": u["unit_id"], "sha256": u["sha256"], "checker": "con-ron"}
                    for u in res
                ])
                coordinator.commit_task(con, packet, {"units": res})
                rep = coordinator.report(con, "p1")
                self.assertEqual(rep["commits"], 4)
                self.assertEqual(rep["covered"], 4)
                self.assertEqual(rep["wasted_work"], 0)
                self.assertEqual(mirror_store.counts(con)["commits"], 4)
            finally:
                raw.close()

    def test_full_loop_through_db_connect_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            dsn = str(pathlib.Path(tmp) / "mirrors.db")
            con = db.connect(dsn)
            try:
                self.assertEqual(con.backend, "sqlite")
                units = [{"unit_id": "U%02d" % i, "module": "M.U%02d" % i,
                          "expected_sha256": "%064x" % (i + 1)} for i in range(24)]
                coordinator.make_plan(con, "p1", "g" * 64, 8, ["r0", "r1"], units)
                cas, calls = {}, []
                while True:
                    packet = coordinator.next_task(con, "p1")
                    if packet is None:
                        break
                    def ex(u, calls=calls):
                        calls.append(u["unit_id"])
                        return {"unit_id": u["unit_id"], "sha256": u["expected_sha256"]}
                    runner.run_packet(con, packet, ex, cas=cas)
                rep = coordinator.report(con, "p1")
                self.assertEqual(rep["done"], rep["ranges"])
                self.assertEqual(rep["commits"], 24)
                self.assertEqual(rep["wasted_work"], 0)
                self.assertEqual(len(calls), 24)
            finally:
                con.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
