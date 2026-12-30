# features/build-ordinal.feature
# Source: server.py — reassemble(), _graph(), _ranks(); surface.json lean.reassemble.
# The ordinal is one linear extension of the import partial order. No node owns
# the whole sequence; the sequence is what the partials add up to.
#
# 42i-marker: +42
@isotope @cluster @lean @ordinal
Feature: A build ordinal is reassembled from partials, never owned by a node
  As the cluster assembling a Lean build
  I want each node's witnesses merged into one ordinal
  So that a missing or conflicting position fails the build instead of hiding

  Scenario: partial witnesses reassemble into one ordinal
    Given three nodes each return an unsorted, overlapping slice of ten modules
    When the partials are reassembled
    Then every module appears once
    And the ordinal is sorted by import rank
    And the duplicates are reported with their nodes

  Scenario: a withheld module is a gap, not a shorter ordinal
    Given a request for five modules
    And one node withholds the fifth
    When the partials are reassembled
    Then the gap is exactly the fifth module
    And the reassembly is not complete
    And no shorter ordinal is returned as if it were whole

  Scenario: two artifacts at one module are recorded as a conflict
    Given two nodes return the same module and fingerprint
    And their olean hashes differ
    When the partials are reassembled
    Then the module is a conflict
    And both hashes are recorded
    And one witness is chosen for the ordinal
    And a proof requiring identical witnesses refuses, while link refuses to store both

  Scenario: two fingerprints at one module are recorded, not forced
    Given two nodes return the same module
    And their fingerprints differ
    When the partials are reassembled
    Then the module is a divergent mirror group
    And both claims are recorded
    And one witness is chosen for the ordinal
    And a proof that requires identical witnesses is the one that refuses

  Scenario: two identical mirrors are proof-ready
    Given two nodes return the same module, fingerprint and olean hash
    When the partials are reassembled with require_identical
    Then the mirror group is identical
    And the reassembly is proof-ready
    And the module is in the identical collection

  Scenario: a cycle is refused before an order is claimed
    Given two modules that import each other
    When the partials are reassembled
    Then the cycle is named
    And no ordinal is claimed for those modules

  Scenario: an external import is reported, not counted as a gap
    Given a witnessed module whose import is outside the request
    When the partials are reassembled
    Then the external import is listed
    And it is not a gap in the requested set

  Scenario: a farmed build and a native build are two claims, one choice
    Given one module built on the target platform
    And the same module built on another platform
    When the partials are reassembled for the target platform
    Then the target platform's witness is chosen
    And the other is recorded as an alternative
    And the pair is not a conflict
