#!/usr/bin/env python3
"""Tests for the crash-injectable runner loop: no completed work is recomputed."""

import pathlib
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import coordinator  # noqa: E402
import mirror_store  # noqa: E402
import runner  # noqa: E402


def fixture_units(n=30):
    return [{"unit_id": "U%03d" % i, "module": "Results.U%03d" % i,
             "expected_sha256": "%064x" % (i + 1)} for i in range(n)]


class Executor:
    """Deterministic stand-in for a compile, adopt, or checker call."""

    def __init__(self):
        self.calls = []

    def __call__(self, unit):
        self.calls.append(unit["unit_id"])
        return {"unit_id": unit["unit_id"], "sha256": unit["expected_sha256"],
                "toolchain": "4.34.1", "platform": "x86_64-unknown-linux-gnu"}


def expire_leases(con, plan_id):
    con.execute("update scan_range set started_at = '2020-01-01T00:00:00Z' where plan_id = ?",
                (plan_id,))
    con.commit()
    coordinator.release_expired(con, plan_id, lease_seconds=900)


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = pathlib.Path(self.tmp.name) / "mirrors.db"
        self.con = mirror_store.connect(self.db)
        self.cas = {}
        self.executor = Executor()

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def test_crash_at_every_commit_boundary_loses_no_completed_work(self):
        for point in ("before_start", "after_work_start", "after_spill", "after_commit"):
            with self.subTest(crash_at=point):
                # Fresh ledger, CAS and executor per crash point: no state leaks.
                with tempfile.TemporaryDirectory() as tmp:
                    con = mirror_store.connect(pathlib.Path(tmp) / "mirrors.db")
                    cas, ex = {}, Executor()
                    try:
                        coordinator.make_plan(con, "p1", "g" * 64, 1,
                                              ["runner-0"], fixture_units(3))
                        packet = coordinator.next_task(con, "p1", "runner-0")
                        with self.assertRaises(runner.Crash):
                            runner.run_packet(con, packet, ex, crash_at=point, cas=cas)
                        expire_leases(con, "p1")
                        retry = coordinator.next_task(con, "p1", "runner-0")
                        runner.run_packet(con, retry, ex, cas=cas)
                        self.assertEqual(ex.calls, ["U000", "U001", "U002"],
                                         "no completed unit may be recomputed")
                        rep = coordinator.report(con, "p1")
                        self.assertEqual(rep["commits"], 3)
                        self.assertEqual(rep["done"], 1)
                        self.assertEqual(rep["wasted_work"], 0)
                        self.assertEqual(len(ex.calls), 3)
                    finally:
                        con.close()

    def test_full_loop_with_crashes_and_five_to_ten_nodes(self):
        units = fixture_units(120)
        coordinator.make_plan(self.con, "p1", "g" * 64, 32,
                              ["r%d" % i for i in range(5)], units)
        points = ["before_start", "after_work_start", "after_spill", "after_commit"]
        n = 0
        while True:
            # Simulate a crashed runner every fourth claim.
            crash = points[n % 4] if n % 4 == 0 else None
            roster = 5 if n < 10 else 10
            # A runner pool polls its nodes; each claims only its assigned ranges.
            packet = None
            for k in range(roster):
                node = "r%d" % ((n + k) % roster)
                packet = coordinator.next_task(self.con, "p1", node)
                if packet is not None:
                    break
            if packet is None:
                break
            if crash:
                try:
                    runner.run_packet(self.con, packet, self.executor,
                                      crash_at=crash, cas=self.cas)
                except runner.Crash:
                    expire_leases(self.con, "p1")
            else:
                runner.run_packet(self.con, packet, self.executor, cas=self.cas)
            n += 1
            if n == 10:
                # Scale to ten nodes mid-run with no loss of completed work.
                coordinator.rebalance(self.con, "p1",
                                      ["r%d" % i for i in range(10)], spread=True)
        rep = coordinator.report(self.con, "p1")
        self.assertEqual(rep["pending"], 0)
        self.assertEqual(rep["running"], 0)
        self.assertEqual(rep["done"], rep["ranges"])
        self.assertEqual(rep["commits"], len(units))
        self.assertEqual(rep["wasted_work"], 0)
        self.assertEqual(len(self.executor.calls), len(units))
        self.assertEqual(len(set(self.executor.calls)), len(units))

    def test_stale_packet_and_goal_mismatch_are_refused(self):
        coordinator.make_plan(self.con, "p1", "g" * 64, 8, ["r0"], fixture_units(4))
        packet = coordinator.next_task(self.con, "p1", "r0")
        tampered = dict(packet, goal_packet_sha="h" * 64)
        tampered["packet_sha256"] = coordinator.packet_sha256(tampered)
        with self.assertRaises(coordinator.Refused) as ctx:
            runner.run_packet(self.con, tampered, self.executor, cas=self.cas)
        self.assertEqual(ctx.exception.code, "GOAL_MISMATCH")
        with self.assertRaises(coordinator.Refused) as ctx:
            runner.run_packet(self.con, dict(packet, packet_sha256="0" * 64),
                              self.executor, cas=self.cas)
        self.assertEqual(ctx.exception.code, "STALE_PACKET")
        self.assertEqual(self.executor.calls, [])

    def test_bad_output_hash_is_refused_before_commit(self):
        class BadExecutor:
            def __call__(self, unit):
                return {"unit_id": unit["unit_id"], "sha256": "f" * 64}

        coordinator.make_plan(self.con, "p1", "g" * 64, 8, ["r0"], fixture_units(2))
        packet = coordinator.next_task(self.con, "p1", "r0")
        with self.assertRaises(coordinator.Refused) as ctx:
            runner.run_packet(self.con, packet, BadExecutor(), cas=self.cas)
        self.assertEqual(ctx.exception.code, "HASH_MISMATCH")
        self.assertEqual(coordinator.report(self.con, "p1")["commits"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
