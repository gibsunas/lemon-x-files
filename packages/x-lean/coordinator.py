#!/usr/bin/env python3
"""Coordinator for lossless, non-conflicting multi-runner x-lean scans.

A plan maps content-addressed units to stable virtual shards, and shards to
nodes. Scaling the node roster reassigns shards without moving any module or
invalidating any commit. Runners claim one range at a time, commit each unit
as soon as it finishes, and never lose completed work on a crash.

SQLite here is the local/authoritative store; the same SQL shape maps directly
to a Postgres service (`FOR UPDATE SKIP LOCKED` for `next_task`).
"""

import datetime
import hashlib
import sys

import db
import mirror_store


class Refused(Exception):
    def __init__(self, code, message):
        super().__init__("%s: %s" % (code, message))
        self.code = code


def q(con, sql):
    """Translate placeholders for the connection's backend."""
    return db.translate(sql, getattr(con, "backend", "sqlite"))


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def packet_sha256(packet):
    """Identity of a task packet: goal, plan, range, assigned node and input set."""
    payload = {
        "plan_id": packet["plan_id"],
        "range_id": packet["range_id"],
        "shard": packet["shard"],
        "node": packet["node"],
        "goal_packet_sha": packet["goal_packet_sha"],
        "module_sha256": packet["module_sha256"],
    }
    return sha256_text(mirror_store.canonical(payload))


def make_plan(con, plan_id, goal_packet_sha, shard_count, nodes, units, assignments=None):
    """Create a plan from content-addressed units.

    units: [{unit_id?, module, expected_sha256?}]
    assignments: optional {shard: node} overrides for cache-aware placement.
    """
    if not nodes:
        raise Refused("REQUEST_INVALID", "a plan needs at least one node")
    if con.execute(q(con, "select 1 from plan where id = ?"), (plan_id,)).fetchone():
        raise Refused("PLAN_EXISTS", "plan %s is immutable; use rebalance or a new plan_id" % plan_id)
    shard_map = dict(assignments or {})
    rows = []
    for u in units:
        unit_id = u.get("unit_id") or u["module"]
        shard = mirror_store.shard_for_module(unit_id, shard_count)
        node = shard_map.get(shard) or nodes[shard % len(nodes)]
        rows.append({
            "unit_id": unit_id, "module": u["module"],
            "expected_sha256": u.get("expected_sha256"),
            "shard": shard, "node": node,
        })
    mirror_store.record_plan(con, plan_id, goal_packet_sha, shard_count)
    mirror_store.record_plan_units(con, plan_id, rows)
    mirror_store.record_assignment(con, plan_id, [
        {"module": r["module"], "shard": r["shard"], "node": r["node"]} for r in rows
    ])
    by_shard = {}
    for r in rows:
        by_shard.setdefault(r["shard"], []).append(r)
    for shard, group in sorted(by_shard.items()):
        node = group[0]["node"]
        # Module set hash: the exact input the runner is allowed to work on.
        digest = sha256_text(mirror_store.canonical(
            sorted((r["unit_id"], r.get("expected_sha256") or "") for r in group)
        ))
        mirror_store.record_range(
            con, "%s:s%d" % (plan_id, shard), plan_id, shard, "pending",
            node=node, module_sha256=digest, unit_count=len(group),
        )
    return {"plan_id": plan_id, "shards": len(by_shard), "units": len(rows)}


def rebalance(con, plan_id, nodes, spread=False):
    """Grow or shrink the node roster without moving any module or commit.

    By default keeps a shard on its current node while that node remains live
    (cache locality), moving only shards whose node has gone. With spread=True,
    redistributes shards evenly across the new roster to gain parallelism;
    commits stay valid because they are keyed by (unit_id, sha256), not node.
    """
    if not nodes:
        raise Refused("REQUEST_INVALID", "a plan needs at least one node")
    live = set(nodes)
    shards = sorted({r["shard"] for r in con.execute(
        q(con, "select distinct shard from plan_unit where plan_id = ?"), (plan_id,))})
    current = {r["shard"]: r["node"] for r in con.execute(
        q(con, "select distinct shard, node from scan_range where plan_id = ?"), (plan_id,))}
    mapping = {}
    for shard in shards:
        node = current.get(shard)
        mapping[shard] = nodes[shard % len(nodes)] if (spread or node not in live) else node
    assignments = [dict(r) for r in con.execute(
        q(con, "select module, shard from plan_unit where plan_id = ?"), (plan_id,))]
    for row in assignments:
        row["node"] = mapping[row["shard"]]
    mirror_store.record_assignment(con, plan_id, assignments)
    for shard, node in mapping.items():
        con.execute(
            q(con, "update scan_range set node = ? where plan_id = ? and shard = ? and status != 'done'"),
            (node, plan_id, shard),
        )
    con.commit()
    return mapping


def next_task(con, plan_id, node=None):
    """Atomically claim one pending range. Returns a hash-addressed task packet.

    SQLite serialises with BEGIN IMMEDIATE; Postgres uses FOR UPDATE SKIP LOCKED
    so ten runners never block each other on the claim queue.
    """
    backend = getattr(con, "backend", "sqlite")
    con.execute("begin immediate" if backend == "sqlite" else "begin")
    try:
        claim_sql = (
            """select * from scan_range where plan_id = ? and status = 'pending'
               order by shard, range_id"""
            + (" for update skip locked" if backend == "postgres" else "")
        )
        rows = con.execute(db.translate(claim_sql, backend), (plan_id,)).fetchall()
        chosen = None
        for row in rows:
            if node and row["node"] and row["node"] != node:
                continue  # do not steal another runner's shard
            chosen = row
            break
        if chosen is None:
            con.commit()
            return None
        target = node or chosen["node"]
        update_sql = """update scan_range set status = 'running', node = ?,
               started_at = ?, attempts = attempts + 1
               where range_id = ? and status = 'pending'"""
        cur = con.execute(db.translate(update_sql, backend),
                          (target, mirror_store.now(), chosen["range_id"]))
        if cur.rowcount != 1:
            con.rollback()
            return None
        con.commit()
    except Exception:
        con.rollback()
        raise
    units = mirror_store.plan_units(con, plan_id, chosen["shard"])
    plan = con.execute(q(con, "select goal_packet_sha from plan where id = ?"), (plan_id,)).fetchone()
    packet = {
        "plan_id": plan_id,
        "range_id": chosen["range_id"],
        "shard": chosen["shard"],
        "node": target,
        "goal_packet_sha": plan["goal_packet_sha"],
        "module_sha256": chosen["module_sha256"],
        "units": units,
    }
    packet["packet_sha256"] = packet_sha256(packet)
    return packet


def commit_task(con, packet, result, node=None):
    """Commit a finished range: validate ownership, hashes and goal, then record.

    result: {units: [{unit_id, sha256, toolchain?, platform?}], ok?, error_class?,
             coverage?: [{declaration, sha256, checker}], observations?: [...]}
    """
    node = node or packet["node"]
    if packet_sha256(packet) != packet.get("packet_sha256"):
        raise Refused("STALE_PACKET", "task packet identity does not match")
    row = con.execute(q(con, "select * from scan_range where range_id = ?"),
                      (packet["range_id"],)).fetchone()
    if row is None:
        raise Refused("UNKNOWN_RANGE", packet["range_id"])
    if row["status"] != "running" or row["node"] != node:
        raise Refused("NOT_OWNED", "range %s is not running on %s" % (packet["range_id"], node))
    expected = {u["unit_id"]: u.get("expected_sha256") for u in packet["units"]}
    # Validate everything before committing anything: no partial bad state.
    for unit in result.get("units") or []:
        uid, sha = unit["unit_id"], unit["sha256"]
        if uid not in expected:
            raise Refused("UNASSIGNED_UNIT", uid)
        want = expected[uid]
        if want and want != sha:
            raise Refused("HASH_MISMATCH", "%s expected %s, got %s" % (uid, want, sha))
    # Each commit is its own transaction: crash-fast, idempotent by (unit_id, sha256).
    # A declined/failed unit is not completed work and is never committed.
    committed, skipped = 0, 0
    for unit in result.get("units") or []:
        if not unit.get("ok", True):
            continue
        if mirror_store.record_commit(con, unit["unit_id"], unit["sha256"], node,
                                      toolchain=unit.get("toolchain"),
                                      platform=unit.get("platform")):
            committed += 1
        else:
            skipped += 1
    for cov in result.get("coverage") or []:
        mirror_store.record_coverage(con, [dict(cov, range_id=packet["range_id"])])
    for obs in result.get("observations") or []:
        mirror_store.record_observation(con, packet["range_id"], **obs)
    ok = result.get("ok", True)
    status = "done" if ok else ("declined" if result.get("error_class", "").startswith("declined")
                                else "failed")
    mirror_store.record_range(
        con, packet["range_id"], packet["plan_id"], packet["shard"], status,
        node=node, elapsed_ms=result.get("elapsed_ms"),
        error_class=result.get("error_class"), bump_attempts=False,
    )
    return {"committed": committed, "skipped": skipped, "status": status}


def release_expired(con, plan_id, lease_seconds=900):
    """Return crashed runners' running ranges to pending; commits stay intact."""
    if lease_seconds <= 0:
        sql = "update scan_range set status = 'pending' where plan_id = ? and status = 'running'"
        params = (plan_id,)
    else:
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=lease_seconds)
        sql = """update scan_range set status = 'pending'
                 where plan_id = ? and status = 'running' and started_at <= ?"""
        params = (plan_id, cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"))
    cur = con.execute(q(con, sql), params)
    con.commit()
    return cur.rowcount


def report(con, plan_id):
    rows = [dict(r) for r in con.execute(
        q(con, "select status, count(*) as n from scan_range where plan_id = ? group by status"),
        (plan_id,))]
    by_status = {r["status"]: r["n"] for r in rows}
    total = sum(by_status.values())
    return {
        "plan_id": plan_id,
        "ranges": total,
        "done": by_status.get("done", 0),
        "pending": by_status.get("pending", 0),
        "running": by_status.get("running", 0),
        "declined": by_status.get("declined", 0),
        "failed": by_status.get("failed", 0),
        "commits": int(mirror_store.scalar(con, "select count(*) from commit_record")),
        "covered": mirror_store.coverage_union(con),
        "wasted_work": mirror_store.wasted_work(con),
    }


def download_plan(con, plan_id, node, goal_sha=None, include_local=False):
    """Pre-indexed byte ranges this node still needs, derived from assignment.

    Ranges are deduplicated by frame key (the shared base is listed once) and
    filtered by cache_index.state so repeat rounds download less.
    """
    plan = con.execute(q(con, "select goal_packet_sha from plan where id = ?"),
                       (plan_id,)).fetchone()
    if plan is None:
        raise Refused("UNKNOWN_PLAN", plan_id)
    goal_sha = goal_sha or plan["goal_packet_sha"]
    shards = [r["shard"] for r in con.execute(
        q(con, """select shard from scan_range
                  where plan_id = ? and node = ? and status != 'done'"""),
        (plan_id, node),
    ).fetchall()]
    chunks = []
    if shards:
        marks = ",".join("?" for _ in shards)
        chunks = [r["unit_id"] for r in con.execute(
            q(con, "select unit_id from plan_unit where plan_id = ? and shard in (%s)" % marks),
            [plan_id, *shards],
        ).fetchall()]
    by_key = {}
    for entry in mirror_store.cache_index_entries(con, goal_sha):
        by_key[entry["key"]] = entry
    needed = {}
    for chunk_id in chunks:
        # base frame is shared by every chunk; batch frame is unique to this chunk.
        keys = ["base"] + [e["key"] for e in by_key.values() if e.get("chunk_id") == chunk_id]
        for key in keys:
            entry = by_key.get(key)
            if entry is None:
                raise Refused("CACHE_INDEX_GAP", "no frame index for %s/%s" % (chunk_id, key))
            if include_local or entry["state"] != "local":
                needed[key] = dict(entry, sha256=entry["sha256"],
                                   uncompressed_sha256=entry["sha256"],
                                   chunk_id=chunk_id if key != "base" else None)
    ordered = sorted(needed.values(), key=lambda e: (e.get("byte_start") or 0, e["key"]))
    return {
        "plan_id": plan_id,
        "node": node,
        "goal_packet_sha": goal_sha,
        "chunks": chunks,
        "ranges": ordered,
        "frames_sha256": by_key["base"].get("frame_sha256") if by_key else None,
    }


def main(argv=None):
    import argparse
    import json
    import pathlib

    p = argparse.ArgumentParser(description="x-lean coordinator")
    p.add_argument("--db", required=True, help="SQLite path or Postgres DSN")
    sub = p.add_subparsers(dest="cmd", required=True)

    pl = sub.add_parser("plan")
    pl.add_argument("--plan-id", required=True)
    pl.add_argument("--goal", required=True, help="goal packet sha256")
    pl.add_argument("--shards", type=int, default=64)
    pl.add_argument("--nodes", required=True, help="comma-separated node names")
    pl.add_argument("--units", required=True, help="JSON file of units or '-'")

    rb = sub.add_parser("rebalance")
    rb.add_argument("--plan-id", required=True)
    rb.add_argument("--nodes", required=True)
    rb.add_argument("--spread", action="store_true")

    cl = sub.add_parser("claim")
    cl.add_argument("--plan-id", required=True)
    cl.add_argument("--node")
    cl.add_argument("--out", required=True)

    cm = sub.add_parser("commit")
    cm.add_argument("--packet", required=True)
    cm.add_argument("--result", required=True)
    cm.add_argument("--node")

    rl = sub.add_parser("release")
    rl.add_argument("--plan-id", required=True)
    rl.add_argument("--lease-seconds", type=int, default=900)

    rp = sub.add_parser("report")
    rp.add_argument("--plan-id", required=True)

    dl = sub.add_parser("download-plan")
    dl.add_argument("--plan-id", required=True)
    dl.add_argument("--node", required=True)
    dl.add_argument("--goal-sha")
    dl.add_argument("--include-local", action="store_true")
    dl.add_argument("--out")

    args = p.parse_args(argv)
    con = db.connect(args.db)
    try:
        if args.cmd == "plan":
            raw = (sys.stdin.read() if args.units == "-"
                   else pathlib.Path(args.units).read_text())
            units = json.loads(raw)
            out = make_plan(con, args.plan_id, args.goal, args.shards,
                            args.nodes.split(","), units)
        elif args.cmd == "rebalance":
            out = rebalance(con, args.plan_id, args.nodes.split(","), spread=args.spread)
        elif args.cmd == "claim":
            packet = next_task(con, args.plan_id, args.node)
            pathlib.Path(args.out).write_text(json.dumps(packet, indent=2) + "\n" if packet else "")
            out = {"claimed": bool(packet),
                   "range_id": packet["range_id"] if packet else None}
        elif args.cmd == "commit":
            packet = json.loads(pathlib.Path(args.packet).read_text())
            result = json.loads(pathlib.Path(args.result).read_text())
            out = commit_task(con, packet, result, args.node)
        elif args.cmd == "release":
            out = {"released": release_expired(con, args.plan_id, args.lease_seconds)}
        elif args.cmd == "download-plan":
            out = download_plan(con, args.plan_id, args.node,
                                goal_sha=args.goal_sha, include_local=args.include_local)
            if args.out:
                pathlib.Path(args.out).write_text(json.dumps(out, indent=2) + "\n")
        else:
            out = report(con, args.plan_id)
        print(json.dumps(out))
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
