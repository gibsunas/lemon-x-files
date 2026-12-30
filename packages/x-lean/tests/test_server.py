#!/usr/bin/env python3
"""Tests for the x-lean MCP surface.

The pure tests need no Lean: they are the ordinal, the plan, the conflict and
the link rules. The end-to-end tests compile a real module with the node's Lean
and are skipped when no toolchain is installed. Run:

    python3 tests/test_server.py
"""

import hashlib
import http.client
import json
import os
import pathlib
import sqlite3  # noqa: F401  (kept out of the transport; proves stdlib-only)
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import server  # noqa: E402

H = lambda s: hashlib.sha256(s.encode()).hexdigest()


@contextmanager
def allowed(*roots):
    old = list(server.CFG["allow_dest"])
    server.CFG["allow_dest"] = [str(r) for r in roots]
    try:
        yield
    finally:
        server.CFG["allow_dest"] = old


@contextmanager
def cache_env(root):
    root = pathlib.Path(root)
    keys = ("work", "store", "artifacts", "ledger", "allow_dest")
    old = {k: server.CFG[k] for k in keys}
    server.CFG["work"] = root / "work"
    server.CFG["store"] = root / "store"
    server.CFG["artifacts"] = root / "artifacts"
    server.CFG["ledger"] = root / "mirrors.db"
    server.CFG["allow_dest"] = []
    for k in ("work", "store", "artifacts"):
        server.CFG[k].mkdir(parents=True, exist_ok=True)
    try:
        yield
    finally:
        server.CFG.update(old)


def witness(module, imports=None, fp=None, olean=None, node="n1", speculative=False,
            path=None, platform=None):
    plat = platform or server.native_platform()
    return {
        "module": module,
        "source_sha256": H("source:" + module),
        "toolchain": {"version": "4.36.0", "commit": "test", "platform": plat},
        "platform": plat,
        "imports": imports or [],
        "fingerprint": fp or H("fp:" + module),
        "olean_sha256": olean or H("olean:" + module),
        "olean_path": path,
        "node": node,
        "speculative": speculative,
    }


class PureTest(unittest.TestCase):
    def test_the_surface_is_declared_once(self):
        surface = server.load_surface(HERE.parent / "surface.json")
        names = [t["name"] for t in surface["tools"]]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(
            set(names),
            {"lean.status", "lean.plan", "lean.compile", "lean.link",
             "lean.reassemble", "lean.speculate", "lean.adopt", "lean.target", "lean.targets", "lean.index", "lean.shard", "lean.shim", "lean.fanout", "lean.merge", "lean.schedule", "lean.backwards", "lean.resume", "lean.claim", "lean.cache",
             "lean.sections", "lean.batch"},
        )

    def test_adopt_turns_an_existing_artifact_into_a_witness(self):
        with tempfile.TemporaryDirectory() as td:
            td = pathlib.Path(td)
            source = td / "Known.lean"
            source.write_text("def known : Nat := 42\n")
            olean = td / "Known.olean"
            olean.write_bytes(b"known-olean")
            out = server.adopt({
                "module": "Known",
                "source_path": str(source),
                "olean_path": str(olean),
                "toolchain": {"version": "4.33.1", "commit": "819816b2",
                              "platform": "arm64-apple-darwin24.6.0"},
                "imports": ["Mathlib"],
            })
            w = out["witness"]
            self.assertEqual(w["source_sha256"], server.sha256_file(source))
            self.assertEqual(w["olean_sha256"], server.sha256_file(olean))
            self.assertEqual(w["platform"], "arm64-apple-darwin24.6.0")
            self.assertEqual(w["imports"][0]["module"], "Mathlib")

    def test_a_target_is_paradoxical_until_a_claim_resolves_it(self):
        t = server.target({
            "module": "M", "theorem": "m", "statement": "the statement",
        })["target"]
        self.assertTrue(t["address"].startswith("lean-target:"))
        self.assertEqual(t["status"], "paradoxical")
        self.assertFalse(t["resolved"])
        claim = server.claim({
            "module": "M", "theorem": "m", "statement": "the statement",
            "proof_fingerprint": H("proof"), "olean_sha256": H("olean"),
            "sorries": 0, "axioms": [], "resolves": t["address"],
        })["claim"]
        self.assertEqual(claim["resolves"], t["address"])
        self.assertEqual(claim["ordinal"], "null -> witnessNull")
        self.assertNotEqual(claim["address"], t["address"])
        other = server.target({
            "module": "M", "theorem": "m", "statement": "a different statement",
        })["target"]
        self.assertNotEqual(other["address"], t["address"])

    def test_schedule_reads_built_on_and_releases_the_child(self):
        a = server.target({"module": "A", "theorem": "a", "statement": "sa"})["target"]
        b = server.target({"module": "B", "theorem": "b", "statement": "sb"})["target"]
        c = server.target({"module": "C", "theorem": "c", "statement": "sc",
                           "built_on": [a["address"], b["address"]]})["target"]
        targets = [a, b, c]
        first = server.schedule({"targets": targets, "nodes": ["n1", "n2"]})
        self.assertEqual(first["ready"], sorted([a["address"], b["address"]]))
        self.assertEqual(first["blocked"][0]["target"], c["address"])
        self.assertEqual(first["sections"][0]["rank"], 0)
        self.assertEqual(first["sections"][1]["rank"], 1)
        second = server.schedule({"targets": targets, "resolved": [a["address"], b["address"]]})
        self.assertEqual(second["ready"], [c["address"]])
        self.assertEqual(second["blocked"], [])

    def test_backwards_inserts_hypotheticals_and_orders_the_plan(self):
        out = server.backwards({
            "goal": {"module": "G", "theorem": "g", "statement": "the goal"},
            "hypotheticals": [
                {"module": "H1", "theorem": "h1", "statement": "hyp one"},
                {"module": "H2", "theorem": "h2", "statement": "hyp two"},
            ],
        })
        self.assertEqual(out["status"], "hypothetical")
        self.assertEqual(len(out["hypotheticals"]), 2)
        self.assertEqual(out["reverse_order"][0], out["goal"]["address"])
        self.assertEqual(out["forward_order"][-1], out["goal"]["address"])
        sched = server.schedule({"targets": [out["goal"]] + out["hypotheticals"]})
        self.assertEqual(sched["ready"], sorted(out["assumes"]))
        self.assertEqual(sched["blocked"][0]["target"], out["goal"]["address"])

    def test_resume_retargets_the_child_on_the_parent_claim(self):
        h = server.target({"module": "H", "theorem": "h", "statement": "hyp"})["target"]
        g = server.target({"module": "G", "theorem": "g", "statement": "goal",
                           "built_on": [h["address"]]})["target"]
        open_state = server.resume({"targets": [h, g]})
        self.assertEqual([t["address"] for t in open_state["next"]], [h["address"]])
        self.assertEqual(open_state["blocked"][0]["target"], g["address"])
        h_resolved = dict(h, resolved_by="lean-claim:h")
        resumed = server.resume({
            "targets": [h_resolved, g],
            "resolved": ["lean-claim:h"],
        })
        self.assertEqual(resumed["blocked"], [])
        self.assertEqual(len(resumed["next"]), 1)
        new = resumed["next"][0]
        self.assertNotEqual(new["address"], g["address"])
        self.assertEqual(new["built_on"], ["lean-claim:h"])
        self.assertEqual(resumed["retargeted"][0]["from"], g["address"])

    def test_index_makes_virtual_pointers_and_shard_boundaries(self):
        idx = server.index({"modules": [
            {"module": "A", "imports": []},
            {"module": "B", "imports": ["A"]},
            {"module": "C", "imports": ["B"]},
            {"module": "D", "imports": ["C"]},
        ]})
        self.assertEqual(len(idx["pointers"]), 4)
        self.assertTrue(all(p["status"] == "virtual" for p in idx["pointers"]))
        self.assertEqual(len(idx["edges"]), 3)
        sh = server.shard({
            "pointers": idx["pointers"], "nodes": ["s0", "s1"],
            "assignment": {"A": 0, "B": 0, "C": 1, "D": 1},
        })
        self.assertEqual(len(sh["shards"]), 2)
        self.assertEqual(sh["shards"][0]["ready"], ["A", "B"])
        self.assertEqual(sh["shards"][0]["blocked"], [])
        self.assertEqual(sh["shards"][1]["blocked"], ["C", "D"])
        self.assertTrue(any(b["import"] == "B" for b in sh["shards"][1]["boundary"]))
        self.assertTrue(all(s["status"] == "virtual" for s in sh["cross_edges"]))

    def test_a_shim_pointer_makes_a_cross_shard_dependent_hypothetical(self):
        idx = server.index({"modules": [
            {"module": "S", "status": "shim", "olean_sha256": "a" * 64, "imports": []},
            {"module": "D", "imports": ["S"]},
            {"module": "E", "imports": ["D"]},
        ]})
        self.assertEqual([p["status"] for p in idx["pointers"]], ["virtual", "virtual", "shim"])
        self.assertEqual(idx["collection"]["shims"], 1)
        sh = server.shard({"pointers": idx["pointers"], "nodes": ["s0", "s1"],
                           "assignment": {"S": 0, "D": 1, "E": 1}})
        self.assertEqual(sh["shards"][1]["blocked"], [])
        self.assertEqual(sh["shards"][1]["hypothetical"], ["D", "E"])
        self.assertEqual(sh["shards"][1]["boundary"][0]["status"], "shim")

    def test_an_unindexed_import_is_a_boundary_not_a_free_external(self):
        idx = server.index({"modules": [{"module": "A", "imports": ["Mathlib"]}]})
        blocked = server.shard({"pointers": idx["pointers"], "nodes": ["s0", "s1"],
                                "assignment": {"A": 0}})
        self.assertEqual(blocked["shards"][0]["blocked"], ["A"])
        self.assertEqual(blocked["shards"][0]["boundary"][0]["reason"], "unindexed")
        free = server.shard({"pointers": idx["pointers"], "nodes": ["s0", "s1"],
                             "external": ["Mathlib"], "assignment": {"A": 0}})
        self.assertEqual(free["shards"][0]["ready"], ["A"])
        self.assertEqual(free["shards"][0]["external"], ["Mathlib"])

    def test_fanout_separates_real_ready_from_hypothetical_and_blocked(self):
        plan = server.fanout({
            "modules": ["H", "G", "K"],
            "edges": [{"module": "G", "imports": ["H"]},
                      {"module": "K", "imports": ["G"]}],
            "shims": ["H"],
        })
        self.assertTrue(plan["ok"], plan)
        self.assertEqual(plan["hypothetical"], ["G", "K"])
        self.assertEqual(plan["real_ready"], [])
        self.assertEqual(plan["discharge_order"], ["H"])
        real = server.fanout({
            "modules": ["H", "G"],
            "edges": [{"module": "G", "imports": ["H"]}],
            "real": ["H"],
        })
        self.assertEqual(real["real_ready"], ["G"])
        self.assertEqual(real["hypothetical"], [])
        missing_external = server.fanout({
            "modules": ["G"],
            "edges": [{"module": "G", "imports": ["Mathlib"]}],
        })
        self.assertEqual(missing_external["blocked"][0]["missing"], ["Mathlib"])
        with_external = server.fanout({
            "modules": ["G"],
            "edges": [{"module": "G", "imports": ["Mathlib"]}],
            "external": ["Mathlib"],
        })
        self.assertEqual(with_external["real_ready"], ["G"])
        shim_only = server.fanout({
            "modules": ["G"],
            "edges": [{"module": "G", "imports": ["H"]}],
            "shims": ["H"],
        })
        self.assertEqual(shim_only["hypothetical"], ["G"])
        self.assertEqual(shim_only["discharge_order"], ["H"])

    def test_a_verified_olean_spills_cold_and_rehydrates_after_a_restart(self):
        with tempfile.TemporaryDirectory() as td:
            with cache_env(td):
                local = server.CFG["work"] / "A.olean"
                local.write_bytes(b"olean bytes for A")
                sha = hashlib.sha256(local.read_bytes()).hexdigest()
                w = witness("A", olean=sha, path=str(local))
                put = server.cache({"action": "put", "witness": w, "evict": True,
                                    "verified": True})
                self.assertTrue(put["ok"], put)
                self.assertEqual(put["state"], "cold")
                self.assertFalse(local.exists())
                cas = pathlib.Path(put["path"])
                self.assertTrue(cas.is_file())
                self.assertEqual(hashlib.sha256(cas.read_bytes()).hexdigest(), sha)
                status = server.cache({"action": "status"})
                self.assertEqual(status["counts"]["artifacts"], 1)
                self.assertEqual(status["counts"]["cold_artifacts"], 1)
                got = server.cache({"action": "get", "module": "A"})
                self.assertTrue(got["ok"], got)
                out = pathlib.Path(got["materialized"][0]["path"])
                self.assertTrue(out.is_file())
                self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(), sha)
                self.assertEqual(server.cache({"action": "list"})["artifacts"][0]["state"], "local")
                self.assertTrue(server.cache({"action": "pin", "olean_sha256": sha})["ok"])
                refused = server.cache({"action": "evict", "module": "A"})
                self.assertFalse(refused["ok"])
                self.assertEqual(refused["refused"][0]["reason"], "pinned")
                forced = server.cache({"action": "evict", "module": "A", "force": True})
                self.assertTrue(forced["ok"], forced)
                self.assertFalse(out.exists())
                self.assertEqual(server.cache({"action": "list"})["artifacts"][0]["state"], "cold")

    def test_a_cache_put_refuses_a_hash_mismatch_and_never_evicts(self):
        with tempfile.TemporaryDirectory() as td:
            with cache_env(td):
                local = server.CFG["work"] / "B.olean"
                local.write_bytes(b"not the expected bytes")
                w = witness("B", olean=H("different"), path=str(local))
                with self.assertRaises(server.Refused) as caught:
                    server.cache({"action": "put", "witness": w, "evict": True})
                self.assertEqual(caught.exception.code, "OLEAN_HASH_MISMATCH")
                self.assertTrue(local.exists())

    def test_merge_dedupes_peer_collections_and_schedules_by_closure(self):
        a = server.target({"module": "A", "theorem": "a", "statement": "sa"})["target"]
        b = server.target({"module": "B", "theorem": "b", "statement": "sb"})["target"]
        c = server.target({"module": "C", "theorem": "c", "statement": "sc",
                           "built_on": ["lean-claim:a", "lean-claim:b"]})["target"]
        merged = server.merge_targets({"collections": [
            {"collection": {"id": "one", "owner": "mac"}, "targets": [a, b]},
            {"collection": {"id": "two", "owner": "jack"}, "targets": [b, c]},
        ]})
        self.assertEqual(merged["collection"]["count"], 3)
        self.assertEqual(merged["duplicates"][0]["target"], b["address"])
        self.assertEqual(len(merged["sources"]), 2)
        a_t = dict(a, resolved_by="lean-claim:a")
        b_t = dict(b, resolved_by="lean-claim:b")
        sched = server.schedule({
            "targets": [a_t, b_t, c], "by": "closure",
        })
        self.assertEqual(sched["ready"], [c["address"]])
        closure_groups = [g for g in sched["sections"] if c["address"] in g["targets"]]
        self.assertEqual(closure_groups[0]["targets"], [c["address"]])
        self.assertEqual(closure_groups[0]["closure"], sorted([a["address"], b["address"]]))

    def test_a_targets_collection_carries_the_paradoxes(self):
        out = server.targets({
            "name": "peer-targets",
            "owner": "mac-studio",
            "targets": [
                {"module": "M", "theorem": "m", "statement": "the statement"},
                {"module": "M", "theorem": "m", "statement": "the statement"},
                {"module": "N", "theorem": "n", "statement": "another", "built_on": ["lean-claim:abc"]},
            ],
        })
        self.assertEqual(out["collection"]["count"], 2)
        self.assertTrue(out["collection"]["id"].startswith("lean-targets:"))
        self.assertEqual(out["duplicates"][0]["count"], 2)
        self.assertTrue(all(b["runtime"]["unverified"] for b in out["bom"]))
        self.assertTrue(any(e["kind"] == "composes" for e in out["edges"]))

    def test_a_claim_refuses_a_mismatched_target(self):
        t = server.target({
            "module": "M", "theorem": "m", "statement": "the statement",
        })["target"]
        with self.assertRaises(server.Refused) as ctx:
            server.claim({
                "module": "M", "theorem": "m", "statement": "different",
                "proof_fingerprint": H("proof"), "olean_sha256": H("olean"),
                "sorries": 0, "axioms": [], "resolves": t["address"],
            })
        self.assertEqual(ctx.exception.code, "TARGET_MISMATCH")

    def test_a_full_claim_is_an_address_others_can_build_on(self):
        parent = server.claim({
            "module": "Statements",
            "theorem": "RiemannZetaZerosOnLine",
            "statement": "∀ s : ℂ, riemannZeta s = 0 → ...",
            "proof_fingerprint": H("parent-proof"),
            "olean_sha256": H("parent-olean"),
            "sorries": 0,
            "axioms": ["propext", "Classical.choice", "Quot.sound"],
        })
        self.assertTrue(parent["claim"]["full"])
        self.assertTrue(parent["claim"]["address"].startswith("lean-claim:"))
        child = server.claim({
            "module": "ReciprocityTheory.Main",
            "theorem": "main",
            "statement": "the target",
            "proof_fingerprint": H("child-proof"),
            "olean_sha256": H("child-olean"),
            "sorries": 0,
            "axioms": ["propext"],
            "built_on": [parent["claim"]["address"]],
        })
        self.assertNotEqual(parent["claim"]["address"], child["claim"]["address"])
        self.assertIn(parent["claim"]["address"], child["claim"]["built_on"])
        self.assertTrue(any(e["to"] == parent["claim"]["address"] for e in child["edges"]))
        # A sorries claim is not full, and a non-standard axiom is not full.
        partial = server.claim({"module": "A", "theorem": "a", "statement": "s", "sorries": 1})
        self.assertFalse(partial["claim"]["full"])
        native = server.claim({"module": "A", "theorem": "a", "statement": "s",
                               "axioms": ["Lean.ofReduceBool"]})
        self.assertFalse(native["claim"]["full"])

    def test_sections_group_like_with_like(self):
        edges = [
            {"module": "B", "imports": ["A"]},
            {"module": "C", "imports": ["A"]},
            {"module": "D", "imports": ["B", "C"]},
            {"module": "E", "imports": ["B"]},
        ]
        witnesses = [witness("A"), witness("B"), witness("D")]
        out = server.sections({
            "modules": ["A", "B", "C", "D", "E"],
            "edges": edges,
            "witnesses": witnesses,
            "by": "closure",
        })
        self.assertTrue(out["ok"])
        by_modules = {tuple(g["modules"]): g for g in out["groups"]}
        self.assertIn(("B", "C"), by_modules)
        self.assertEqual(by_modules[("B", "C")]["witnessed"], ["B"])
        self.assertEqual(by_modules[("B", "C")]["missing"], ["C"])
        self.assertIn(("E",), by_modules)
        self.assertIn(("D",), by_modules)
        rank = server.sections({
            "modules": ["A", "B", "C", "D", "E"],
            "edges": edges,
            "witnesses": witnesses,
            "by": "rank",
        })
        rank2 = [g for g in rank["groups"] if g.get("rank") == 2]
        self.assertEqual(rank2[0]["modules"], ["D", "E"])

    def test_a_batch_is_a_collection_with_edges_and_a_bom(self):
        out = server.batch({
            "name": "streamed-cache",
            "entries": [
                {"module": "Statements", "olean_sha256": H("s"), "size": 20800},
                {"module": "BuildAid", "olean_sha256": H("b"), "size": 1,
                 "platform": "other-arch-other-os"},
            ],
        })
        self.assertTrue(out["ok"])
        self.assertEqual(out["collection"]["count"], 2)
        self.assertFalse(out["collection"]["may_be_empty"])
        self.assertTrue(out["collection"]["id"].startswith("lean-batch:"))
        kinds = [e["kind"] for e in out["edges"]]
        self.assertIn("graft", kinds)
        self.assertEqual(len(out["bom"]), 2)
        self.assertTrue(all("artifacts" in b for b in out["bom"]))

    def test_a_batch_identifies_a_duplicate_but_not_as_a_conflict(self):
        same = {"module": "Statements", "olean_sha256": H("s"), "size": 20800}
        out = server.batch({
            "name": "duplicated",
            "entries": [same, dict(same), {"module": "BuildAid.D4", "olean_sha256": H("b")}],
        })
        self.assertTrue(out["ok"])
        self.assertEqual(out["collection"]["count"], 2)
        self.assertEqual(out["duplicates"][0]["module"], "Statements")
        self.assertEqual(out["duplicates"][0]["count"], 2)
        self.assertEqual(out["conflicts"], [])

    def test_a_batch_with_no_entries_is_refused(self):
        with self.assertRaises(server.Refused):
            server.batch({"entries": []})

    def test_unknown_tool_is_refused(self):
        with self.assertRaises(server.Refused) as ctx:
            server.dispatch("lean.nope", {})
        self.assertEqual(ctx.exception.code, "TOOL_UNKNOWN")

    def test_partials_reassemble_into_one_ordinal(self):
        modules = ["M%02d" % i for i in range(1, 11)]
        edges = [{"module": m, "imports": []} for m in modules]
        partials = {
            "alpha": [witness(m, node="alpha") for m in ["M03", "M01", "M02"]],
            "beta": [witness(m, node="beta") for m in ["M02", "M03", "M04", "M05"]],
            "gamma": [witness(m, node="gamma") for m in ["M05", "M06", "M07", "M08", "M09", "M10"]],
        }
        out = server.reassemble({
            "modules": modules,
            "edges": edges,
            "witnesses": [w for p in partials.values() for w in p],
        })
        self.assertTrue(out["ok"])
        self.assertTrue(out["complete"])
        self.assertEqual([o["module"] for o in out["ordinal"]], modules)
        self.assertTrue(any(m["count"] > 1 for m in out["mirrors"]))
        self.assertTrue(any(m["identical"] for m in out["mirrors"]))
        self.assertEqual(out["gaps"], [])

    def test_a_withheld_module_is_a_gap_not_a_shorter_ordinal(self):
        modules = ["M%d" % i for i in range(1, 6)]
        out = server.reassemble({
            "modules": modules,
            "edges": [{"module": m, "imports": []} for m in modules],
            "witnesses": [witness(m) for m in ["M1", "M2", "M3", "M4"]],
        })
        self.assertFalse(out["ok"])
        self.assertEqual(out["gaps"], ["M5"])
        self.assertEqual(out["collections"]["gapped"], ["M5"])

    def test_ranks_follow_the_import_edge(self):
        out = server.reassemble({
            "modules": ["A", "B", "C"],
            "edges": [{"module": "B", "imports": ["A"]}, {"module": "C", "imports": ["B"]}],
            "witnesses": [
                witness("A"),
                witness("B", imports=[{"module": "A", "fingerprint": H("fp:A")}]),
                witness("C", imports=[{"module": "B", "fingerprint": H("fp:B")}]),
            ],
        })
        ranks = {o["module"]: o["rank"] for o in out["ordinal"]}
        self.assertEqual(ranks, {"A": 0, "B": 1, "C": 2})

    def test_two_artifacts_at_one_module_are_recorded_then_refused_by_a_proof(self):
        out = server.reassemble({
            "modules": ["A"],
            "witnesses": [witness("A", olean=H("one")), witness("A", olean=H("two"), node="n2")],
        })
        # The scheduler records the conflict and still assembles an ordinal.
        self.assertTrue(out["ok"])
        self.assertEqual(out["conflicts"][0]["module"], "A")
        self.assertEqual(out["collections"]["conflict"], ["A"])
        self.assertFalse(out["identity"]["proof_ready"])
        # The proof that requires identity is the one that refuses.
        strict = server.reassemble({
            "modules": ["A"],
            "witnesses": [witness("A", olean=H("one")), witness("A", olean=H("two"), node="n2")],
            "require_identical": True,
        })
        self.assertFalse(strict["ok"])

    def test_two_fingerprints_are_recorded_not_forced(self):
        out = server.reassemble({
            "modules": ["A"],
            "witnesses": [witness("A", fp=H("one")), witness("A", fp=H("two"), node="n2")],
        })
        # The scheduler records the variant and still assembles an ordinal.
        self.assertTrue(out["ok"])
        self.assertEqual(out["variants"][0]["module"], "A")
        self.assertEqual(out["collections"]["divergent"], ["A"])
        self.assertTrue(out["mirrors"][0]["artifact_identical"])
        self.assertFalse(out["identity"]["proof_ready"])
        # A proof that requires identity is the one that refuses.
        strict = server.reassemble({
            "modules": ["A"],
            "witnesses": [witness("A", fp=H("one")), witness("A", fp=H("two"), node="n2")],
            "require_identical": True,
        })
        self.assertFalse(strict["ok"])
        self.assertFalse(strict["identity"]["proof_ready"])

    def test_two_identical_mirrors_are_proof_ready(self):
        out = server.reassemble({
            "modules": ["A"],
            "witnesses": [witness("A", node="n1"), witness("A", node="n2")],
            "require_identical": True,
        })
        self.assertTrue(out["ok"])
        self.assertTrue(out["mirrors"][0]["identical"])
        self.assertTrue(out["identity"]["proof_ready"])
        self.assertEqual(out["collections"]["identical"], ["A"])

    def test_cross_platform_artifacts_are_identical_but_claims_differ(self):
        # The real Mac Studio / NanoPi result: same olean bytes, different
        # platform-scoped fingerprints.
        a = witness("A", platform="arm64-apple-darwin24.6.0",
                    fp=H("mac"), olean=H("same-bytes"), node="mac")
        b = witness("A", platform="aarch64-unknown-linux-gnu",
                    fp=H("linux"), olean=H("same-bytes"), node="nanopi")
        out = server.reassemble({
            "modules": ["A"], "witnesses": [a, b],
            "require_artifact_identical": True,
        })
        self.assertTrue(out["ok"])
        self.assertTrue(out["mirrors"][0]["artifact_identical"])
        self.assertFalse(out["mirrors"][0]["identical"])
        self.assertTrue(out["identity"]["artifact_ready"])
        self.assertFalse(out["identity"]["proof_ready"])
        strict = server.reassemble({
            "modules": ["A"], "witnesses": [a, b], "require_identical": True,
        })
        self.assertFalse(strict["ok"])

    def test_a_farmed_build_and_a_native_build_are_two_claims_one_choice(self):
        native = server.native_platform()
        out = server.reassemble({
            "modules": ["A"],
            "witnesses": [
                witness("A", platform=native, fp=H("native"), olean=H("native-bytes")),
                witness("A", platform="other-arch-other-os", fp=H("foreign"),
                        olean=H("foreign-bytes"), node="n2"),
            ],
            "target_platform": native,
        })
        self.assertTrue(out["ok"])
        self.assertEqual(out["ordinal"][0]["module"], "A")
        self.assertEqual(out["ordinal"][0]["platform"], native)
        self.assertEqual(out["alternatives"][0]["module"], "A")
        self.assertEqual(out["variants"][0]["module"], "A")
        self.assertFalse(out["identity"]["proof_ready"])

    def test_a_foreign_platform_is_reported_not_treated_as_a_gap(self):
        native = server.native_platform()
        out = server.reassemble({
            "modules": ["A", "B"],
            "witnesses": [
                witness("A", platform=native),
                witness("B", platform="other-arch-other-os", node="n2"),
            ],
            "target_platform": native,
        })
        self.assertTrue(out["ok"])
        self.assertEqual(out["foreign"], ["B"])
        self.assertEqual(out["collections"]["foreign"], ["B"])
        self.assertNotIn("B", out["gaps"])

    def test_a_cycle_is_refused(self):
        out = server.reassemble({
            "modules": ["A", "B"],
            "edges": [{"module": "A", "imports": ["B"]}, {"module": "B", "imports": ["A"]}],
            "witnesses": [
                witness("A", imports=[{"module": "B", "fingerprint": H("fp:B")}]),
                witness("B", imports=[{"module": "A", "fingerprint": H("fp:A")}]),
            ],
        })
        self.assertFalse(out["ok"])
        self.assertEqual(out["cycles"], ["A", "B"])

    def test_a_node_with_the_closure_builds_ahead(self):
        out = server.plan({
            "modules": ["A", "B", "C"],
            "edges": [{"module": "B", "imports": ["A"]}, {"module": "C", "imports": ["B"]}],
            "witnesses": [witness("A")],
            "nodes": ["n1", "n2"],
            "node_cache": {"n1": [], "n2": ["B"]},
        })
        # A is witnessed, so B is on the frontier; C waits for B.
        self.assertEqual(out["frontier"], ["B"])
        by_node = {(s["module"], s["node"]): s["action"] for s in out["speculations"]}
        self.assertEqual(by_node[("B", "n1")], "build-now")  # A is witnessed
        self.assertEqual(by_node[("C", "n1")], "plan")       # B is not witnessed
        self.assertEqual(by_node[("C", "n2")], "build-now")  # B is in n2's cache

    def test_a_node_without_the_closure_only_plans(self):
        out = server.speculate({
            "modules": ["A", "B"],
            "edges": [{"module": "B", "imports": ["A"]}],
            "witnesses": [],
            "node": "n1",
            "node_cache": {"n1": []},
        })
        # A has no imports, so it is buildable now; B can only be planned.
        self.assertEqual(out["build_now"], ["A"])
        self.assertEqual(out["plan"][0]["module"], "B")
        self.assertEqual(out["plan"][0]["missing"], ["A"])

    def test_module_names_reject_traversal(self):
        for bad in ["../A", "A/B", "A..B", "", "A B", "A;rm"]:
            with self.assertRaises(server.Refused):
                server.check_module(bad)

    def test_link_copies_verifies_and_indexes(self):
        with tempfile.TemporaryDirectory() as td:
            td = pathlib.Path(td)
            src = td / "A.olean"
            src.write_bytes(b"olean-bytes")
            w = witness("A", olean=server.sha256_file(src), path=str(src))
            with allowed(td):
                out = server.link({"witnesses": [w], "dest": str(td / "dest")})
                self.assertTrue(out["ok"])
                self.assertTrue((td / "dest" / "A.olean").is_file())
                self.assertTrue((td / "dest" / "links.json").is_file())
                again = server.link({"witnesses": [w], "dest": str(td / "dest")})
                self.assertEqual(len(again["already"]), 1)

    def test_link_refuses_a_tampered_artifact(self):
        with tempfile.TemporaryDirectory() as td:
            td = pathlib.Path(td)
            src = td / "A.olean"
            src.write_bytes(b"good")
            w = witness("A", olean=server.sha256_file(src), path=str(src))
            src.write_bytes(b"tampered")
            with allowed(td):
                with self.assertRaises(server.Refused) as ctx:
                    server.link({"witnesses": [w], "dest": str(td / "dest")})
            self.assertEqual(ctx.exception.code, "OLEAN_HASH_MISMATCH")

    def test_link_refuses_a_divergent_fingerprint_even_with_the_same_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            td = pathlib.Path(td)
            src = td / "A.olean"
            src.write_bytes(b"same-bytes")
            sha = server.sha256_file(src)
            one = witness("A", fp=H("one"), olean=sha, path=str(src), node="n1")
            two = witness("A", fp=H("two"), olean=sha, path=str(src), node="n2")
            with allowed(td):
                out = server.link({"witnesses": [one, two], "dest": str(td / "dest")})
            self.assertFalse(out["ok"])
            self.assertEqual(out["conflicts"][0]["reason"], "divergent fingerprint")
            index = json.loads((td / "dest" / "links.json").read_text())
            self.assertEqual(len(index["entries"]), 1)

    def test_link_reports_a_missing_internal_import(self):
        with tempfile.TemporaryDirectory() as td:
            td = pathlib.Path(td)
            src = td / "B.olean"
            src.write_bytes(b"b")
            w = witness("B", imports=[{"module": "A", "fingerprint": H("fp:A")}],
                        olean=server.sha256_file(src), path=str(src))
            with allowed(td):
                out = server.link({"witnesses": [w], "dest": str(td / "dest")})
            self.assertFalse(out["ok"])
            self.assertEqual(out["missing"][0]["missing"], "A")

    def test_toolchain_mismatch_is_refused_before_a_build(self):
        if not server.lean_identity().get("available"):
            self.skipTest("no Lean")
        with self.assertRaises(server.Refused) as ctx:
            server.compile_module({
                "module": "A",
                "source": "def a : Nat := 1",
                "toolchain": {"version": "0.0.0"},
            })
        self.assertEqual(ctx.exception.code, "TOOLCHAIN_MISMATCH")

    def test_fingerprint_includes_platform(self):
        a = server.fingerprint_of("A", H("src"), {"version": "4.36.0", "commit": "abc",
                                                  "platform": "arm64-apple-darwin"}, [])
        b = server.fingerprint_of("A", H("src"), {"version": "4.36.0", "commit": "abc",
                                                  "platform": "x86_64-unknown-linux"}, [])
        self.assertNotEqual(a, b)

    def test_a_pinned_platform_mismatch_is_refused(self):
        if not server.lean_identity().get("available"):
            self.skipTest("no Lean")
        with self.assertRaises(server.Refused) as ctx:
            server.compile_module({
                "module": "A",
                "source": "def a : Nat := 1",
                "toolchain": {"platform": "other-arch-other-os"},
            })
        self.assertEqual(ctx.exception.code, "PLATFORM_MISMATCH")

    def test_link_refuses_a_foreign_artifact_by_default(self):
        with tempfile.TemporaryDirectory() as td:
            td = pathlib.Path(td)
            src = td / "A.olean"
            src.write_bytes(b"foreign")
            w = witness("A", olean=server.sha256_file(src), path=str(src),
                        platform="other-arch-other-os")
            with allowed(td):
                refused = server.link({"witnesses": [w], "dest": str(td / "dest")})
                self.assertFalse(refused["ok"])
                self.assertEqual(refused["foreign"][0]["module"], "A")
                allowed_link = server.link({"witnesses": [w], "dest": str(td / "dest"),
                                            "allow_foreign": True})
            self.assertTrue(allowed_link["ok"])
            self.assertTrue(allowed_link["linked"][0]["foreign"])
            index = json.loads((td / "dest" / "links.json").read_text())
            self.assertTrue(index["entries"][0]["foreign"])

    def test_link_can_assemble_a_store_for_another_platform(self):
        with tempfile.TemporaryDirectory() as td:
            td = pathlib.Path(td)
            src = td / "A.olean"
            src.write_bytes(b"for-linux")
            w = witness("A", olean=server.sha256_file(src), path=str(src),
                        platform="x86_64-unknown-linux")
            with allowed(td):
                out = server.link({
                    "witnesses": [w],
                    "dest": str(td / "dest"),
                    "target_platform": "x86_64-unknown-linux",
                })
            self.assertTrue(out["ok"])
            self.assertFalse(out["linked"][0]["foreign"])
            self.assertEqual(out["target_platform"], "x86_64-unknown-linux")

    def test_plan_marks_a_farm_to_another_platform(self):
        native = server.native_platform()
        out = server.plan({
            "modules": ["A"],
            "edges": [{"module": "A", "imports": []}],
            "witnesses": [],
            "nodes": ["slow", "fast"],
            "node_platforms": {"slow": native, "fast": "other-arch-other-os"},
            "target_platform": native,
        })
        by_node = {s["node"]: s for s in out["speculations"]}
        self.assertFalse(by_node["slow"]["foreign"])
        self.assertTrue(by_node["fast"]["foreign"])
        self.assertTrue(by_node["fast"]["farm"])
        self.assertEqual(by_node["fast"]["platform"], "other-arch-other-os")


class LeanTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(cls.tmp.name)
        cls.old = dict(server.CFG)
        server.CFG.update({
            "node": "test-node",
            "work": root / "work",
            "store": root / "store",
            "allow_dest": [str(root)],
        })
        server.CFG["work"].mkdir(parents=True, exist_ok=True)
        server.CFG["store"].mkdir(parents=True, exist_ok=True)
        cls.root = root
        cls.lean = server.lean_identity().get("available")

    @classmethod
    def tearDownClass(cls):
        server.CFG.update(cls.old)
        cls.tmp.cleanup()

    def setUp(self):
        if not self.lean:
            self.skipTest("no Lean toolchain")

    def test_a_shim_compiles_an_interface_and_fanout_calls_it_hypothetical(self):
        out = server.shim({
            "module": "FanoutH",
            "source": "axiom fanout_h (a b : Nat) : a + b = b + a",
        })
        self.assertTrue(out["ok"], out)
        shim = out["shim"]
        self.assertEqual(shim["status"], "shim")
        self.assertEqual(len(shim["interface_sha256"]), 64)
        self.assertTrue(pathlib.Path(shim["shim_olean_path"]).is_file())
        plan = server.fanout({
            "modules": ["FanoutH", "FanoutG"],
            "edges": [{"module": "FanoutG", "imports": ["FanoutH"]}],
            "shims": ["FanoutH"],
        })
        self.assertEqual(plan["hypothetical"], ["FanoutG"])
        self.assertEqual(plan["discharge_order"], ["FanoutH"])
        dep = server.compile_module({
            "module": "FanoutG",
            "source": "import FanoutH\ndef fanout_g (a b : Nat) : a + b = b + a := fanout_h a b",
            "lean_path": [str(pathlib.Path(shim["shim_olean_path"]).parent)],
            "hypothetical": True,
        })
        self.assertTrue(dep["ok"], dep)
        self.assertTrue(dep["witness"]["hypothetical"])
        out = server.reassemble({
            "modules": ["FanoutH", "FanoutG"],
            "edges": [{"module": "FanoutG", "imports": ["FanoutH"]}],
            "witnesses": [shim["witness"], dep["witness"]],
        })
        self.assertFalse(out["complete"])
        self.assertEqual(out["collections"]["hypothetical"], ["FanoutG", "FanoutH"])

    def test_the_empty_module_is_the_smallest_request(self):
        out = server.compile_module({"module": "Empty", "source": ""})
        self.assertTrue(out["ok"], out)
        self.assertTrue(pathlib.Path(out["witness"]["olean_path"]).is_file())
        self.assertEqual(len(out["witness"]["olean_sha256"]), 64)

    def test_a_module_builds_and_links_to_its_import(self):
        a = server.compile_module({"module": "A", "source": "def a : Nat := 1"})
        self.assertTrue(a["ok"], a)
        b = server.compile_module({
            "module": "B",
            "source": "import A\ndef b : Nat := a + 1",
            "imports": [{
                "module": "A",
                "olean_sha256": a["witness"]["olean_sha256"],
                "path": a["witness"]["olean_path"],
            }],
        })
        self.assertTrue(b["ok"], b)
        out = server.reassemble({
            "modules": ["A", "B"],
            "witnesses": [a["witness"], b["witness"]],
        })
        self.assertTrue(out["complete"], out)
        ranks = {o["module"]: o["rank"] for o in out["ordinal"]}
        self.assertEqual(ranks, {"A": 0, "B": 1})
        linked = server.link({
            "witnesses": [a["witness"], b["witness"]],
            "dest": str(self.root / "linked"),
        })
        self.assertTrue(linked["ok"], linked)
        self.assertTrue((self.root / "linked" / "A.olean").is_file())
        self.assertTrue((self.root / "linked" / "B.olean").is_file())

    def test_an_import_hash_mismatch_is_refused(self):
        a = server.compile_module({"module": "A", "source": "def a : Nat := 1"})
        with self.assertRaises(server.Refused) as ctx:
            server.compile_module({
                "module": "B",
                "source": "import A\ndef b : Nat := a",
                "imports": [{
                    "module": "A",
                    "olean_sha256": "0" * 64,
                    "path": a["witness"]["olean_path"],
                }],
            })
        self.assertEqual(ctx.exception.code, "IMPORT_HASH_MISMATCH")

    def test_a_missing_import_is_refused(self):
        with self.assertRaises(server.Refused) as ctx:
            server.compile_module({
                "module": "B",
                "source": "import Absent\ndef b : Nat := 1",
                "imports": [{"module": "Absent"}],
            })
        self.assertEqual(ctx.exception.code, "IMPORT_MISSING")

    def test_a_compile_error_is_a_refusal_not_a_witness(self):
        out = server.compile_module({"module": "Bad", "source": "def bad : Nat := \"no\""})
        self.assertFalse(out["ok"])
        self.assertGreater(out["diagnostics"]["errors"], 0)


class TransportTest(unittest.TestCase):
    def test_mcp_initialize_list_and_status(self):
        surface = server.load_surface(HERE.parent / "surface.json")
        server.Handler.surface = surface
        srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = srv.server_address
            con = http.client.HTTPConnection(host, port, timeout=10)
            con.request("POST", "/mcp", json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {},
            }), {"Content-Type": "application/json"})
            init = json.loads(con.getresponse().read())
            self.assertEqual(init["result"]["serverInfo"]["name"], "x-lean")
            con.request("POST", "/mcp", json.dumps({
                "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {},
            }), {"Content-Type": "application/json"})
            tools = json.loads(con.getresponse().read())
            self.assertEqual(len(tools["result"]["tools"]), 21)
            con.request("POST", "/mcp", json.dumps({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "lean.status", "arguments": {}},
            }), {"Content-Type": "application/json"})
            status = json.loads(con.getresponse().read())
            payload = json.loads(status["result"]["content"][0]["text"])
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["node"], server.CFG["node"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
