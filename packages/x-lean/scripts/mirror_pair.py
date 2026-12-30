#!/usr/bin/env python3
"""Compile one tiny module under two node identities and record the mirror.

This is the portable mirror probe. It uses core Lean only — no Mathlib closure —
so it fits a small node (the NanoPi shape) and runs the two compiles
sequentially. The SQLite ledger keeps the hashes.

    python3 scripts/mirror_pair.py --db /tmp/x-lean/mirrors.db \
        --node-a nanopi-a --node-b nanopi-b --max-parallel 2
"""

import argparse
import json
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import mirror_store  # noqa: E402
import server  # noqa: E402

SOURCE = """def mirror_pair : Nat := 42

theorem mirror_pair_eq : mirror_pair = 42 := rfl
"""


def main(argv=None):
    ap = argparse.ArgumentParser(description="compile a module under two node identities and record the mirror")
    ap.add_argument("--db", default="mirrors.db")
    ap.add_argument("--node-a", default="mirror-a")
    ap.add_argument("--node-b", default="mirror-b")
    ap.add_argument("--module", default="MirrorPair")
    ap.add_argument("--lean", default=None)
    ap.add_argument("--max-parallel", type=int, default=2)
    ap.add_argument("--work", default=None)
    args = ap.parse_args(argv)

    root = pathlib.Path(args.work).expanduser() if args.work else pathlib.Path(tempfile.mkdtemp(prefix="x-lean-pair-"))
    server.CFG.update({
        "work": root / "work",
        "store": root / "store",
        "allow_dest": [str(root)],
        "max_parallel": max(1, args.max_parallel),
    })
    if args.lean:
        server.CFG["lean"] = args.lean
        server.lean_identity(refresh=True)
    server.CFG["work"].mkdir(parents=True, exist_ok=True)
    server.CFG["store"].mkdir(parents=True, exist_ok=True)
    if not server.lean_identity().get("available"):
        raise SystemExit("no Lean at %s" % server.CFG["lean"])

    witnesses = []
    for node in (args.node_a, args.node_b):
        server.CFG["node"] = node
        out = server.compile_module({"module": args.module, "source": SOURCE, "timeout": 120})
        if not out.get("ok"):
            raise SystemExit("%s failed: %s" % (node, out.get("stderr", "")[:800]))
        witnesses.append(out["witness"])

    mirror = server.reassemble({
        "modules": [args.module],
        "witnesses": witnesses,
        "require_identical": True,
    })
    db = pathlib.Path(args.db).expanduser()
    con = mirror_store.connect(db)
    try:
        mirror_store.record_witnesses(con, witnesses)
        mirror_store.record_mirrors(con, mirror)
        counts = mirror_store.counts(con)
    finally:
        con.close()

    print(json.dumps({
        "ok": mirror["ok"],
        "module": args.module,
        "nodes": [args.node_a, args.node_b],
        "platform": server.native_platform(),
        "lean": {k: server.lean_identity().get(k) for k in ("version", "commit", "platform")},
        "max_parallel": server.CFG["max_parallel"],
        "fingerprint": witnesses[0]["fingerprint"],
        "olean_sha256": witnesses[0]["olean_sha256"],
        "identical": mirror["mirrors"][0]["identical"],
        "artifact_identical": mirror["mirrors"][0]["artifact_identical"],
        "proof_ready": mirror["identity"]["proof_ready"],
        "artifact_ready": mirror["identity"]["artifact_ready"],
        "db": str(db),
        "counts": counts,
    }, indent=2))
    return 0 if mirror["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
