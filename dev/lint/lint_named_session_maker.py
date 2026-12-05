"""Keep SQLAlchemy session construction inside the named-session helper.

Application code opens sessions through ``make_named_managed_session_maker``
so every session carries a stable operation name. A direct ``sessionmaker`` or
``async_sessionmaker`` call anywhere else bypasses that. The helper itself,
``omnigent/db/utils.py``, is the one place those calls belong.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

RULE_NAME = "named-session-maker"
HINT = (
    "Open sessions with `make_named_managed_session_maker` from\n"
    "`omnigent.db.utils` and pass a name that describes the caller's intent.\n"
    "Direct `sessionmaker()` / `async_sessionmaker()` calls belong only in\n"
    "`omnigent/db/utils.py`, which implements that helper."
)
_ALLOWED = "omnigent/db/utils.py"
_CALLS = frozenset({"sessionmaker", "async_sessionmaker"})


def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def sessionmaker_lines(source: str) -> list[int]:
    """Return the lines of direct ``sessionmaker`` / ``async_sessionmaker`` calls."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _call_name(node.func) in _CALLS
    ]


def check() -> list[str]:
    """Report raw session-maker calls outside ``omnigent/db/utils.py``."""
    output = subprocess.check_output(["git", "ls-files", "-z"])
    violations: list[str] = []
    for name in filter(None, output.decode().split("\0")):
        if name == _ALLOWED or not name.endswith(".py"):
            continue
        try:
            source = Path(name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "sessionmaker(" not in source:
            continue
        for line in sessionmaker_lines(source):
            violations.append(
                f"{name}:{line}: use make_named_managed_session_maker instead of sessionmaker()"
            )
    return violations


if __name__ == "__main__":
    found = check()
    for message in found:
        print(message)
    sys.exit(1 if found else 0)
