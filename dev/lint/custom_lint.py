"""Single entry point for the repo's custom (project-specific) lint rules.

One pre-commit hook (``custom-lint``) runs this, so adding a new project lint
rule no longer means adding another hook — just register it in :data:`RULES`.

A rule is a module in ``dev/lint/`` exposing:

* ``RULE_NAME: str`` — the short hyphenated id shown in output.
* ``check() -> list[str]`` — runs the rule over its own surface and returns one
  human-readable ``path:line: message`` per violation (empty list == clean).
* ``HINT: str`` (optional) — one paragraph of fix guidance printed after that
  rule's violations.

Each rule owns its own file scope inside ``check()`` (via ``git ls-files``), so
this runner takes no filenames and always evaluates the full surface. It exits
non-zero if any rule reports a violation.

To add a rule: write ``dev/lint/lint_<name>.py`` with the interface above and
append it to :data:`RULES`.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass

from dev.lint import (
    lint_db_schema,
    lint_floating_runner_image,
    lint_plane_imports,
    lint_server_call_retry,
    lint_session_list_visibility,
    lint_sleep_then_assert,
    lint_web_transient_retry,
    lint_workspace_scoped_cache,
    lint_young_dependency_floor,
)


@dataclass(frozen=True)
class Rule:
    """One registered custom lint rule."""

    name: str
    check: Callable[[], list[str]]
    hint: str = ""


# Registered rules, run in order.
RULES: list[Rule] = [
    Rule(
        name=lint_workspace_scoped_cache.RULE_NAME,
        check=lint_workspace_scoped_cache.check,
        hint=lint_workspace_scoped_cache.HINT,
    ),
    Rule(
        name=lint_plane_imports.RULE_NAME,
        check=lint_plane_imports.check,
        hint=lint_plane_imports.HINT,
    ),
    Rule(
        name=lint_session_list_visibility.RULE_NAME,
        check=lint_session_list_visibility.check,
        hint=lint_session_list_visibility.HINT,
    ),
    Rule(
        name=lint_young_dependency_floor.RULE_NAME,
        check=lint_young_dependency_floor.check,
        hint=lint_young_dependency_floor.HINT,
    ),
    Rule(
        name=lint_floating_runner_image.RULE_NAME,
        check=lint_floating_runner_image.check,
        hint=lint_floating_runner_image.HINT,
    ),
    Rule(
        name=lint_sleep_then_assert.RULE_NAME,
        check=lint_sleep_then_assert.check,
        hint=lint_sleep_then_assert.HINT,
    ),
    Rule(
        name=lint_web_transient_retry.RULE_NAME,
        check=lint_web_transient_retry.check,
        hint=lint_web_transient_retry.HINT,
    ),
    Rule(
        name=lint_server_call_retry.RULE_NAME,
        check=lint_server_call_retry.check,
        hint=lint_server_call_retry.HINT,
    ),
    Rule(
        name=lint_db_schema.RULE_NAME,
        check=lint_db_schema.check,
        hint=lint_db_schema.HINT,
    ),
]


def main() -> int:
    """Run every registered rule; return 1 if any reported a violation."""
    failed = False
    for rule in RULES:
        violations = rule.check()
        if not violations:
            continue
        failed = True
        sys.stdout.write(f"\n[{rule.name}] {len(violations)} violation(s):\n")
        for message in violations:
            sys.stdout.write(f"  {message}\n")
        if rule.hint:
            sys.stdout.write(f"\n{rule.hint}\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
