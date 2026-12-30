---

version: 1.1.0
name: tdd
description: Test-driven development. Use when the user wants to build features or fix bugs test-first, mentions "red-green-refactor", or wants integration tests.
---

# Test-Driven Development

TDD is the red → green loop. This skill is the reference that makes that loop produce tests worth keeping: what a good test is, where tests go, the anti-patterns, and the rules of the loop. Every section applies on every cycle: consult them before and during the loop, not after.

When exploring the codebase, read `GLOSSARY.md` (if it exists) so test names and interface vocabulary match the project's domain language, and respect ADRs in the area you're touching.

## What a good test is

Tests verify behavior through public interfaces, not implementation details. Code can change entirely; tests shouldn't. A good test reads like a specification: "user can checkout with valid cart" tells you exactly what capability exists, and it survives refactors because it doesn't care about internal structure.

See [tests.md](tests.md) for examples and [mocking.md](mocking.md) for mocking guidelines.

## Seams: where tests go

A **seam** is the public boundary you test at: the interface where you observe behavior without reaching inside. Tests live at seams, never against internals.

**Test only at pre-agreed seams.** Before writing any test, write down the seams under test and confirm them with the user. No test is written at an unconfirmed seam. You can't test everything, so agreeing the seams up front is how testing effort lands on the critical paths and complex logic instead of every edge case.

Ask: "What's the public interface, and which seams should we test?" Give each proposed seam a one-line note on what it catches and what it misses.

When the shape of that interface is itself in question (how deep the module is, where the seam belongs, what the interface should expose), call the Skill tool with "codebase-design" for the vocabulary. It is the shared source of the module, interface, depth, seam, adapter, leverage and locality terms, and it is a reference to consult, not a session to run.

## What a test costs

A test is run on every change by every agent for as long as it exists, so adding one is not free. Before writing it, find the file that already tests the subject and add it there; check that no existing test already makes the claim; and write it at the cheapest level that can still fail for the right reason (an in-process call before a subprocess, a subprocess before a real repository or installer). Call the Skill tool with "test-writing" for the rules: pytest must collect it, the time budget per test, no real sleeps, shared setup, one table instead of copies, and deleting the tests a change makes obsolete.

## Anti-patterns

- **Implementation-coupled**: mocks internal collaborators, tests private methods, or verifies through a side channel (querying the database instead of using the interface). The tell: the test breaks when you refactor but behavior hasn't changed.
- **Tautological**: the assertion recomputes the expected value the way the code does (`expect(add(a, b)).toBe(a + b)`, a snapshot derived by hand the same way, a constant asserted equal to itself), so it passes by construction and can never disagree with the code. Expected values must come from an independent source of truth: a known-good literal, a worked example, the spec.
  **Look for it at the INDIRECTION, not only in the formula.** When a guard compares A against B, trace whether A and B can reach the same implementation: a wrapper that delegates through a subprocess, a CLI hop, or an import is `assert impl == impl`, and the hop hides that from a plain reading — the test stays green through a refactor that moves the shared implementation, which is precisely when drift protection mattered. The test is independent only if a change to ONE side alone can fail it, so name the mutation that would turn the guard red BEFORE citing it as coverage. Ship the re-pinned form alongside: drive the CALLER's own observable decision over a HAND-STATED corpus (literals, a worked example, the spec) rather than against either implementation, and say in the docstring that the old comparison now proves wiring only — otherwise a green tautology is read as coverage the change does not have.
- **Never collected**: a `test_*.py` file written as a script (`main()` and `check()` calls, an exit code) instead of `def test_...` functions. pytest imports it and runs none of its checks, so the suite is green without it. Write pytest tests; a one-time proof or reproduction is evidence, not a test, and does not live in the test directory.
- **The duplicate**: a new test file for a claim an existing test already makes, or a copy of a test with one value changed. Extend the existing test or add a row to its parameter table, and delete the test your change replaces.
- **Horizontal slicing**: writing all tests first, then all implementation. Bulk tests verify _imagined_ behavior: you test the _shape_ of things rather than user-facing behavior, the tests go insensitive to real changes, and you commit to test structure before understanding the implementation. Work in **vertical slices** instead: one test → one implementation → repeat, each test a **tracer bullet** that responds to what the last cycle taught you.

- **Duplicate**: a new test that fails for exactly the same reasons as an existing one. It adds run time and a second place to edit, and catches nothing new. Search the tests for the behaviour first, then add a case to the existing test. The `test-writing` skill has the steps, and the limits on what a test may cost.

## Rules of the loop

- **Red before green.** Write the failing test first, then only enough code to pass it. Don't anticipate future tests or add speculative features.
- **One slice at a time.** One seam, one test, one minimal implementation per cycle.
- **Refactoring is not part of the loop.** It belongs to the review stage (see the `code-review` skill), not the red → green implementation cycle.
