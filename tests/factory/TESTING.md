# Factory tests

## Admission rule

A test earns its place only if a careful AI reviewer would miss the bug it guards
at least 10% of the time when reading the breaking diff. A test that repeats the
implementation adds little to the review every change already receives.

Keep critical security, privacy, flag-off and data-safety properties as grids,
even when reviewers catch a sampled bug. Include allowed and refused cells so
the grid guards the boundary rather than repeating a particular condition.

## What usually qualifies

- Journeys through HTTP, access checks, the service and real supported databases.
- A few UI smoke journeys per area, where a distinct browser boundary matters.
- Security and privacy grids over actors, targets and operations, including
  disabled feature flags. Expected outcomes should be independent of code branches.
- Retry, limit and cap grids around the relevant boundaries.
- Database dialects, migrations and third-party behavior.
- Measured query counts, execution plans and time or work budgets.
- Concurrency properties with an explicitly forced interleaving.
- Properties for classes of bugs that actually escaped into released code.

A database, encryption or concurrency label alone does not admit a test. A simple
field assignment can still be obvious in a small diff.

## What usually does not qualify

- A unit test for each branch or an example that restates its condition.
- Literal response-field checks and near-duplicates without an independent risk.
- Tests that mock our own modules or check whether a mock was called.

Use fakes only at true outside boundaries, such as the LLM, Slack and GitHub.
Keep our code, storage and request handling real. Inject database failures at
the driver or transaction boundary while still executing the real operation.

## Writing a test

Start with the nearest journey or grid and the shared primitives described in
[the test placement guide](../README.md) and [primitive catalog](../_helpers/README.md).
Extend a compatible scenario before creating another test or setup layer.

Use a table, grid, property or real run. Begin each test with one docstring line
saying what it guards and why review alone is insufficient. State explicitly when
it is a critical security, privacy, flag-off or data-safety grid.

For races, force the relevant reads, writes and commits into the intended order
with events or barriers. Sleeps and a simultaneous start alone do not prove the
interleaving. For database plans, measure execution on the named dialect.

Run the smallest relevant tests with retries disabled. Ticket journeys and grids
live in `test_ticket_journeys.py` and `test_ticket_contracts.py`; exercise SQLite,
PostgreSQL and MySQL when changing their database behavior.

## Calibrating an unclear check

1. Make a small, realistic production-only change that breaks its property.
2. Give only the production diff to two fresh reviewers, one Codex and one Claude.
   Do not include tests, Git history or the expected check, or say that the change
   contains a planted bug.
3. Let calibration decide unclear cases: if both find the bug, it needs no test.
   If either misses it, keep the property as a grid, journey or invariant where
   possible. Critical security, privacy, flag-off and data-safety grids stay.

Calibrate unclear cases rather than every obvious decision. Isolated bug-only
changes make review easier than realistic mixed changes; record that limitation.

For existing tests, list the properties, remove checks that clearly fail the
rule, calibrate uncertainty, and report the retained behavior and line cost.

Cutting a test because of its shape does not cut its property. Before deleting
tests in an area, remove each security or flag-off condition in turn and confirm
that some remaining test fails. Check the other tests in the repository before
adding another grid cell.
