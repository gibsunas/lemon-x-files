#!/usr/bin/env python3
"""mirror_store — record witness and mirror hashes in SQLite.

The scheduler records mirror groups; this is the durable ledger for them. It
stores the same facts `lean.reassemble` returns, so a later proof can ask "who
built this module, on which platform, with which hashes, and did the mirrors
agree?" without replaying a build.

    python3 mirror_store.py --db mirrors.db init
    python3 mirror_store.py --db mirrors.db record --witnesses witnesses.json \
        --reassemble mirror.json
    python3 mirror_store.py --db mirrors.db show --module MirrorTest
    python3 mirror_store.py --db mirrors.db count

The ledger is append-only in practice: a witness row is keyed by
(module, fingerprint, olean_sha256, node), and a mirror row by its group
content. Re-recording the same facts is idempotent.
"""

import argparse
import hashlib
import hmac
import json
import os
import pathlib
import sqlite3
import sys
from datetime import datetime, timezone


SCHEMA = """
create table if not exists witness (
  module        text not null,
  node          text not null,
  platform      text,
  fingerprint   text not null,
  olean_sha256  text not null,
  source_sha256 text,
  toolchain     text,
  imports       text,
  speculative   integer not null default 0,
  recorded_at   text not null,
  primary key (module, fingerprint, olean_sha256, node)
);
create index if not exists witness_module_idx on witness(module);

create table if not exists mirror (
  id            text primary key,
  module        text not null,
  count         integer not null,
  nodes         text not null,
  platforms     text not null,
  fingerprints  text not null,
  olean_sha256  text not null,
  identical     integer not null,
  artifact_identical integer not null default 0,
  recorded_at   text not null
);
create index if not exists mirror_module_idx on mirror(module);

create table if not exists isotope (
  id            text primary key,
  family        text not null,
  version       integer not null,
  module        text not null,
  theorem       text,
  fingerprint   text not null,
  olean_sha256  text not null,
  platform      text not null,
  lean_version  text not null,
  lean_commit   text not null,
  mathlib_rev   text,
  address       text,
  built_on      text,
  signer        text,
  signature     text,
  signed        integer not null,
  created_at    text not null
);
create index if not exists isotope_triple_idx
  on isotope(module, lean_version, lean_commit, mathlib_rev, platform);

create table if not exists target (
  address           text primary key,
  module            text not null,
  theorem           text not null,
  statement_sha256  text not null,
  built_on          text not null,
  owner             text,
  snapshot          text,
  status            text not null,
  resolved_by       text,
  superseded_by     text,
  created_at        text not null
);
create index if not exists target_status_idx on target(status, owner);

create table if not exists retarget (
  from_address  text not null,
  to_address    text not null,
  parent        text,
  claim         text,
  created_at    text not null,
  primary key (from_address, to_address)
);

create table if not exists artifact (
  olean_sha256  text primary key,
  module        text not null,
  fingerprint   text,
  platform      text,
  toolchain     text,
  source_sha256 text,
  size          integer not null,
  store         text not null,
  locator       text not null,
  state         text not null,
  verified      integer not null default 0,
  pinned        integer not null default 0,
  local_path    text,
  created_at    text not null,
  last_used     text not null
);
create index if not exists artifact_module_idx
  on artifact(module, fingerprint, platform);
create index if not exists artifact_state_idx on artifact(state, pinned);

-- Coordinator / range-scan layer. Completed units are committed once and never
-- discarded: a crash, re-plan or topology change only reassigns uncommitted work.
create table if not exists plan (
  id                text primary key,
  goal_packet_sha   text not null,
  shard_count       integer not null,
  created_at        text not null
);

create table if not exists assignment (
  plan_id           text not null,
  module            text not null,
  shard             integer not null,
  node              text not null,
  primary key (plan_id, module)
);
create index if not exists assignment_shard_idx on assignment(plan_id, shard);

create table if not exists plan_unit (
  plan_id           text not null,
  unit_id           text not null,
  module            text not null,
  expected_sha256   text,
  shard             integer not null,
  primary key (plan_id, unit_id)
);
create index if not exists plan_unit_shard_idx on plan_unit(plan_id, shard);

create table if not exists scan_range (
  range_id          text primary key,
  plan_id           text not null,
  shard             integer not null,
  node              text,
  status            text not null,
  module_sha256     text,
  unit_count        integer not null default 0,
  attempts          integer not null default 0,
  elapsed_ms        integer,
  error_class       text,
  started_at        text,
  finished_at       text
);
create index if not exists scan_range_plan_idx on scan_range(plan_id, status);

-- Append-only test data: every x-lean tool call's input/output hashes and verdict.
create table if not exists observation (
  id                integer primary key autoincrement,
  range_id          text,
  tool              text not null,
  input_sha256      text,
  output_sha256     text,
  ok                integer not null,
  failure_class     text,
  elapsed_ms        integer,
  node              text,
  recorded_at       text not null
);
create index if not exists observation_range_idx on observation(range_id);

-- Overlap-safe coverage: union by declaration hash, never sum chunk counts.
create table if not exists coverage (
  declaration       text not null,
  sha256            text not null,
  checker           text not null,
  range_id          text,
  primary key (declaration, sha256, checker)
);

-- The commit gate. Once a unit's hash is committed, it is never recomputed.
create table if not exists commit_record (
  unit_id           text not null,
  sha256            text not null,
  node              text not null,
  toolchain         text,
  platform          text,
  committed_at      text not null,
  primary key (unit_id, sha256)
);
create index if not exists commit_record_sha_idx on commit_record(sha256);

-- Pre-index of frame ranges in the shared cache, keyed by module/chunk and hashes.
create table if not exists cache_index (
  goal_packet_sha   text not null,
  key               text not null,
  chunk_id          text,
  layer             text,
  sha256            text not null,
  frame_sha256      text,
  byte_start        integer,
  byte_end          integer,
  line_start        integer,
  line_end          integer,
  lines             integer,
  size              integer,
  path              text,
  state             text not null default 'cold',
  node              text,
  primary key (goal_packet_sha, key, sha256)
);
create index if not exists cache_index_chunk_idx on cache_index(chunk_id, state);

-- Work started after a unit's hash was already committed is wasted work.
create table if not exists work_log (
  unit_id           text not null,
  sha256            text not null,
  node              text not null,
  started_at        text not null,
  primary key (unit_id, sha256, node)
);
"""


def scalar(con, sql, params=()):
    """First column of the first row, for both sqlite3.Row and dict rows (psycopg)."""
    if getattr(con, "backend", "sqlite") != "sqlite":
        sql = sql.replace("?", "%s")
    row = con.execute(sql, params).fetchone()
    if row is None:
        return 0
    if hasattr(row, "values"):
        return next(iter(row.values()))
    return row[0]


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def precise_now():
    """Microsecond timestamp for commit/start ordering across SQLite and Postgres."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def connect(db):
    path = pathlib.Path(db).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=30.0)
    con.row_factory = sqlite3.Row
    # WAL lets many runners read the shared DB while the coordinator writes;
    # busy_timeout keeps a burst of commits from failing with "database is locked".
    con.execute("pragma journal_mode=wal")
    con.execute("pragma busy_timeout=30000")
    con.executescript(SCHEMA)
    cols = {row[1] for row in con.execute("pragma table_info(mirror)")}
    if "artifact_identical" not in cols:
        con.execute("alter table mirror add column artifact_identical integer not null default 0")
        con.commit()
    iso_cols = {row[1] for row in con.execute("pragma table_info(isotope)")}
    if "built_on" not in iso_cols:
        con.execute("alter table isotope add column built_on text")
        con.commit()
    target_cols = {row[1] for row in con.execute("pragma table_info(target)")}
    if "superseded_by" not in target_cols:
        con.execute("alter table target add column superseded_by text")
        con.commit()
    return con


def _witness_row(w):
    module = w.get("module")
    fingerprint = w.get("fingerprint")
    olean = w.get("olean_sha256")
    if not module or not fingerprint or not olean:
        raise ValueError("a witness needs module, fingerprint and olean_sha256")
    tool = w.get("toolchain")
    platform = w.get("platform")
    if isinstance(tool, dict) and tool.get("platform"):
        platform = platform or tool["platform"]
    return {
        "module": module,
        "node": w.get("node") or "unknown",
        "platform": platform or "unknown",
        "fingerprint": fingerprint,
        "olean_sha256": olean,
        "source_sha256": w.get("source_sha256"),
        "toolchain": canonical(tool) if tool is not None else None,
        "imports": canonical(w.get("imports") or []),
        "speculative": 1 if w.get("speculative") else 0,
        "recorded_at": now(),
    }


def record_witnesses(con, witnesses):
    rows = [_witness_row(w) for w in witnesses]
    con.executemany(
        """insert or ignore into witness
           (module, node, platform, fingerprint, olean_sha256, source_sha256,
            toolchain, imports, speculative, recorded_at)
           values (:module, :node, :platform, :fingerprint, :olean_sha256,
                   :source_sha256, :toolchain, :imports, :speculative, :recorded_at)""",
        rows,
    )
    con.commit()
    return len(rows)


def _group_id(m):
    payload = {
        "module": m.get("module"),
        "fingerprints": sorted(m.get("fingerprints") or []),
        "olean_sha256": sorted(m.get("olean_sha256") or []),
        "nodes": sorted(m.get("nodes") or []),
        "platforms": sorted(m.get("platforms") or []),
    }
    return hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()[:24]


def record_mirrors(con, result):
    groups = result.get("mirrors") or []
    rows = []
    for m in groups:
        if not m.get("module"):
            continue
        rows.append({
            "id": _group_id(m),
            "module": m["module"],
            "count": int(m.get("count") or 0),
            "nodes": canonical(m.get("nodes") or []),
            "platforms": canonical(m.get("platforms") or []),
            "fingerprints": canonical(m.get("fingerprints") or []),
            "olean_sha256": canonical(m.get("olean_sha256") or []),
            "identical": 1 if m.get("identical") else 0,
            "artifact_identical": 1 if m.get("artifact_identical") else 0,
            "recorded_at": now(),
        })
    con.executemany(
        """insert or replace into mirror
           (id, module, count, nodes, platforms, fingerprints, olean_sha256,
            identical, artifact_identical, recorded_at)
           values (:id, :module, :count, :nodes, :platforms, :fingerprints,
                   :olean_sha256, :identical, :artifact_identical, :recorded_at)""",
        rows,
    )
    con.commit()
    return len(rows)


def _json_field(value):
    try:
        return json.loads(value) if value is not None else None
    except ValueError:
        return value


def query(con, module=None, limit=200):
    where = ""
    params = []
    if module:
        where = " where module = ?"
        params.append(module)
    witnesses = []
    for row in con.execute(
        "select * from witness%s order by recorded_at desc, module limit ?" % where,
        params + [limit],
    ):
        d = dict(row)
        d["toolchain"] = _json_field(d.get("toolchain"))
        d["imports"] = _json_field(d.get("imports"))
        witnesses.append(d)
    mirrors = []
    for row in con.execute(
        "select * from mirror%s order by recorded_at desc, module limit ?" % where,
        params + [limit],
    ):
        d = dict(row)
        for key in ("nodes", "platforms", "fingerprints", "olean_sha256"):
            d[key] = _json_field(d.get(key))
        d["identical"] = bool(d["identical"])
        d["artifact_identical"] = bool(d.get("artifact_identical"))
        mirrors.append(d)
    return {"witnesses": witnesses, "mirrors": mirrors}


def _isotope_payload(record):
    payload = {
        "family": record.get("family") or "lean-isotope",
        "module": record.get("module"),
        "theorem": record.get("theorem"),
        "fingerprint": record.get("fingerprint"),
        "olean_sha256": record.get("olean_sha256"),
        "platform": record.get("platform"),
        "lean_version": record.get("lean_version"),
        "lean_commit": record.get("lean_commit"),
        "mathlib_rev": record.get("mathlib_rev"),
        "address": record.get("address"),
        "signer": record.get("signer"),
    }
    # The signed payload includes the chain. The address is the signature
    # prefix; changing any signed content changes the address.
    payload["built_on"] = sorted(record.get("built_on") or [])
    return payload


def sign_isotope(record, key):
    """HMAC-SHA256 over the canonical isotope payload, lab isotope style."""
    payload = canonical(_isotope_payload(record)).encode("utf-8")
    if key:
        signature = hmac.new(key, payload, hashlib.sha256).hexdigest()
        return "lean-isotope:" + signature[:16], signature, True
    digest = hashlib.sha256(payload).hexdigest()
    return "lean-isotope:" + digest[:16], None, False


def verify_isotope(record, key):
    if not key or not record.get("signature"):
        return False
    payload = canonical(_isotope_payload(record)).encode("utf-8")
    expected = hmac.new(key, payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, record["signature"])


def record_isotope(con, record, key=None, signer=None):
    """Store the metadata at the version triple, signed when a key is given."""
    module = record.get("module")
    fingerprint = record.get("fingerprint")
    olean = record.get("olean_sha256")
    platform = record.get("platform")
    lean_version = record.get("lean_version")
    lean_commit = record.get("lean_commit")
    if not all((module, fingerprint, olean, platform, lean_version, lean_commit)):
        raise ValueError("an isotope needs module, fingerprint, olean_sha256, platform, lean_version and lean_commit")
    payload = dict(record)
    payload.update({
        "family": record.get("family") or "lean-isotope",
        "signer": signer or record.get("signer") or "local",
        "theorem": record.get("theorem"),
        "mathlib_rev": record.get("mathlib_rev"),
        "address": record.get("address"),
        "built_on": sorted(record.get("built_on") or []),
    })
    isotope_id, signature, signed = sign_isotope(payload, key)
    payload.update({
        "id": isotope_id,
        "signature": signature,
        "signed": 1 if signed else 0,
        "created_at": now(),
    })
    row = dict(payload)
    row["version"] = 0
    row["built_on"] = canonical(payload.get("built_on") or [])
    con.execute(
        """insert or replace into isotope
           (id, family, version, module, theorem, fingerprint, olean_sha256,
            platform, lean_version, lean_commit, mathlib_rev, address, built_on,
            signer, signature, signed, created_at)
           values (:id, :family, :version, :module, :theorem, :fingerprint,
                   :olean_sha256, :platform, :lean_version, :lean_commit,
                   :mathlib_rev, :address, :built_on, :signer, :signature,
                   :signed, :created_at)""",
        row,
    )
    con.commit()
    return payload


def resolve_isotope(con, module, lean_version, lean_commit, mathlib_rev, platform, key=None):
    """Find the signed isotope at a version triple; verify it when a key is given."""
    rows = con.execute(
        """select * from isotope
            where module = ? and lean_version = ? and lean_commit = ? and platform = ?
              and (mathlib_rev = ? or mathlib_rev is null)
            order by created_at desc""",
        (module, lean_version, lean_commit, platform, mathlib_rev),
    )
    out = []
    for row in rows:
        d = dict(row)
        d["built_on"] = json.loads(d["built_on"]) if d.get("built_on") else []
        d["verified"] = verify_isotope(d, key) if key else None
        out.append(d)
    return out


def query_isotopes(con, module=None, limit=200):
    if module:
        rows = con.execute(
            "select * from isotope where module = ? order by created_at desc limit ?",
            (module, limit),
        )
    else:
        rows = con.execute(
            "select * from isotope order by created_at desc limit ?", (limit,)
        )
    out = []
    for row in rows:
        d = dict(row)
        d["built_on"] = json.loads(d["built_on"]) if d.get("built_on") else []
        out.append(d)
    return out


def record_targets(con, targets, owner=None, snapshot=None):
    rows = []
    for t in targets:
        address = t.get("address")
        if not address or not t.get("module") or not t.get("theorem"):
            raise ValueError("a target needs address, module and theorem")
        rows.append({
            "address": address,
            "module": t["module"],
            "theorem": t["theorem"],
            "statement_sha256": t.get("statement_sha256") or "",
            "built_on": canonical(t.get("built_on") or []),
            "owner": owner or t.get("owner"),
            "snapshot": snapshot or t.get("snapshot"),
            "status": "paradoxical",
            "resolved_by": None,
            "created_at": now(),
        })
    con.executemany(
        """insert or ignore into target
           (address, module, theorem, statement_sha256, built_on, owner, snapshot,
            status, resolved_by, created_at)
           values (:address, :module, :theorem, :statement_sha256, :built_on,
                   :owner, :snapshot, :status, :resolved_by, :created_at)""",
        rows,
    )
    con.commit()
    return len(rows)


def resolve_target(con, address, claim):
    cur = con.execute(
        "update target set status = 'resolved', resolved_by = ? where address = ?",
        (claim, address),
    )
    con.commit()
    return cur.rowcount


def query_targets(con, owner=None, status=None, limit=200):
    clauses = []
    params = []
    if owner:
        clauses.append("owner = ?")
        params.append(owner)
    if status:
        clauses.append("status = ?")
        params.append(status)
    where = (" where " + " and ".join(clauses)) if clauses else ""
    out = []
    for row in con.execute(
        "select * from target%s order by created_at desc limit ?" % where,
        params + [limit],
    ):
        d = dict(row)
        d["built_on"] = json.loads(d["built_on"]) if d.get("built_on") else []
        out.append(d)
    return out


def open_targets(con, owner=None):
    return query_targets(con, owner=owner, status="paradoxical")


def record_retarget(con, from_address, to_address, parent=None, claim=None):
    con.execute(
        """insert or replace into retarget
           (from_address, to_address, parent, claim, created_at)
           values (?, ?, ?, ?, ?)""",
        (from_address, to_address, parent, claim, now()),
    )
    con.execute(
        """update target set status = 'retargeted', superseded_by = ?
            where address = ? and status = 'paradoxical'""",
        (to_address, from_address),
    )
    con.commit()
    return 1


def trajectory(con, start, limit=100):
    path = []
    current = start
    seen = {current}
    while len(path) < limit:
        rows = con.execute(
            "select * from retarget where from_address = ? order by created_at",
            (current,),
        ).fetchall()
        if not rows:
            break
        for row in rows:
            d = dict(row)
            path.append(d)
            if d["to_address"] not in seen:
                seen.add(d["to_address"])
                current = d["to_address"]
                break
        else:
            break
    return path


def record_artifact(con, artifact):
    row = {
        "olean_sha256": artifact["olean_sha256"],
        "module": artifact["module"],
        "fingerprint": artifact.get("fingerprint"),
        "platform": artifact.get("platform"),
        "toolchain": canonical(artifact.get("toolchain")) if artifact.get("toolchain") is not None else None,
        "source_sha256": artifact.get("source_sha256"),
        "size": int(artifact.get("size") or 0),
        "store": artifact.get("store") or "file",
        "locator": artifact["locator"],
        "state": artifact.get("state") or "cold",
        "verified": 1 if artifact.get("verified") else 0,
        "pinned": 1 if artifact.get("pinned") else 0,
        "local_path": artifact.get("local_path"),
        "created_at": artifact.get("created_at") or now(),
        "last_used": now(),
    }
    con.execute(
        """insert into artifact
           (olean_sha256, module, fingerprint, platform, toolchain, source_sha256,
            size, store, locator, state, verified, pinned, local_path,
            created_at, last_used)
           values (:olean_sha256, :module, :fingerprint, :platform, :toolchain,
                   :source_sha256, :size, :store, :locator, :state, :verified,
                   :pinned, :local_path, :created_at, :last_used)
           on conflict(olean_sha256) do update set
             module=excluded.module, fingerprint=excluded.fingerprint,
             platform=excluded.platform, toolchain=excluded.toolchain,
             source_sha256=excluded.source_sha256, size=excluded.size,
             store=excluded.store, locator=excluded.locator,
             state=excluded.state, verified=excluded.verified,
             pinned=excluded.pinned, local_path=excluded.local_path,
             last_used=excluded.last_used""",
        row,
    )
    con.commit()
    return row


def query_artifacts(con, module=None, sha=None, platform=None, state=None, limit=200):
    clauses = []
    values = []
    if module:
        clauses.append("module = ?")
        values.append(module)
    if sha:
        clauses.append("olean_sha256 = ?")
        values.append(sha)
    if platform:
        clauses.append("platform = ?")
        values.append(platform)
    if state:
        clauses.append("state = ?")
        values.append(state)
    where = (" where " + " and ".join(clauses)) if clauses else ""
    rows = con.execute(
        "select * from artifact%s order by last_used desc limit ?" % where,
        values + [int(limit)],
    ).fetchall()
    out = []
    for row in rows:
        d = dict(row)
        d["toolchain"] = _json_field(d.get("toolchain"))
        d["verified"] = bool(d.get("verified"))
        d["pinned"] = bool(d.get("pinned"))
        out.append(d)
    return out


def mark_artifact(con, sha, state=None, pinned=None, local_path=None):
    if state is not None:
        con.execute("update artifact set state = ?, last_used = ? where olean_sha256 = ?",
                    (state, now(), sha))
    if pinned is not None:
        con.execute("update artifact set pinned = ?, last_used = ? where olean_sha256 = ?",
                    (1 if pinned else 0, now(), sha))
    if local_path is not None:
        con.execute("update artifact set local_path = ?, last_used = ? where olean_sha256 = ?",
                    (local_path, now(), sha))
    con.commit()
    return query_artifacts(con, sha=sha, limit=1)


# --- coordinator / range-scan helpers -------------------------------------


def shard_for_module(module, shard_count):
    """Stable virtual shard: depends on module and shard_count, never the node roster."""
    if shard_count < 1:
        raise ValueError("shard_count must be >= 1")
    return int(hashlib.sha256(module.encode("utf-8")).hexdigest()[:16], 16) % shard_count


def record_plan(con, plan_id, goal_packet_sha, shard_count):
    con.execute("insert or ignore into plan values (?, ?, ?, ?)",
                (plan_id, goal_packet_sha, int(shard_count), now()))
    con.commit()


def record_assignment(con, plan_id, rows):
    """rows: [{module, shard, node}] — reassigning a shard never invalidates commits."""
    con.executemany(
        "insert or replace into assignment (plan_id, module, shard, node) values (?, ?, ?, ?)",
        [(plan_id, r["module"], int(r["shard"]), r["node"]) for r in rows],
    )
    con.commit()


def record_plan_units(con, plan_id, rows):
    """rows: [{unit_id, module, expected_sha256?, shard}] — content-addressed work units."""
    con.executemany(
        """insert or replace into plan_unit
           (plan_id, unit_id, module, expected_sha256, shard) values (?, ?, ?, ?, ?)""",
        [(plan_id, r.get("unit_id") or r["module"], r["module"],
          r.get("expected_sha256"), int(r["shard"])) for r in rows],
    )
    con.commit()


def plan_units(con, plan_id, shard):
    return [dict(r) for r in con.execute(
        "select * from plan_unit where plan_id = ? and shard = ? order by unit_id",
        (plan_id, int(shard)),
    ).fetchall()]


def record_range(con, range_id, plan_id, shard, status, node=None, module_sha256=None,
                 unit_count=0, elapsed_ms=None, error_class=None, bump_attempts=True):
    """Commit a range state transition. A 'done' range is never downgraded."""
    cur = con.execute("select status, attempts from scan_range where range_id = ?", (range_id,))
    row = cur.fetchone()
    if row and row["status"] == "done":
        return False
    attempts = ((int(row["attempts"]) + (1 if bump_attempts else 0)) if row else 1)
    con.execute(
        """insert or replace into scan_range
           (range_id, plan_id, shard, node, status, module_sha256, unit_count,
            attempts, elapsed_ms, error_class, started_at, finished_at)
           values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (range_id, plan_id, int(shard), node, status, module_sha256, int(unit_count),
         attempts, elapsed_ms, error_class,
         now() if status in ("running", "done", "declined", "failed") else None,
         now() if status in ("done", "declined", "failed") else None),
    )
    con.commit()
    return True


def pending_ranges(con, plan_id, status="pending", limit=100):
    return [dict(r) for r in con.execute(
        "select * from scan_range where plan_id = ? and status = ? order by shard, range_id limit ?",
        (plan_id, status, int(limit)),
    ).fetchall()]


def record_observation(con, range_id, tool, ok, input_sha256=None, output_sha256=None,
                       failure_class=None, elapsed_ms=None, node=None):
    con.execute(
        """insert into observation
           (range_id, tool, input_sha256, output_sha256, ok, failure_class,
            elapsed_ms, node, recorded_at)
           values (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (range_id, tool, input_sha256, output_sha256, 1 if ok else 0,
         failure_class, elapsed_ms, node, now()),
    )
    con.commit()


def observations(con, range_id=None, limit=200):
    where = " where range_id = ?" if range_id else ""
    args = [range_id, int(limit)] if range_id else [int(limit)]
    return [dict(r) for r in con.execute(
        "select * from observation%s order by id desc limit ?" % where, args,
    ).fetchall()]


def record_coverage(con, rows):
    """rows: [{declaration, sha256, checker, range_id?}] — overlap is idempotent."""
    con.executemany(
        "insert or ignore into coverage (declaration, sha256, checker, range_id) values (?, ?, ?, ?)",
        [(r["declaration"], r["sha256"], r["checker"], r.get("range_id")) for r in rows],
    )
    con.commit()


def coverage_union(con, checker=None):
    """Distinct declarations covered; overlapping chunks are never summed."""
    where = " where checker = ?" if checker else ""
    args = [checker] if checker else []
    return int(scalar(con, "select count(distinct declaration) from coverage%s" % where, args))


def record_work_start(con, unit_id, sha256, node):
    con.execute("insert or ignore into work_log values (?, ?, ?, ?)",
                (unit_id, sha256, node, precise_now()))
    con.commit()


def record_commit(con, unit_id, sha256, node, toolchain=None, platform=None):
    """Idempotent commit gate. Returns False if this exact result was already committed."""
    cur = con.execute(
        "insert or ignore into commit_record values (?, ?, ?, ?, ?, ?)",
        (unit_id, sha256, node, toolchain, platform, precise_now()),
    )
    con.commit()
    return cur.rowcount == 1


def is_committed(con, unit_id, sha256):
    return bool(con.execute(
        "select 1 from commit_record where unit_id = ? and sha256 = ?",
        (unit_id, sha256),
    ).fetchone())


def record_cache_index(con, goal_packet_sha, entries):
    """entries: [{key, chunk_id?, sha256, frame_sha256?, byte_start?, byte_end?,
                 line_start?, line_end?, size?, path?, state?}]"""
    con.executemany(
        """insert or ignore into cache_index
           (goal_packet_sha, key, chunk_id, layer, sha256, frame_sha256, byte_start,
            byte_end, line_start, line_end, lines, size, path, state)
           values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [(goal_packet_sha, e["key"], e.get("chunk_id"), e.get("layer"),
          e.get("sha256") or e["uncompressed_sha256"],
          e.get("frame_sha256"), e.get("byte_start"), e.get("byte_end"),
          e.get("line_start"), e.get("line_end"), e.get("lines"),
          e.get("size"), e.get("path"), e.get("state", "cold")) for e in entries],
    )
    con.commit()


def cache_index_entries(con, goal_packet_sha, state=None):
    sql = "select * from cache_index where goal_packet_sha = ?"
    args = [goal_packet_sha]
    if state is not None:
        sql += " and state = ?"
        args.append(state)
    return [dict(r) for r in con.execute(sql + " order by coalesce(byte_start, 0), key", args).fetchall()]


def mark_cache_entry(con, goal_packet_sha, key, sha256, state="local", node=None):
    con.execute(
        "update cache_index set state = ?, node = ? where goal_packet_sha = ? and key = ? and sha256 = ?",
        (state, node, goal_packet_sha, key, sha256),
    )
    con.commit()


def wasted_work(con):
    """Work started after its (unit, sha) was already committed — must stay 0."""
    return int(scalar(con,
        """select count(*) from work_log w
           join commit_record c on c.unit_id = w.unit_id and c.sha256 = w.sha256
           where w.started_at > c.committed_at"""))


def counts(con):
    w = scalar(con, "select count(*) from witness")
    m = scalar(con, "select count(*) from mirror")
    ident = scalar(con, "select count(*) from mirror where identical = 1")
    iso = scalar(con, "select count(*) from isotope")
    signed = scalar(con, "select count(*) from isotope where signed = 1")
    targets = scalar(con, "select count(*) from target")
    open_targets = scalar(con, "select count(*) from target where status = 'paradoxical'")
    retargets = scalar(con, "select count(*) from retarget")
    artifacts = scalar(con, "select count(*) from artifact")
    cold = scalar(con, "select count(*) from artifact where state = 'cold'")
    pinned = scalar(con, "select count(*) from artifact where pinned = 1")
    cold_bytes = scalar(con, "select coalesce(sum(size),0) from artifact where state = 'cold'")
    return {
        "witnesses": int(w),
        "mirrors": int(m),
        "identical_mirrors": int(ident),
        "isotopes": int(iso),
        "signed_isotopes": int(signed),
        "targets": int(targets),
        "open_targets": int(open_targets),
        "retargets": int(retargets),
        "artifacts": int(artifacts),
        "cold_artifacts": int(cold),
        "pinned_artifacts": int(pinned),
        "cold_bytes": int(cold_bytes),
        "plans": int(scalar(con, "select count(*) from plan")),
        "ranges_done": int(scalar(con, "select count(*) from scan_range where status = 'done'")),
        "ranges_open": int(scalar(con, "select count(*) from scan_range where status != 'done'")),
        "observations": int(scalar(con, "select count(*) from observation")),
        "covered_declarations": coverage_union(con),
        "commits": int(scalar(con, "select count(*) from commit_record")),
        "wasted_work": wasted_work(con),
    }


def _read_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _read_key(path=None):
    raw = None
    if path:
        raw = pathlib.Path(path).expanduser().read_bytes().strip()
    elif os.environ.get("X_LEAN_ISOTOPE_KEY"):
        raw = os.environ["X_LEAN_ISOTOPE_KEY"].encode()
    if not raw:
        return None
    text = raw.decode("ascii", "ignore").strip()
    if text and len(text) % 2 == 0:
        try:
            return bytes.fromhex(text)
        except ValueError:
            pass
    return raw


def main(argv=None):
    ap = argparse.ArgumentParser(description="record witness and mirror hashes in SQLite")
    ap.add_argument("--db", default="mirrors.db")
    sub = ap.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the ledger")

    rec = sub.add_parser("record", help="record witnesses and/or a reassemble result")
    rec.add_argument("--witnesses", help="JSON list of witnesses")
    rec.add_argument("--reassemble", help="JSON result from lean.reassemble")

    show = sub.add_parser("show", help="print recorded rows")
    show.add_argument("--module")
    show.add_argument("--limit", type=int, default=200)

    sub.add_parser("count", help="print row counts")

    iso_rec = sub.add_parser("isotope-record", help="record a signed isotope at its version triple")
    iso_rec.add_argument("--file", required=True, help="JSON isotope record")
    iso_rec.add_argument("--key-file", help="raw or hex HMAC key; default X_LEAN_ISOTOPE_KEY")
    iso_rec.add_argument("--signer", default="local")

    iso_res = sub.add_parser("isotope-resolve", help="resolve the signed isotope for a version triple")
    iso_res.add_argument("--module", required=True)
    iso_res.add_argument("--lean-version", required=True)
    iso_res.add_argument("--lean-commit", required=True)
    iso_res.add_argument("--mathlib-rev", default=None)
    iso_res.add_argument("--platform", required=True)
    iso_res.add_argument("--key-file", help="raw or hex HMAC key; default X_LEAN_ISOTOPE_KEY")

    iso_show = sub.add_parser("isotope-show", help="print recorded isotopes")
    iso_show.add_argument("--module")
    iso_show.add_argument("--limit", type=int, default=200)

    tgt_rec = sub.add_parser("target-record", help="record unresolved target addresses")
    tgt_rec.add_argument("--file", required=True, help="JSON target collection or target list")
    tgt_rec.add_argument("--owner")
    tgt_rec.add_argument("--snapshot")

    tgt_res = sub.add_parser("target-resolve", help="mark a target resolved by a claim")
    tgt_res.add_argument("--address", required=True)
    tgt_res.add_argument("--claim", required=True)

    tgt_list = sub.add_parser("target-list", help="print recorded targets")
    tgt_list.add_argument("--owner")
    tgt_list.add_argument("--status", choices=["paradoxical", "resolved", "retargeted"])
    tgt_list.add_argument("--limit", type=int, default=200)

    tgt_re = sub.add_parser("target-retarget", help="record a target address move")
    tgt_re.add_argument("--from", dest="from_address", required=True)
    tgt_re.add_argument("--to", dest="to_address", required=True)
    tgt_re.add_argument("--parent")
    tgt_re.add_argument("--claim")

    tgt_tr = sub.add_parser("target-trajectory", help="walk a target retarget chain")
    tgt_tr.add_argument("--from", dest="from_address", required=True)

    art_list = sub.add_parser("artifact-list", help="print cold/local artifact records")
    art_list.add_argument("--module")
    art_list.add_argument("--sha")
    art_list.add_argument("--platform")
    art_list.add_argument("--state", choices=["cold", "local"])
    art_list.add_argument("--limit", type=int, default=200)

    args = ap.parse_args(argv)
    con = connect(args.db)
    try:
        if args.command == "init":
            print(json.dumps({"ok": True, "db": str(pathlib.Path(args.db).expanduser()), "schema": "mirror_store/v1"}))
        elif args.command == "record":
            out = {"witnesses": 0, "mirrors": 0}
            if args.witnesses:
                out["witnesses"] = record_witnesses(con, _read_json(args.witnesses))
            if args.reassemble:
                out["mirrors"] = record_mirrors(con, _read_json(args.reassemble))
            out["counts"] = counts(con)
            print(json.dumps(out))
        elif args.command == "show":
            print(json.dumps(query(con, args.module, args.limit), indent=2))
        elif args.command == "count":
            print(json.dumps(counts(con), indent=2))
        elif args.command == "artifact-list":
            print(json.dumps(query_artifacts(con, module=args.module, sha=args.sha,
                                             platform=args.platform, state=args.state,
                                             limit=args.limit), indent=2))
        elif args.command == "isotope-record":
            key = _read_key(args.key_file)
            record = _read_json(args.file)
            out = record_isotope(con, record, key=key, signer=args.signer)
            out["keyed"] = key is not None
            print(json.dumps(out, indent=2))
        elif args.command == "isotope-resolve":
            key = _read_key(args.key_file)
            rows = resolve_isotope(
                con, args.module, args.lean_version, args.lean_commit,
                args.mathlib_rev, args.platform, key=key,
            )
            print(json.dumps({"found": len(rows), "isotopes": rows}, indent=2))
        elif args.command == "isotope-show":
            print(json.dumps({"isotopes": query_isotopes(con, args.module, args.limit)}, indent=2))
        elif args.command == "target-record":
            data = _read_json(args.file)
            targets = data.get("targets") if isinstance(data, dict) else data
            n = record_targets(con, targets or [], owner=args.owner, snapshot=args.snapshot)
            print(json.dumps({"recorded": n, "counts": counts(con)}, indent=2))
        elif args.command == "target-resolve":
            n = resolve_target(con, args.address, args.claim)
            print(json.dumps({"resolved": n, "counts": counts(con)}, indent=2))
        elif args.command == "target-list":
            print(json.dumps({"targets": query_targets(con, args.owner, args.status, args.limit)}, indent=2))
        elif args.command == "target-retarget":
            record_retarget(con, args.from_address, args.to_address, args.parent, args.claim)
            print(json.dumps({"ok": True, "counts": counts(con)}, indent=2))
        elif args.command == "target-trajectory":
            print(json.dumps({"from": args.from_address,
                              "trajectory": trajectory(con, args.from_address)}, indent=2))
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
