#!/usr/bin/env python3
"""Tests for pre-indexed upstream frames, download plans and prefetch."""

import hashlib
import http.server
import json
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = pathlib.Path(__file__).resolve().parent
PKG = HERE.parent
sys.path.insert(0, str(PKG))
import chunker  # noqa: E402
import coordinator  # noqa: E402
import db  # noqa: E402
import mirror_store  # noqa: E402
import prefetch  # noqa: E402


class RangeHandler(http.server.BaseHTTPRequestHandler):
    data = b""

    def do_GET(self):
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            lo, hi = rng[6:].split("-")
            body = self.data[int(lo):int(hi) + 1]
            self.send_response(206)
            self.send_header("Content-Range", "bytes %s-%s/%d" % (lo, hi, len(self.data)))
        else:
            body = self.data
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class PrefetchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.export = self.root / "Results-solution.ndjson"
        self.names = ["D%03d" % i for i in range(30)]
        self.export.write_text("".join(json.dumps({"name": n}) + "\n" for n in self.names))
        self.man = chunker.build_chunks(self.export, self.root / "chunks",
                                        max_lines=20, base_lines=5, batch_lines=10)
        self.manifest = self.root / "chunks" / "chunks.json"
        chunker.write_manifest(self.man, self.manifest)
        self.db = str(self.root / "mirrors.db")
        self.con = db.connect(self.db)
        self.goal_sha = "g" * 64
        by_chunk = {c["batch_frame"]: c["chunk_id"] for c in self.man["chunks"]}
        self.index_rows = [dict(e, chunk_id=by_chunk.get(e["key"]),
                                size=e.get("compressed_size"),
                                path=self.man["frames"]["path"])
                           for e in self.man["frames"]["entries"]]
        mirror_store.record_cache_index(self.con, self.goal_sha, self.index_rows)

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def test_frames_concatenate_to_the_original_export(self):
        frames = self.man["frames"]
        self.assertEqual(frames["size"], len(pathlib.Path(frames["path"]).read_bytes()))
        offsets = sorted((e["byte_start"], e["byte_end"]) for e in frames["entries"])
        self.assertEqual(offsets[0][0], 0)
        self.assertEqual(offsets[-1][1], frames["size"])
        for a, b in zip(offsets, offsets[1:]):
            self.assertEqual(a[1], b[0])
        # Concatenating decoded frames reproduces the exact upstream export.
        joined = b"".join(chunker.frame_bytes(frames["path"], a, b) for a, b in offsets)
        decoded = subprocess.run(["zstd", "-d", "-q", "-c"], input=joined,
                                 capture_output=True, check=True).stdout
        self.assertEqual(decoded, self.export.read_bytes())
        for e in frames["entries"]:
            self.assertEqual(e["line_end"] - e["line_start"] + 1, e["lines"])

    def test_extract_frame_over_http_range_and_refuse_corruption(self):
        frames = self.man["frames"]
        RangeHandler.data = pathlib.Path(frames["path"]).read_bytes()
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = "http://127.0.0.1:%d/frames.zst" % srv.server_address[1]
            entry = self.man["frames"]["entries"][1]
            out = chunker.extract_frame(url, entry, self.root / "http_slice.ndjson")
            self.assertEqual(chunker.sha256_file(out)[0], entry["uncompressed_sha256"])
            bad = dict(entry, frame_sha256="f" * 64)
            with self.assertRaises(ValueError):
                chunker.extract_frame(url, bad, self.root / "bad.ndjson")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_download_plan_filters_by_assignment_and_local_state(self):
        nodes = ["r%d" % i for i in range(5)]
        units = chunker.chunk_units(self.man)
        coordinator.make_plan(self.con, "p1", self.goal_sha, 64, nodes, units)
        active = self.con.execute(
            "select node from scan_range where plan_id = 'p1' limit 1").fetchone()[0]
        plan0 = coordinator.download_plan(self.con, "p1", active)
        keys0 = {e["key"] for e in plan0["ranges"]}
        self.assertIn("base", keys0)
        self.assertEqual(len(keys0), 1 + len(plan0["chunks"]))
        self.assertEqual(len(plan0["ranges"]), len(keys0))  # base listed once
        # Mark base local on r0: next plan omits it and downloads less.
        mirror_store.mark_cache_entry(self.con, self.goal_sha, "base",
                                      self.index_rows[0]["uncompressed_sha256"], "local", active)
        plan1 = coordinator.download_plan(self.con, "p1", active)
        self.assertNotIn("base", {e["key"] for e in plan1["ranges"]})
        self.assertLess(len(plan1["ranges"]), len(plan0["ranges"]))
        # A node with no assigned ranges gets an empty plan.
        empty = [n for n in nodes if n not in
                 {r["node"] for r in self.con.execute(
                     "select node from scan_range where plan_id = 'p1'").fetchall()}]
        for n in empty:
            self.assertEqual(coordinator.download_plan(self.con, "p1", n)["ranges"], [])

    def test_prefetch_reassembles_and_verifies_chunks(self):
        nodes = ["r%d" % i for i in range(5)]
        units = chunker.chunk_units(self.man)
        coordinator.make_plan(self.con, "p1", self.goal_sha, 8, nodes, units)
        active = self.con.execute(
            "select node from scan_range where plan_id = 'p1' limit 1").fetchone()[0]
        plan_path = self.root / "download.json"
        subprocess.run(
            [sys.executable, str(PKG / "coordinator.py"), "--db", self.db,
             "download-plan", "--plan-id", "p1", "--node", active, "--out", str(plan_path)],
            check=True, capture_output=True,
        )
        cmd = [sys.executable, str(PKG / "prefetch.py"), "--db", self.db,
               "--plan-id", "p1", "--node", active,
               "--source", self.man["frames"]["path"],
               "--work", str(self.root / "prefetched"),
               "--plan", str(plan_path), "--manifest", str(self.manifest)]
        proc = subprocess.run(cmd, text=True, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["chunks_verified"], len(json.loads(plan_path.read_text())["chunks"]))
        self.assertEqual(out["wasted_work"] if "wasted_work" in out else 0, 0)
        # Second run reuses everything: zero new fetches.
        proc2 = subprocess.run(cmd, text=True, capture_output=True)
        self.assertEqual(json.loads(proc2.stdout)["fetched"], 0)

    def test_scale_to_ten_reuses_local_frames(self):
        nodes5 = ["r%d" % i for i in range(5)]
        units = chunker.chunk_units(self.man)
        coordinator.make_plan(self.con, "p1", self.goal_sha, 8, nodes5, units)
        base_sha = self.index_rows[0]["uncompressed_sha256"]
        mirror_store.mark_cache_entry(self.con, self.goal_sha, "base", base_sha, "local", "r0")
        coordinator.rebalance(self.con, "p1", ["r%d" % i for i in range(10)], spread=True)
        for node in ["r%d" % i for i in range(10)]:
            plan = coordinator.download_plan(self.con, "p1", node)
            self.assertNotIn("base", {e["key"] for e in plan["ranges"]})


    def test_layer_index_and_layer_aligned_chunks(self):
        layered = self.root / "layered.ndjson"
        names = (["Init.a%d" % i for i in range(3)]
                 + ["Mathlib.b%d" % i for i in range(4)]
                 + ["Results.c%d" % i for i in range(3)])
        layered.write_text("".join(json.dumps({"name": n}) + "\n" for n in names))
        idx = chunker.index_layers(layered)
        ends = [l["end_line"] for l in idx["layers"]]
        self.assertEqual(ends, [3, 7, 10, 10])
        self.assertEqual(idx["total_declarations"], 10)
        self.assertEqual(idx["layers"][-1]["cumulative_declarations"], 10)
        man = chunker.build_chunks(
            layered, self.root / "layer_chunks", max_lines=10,
            base_lines=0, batch_lines=0,
            boundaries=[3, 7, 10], layer_names=["core", "mathlib", "results"],
        )
        self.assertEqual([c["line_end"] for c in man["chunks"]], [3, 7, 10])
        self.assertEqual([c["layer"] for c in man["chunks"]], ["core", "mathlib", "results"])
        self.assertEqual(man["base"]["layer"], "core")
        self.assertEqual(man["chunks"][0]["chunk_id"], "chunk_base")
        self.assertIsNone(man["chunks"][0]["batch_frame"])
        # Concatenated decoded frames reproduce the upstream export exactly.
        joined = b"".join(chunker.frame_bytes(man["frames"]["path"],
                                             e["byte_start"], e["byte_end"])
                          for e in man["frames"]["entries"])
        decoded = subprocess.run(["zstd", "-d", "-q", "-c"], input=joined,
                                 capture_output=True, check=True).stdout
        self.assertEqual(decoded, layered.read_bytes())
        with self.assertRaises(ValueError):
            chunker.build_chunks(layered, self.root / "too_big", max_lines=6,
                                 base_lines=0, batch_lines=0, boundaries=[3, 7, 10])


if __name__ == "__main__":
    unittest.main(verbosity=2)
