#!/usr/bin/env python3
"""End-to-end CLI tests: coordinator claim/commit + runner executor + file CAS."""

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
PKG = HERE.parent


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.db = str(self.root / "mirrors.db")
        self.cas = str(self.root / "cas")
        self.executor = str(HERE / "fixture_executor.py")
        self.env = dict(os.environ, XLEAN_EXEC_LOG=str(self.root / "exec_calls.jsonl"))

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, module, *args):
        proc = subprocess.run(
            [sys.executable, str(PKG / (module + ".py")), "--db", self.db, *args],
            text=True, capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}

    def test_full_cli_loop_with_crash_and_file_cas(self):
        units = [{"unit_id": "U%02d" % i, "module": "M.U%02d" % i,
                  "expected_sha256": "%064x" % (i + 1)} for i in range(6)]
        units_file = self.root / "units.json"
        units_file.write_text(json.dumps(units))
        plan = self.cli("coordinator", "plan", "--plan-id", "p1", "--goal", "g" * 64,
                        "--shards", "2", "--nodes", "r0,r1", "--units", str(units_file))
        self.assertEqual(plan["units"], 6)

        # Claim one packet, crash after spill, then re-claim and finish.
        packet_path = self.root / "packet.json"
        claimed = self.cli("coordinator", "claim", "--plan-id", "p1", "--node", "r0",
                           "--out", str(packet_path))
        self.assertTrue(claimed["claimed"])
        proc = subprocess.run(
            [sys.executable, str(PKG / "runner.py"), "--db", self.db, "run",
             "--packet", str(packet_path), "--executor", self.executor,
             "--cas-dir", self.cas, "--crash-at", "after_spill"],
            text=True, capture_output=True, env=self.env,
        )
        self.assertEqual(proc.returncode, 75, proc.stdout + proc.stderr)
        # Re-claim after releasing the crashed lease; CAS hits avoid recomputation.
        self.cli("coordinator", "release", "--plan-id", "p1", "--lease-seconds", "0")
        while True:
            claimed = self.cli("coordinator", "claim", "--plan-id", "p1",
                               "--out", str(packet_path))
            if not claimed["claimed"]:
                break
            proc = subprocess.run(
                [sys.executable, str(PKG / "runner.py"), "--db", self.db, "run",
                 "--packet", str(packet_path), "--executor", self.executor,
                 "--cas-dir", self.cas],
                text=True, capture_output=True, env=self.env,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            out = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertTrue(out["committed"] > 0 or out["skipped"] > 0)
        report = self.cli("coordinator", "report", "--plan-id", "p1")
        self.assertEqual(report["commits"], 6)
        self.assertEqual(report["done"], report["ranges"])
        self.assertEqual(report["wasted_work"], 0)
        # Executor log shows each unit computed exactly once despite the crash.
        log = (self.root / "exec_calls.jsonl")
        if log.is_file():
            calls = [json.loads(ln)["unit_id"] for ln in log.read_text().splitlines()]
            self.assertEqual(len(calls), len(set(calls)))


    def test_checker_executor_plugs_into_the_full_loop(self):
        import chunker
        export = self.root / "Results-solution.ndjson"
        with open(export, "w", encoding="utf-8") as fh:
            for i in range(12):
                fh.write(json.dumps({"name": "D%02d" % i}) + "\n")
        man = chunker.build_chunks(export, self.root / "chunks",
                                   max_lines=8, base_lines=3, batch_lines=5,
                                   checker="con-ron", toolchain="4.37.0-rc2")
        man_path = self.root / "chunks.json"
        chunker.write_manifest(man, man_path)
        units_path = self.root / "chunk_units.json"
        units_path.write_text(json.dumps(chunker.chunk_units(man)))
        self.cli("coordinator", "plan", "--plan-id", "gln", "--goal", "g" * 64,
                 "--shards", "4", "--nodes", "r0,r1,r2,r3,r4",
                 "--units", str(units_path))
        checker_cmd = "%s %s" % (sys.executable, HERE / "fixture_checker.py")
        env = dict(os.environ, FAKE_CHECKER_MODE="pass")
        while True:
            packet_path = self.root / "packet.json"
            claimed = self.cli("coordinator", "claim", "--plan-id", "gln",
                               "--out", str(packet_path))
            if not claimed["claimed"]:
                break
            cmd = ("%s %s --manifest %s --checkers con-leche,con-ron --checker-cmd '%s'"
                   % (sys.executable, PKG / "checker_executor.py", man_path, checker_cmd))
            proc = subprocess.run(
                [sys.executable, str(PKG / "runner.py"), "--db", self.db, "run",
                 "--packet", str(packet_path), "--executor", cmd,
                 "--cas-dir", self.cas],
                text=True, capture_output=True, env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rep = self.cli("coordinator", "report", "--plan-id", "gln")
        self.assertEqual(rep["done"], rep["ranges"])
        self.assertEqual(rep["commits"], len(man["chunks"]))
        self.assertEqual(rep["covered"], 12)
        self.assertEqual(rep["wasted_work"], 0)
        import mirror_store
        con = mirror_store.connect(self.db)
        try:
            self.assertEqual(mirror_store.coverage_union(con, "con-leche"), 12)
            self.assertEqual(mirror_store.coverage_union(con, "con-ron"), 12)
        finally:
            con.close()

        # A declined chunk is not completed work: no commit, no 'done' range.
        decl_db = str(self.root / "declined.db")
        self.db = decl_db
        self.cas = str(self.root / "declined_cas")
        self.cli("coordinator", "plan", "--plan-id", "gln2", "--goal", "g" * 64,
                 "--shards", "4", "--nodes", "r0", "--units", str(units_path))
        packet_path = self.root / "declined_packet.json"
        self.cli("coordinator", "claim", "--plan-id", "gln2", "--node", "r0",
                 "--out", str(packet_path))
        cmd = ("%s %s --manifest %s --checker con-ron --checker-cmd '%s'"
               % (sys.executable, PKG / "checker_executor.py", man_path, checker_cmd))
        proc = subprocess.run(
            [sys.executable, str(PKG / "runner.py"), "--db", decl_db, "run",
             "--packet", str(packet_path), "--executor", cmd,
             "--cas-dir", self.cas],
            text=True, capture_output=True,
            env=dict(os.environ, FAKE_CHECKER_MODE="declined"),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rep = self.cli("coordinator", "report", "--plan-id", "gln2")
        self.assertEqual(rep["done"], 0)
        self.assertEqual(rep["declined"], 1)
        self.assertEqual(rep["commits"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
