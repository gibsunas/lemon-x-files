#!/usr/bin/env python3
"""Tests for the SQLite mirror ledger. No Lean required."""

import json
import pathlib
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import mirror_store  # noqa: E402


def w(module, node, fp, olean, platform="arm64-apple-darwin"):
    return {
        "module": module,
        "node": node,
        "platform": platform,
        "fingerprint": fp,
        "olean_sha256": olean,
        "source_sha256": "a" * 64,
        "toolchain": {"version": "4.36.0", "commit": "abc", "platform": platform},
        "imports": [{"module": "Mathlib", "fingerprint": "b" * 64}],
    }


class MirrorStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = pathlib.Path(self.tmp.name) / "mirrors.db"
        self.con = mirror_store.connect(self.db)

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def test_records_witnesses_idempotently(self):
        rows = [w("A", "n1", "f" * 64, "1" * 64), w("A", "n2", "f" * 64, "1" * 64)]
        self.assertEqual(mirror_store.record_witnesses(self.con, rows), 2)
        self.assertEqual(mirror_store.record_witnesses(self.con, rows), 2)
        self.assertEqual(mirror_store.counts(self.con)["witnesses"], 2)

    def test_records_an_identical_mirror_group(self):
        result = {
            "mirrors": [{
                "module": "A", "count": 2, "nodes": ["n1", "n2"],
                "platforms": ["arm64-apple-darwin"],
                "fingerprints": ["f" * 64],
                "olean_sha256": ["1" * 64],
                "identical": True,
                "artifact_identical": True,
            }]
        }
        self.assertEqual(mirror_store.record_mirrors(self.con, result), 1)
        out = mirror_store.query(self.con, "A")
        self.assertTrue(out["mirrors"][0]["identical"])
        self.assertTrue(out["mirrors"][0]["artifact_identical"])
        self.assertEqual(out["mirrors"][0]["count"], 2)

    def test_a_divergent_group_is_recorded_not_rejected(self):
        result = {
            "mirrors": [{
                "module": "A", "count": 2, "nodes": ["n1", "n2"],
                "platforms": ["arm64-apple-darwin", "x86_64-unknown-linux"],
                "fingerprints": ["f" * 64, "e" * 64],
                "olean_sha256": ["1" * 64, "2" * 64],
                "identical": False,
                "artifact_identical": False,
            }]
        }
        mirror_store.record_mirrors(self.con, result)
        out = mirror_store.query(self.con, "A")
        self.assertFalse(out["mirrors"][0]["identical"])
        self.assertEqual(len(out["mirrors"][0]["fingerprints"]), 2)
        self.assertEqual(mirror_store.counts(self.con)["identical_mirrors"], 0)

    def test_a_witness_without_a_hash_is_refused(self):
        with self.assertRaises(ValueError):
            mirror_store.record_witnesses(self.con, [{"module": "A", "node": "n1"}])

    def test_signed_isotope_resolves_at_its_version_triple(self):
        key = b"test-key"
        record = {
            "family": "lean-isotope",
            "module": "Mathlib.Order.Category.BoolAlg",
            "theorem": "BoolAlg.coe_of",
            "fingerprint": "f" * 64,
            "olean_sha256": "1" * 64,
            "platform": "arm64-apple-darwin24.6.0",
            "lean_version": "4.36.0",
            "lean_commit": "611c117b",
            "mathlib_rev": "fc4f59e",
            "address": "lean-claim:112f6dd1b7ff6794",
        }
        out = mirror_store.record_isotope(self.con, record, key=key, signer="test")
        self.assertEqual(out["signed"], 1)
        self.assertTrue(out["id"].startswith("lean-isotope:"))
        rows = mirror_store.resolve_isotope(
            self.con, record["module"], "4.36.0", "611c117b", "fc4f59e",
            record["platform"], key=key,
        )
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["verified"])
        # The triple is the lookup key: a different commit is not this isotope.
        other = mirror_store.resolve_isotope(
            self.con, record["module"], "4.36.0", "deadbeef", "fc4f59e",
            record["platform"], key=key,
        )
        self.assertEqual(other, [])
        # A tampered payload does not verify.
        tampered = dict(rows[0])
        tampered["olean_sha256"] = "2" * 64
        self.assertFalse(mirror_store.verify_isotope(tampered, key))
        # A child isotope carries the parent isotope id in built_on.
        child = dict(record)
        child["module"] = "Mathlib.Order.Category.FinBoolAlg"
        child["theorem"] = "FinBoolAlg.coe_of"
        child["built_on"] = [out["id"]]
        cout = mirror_store.record_isotope(self.con, child, key=key)
        crows = mirror_store.resolve_isotope(
            self.con, child["module"], "4.36.0", "611c117b", "fc4f59e",
            record["platform"], key=key,
        )
        self.assertEqual(crows[0]["built_on"], [out["id"]])
        self.assertNotEqual(cout["id"], out["id"])

    def test_unsigned_isotope_is_recorded_but_not_signed(self):
        record = {
            "module": "M", "fingerprint": "f" * 64, "olean_sha256": "1" * 64,
            "platform": "p", "lean_version": "4.36.0", "lean_commit": "c",
        }
        out = mirror_store.record_isotope(self.con, record)
        self.assertEqual(out["signed"], 0)
        self.assertIsNone(out["signature"])
        self.assertFalse(mirror_store.verify_isotope(out, b"test-key"))

    def test_targets_are_open_until_a_claim_resolves_them(self):
        targets = [{
            "address": "lean-target:901bc79c16ad716e",
            "module": "Mathlib.Order.Int.LeastGreatest",
            "theorem": "Int.exists_least_of_bdd",
            "statement_sha256": "b3" * 32,
            "built_on": [],
        }]
        self.assertEqual(mirror_store.record_targets(self.con, targets, owner="mac-studio"), 1)
        self.assertEqual(mirror_store.counts(self.con)["open_targets"], 1)
        self.assertEqual(len(mirror_store.open_targets(self.con, "mac-studio")), 1)
        mirror_store.resolve_target(self.con, targets[0]["address"], "lean-claim:fa6e2bd4")
        self.assertEqual(mirror_store.counts(self.con)["open_targets"], 0)
        rows = mirror_store.query_targets(self.con, status="resolved")
        self.assertEqual(rows[0]["resolved_by"], "lean-claim:fa6e2bd4")

    def test_retarget_trajectory_walks_the_moves(self):
        mirror_store.record_targets(self.con, [
            {"address": "lean-target:g0", "module": "G", "theorem": "g", "statement_sha256": "a" * 64, "built_on": ["lean-target:h"]},
            {"address": "lean-target:g1", "module": "G", "theorem": "g", "statement_sha256": "a" * 64, "built_on": ["lean-claim:h"]},
        ], owner="test")
        mirror_store.record_retarget(self.con, "lean-target:g0", "lean-target:g1",
                                     parent="lean-target:h", claim="lean-claim:h")
        mirror_store.record_retarget(self.con, "lean-target:g1", "lean-target:g2",
                                     parent="lean-target:k", claim="lean-claim:k")
        path = mirror_store.trajectory(self.con, "lean-target:g0")
        self.assertEqual(len(path), 2)
        self.assertEqual(path[0]["to_address"], "lean-target:g1")
        self.assertEqual(path[1]["to_address"], "lean-target:g2")
        self.assertEqual(mirror_store.counts(self.con)["retargets"], 2)
        self.assertEqual(mirror_store.counts(self.con)["open_targets"], 0)
        retargeted = mirror_store.query_targets(self.con, status="retargeted")
        self.assertEqual(retargeted[0]["address"], "lean-target:g0")
        self.assertEqual(retargeted[0]["superseded_by"], "lean-target:g1")

    def test_artifacts_are_keyed_by_olean_hash_and_can_be_pinned(self):
        mirror_store.record_artifact(self.con, {
            "olean_sha256": "1" * 64, "module": "A", "fingerprint": "f" * 64,
            "platform": "arm64-apple-darwin", "size": 100,
            "store": "file", "locator": "11/" + "1" * 64 + ".olean",
            "state": "cold", "verified": True,
        })
        rows = mirror_store.query_artifacts(self.con, module="A")
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["verified"])
        self.assertEqual(mirror_store.counts(self.con)["cold_artifacts"], 1)
        mirror_store.mark_artifact(self.con, "1" * 64, state="local", pinned=True,
                                   local_path="/tmp/A.olean")
        rows = mirror_store.query_artifacts(self.con, sha="1" * 64)
        self.assertTrue(rows[0]["pinned"])
        self.assertEqual(rows[0]["state"], "local")
        self.assertEqual(mirror_store.counts(self.con)["pinned_artifacts"], 1)

    def test_cli_round_trip(self):
        witness_file = pathlib.Path(self.tmp.name) / "witnesses.json"
        witness_file.write_text(json.dumps([w("A", "n1", "f" * 64, "1" * 64)]))
        mirror_store.main(["--db", str(self.db), "record", "--witnesses", str(witness_file)])
        self.assertEqual(mirror_store.counts(self.con)["witnesses"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
