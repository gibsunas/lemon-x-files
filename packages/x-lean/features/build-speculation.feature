# features/build-speculation.feature
# Source: server.py — plan(), speculate(); surface.json lean.plan, lean.speculate.
# The default Lean scheduler grabs the next ready node one at a time. A cluster
# can do better only when a node already holds the import closure: it may build
# ahead, and it must say so, or it may reserve the work and claim nothing.
#
# 42i-marker: +42
@isotope @cluster @lean @speculation
Feature: A node jumps ahead only when it can pay for the jump
  As a node in a cluster build
  I want to know what I may build now and what I may only plan
  So that speculation is declared work, not an unclaimed witness

  Scenario: a node with the import closure builds ahead
    Given a module whose imports are witnessed
    When the node plans the build
    Then the module is build-now for that node
    And the reason names the witnessed closure

  Scenario: a node without the closure plans and does not claim a witness
    Given a module whose import is not witnessed
    And the node's cache does not hold that import
    When the node speculates
    Then the module is plan, not build-now
    And the missing import is named
    And no witness is returned

  Scenario: an external import must be local before a node claims a witness
    Given a module whose import is outside the request
    And the node's cache does not hold it
    When the node speculates
    Then the module is plan
    And the node does not treat the external import as already witnessed

  Scenario: a stale speculation is discarded and rebuilt
    Given a speculative witness whose import fingerprint has moved
    When the partials are reassembled
    Then the witness is stale
    And the work is scheduled again rather than accepted

  Scenario: the critical path is the chain that sets the floor
    Given a chain of modules that import each other in order
    When the node plans the build
    Then the critical path names the whole chain
    And the rank of each module is its depth from the root

  Scenario: a slower node farms to a faster node on another architecture
    Given a target platform and a faster node on a different platform
    When the slower node plans the build
    Then the faster node is a farm candidate
    And its artifact is marked foreign
    And linking it requires an explicit allow_foreign
