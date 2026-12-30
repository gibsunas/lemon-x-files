#!/usr/bin/env python3
"""The two-core mirror test — the NanoPi shape.

A small node has two cores, so it runs **one compile at a time** and caps the
node at two slots. The mirror is two node identities, not two parallel Lean
processes; the test compiles sequentially and records both witnesses.

The pure half needs nothing installed. The real half uses only core Lean (no
Mathlib closure), so it fits a node with 2 cores and little free space.

    python3 tests/test_two_core_mirror.py

On the NanoPi, run the same command from this package directory. If Lean is not
on PATH, pass `--lean` through `server.CFG` or export `X_LEAN_BIN` before
starting the server; this test uses `server.CFG["lean"]`.
"""

import json
import os
import pathlib
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import mirror_store  # noqa: E402
import server  # noqa: E402

SOURCE = """def mirror_two_core : Nat := 42

theorem mirror_two_core_eq : mirror_two_core = 42 := rfl
"""


class TwoCoreMirrorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="x-lean-two-core-")
        root = pathlib.Path(cls.tmp.name)
        cls.old = dict(server.CFG)
        server.CFG.update({
            "node": "two-core-a",
            "work": root / "work",
            "store": root / "store",
            "allow_dest": [str(root)],
            "max_parallel": 2,
        })
        server.CFG["work"].mkdir(parents=True, exist_ok=True)
        server.CFG["store"].mkdir(parents=True, exist_ok=True)
        if os.environ.get("X_LEAN_BIN"):
            server.CFG["lean"] = os.environ["X_LEAN_BIN"]
            server.lean_identity(refresh=True)
        cls.root = root

    @classmethod
    def tearDownClass(cls):
        server.CFG.update(cls.old)
        cls.tmp.cleanup()

    def test_the_cap_is_two_on_a_two_core_node(self):
        status = server.status()
        self.assertEqual(status["max_parallel"], 2)
        self.assertIn("in_flight", status)

    def test_the_pure_mirror_is_recorded(self):
        # No Lean needed: the ledger and the mirror rule are independent of a
        # compile. This is the half that can run anywhere.
        a = {
            "module": "A", "node": "two-core-a", "platform": "aarch64-linux-gnu",
            "fingerprint": "f" * 64, "olean_sha256": "1" * 64,
            "toolchain": {"version": "4.36.0", "commit": "abc", "platform": "aarch64-linux-gnu"},
            "imports": [],
        }
        b = dict(a, node="two-core-b")
        mirror = server.reassemble({
            "modules": ["A"], "witnesses": [a, b], "require_identical": True,
        })
        self.assertTrue(mirror["ok"])
        self.assertTrue(mirror["identity"]["proof_ready"])
        db = self.root / "mirrors.db"
        con = mirror_store.connect(db)
        try:
            mirror_store.record_witnesses(con, [a, b])
            mirror_store.record_mirrors(con, mirror)
            counts = mirror_store.counts(con)
        finally:
            con.close()
        self.assertEqual(counts["witnesses"], 2)
        self.assertEqual(counts["identical_mirrors"], 1)

    def test_a_real_compile_is_a_mirror_on_two_cores(self):
        if not server.lean_identity().get("available"):
            self.skipTest("no Lean toolchain")
        a = server.compile_module({"module": "TwoCore", "source": SOURCE})
        self.assertTrue(a["ok"], a.get("stderr", "")[:800])
        server.CFG["node"] = "two-core-b"
        b = server.compile_module({"module": "TwoCore", "source": SOURCE})
        self.assertTrue(b["ok"], b.get("stderr", "")[:800])
        self.assertEqual(a["witness"]["fingerprint"], b["witness"]["fingerprint"])
        self.assertEqual(a["witness"]["olean_sha256"], b["witness"]["olean_sha256"])
        mirror = server.reassemble({
            "modules": ["TwoCore"],
            "witnesses": [a["witness"], b["witness"]],
            "require_identical": True,
        })
        self.assertTrue(mirror["ok"])
        self.assertTrue(mirror["identity"]["proof_ready"])
        print(json.dumps({
            "node": server.CFG["node"],
            "max_parallel": server.CFG["max_parallel"],
            "fingerprint": a["witness"]["fingerprint"][:16],
            "olean_sha256": a["witness"]["olean_sha256"][:16],
            "identical": mirror["mirrors"][0]["identical"],
            "proof_ready": mirror["identity"]["proof_ready"],
        }))


if __name__ == "__main__":
    unittest.main(verbosity=2)
