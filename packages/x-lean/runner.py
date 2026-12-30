#!/usr/bin/env python3
"""Crash-injectable runner loop for x-lean coordinator task packets.

The lossless rule: once a unit's result is in the CAS or the commit ledger,
a crash never causes it to be recomputed. Each unit is spilled to CAS, then
committed immediately — no batch-end commit, no lost completed work.
"""

import coordinator
import mirror_store


class Crash(Exception):
    """Simulated process kill at a commit boundary."""


def _bump(con, crash_at, point):
    if crash_at == point:
        raise Crash(point)


def run_packet(con, packet, executor, node=None, crash_at=None, cas=None):
    """Execute one claimed packet.

    executor(unit) -> {unit_id, sha256, toolchain?, platform?}
    cas: optional dict keyed by (unit_id, sha256) standing in for the shared CAS.
    crash_at: None | 'before_start' | 'after_work_start' | 'after_spill' | 'after_commit'
    """
    node = node or packet["node"]
    if coordinator.packet_sha256(packet) != packet.get("packet_sha256"):
        raise coordinator.Refused("STALE_PACKET", "task packet identity does not match")
    plan = con.execute("select goal_packet_sha from plan where id = ?",
                       (packet["plan_id"],)).fetchone()
    if plan is None or plan["goal_packet_sha"] != packet["goal_packet_sha"]:
        raise coordinator.Refused("GOAL_MISMATCH", "goal packet does not match the plan")
    row = con.execute("select * from scan_range where range_id = ?",
                      (packet["range_id"],)).fetchone()
    if row is None or row["module_sha256"] != packet["module_sha256"]:
        raise coordinator.Refused("STALE_PACKET", "range input set changed")
    if row["status"] != "running" or row["node"] != node:
        raise coordinator.Refused("NOT_OWNED", "range is not running on %s" % node)
    _bump(con, crash_at, "before_start")

    results = []
    for unit in packet["units"]:
        uid, want = unit["unit_id"], unit.get("expected_sha256")
        # Commit gate first: never start work whose result is already committed.
        if want and mirror_store.is_committed(con, uid, want):
            results.append({"unit_id": uid, "sha256": want})
            continue
        if want:
            mirror_store.record_work_start(con, uid, want, node)
        _bump(con, crash_at, "after_work_start")
        # CAS hit after a crash between spill and commit: adopt, do not recompute.
        out = cas.get((uid, want)) if (cas and want) else None
        if out is None:
            out = executor(unit)
        if want and out["sha256"] != want:
            raise coordinator.Refused("HASH_MISMATCH", "%s produced %s, expected %s"
                                      % (uid, out["sha256"], want))
        if cas is not None:
            cas[(uid, out["sha256"])] = dict(out)
        _bump(con, crash_at, "after_spill")
        mirror_store.record_commit(con, uid, out["sha256"], node,
                                   toolchain=out.get("toolchain"),
                                   platform=out.get("platform"))
        _bump(con, crash_at, "after_commit")
        results.append(dict(out))
    # Idempotent range completion; per-unit commits are already durable.
    return coordinator.commit_task(con, packet, {"units": results, "ok": True}, node=node)
