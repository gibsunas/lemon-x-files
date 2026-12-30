#!/usr/bin/env python3
"""The mirror test against standard Mathlib.

This is the expensive half: `import Mathlib` is a prebuilt closure, and each
compile is a real Lean run. It is skipped unless both are set:

    LEAN_PATH="$(cd ~/projects/lean-42i && lake env printenv LEAN_PATH)" \
    X_LEAN_MATHLIB=1 python3 tests/test_mathlib_mirror.py

It asserts the two things the ledger is for:

* two nodes compiling the same module against the same Mathlib closure produce
  the same fingerprint and the same olean hash;
* a proof with `require_identical` is proof-ready for that pair, and a variant
  source is recorded but refused by the proof boundary.
"""

import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import mirror_store  # noqa: E402
import server  # noqa: E402

SOURCE = """import Mathlib

/-- A standard Mathlib theorem used as a mirror probe. -/
theorem mirror_add_comm (a b : Nat) : a + b = b + a := Nat.add_comm a b

#check propext
#check Classical.choice
#check Quot.sound
"""


@unittest.skipUnless(os.environ.get("X_LEAN_MATHLIB"), "set X_LEAN_MATHLIB=1 and LEAN_PATH to run")
class MathlibMirrorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        lean_path = [p for p in os.environ.get("LEAN_PATH", "").split(os.pathsep) if p]
        if not lean_path:
            raise unittest.SkipTest("LEAN_PATH is empty")
        if not server.lean_identity().get("available"):
            raise unittest.SkipTest("no Lean")
        cls.tmp = tempfile.TemporaryDirectory(prefix="x-lean-mathlib-")
        root = pathlib.Path(cls.tmp.name)
        cls.old = dict(server.CFG)
        server.CFG.update({
            "node": "mac-studio-a",
            "work": root / "work",
            "store": root / "store",
            "allow_dest": [str(root)],
        })
        server.CFG["work"].mkdir(parents=True, exist_ok=True)
        server.CFG["store"].mkdir(parents=True, exist_ok=True)
        cls.root = root
        cls.lean_path = lean_path

    @classmethod
    def tearDownClass(cls):
        server.CFG.update(cls.old)
        cls.tmp.cleanup()

    def compile(self, node, source):
        server.CFG["node"] = node
        started = time.time()
        out = server.compile_module({
            "module": "MirrorTest",
            "source": source,
            "lean_path": self.lean_path,
            "timeout": 300,
        })
        print("\n%s: ok=%s %.1fs sha=%s" % (
            node, out["ok"], time.time() - started,
            out.get("witness", {}).get("olean_sha256", "")[:16]))
        self.assertTrue(out["ok"], out.get("stderr", "")[:1000])
        return out["witness"]

    def test_standard_mathlib_postulates_mirror(self):
        a = self.compile("mac-studio-a", SOURCE)
        b = self.compile("mac-studio-b", SOURCE)
        self.assertEqual(a["fingerprint"], b["fingerprint"])
        self.assertEqual(a["olean_sha256"], b["olean_sha256"])
        self.assertEqual(a["toolchain"]["platform"], server.native_platform())

        mirror = server.reassemble({
            "modules": ["MirrorTest"],
            "witnesses": [a, b],
            "require_identical": True,
        })
        self.assertTrue(mirror["ok"])
        self.assertTrue(mirror["identity"]["proof_ready"])
        self.assertTrue(mirror["mirrors"][0]["identical"])

        db = self.root / "mirrors.db"
        con = mirror_store.connect(db)
        try:
            mirror_store.record_witnesses(con, [a, b])
            mirror_store.record_mirrors(con, mirror)
            counts = mirror_store.counts(con)
            self.assertEqual(counts["witnesses"], 2)
            self.assertEqual(counts["identical_mirrors"], 1)
            out = mirror_store.query(con, "MirrorTest")
            self.assertEqual(len(out["mirrors"]), 1)
            self.assertTrue(out["mirrors"][0]["identical"])
        finally:
            con.close()
        print("\nledger: %s %s" % (db, json.dumps(counts)))

        variant = SOURCE.replace("mirror_add_comm", "mirror_add_comm'")
        c = self.compile("mac-studio-c", variant)
        loose = server.reassemble({
            "modules": ["MirrorTest"],
            "witnesses": [a, c],
        })
        self.assertTrue(loose["ok"])
        self.assertFalse(loose["identity"]["proof_ready"])
        strict = server.reassemble({
            "modules": ["MirrorTest"],
            "witnesses": [a, c],
            "require_identical": True,
        })
        self.assertFalse(strict["ok"])
        self.assertFalse(strict["identity"]["proof_ready"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
