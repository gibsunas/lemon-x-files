# x-lean — one Lean compile agent per cluster node

Lean is a CLI: it runs where it is installed. What it does not have is a
multi-machine scheduler. `lake build` walks one dependency graph on one host and
starts a module when its imports are ready; another host is not in the loop.

x-lean adds the missing half as a **node-local MCP surface**. Each node accepts
the smallest request Lean understands — **one module** — builds it against a
hash-verified import closure, and returns a **witness**. The cluster unions the
witnesses into one **ordinal** (a linear extension of the import partial order),
surfaces the gaps and conflicts, and links the oleans into the next node's
`LEAN_PATH`.

```
client ── lean.plan ──>  node A, node B, node C
           │
           ├── lean.compile(module, imports[]) ──> witness {fingerprint, olean_sha256}
           │
           ├── lean.reassemble(partials) ──> ordinal, gaps, conflicts
           │
           └── lean.link(witnesses, dest) ──> verified store + links.json
```

The node owns one boundary. It does not own the whole sequence, and it must not
claim a witness for work it only planned.

## The smallest request

Lean's unit is a module, not a file path and not a tactic. The tool compiles:

```sh
lean -o <store>/<Module>.olean -R <sandbox> <sandbox>/<Module>.lean
```

Measured on this machine (Lean 4.36.0, commit `611c117b`, 2026-12-10):

| request | result |
| --- | --- |
| an empty module | compiles; `Empty.olean` is 1,032 bytes |
| the same source twice | byte-identical oleans (`1bcc9b0…`) |
| a downstream module after an upstream **body** change | byte-identical downstream olean (`5797a25…`); the interface did not move |
| the olean header | `olean 02 01 4.36.0 … 611c117b…` |
| the same source on another OS/CPU | **not measured here** (one host); the fingerprint treats it as a different claim by construction |

The third row is the reason the tool keeps **two** hashes. `olean_sha256` is the
artifact witness: it proves the bytes. `fingerprint` is the staleness key: a
Merkle hash over `(module, source_sha256, toolchain, sorted import
fingerprints)`. A downstream olean can be byte-identical after an upstream body
change, so the artifact hash alone cannot decide whether to rebuild. The
fingerprint can.

### Why `lean -o`, not `lean-beam`

`lean-beam` 0.2.0 (and `lean-beam-mcp`) is an editor broker: workspace-bound
`run_at`, `goals`, `sync`, and a `lean_save` zero-build checkpoint. It is the
right tool for an interactive edit loop. It deliberately has no cross-workspace
build or link surface, and every call names one workspace root. This package
uses `lean -o` because a cluster build needs one portable artifact per module and
a hash it can verify without a live LSP session. A future `--engine beam` can
add the faster diagnostics path without changing the witness; the two are
rotations, not rivals.

### No Lake scheduler

Lake is a package manager and a local build driver. It cannot hand a module to
another host, and its traces embed absolute paths, so moving a workspace means
rebuilding it from scratch. x-lean does not try to cluster Lake. It compiles one
module with `lean -o` against an explicit `lean_path` — a prebuilt closure the
node was given. That is why a node can consume the Mac Studio's prebuilt Mathlib
closure without recreating `/Users/dev`, and why the node's local free space and
sudo rights are not the scheduler's problem.

The same boundary explains the measured result below: the Mac Studio was already
3,659 modules into Mathlib while the NanoPi was still at the start. The Mac
Studio is the right place to build; a smaller node is a mirror or a consumer,
not a second Lake.

## The witness

```json
{
  "module": "FortyTwoI.Basic",
  "source_sha256": "…",
  "toolchain": {"version": "4.36.0", "commit": "611c117b…",
                "platform": "arm64-apple-darwin24.6.0"},
  "platform": "arm64-apple-darwin24.6.0",
  "imports": [{"module": "Mathlib", "fingerprint": "…", "olean_sha256": "…"}],
  "fingerprint": "…",
  "olean_sha256": "…",
  "olean_path": "/…/work/…/FortyTwoI/Basic.olean",
  "node": "edge-1",
  "speculative": false,
  "hypothetical": false
}
```

A witness is the artifact plus its claim. `lean.compile` verifies every declared
import hash before it invokes Lean; a mismatch is a refusal, not a warning. It
writes its sandbox under the node's `--work` root and materialises the declared
import closure into `--store`; it never writes the caller's checkout. A witness
with `hypothetical: true` was compiled against a shim; it is planning evidence,
not an acceptance, until the shim is discharged.

### Platform is part of the claim

The olean header carries the Lean version and commit; the toolchain also names
its platform. A node on `x86_64-unknown-linux` and a node on
`arm64-apple-darwin` are not interchangeable witnesses, even for the same
source: the fingerprint includes the platform, and a foreign artifact is a
**graft**, not a native output.

That is an opportunity, not a wall. A slow node may farm a module to a faster
node on another architecture. `lean.plan` takes `node_platforms` and
`target_platform`; a node whose platform differs is marked `farm: true` and
`foreign: true` in its speculation. `lean.link` compares each witness against
the destination's `target_platform` (default the node's native platform), so a
coordinator can assemble a store for another architecture. It refuses a foreign
artifact by default (`PLATFORM_MISMATCH`); `allow_foreign: true` links it as a
declared graft and records `platform` and `foreign` in `links.json`. The
consumer either accepts the graft or rebuilds natively. The node that generated
the sha is part of the sha's meaning.

Measured 2026-12-11: the same source built on an `arm64-apple-darwin24.6.0` Mac
Studio and an `aarch64-unknown-linux-gnu` NanoPi produced the **same olean
sha256** (`423260688d…`) but **different fingerprints** (`cbc2b028…` vs
`b4277bff…`). The artifact can be identical across platforms; the claim is
platform-scoped. A proof that requires identical witnesses can use the identical
artifact; the scheduler records both claims rather than forcing one to be the
other.

If the same module was built both natively and on a farmed arch, `reassemble`
does not call the pair a conflict: it chooses the witness matching
`target_platform` and records the other as an `alternative` claim.

### Mirrors, not a forced identity

Every node's witness is a **mirror** of the module it built. `reassemble` records
the mirror group — nodes, platforms, fingerprints, olean hashes — and whether
the group is `identical`. It does **not** require identity as a scheduler: a
faster and a slower node may both build the same module, on the same or another
architecture, and the record says who produced which claim.

A **proof** that requires both witnesses to be identical is the caller that
opts in:

```json
{"modules": ["A"], "witnesses": [...], "require_identical": true}
```

With `require_identical`, a non-identical mirror group is refused
(`MODULE_DIVERGENT`); without it, the group is recorded and the ordinal is still
assembled. A `conflict` — one module and fingerprint with two different olean
hashes — is recorded the same way and refused only by the proof boundary. The
scheduler records; the proof chooses.

### The mirror test on standard Mathlib

The repeatable test compiles one module against the prebuilt Mathlib closure
(`lean-42i/.lake/packages/mathlib/.lake/build/lib/lean`) on two node names and
records the result in SQLite:

```sh
LEAN_PATH="$(cd ~/projects/lean-42i && PATH="$HOME/.elan/bin:$PATH" lake env printenv LEAN_PATH)" \
X_LEAN_MATHLIB=1 python3 tests/test_mathlib_mirror.py
```

Measured 2026-12-10 on the Mac Studio (Lean 4.36.0, commit `611c117b`):

| node | build | olean sha256 |
| --- | ---: | --- |
| `mac-studio-a` | 21.9 s | `d154d17b99ddc51e…` |
| `mac-studio-b` | 9.8 s | `d154d17b99ddc51e…` |
| `mac-studio-c` (variant source) | 9.0 s | `aaf6844ac645ffb6…` |

The two mirrors had the same fingerprint and the same olean hash; the ledger
recorded **2 witnesses, 1 identical mirror**, and `require_identical` was
proof-ready. The variant was recorded as a divergent mirror; the scheduler still
assembled an ordinal, and the proof boundary refused it.

### The SQLite ledger

`mirror_store.py` records what the scheduler saw, so a later proof does not have
to replay a build:

```sh
python3 mirror_store.py --db mirrors.db init
python3 mirror_store.py --db mirrors.db record \
    --witnesses witnesses.json --reassemble mirror.json
python3 mirror_store.py --db mirrors.db show --module MirrorTest
python3 mirror_store.py --db mirrors.db count
```

`witness` is keyed by `(module, fingerprint, olean_sha256, node)`, so
re-recording is idempotent. `mirror` stores the group content and the
`identical` flag; a divergent group is recorded, not rejected. `count` reports
`witnesses`, `mirrors` and `identical_mirrors`.

### Two cores, one compile at a time

A small node is a **mirror or consumer**, not a second Lake. The node agent caps
concurrent Lean processes at `max_parallel` (default the node's CPU count) and
reports the current `in_flight` count in `lean.status`. On a two-core NanoPi,
start it with `--max-parallel 2`; a client that sends ten compile requests gets
two at a time, not ten.

The two-core test is deliberately the cheap shape: core Lean, no Mathlib closure,
two node identities compiled **sequentially**, then reassembled with
`require_identical`.

```sh
python3 tests/test_two_core_mirror.py
```

Measured on the Mac Studio with the two-core cap (2026-12-10):

```json
{"node": "two-core-b", "max_parallel": 2, "fingerprint": "266fab5b1e4ead62",
 "olean_sha256": "531bc80216c570b2", "identical": true, "proof_ready": true}
```

The same file has a pure half that needs no Lean at all, so the ledger and the
mirror rule can be exercised on a node that has neither the toolchain nor the
space. The Mathlib mirror test stays on the Mac Studio; the NanoPi runs this one.

Measured on the **NanoPi-R5S** (aarch64, 4 cores, `--max-parallel 2`, reached via
jack) on 2026-12-11:

```json
{"platform": "aarch64-unknown-linux-gnu", "max_parallel": 2,
 "fingerprint": "b4277bff3cd08e0bbe059a2ac6eef829ef0d075f07e6dd84ac3aaf8cbcf10119",
 "olean_sha256": "423260688dde06d463632689f207d51ab11edde537cd13d6e27cafe54d3a9bdf",
 "identical": true, "proof_ready": true}
```

The Mac Studio built the same source with the same Lean version and commit:
`olean_sha256` `423260688d…`, but `fingerprint` `cbc2b028…`. Same artifact,
different platform claim. The full pair is in
[`evidence/nanopi-mirror.json`](evidence/nanopi-mirror.json).

### Streaming the Mac cache to the NanoPi

The stronger test is not a second local identity; it is the Mac Studio's
**prebuilt cache** used by the NanoPi as a witness. `scripts/stream_pair.py`
streams a cache artifact (here `Statements.olean` from the `tree` project) as
newline-delimited JSON events over the existing SSH path via jack; the NanoPi
verifies the hash, compiles a probe that imports it against its own Mathlib, and
streams the witness events back. There is no new LAN bind and no inbound auth
surface.

```sh
python3 scripts/stream_pair.py send \
    --file ~/rh-external-pinned-build/repo/.lake/build/lib/lean/Statements.olean \
  | ssh -J james@jack james@nanopi \
      'cd /tmp/x-lean && python3 scripts/stream_pair.py recv \
         --project ~/lean42i-build/repo \
         --lean ~/.elan/toolchains/leanprover--lean4---v4.33.1/bin/lean \
         --node nanopi --timeout 600' \
  | tee /tmp/nanopi-stream.jsonl

python3 scripts/stream_pair.py record --events /tmp/nanopi-stream.jsonl \
    --project ~/rh-external-pinned-build/repo \
    --lean ~/.elan/toolchains/leanprover--lean4---v4.33.1/bin/lean \
    --db mirrors.db
```

Measured 2026-12-11, Lean 4.33.1, Mathlib `0df444a…` on both sides:

| side | platform | fingerprint | olean sha256 |
| --- | --- | --- | --- |
| Mac Studio (local) | `arm64-apple-darwin24.6.0` | `906efcaf…` | `57835adc…` |
| NanoPi (remote) | `aarch64-unknown-linux-gnu` | `db23c70f…` | `57835adc…` |

The cache artifact `Statements.olean` is 20,800 bytes, `sha256 f8e0aed3…`; the
probe source is `98bd487b…`. The mirror is `artifact_identical: true` and
`identical: false`: the artifact is the same, the platform-scoped claim is not.
`artifact_ready` is true; `proof_ready` is false. A proof that needs the same
bytes can use them; a proof that needs the same claim cannot. The ledger has
2 witnesses, 1 mirror, 0 claim-identical mirrors.

`Statements.lean` is the tree project's RH target module; `NanoProbe` imports it
and checks the proposition. This test proves cache portability and witness
transport, not the target theorem.

### Batches are le.stalk collections

`lean.batch` is the backing for a streamed batch. It returns the le.stalk shape,
not a tar listing:

- **collection** — id, name, owner, purpose, snapshot, rule, `may_be_empty: false`.
  A batch with no entries is refused.
- **entries** — module, olean hash, size, platform, imports.
- **edges** — `composes` for an import, `graft` for a foreign-platform entry with
  the artifact hash as its claim.
- **bill of materials** — shape (imports), runtime (platform), artifacts (hash and
  size) per entry; an unfilled layer is `unverified`, not omitted.
- **conflict** — two different olean hashes for one module in one batch is a
  conflict, not a winner.

The batch is the unit the stream carries. `stream_pair.py send --entry
MODULE=PATH` builds the collection, emits `batch.begin`, `entry.begin/chunk/end`,
and `batch.end`; the receiver verifies every entry and only then compiles. The
collection id is content-addressed over the entries and the snapshot, so the same
snapshot is the same batch.

**Duplication is a predicate, not a side effect.** A le.stalk collection is a set
evaluated against a snapshot; it does not silently dedupe. `lean.batch` reports
`duplicates` when the same module and olean hash appear more than once: the
entry is kept once and the duplicate count is recorded. The same module with a
different hash is a `conflict`, not a duplicate. In `lean.reassemble`, the
`mirror` group is the same rule: `count > 1` is a duplicate witness,
`identical` says the claims agree, `artifact_identical` says only the bytes do.
A silent dedupe would hide exactly the duplicate the record exists to show.

Measured 2026-12-11: collection `lean-batch:65c8aa4b0543de93`, two entries —
`Statements.olean` (20,800 B, `f8e0aed3…`) and `BuildAid.D4.olean` (2,336 B,
`afdc9366…`) — streamed to the NanoPi, both hashes verified, then `NanoProbe`
compiled to the same olean `57835adc…` as the Mac Studio. `artifact_ready` true,
`proof_ready` false. The batch record is in
[`evidence/nanopi-mirror.json`](evidence/nanopi-mirror.json).

### Sections: verify like with like

A known run is a graph: some sections of Lean lean on other sections. Since the
run is known, the verifications can be organized by that graph instead of by
whatever batch happens to arrive.

`lean.sections` groups the modules two ways:

- **by closure** — a Merkle hash over each module's transitive import closure
  (and the import fingerprints already witnessed). Modules with the same closure
  lean on the same proofs; they are verified in the same context. This is the
  strong "like with like" group.
- **by rank** — the topological layer. This is the weaker layer view; a rank
  group may contain modules with different closures.

Each group reports `modules`, `witnessed`, `missing`, `platforms`, `imports`
and `min_rank`. The known run supplies the `edges`; the witnesses supply which
positions are already verified. The output is the verification schedule, not a
new claim.

For a small graph:

```
A
├── B imports A
├── C imports A
│   └── D imports B, C
└── E imports B
```

`by: "closure"` puts B and C in one section (both lean on A), D in its own
(A+B+C), and E in its own (A+B). `by: "rank"` puts D and E together at rank 2.
A section is verified as one context; a witness for B is not a witness for C,
but both are checked against the same closure. That is the like-by-like
organization the known run makes possible.

### Retrying failed work

A disk-exhaustion or core-exhaustion failure is a **resource** failure, not a
missing proof. The retry loop reuses everything that survived:

1. **Adopt the survivors.** `lean.adopt` turns each existing `.olean` and source
   into a witness; no recompile, no second copy of the closure.
2. **Find the gaps.** `lean.sections` groups the known run by closure and reports
   `witnessed` and `missing`. A failed module is a gap in its section; its
   imports are still witnesses.
3. **Repeat only the gaps.** `lean.plan` assigns the missing modules; `max_parallel`
   caps the node; `lean.compile` runs **one module** at a time. It invokes
   `lean -o`, which writes the olean — not `lake`'s `.c`, `.ir` and `.ilean`
   outputs, which are the large disk consumers.
4. **Move the work to the faster/roomier node.** The module only needs a
   `lean_path` to the existing closure. The Mac Studio's 4.33.1 Mathlib cache was
   already streamed to jack; the failing node does not repeat it.
5. **Link only verified outputs.** `lean.link` checks the hash and writes the
   olean into the next node's store; `lean.reassemble` refuses a conflict.

The live Mac Studio build is the failure mode: `lake build +Main:olean` with ten
Lean processes and about 20 GiB free. A retry should run one slot on jack, not
ten on the Mac.

Measured 2026-12-11: a module missing from that live build,
`…BesselVectors.ClmInt`, was retried on jack against the streamed Mathlib cache.
It returned in **7.7 s** — but with a **type mismatch** at line 49
(`norm_smul_le` vs the continuous-linear-map norm), not a resource failure. The
retry loop did its job: it found the actual defect quickly. A resource-failed
module is the case this loop fixes; a source failure still needs a code fix.
See [`evidence/retry-clmint.json`](evidence/retry-clmint.json).

### Offloading ready modules to jack

The Mac Studio rebooted during `lake build +Main:olean`; the build stopped, so
jack was used to generate ready modules from the known run.

The `Main` closure is **174,764 modules**: 12,361 present, **162,403 missing**,
and **8,208 missing-but-ready** (every tree import already has an olean). The
last `Supplements`/`Main` wrappers are blocked on the missing frontier; jack can
only generate the ready leaves.

Measured 2026-12-11:

| batch | result | time |
| --- | --- | --- |
| 40 leaf modules | 35 compiled; 5 blocked on missing Unicode `Divisors₂` deps | 112.9 s |
| 100 ready modules | **100/100** | 381.8 s |

The 100/100 batch ran four ways in parallel against the Mac 4.33.1 Mathlib cache
and a 9.7 G streamed tree library on jack. **135 oleans** were copied back into
the Mac build tree. `lean -o`/`-i` writes only olean/ilean, not Lake's `.c`/`.ir`
outputs.

The caveat is Lake bookkeeping: copying oleans **does not create Lake traces**,
so a restarted `lake build` may rebuild them unless traces are produced. A
`lean_path`-driven build can use them directly. Evidence:
[`evidence/jack-offload.json`](evidence/jack-offload.json).

### Jumping ahead without linking everything

Yes — for a module whose import closure is already built. Lean needs that
closure, not the whole tree. A leaf whose closure is Mathlib only needs no tree
library at all.

Measured 2026-12-11:

```
module:    CompanionTheory…InterlacingGrids.FreeFamily
source:    1,706 bytes
tree deps: 0
closure:   Mathlib + core
time:      4 s on jack
olean:     93,480 bytes, sha256 c69600cc…
linked:    only that olean/ilean
```

The full 9.7 G tree library was **not** copied and the full store was **not**
linked. jack compiled the module against the Mac Mathlib cache, and only the
target artifact came back. There are **3,361** missing modules with source ≤3 KB
and all deps built; many have zero tree deps and can run this way.

The limit is the frontier: a module with missing imports cannot be jumped to.
For a module with tree dependencies, the minimum is its transitive closure —
stream that closure or use the cached tree library, but never the whole build.
Evidence: [`evidence/targeted-graft.json`](evidence/targeted-graft.json).

### A theorem claim is an address

A module witness says “this module compiled”. A **claim** says “this named
theorem, with this statement, under these axioms, built on these prior
addresses”. `lean.claim` turns a witness into that address:

```json
{"address": "lean-claim:…",
 "module": "Statements",
 "theorem": "RiemannZetaZerosOnLine",
 "statement_sha256": "…",
 "proof_fingerprint": "…",
 "olean_sha256": "…",
 "platform": "…",
 "axioms": ["propext", "Classical.choice", "Quot.sound"],
 "built_on": [],
 "full": true}
```

`full` is true only when the statement is present, `sorries` is 0, and every
axiom is one of `propext`, `Classical.choice`, `Quot.sound`. A claim with a
`sorry`, a missing statement, or a native/compiler axiom is recorded but not
full.

The address is content-addressed over the claim **and its `built_on`
addresses**. Other stalks build on it with a `composes` edge to that address; if
the claim they leaned on moves, the child’s address moves too. That is the
difference between a path and an address: a path can be re-pointed, an address
cannot be silently changed.

### A real tree claim chain

`lean.adopt` turns an already-built artifact into a witness, so a known run does
not need a second compile. Measured on the `tree` project (Lean 4.33.1, Mathlib
`0df444a…`):

| claim | module | address | olean sha256 | full |
| --- | --- | --- | --- | --- |
| `spanFinrank_span_finset_le` | `ReciprocityTheory…RingKrull…` | `lean-claim:e85e5851…` | `5f114c1c…` | true |
| `probe_span_le` | `TreeClaimProbe` | `lean-claim:11ae8864…` | `61cad05c…` | true |

The child carries `built_on: ["lean-claim:e85e5851…"]`; changing the parent’s
proof fingerprint moved the child’s address (`child_moves: true`). Both claims
are full: the statement is present, `sorries` is 0, and the axioms are exactly
`propext`, `Classical.choice`, `Quot.sound`.

On **jack** (x86_64, 8 cores, Lean 4.33.1, the Mac Studio’s streamed Mathlib
cache), the same parent and child oleans (`5f114c1c…`, `61cad05c…`) produced
addresses `lean-claim:42f63435…` and `lean-claim:ec7c74c3…`; the child’s
`built_on` is the jack parent, `full` is true, and the child compiled in **3.5 s**
against the cache. Same artifacts, different platform-scoped addresses, faster
node. See [`evidence/jack-claims.json`](evidence/jack-claims.json).

The two-claim batch (`lean-claim-batch:tree-e85e5851…`) was streamed to the
NanoPi as 5,258 bytes, `sha256 218e56bc…`, and verified there; the child’s
`built_on` and the address-moves record arrived intact. See
[`evidence/tree-claims.json`](evidence/tree-claims.json).

### Verifying an existing Mathlib theorem

The same path works on an existing Mathlib module:
[`Mathlib/Order/Category/BoolAlg`](https://leanprover-community.github.io/mathlib4_docs/Mathlib/Order/Category/BoolAlg.html).
The local artifact is Mathlib `fc4f59e…` on Lean 4.36.0; the docs page currently
shows `c023b12…`, so the claim is for the local built artifact, not the docs
commit.

| claim | address | axioms | full |
| --- | --- | --- | --- |
| `BoolAlg.coe_of` | `lean-claim:112f6dd1…` | none | true |
| `BoolAlg.coe_comp` | `lean-claim:81ad9c25…` | `propext`, `Classical.choice`, `Quot.sound` | true |
| `boolalg_coe_of_probe` (child) | `lean-claim:0cf7c6c3…` | none | true |

`lean.adopt` turned the existing `BoolAlg.olean` and source into a witness
without recompiling the module. The child probe:

```lean
import Mathlib.Order.Category.BoolAlg
open BoolAlg
universe u
theorem boolalg_coe_of_probe (X : Type u) [BooleanAlgebra X] :
    (BoolAlg.of X : Type u) = X := BoolAlg.coe_of X
```

compiled and `#print axioms` reported **does not depend on any axioms**; its
claim carries `built_on: ["lean-claim:112f6dd1…"]`, and changing the parent’s
proof fingerprint moved the child address.

The three-claim batch was streamed to the NanoPi as 5,966 bytes,
`sha256 f7e569fa…`, and verified there. See
[`evidence/mathlib-boolalg-claims.json`](evidence/mathlib-boolalg-claims.json).

### A second existing theorem: Int.leastOfBdd

[`Mathlib/Order/Int/LeastGreatest`](https://leanprover-community.github.io/mathlib4_docs/Mathlib/Order/Int/LeastGreatest.html)
was verified the same way. The module gives a computable `Int.leastOfBdd` and the
classical existence form:

| claim | address | axioms | full |
| --- | --- | --- | --- |
| `Int.exists_least_of_bdd` | `lean-claim:fa6e2bd4…` | `propext`, `Classical.choice`, `Quot.sound` | true |
| `Int.coe_leastOfBdd_eq` | `lean-claim:a2e7636a…` | `propext`, `Classical.choice`, `Quot.sound` | true |

`lean.adopt` used the existing `LeastGreatest.olean` and source; no recompile.
The signed isotope `lean-isotope:cf48f0a1a08361db` resolves and verifies at the
same version triple, with `built_on: []` because this claim has no earlier
isotope parent. See
[`evidence/leastgreatest-isotope.json`](evidence/leastgreatest-isotope.json).

### The paradoxical address

Before the proof exists, the theorem already has a **target** address:

```
lean-target:901bc79c16ad716e
  module: Mathlib.Order.Int.LeastGreatest
  theorem: Int.exists_least_of_bdd
  built_on: []
```

It is computed from the module, theorem, statement and parent addresses — not
from the proof fingerprint, olean hash or toolchain. It names the claim that
must come into existence, but it cannot know the sha or build tuple. That is the
paradox: an address that implicates a claim it cannot yet describe.

The finished claim is `lean-claim:fa6e2bd4…`; it carries
`resolves: lean-target:901bc79c…` and `ordinal: null -> witnessNull`.

This is exactly `FortyTwoI.Ordinal`: `null` is the irreducible floor, the claim
is `witnessNull`, and the only precedence edge is `null → witnessNull`. The
reversed pair `(witnessNull, null)` is invalid. A claim with `resolves` is
refused (`TARGET_MISMATCH`) if the target does not match its statement and
`built_on`, so a target cannot be resolved by a different theorem.

### Collecting paradoxes from a peer

`lean.targets` packages unresolved targets as a le.stalk collection a peer can
collect and build:

```json
{"collection": "lean-targets:8d9275c6964d48f9", "count": 1,
 "target": "lean-target:69e6f0f20f958fef",
 "module": "PeerTheorem", "theorem": "peer_add_comm",
 "statement": "(a b : Nat) : a + b = b + a"}
```

The collection carries `composes` edges to each target's `built_on` parents and
a BOM whose runtime and artifacts are `unverified` — the honest state before a
witness exists. The Mac Studio streamed it to jack as 1,799 bytes,
`sha256 5dea30c2…`.

jack collected the target, built the core-Lean theorem, and returned:

```
lean-claim:55eed1c80079850e
resolves: lean-target:69e6f0f20f958fef
ordinal:  null -> witnessNull
full:     true
```

in **0.17 s**, with `'peer_add_comm' does not depend on any axioms`. The Mac
resolved the target (`open_targets: 1 → 0`) and signed the claim as
`lean-isotope:01004732d7e56ab2`, verified at jack's x86_64 version triple.

That is the peer flow: a node publishes paradoxes, another collects them, builds
the witnesses, and returns claims that resolve the targets. The target ledger
(`mirror_store target-record` / `target-resolve` / `target-list`) keeps the
`paradoxical → resolved` state.

### Scheduling a peer target graph

With several targets, `lean.schedule` reads `built_on`, releases what is ready,
and blocks the rest by name. Measured 2026-12-11 with three core-Lean targets:

| target | theorem | built_on | built by | claim |
| --- | --- | --- | --- | --- |
| `69e6f0f2…` | `peer_add_comm` | — | jack | `55eed1c8…` |
| `a4b4c545…` | `peer_add_assoc` | — | NanoPi | `5922aa89…` |
| `8b5f08f4…` | `peer_add_comm_assoc` | the two claims | jack | `ca0859f1…` |

Schedule progression:

```json
{"initial": {"ready": ["69e6f0f2…", "a4b4c545…"], "blocked": []},
 "mid":     {"ready": ["8b5f08f4…"], "blocked": []},
 "final":   {"ready": [], "blocked": []}}
```

The child became ready exactly when both parent claims were resolved. The child
claim carries `built_on` both parent claims and `resolves` its target; its
isotope `lean-isotope:a24b6574fdd70289` carries both parent isotope ids. The
ledger ends with 3 targets, 0 open. Evidence:
[`evidence/multi-peer-targets.json`](evidence/multi-peer-targets.json).

### Merging peer collections

`lean.merge` takes several peer collections and dedupes **by target address**.
Measured 2026-12-11, three peers each sent two of the same targets:

```
lean-targets-merged:8f1b35b37fb62332
count: 3
duplicates: A×2, B×2, C×2
sources: mac-targets, nanopi-targets, jack-targets
```

The merged schedule by closure:

- open: ready `A`, `B`; `C` blocked on both parent claims
- mid: `C` ready; its closure section is `[A, B]`
- final: nothing ready or blocked

So “like with like” here is not the module closure from `lean.sections`; it is
the **target closure** over `built_on`, with a claim mapped back to the target
that resolved it. Evidence:
[`evidence/merged-peer-targets.json`](evidence/merged-peer-targets.json).

### Index ahead, shard the tree, shim the boundary

A full Lean build needs an `.olean` for every import, but planning does not.
`lean.index` reads modules as **le.stalk pointers**: `module`, source hash and
imports at one snapshot, with no artifact bytes. A pointer is `virtual` until an
artifact is supplied; it is `shim` when it names an interface that dependents may
use hypothetically, and `witnessed` when it carries a real olean hash. This is
the cheap pass that can run while the tree is still being fetched.

`lean.shard` splits those pointers across nodes. An import that crosses a shard
boundary becomes a **virtual boundary pointer**; its dependent module is
`blocked` until the boundary olean is filled. A boundary that names a shim makes
its dependents `hypothetical` rather than blocked, and a witnessed boundary is a
copy the node can fill. An import the index does not contain is also a boundary,
unless the caller declares it external (Mathlib, core). The rest of the shard is
`ready`. This is what "wider stalks" means in practice: each node owns a subtree,
and the cut edges are named instead of assumed present.

`lean.shim` goes one step further: it compiles an interface source made of
`axiom`/`opaque` declarations into a real olean. A dependent can compile against
that olean before the parent proof exists. The shim is not a proof; the
dependent is `hypothetical` until the real module discharges the shim.

`lean.fanout` is the scheduler plan over that distinction:

```json
{"real_ready": ["root"],
 "hypothetical": ["dependent", "grandchild"],
 "blocked": [],
 "discharge_order": ["root"],
 "shims": ["root"]}
```

A module is `real_ready` when every internal import is real, `hypothetical` when
a shim is in its closure, and `blocked` when an import is neither. Imports
declared in `external` (Mathlib, core) are assumed available; any other unindexed
import blocks the module. Discharge a shim by proving the real module and calling
`fanout` again with it in `real`; the dependents can then be rechecked or rebuilt.

The honest limit: a shim lets Lean typecheck a dependent against an interface,
not against the truth of the parent. The interface must be supplied (axioms,
opaque definitions or declarations); it is not derived from a missing proof. A
hypothetical witness is planning evidence until the shim is discharged, and a
theorem claim must never be made from a shim alone.

Measured 2026-12-11 on a four-module chain: index `A → B → C → D` produced four
virtual pointers and three `composes` edges; sharding A, B to node 0 and C, D to
node 1 left A, B ready and C, D blocked on the B boundary. A shim for `FanoutH`
compiled, `FanoutG` built against it and was marked hypothetical, and the fan-out
plan put `FanoutG` and `FanoutK` in the hypothetical set with discharge order
`[FanoutH]`; the whole demo took 1.3 s. Evidence:
[`evidence/virtual-index-shim.json`](evidence/virtual-index-shim.json).

### Spill the build, rehydrate the frontier

The local `--work` and `--store` roots are a cache, not the archive. A node with
a small restricted drive compiles one module, spills its olean into a
content-addressed store, verifies the hash, and removes the local copy. When a
dependent needs that import, `lean.cache get` materialises it again; after the
dependent is built, it is spilled and evicted in turn. The steady-state local
footprint is the active closure plus one module, not the whole tree.

The store is file-per-olean at `artifacts/<sha[:2]>/<sha>.olean`; SQLite holds
only the map (`module`, `fingerprint`, `platform`, `olean_sha256`, `locator`,
`state`, `pinned`, `local_path`). File bytes rather than SQLite BLOBs keep the
multi-gigabyte tree out of the database page cache; the ledger stays small and
queryable. A SQLite BLOB backend can be added behind the same locator without
changing the scheduler.

`lean.cache` actions:

- `put` — verify `witness.olean_sha256`, copy to the CAS, optionally `evict` the
  local source only if it is under `--work`/`--store`/`--allow-dest`
- `get` — rehydrate one module or a `modules` closure to `--store`
- `evict` — remove the local copy, refusing a pinned artifact unless `force`
- `pin` / `unpin` — protect the active closure from eviction
- `list` / `status` — inspect local vs cold artifacts and cold bytes

Measured 2026-12-11 with two core-Lean modules:

```
SpillA compiled      olean 4fef25b1…
put SpillA           state cold, local olean removed
get SpillA           olean 4fef25b1…, rehydrated to store
SpillB compiled      against the rehydrated A
put SpillB           state cold, local olean removed
get [SpillA, SpillB] both rehydrated from ledger + CAS
```

After the spill, neither compiled olean remained in the work sandbox; the CAS
held 10,232 bytes and the temporary store held the same two artifacts. Evidence:
[`evidence/artifact-lifecycle.json`](evidence/artifact-lifecycle.json).

**Restarting a proof run.** With x-lean, the durable state is the witness/claim
ledger plus the CAS, not Lake's `.trace` cache. A restart calls `lean.cache get`
for the frontier closure and continues one module at a time; there are no Lake
traces to reconstruct. If a run is driven by `lake build` instead, keep the small
`.trace` files on the restricted drive and evict only the large `.olean`/`.ilean`
bytes — copying oleans alone will make Lake rebuild them. Do not mix the two
models in one run.

### Running backwards with hypotheticals

`lean.backwards` starts from a goal, inserts the lemmas it assumes as
hypothetical targets, and returns both orders:

```
goal:  riemann_invariance_42i       lean-target:8f4c71ee337800d3
hyp:   H_pos_sign                  lean-target:d85d27bcb097d775
hyp:   H_zero_symmetry             lean-target:0d3e30795f06a70d

reverse_order: [goal, H_zero_symmetry, H_pos_sign]
forward_order: [H_pos_sign, H_zero_symmetry, goal]
```

`lean.schedule` then says:

```json
{"ready": ["H_pos_sign", "H_zero_symmetry"],
 "blocked": [{"target": "goal", "missing": ["H_pos_sign", "H_zero_symmetry"]}]}
```

The reverse order is the claim read backwards: the goal names what it assumes.
The forward order is what must be built first. This is exactly the `H_pos` split
in `lean-42i`: `h_pos_of_parts` assumes `H_pos_sign` and `H_zero_symmetry`.
`h_pos_sign` is still `sorry`; the planner names the obligation, not a proof.

Every node here is a `null` target. Running backwards is the cheap part; the
forward order is the witness build. Evidence:
[`evidence/backwards-hypotheticals.json`](evidence/backwards-hypotheticals.json).

### Backwards, then forward for real

A buildable example, 2026-12-11:

```
hypothetical H:  peer_mul_comm        lean-target:2b9dde22896e6b68
goal G:          peer_mul_comm_assoc  lean-target:cb659ecffb3581a9
reverse: [G, H]
forward: [H, G]
```

The plan was merged with a peer collection carrying the same `H` target:
`lean-targets-merged:1293fdeef2aa0194`, count 2, duplicate `H×2`. The schedule
released `H` and blocked `G` on it.

NanoPi built `H` in 2.7 s: claim `lean-claim:fd47ea4f…`, full, no axioms,
resolving the target. Then the goal was **retargeted**:

```
original G:    lean-target:cb659ecffb3581a9   built_on H target
retargeted G:  lean-target:339cf613f68af0c4   built_on H claim
```

jack built the goal in 0.17 s: claim `lean-claim:32474be9…`, built_on the H
claim, full, no axioms. The final schedule is empty. The H isotope is
`lean-isotope:858fbcc0…`; the G isotope is `lean-isotope:3308b82b…`, built_on
the H isotope.

That retarget is the important part: a backward plan names a **target**, and when
the target becomes a claim, the goal’s `built_on` changes from target to claim,
so the goal address moves. The plan is a trajectory, not a fixed address.
Evidence: [`evidence/backwards-build.json`](evidence/backwards-build.json).

### Resuming the trajectory

`lean.resume` does that rewrite automatically. Given a resolved parent and an
open child still `built_on` the old target, it returns the retargeted child and
names the next thing a peer can pick up:

```
original goal:   lean-target:bd506b7d6d9fec8d   built_on A target
retargeted:      lean-target:7789a89f6451adaa   built_on A claim
next:            [lean-target:7789a89f6451adaa]
```

The ledger records the move: the original target becomes `status: retargeted`
with `superseded_by: lean-target:7789a89f…`, so `open_targets` drops to 0.

jack picked up the retargeted goal without replaying the reverse plan:

```
lean-claim:87b7e0befb50d3f8
built_on: lean-claim:55eed1c80079850e
resolves: lean-target:7789a89f6451adaa
full:     true
```

in 0.168 s, no axioms. Its isotope `lean-isotope:c23a7ee23b51330b` is built on
the A isotope `lean-isotope:01004732d7e56ab2`. A second `lean.resume` returns
nothing ready and nothing blocked.

The trajectory is now a ledger fact, not a rehearsal:

```sh
mirror_store.py target-retarget --from lean-target:bd506b7d… --to lean-target:7789a89f… \
    --parent lean-target:69e6f0f2… --claim lean-claim:55eed1c8…
mirror_store.py target-trajectory --from lean-target:bd506b7d…
```

Evidence: [`evidence/resume-trajectory.json`](evidence/resume-trajectory.json).

### Handing a later build a signed isotope

A later build that requires `BoolAlg` should not need to know the claim history.
It needs the **version triple** and a signed record it can verify:

- **version triple** — `(lean_version, lean_commit, mathlib_rev, platform)`
- **artifact triple** — `(module, fingerprint, olean_sha256)`

`mirror_store.py` stores both in the SQLite `isotope` table. The isotope id is
HMAC-SHA256 over the canonical record, rendered as
`lean-isotope:<16 hex>`; the signed payload includes `built_on`.
There is no version field: the address is the signature prefix, so any content
change moves it. A keyless record is stored but `signed: 0`.

```sh
python3 mirror_store.py --db isotopes.db isotope-record \
    --file isotope.json --key-file /path/to/key
python3 mirror_store.py --db isotopes.db isotope-resolve \
    --module Mathlib.Order.Category.BoolAlg \
    --lean-version 4.36.0 --lean-commit 611c117b… \
    --mathlib-rev fc4f59e… --platform arm64-apple-darwin24.6.0 \
    --key-file /path/to/key
```

Measured 2026-12-11:

```json
{"id": "lean-isotope:2f5d3e2e330c100a", "signed": 1,
 "resolve_found": 1, "verified": true, "wrong_commit_found": 0}
```

The later build resolves the isotope by its version triple, verifies the
signature, and uses the recorded claim/olean; a different commit finds nothing,
so it must build or adopt a new record. The test key lived at
`/tmp/x-lean-isotope.key` (mode 600) and is not committed; in a real install the
key belongs in the OS credential store. The record is in
[`evidence/boolalg-isotope.json`](evidence/boolalg-isotope.json).

That is the simple version of the observation: a signed isotope is a le.stalk
claim with a version triple and a signature, so a later build can be handed the
address instead of the build.

### Chaining FinBoolAlg on BoolAlg

`Mathlib.Order.Category.FinBoolAlg` imports `Mathlib.Order.Category.BoolAlg`.
The chain is now explicit:

| | claim | isotope | built_on | verified |
| --- | --- | --- | --- | --- |
| `BoolAlg.coe_of` | `lean-claim:112f6dd1…` | `lean-isotope:2f5d3e2e…` | — | true |
| `FinBoolAlg.coe_of` | `lean-claim:c374e18e…` | `lean-isotope:c6aaa3e8…` | `2f5d3e2e…` | true |

A later build that requires `FinBoolAlg` resolves its isotope by the version
triple, sees `built_on: ["lean-isotope:2f5d3e2e…"]`, resolves the BoolAlg
isotope too, and verifies both signatures. Neither module is rebuilt; the
isotope chain is the dependency graph at a known version.

The signed payload includes `built_on` directly. No version field is needed:
the address is the signature prefix, and changing any signed content changes
the address.

A 42i reading of the pair is `0 ≈ 2f5d3 + c374e + 0i`: the parent isotope
prefix, the child claim prefix, and a zero imaginary part. Literally the hex
integers sum to `0xf2d21` (994,593), so the zero is the nominal
anchor/projection, not an arithmetic identity. It is recorded as an annotation
**outside** the signed payload, so it does not move either address. Evidence:
[`evidence/finboolalg-isotope.json`](evidence/finboolalg-isotope.json).

## The ordinal, in le.stalk's shape

The compile state is a set of **collections**: predicates evaluated against the
witnesses on every call, never a member list.

| collection | predicate | owner |
| --- | --- | --- |
| `witnessed` | a module with a fingerprint and an olean hash | the cluster |
| `gapped` | a requested module with no chosen witness | the scheduler |
| `ready` | a gap whose internal imports are all witnessed | the scheduler |
| `speculative` | a witness built ahead of the canonical order | the node |
| `mirror` | one module with more than one witness | the cluster |
| `identical` | a mirror group with one fingerprint and one olean hash | the proof |
| `divergent` | a mirror group with more than one fingerprint | the consumer |
| `conflict` | one module and fingerprint, two olean hashes | the proof |
| `orphan` | a witness whose internal import is not witnessed | the reassembler |
| `external` | an import outside the request | the node store |

Three more of le.stalk's rules are enforced, not decorated:

- **A bill of materials has three layers.** Shape (module + imports), runtime
  (toolchain + node), artifacts (olean hash + path). A witness missing the
  artifact layer is `unverified`; it is not omitted.
- **Every parent trait is accounted for.** Every import of a witness is either
  witnessed, external, or a named gap. A table that lists only the imports it
  kept is the press release this refuses.
- **A cross-lineage edge is a graft and carries a claim.** An olean from another
  node is accepted only with its fingerprint, toolchain and source hash. A remote
  output without a claim is refused.

## The surface

| tool | answers |
| --- | --- |
| `lean.status` | node, Lean version/commit, work/store roots, served tools |
| `lean.plan` | ranks, frontier, critical path, per-node assignments, build-now vs plan |
| `lean.compile` | build one module and return a witness |
| `lean.link` | verify witnesses into a `LEAN_PATH` store and write `links.json` |
| `lean.cache` | spill a verified olean into the content-addressed store, evict the local copy, and rehydrate a module or closure for a restart |
| `lean.reassemble` | union partials, record mirror groups, rank, surface gaps/conflicts; `require_identical` is the proof opt-in |
| `lean.batch` | package a streamed set as a le.stalk collection with entries, edges and a three-layer BOM |
| `lean.adopt` | turn an already-built artifact into a witness for a known run |
| `lean.target` | the paradoxical address a claim has before its proof sha/build tuple exists |
| `lean.targets` | package unresolved targets as a collection a peer can collect and build |
| `lean.index` | index modules as le.stalk pointers (module, source hash, imports) without the oleans; a pointer is virtual until an artifact is supplied |
| `lean.shard` | split an index across nodes; a cross-shard import is a virtual boundary pointer and blocks its dependents |
| `lean.shim` | compile an interface shim (`axiom`/`opaque`) for a module not yet proved; dependents can compile against it, hypothetically |
| `lean.fanout` | plan with real modules and shims: real-ready, hypothetical, blocked, and the shim discharge order |
| `lean.merge` | union peer target collections, dedupe by address, record duplicates |
| `lean.schedule` | release targets whose `built_on` are resolved; block the rest by name |
| `lean.backwards` | start from a goal, insert hypotheticals, and return reverse/forward orders |
| `lean.resume` | retarget a child from a resolved parent’s target to its claim; return what a peer picks up |
| `lean.claim` | turn a witness into a theorem-claim address other stalks can build on; `resolves` a target |
| `lean.sections` | group a known run by closure or rank, so verifications are like-with-like |
| `lean.speculate` | what this node can build ahead now, and what it can only plan |

`lean.plan` is the hint made operational. The default scheduler grabs the next
ready module one at a time. A node that already holds an import closure may
**build ahead** (`build-now`); a node that does not may **reserve** the work
(`plan`) but must not claim a witness. The distinction is in the response, so a
speculation is declared rather than discovered later.

`lean.link` is the other half of "outputs connect to outputs". It writes one
olean per module path (`A/B.olean` for `A.B`), verifies every hash, refuses a
different artifact at the same module, and records the module → fingerprint →
hash mapping in `links.json`. The destination directory is the next node's
`LEAN_PATH` entry.

## The BAML gate

`baml_src/lattice.baml` and `baml_src/policy.baml` are vendored unchanged from
`isotope-baml@6503786` (pinned in `LATTICE_VENDORED`). `baml_src/lean.baml` is
ours and prefixes every symbol:

- `LeanStage` — plan, compile, link, reassemble
- `LeanFailureClass` — toolchain mismatch, import missing, import hash mismatch,
  olean hash mismatch, module conflict, divergent claim, cycle, build failure,
  timeout, destination refusal, link gap, stale speculation, unreachable node
- `LeanClassify(stage, evidence)` → the class
- `LeanEvaluate(class)` → `{retry, human, refuses, distance, rung, page, allowed}`

A missing import is `next-run`, not a page: the closure can be fetched. A hash
mismatch, a conflict or a divergent fingerprint pages: the artifact is not the
one the cluster asked for. `refuse_above: 0` means an invalid artifact is never
a witness.

## Run

```sh
# the toolchain is often not on PATH (elan/nvm); pass it explicitly
python3 server.py --listen 127.0.0.1:9092 \
    --node "$(hostname)" \
    --lean "$HOME/.elan/bin/lean" \
    --work "$TMPDIR/x-lean-node/work" \
    --store "$TMPDIR/x-lean-node/store" \
    --artifacts "/Volumes/cold/x-lean/artifacts" \
    --ledger "$TMPDIR/x-lean-node/mirrors.db"

python3 tests/test_server.py
python3 tests/test_mirror_store.py
python3 tests/test_two_core_mirror.py
python3 scripts/mirror_pair.py --db mirrors.db --node-a a --node-b b --max-parallel 2
baml check --agent-skill-check off
baml test  --agent-skill-check off

# the expensive Mathlib mirror (prebuilt closure; skipped by default)
LEAN_PATH="$(cd ~/projects/lean-42i && PATH="$HOME/.elan/bin:$PATH" lake env printenv LEAN_PATH)" \
X_LEAN_MATHLIB=1 python3 tests/test_mathlib_mirror.py
```

`surface.json` is resolved beside the script, so deploy the directory, not just
the `.py`. Tests are stdlib-only; the Lean end-to-end tests skip when no
toolchain is installed.

## Through ADHD

The cheapest cluster layer is a project proxy, the same shape as `opencode/`:

```json
{"name":"adhd.cluster.join","arguments":{
  "name":"lean-node-a",
  "projects":[{"name":"lean","repo":"gibsunas/lemon-x-files",
               "mcp_url":"http://127.0.0.1:9092/mcp"}]}}
```

The caller then reaches the node as `adhd.project.lean.call`. The raw tool names
are not the address a skill owns; a skill that narrows the request (module
allow-list, toolchain pin, timeout) is the wrapper, and the wrapper is where the
input is filtered.

A run on node A can ask the proxy for a witness from node B: A sends
`lean.compile` through `adhd.project.lean.call`, B returns a **witness**, not a
path, and A reassembles it with its own. The proxy is transport, not trust — A
verifies the olean hash and the claim, and `lean.link` refuses a mismatch. If
both nodes compile the same module, the mirror group records the duplication:
`count > 1`, `identical` if the claims agree, `artifact_identical` if only the
bytes do. The collection shows the duplicate; it does not silently dedupe it.

Do not bind this surface to the LAN. ADHD's MCP has no inbound auth; use the
proxy over a trusted hop, or put an auth gateway in front. Loopback is the
default and the safe default.

## What is verified, and what is not

| Claim | Status |
| --- | --- |
| one module is buildable; an empty module compiles to an olean | verified 2026-12-10 |
| the same source and toolchain produce byte-identical oleans | verified 2026-12-10 |
| a downstream olean is unchanged by an upstream body change | verified 2026-12-10 |
| the olean header carries the Lean version and commit | verified 2026-12-10 |
| `lean-beam-mcp` 0.2.0 exposes workspace-bound `lean_save/sync/update`; no link/reassemble | verified via `tools/list` |
| partials union/dedupe/rank; gaps and conflicts surface | verified in `tests/test_server.py` |
| compile → witness → link with a real toolchain | verified in `tests/test_server.py` |
| platform is part of the fingerprint | verified in `tests/test_server.py` |
| mirrors are recorded; the scheduler does not force identity | verified in `tests/test_server.py` |
| `require_identical` refuses a non-identical mirror | verified in `tests/test_server.py` |
| two nodes on standard Mathlib produce one fingerprint and one olean hash | verified 2026-12-10, `d154d17b…`, SQLite ledger 2 witnesses / 1 identical mirror |
| a variant source is recorded and refused only by the proof boundary | verified 2026-12-10, `aaf6844a…` |
| a two-core node mirrors with `max_parallel: 2` and a sequential pair | verified 2026-12-10, `266fab5b…` |
| the NanoPi-R5S (aarch64, via jack) mirrors the same pair | verified 2026-12-11, `b4277bff…`, ledger 2 witnesses / 1 identical mirror |
| the same artifact is identical across arm64 macOS and aarch64 Linux, while the fingerprint differs | verified 2026-12-11, olean `42326068…`; `cbc2b028…` vs `b4277bff…` |
| a Mac Studio cache artifact can be streamed to the NanoPi and used as an import | verified 2026-12-11, `Statements.olean` `f8e0aed3…`; NanoPi witness `db23c70f…` |
| the streamed-cache probe is artifact-identical across platforms while its claims differ | verified 2026-12-11, olean `57835adc…`; `artifact_ready` true, `proof_ready` false |
| `lean.batch` emits a collection, edges and a three-layer BOM; an empty batch is refused | verified in `tests/test_server.py` |
| `lean.batch` identifies a same-hash duplicate and records it; a different hash is a conflict | verified in `tests/test_server.py` |
| `lean.adopt` turns an existing olean/source into a witness with the artifact's toolchain | verified in `tests/test_server.py` |
| `lean.claim` makes a full claim only with a statement, no `sorry`, and standard axioms | verified in `tests/test_server.py` |
| a child claim's address moves when its `built_on` address changes | verified in `tests/test_server.py`; real tree chain `e85e5851… → 11ae8864…` |
| the real tree claim batch streams to the NanoPi and verifies | verified 2026-12-11, `sha256 218e56bc…`, 2 claims |
| an existing Mathlib module (`BoolAlg`) is adopted and claimed without recompiling | verified 2026-12-11, `BoolAlg.coe_of` `112f6dd1…`, `BoolAlg.coe_comp` `81ad9c25…` |
| a child probe using `BoolAlg.coe_of` is full and axiom-free | verified 2026-12-11, `0cf7c6c3…`, `built_on` the parent |
| the BoolAlg claim batch streams to the NanoPi and verifies | verified 2026-12-11, `sha256 f7e569fa…`, 3 claims |
| a second existing Mathlib module (`Int.LeastGreatest`) is adopted and claimed | verified 2026-12-11, `fa6e2bd4…` / `a2e7636a…`, full |
| the LeastGreatest isotope resolves and verifies at the version triple | verified 2026-12-11, `lean-isotope:cf48f0a1…` |
| a target exists before the proof and the claim resolves it (`null -> witnessNull`) | verified 2026-12-11, `lean-target:901bc79c…` → `lean-claim:fa6e2bd4…` |
| a claim with a mismatched `resolves` is refused with `TARGET_MISMATCH` | verified in `tests/test_server.py` |
| `lean.targets` packages unresolved targets with composes edges and an unverified BOM | verified in `tests/test_server.py` |
| jack collects a target, builds the witness, and returns a resolving claim | verified 2026-12-11, `69e6f0f2…` → `55eed1c8…`, 0.17 s |
| the target ledger moves `paradoxical` → `resolved` when the claim returns | verified 2026-12-11, `open_targets` 1 → 0 |
| `lean.schedule` releases two roots, then the child only after both claims resolve | verified 2026-12-11, `69e6f0f2…`/`a4b4c545…` → `8b5f08f4…` |
| two peers build roots and a third witness builds the child | verified 2026-12-11, jack + NanoPi, child `ca0859f1…` |
| `lean.merge` dedupes three peer collections to three targets by address | verified 2026-12-11, `lean-targets-merged:8f1b35b3…`, duplicates 2 each |
| the merged schedule groups the child by target closure `[A, B]` | verified 2026-12-11, mid ready `8b5f08f4…` |
| `lean.backwards` puts the goal first in reverse order and the hypotheticals first in forward order | verified 2026-12-11, `8f4c71ee…` with `H_pos_sign`/`H_zero_symmetry` |
| the backwards plan marks the goal blocked on both hypotheticals | verified 2026-12-11, ready `H_pos_sign`/`H_zero_symmetry` |
| a backwards plan merged with a peer collection dedupes the hypothetical | verified 2026-12-11, `1293fdee…`, duplicate `H×2` |
| the hypothetical is built, the goal retargeted on its claim, and the goal built | verified 2026-12-11, `H` → `339cf613…` → `G`, final schedule empty |
| `lean.resume` retargets an open child and returns it as the next peer pickup | verified 2026-12-11, `bd506b7d…` → `7789a89f…` |
| the retargeted goal is built by a peer without replaying the plan | verified 2026-12-11, `87b7e0be…`, 0.168 s, no axioms |
| the old target is `retargeted`/`superseded_by`, so `open_targets` reaches 0 | verified 2026-12-11 |
| a signed isotope resolves at its version triple and verifies | verified 2026-12-11, `lean-isotope:2f5d3e2e…`, BoolAlg |
| a different Lean commit for the same module finds no isotope | verified 2026-12-11, `wrong_commit_found: 0` |
| FinBoolAlg chains to BoolAlg by `built_on` and both signatures verify | verified 2026-12-11, `c6aaa3e8…` → `2f5d3e2e…` |
| the SQLite ledger records isotopes, signed and unsigned | verified in `tests/test_mirror_store.py` |
| jack (x86_64) reproduces the same parent/child oleans and full claims | verified 2026-12-11, `5f114c1c…` / `61cad05c…`, child 3.5 s |
| jack runs the core mirror faster than the NanoPi | verified 2026-12-11, 3 tests 2.58 s; olean `531bc802…` |
| a module missing from the live Mac build is retried on jack against the cache | verified 2026-12-11, `…ClmInt` in 7.7 s; it surfaced a type error, not a resource failure |
| jack generates 100 ready modules from the Main closure | verified 2026-12-11, 100/100 in 381.8 s, 135 oleans copied back |
| the Main closure is 174,764 modules with 8,208 missing-but-ready | verified 2026-12-11, measured from the build tree |
| a Mathlib-only leaf is built on jack with no tree library and only its olean linked back | verified 2026-12-11, `FreeFamily`, 4 s, `c69600cc…` |
| 3,361 small missing modules are ready to jump to | verified 2026-12-11, source ≤3 KB, all deps built |
| `lean.sections` groups B and C as one closure section and D/E as one rank-2 section | verified in `tests/test_server.py` |
| a two-entry batch streams to the NanoPi, both hashes verify, and the probe compiles | verified 2026-12-11, `lean-batch:65c8aa4b…`, 2 entries |
| the SQLite ledger records witnesses and mirror groups idempotently | verified in `tests/test_mirror_store.py` |
| a slow node can mark a faster foreign node as a farm candidate | verified in `tests/test_server.py` (the plan, not a cross-machine run) |
| a foreign artifact is refused by `lean.link` unless `allow_foreign` | verified in `tests/test_server.py` |
| `lean.index` makes virtual pointers and `lean.shard` turns a cut edge into a boundary pointer | verified 2026-12-11, `lean-index:f07244f6…`, C/D blocked on B |
| a shim compiles, a dependent builds against it, and `lean.fanout` keeps it hypothetical | verified 2026-12-11, `FanoutG` `133a4f53…`, complete false until discharge |
| a verified olean spills cold, rehydrates, and a dependent builds against it | verified 2026-12-11, `SpillA` `4fef25b1…` → `SpillB` `ff519c83…` |
| a cluster build across several machines | **not verified** — this package is the node half |
| native `.c`/`.o` artifacts and `native_decide` | **not covered** — olean linking only |
| whether an olean is portable across a specific OS/CPU pair | **not assumed** — foreign artifacts are grafts, not native outputs |
| authentication / a remote bind | **out of scope** — loopback only |

## Limits

- **One module per call.** A whole-project request is a loop over modules; the
  ordinal is the loop's schedule.
- **The node is not the scheduler.** `lean.plan` is advice; the client owns the
  assignment and the retry.
- **Speculation is not acceptance.** A `speculative` witness is a claim that can
  be discarded when its import fingerprint moves.
- **No `lake` build.** The tool invokes `lean -o` on one module. `lake` remains
  the package manager; its `.lake/build/lib/lean` is just another `lean_path`.
- **The store is content-addressed by module path, not by fingerprint.** The
  fingerprint lives in `links.json`; a store holding two fingerprints for one
  module is a conflict, not a second copy.
- **A foreign artifact is a graft.** It is linked only with `allow_foreign`, and
  it is marked `foreign` in `links.json`. A consumer that requires native output
  must rebuild it on its own platform.

## Adding a node

1. Install the same Lean toolchain (version and commit are checked). The
   platform is recorded and compared; a different platform is a farm candidate,
   not a drop-in replacement. On jack (x86_64 Debian) elan installs user-local
   without sudo; the Mac Studio’s 6.4 G Mathlib cache streams in 2m46s and the
   child probe then compiles in 3.5s.
2. Start `server.py` on loopback with a node name, a work/store pair, and
   `--max-parallel` sized to its cores (2 on the NanoPi).
3. Join it to ADHD as a project proxy.
4. Put the node's store on the next node's `lean_path` after `lean.link`.

The build is not distributed because Lean is. It is distributed because the
cluster owns the ordinal and each node can be asked for one honest witness.
