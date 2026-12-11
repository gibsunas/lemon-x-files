# features/build-link.feature
# Source: server.py — link(); surface.json lean.link.
# An output is not linked because it arrived. It is linked because its hash
# verifies and its internal imports resolve in the destination.
#
# 42i-marker: +42
@isotope @cluster @lean @link
Feature: Outputs link only by a verified claim
  As the cluster joining oleans from several nodes
  I want every artifact verified before it enters the store
  So that a wrong or stale output cannot become another node's import

  Scenario: a witness links into the store by hash
    Given a witness with an olean and its sha256
    When it is linked into a destination store
    Then the olean is present at its module path
    And links.json records the module, fingerprint and hash
    And a second link is idempotent

  Scenario: a tampered artifact is refused
    Given a witness whose file no longer matches its recorded hash
    When it is linked
    Then the link is refused with OLEAN_HASH_MISMATCH
    And nothing is written for that module

  Scenario: a different artifact at the same module is a conflict
    Given a destination already holds one olean for a module
    And a second witness offers a different olean
    When it is linked
    Then the module is a conflict
    And the existing artifact is not overwritten

  Scenario: a missing internal import is a link gap
    Given a witness that imports a module outside the link set
    And the destination does not hold that import
    When it is linked
    Then the missing import is reported as a gap
    And the link is not complete

  Scenario: a remote output is a graft and carries its claim
    Given an olean produced on another node
    When it is offered to this node's store
    Then it carries a fingerprint, a toolchain and a source hash
    And an unclaimed output is refused
