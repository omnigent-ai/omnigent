"""Flag web code that talks to the server without the shared transient-error retry.

The web's canonical retry helpers ride out a rate limit (429) and honor Retry-After:

* writes through ``authenticatedFetch`` with ``retryRateLimited`` (``web/src/lib/identity.ts``),
  or ``rateLimitedRetryAt`` for sends and creates (``web/src/lib/rateLimitedRetry.ts``);
* reads on ``APP_QUERY_DEFAULTS`` with no per-query ``retry``/``retryDelay`` override
  (``web/src/lib/queryRetry.ts``);
* sockets and streams that wait ``rateLimitWaitMs()`` / ``closeReasonRetryAfterMs()``
  before reconnecting (``web/src/lib/throttleWindow.ts``).

A bare global ``fetch()`` and direct ``hostFetch`` are already banned by the web's oxlint
config. This rule catches what that misses: a write that never says ``retryRateLimited``,
a query or mutation that overrides ``retry``/``retryDelay`` without the shared helpers, and
a module that opens a ``WebSocket``, ``EventSource`` or ``XMLHttpRequest`` without the
shared rate-limit wait. The TypeScript analysis is in ``web_transient_retry.mjs``; it
recognizes the helpers by the module they come from.

Existing cases are grandfathered per file in ``web_transient_retry_baseline.json``. A file
may not exceed its count; a file below its count must lower it, so fixes ratchet the
baseline down. Intentional cases carry
``// custom-lint: disable=web-transient-retry -- <reason>`` on the flagged line (or
``disable-next`` on the line before); the reason is required.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

RULE_NAME = "web-transient-retry"
HINT = (
    "Server requests in the web must ride out a rate limit with the shared helpers:\n"
    "- writes: authenticatedFetch(url, {method, retryRateLimited: true,\n"
    '  replaces: "<entity>:<id>:<field>"}) in web/src/lib/identity.ts, or\n'
    "  rateLimitedRetryAt (web/src/lib/rateLimitedRetry.ts) for sends;\n"
    "- reads: TanStack queries on APP_QUERY_DEFAULTS (web/src/lib/queryRetry.ts),\n"
    "  with no retry/retryDelay override; reads outside the cache:\n"
    "  registerRateLimitRecovery (web/src/lib/throttleWindow.ts);\n"
    "- sockets and streams: reconnect after rateLimitWaitMs() /\n"
    "  closeReasonRetryAfterMs() (web/src/lib/throttleWindow.ts).\n"
    "If a case must bypass them, add\n"
    "`// custom-lint: disable=web-transient-retry -- <reason>` on the flagged line.\n"
    "After fixing grandfathered cases, lower that file's count in\n"
    "dev/lint/web_transient_retry_baseline.json."
)
BASELINE = Path(__file__).with_name("web_transient_retry_baseline.json")
_SCRIPT = Path(__file__).with_name("web_transient_retry.mjs")
_ROOT = "web/src/"
# A file without any of these can't hold a finding; skip parsing it.
_MARKERS = (
    "authenticatedFetch",
    "@tanstack/react-query",
    "WebSocket",
    "EventSource",
    "XMLHttpRequest",
    "custom-lint",
)


# Shared test setup outside test files: projectFileViewerTestUtils.tsx, chatStore.testHarness.ts.
_TEST_SUPPORT = re.compile(r"test[-_.]?(utils?|harness|helpers?|setup)", re.IGNORECASE)


def is_scannable_path(name: str) -> bool:
    """Maintained web sources: no tests, stories, mocks or type declarations."""
    path = Path(name)
    return (
        name.startswith(_ROOT)
        and path.suffix in {".ts", ".tsx"}
        and not name.endswith(".d.ts")
        and not {"test", "tests", "__tests__", "__mocks__"}.intersection(path.parts)
        and not any(part in path.name for part in (".test.", ".spec.", ".stories."))
        and not _TEST_SUPPORT.search(path.name)
    )


class ScanError(Exception):
    """The TypeScript analysis couldn't run, so there are no findings to compare."""


def find(names: list[str]) -> dict[str, list[tuple[int, str]]]:
    """Run the TypeScript analysis; map each file to its ``(line, message)`` findings.

    Raises ``ScanError`` when Node, the web dependencies or the analysis fail.
    """
    candidates = []
    for name in names:
        try:
            source = Path(name).read_text(encoding="utf-8")
        except FileNotFoundError:
            continue  # tracked but deleted in the working tree
        except (OSError, UnicodeDecodeError) as exc:
            raise ScanError(f"cannot read {name}: {exc}") from exc
        if any(marker in source for marker in _MARKERS):
            candidates.append(name)
    found: dict[str, list[tuple[int, str]]] = {}
    if not candidates:
        return found
    try:
        result = subprocess.run(
            ["node", str(_SCRIPT), *candidates], capture_output=True, text=True, check=False
        )
    except OSError as exc:
        raise ScanError(f"cannot run {RULE_NAME}: {exc}; install Node") from exc
    if result.returncode:
        raise ScanError(
            f"{RULE_NAME} failed: {result.stderr.strip()}; "
            "run pnpm install --frozen-lockfile --filter web"
        )
    try:
        for hit in json.loads(result.stdout):
            found.setdefault(hit["path"], []).append((int(hit["line"]), hit["message"]))
    except (ValueError, KeyError, TypeError) as exc:
        raise ScanError(f"invalid {RULE_NAME} output: {exc}") from exc
    return found


def compare_with_baseline(
    found: dict[str, list[tuple[int, str]]], baseline: dict[str, int]
) -> list[str]:
    """Report files above their grandfathered count, and files whose count can be lowered."""
    violations = []
    for name, hits in sorted(found.items()):
        allowed = baseline.get(name, 0)
        if len(hits) > allowed:
            note = f" ({allowed} grandfathered in this file)" if allowed else ""
            violations.extend(f"{name}:{line}: {message}{note}" for line, message in hits)
    for name, allowed in sorted(baseline.items()):
        remaining = len(found.get(name, []))
        if remaining < allowed:
            violations.append(
                f"{name}: {remaining} {RULE_NAME} case(s) left but {allowed} grandfathered; "
                f"lower its count in {BASELINE.name}"
            )
    return violations


def counts(found: dict[str, list[tuple[int, str]]]) -> dict[str, int]:
    """Per-file finding counts, in the baseline's shape."""
    return {name: len(hits) for name, hits in sorted(found.items())}


def _check_typescript(names: list[str]) -> list[str]:
    """Run the TypeScript analysis on ``names`` and compare it with the baseline.

    A failed analysis is reported alone: compared with the baseline, it would read as
    every grandfathered case fixed.
    """
    try:
        found = find(names)
    except ScanError as exc:
        return [f"{_SCRIPT.name}:1: {exc}"]
    return compare_with_baseline(found, json.loads(BASELINE.read_text()))


def check() -> list[str]:
    """Compare every tracked web source file's findings with the baseline."""
    output = subprocess.check_output(["git", "ls-files", "-z", "--", _ROOT], text=True)
    names = sorted(name for name in output.split("\0") if name and is_scannable_path(name))
    return _check_typescript(names)


if __name__ == "__main__":
    messages = check()
    for message in messages:
        print(message)
    sys.exit(1 if messages else 0)
