#!/usr/bin/env python3
"""Tests for the coordinator layer: planning, claiming, rebalancing, validation."""

import pathlib
import sys
import tempfile
import threading
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import coordinator  # noqa: E402
import mirror_store  # noqa: E402


def fixture_units(n=60):
    return [{"unit_id": "U%03d" % i, "module": "Results.U%03d" % i,
             "expected_sha256": ("%064x" % i)} for i in range(n)]


class CoordinatorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = pathlib.Path(self.tmp.name) / "mirrors.db"
        self.con = mirror_store.connect(self.db)

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def test_plan_assigns_stable_shards_and_creates_ranges(self):
        out = coordinator.make_plan(self.con, "p1", "g" * 64, 8,
                                    ["r0", "r1", "r2", "r3", "r4"], fixture_units())
        self.assertEqual(out["units"], 60)
        self.assertLessEqual(out["shards"], 8)
        first = coordinator.next_task(self.con, "p1", "r0")
        self.assertIsNotNone(first)
        self.assertEqual(coordinator.packet_sha256(first), first["packet_sha256"])
        # A different runner gets its own shard, never the same range.
        other = coordinator.next_task(self.con, "p1", "r1")
        self.assertIsNotNone(other)
        self.assertNotEqual(other["range_id"], first["range_id"])
        self.assertEqual(other["node"], "r1")

    def test_five_nodes_claim_disjoint_ranges_concurrently(self):
        coordinator.make_plan(self.con, "p1", "g" * 64, 32,
                              ["r0", "r1", "r2", "r3", "r4"], fixture_units(100))
        seen, lock = [], threading.Lock()

        def claim(node):
            con = mirror_store.connect(self.db)
            try:
                while True:
                    packet = coordinator.next_task(con, "p1", node)
                    if packet is None:
                        return
                    with lock:
                        seen.append(packet["range_id"])
            finally:
                con.close()

        threads = [threading.Thread(target=claim, args=("r%d" % i,)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(seen), len(set(seen)))
        self.assertGreater(len(seen), 5)
        self.assertEqual(coordinator.next_task(self.con, "p1"), None)

    def test_rebalance_to_ten_preserves_commits_and_done_ranges(self):
        nodes5 = ["r%d" % i for i in range(5)]
        coordinator.make_plan(self.con, "p1", "g" * 64, 32, nodes5, fixture_units(80))
        packet = coordinator.next_task(self.con, "p1", nodes5[0])
        units = [{"unit_id": u["unit_id"], "sha256": u["expected_sha256"]}
                 for u in packet["units"]]
        mirror_store.record_coverage(self.con, [
            {"declaration": u["unit_id"], "sha256": u["sha256"], "checker": "con-ron"}
            for u in units
        ])
        done = coordinator.commit_task(self.con, packet, {"units": units, "ok": True})
        self.assertEqual(done["committed"], len(units))
        self.assertEqual(coordinator.report(self.con, "p1")["done"], 1)

        nodes10 = nodes5 + ["r5", "r6", "r7", "r8", "r9"]
        mapping = coordinator.rebalance(self.con, "p1", nodes10, spread=True)
        self.assertEqual(len(set(mapping.values())), 10)
        self.assertEqual(coordinator.report(self.con, "p1")["commits"], done["committed"])
        self.assertEqual(coordinator.report(self.con, "p1")["done"], 1)
        self.assertEqual(coordinator.report(self.con, "p1")["wasted_work"], 0)
        # Completed range still cannot be re-claimed.
        self.assertNotEqual(coordinator.next_task(self.con, "p1")["range_id"], packet["range_id"])

    def test_existing_plan_is_immutable(self):
        coordinator.make_plan(self.con, "p1", "g" * 64, 8, ["r0"], fixture_units(4))
        with self.assertRaises(coordinator.Refused) as ctx:
            coordinator.make_plan(self.con, "p1", "g" * 64, 8, ["r0"], fixture_units(4))
        self.assertEqual(ctx.exception.code, "PLAN_EXISTS")

    def test_commit_validation_refuses_bad_packets(self):
        coordinator.make_plan(self.con, "p1", "g" * 64, 8, ["r0"], fixture_units(4))
        packet = coordinator.next_task(self.con, "p1", "r0")
        unit = {"unit_id": packet["units"][0]["unit_id"],
                "sha256": packet["units"][0]["expected_sha256"]}
        with self.assertRaises(coordinator.Refused) as ctx:
            coordinator.commit_task(self.con, dict(packet, packet_sha256="0" * 64),
                                    {"units": [unit]})
        self.assertEqual(ctx.exception.code, "STALE_PACKET")
        with self.assertRaises(coordinator.Refused) as ctx:
            coordinator.commit_task(self.con, packet, {"units": [unit]}, node="r9")
        self.assertEqual(ctx.exception.code, "NOT_OWNED")
        with self.assertRaises(coordinator.Refused) as ctx:
            coordinator.commit_task(self.con, packet, {"units": [{**unit, "sha256": "f" * 64}]})
        self.assertEqual(ctx.exception.code, "HASH_MISMATCH")
        with self.assertRaises(coordinator.Refused) as ctx:
            coordinator.commit_task(self.con, packet,
                                    {"units": [{"unit_id": "not-assigned", "sha256": "1" * 64}]})
        self.assertEqual(ctx.exception.code, "UNASSIGNED_UNIT")
        self.assertEqual(coordinator.report(self.con, "p1")["commits"], 0)

    def test_declined_range_is_not_marked_done(self):
        coordinator.make_plan(self.con, "p1", "g" * 64, 8, ["r0"], fixture_units(4))
        packet = coordinator.next_task(self.con, "p1", "r0")
        out = coordinator.commit_task(self.con, packet, {
            "units": [], "ok": False, "error_class": "declined: arena: expr constructor at capacity",
        })
        self.assertEqual(out["status"], "declined")
        rep = coordinator.report(self.con, "p1")
        self.assertEqual(rep["done"], 0)
        self.assertEqual(rep["declined"], 1)

    def test_lease_expiry_returns_crashed_ranges_to_pending(self):
        coordinator.make_plan(self.con, "p1", "g" * 64, 8, ["r0"], fixture_units(4))
        packet = coordinator.next_task(self.con, "p1", "r0")
        self.assertIsNotNone(packet)
        # Backdate started_at to simulate a crashed runner's expired lease.
        self.con.execute("update scan_range set started_at = '2020-01-01T00:00:00Z'")
        self.con.commit()
        self.assertEqual(coordinator.release_expired(self.con, "p1", lease_seconds=900), 1)
        self.assertEqual(coordinator.report(self.con, "p1")["running"], 0)
        self.assertEqual(coordinator.report(self.con, "p1")["pending"], 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
