# Factory tests

## Admission rule

Every test, existing or new, must pass blind calibration or be obviously useful,
with a one-line reason. A test passes calibration when a careful AI reviewer
would miss the bug it guards at least 10% of the time when reading the breaking
diff. Critical security, privacy, flag-off and data-safety checks follow the same rule.

These passes aim to remove most test code and replace it with higher-level smoke
tests, component integration journeys, and grid or contract tests.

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
saying what it guards. Record the calibration result or the one-line reason it is
obviously useful when explaining why it stays.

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
   possible. The same calibration rule applies to critical properties.

Calibrate unclear cases rather than every obvious decision. Isolated bug-only
changes make review easier than realistic mixed changes; record that limitation.

For existing tests, list the properties, remove checks that clearly fail the
rule, calibrate uncertainty, and report the retained behavior and line cost.

Before adding or retaining a check, inspect the other tests in the repository.
Plant unclear security or flag-off bugs and calibrate any that remaining tests
miss. A critical label does not exempt a check from calibration or the requirement
to be obviously useful.
