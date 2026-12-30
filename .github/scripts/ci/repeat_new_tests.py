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
PYTEST = (sys.executable, "-m", "pytest", "-m", "not databricks")
OTHER_SUITES = ("e2e", "e2e_ui", "browser_ui", "e2e_live", "integration", "codex_parity")


def git(*arguments: str) -> str:
    return subprocess.run(["git", *arguments], check=True, capture_output=True, text=True).stdout


def find_tests(scope: ast.Module | ast.ClassDef, prefix: str) -> dict[str, tuple[int, str]]:
    """Map each test's node ID to its line number and source."""
    tests = {}
    for node in scope.body:
        name = getattr(node, "name", "")
        if isinstance(node, ast.ClassDef):
            tests |= find_tests(node, f"{prefix}::{name}")
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and name.startswith("test"):
            decorators = [ast.unparse(item) for item in getattr(scope, "decorator_list", [])]
            tests[f"{prefix}::{name}"] = (node.lineno, f"{decorators}{ast.unparse(node)}")
    return tests


def changed_tests(base: str) -> dict[str, int]:
    """Map the node ID of each added or edited test to its line number."""
    suites = [f":!tests/{suite}" for suite in OTHER_SUITES]
    changed = ["diff", "--name-status", "--no-renames", "--diff-filter=AM", base, "HEAD", "--"]
    tests = {}
    for entry in git(*changed, ":(glob)tests/**/test_*.py", *suites).splitlines():
        status, path = entry.split("\t")
        source = git("show", f"{base}:{path}") if status == "M" else ""
        before = find_tests(ast.parse(source), path)
        for test, (line, body) in find_tests(ast.parse(Path(path).read_text()), path).items():
            if test not in before or before[test][1] != body:
                tests[test] = line
    if not tests:
        return {}
    command = [*PYTEST, "--collect-only", "-q", *{test.split("::")[0] for test in tests}]
    collection = subprocess.run(command, check=False, capture_output=True, text=True)
    if collection.returncode not in (0, 5):
        print((collection.stdout + collection.stderr)[-3000:])
        print("::warning title=Some new tests were not repeated::pytest could not collect them")
    collected = {line.split("[")[0] for line in collection.stdout.splitlines()}
    return {test: line for test, line in tests.items() if test in collected}


def run_once(tests: list[str], log: Path, deadline: float) -> int | None:
    """Return pytest's exit code, or None when the time limit stopped it."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    command = [*PYTEST, *tests, "-v", "--tb=no", "-rfE", "-p", "no:rerunfailures"]
    command += ["--timeout=120", "--timeout-method=signal"]
    with log.open("w") as output, contextlib.suppress(subprocess.TimeoutExpired):
        return subprocess.run(
            command,
            env={**os.environ, "COLUMNS": "400", "PYTEST_XDIST_WORKER": log.stem},
            stdout=output,
            stderr=output,
            timeout=remaining,
        ).returncode
    return None


def main() -> None:
    lines = changed_tests(sys.argv[1])
    if not lines:
        print("No new or changed tests to repeat.")
        return
    tests = list(lines)
    deadline = time.monotonic() + BUDGET_SECONDS
    ran, failed, reasons = Counter(), Counter(), {}
    with tempfile.TemporaryDirectory() as directory:
        logs = [Path(directory, f"gw{run}.log") for run in range(RUNS)]
        with ThreadPoolExecutor(PARALLEL_RUNS) as pool:
            runs = []
            for run, log in enumerate(logs):
                first = run * len(tests) // PARALLEL_RUNS % len(tests)
                runs.append(pool.submit(run_once, tests[first:] + tests[:first], log, deadline))
        for run, log in zip(runs, logs, strict=True):
            exit_code = run.result()
            if not log.exists():
                continue
            text = log.read_text(errors="replace")
            results = re.findall(r"^(tests/.+?::.+) (PASSED|FAILED|ERROR)\b", text, re.M)
            ran.update({case for case, _ in results})
            failed.update({case for case, result in results if result != "PASSED"})
            finished = exit_code in (0, 1, 5) and re.search(r"^=+ .+ in [\d.]+s", text, re.M)
            if exit_code is not None and not finished:
                print(text[-3000:])
                print(f"::warning title=Repeat stopped early::pytest exited with code {exit_code}")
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
