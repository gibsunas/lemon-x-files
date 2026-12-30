#!/usr/bin/env python3
"""Executor command for runner.py: check one chunk with a pinned kernel binary.

Reads the unit JSON on stdin, looks up its descriptor in the chunk manifest,
verifies the chunk's hash, invokes con-leche / con-ron, and prints the result
JSON on stdout.
"""

import argparse
import json
import sys

import chunker


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--manifest", required=True, help="chunks.json from chunker.build_chunks")
    p.add_argument("--checker", help="single checker name, e.g. con-leche or con-ron")
    p.add_argument("--checkers", help="comma-separated checkers run on the same packet")
    p.add_argument("--checker-cmd", default=None, help="binary command (default: --checker)")
    p.add_argument("--timeout", type=int)
    p.add_argument("--toolchain", default="4.37.0-rc2")
    p.add_argument("--platform")
    args = p.parse_args(argv)
    names = (args.checkers.split(",") if args.checkers else [args.checker])
    if not names or not all(names):
        raise SystemExit("provide --checker or --checkers")
    unit = json.load(sys.stdin)
    manifest = chunker.read_manifest(args.manifest)
    by_id = {c["chunk_id"]: c for c in manifest["chunks"]}
    desc = by_id.get(unit["unit_id"])
    if desc is None:
        raise SystemExit("unknown chunk_id: %s" % unit["unit_id"])
    cmd = args.checker_cmd.split() if args.checker_cmd else None
    results = []
    for name in names:
        d = dict(desc, checker=name)
        c = cmd or [name]
        results.append(chunker.check_chunk(d, c, expected_sha=unit.get("expected_sha256"),
                                           timeout=args.timeout, toolchain=args.toolchain,
                                           platform=args.platform))
    first = results[0]
    combined = {
        "unit_id": first["unit_id"],
        "sha256": first["sha256"],
        "toolchain": first.get("toolchain"),
        "platform": first.get("platform"),
        "ok": all(r["ok"] for r in results),
        "error_class": next((r.get("error_class") for r in results if not r["ok"]), None),
        "elapsed_ms": sum(int(r.get("elapsed_ms") or 0) for r in results),
        "coverage": [row for r in results for row in r.get("coverage") or []],
        "observations": [row for r in results for row in r.get("observations") or []],
        "log_tail": "\n".join(r.get("log_tail", "") for r in results)[-2000:],
    }
    print(json.dumps(combined))
    return 0


if __name__ == "__main__":
    sys.exit(main())
