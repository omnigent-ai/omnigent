# Factory tests

> “a test should confirm some behavior that is so non-obvious and difficult to verify
> that it is at least 10% chance likely that an LLM reviewer would not see it.”
>
> “integration: running code is better than looking at it when there are many
> interacting components.”
>
> — Aaron Davidson, maintainer

## Admission rule

A test earns its place only if a careful AI reviewer would miss the bug it guards
at least 10% of the time when reading the breaking diff. A test that repeats the
implementation adds little to the review every change already receives.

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

Use fakes only at outside boundaries, such as a cipher, scanner, database driver
or Git provider. Keep real storage and request handling where their interaction
is the property under test.

## Writing a test

Start with the nearest journey or grid and the shared primitives described in
[the test placement guide](../README.md) and [primitive catalog](../_helpers/README.md).
Extend a compatible scenario before creating another test or setup layer.

Use a table, grid, property or real run. Begin each test with one docstring line
saying what it guards and why review alone is insufficient. State explicitly when
it is a critical security or privacy grid.

For races, force the relevant reads, writes and commits into the intended order
with events or barriers. Sleeps and a simultaneous start alone do not prove the
interleaving. For database plans, measure execution on the named dialect.

Run the smallest relevant tests with retries disabled. Ticket journeys and grids
live in `test_ticket_journeys.py` and `test_ticket_contracts.py`; exercise SQLite,
PostgreSQL and MySQL when changing their database behavior.

## Calibrating an unclear check

1. Make a small, realistic production-only change that breaks its property.
2. Ask two fresh reviewers, one Codex and one Claude, to review that diff for bugs.
   Give them surrounding production source with tests and Git history removed.
   Do not say that the change contains a planted bug or reveal the expected check.
3. If both find it, the check does not earn admission. If either misses it, keep
   the property and express it as a grid, journey or property where possible.

Calibrate unclear cases rather than every obvious decision. Isolated bug-only
changes make review easier than realistic mixed changes; record that limitation.

For existing tests, list the properties, remove checks that clearly fail the
rule, calibrate uncertainty, and report the retained behavior and line cost.
