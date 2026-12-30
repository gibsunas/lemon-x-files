#!/usr/bin/env python3
"""Database adapter for x-lean's coordinator/runner ledger.

SQLite (default, local or artifact-cached) and Postgres (GitHub Actions
`services:`) share the same SQL surface via translate(). Postgres claims use
`FOR UPDATE SKIP LOCKED`; SQLite uses `BEGIN IMMEDIATE`.
"""

import re

import mirror_store


PRIMARY_KEYS = {
    "witness": ("module", "fingerprint", "olean_sha256", "node"),
    "mirror": ("id",),
    "isotope": ("id",),
    "target": ("address",),
    "retarget": ("from_address", "to_address"),
    "artifact": ("olean_sha256",),
    "plan": ("id",),
    "assignment": ("plan_id", "module"),
    "plan_unit": ("plan_id", "unit_id"),
    "scan_range": ("range_id",),
    "coverage": ("declaration", "sha256", "checker"),
    "commit_record": ("unit_id", "sha256"),
    "work_log": ("unit_id", "sha256", "node"),
}

PG_SCHEMA = mirror_store.SCHEMA.replace("integer primary key autoincrement",
                                        "bigserial primary key")


def translate(sql, backend="postgres"):
    """Translate the SQLite SQL subset used by x-lean to Postgres SQL."""
    if backend == "sqlite":
        return sql
    out = sql.replace("?", "%s")
    # Named parameters :foo -> %(foo)s (postgresql driver style).
    out = re.sub(r"(?<!:):([A-Za-z_][A-Za-z0-9_]*)", r"%(\1)s", out)
    m = re.match(r"^\s*insert or ignore into\s+(\w+)", out, re.I)
    if m:
        out = re.sub(r"^\s*insert or ignore into", "insert into", out, count=1, flags=re.I)
        return out.rstrip().rstrip(";") + " on conflict do nothing"
    m = re.match(r"^\s*insert or replace into\s+(\w+)", out, re.I)
    if m:
        table = m.group(1)
        pk = PRIMARY_KEYS.get(table)
        if not pk:
            raise ValueError("no primary key declared for %s" % table)
        out = re.sub(r"^\s*insert or replace into", "insert into", out, count=1, flags=re.I)
        cm = re.search(r"\(([^)]+)\)\s*values", out, re.I | re.S)
        cols = [c.strip() for c in cm.group(1).split(",")] if cm else []
        updates = ", ".join("%s = excluded.%s" % (c, c) for c in cols if c not in pk)
        return (out.rstrip().rstrip(";")
                + " on conflict (%s) do update set %s" % (", ".join(pk), updates))
    return re.sub(r"^\s*begin immediate\b", "begin", out, flags=re.I)


class SqliteDB:
    """Thin wrapper giving sqlite3.Connection a uniform backend attribute."""

    backend = "sqlite"

    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, params=()):
        return self.raw.execute(sql, params)

    def executemany(self, sql, seq):
        return self.raw.executemany(sql, seq)

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        self.raw.close()


class PgDB:
    """Thin psycopg3 / psycopg2 wrapper exposing the sqlite3 subset used by x-lean."""

    backend = "postgres"

    def __init__(self, raw, cur=None):
        if cur is None:
            import psycopg2.extras  # optional dependency; only needed for Postgres
            cur = raw.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        self.raw = raw
        self._cur = cur

    def execute(self, sql, params=()):
        stmt = translate(sql, "postgres")
        if stmt.strip().lower().startswith("pragma "):
            return self._cur
        return self._cur.execute(stmt, params or None)

    def executemany(self, sql, seq):
        return self._cur.executemany(translate(sql, "postgres"), seq)

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        self._cur.close()
        self.raw.close()


def _connect_pg(dsn):
    """Prefer psycopg3 (psycopg[binary]), fall back to psycopg2."""
    try:
        import psycopg
        from psycopg.rows import dict_row
        raw = psycopg.connect(dsn)
        return PgDB(raw, raw.cursor(row_factory=dict_row))
    except ImportError:
        import psycopg2
        import psycopg2.extras
        raw = psycopg2.connect(dsn)
        return PgDB(raw, raw.cursor(cursor_factory=psycopg2.extras.RealDictCursor))


def connect(dsn):
    """SQLite path, or a Postgres DSN (postgres://… / postgresql://… / dbname=…)."""
    text = str(dsn)
    if text.startswith(("postgres://", "postgresql://")) or text.startswith("dbname="):
        db = _connect_pg(text)
        db.execute(PG_SCHEMA)
        db.commit()
        return db
    return SqliteDB(mirror_store.connect(text))
