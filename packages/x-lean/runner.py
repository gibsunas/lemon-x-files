#!/usr/bin/env python3
"""Crash-injectable runner loop for x-lean coordinator task packets.

The lossless rule: once a unit's result is in the CAS or the commit ledger,
a crash never causes it to be recomputed. Each unit is spilled to CAS, then
committed immediately — no batch-end commit, no lost completed work.
"""

import hashlib
import json
import pathlib
import subprocess
import sys

import coordinator
import db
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
    plan = con.execute(coordinator.q(con, "select goal_packet_sha from plan where id = ?"),
                       (packet["plan_id"],)).fetchone()
    if plan is None or plan["goal_packet_sha"] != packet["goal_packet_sha"]:
        raise coordinator.Refused("GOAL_MISMATCH", "goal packet does not match the plan")
    row = con.execute(coordinator.q(con, "select * from scan_range where range_id = ?"),
                      (packet["range_id"],)).fetchone()
    if row is None or row["module_sha256"] != packet["module_sha256"]:
        raise coordinator.Refused("STALE_PACKET", "range input set changed")
    if row["status"] != "running" or row["node"] != node:
        raise coordinator.Refused("NOT_OWNED", "range is not running on %s" % node)
    _bump(con, crash_at, "before_start")

    results, coverage, observations = [], [], []
    ok, error_class, elapsed_ms = True, None, 0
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
        unit_ok = out.get("ok", True)
        # A declined/failed chunk is NOT completed work: never commit it.
        if unit_ok:
            mirror_store.record_commit(con, uid, out["sha256"], node,
                                       toolchain=out.get("toolchain"),
                                       platform=out.get("platform"))
        else:
            ok = False
            error_class = error_class or out.get("error_class") or "failed"
        elapsed_ms += int(out.get("elapsed_ms") or 0)
        coverage.extend(out.get("coverage") or [])
        observations.extend(out.get("observations") or [])
        _bump(con, crash_at, "after_commit")
        results.append(dict(out))
    # Idempotent range completion; per-unit commits are already durable.
    return coordinator.commit_task(con, packet, {
        "units": results, "ok": ok, "error_class": error_class,
        "coverage": coverage, "observations": observations,
        "elapsed_ms": elapsed_ms,
    }, node=node)


class FileCAS:
    """Directory-backed (unit_id, sha256) -> result map for crash recovery."""

    def __init__(self, root):
        self.root = pathlib.Path(root)

    def _path(self, sha):
        return self.root / sha[:2] / (sha + ".json")

    def get(self, key):
        _, sha = key
        path = self._path(sha)
        if not path.is_file():
            return None
        data = json.loads(path.read_text())
        if data.get("sha256") != sha:
            return None
        return data

    def __setitem__(self, key, value):
        uid, sha = key
        path = self._path(sha)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(value, unit_id=uid, sha256=sha), sort_keys=True) + "\n")
        tmp.replace(path)  # atomic publish: a crash never leaves a partial result


class SubprocessExecutor:
    """Calls an external command with the unit JSON on stdin, result JSON on stdout."""

    def __init__(self, cmd):
        import shlex
        argv = shlex.split(cmd) if isinstance(cmd, str) else list(cmd)
        if argv and argv[0].endswith(".py"):
            argv.insert(0, sys.executable)
        self.cmd = argv

    def __call__(self, unit):
        proc = subprocess.run(self.cmd, input=json.dumps(unit), text=True,
                              capture_output=True)
        if proc.returncode != 0:
            raise coordinator.Refused("EXECUTOR_FAILED", (proc.stdout + proc.stderr)[-2000:])
        return json.loads(proc.stdout)


def main(argv=None):
    import argparse

    p = argparse.ArgumentParser(description="x-lean runner")
    p.add_argument("--db", required=True, help="SQLite path or Postgres DSN")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--packet", required=True)
    r.add_argument("--executor", required=True, help="command reading unit JSON on stdin")
    r.add_argument("--cas-dir")
    r.add_argument("--node")
    r.add_argument("--crash-at", choices=[None, "before_start", "after_work_start",
                                          "after_spill", "after_commit"])
    args = p.parse_args(argv)
    packet = json.loads(pathlib.Path(args.packet).read_text())
    con = db.connect(args.db)
    try:
        out = run_packet(con, packet, SubprocessExecutor(args.executor),
                         node=args.node, crash_at=args.crash_at,
                         cas=FileCAS(args.cas_dir) if args.cas_dir else None)
        print(json.dumps(out))
        return 0
    except Crash as exc:
        print("Crash injected at %s" % exc, file=sys.stderr)
        return 75  # EX_TEMPFAIL: retryable; committed units are not lost
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
