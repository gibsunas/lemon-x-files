#!/usr/bin/env python3
"""Loop invariants: repeated rounds, crashes, CAS recovery, 5->10, re-split."""

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
PKG = HERE.parent
sys.path.insert(0, str(PKG))
import coordinator  # noqa: E402
import db  # noqa: E402
import mirror_store  # noqa: E402
import runner  # noqa: E402


def make_units(n):
    return [{"unit_id": "U%03d" % i, "module": "M.U%03d" % i,
             "expected_sha256": "%064x" % (i + 1)} for i in range(n)]


class LoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.db = str(self.root / "mirrors.db")
        self.con = db.connect(self.db)
        self.cas = runner.FileCAS(str(self.root / "cas"))
        self.log = self.root / "calls.jsonl"
        self.executor = str(HERE / "fixture_executor.py")
        self.env = dict(os.environ, XLEAN_EXEC_LOG=str(self.log))

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def call_counts(self):
        if not self.log.is_file():
            return []
        return [json.loads(ln)["unit_id"] for ln in self.log.read_text().splitlines()]

    def run_cli(self, module, *args):
        proc = subprocess.run(
            [sys.executable, str(PKG / (module + ".py")), "--db", self.db, *args],
            text=True, capture_output=True, env=self.env,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}

    def exec_packet(self, packet_path, crash_at=None):
        args = [sys.executable, str(PKG / "runner.py"), "--db", self.db, "run",
                "--packet", str(packet_path), "--executor", self.executor,
                "--cas-dir", str(self.root / "cas")]
        if crash_at:
            args += ["--crash-at", crash_at]
        return subprocess.run(args, text=True, capture_output=True, env=self.env)

    def test_repeated_rounds_are_idempotent_and_lossless(self):
        nodes = ["r%d" % i for i in range(5)]
        units = make_units(120)
        (self.root / "units.json").write_text(json.dumps(units))
        self.run_cli("coordinator", "plan", "--plan-id", "p1", "--goal", "g" * 64,
                     "--shards", "32", "--nodes", ",".join(nodes),
                     "--units", str(self.root / "units.json"))
        packet_path = self.root / "packet.json"
        rounds = 0
        while rounds < 100:
            claimed = self.run_cli("coordinator", "claim", "--plan-id", "p1",
                                   "--out", str(packet_path))
            if not claimed["claimed"]:
                break
            proc = self.exec_packet(packet_path,
                                    crash_at="after_spill" if rounds % 7 == 0 else None)
            self.assertIn(proc.returncode, (0, 75), proc.stdout + proc.stderr)
            if proc.returncode == 75:
                self.run_cli("coordinator", "release", "--plan-id", "p1",
                             "--lease-seconds", "0")
            rounds += 1
        rep = coordinator.report(self.con, "p1")
        self.assertEqual(rep["pending"], 0)
        self.assertEqual(rep["running"], 0)
        self.assertEqual(rep["done"], rep["ranges"])
        self.assertEqual(rep["commits"], len(units))
        self.assertEqual(rep["wasted_work"], 0)
        calls = self.call_counts()
        self.assertEqual(len(calls), len(set(calls)), "no unit computed twice")
        # Extra idle rounds are pure no-ops.
        for _ in range(3):
            self.assertFalse(self.run_cli("coordinator", "claim", "--plan-id", "p1",
                                          "--out", str(packet_path))["claimed"])
        self.assertEqual(coordinator.report(self.con, "p1")["wasted_work"], 0)

    def test_ten_node_rebalance_mid_loop_keeps_every_commit(self):
        nodes5 = ["r%d" % i for i in range(5)]
        nodes10 = ["r%d" % i for i in range(10)]
        units = make_units(160)
        (self.root / "units.json").write_text(json.dumps(units))
        self.run_cli("coordinator", "plan", "--plan-id", "p1", "--goal", "g" * 64,
                     "--shards", "64", "--nodes", ",".join(nodes5),
                     "--units", str(self.root / "units.json"))
        packet_path = self.root / "packet.json"
        rounds = 0
        while rounds < 150:
            if rounds == 12:
                self.run_cli("coordinator", "rebalance", "--plan-id", "p1",
                             "--nodes", ",".join(nodes10), "--spread")
            claimed = None
            for k in range(10 if rounds >= 12 else 5):
                node = "r%d" % ((rounds + k) % (10 if rounds >= 12 else 5))
                claimed = self.run_cli("coordinator", "claim", "--plan-id", "p1",
                                       "--node", node, "--out", str(packet_path))
                if claimed["claimed"]:
                    break
            if not claimed["claimed"]:
                break
            proc = self.exec_packet(packet_path,
                                    crash_at="after_spill" if rounds % 9 == 0 else None)
            self.assertIn(proc.returncode, (0, 75), proc.stdout + proc.stderr)
            if proc.returncode == 75:
                self.run_cli("coordinator", "release", "--plan-id", "p1",
                             "--lease-seconds", "0")
            rounds += 1
        rep = coordinator.report(self.con, "p1")
        self.assertEqual(rep["done"], rep["ranges"])
        self.assertEqual(rep["commits"], len(units))
        self.assertEqual(rep["wasted_work"], 0)
        calls = self.call_counts()
        self.assertEqual(len(calls), len(set(calls)))
        self.assertEqual(len(calls), len(units))

    def test_declined_range_resplit_preserves_commits(self):
        units = make_units(20)
        (self.root / "units.json").write_text(json.dumps(units))
        self.run_cli("coordinator", "plan", "--plan-id", "p1", "--goal", "g" * 64,
                     "--shards", "8", "--nodes", "r0", "--units", str(self.root / "units.json"))
        packet_path = self.root / "packet.json"
        self.run_cli("coordinator", "claim", "--plan-id", "p1", "--node", "r0",
                     "--out", str(packet_path))
        packet = json.loads(packet_path.read_text())
        bad = [{"unit_id": u["unit_id"], "sha256": u["expected_sha256"], "ok": False,
                "error_class": "declined: arena: expr constructor at capacity"}
               for u in packet["units"]]
        out = coordinator.commit_task(self.con, packet, {"units": bad, "ok": False,
                                                         "error_class": bad[0]["error_class"]})
        self.assertEqual(out["status"], "declined")
        self.assertEqual(coordinator.report(self.con, "p1")["commits"], 0)
        # A fresh plan with finer shards covers the same units; no prior commits to lose.
        self.run_cli("coordinator", "plan", "--plan-id", "p2", "--goal", "g" * 64,
                     "--shards", "32", "--nodes", "r0", "--units", str(self.root / "units.json"))
        while True:
            claimed = self.run_cli("coordinator", "claim", "--plan-id", "p2",
                                   "--out", str(packet_path))
            if not claimed["claimed"]:
                break
            proc = self.exec_packet(packet_path)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rep = coordinator.report(self.con, "p2")
        self.assertEqual(rep["commits"], len(units))
        self.assertEqual(rep["wasted_work"], 0)


    def test_one_node_concurrency_baseline(self):
        units = make_units(40)
        (self.root / "units.json").write_text(json.dumps(units))
        self.run_cli("coordinator", "plan", "--plan-id", "one", "--goal", "g" * 64,
                     "--shards", "16", "--nodes", "r0",
                     "--units", str(self.root / "units.json"))
        packet_path = self.root / "packet.json"
        rounds, claimed_ids = 0, []
        while rounds < 100:
            claimed = self.run_cli("coordinator", "claim", "--plan-id", "one",
                                   "--node", "r0", "--out", str(packet_path))
            if not claimed["claimed"]:
                break
            claimed_ids.append(claimed["range_id"])
            proc = self.exec_packet(packet_path,
                                    crash_at="after_spill" if rounds % 5 == 0 else None)
            self.assertIn(proc.returncode, (0, 75), proc.stdout + proc.stderr)
            if proc.returncode == 75:
                self.run_cli("coordinator", "release", "--plan-id", "one",
                             "--lease-seconds", "0")
            rounds += 1
        rep = coordinator.report(self.con, "one")
        self.assertEqual(rep["done"], rep["ranges"])
        self.assertEqual(rep["commits"], len(units))
        self.assertEqual(rep["wasted_work"], 0)
        self.assertEqual(len(self.call_counts()), len(units))
        # A second node cannot steal r0's assigned ranges.
        self.assertFalse(self.run_cli("coordinator", "claim", "--plan-id", "one",
                                      "--node", "r1", "--out", str(packet_path))["claimed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
