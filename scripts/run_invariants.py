#!/usr/bin/env python3
"""Select and run the fast standing-invariant suites, failing closed.

Two primary suites guard behavior that ordinary unit tests tend to miss:

``ui``
    Stateful UI and async-lifecycle invariants (Vitest, ``web/src/invariants``).
``db``
    Python store, compatibility, and parser invariants (pytest, ``tests/invariants``).

``--suite auto`` and ``--suite all`` run only the primary suites, so each invariant
test runs once. Two granular suites run narrower slices on request, and are never
selected by path triggers:

``compat``
    The compatibility invariants in both runners.
``parser``
    The parser property invariants in both runners.

A suite is a list of lanes, one test-runner invocation each. A lane that cannot
prove it ran its tests makes its suite ``infra_failed`` instead of passing: a
missing path, zero collected tests, any outcome other than passed (skipped tests
are accepted only with ``--allow-skips``), a crash, or a timeout.

With ``--suite auto`` the changed paths (``git diff`` against ``--base`` plus
untracked files, or ``--paths``) pick the primary suites.

Exit codes: ``0`` every selected suite passed, ``1`` a test failed
(``product_failed``), ``2`` the run itself is not trustworthy (``infra_failed``).

Examples::

    python scripts/run_invariants.py                      # auto-select from the diff
    python scripts/run_invariants.py --suite compat --json  # one granular slice
    python scripts/run_invariants.py --suite all --repeats 5   # benchmark timings
    python scripts/run_invariants.py --paths web/src/store/chatStore.ts --dry-run
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

STATUS_PASSED = "passed"
STATUS_PRODUCT_FAILED = "product_failed"
STATUS_INFRA_FAILED = "infra_failed"

EXIT_PASSED = 0
EXIT_PRODUCT_FAILED = 1
EXIT_INFRA_FAILED = 2

DEFAULT_BASE = "origin/main"
DEFAULT_TIMEOUT_S = 60.0
_ENV_PREFIX_TO_STRIP = "OMNIGENT_"
_GITHUB_STEP_FILES = frozenset(
    {"GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_STATE", "GITHUB_STEP_SUMMARY", "GITHUB_PATH"}
)
_OUTPUT_TAIL_LINES = 40
# Test output is written by the code under test, so the report keeps only a bounded tail.
_OUTPUT_TAIL_CHARS = 4_000
_KILL_GRACE_S = 5.0
_WEB_PREFIX = "web/"
_TMP_JSON_PLACEHOLDER = "<tmp_json>"

RUNNER_VITEST = "vitest"
RUNNER_PYTEST = "pytest"

# A change to any of these selects every primary suite.
SHARED_TRIGGERS: tuple[str, ...] = (
    ".github/workflows/ci.yml",
    ".github/workflows/web-tests.yml",
    "scripts/run_invariants.py",
)


@dataclass(frozen=True)
class Counts:
    """Test counts parsed from one suite run; ``total`` counts every reported outcome."""

    passed: int = 0
    failed: int = 0
    skipped: int = 0
    errors: int = 0
    xfailed: int = 0
    xpassed: int = 0
    deselected: int = 0
    unrecognized: int = 0
    total: int = 0

    def as_dict(self) -> dict[str, int]:
        """Return the counts as a JSON-serializable mapping."""
        return {
            "passed": self.passed,
            "failed": self.failed,
            "skipped": self.skipped,
            "errors": self.errors,
            "xfailed": self.xfailed,
            "xpassed": self.xpassed,
            "deselected": self.deselected,
            "unrecognized": self.unrecognized,
            "total": self.total,
        }

    def __add__(self, other: Counts) -> Counts:
        """Return the element-wise sum of two count sets."""
        return Counts(
            passed=self.passed + other.passed,
            failed=self.failed + other.failed,
            skipped=self.skipped + other.skipped,
            errors=self.errors + other.errors,
            xfailed=self.xfailed + other.xfailed,
            xpassed=self.xpassed + other.xpassed,
            deselected=self.deselected + other.deselected,
            unrecognized=self.unrecognized + other.unrecognized,
            total=self.total + other.total,
        )


@dataclass(frozen=True)
class Lane:
    """One test-runner invocation: which runner, and the repo-relative file or directory."""

    runner: str
    target: str

    def vitest_filter(self) -> str:
        """Return the Vitest file filter, relative to the ``web`` package."""
        return (
            self.target[len(_WEB_PREFIX) :] if self.target.startswith(_WEB_PREFIX) else self.target
        )


@dataclass(frozen=True)
class Suite:
    """One invariant suite: its lanes, what selects it, and its time budget."""

    name: str
    title: str
    budget_s: float
    triggers: tuple[str, ...]
    lanes: tuple[Lane, ...]

    @property
    def targets(self) -> tuple[str, ...]:
        """Return the repo-relative paths each lane runs."""
        return tuple(lane.target for lane in self.lanes)


@dataclass
class RunResult:
    """Outcome of one execution of a suite (all of its lanes)."""

    status: str
    reason: str
    duration_s: float
    returncode: int | None = None
    counts: Counts | None = None
    output_tail: str = ""


@dataclass
class SuiteReport:
    """Aggregated outcome of all repeats of one suite."""

    suite: Suite
    commands: list[list[str]]
    runs: list[RunResult] = field(default_factory=list)

    @property
    def status(self) -> str:
        """Worst status across repeats; a suite with no runs did not prove anything."""
        statuses = {run.status for run in self.runs}
        if not statuses or STATUS_INFRA_FAILED in statuses:
            return STATUS_INFRA_FAILED
        if STATUS_PRODUCT_FAILED in statuses:
            return STATUS_PRODUCT_FAILED
        return STATUS_PASSED

    def deciding_run(self) -> RunResult | None:
        """Return the first run whose status equals the suite status."""
        status = self.status
        return next((run for run in self.runs if run.status == status), None)


_UI_LANE = Lane(RUNNER_VITEST, "web/src/invariants")
_DB_LANE = Lane(RUNNER_PYTEST, "tests/invariants")
_COMPAT_PYTEST_LANE = Lane(RUNNER_PYTEST, "tests/invariants/test_compat_invariants.py")
_COMPAT_VITEST_LANE = Lane(
    RUNNER_VITEST, "web/src/invariants/compatAndPartialData.invariant.test.ts"
)
_PARSER_PYTEST_LANE = Lane(RUNNER_PYTEST, "tests/invariants/test_parser_properties.py")
_PARSER_VITEST_LANE = Lane(RUNNER_VITEST, "web/src/invariants/parserProperties.invariant.test.ts")

SUITES: dict[str, Suite] = {
    "ui": Suite(
        name="ui",
        title="Stateful UI & Async Lifecycle",
        budget_s=25.0,
        triggers=(
            "web/src/store/**",
            "web/src/hooks/**",
            "web/src/pages/**",
            "web/src/components/**",
            "web/src/projectHome/**",
            "web/src/canvas/**",
            "web/src/shell/**",
            "web/src/grid/**",
            "web/src/lib/**",
            "web/src/invariants/**",
            "web/src/test/**",
            "web/src/test-setup.ts",
            "web/package.json",
            "web/vite.config.ts",
            "pnpm-lock.yaml",
        ),
        lanes=(_UI_LANE,),
    ),
    "db": Suite(
        name="db",
        title="Python Store, Compat & Parser Invariants",
        budget_s=30.0,
        triggers=(
            "omnigent/db/**",
            "omnigent/stores/**",
            "omnigent/factory/**",
            "omnigent/entities/**",
            "omnigent/server/routes/**",
            "omnigent/server/scheduled/**",
            "omnigent/util/**",
            "omnigent/cli_auth.py",
            "omnigent/preference_sync.py",
            "tests/db/**",
            "tests/stores/**",
            "tests/server/routes/**",
            "tests/util/**",
            "tests/invariants/**",
            "pyproject.toml",
            "uv.lock",
        ),
        lanes=(_DB_LANE,),
    ),
    # Granular slices: explicit only (no triggers), so auto selection never repeats them.
    "compat": Suite(
        name="compat",
        title="Compatibility & Partial-Data Invariants",
        budget_s=4.0,
        triggers=(),
        lanes=(_COMPAT_PYTEST_LANE, _COMPAT_VITEST_LANE),
    ),
    "parser": Suite(
        name="parser",
        title="Parser Property Invariants",
        budget_s=4.0,
        triggers=(),
        lanes=(_PARSER_PYTEST_LANE, _PARSER_VITEST_LANE),
    ),
}

# The suites that ``auto`` and ``all`` run. Together they hold every invariant test once.
PRIMARY_SUITE_NAMES: tuple[str, ...] = ("ui", "db")


# ---------------------------------------------------------------------------
# Suite selection
# ---------------------------------------------------------------------------


def normalize_path(path: str) -> str:
    """Return ``path`` as a repo-relative POSIX path."""
    normalized = path.strip().replace("\\", "/")
    root = REPO_ROOT.as_posix() + "/"
    if normalized.startswith(root):
        normalized = normalized[len(root) :]
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def matches_trigger(path: str, trigger: str) -> bool:
    """Return whether ``path`` matches ``trigger`` (an exact file or a ``dir/**`` subtree)."""
    if trigger.endswith("/**"):
        return path.startswith(trigger[:-2])
    return path == trigger


def select_suites(changed_paths: Iterable[str]) -> list[str]:
    """Return the primary suite names selected by ``changed_paths``, in definition order."""
    paths = [normalize_path(path) for path in changed_paths]
    paths = [path for path in paths if path]
    if any(matches_trigger(path, trigger) for path in paths for trigger in SHARED_TRIGGERS):
        return list(PRIMARY_SUITE_NAMES)
    return [
        name
        for name in PRIMARY_SUITE_NAMES
        if any(
            matches_trigger(path, trigger) for path in paths for trigger in SUITES[name].triggers
        )
    ]


def _git_lines(args: Sequence[str], repo_root: Path) -> list[str]:
    """Run a git command and return its non-empty output lines."""
    completed = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    return [line for line in completed.stdout.splitlines() if line.strip()]


def changed_paths_from_git(base: str, repo_root: Path = REPO_ROOT) -> list[str]:
    """Return paths that differ from ``base`` in the working tree, plus untracked files.

    Raises ``subprocess.CalledProcessError`` or ``OSError`` when git cannot answer;
    callers must then select every suite.
    """
    changed = _git_lines(["diff", "--name-only", base], repo_root)
    untracked = _git_lines(["ls-files", "--others", "--exclude-standard"], repo_root)
    return sorted(set(changed) | set(untracked))


# ---------------------------------------------------------------------------
# Commands and environment
# ---------------------------------------------------------------------------


def build_lane_command(lane: Lane, repo_root: Path, json_report: Path | None = None) -> list[str]:
    """Return the command line that runs one ``lane``."""
    if lane.runner == RUNNER_VITEST:
        report = str(json_report) if json_report is not None else _TMP_JSON_PLACEHOLDER
        return [
            "pnpm",
            "--filter",
            "web",
            "exec",
            "vitest",
            "run",
            lane.vitest_filter(),
            "--reporter=json",
            f"--outputFile={report}",
        ]
    venv_pytest = repo_root / ".venv" / "bin" / "pytest"
    runner = [str(venv_pytest)] if venv_pytest.is_file() else [sys.executable, "-m", "pytest"]
    return [*runner, lane.target, "-q", "--tb=short"]


def build_suite_commands(suite: Suite, repo_root: Path) -> list[list[str]]:
    """Return one command line per lane of ``suite``."""
    return [build_lane_command(lane, repo_root) for lane in suite.lanes]


def subprocess_env(base_env: Mapping[str, str], tmpdir: Path) -> dict[str, str]:
    """Return ``base_env`` with an isolated ``TMPDIR`` and without ``OMNIGENT_*`` variables.

    The workflow's step files are dropped too: a test that wrote to them could set
    environment variables, outputs or ``PATH`` for the steps that run after it.
    """
    env = {
        key: value
        for key, value in base_env.items()
        if not key.startswith(_ENV_PREFIX_TO_STRIP) and key not in _GITHUB_STEP_FILES
    }
    env["TMPDIR"] = str(tmpdir)
    return env


def _short_tmp_parent() -> str:
    """Return a short temp root so Unix socket paths under it stay within the limit."""
    return "/tmp" if os.path.isdir("/tmp") else tempfile.gettempdir()


# ---------------------------------------------------------------------------
# Output parsing
# ---------------------------------------------------------------------------

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_PYTEST_DURATION_RE = re.compile(r"\bin \d+(?:\.\d+)?s\b")
_PYTEST_COUNT_RE = re.compile(r"(\d+) ([a-z]+)")
_PYTEST_OUTCOMES = {
    "passed": "passed",
    "failed": "failed",
    "skipped": "skipped",
    "error": "errors",
    "errors": "errors",
    "xfailed": "xfailed",
    "xpassed": "xpassed",
    "deselected": "deselected",
}
_PYTEST_NON_OUTCOMES = frozenset({"warning", "warnings"})
# Outcomes that are neither a pass nor a failure; any of them keeps a suite from passing.
_NOT_PASSED_OUTCOMES = ("xfailed", "xpassed", "deselected", "unrecognized")


def parse_pytest_summary(output: str) -> Counts | None:
    """Parse pytest's final summary line, or return ``None`` when there is none.

    Expected failures, unexpected passes and deselected tests are counted apart from
    passed and failed, and any outcome word this parser does not know as
    ``unrecognized``, so ``classify`` lets none of them pass. Warnings are not outcomes.
    """
    for raw_line in reversed(output.splitlines()):
        line = _ANSI_RE.sub("", raw_line).strip().strip("=").strip()
        if not _PYTEST_DURATION_RE.search(line):
            continue
        tallies: dict[str, int] = {}
        for number, word in _PYTEST_COUNT_RE.findall(line):
            if word in _PYTEST_NON_OUTCOMES:
                continue
            outcome = _PYTEST_OUTCOMES.get(word, "unrecognized")
            tallies[outcome] = tallies.get(outcome, 0) + int(number)
        if not tallies and "no tests ran" not in line:
            continue
        passed = tallies.get("passed", 0)
        failed = tallies.get("failed", 0)
        skipped = tallies.get("skipped", 0)
        errors = tallies.get("errors", 0)
        return Counts(
            passed=passed,
            failed=failed,
            skipped=skipped,
            errors=errors,
            xfailed=tallies.get("xfailed", 0),
            xpassed=tallies.get("xpassed", 0),
            deselected=tallies.get("deselected", 0),
            unrecognized=tallies.get("unrecognized", 0),
            total=sum(tallies.values()),
        )
    return None


def _int_field(report: Mapping[str, Any], key: str) -> int:
    """Return a non-negative integer field of a Vitest report, or raise ``ValueError``."""
    value = report.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"Vitest report field {key!r} is not a non-negative integer")
    return value


def parse_vitest_report(text: str) -> Counts:
    """Parse the Vitest JSON reporter's output; raise ``ValueError`` on an unexpected shape.

    A test file that fails to load has no failed test of its own, so it is counted
    as an error. A test the report counts without one of its outcomes is counted as
    ``unrecognized``.
    """
    try:
        report = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Vitest report is not valid JSON: {exc}") from exc
    if not isinstance(report, dict):
        raise ValueError("Vitest report is not a JSON object")
    total = _int_field(report, "numTotalTests")
    passed = _int_field(report, "numPassedTests")
    failed = _int_field(report, "numFailedTests")
    skipped = _int_field(report, "numPendingTests") + _int_field(report, "numTodoTests")
    failed_files = _int_field(report, "numFailedTestSuites")
    unrecognized = total - passed - failed - skipped
    if unrecognized < 0:
        raise ValueError("Vitest report counts more outcomes than tests")
    file_results = report.get("testResults")
    if not isinstance(file_results, list):
        raise ValueError("Vitest report field 'testResults' is not a list")
    if failed > 0:
        errors = 0
    elif failed_files > 0 or report.get("success") is not True:
        errors = max(failed_files, 1)
    else:
        errors = 0
    return Counts(
        passed=passed,
        failed=failed,
        skipped=skipped,
        errors=errors,
        unrecognized=unrecognized,
        total=total,
    )


def classify(counts: Counts, returncode: int, *, allow_skips: bool) -> tuple[str, str]:
    """Map parsed counts and the process exit code to a ``(status, reason)`` pair.

    A suite passes only when every collected test passed; skipped tests are accepted
    only with ``allow_skips``. A real failure outranks every other outcome.
    """
    if counts.failed > 0:
        return STATUS_PRODUCT_FAILED, f"{counts.failed} test(s) failed"
    if counts.errors > 0:
        return STATUS_INFRA_FAILED, f"{counts.errors} error(s) outside test bodies"
    if counts.total == 0:
        return STATUS_INFRA_FAILED, "0 tests collected"
    not_passed = [
        f"{getattr(counts, outcome)} {outcome}"
        for outcome in _NOT_PASSED_OUTCOMES
        if getattr(counts, outcome)
    ]
    if not_passed:
        return STATUS_INFRA_FAILED, (
            f"{', '.join(not_passed)}: a standing suite passes only when every collected "
            "test passes"
        )
    if returncode != 0:
        return STATUS_INFRA_FAILED, f"exit code {returncode} without a failed test"
    if counts.skipped > 0 and not allow_skips:
        return STATUS_INFRA_FAILED, f"{counts.skipped} test(s) skipped (pass --allow-skips)"
    if counts.passed == 0:
        return STATUS_INFRA_FAILED, "no test passed"
    if counts.passed + counts.skipped != counts.total:
        return STATUS_INFRA_FAILED, (
            f"{counts.passed} passed and {counts.skipped} skipped of {counts.total} tests"
        )
    return STATUS_PASSED, f"{counts.passed} passed"


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def _tail(text: str, lines: int = _OUTPUT_TAIL_LINES, chars: int = _OUTPUT_TAIL_CHARS) -> str:
    """Return the last ``lines`` lines of ``text``, cut to their last ``chars`` characters."""
    return "\n".join(text.splitlines()[-lines:])[-chars:]


def _terminate_group(process: subprocess.Popen[str]) -> None:
    """Kill the process group so test workers do not outlive a timeout."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.communicate(timeout=_KILL_GRACE_S)


def execute(
    command: Sequence[str], *, cwd: Path, env: Mapping[str, str], timeout_s: float
) -> tuple[int | None, str, float, str | None]:
    """Run ``command`` and return ``(returncode, output, duration_s, failure)``.

    ``failure`` is ``None`` unless the process could not start or timed out.
    """
    started = time.perf_counter()
    try:
        process = subprocess.Popen(
            list(command),
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        return None, "", time.perf_counter() - started, f"could not start {command[0]}: {exc}"
    try:
        output, _ = process.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        _terminate_group(process)
        partial = exc.output if isinstance(exc.output, str) else ""
        return None, partial, time.perf_counter() - started, f"timed out after {timeout_s:g}s"
    return process.returncode, output, time.perf_counter() - started, None


Executor = Callable[..., tuple[int | None, str, float, str | None]]


def _parse_counts(lane: Lane, output: str, json_report: Path | None) -> Counts:
    """Return the lane's test counts, or raise ``ValueError`` when none can be read."""
    if json_report is not None:
        try:
            text = json_report.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"Vitest wrote no JSON report: {exc.strerror}") from exc
        return parse_vitest_report(text)
    counts = parse_pytest_summary(output)
    if counts is None:
        raise ValueError(f"no pytest summary line in the {lane.target} output")
    return counts


def _run_lane(
    lane: Lane,
    *,
    repo_root: Path,
    env: Mapping[str, str],
    json_report: Path | None,
    timeout_s: float,
    allow_skips: bool,
    executor: Executor,
) -> RunResult:
    """Run one lane once and classify its outcome."""
    command = build_lane_command(lane, repo_root, json_report)
    returncode, output, duration_s, failure = executor(
        command, cwd=repo_root, env=env, timeout_s=timeout_s
    )
    tail = _tail(output)
    if failure is not None or returncode is None:
        return RunResult(
            status=STATUS_INFRA_FAILED,
            reason=failure or "process ended without an exit code",
            duration_s=duration_s,
            returncode=returncode,
            output_tail=tail,
        )
    try:
        counts = _parse_counts(lane, output, json_report)
    except ValueError as exc:
        return RunResult(
            status=STATUS_INFRA_FAILED,
            reason=f"{exc} (exit code {returncode})",
            duration_s=duration_s,
            returncode=returncode,
            output_tail=tail,
        )
    status, reason = classify(counts, returncode, allow_skips=allow_skips)
    return RunResult(
        status=status,
        reason=reason,
        duration_s=duration_s,
        returncode=returncode,
        counts=counts,
        output_tail="" if status == STATUS_PASSED else tail,
    )


def combine_lane_results(suite: Suite, lane_results: Sequence[RunResult]) -> RunResult:
    """Merge one suite's lane outcomes; any infrastructure failure outranks a product failure.

    Every lane still runs, so the report shows each runner's outcome.
    """
    if len(lane_results) == 1:
        return lane_results[0]
    statuses = {result.status for result in lane_results}
    if STATUS_INFRA_FAILED in statuses:
        status = STATUS_INFRA_FAILED
    elif STATUS_PRODUCT_FAILED in statuses:
        status = STATUS_PRODUCT_FAILED
    else:
        status = STATUS_PASSED
    reasons = [
        f"{lane.runner} {lane.target}: {result.reason}"
        for lane, result in zip(suite.lanes, lane_results, strict=True)
    ]
    counts_list = [result.counts for result in lane_results if result.counts is not None]
    counts = sum(counts_list[1:], start=counts_list[0]) if counts_list else None
    return_codes = [result.returncode for result in lane_results]
    tails = [result.output_tail for result in lane_results if result.output_tail]
    return RunResult(
        status=status,
        reason="; ".join(reasons),
        duration_s=max(result.duration_s for result in lane_results),
        returncode=next((code for code in return_codes if code), return_codes[0]),
        counts=counts,
        output_tail="" if status == STATUS_PASSED else "\n".join(tails),
    )


def run_suite_once(
    suite: Suite,
    *,
    repo_root: Path = REPO_ROOT,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    allow_skips: bool = False,
    base_env: Mapping[str, str] | None = None,
    executor: Executor = execute,
) -> RunResult:
    """Run every lane of ``suite`` once and classify the combined outcome."""
    for lane in suite.lanes:
        if not (repo_root / lane.target).exists():
            return RunResult(
                status=STATUS_INFRA_FAILED,
                reason=f"suite path {lane.target} is missing",
                duration_s=0.0,
            )
    tmpdir = Path(tempfile.mkdtemp(prefix="inv-", dir=_short_tmp_parent()))
    try:
        env = subprocess_env(os.environ if base_env is None else base_env, tmpdir)

        def run_indexed(indexed_lane: tuple[int, Lane]) -> RunResult:
            index, lane = indexed_lane
            json_report = (
                tmpdir / f"vitest-report-{index}.json" if lane.runner == RUNNER_VITEST else None
            )
            return _run_lane(
                lane,
                repo_root=repo_root,
                env=env,
                json_report=json_report,
                timeout_s=timeout_s,
                allow_skips=allow_skips,
                executor=executor,
            )

        # Lanes of one suite are independent, so they run concurrently; Python and
        # Vitest startup overlap instead of adding up.
        if len(suite.lanes) == 1:
            lane_results = [run_indexed((0, suite.lanes[0]))]
        else:
            with ThreadPoolExecutor(max_workers=len(suite.lanes)) as pool:
                lane_results = list(pool.map(run_indexed, enumerate(suite.lanes)))
        return combine_lane_results(suite, lane_results)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def run_suite(
    suite: Suite,
    *,
    repeats: int,
    repo_root: Path = REPO_ROOT,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    allow_skips: bool = False,
) -> SuiteReport:
    """Run ``suite`` ``repeats`` times; the first run is the cold one."""
    report = SuiteReport(suite=suite, commands=build_suite_commands(suite, repo_root))
    for _ in range(repeats):
        report.runs.append(
            run_suite_once(
                suite, repo_root=repo_root, timeout_s=timeout_s, allow_skips=allow_skips
            )
        )
    return report


def run_suites(
    names: Sequence[str],
    *,
    repeats: int,
    parallel: bool,
    repo_root: Path = REPO_ROOT,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    allow_skips: bool = False,
) -> list[SuiteReport]:
    """Run the named suites, concurrently when ``parallel`` and more than one is selected."""

    def run(name: str) -> SuiteReport:
        return run_suite(
            SUITES[name],
            repeats=repeats,
            repo_root=repo_root,
            timeout_s=timeout_s,
            allow_skips=allow_skips,
        )

    if parallel and len(names) > 1:
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            return list(pool.map(run, names))
    return [run(name) for name in names]


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def percentile(values: Sequence[float], fraction: float) -> float:
    """Return the nearest-rank percentile of a non-empty ``values``."""
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


def timing_summary(durations: Sequence[float]) -> dict[str, Any]:
    """Summarize run durations: the cold first run and percentiles of the warm rest."""
    rounded = [round(duration, 3) for duration in durations]
    summary: dict[str, Any] = {
        "runs_s": rounded,
        "cold_s": rounded[0] if rounded else None,
        "warm_p50_s": None,
        "warm_p95_s": None,
        "warm_max_s": None,
        "max_s": max(rounded) if rounded else None,
    }
    warm = rounded[1:]
    if warm:
        summary["warm_p50_s"] = percentile(warm, 0.50)
        summary["warm_p95_s"] = percentile(warm, 0.95)
        summary["warm_max_s"] = max(warm)
    return summary


def overall_status(reports: Sequence[SuiteReport]) -> str:
    """Return the worst status across suites; no selected suite counts as passed."""
    statuses = {report.status for report in reports}
    if STATUS_INFRA_FAILED in statuses:
        return STATUS_INFRA_FAILED
    if STATUS_PRODUCT_FAILED in statuses:
        return STATUS_PRODUCT_FAILED
    return STATUS_PASSED


def exit_code_for(status: str) -> int:
    """Map an overall status to the process exit code."""
    return {
        STATUS_PASSED: EXIT_PASSED,
        STATUS_PRODUCT_FAILED: EXIT_PRODUCT_FAILED,
    }.get(status, EXIT_INFRA_FAILED)


def suite_report_dict(report: SuiteReport) -> dict[str, Any]:
    """Return one suite's report as a JSON-serializable mapping."""
    deciding = report.deciding_run()
    timings = timing_summary([run.duration_s for run in report.runs])
    longest = timings["max_s"]
    return {
        "name": report.suite.name,
        "title": report.suite.title,
        "targets": list(report.suite.targets),
        "commands": report.commands,
        "status": report.status,
        "reason": deciding.reason if deciding else "suite did not run",
        "counts": deciding.counts.as_dict() if deciding and deciding.counts else None,
        "returncode": deciding.returncode if deciding else None,
        "budget_s": report.suite.budget_s,
        "within_budget": longest is not None and longest <= report.suite.budget_s,
        "timings": timings,
        "run_statuses": [run.status for run in report.runs],
        "output_tail": deciding.output_tail if deciding else "",
    }


def build_report(
    reports: Sequence[SuiteReport],
    *,
    suite_arg: str,
    selection_source: str,
    changed_paths: Sequence[str] | None,
    wall_s: float,
) -> dict[str, Any]:
    """Return the full structured report."""
    status = overall_status(reports)
    return {
        "status": status,
        "exit_code": exit_code_for(status),
        "suite_arg": suite_arg,
        "selection_source": selection_source,
        "changed_path_count": None if changed_paths is None else len(changed_paths),
        "selected_suites": [report.suite.name for report in reports],
        "wall_s": round(wall_s, 3),
        "suites": [suite_report_dict(report) for report in reports],
    }


def format_text_report(report: Mapping[str, Any]) -> str:
    """Render the structured report for a terminal."""
    lines = [f"invariants: {report['status']} (selection: {report['selection_source']})"]
    if not report["suites"]:
        lines.append("  no suite selected by the changed paths")
    for suite in report["suites"]:
        timings = suite["timings"]
        lines.append(
            f"  [{suite['name']}] {suite['title']}: {suite['status']} - {suite['reason']}"
        )
        counts = suite["counts"]
        if counts:
            lines.append(
                "    tests: {total} total, {passed} passed, {failed} failed, "
                "{skipped} skipped, {errors} errors, {xfailed} xfailed, "
                "{xpassed} xpassed, {deselected} deselected, "
                "{unrecognized} unrecognized".format(**counts)
            )
        timing = f"    time: cold {timings['cold_s']}s"
        if timings["warm_p50_s"] is not None:
            timing += (
                f", warm p50 {timings['warm_p50_s']}s p95 {timings['warm_p95_s']}s"
                f" max {timings['warm_max_s']}s"
            )
        over = "" if suite["within_budget"] else " (over budget)"
        lines.append(f"{timing}, budget {suite['budget_s']}s{over}")
        if suite["output_tail"]:
            lines.append("    output tail:")
            lines.extend(f"      {line}" for line in suite["output_tail"].splitlines())
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _positive_float(value: str) -> float:
    number = float(value)
    if not number > 0 or math.isinf(number):
        raise argparse.ArgumentTypeError("must be a positive number of seconds")
    return number


def build_parser() -> argparse.ArgumentParser:
    """Return the command-line parser."""
    parser = argparse.ArgumentParser(
        description="Select and run the standing-invariant suites, failing closed.",
    )
    parser.add_argument(
        "--suite",
        choices=["auto", "all", *SUITES],
        default="auto",
        help=(
            "Suite to run. 'auto' selects primary suites from the changed paths; 'all' runs "
            "the primary suites (ui, db); 'compat' and 'parser' run only their slices "
            "(default: auto)."
        ),
    )
    parser.add_argument(
        "--base",
        default=DEFAULT_BASE,
        help=f"Git ref to diff against for 'auto' selection (default: {DEFAULT_BASE}).",
    )
    parser.add_argument(
        "--paths",
        nargs="+",
        metavar="PATH",
        help="Changed paths to select from, instead of asking git.",
    )
    parser.add_argument(
        "--parallel",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Run multiple selected suites concurrently (default: on).",
    )
    parser.add_argument(
        "--repeats",
        type=_positive_int,
        default=1,
        help="Runs per suite; the first is cold, the rest are warm (default: 1).",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=DEFAULT_TIMEOUT_S,
        help=f"Per-lane timeout in seconds (default: {DEFAULT_TIMEOUT_S:g}).",
    )
    parser.add_argument(
        "--allow-skips",
        action="store_true",
        help="Accept skipped tests instead of failing the suite.",
    )
    parser.add_argument("--json", action="store_true", help="Print a JSON report on stdout.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the selected suites and commands without running them.",
    )
    return parser


def resolve_selection(
    args: argparse.Namespace, repo_root: Path = REPO_ROOT
) -> tuple[list[str], str, list[str] | None]:
    """Return ``(suite names, selection source, changed paths)`` for the parsed arguments."""
    if args.suite == "all":
        return list(PRIMARY_SUITE_NAMES), "explicit", None
    if args.suite != "auto":
        return [args.suite], "explicit", None
    if args.paths:
        paths = [normalize_path(path) for path in args.paths]
        return select_suites(paths), "paths", paths
    try:
        paths = changed_paths_from_git(args.base, repo_root)
    except (subprocess.CalledProcessError, OSError) as exc:
        detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        print(
            f"run_invariants: cannot diff against {args.base!r} ({detail}); selecting every suite",
            file=sys.stderr,
        )
        return list(PRIMARY_SUITE_NAMES), "git-unavailable", None
    return select_suites(paths), f"git:{args.base}", paths


def main(argv: Sequence[str] | None = None, repo_root: Path = REPO_ROOT) -> int:
    """Run the CLI and return the process exit code."""
    args = build_parser().parse_args(argv)
    names, source, changed_paths = resolve_selection(args, repo_root)

    if args.dry_run:
        plan = {
            "dry_run": True,
            "selection_source": source,
            "changed_path_count": None if changed_paths is None else len(changed_paths),
            "selected_suites": names,
            "suites": [
                {
                    "name": name,
                    "targets": list(SUITES[name].targets),
                    "budget_s": SUITES[name].budget_s,
                    "commands": build_suite_commands(SUITES[name], repo_root),
                }
                for name in names
            ],
        }
        if args.json:
            print(json.dumps(plan, indent=2))
        else:
            print(f"selected suites ({source}): {', '.join(names) or 'none'}")
            for entry in plan["suites"]:
                for command in entry["commands"]:
                    print(f"  [{entry['name']}] {shlex.join(command)}")
        return EXIT_PASSED

    started = time.perf_counter()
    reports = run_suites(
        names,
        repeats=args.repeats,
        parallel=args.parallel,
        repo_root=repo_root,
        timeout_s=args.timeout,
        allow_skips=args.allow_skips,
    )
    report = build_report(
        reports,
        suite_arg=args.suite,
        selection_source=source,
        changed_paths=changed_paths,
        wall_s=time.perf_counter() - started,
    )
    print(json.dumps(report, indent=2) if args.json else format_text_report(report))
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
