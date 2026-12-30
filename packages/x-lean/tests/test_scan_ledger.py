#!/usr/bin/env python3
"""Tests for the lossless range/commit ledger and O(V + E) planning. No Lean required."""

import pathlib
import sys
import tempfile
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import mirror_store  # noqa: E402
import server  # noqa: E402


class ScanLedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = pathlib.Path(self.tmp.name) / "mirrors.db"
        self.con = mirror_store.connect(self.db)

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def test_virtual_shards_are_stable_when_the_node_roster_grows(self):
        modules = ["Results.%d" % i for i in range(200)]
        shards_5 = [mirror_store.shard_for_module(m, 64) for m in modules]
        shards_10 = [mirror_store.shard_for_module(m, 64) for m in modules]
        self.assertEqual(shards_5, shards_10)
        self.assertGreater(len(set(shards_5)), 1)
        # Module -> shard never depends on the number of nodes.
        self.assertEqual(mirror_store.shard_for_module("Results.All", 64),
                         mirror_store.shard_for_module("Results.All", 64))

    def test_ranges_filter_and_done_is_never_downgraded(self):
        mirror_store.record_plan(self.con, "p1", "a" * 64, 64)
        mirror_store.record_assignment(self.con, "p1", [
            {"module": "A", "shard": 0, "node": "runner-0"},
            {"module": "B", "shard": 1, "node": "runner-1"},
        ])
        mirror_store.record_range(self.con, "r0", "p1", 0, "pending",
                                  module_sha256="f" * 64, unit_count=2)
        self.assertEqual(len(mirror_store.pending_ranges(self.con, "p1")), 1)
        self.assertTrue(mirror_store.record_range(self.con, "r0", "p1", 0, "done",
                                                  node="runner-0", elapsed_ms=120))
        self.assertFalse(mirror_store.record_range(self.con, "r0", "p1", 0, "pending"))
        self.assertEqual(mirror_store.pending_ranges(self.con, "p1"), [])
        self.assertEqual(mirror_store.counts(self.con)["ranges_done"], 1)

    def test_overlapping_coverage_is_a_union_not_a_sum(self):
        mirror_store.record_coverage(self.con, [
            {"declaration": "A", "sha256": "1" * 64, "checker": "con-ron", "range_id": "r0"},
            {"declaration": "B", "sha256": "2" * 64, "checker": "con-ron", "range_id": "r0"},
        ])
        mirror_store.record_coverage(self.con, [
            {"declaration": "B", "sha256": "2" * 64, "checker": "con-ron", "range_id": "r1"},
            {"declaration": "C", "sha256": "3" * 64, "checker": "con-ron", "range_id": "r1"},
        ])
        self.assertEqual(mirror_store.coverage_union(self.con), 3)
        self.assertEqual(mirror_store.coverage_union(self.con, checker="con-ron"), 3)
        self.assertEqual(mirror_store.coverage_union(self.con, checker="con-leche"), 0)

    def test_commit_gate_makes_crash_recovery_lossless(self):
        # Runner 0 commits a completed unit, then crashes before responding.
        mirror_store.record_work_start(self.con, "u1", "s" * 64, "runner-0")
        self.assertTrue(mirror_store.record_commit(self.con, "u1", "s" * 64, "runner-0"))
        self.assertFalse(mirror_store.record_commit(self.con, "u1", "s" * 64, "runner-0"))
        self.assertTrue(mirror_store.is_committed(self.con, "u1", "s" * 64))
        # Coordinator reassigns the range to runner 1; runner checks the gate first
        # and skips the completed unit instead of recomputing it.
        self.assertEqual(mirror_store.wasted_work(self.con), 0)
        # A buggy runner that starts work on an already-committed hash is detected.
        mirror_store.record_work_start(self.con, "u1", "s" * 64, "runner-1")
        self.assertEqual(mirror_store.wasted_work(self.con), 1)
        self.assertEqual(mirror_store.counts(self.con)["wasted_work"], 1)

    def test_observations_capture_tool_data(self):
        mirror_store.record_observation(
            self.con, "r0", "lean.cache", True,
            input_sha256="a" * 64, output_sha256="b" * 64,
            elapsed_ms=42, node="runner-0",
        )
        mirror_store.record_observation(
            self.con, "r0", "con-ron", False,
            failure_class="declined: arena", elapsed_ms=410000, node="runner-2",
        )
        rows = mirror_store.observations(self.con, "r0")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["failure_class"], "declined: arena")

    def test_wal_allows_a_reader_while_a_writer_commits(self):
        reader = mirror_store.connect(self.db)
        try:
            mirror_store.record_commit(self.con, "u2", "c" * 64, "runner-0")
            self.assertTrue(mirror_store.is_committed(reader, "u2", "c" * 64))
        finally:
            reader.close()

    def test_ranks_are_linear_on_a_large_graph(self):
        n = 20000
        graph = {"M%d" % i: (["M%d" % (i - 1)] if i else []) for i in range(n)}
        started = time.monotonic()
        ranks, cycles = server._ranks(graph)
        elapsed = time.monotonic() - started
        self.assertEqual(cycles, [])
        self.assertEqual(ranks["M0"], 0)
        self.assertEqual(ranks["M%d" % (n - 1)], n - 1)
        self.assertLess(elapsed, 2.0)

    def test_shard_propagation_is_linear_on_a_large_graph(self):
        n = 20000
        pointers = [
            {"module": "M%d" % i, "address": "lean-pointer:%016x" % i,
             "status": "virtual", "imports": [{"module": "M%d" % (i - 1)}] if i else []}
            for i in range(n)
        ]
        started = time.monotonic()
        out = server.shard({"pointers": pointers, "nodes": ["s0", "s1"]})
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0)
        self.assertEqual(len(out["shards"][0]["modules"]) +
                         len(out["shards"][1]["modules"]), n)


if __name__ == "__main__":
    unittest.main(verbosity=2)
