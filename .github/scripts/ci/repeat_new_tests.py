#!/usr/bin/env python3
"""Repeat the tests a pull request adds or changes and warn about any that fail."""

from __future__ import annotations

import ast
import contextlib
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RUNS = 40
PARALLEL_RUNS = 8
BUDGET_SECONDS = 300
OTHER_SUITES = ("e2e", "e2e_ui", "browser_ui", "e2e_live", "integration", "codex_parity")


def changed_tests(base: str) -> dict[str, int]:
    """Map the node ID of each added or edited test to its line number."""
    diff = subprocess.run(
        ["git", "diff", "-U0", "--no-ext-diff", base, "HEAD", "--", ":(glob)tests/**/test_*.py"]
        + [f":!tests/{suite}" for suite in OTHER_SUITES],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    tests = {}
    for section in diff.split("\ndiff --git "):
        path = re.search(r"^\+\+\+ b/(.+?)\t?$", section, re.M)
        if path is None:
            continue
        changed = set()
        for start, count in re.findall(r"^@@ \S+ \+(\d+),?(\d*) @@", section, re.M):
            changed.update(range(int(start), int(start) + int(count or 1)))
        module = ast.parse(Path(path[1]).read_text())
        classes = [
            node
            for node in module.body
            if isinstance(node, ast.ClassDef)
            and (
                node.name.startswith("Test")
                or "TestCase" in " ".join(map(ast.unparse, node.bases))
            )
        ]
        for scope in [module, *classes]:
            prefix = f"{path[1]}::" + (f"{scope.name}::" if scope in classes else "")
            for node in scope.body:
                if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                    continue
                first = min(part.lineno for part in [node, *node.decorator_list])
                if node.name.startswith("test") and changed.intersection(
                    range(first, node.end_lineno + 1)
                ):
                    tests[prefix + node.name] = node.lineno
    return tests


def run_once(tests: list[str], log: Path, deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return
    command = [sys.executable, "-m", "pytest", *tests, "-v", "--tb=no", "-rfE"]
    command += ["-m", "not databricks", "--reruns=0", "--timeout=120", "--timeout-method=signal"]
    with log.open("w") as output, contextlib.suppress(subprocess.TimeoutExpired):
        subprocess.run(
            command,
            env={**os.environ, "COLUMNS": "400"},
            stdout=output,
            stderr=output,
            timeout=remaining,
        )


def main() -> None:
    lines = changed_tests(sys.argv[1])
    if not lines:
        print("No new or changed tests to repeat.")
        return
    tests = list(lines)
    deadline = time.monotonic() + BUDGET_SECONDS
    ran, failed, reasons = Counter(), Counter(), {}
    with tempfile.TemporaryDirectory() as directory:
        logs = [Path(directory, f"{run}.log") for run in range(RUNS)]
        with ThreadPoolExecutor(PARALLEL_RUNS) as pool:
            runs = []
            for run, log in enumerate(logs):
                first = run * len(tests) // PARALLEL_RUNS % len(tests)
                runs.append(pool.submit(run_once, tests[first:] + tests[:first], log, deadline))
        for run in runs:
            run.result()
        for log in filter(Path.exists, logs):
            text = log.read_text(errors="replace")
            results = re.findall(r"^(tests/.+?::.+) (PASSED|FAILED|ERROR)\b", text, re.M)
            ran.update({case for case, _ in results})
            failed.update({case for case, result in results if result != "PASSED"})
            reasons.update(re.findall(r"^(?:FAILED|ERROR) (tests/.+?) - (.+)$", text, re.M))
    counts = ran.values()
    print(f"Repeated {len(tests)} tests {min(counts, default=0)}-{max(counts, default=0)} times.")
    for case, count in sorted(failed.items()):
        path = case.split("::")[0]
        line = lines.get(case.split("[")[0], 1)
        reason = reasons.get(case, "no message")
        print(
            f"::warning file={path},line={line},title=Possibly flaky test::"
            f"{case} failed {count} of {ran[case]} repeats: {reason}"
        )


if __name__ == "__main__":
    main()
