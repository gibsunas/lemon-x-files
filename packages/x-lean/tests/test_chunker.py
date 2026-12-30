#!/usr/bin/env python3
"""Tests for streaming overlapping chunks and checker verdict mapping."""

import json
import os
import pathlib
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import chunker  # noqa: E402


class ChunkerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.export = self.root / "Results-solution.ndjson"
        self.expected = ["D%02d" % i for i in range(20)]
        with open(self.export, "w", encoding="utf-8") as fh:
            for name in self.expected:
                fh.write(json.dumps({"name": name, "level": 1}) + "\n")
        self.checker = [sys.executable, str(HERE / "fixture_checker.py")]

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, base=5, batch=6, ceiling=11):
        return chunker.build_chunks(self.export, self.root / "chunks",
                                    max_lines=ceiling, base_lines=base,
                                    batch_lines=batch, checker="con-ron")

    def test_chunks_overlap_on_base_and_cover_every_declaration(self):
        man = self.build()
        self.assertEqual(len(man["chunks"]), 3)
        self.assertEqual(man["base"]["lines"], 5)
        for desc in man["chunks"]:
            self.assertEqual(desc["base_sha256"], man["base"]["sha256"])
            self.assertLessEqual(desc["lines"], man["max_lines"])
        self.assertEqual(chunker.verify_chunks(man), 3)
        union = set()
        for desc in man["chunks"]:
            union.update(desc["declarations"])
        self.assertEqual(union, set(self.expected))
        # Chunk line counts: base + batch (5+6, 5+6, 5+3).
        self.assertEqual([d["lines"] for d in man["chunks"]], [11, 11, 8])

    def test_check_chunk_pass_decline_and_fail_are_distinct(self):
        man = self.build()
        desc = man["chunks"][0]
        for mode, want_ok, want_class in (
            ("pass", True, None),
            ("declined", False, "declined:"),
            ("fail", False, "failed:"),
        ):
            with self.subTest(mode=mode):
                env = dict(os.environ, FAKE_CHECKER_MODE=mode)
                old = os.environ.get("FAKE_CHECKER_MODE")
                os.environ["FAKE_CHECKER_MODE"] = mode
                try:
                    res = chunker.check_chunk(desc, self.checker,
                                              expected_sha=desc["sha256"])
                finally:
                    if old is None:
                        os.environ.pop("FAKE_CHECKER_MODE", None)
                    else:
                        os.environ["FAKE_CHECKER_MODE"] = old
                self.assertEqual(res["ok"], want_ok)
                if want_class:
                    self.assertTrue(res["error_class"].startswith(want_class))
                else:
                    self.assertIsNone(res["error_class"])
                self.assertEqual(len(res["observations"]), 1)
                self.assertEqual(res["observations"][0]["input_sha256"], desc["sha256"])
                self.assertTrue(res["coverage"])

    def test_tampered_chunk_is_refused_before_checking(self):
        man = self.build()
        desc = man["chunks"][0]
        with open(desc["path"], "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"name": "EVIL"}) + "\n")
        with self.assertRaises(ValueError):
            chunker.verify_chunks(man)
        res = chunker.check_chunk(desc, self.checker, expected_sha=desc["sha256"])
        self.assertFalse(res["ok"])
        self.assertIn("HASH_MISMATCH", res["error_class"])

    def test_checker_command_adds_jobs_only_for_real_kernels(self):
        old = os.environ.get("XLEAN_CHECKER_JOBS")
        os.environ["XLEAN_CHECKER_JOBS"] = "32"
        try:
            self.assertEqual(chunker.checker_command(["con-leche"], "a.ndjson"),
                             ["con-leche", "--jobs=32", "a.ndjson"])
            self.assertEqual(chunker.checker_command(["/opt/v4.37/bin/con-ron"], "a.ndjson"),
                             ["/opt/v4.37/bin/con-ron", "--jobs=32", "a.ndjson"])
            self.assertEqual(chunker.checker_command([sys.executable, "fake.py"], "a.ndjson"),
                             [sys.executable, "fake.py", "a.ndjson"])
        finally:
            if old is None:
                os.environ.pop("XLEAN_CHECKER_JOBS", None)
            else:
                os.environ["XLEAN_CHECKER_JOBS"] = old

    def test_resplit_after_declined_reaches_full_coverage(self):
        # First pass exceeds a strict ceiling -> declined; resplit with smaller batches.
        too_big = self.build(base=5, batch=15, ceiling=20)
        self.assertEqual(len(too_big["chunks"]), 1)
        os.environ["FAKE_CHECKER_MODE"] = "declined"
        try:
            declined = chunker.check_chunk(too_big["chunks"][0], self.checker)
        finally:
            os.environ.pop("FAKE_CHECKER_MODE", None)
        self.assertFalse(declined["ok"])
        self.assertTrue(declined["error_class"].startswith("declined:"))
        # Re-split into chunks under the ceiling; union of coverage is complete.
        fine = self.build(base=5, batch=6, ceiling=11)
        os.environ["FAKE_CHECKER_MODE"] = "pass"
        try:
            results = [chunker.check_chunk(d, self.checker) for d in fine["chunks"]]
        finally:
            os.environ.pop("FAKE_CHECKER_MODE", None)
        self.assertTrue(all(r["ok"] for r in results))
        covered = {c["declaration"] for r in results for c in r["coverage"]}
        self.assertEqual(covered, set(self.expected))


if __name__ == "__main__":
    unittest.main(verbosity=2)
