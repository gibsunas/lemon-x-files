# features/build-toolchain.feature
# Source: server.py — compile_module(), lean_identity(), fingerprint_of();
#         surface.json lean.compile.
# A module is the smallest request Lean understands. The toolchain and the
# source are the request's identity; the olean hash is the artifact's witness.
#
# 42i-marker: +42
@isotope @cluster @lean @toolchain
Feature: One module, one toolchain, one verifiable artifact
  As a node compiling a partial
  I want the toolchain and the imports settled before the build
  So that a witness means the same thing on every node

  Scenario: the empty module is the smallest request
    Given an empty module source
    When it is compiled
    Then the build succeeds
    And an olean is written
    And a witness is returned

  Scenario: the same source and toolchain produce the same olean
    Given the same module source
    And the same Lean version and commit
    When it is compiled twice
    Then the two olean files are byte-identical
    And their sha256 values agree

  Scenario: a body change does not move a downstream olean
    Given a module that imports another
    And the upstream body changes but its interface does not
    When the downstream module is compiled again
    Then the downstream olean is byte-identical
    And the downstream fingerprint changes because its import fingerprint moved

  Scenario: a toolchain mismatch is refused before a build
    Given a request that names a different Lean version
    When the node compiles it
    Then the build is refused with TOOLCHAIN_MISMATCH
    And no olean is written

  Scenario: an import hash mismatch is a supply-chain refusal
    Given a declared import whose olean hash does not match the file
    When the node compiles the dependent module
    Then the build is refused with IMPORT_HASH_MISMATCH
    And the wrong import is not used

  Scenario: a different platform is a different claim
    Given the same source on two toolchains with different OS/CPU platforms
    When their fingerprints are computed
    Then the fingerprints differ
    And a witness from one platform is foreign to the other
    And it is a declared graft, not a native artifact
