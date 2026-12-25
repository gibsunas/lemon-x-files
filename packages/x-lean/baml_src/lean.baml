// SPDX-License-Identifier: AGPL-3.0-only
// x-lean — a Lean compilation agent's boundaries as a gate over the vendored
// 42i lattice. Symbols are prefixed Lean* because every file in baml_src
// compiles into one package; lattice.baml and policy.baml are shared and
// unprefixed.
//
// Pure functions: no model, no provider, no network, no filesystem.
// The node's addresses, paths and toolchain are evidence a host supplies; none
// of them are secrets this file may hold.
//
// The gate is per boundary, not per node. A failed compile is "this module is
// not a witness", not "the node stops": the cluster records the partial and
// schedules the module elsewhere. `allowed: false` is therefore right for every
// class below; `page` decides whether a human is woken.

enum LeanStage {
  PLAN
  COMPILE
  LINK
  REASSEMBLE
  PROOF
}

enum LeanFailureClass {
  MODULE_INVALID
  HASH_INVALID
  REQUEST_INVALID
  TOOLCHAIN_MISMATCH
  PLATFORM_MISMATCH
  IMPORT_MISSING
  IMPORT_HASH_MISMATCH
  OLEAN_MISSING
  OLEAN_HASH_MISMATCH
  MODULE_CONFLICT
  MODULE_DIVERGENT
  CYCLIC_IMPORT
  BUILD_FAILED
  BUILD_TIMEOUT
  DEST_REFUSED
  LINK_GAP
  SPECULATION_STALE
  NODE_UNREACHABLE
  TOOL_UNKNOWN
}

enum LeanRetry {
  NEVER
  ONCE
  DEFER
  BACKOFF
  NEXT_RUN
}

class LeanRemedy {
  retry LeanRetry
  human bool
  refuses string[]
}

// Every field is optional: a stage fills only what it can observe. A caller
// that supplies nothing gets the stage's default class, not a crash.
class LeanEvidence {
  module_valid bool?
  hash_valid bool?
  request_valid bool?
  toolchain_matches bool?
  platform_matches bool?
  import_present bool?
  import_hash_matches bool?
  olean_present bool?
  olean_hash_matches bool?
  conflicting bool?
  divergent bool?
  cycle bool?
  build_failed bool?
  timed_out bool?
  dest_allowed bool?
  gap bool?
  identical bool?
  stale_speculation bool?
  reachable bool?
  tool_known bool?
}

function LeanClassifyPlan(e: LeanEvidence) -> LeanFailureClass {
  if (!(e.request_valid ?? true)) {
    LeanFailureClass.REQUEST_INVALID
  } else if (e.cycle ?? false) {
    LeanFailureClass.CYCLIC_IMPORT
  } else if (!(e.reachable ?? true)) {
    LeanFailureClass.NODE_UNREACHABLE
  } else {
    LeanFailureClass.LINK_GAP
  }
}

function LeanClassifyCompile(e: LeanEvidence) -> LeanFailureClass {
  if (!(e.module_valid ?? true)) {
    LeanFailureClass.MODULE_INVALID
  } else if (!(e.request_valid ?? true)) {
    LeanFailureClass.REQUEST_INVALID
  } else if (!(e.toolchain_matches ?? true)) {
    LeanFailureClass.TOOLCHAIN_MISMATCH
  } else if (!(e.platform_matches ?? true)) {
    LeanFailureClass.PLATFORM_MISMATCH
  } else if (!(e.import_present ?? true)) {
    LeanFailureClass.IMPORT_MISSING
  } else if (!(e.import_hash_matches ?? true)) {
    LeanFailureClass.IMPORT_HASH_MISMATCH
  } else if (e.timed_out ?? false) {
    LeanFailureClass.BUILD_TIMEOUT
  } else if (e.build_failed ?? false) {
    LeanFailureClass.BUILD_FAILED
  } else {
    LeanFailureClass.BUILD_FAILED
  }
}

function LeanClassifyLink(e: LeanEvidence) -> LeanFailureClass {
  if (!(e.hash_valid ?? true)) {
    LeanFailureClass.HASH_INVALID
  } else if (!(e.dest_allowed ?? true)) {
    LeanFailureClass.DEST_REFUSED
  } else if (!(e.platform_matches ?? true)) {
    LeanFailureClass.PLATFORM_MISMATCH
  } else if (!(e.olean_present ?? true)) {
    LeanFailureClass.OLEAN_MISSING
  } else if (!(e.olean_hash_matches ?? true)) {
    LeanFailureClass.OLEAN_HASH_MISMATCH
  } else if (e.conflicting ?? false) {
    LeanFailureClass.MODULE_CONFLICT
  } else if (e.gap ?? false) {
    LeanFailureClass.LINK_GAP
  } else {
    LeanFailureClass.LINK_GAP
  }
}

function LeanClassifyReassemble(e: LeanEvidence) -> LeanFailureClass {
  if (e.cycle ?? false) {
    LeanFailureClass.CYCLIC_IMPORT
  } else if (e.divergent ?? false) {
    LeanFailureClass.MODULE_DIVERGENT
  } else if (e.conflicting ?? false) {
    LeanFailureClass.MODULE_CONFLICT
  } else if (e.stale_speculation ?? false) {
    LeanFailureClass.SPECULATION_STALE
  } else if (e.gap ?? false) {
    LeanFailureClass.LINK_GAP
  } else {
    LeanFailureClass.LINK_GAP
  }
}

// The proof boundary is the one that requires identity. The scheduler records
// mirror groups and does not call this; a proof that needs two identical
// witnesses opts in and is refused when the group is not identical.
function LeanClassifyProof(e: LeanEvidence) -> LeanFailureClass {
  if (!(e.identical ?? true)) {
    LeanFailureClass.MODULE_DIVERGENT
  } else {
    LeanFailureClass.LINK_GAP
  }
}

// Call this only when a boundary is refused. A healthy plan, compile or link is
// `ok: true` from the transport and carries no failure class; the function is
// total so a new evidence field cannot leave it undefined.
function LeanClassify(s: LeanStage, e: LeanEvidence) -> LeanFailureClass {
  match (s) {
    LeanStage.PLAN => LeanClassifyPlan(e)
    LeanStage.COMPILE => LeanClassifyCompile(e)
    LeanStage.LINK => LeanClassifyLink(e)
    LeanStage.REASSEMBLE => LeanClassifyReassemble(e)
    LeanStage.PROOF => LeanClassifyProof(e)
  }
}

function LeanRemedyFor(c: LeanFailureClass) -> LeanRemedy {
  match (c) {
    LeanFailureClass.MODULE_INVALID => LeanRemedy { retry: LeanRetry.NEVER, human: false, refuses: [] }
    LeanFailureClass.HASH_INVALID => LeanRemedy { retry: LeanRetry.NEVER, human: false, refuses: [] }
    LeanFailureClass.REQUEST_INVALID => LeanRemedy { retry: LeanRetry.NEVER, human: false, refuses: [] }
    LeanFailureClass.TOOLCHAIN_MISMATCH => LeanRemedy { retry: LeanRetry.NEVER, human: true, refuses: ["lean/compile"] }
    LeanFailureClass.PLATFORM_MISMATCH => LeanRemedy { retry: LeanRetry.NEVER, human: true, refuses: ["lean/link"] }
    LeanFailureClass.IMPORT_MISSING => LeanRemedy { retry: LeanRetry.NEXT_RUN, human: false, refuses: [] }
    LeanFailureClass.IMPORT_HASH_MISMATCH => LeanRemedy { retry: LeanRetry.NEVER, human: true, refuses: ["lean/compile", "lean/link"] }
    LeanFailureClass.OLEAN_MISSING => LeanRemedy { retry: LeanRetry.NEXT_RUN, human: false, refuses: [] }
    LeanFailureClass.OLEAN_HASH_MISMATCH => LeanRemedy { retry: LeanRetry.NEVER, human: true, refuses: ["lean/link"] }
    LeanFailureClass.MODULE_CONFLICT => LeanRemedy { retry: LeanRetry.NEVER, human: true, refuses: ["lean/link", "lean/reassemble"] }
    LeanFailureClass.MODULE_DIVERGENT => LeanRemedy { retry: LeanRetry.NEVER, human: false, refuses: [] }
    LeanFailureClass.CYCLIC_IMPORT => LeanRemedy { retry: LeanRetry.NEVER, human: true, refuses: ["lean/plan", "lean/reassemble"] }
    LeanFailureClass.BUILD_FAILED => LeanRemedy { retry: LeanRetry.NEVER, human: false, refuses: [] }
    LeanFailureClass.BUILD_TIMEOUT => LeanRemedy { retry: LeanRetry.ONCE, human: false, refuses: [] }
    LeanFailureClass.DEST_REFUSED => LeanRemedy { retry: LeanRetry.NEVER, human: false, refuses: [] }
    LeanFailureClass.LINK_GAP => LeanRemedy { retry: LeanRetry.NEXT_RUN, human: false, refuses: [] }
    LeanFailureClass.SPECULATION_STALE => LeanRemedy { retry: LeanRetry.ONCE, human: false, refuses: [] }
    LeanFailureClass.NODE_UNREACHABLE => LeanRemedy { retry: LeanRetry.BACKOFF, human: false, refuses: [] }
    LeanFailureClass.TOOL_UNKNOWN => LeanRemedy { retry: LeanRetry.NEVER, human: false, refuses: [] }
  }
}

// A missing input is degradation; a bad build is unhealthy; a mismatched or
// conflicting claim is a regression: the assumed artifact is not the one the
// cluster asked for.
function LeanDeviationsFor(c: LeanFailureClass) -> Deviations {
  match (c) {
    LeanFailureClass.MODULE_INVALID => Deviations { called_during_regression: 1 }
    LeanFailureClass.HASH_INVALID => Deviations { called_during_regression: 1 }
    LeanFailureClass.REQUEST_INVALID => Deviations { called_during_regression: 1 }
    LeanFailureClass.TOOLCHAIN_MISMATCH => Deviations { called_during_regression: 1 }
    LeanFailureClass.PLATFORM_MISMATCH => Deviations { called_during_regression: 1 }
    LeanFailureClass.IMPORT_MISSING => Deviations { called_during_degraded: 1 }
    LeanFailureClass.IMPORT_HASH_MISMATCH => Deviations { called_during_regression: 1 }
    LeanFailureClass.OLEAN_MISSING => Deviations { called_during_degraded: 1 }
    LeanFailureClass.OLEAN_HASH_MISMATCH => Deviations { called_during_regression: 1 }
    LeanFailureClass.MODULE_CONFLICT => Deviations { called_during_regression: 1 }
    LeanFailureClass.MODULE_DIVERGENT => Deviations { called_during_regression: 1 }
    LeanFailureClass.CYCLIC_IMPORT => Deviations { called_during_regression: 1 }
    LeanFailureClass.BUILD_FAILED => Deviations { called_during_unhealthy: 1 }
    LeanFailureClass.BUILD_TIMEOUT => Deviations { called_during_unhealthy: 1 }
    LeanFailureClass.DEST_REFUSED => Deviations { called_during_regression: 1 }
    LeanFailureClass.LINK_GAP => Deviations { called_during_degraded: 1 }
    LeanFailureClass.SPECULATION_STALE => Deviations { called_during_unhealthy: 1 }
    LeanFailureClass.NODE_UNREACHABLE => Deviations { called_during_degraded: 1 }
    LeanFailureClass.TOOL_UNKNOWN => Deviations { called_during_regression: 1 }
  }
}

class LeanDecision {
  failure_class LeanFailureClass
  retry LeanRetry
  human bool
  refuses string[]
  distance int
  rung int
  rung_name string
  page bool
  allowed bool
}

// The one function a host calls. `refuse_above: 0` means an invalid artifact
// is never a witness; the cluster records the refusal and schedules elsewhere.
function LeanEvaluate(c: LeanFailureClass) -> LeanDecision {
  let r = LeanRemedyFor(c);
  let d = LeanDeviationsFor(c);
  let p = PositionOf(d);
  let gate = Decide(d, Policy { refuse_above: 0 });
  LeanDecision {
    failure_class: c,
    retry: r.retry,
    human: r.human,
    refuses: r.refuses,
    distance: p.distance,
    rung: p.rung,
    rung_name: p.name,
    page: r.human && (r.retry == LeanRetry.NEVER),
    allowed: gate.allow
  }
}

test "a missing import is scheduled, not paged" {
  let d = LeanEvaluate(LeanFailureClass.IMPORT_MISSING);
  assert.equal(d.page, false)
  assert.equal(d.allowed, false)
  assert.equal(d.retry, LeanRetry.NEXT_RUN)
}

test "an import hash mismatch pages" {
  let d = LeanEvaluate(LeanFailureClass.IMPORT_HASH_MISMATCH);
  assert.equal(d.page, true)
  assert.equal(d.allowed, false)
}

test "a module conflict is a human decision" {
  let d = LeanEvaluate(LeanFailureClass.MODULE_CONFLICT);
  assert.equal(d.human, true)
  assert.equal(d.retry, LeanRetry.NEVER)
}

test "a toolchain mismatch refuses the compile boundary" {
  let c = LeanClassify(LeanStage.COMPILE, LeanEvidence { toolchain_matches: false });
  assert.equal(c, LeanFailureClass.TOOLCHAIN_MISMATCH)
  assert.equal(LeanEvaluate(c).allowed, false)
}

test "a gap is the reassembly class" {
  assert.equal(
    LeanClassify(LeanStage.REASSEMBLE, LeanEvidence { gap: true }),
    LeanFailureClass.LINK_GAP
  )
}

test "a cycle outranks a gap" {
  assert.equal(
    LeanClassify(LeanStage.REASSEMBLE, LeanEvidence { cycle: true, gap: true }),
    LeanFailureClass.CYCLIC_IMPORT
  )
}

test "a platform mismatch is not a toolchain mismatch" {
  let c = LeanClassify(LeanStage.COMPILE, LeanEvidence { platform_matches: false });
  assert.equal(c, LeanFailureClass.PLATFORM_MISMATCH)
  assert.equal(LeanEvaluate(c).page, true)
}

test "a foreign artifact is refused at the link boundary" {
  let c = LeanClassify(LeanStage.LINK, LeanEvidence { platform_matches: false });
  assert.equal(c, LeanFailureClass.PLATFORM_MISMATCH)
  assert.equal(LeanEvaluate(c).allowed, false)
}

test "a proof that requires identity refuses a non-identical mirror" {
  let c = LeanClassify(LeanStage.PROOF, LeanEvidence { identical: false });
  assert.equal(c, LeanFailureClass.MODULE_DIVERGENT)
  assert.equal(LeanEvaluate(c).page, false)
}
