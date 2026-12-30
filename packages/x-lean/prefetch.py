#!/usr/bin/env python3
"""Prefetch only the pre-indexed frame ranges a node needs from the upstream cache.

Source is either a local frame-indexed .zst file (seek) or an HTTP(S) URL that
supports Range requests. Full-stream fallback is opt-in (--allow-full-download)
so a missing Range header never silently pulls 12.2 GB.
"""

import argparse
import json
import pathlib
import sys

import chunker
import coordinator
import db
import mirror_store


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--db", required=True)
    p.add_argument("--plan-id", required=True)
    p.add_argument("--node", required=True)
    p.add_argument("--source", required=True, help="frames.zst path or URL")
    p.add_argument("--work", required=True)
    p.add_argument("--plan", help="precomputed download-plan.json (skips query)")
    p.add_argument("--manifest", help="chunks.json to reassemble and verify chunks")
    p.add_argument("--allow-full-download", action="store_true")
    args = p.parse_args(argv)

    con = db.connect(args.db)
    try:
        plan = (json.loads(pathlib.Path(args.plan).read_text()) if args.plan
                else coordinator.download_plan(con, args.plan_id, args.node))
    finally:
        con.close()
    work = pathlib.Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    goal_sha = plan["goal_packet_sha"]
    fetched, reused, nbytes = 0, 0, 0
    for entry in plan["ranges"]:
        dest = work / (entry["key"] + ".ndjson")
        if dest.is_file() and chunker.sha256_file(dest)[0] == entry["sha256"]:
            reused += 1
        else:
            chunker.extract_frame(args.source, entry, dest,
                                  allow_full_download=args.allow_full_download)
            fetched += 1
        nbytes += int(entry.get("compressed_size") or (entry["byte_end"] - entry["byte_start"]))
        con = db.connect(args.db)
        try:
            mirror_store.mark_cache_entry(con, goal_sha, entry["key"], entry["sha256"],
                                          state="local", node=args.node)
        finally:
            con.close()

    chunks_ok = 0
    if args.manifest:
        man = chunker.read_manifest(args.manifest)
        by_id = {c["chunk_id"]: c for c in man["chunks"]}
        base = work / "base.ndjson"
        for chunk_id in plan["chunks"]:
            desc = by_id[chunk_id]
            dest = work / (chunk_id + ".ndjson")
            if not (dest.is_file() and chunker.sha256_file(dest)[0] == desc["sha256"]):
                chunker._copy_reflink_or_stream(base, dest)
                if desc.get("batch_frame"):
                    batch = work / (desc["batch_frame"] + ".ndjson")
                    with open(batch, "rb") as a, open(dest, "ab") as b:
                        import shutil
                        shutil.copyfileobj(a, b, 1 << 20)
            sha, lines = chunker.sha256_file(dest)
            if sha != desc["sha256"] or lines != desc["lines"]:
                raise SystemExit("reassembled chunk %s failed hash/line check" % chunk_id)
            chunks_ok += 1

    print(json.dumps({"node": args.node, "fetched": fetched, "reused": reused,
                      "compressed_bytes": nbytes, "chunks_verified": chunks_ok}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
