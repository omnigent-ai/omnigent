"""Unit tests for ``scripts/run_invariants.py`` (the invariant-suite runner).

Suite subprocesses are replaced by a fake executor, so these tests cover
selection, output parsing, and the fail-closed classification without running
Vitest or a nested pytest.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

# Load by file path: ``tests/scripts`` shadows the top-level ``scripts`` namespace.
_SPEC = importlib.util.spec_from_file_location(
    "_run_invariants_under_test", _REPO_ROOT / "scripts" / "run_invariants.py"
)
assert _SPEC is not None and _SPEC.loader is not None
run_invariants = importlib.util.module_from_spec(_SPEC)
# Register before exec so the module's dataclasses can resolve their module.
sys.modules[_SPEC.name] = run_invariants
_SPEC.loader.exec_module(run_invariants)

UI = run_invariants.SUITES["ui"]
DB = run_invariants.SUITES["db"]
COMPAT = run_invariants.SUITES["compat"]
PARSER = run_invariants.SUITES["parser"]


def _vitest_report(**overrides: object) -> str:
    """Return a Vitest JSON report with the reporter's top-level fields."""
    report: dict[str, object] = {
        "numTotalTestSuites": 2,
        "numPassedTestSuites": 2,
        "numFailedTestSuites": 0,
        "numPendingTestSuites": 0,
        "numTotalTests": 5,
        "numPassedTests": 5,
        "numFailedTests": 0,
        "numPendingTests": 0,
        "numTodoTests": 0,
        "success": True,
        "testResults": [],
    }
    report.update(overrides)
    return json.dumps(report)


def _repo_with_suites(tmp_path: Path) -> Path:
    """Create a repo root that has every lane path the suites run."""
    for suite in run_invariants.SUITES.values():
        for target in suite.targets:
            path = tmp_path / target
            if path.suffix:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            else:
                path.mkdir(parents=True, exist_ok=True)
    return tmp_path


class RunnerExecutor:
    """Route each lane to a per-runner ``FakeExecutor`` (``pnpm`` runs Vitest, else pytest)."""

    def __init__(self, *, vitest: FakeExecutor, pytest: FakeExecutor) -> None:
        self.vitest = vitest
        self.pytest = pytest
        self.commands: list[list[str]] = []

    def __call__(
        self, command: Sequence[str], *, cwd: Path, env: Mapping[str, str], timeout_s: float
    ) -> tuple[int | None, str, float, str | None]:
        self.commands.append(list(command))
        delegate = self.vitest if command[0] == "pnpm" else self.pytest
        return delegate(command, cwd=cwd, env=env, timeout_s=timeout_s)


class FakeExecutor:
    """Stand-in for ``execute`` that records the call and writes a Vitest report."""

    def __init__(
        self,
        *,
        returncode: int | None = 0,
        output: str = "",
        failure: str | None = None,
        vitest_report: str | None = None,
    ) -> None:
        self.returncode = returncode
        self.output = output
        self.failure = failure
        self.vitest_report = vitest_report
        self.command: list[str] = []
        self.env: dict[str, str] = {}
        self.tmpdir_existed = False

    def __call__(
        self, command: Sequence[str], *, cwd: Path, env: Mapping[str, str], timeout_s: float
    ) -> tuple[int | None, str, float, str | None]:
        del cwd, timeout_s
        self.command = list(command)
        self.env = dict(env)
        self.tmpdir_existed = Path(env["TMPDIR"]).is_dir()
        if self.vitest_report is not None:
            output_file = next(
                arg.split("=", 1)[1] for arg in command if arg.startswith("--outputFile=")
            )
            Path(output_file).write_text(self.vitest_report, encoding="utf-8")
        return self.returncode, self.output, 0.25, self.failure


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["web/src/store/chatStore.ts"], ["ui"]),
        (["web/src/test-setup.ts"], ["ui"]),
        (["web/src/invariants/stream.invariant.test.ts"], ["ui"]),
        (["pnpm-lock.yaml"], ["ui"]),
        (["omnigent/db/utils.py"], ["db"]),
        (["omnigent/server/scheduled/dispatch.py"], ["db"]),
        (["tests/stores/test_example.py"], ["db"]),
        (["uv.lock"], ["db"]),
        (["web/src/lib/api.ts", "omnigent/stores/base.py"], ["ui", "db"]),
        ([".github/workflows/ci.yml"], ["ui", "db"]),
        (["scripts/run_invariants.py"], ["ui", "db"]),
        (["web/src/projectHome/ProjectPanel.tsx"], ["ui"]),
        (["web/src/canvas/nodes/Node.tsx"], ["ui"]),
        (["web/src/components/scheduled/ScheduleForm.tsx"], ["ui"]),
        (["omnigent/server/routes/sessions.py"], ["db"]),
        (["omnigent/util/paths.py"], ["db"]),
        (["omnigent/cli_auth.py"], ["db"]),
        (["omnigent/entities/session.py"], ["db"]),
        (["omnigent/preference_sync.py"], ["db"]),
        (["tests/server/routes/test_sessions.py"], ["db"]),
        (["tests/util/test_paths.py"], ["db"]),
        (["README.md", "web/README.md"], []),
        # A directory trigger must not match a sibling with the same prefix.
        (["web/src/storefront/index.ts", "omnigent/db_extra/x.py"], []),
        (["omnigent/utility/x.py", "omnigent/cli_auth_helpers.py"], []),
        (["omnigent/preference_sync.py.bak", "tests/utilities/test_x.py"], []),
        ([], []),
    ],
)
def test_select_suites(paths: list[str], expected: list[str]) -> None:
    assert run_invariants.select_suites(paths) == expected


def test_granular_suites_are_never_selected_by_paths() -> None:
    """Auto selection must not run a granular slice on top of the primary suite that holds it."""
    every_trigger = [
        "web/src/invariants/compatAndPartialData.invariant.test.ts",
        "tests/invariants/test_compat_invariants.py",
        "tests/invariants/test_parser_properties.py",
        "web/src/invariants/parserProperties.invariant.test.ts",
    ]
    assert run_invariants.select_suites(every_trigger) == ["ui", "db"]
    assert run_invariants.PRIMARY_SUITE_NAMES == ("ui", "db")
    assert COMPAT.triggers == () and PARSER.triggers == ()


def test_shared_trigger_selects_only_primary_suites() -> None:
    assert run_invariants.select_suites(["scripts/run_invariants.py"]) == ["ui", "db"]


def test_primary_suites_cover_every_invariant_file_once() -> None:
    primary_targets = [
        target
        for name in run_invariants.PRIMARY_SUITE_NAMES
        for target in run_invariants.SUITES[name].targets
    ]
    assert primary_targets == ["web/src/invariants", "tests/invariants"]


def test_select_suites_normalizes_absolute_and_dot_paths() -> None:
    absolute = str(run_invariants.REPO_ROOT / "omnigent" / "factory" / "build.py")
    assert run_invariants.select_suites([absolute]) == ["db"]
    assert run_invariants.select_suites(["./web/package.json"]) == ["ui"]


def test_changed_paths_from_git_includes_untracked_files(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

    git("init", "-q")
    (tmp_path / "tracked.txt").write_text("one\n", encoding="utf-8")
    git("add", "tracked.txt")
    git("commit", "-q", "-m", "base")
    (tmp_path / "tracked.txt").write_text("two\n", encoding="utf-8")
    (tmp_path / "untracked.txt").write_text("new\n", encoding="utf-8")

    assert run_invariants.changed_paths_from_git("HEAD", tmp_path) == [
        "tracked.txt",
        "untracked.txt",
    ]
    with pytest.raises(subprocess.CalledProcessError):
        run_invariants.changed_paths_from_git("no-such-ref", tmp_path)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("....\n48 passed in 3.21s\n", (48, 0, 0, 0, 48)),
        ("48 passed, 3 warnings in 12.00s\n", (48, 0, 0, 0, 48)),
        (
            "=========== 1 failed, 46 passed, 1 skipped in 4.10s ===========\n",
            (46, 1, 1, 0, 48),
        ),
        ("2 passed, 1 error in 0.50s\n", (2, 0, 0, 1, 3)),
        ("3 errors in 0.50s\n", (0, 0, 0, 3, 3)),
        ("1 passed, 1 xfailed, 1 xpassed in 0.10s\n", (1, 0, 0, 0, 3)),
        ("\x1b[32m\x1b[1m5 passed\x1b[0m\x1b[32m in 0.40s\x1b[0m\n", (5, 0, 0, 0, 5)),
        ("no tests ran in 0.01s\n", (0, 0, 0, 0, 0)),
        ("5 deselected in 0.02s\n", (0, 0, 0, 0, 5)),
        ("1 passed, 1 deselected in 0.00s\n", (1, 0, 0, 0, 2)),
        ("Traceback (most recent call last):\nImportError: boom\n", None),
        ("", None),
    ],
)
def test_parse_pytest_summary(output: str, expected: tuple[int, ...] | None) -> None:
    counts = run_invariants.parse_pytest_summary(output)
    if expected is None:
        assert counts is None
        return
    assert counts is not None
    assert (
        counts.passed,
        counts.failed,
        counts.skipped,
        counts.errors,
        counts.total,
    ) == expected


def test_parse_pytest_summary_counts_xfail_outcomes_on_their_own() -> None:
    counts = run_invariants.parse_pytest_summary("1 passed, 2 xfailed, 1 xpassed in 0.10s\n")
    assert counts is not None and counts.as_dict() == {
        "passed": 1,
        "failed": 0,
        "skipped": 0,
        "errors": 0,
        "xfailed": 2,
        "xpassed": 1,
        "deselected": 0,
        "unrecognized": 0,
        "total": 4,
    }


def test_parse_pytest_summary_counts_outcomes_it_does_not_recognize() -> None:
    counts = run_invariants.parse_pytest_summary(
        "1 passed, 1 deselected, 2 rerun, 3 warnings in 0.10s\n"
    )
    assert counts is not None and counts.as_dict() == {
        "passed": 1,
        "failed": 0,
        "skipped": 0,
        "errors": 0,
        "xfailed": 0,
        "xpassed": 0,
        "deselected": 1,
        "unrecognized": 2,
        "total": 4,
    }


def test_parse_pytest_summary_uses_the_last_summary_line() -> None:
    output = "captured log: 9 passed in 1.00s\n....\n4 passed in 2.00s\n"
    counts = run_invariants.parse_pytest_summary(output)
    assert counts is not None and counts.passed == 4


def test_parse_vitest_report_counts() -> None:
    counts = run_invariants.parse_vitest_report(
        _vitest_report(
            numTotalTests=7,
            numPassedTests=4,
            numFailedTests=1,
            numPendingTests=1,
            numTodoTests=1,
            numFailedTestSuites=1,
            success=False,
        )
    )
    assert counts.as_dict() == {
        "passed": 4,
        "failed": 1,
        "skipped": 2,
        "errors": 0,
        "xfailed": 0,
        "xpassed": 0,
        "deselected": 0,
        "unrecognized": 0,
        "total": 7,
    }


def test_parse_vitest_report_counts_a_file_that_failed_to_load_as_an_error() -> None:
    counts = run_invariants.parse_vitest_report(
        _vitest_report(numFailedTestSuites=1, numPassedTests=5, success=False)
    )
    assert counts.failed == 0
    assert counts.errors == 1


def test_parse_vitest_report_counts_tests_without_a_known_outcome() -> None:
    counts = run_invariants.parse_vitest_report(_vitest_report(numTotalTests=6))
    assert (counts.passed, counts.unrecognized, counts.total) == (5, 1, 6)


def test_parse_vitest_report_treats_unsuccessful_run_without_failures_as_error() -> None:
    counts = run_invariants.parse_vitest_report(_vitest_report(success=False))
    assert counts.errors == 1


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        json.dumps({"numTotalTests": 1}),
        _vitest_report(numPassedTests="5"),
        _vitest_report(numTotalTests=-1),
        _vitest_report(numTotalTests=4),
        _vitest_report(numFailedTests=True),
        _vitest_report(testResults=None),
    ],
)
def test_parse_vitest_report_rejects_unexpected_shapes(text: str) -> None:
    with pytest.raises(ValueError, match="Vitest report"):
        run_invariants.parse_vitest_report(text)


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("counts", "returncode", "allow_skips", "expected_status"),
    [
        ({"passed": 3, "total": 3}, 0, False, "passed"),
        ({"passed": 2, "failed": 1, "total": 3}, 1, False, "product_failed"),
        # A failed test outranks errors and skips: the product is known broken.
        (
            {"passed": 1, "failed": 1, "errors": 1, "skipped": 1, "total": 4},
            1,
            False,
            "product_failed",
        ),
        ({"passed": 2, "errors": 1, "total": 3}, 1, False, "infra_failed"),
        ({}, 5, False, "infra_failed"),
        ({}, 0, True, "infra_failed"),
        ({"passed": 3, "total": 3}, 3, False, "infra_failed"),
        ({"passed": 2, "skipped": 1, "total": 3}, 0, False, "infra_failed"),
        ({"passed": 2, "skipped": 1, "total": 3}, 0, True, "passed"),
        ({"skipped": 3, "total": 3}, 0, True, "infra_failed"),
        # An xfail marker turns an invariant off, so neither outcome passes, even with skips.
        ({"passed": 2, "xfailed": 1, "total": 3}, 0, False, "infra_failed"),
        ({"passed": 2, "xfailed": 1, "total": 3}, 0, True, "infra_failed"),
        ({"passed": 2, "xpassed": 1, "total": 3}, 0, True, "infra_failed"),
        ({"passed": 2, "failed": 1, "xfailed": 1, "total": 4}, 1, False, "product_failed"),
        # Only a passed outcome counts: deselected or unknown ones fail the suite, even with skips.
        ({"passed": 1, "deselected": 1, "total": 2}, 0, False, "infra_failed"),
        ({"passed": 1, "deselected": 1, "total": 2}, 0, True, "infra_failed"),
        ({"passed": 1, "unrecognized": 1, "total": 2}, 0, True, "infra_failed"),
        # So does a total that the outcomes do not add up to.
        ({"passed": 2, "total": 3}, 0, True, "infra_failed"),
        ({"passed": 2, "skipped": 1, "total": 2}, 0, True, "infra_failed"),
    ],
)
def test_classify(
    counts: dict[str, int], returncode: int, allow_skips: bool, expected_status: str
) -> None:
    status, reason = run_invariants.classify(
        run_invariants.Counts(**counts), returncode, allow_skips=allow_skips
    )
    assert status == expected_status
    assert reason


# ---------------------------------------------------------------------------
# Commands and environment
# ---------------------------------------------------------------------------


def test_subprocess_env_strips_prefixed_variables_and_isolates_tmpdir(tmp_path: Path) -> None:
    env = run_invariants.subprocess_env(
        {
            "PATH": "/usr/bin",
            "OMNIGENT_RUNNER_ID": "runner-1",
            "OMNIGENT_DATABASE_URI": "sqlite:///live.db",
            "TMPDIR": "/somewhere/else",
            "HOME": "/home/example",
        },
        tmp_path,
    )
    assert env == {"PATH": "/usr/bin", "HOME": "/home/example", "TMPDIR": str(tmp_path)}


def test_subprocess_env_strips_the_files_later_workflow_steps_read(tmp_path: Path) -> None:
    env = run_invariants.subprocess_env(
        {
            "PATH": "/usr/bin",
            "GITHUB_ENV": "/runner/env",
            "GITHUB_OUTPUT": "/runner/output",
            "GITHUB_STATE": "/runner/state",
            "GITHUB_STEP_SUMMARY": "/runner/summary",
            "GITHUB_PATH": "/runner/path",
            "GITHUB_SHA": "0123abcd",
        },
        tmp_path,
    )
    assert env == {"PATH": "/usr/bin", "GITHUB_SHA": "0123abcd", "TMPDIR": str(tmp_path)}


def test_build_command_db_prefers_the_repo_virtualenv(tmp_path: Path) -> None:
    fallback = run_invariants.build_suite_commands(DB, tmp_path)
    assert fallback == [[sys.executable, "-m", "pytest", "tests/invariants", "-q", "--tb=short"]]

    venv_pytest = tmp_path / ".venv" / "bin" / "pytest"
    venv_pytest.parent.mkdir(parents=True)
    venv_pytest.write_text("", encoding="utf-8")
    assert run_invariants.build_suite_commands(DB, tmp_path) == [
        [str(venv_pytest), "tests/invariants", "-q", "--tb=short"]
    ]


def test_build_command_ui_writes_the_json_report_to_the_given_file(tmp_path: Path) -> None:
    report = tmp_path / "report.json"
    assert run_invariants.build_lane_command(UI.lanes[0], tmp_path, report) == [
        "pnpm",
        "--filter",
        "web",
        "exec",
        "vitest",
        "run",
        "src/invariants",
        "--reporter=json",
        f"--outputFile={report}",
    ]


def test_build_suite_commands_for_granular_slices_name_their_files(tmp_path: Path) -> None:
    commands = run_invariants.build_suite_commands(COMPAT, tmp_path)
    assert commands[0][-3:] == ["tests/invariants/test_compat_invariants.py", "-q", "--tb=short"]
    assert commands[1][:7] == [
        "pnpm",
        "--filter",
        "web",
        "exec",
        "vitest",
        "run",
        ("src/invariants/compatAndPartialData.invariant.test.ts"),
    ]
    parser_commands = run_invariants.build_suite_commands(PARSER, tmp_path)
    assert parser_commands[0][-3] == "tests/invariants/test_parser_properties.py"
    assert parser_commands[1][6] == "src/invariants/parserProperties.invariant.test.ts"


# ---------------------------------------------------------------------------
# run_suite_once
# ---------------------------------------------------------------------------


def test_run_suite_once_missing_directory_is_infra_failure(tmp_path: Path) -> None:
    executor = FakeExecutor()
    result = run_invariants.run_suite_once(DB, repo_root=tmp_path, executor=executor)
    assert result.status == "infra_failed"
    assert "tests/invariants is missing" in result.reason
    assert executor.command == []


def test_run_suite_once_db_passes_and_cleans_its_tmpdir(tmp_path: Path) -> None:
    repo = _repo_with_suites(tmp_path)
    executor = FakeExecutor(output="....\n4 passed in 0.50s\n")
    result = run_invariants.run_suite_once(
        DB,
        repo_root=repo,
        base_env={"PATH": "/usr/bin", "OMNIGENT_RUNNER_ID": "runner-1"},
        executor=executor,
    )
    assert result.status == "passed"
    assert result.counts is not None and result.counts.total == 4
    assert result.duration_s == 0.25
    assert "OMNIGENT_RUNNER_ID" not in executor.env
    assert executor.tmpdir_existed
    assert not Path(executor.env["TMPDIR"]).exists()


def test_run_suite_once_db_reports_product_failure_with_output_tail(tmp_path: Path) -> None:
    repo = _repo_with_suites(tmp_path)
    executor = FakeExecutor(
        returncode=1,
        output="FAILED tests/invariants/test_x.py::test_y\n1 failed, 3 passed in 0.5s\n",
    )
    result = run_invariants.run_suite_once(DB, repo_root=repo, executor=executor)
    assert result.status == "product_failed"
    assert "FAILED tests/invariants/test_x.py::test_y" in result.output_tail


def test_run_suite_once_bounds_the_output_tail_in_characters(tmp_path: Path) -> None:
    # Test output comes from the code under test, so a long line must not grow the report.
    summary = "1 failed, 3 passed in 0.5s"
    executor = FakeExecutor(returncode=1, output="x" * 100_000 + "\n" + summary + "\n")
    result = run_invariants.run_suite_once(
        DB, repo_root=_repo_with_suites(tmp_path), executor=executor
    )
    assert result.status == "product_failed"
    assert len(result.output_tail) <= 4_000
    assert result.output_tail.endswith(summary)


@pytest.mark.parametrize(
    ("executor", "reason_fragment"),
    [
        (FakeExecutor(returncode=None, failure="timed out after 60s"), "timed out"),
        (
            FakeExecutor(returncode=None, failure="could not start pytest: missing"),
            "could not start",
        ),
        (FakeExecutor(returncode=5, output="no tests ran in 0.01s\n"), "0 tests collected"),
        (FakeExecutor(returncode=3, output="INTERNALERROR> boom\n"), "no pytest summary line"),
        (FakeExecutor(returncode=2, output="1 error in 0.30s\n"), "error(s) outside test bodies"),
        (FakeExecutor(output="3 passed, 1 skipped in 0.30s\n"), "skipped"),
        (FakeExecutor(output="3 passed, 1 xfailed in 0.30s\n"), "1 xfailed"),
        (FakeExecutor(output="3 passed, 1 xpassed in 0.30s\n"), "1 xpassed"),
        (FakeExecutor(output="1 passed, 1 deselected in 0.00s\n"), "1 deselected"),
        (FakeExecutor(returncode=5, output="5 deselected in 0.02s\n"), "5 deselected"),
        (FakeExecutor(output="3 passed, 1 rerun in 0.30s\n"), "1 unrecognized"),
    ],
)
def test_run_suite_once_db_fails_closed(
    tmp_path: Path, executor: FakeExecutor, reason_fragment: str
) -> None:
    result = run_invariants.run_suite_once(
        DB, repo_root=_repo_with_suites(tmp_path), executor=executor
    )
    assert result.status == "infra_failed"
    assert reason_fragment in result.reason


def test_run_suite_once_allow_skips_accepts_skipped_tests(tmp_path: Path) -> None:
    result = run_invariants.run_suite_once(
        DB,
        repo_root=_repo_with_suites(tmp_path),
        allow_skips=True,
        executor=FakeExecutor(output="3 passed, 1 skipped in 0.30s\n"),
    )
    assert result.status == "passed"
    assert result.counts is not None and result.counts.skipped == 1


@pytest.mark.parametrize("outcome", ["xfailed", "xpassed", "deselected"])
def test_run_suite_once_allow_skips_still_rejects_outcomes_other_than_passed(
    tmp_path: Path, outcome: str
) -> None:
    result = run_invariants.run_suite_once(
        DB,
        repo_root=_repo_with_suites(tmp_path),
        allow_skips=True,
        executor=FakeExecutor(output=f"3 passed, 1 {outcome} in 0.30s\n"),
    )
    assert result.status == "infra_failed"
    assert f"1 {outcome}" in result.reason
    assert result.counts is not None and result.counts.passed == 3


def test_run_suite_once_ui_reads_counts_from_the_json_report(tmp_path: Path) -> None:
    executor = FakeExecutor(vitest_report=_vitest_report())
    result = run_invariants.run_suite_once(
        UI, repo_root=_repo_with_suites(tmp_path), executor=executor
    )
    assert result.status == "passed"
    assert result.counts is not None and result.counts.as_dict() == {
        "passed": 5,
        "failed": 0,
        "skipped": 0,
        "errors": 0,
        "xfailed": 0,
        "xpassed": 0,
        "deselected": 0,
        "unrecognized": 0,
        "total": 5,
    }
    assert executor.command[:4] == ["pnpm", "--filter", "web", "exec"]


@pytest.mark.parametrize(
    ("executor", "expected_status", "reason_fragment"),
    [
        (
            FakeExecutor(
                returncode=1,
                vitest_report=_vitest_report(
                    numPassedTests=4, numFailedTests=1, numFailedTestSuites=1, success=False
                ),
            ),
            "product_failed",
            "1 test(s) failed",
        ),
        (
            FakeExecutor(returncode=1, output="No test files found\n"),
            "infra_failed",
            "no JSON report",
        ),
        (
            FakeExecutor(
                returncode=1,
                vitest_report=_vitest_report(numTotalTests=0, numPassedTests=0, success=False),
            ),
            "infra_failed",
            "error(s) outside test bodies",
        ),
        (
            FakeExecutor(vitest_report=_vitest_report(numTotalTests=0, numPassedTests=0)),
            "infra_failed",
            "0 tests collected",
        ),
        (
            FakeExecutor(vitest_report=_vitest_report(numPassedTests=4, numPendingTests=1)),
            "infra_failed",
            "skipped",
        ),
        (
            FakeExecutor(vitest_report=_vitest_report(numTotalTests=6)),
            "infra_failed",
            "1 unrecognized",
        ),
        (FakeExecutor(returncode=1, vitest_report="{truncated"), "infra_failed", "not valid JSON"),
    ],
)
def test_run_suite_once_ui_outcomes(
    tmp_path: Path, executor: FakeExecutor, expected_status: str, reason_fragment: str
) -> None:
    result = run_invariants.run_suite_once(
        UI, repo_root=_repo_with_suites(tmp_path), executor=executor
    )
    assert result.status == expected_status
    assert reason_fragment in result.reason


# ---------------------------------------------------------------------------
# execute
# ---------------------------------------------------------------------------


def test_execute_captures_output_and_exit_code(tmp_path: Path) -> None:
    returncode, output, duration_s, failure = run_invariants.execute(
        [
            sys.executable,
            "-c",
            "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)",
        ],
        cwd=tmp_path,
        env={},
        timeout_s=30.0,
    )
    assert returncode == 3
    assert "out" in output and "err" in output
    assert duration_s > 0
    assert failure is None


def test_execute_reports_timeout(tmp_path: Path) -> None:
    returncode, _output, _duration_s, failure = run_invariants.execute(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=tmp_path,
        env={},
        timeout_s=0.5,
    )
    assert returncode is None
    assert failure == "timed out after 0.5s"


def test_execute_reports_a_command_that_cannot_start(tmp_path: Path) -> None:
    returncode, _output, _duration_s, failure = run_invariants.execute(
        [str(tmp_path / "missing-binary")], cwd=tmp_path, env={}, timeout_s=5.0
    )
    assert returncode is None
    assert failure is not None and failure.startswith("could not start")


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def test_timing_summary_separates_cold_and_warm_runs() -> None:
    summary = run_invariants.timing_summary([9.0, 1.0, 3.0, 2.0, 4.0])
    assert summary == {
        "runs_s": [9.0, 1.0, 3.0, 2.0, 4.0],
        "cold_s": 9.0,
        "warm_p50_s": 2.0,
        "warm_p95_s": 4.0,
        "warm_max_s": 4.0,
        "max_s": 9.0,
    }


def test_timing_summary_single_run_has_no_warm_figures() -> None:
    summary = run_invariants.timing_summary([1.23456])
    assert summary["cold_s"] == 1.235
    assert summary["warm_p50_s"] is None
    assert summary["warm_p95_s"] is None


def _report(suite: object, *statuses: str, duration_s: float = 1.0) -> object:
    runs = [
        run_invariants.RunResult(
            status=status,
            reason=f"reason for {status}",
            duration_s=duration_s,
            returncode=0,
            counts=run_invariants.Counts(passed=2, total=2),
        )
        for status in statuses
    ]
    return run_invariants.SuiteReport(suite=suite, commands=[["cmd"]], runs=runs)


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        (("passed", "passed"), "passed"),
        (("passed", "product_failed"), "product_failed"),
        (("product_failed", "infra_failed", "passed"), "infra_failed"),
        ((), "infra_failed"),
    ],
)
def test_suite_report_status_is_the_worst_repeat(statuses: tuple[str, ...], expected: str) -> None:
    assert _report(DB, *statuses).status == expected


def test_build_report_exit_codes_and_budget() -> None:
    passed = run_invariants.build_report(
        [_report(DB, "passed"), _report(UI, "passed", duration_s=26.0)],
        suite_arg="all",
        selection_source="explicit",
        changed_paths=None,
        wall_s=26.0,
    )
    assert passed["status"] == "passed"
    assert passed["exit_code"] == 0
    assert [suite["within_budget"] for suite in passed["suites"]] == [True, False]

    product = run_invariants.build_report(
        [_report(DB, "passed"), _report(UI, "product_failed")],
        suite_arg="all",
        selection_source="explicit",
        changed_paths=None,
        wall_s=1.0,
    )
    assert (product["status"], product["exit_code"]) == ("product_failed", 1)
    assert product["suites"][1]["reason"] == "reason for product_failed"

    infra = run_invariants.build_report(
        [_report(DB, "infra_failed"), _report(UI, "product_failed")],
        suite_arg="all",
        selection_source="explicit",
        changed_paths=None,
        wall_s=1.0,
    )
    assert (infra["status"], infra["exit_code"]) == ("infra_failed", 2)

    empty = run_invariants.build_report(
        [], suite_arg="auto", selection_source="paths", changed_paths=["README.md"], wall_s=0.0
    )
    assert (empty["status"], empty["exit_code"], empty["changed_path_count"]) == ("passed", 0, 1)
    assert "no suite selected" in run_invariants.format_text_report(empty)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_main_dry_run_json_lists_selected_commands_without_running(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    def fail_run_suites(*_args: object, **_kwargs: object) -> list[object]:
        raise AssertionError("dry run must not execute suites")

    monkeypatch.setattr(run_invariants, "run_suites", fail_run_suites)
    exit_code = run_invariants.main(
        ["--paths", "web/src/hooks/useThing.ts", "--dry-run", "--json"], repo_root=tmp_path
    )
    plan = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert plan["selected_suites"] == ["ui"]
    assert plan["selection_source"] == "paths"
    assert plan["suites"][0]["commands"][0][-1] == "--outputFile=<tmp_json>"


def test_main_dry_run_text_for_all_suites(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert run_invariants.main(["--suite", "all", "--dry-run"], repo_root=tmp_path) == 0
    out = capsys.readouterr().out
    assert "selected suites (explicit): ui, db" in out
    assert "tests/invariants -q --tb=short" in out


def test_main_passes_flags_through_and_returns_the_report_exit_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    seen: dict[str, object] = {}

    def fake_run_suites(names: Sequence[str], **kwargs: object) -> list[object]:
        seen["names"] = list(names)
        seen.update(kwargs)
        return [_report(run_invariants.SUITES[name], "product_failed") for name in names]

    monkeypatch.setattr(run_invariants, "run_suites", fake_run_suites)
    exit_code = run_invariants.main(
        [
            "--suite",
            "all",
            "--no-parallel",
            "--repeats",
            "3",
            "--timeout",
            "12.5",
            "--allow-skips",
            "--json",
        ],
        repo_root=tmp_path,
    )
    report = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert report["status"] == "product_failed"
    assert seen == {
        "names": ["ui", "db"],
        "repeats": 3,
        "parallel": False,
        "repo_root": tmp_path,
        "timeout_s": 12.5,
        "allow_skips": True,
    }


def test_main_defaults(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, object] = {}

    def fake_run_suites(names: Sequence[str], **kwargs: object) -> list[object]:
        seen["names"] = list(names)
        seen.update(kwargs)
        return [_report(DB, "passed")]

    monkeypatch.setattr(run_invariants, "run_suites", fake_run_suites)
    assert run_invariants.main(["--suite", "db"]) == 0
    assert "[db]" in capsys.readouterr().out
    assert seen["names"] == ["db"]
    assert seen["repeats"] == 1
    assert seen["parallel"] is True
    assert seen["timeout_s"] == 60.0
    assert seen["allow_skips"] is False


def test_main_auto_selects_every_suite_when_git_cannot_diff(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    def failing_git(base: str, repo_root: Path) -> list[str]:
        del repo_root
        raise subprocess.CalledProcessError(128, ["git", "diff"], stderr=f"bad revision {base}")

    monkeypatch.setattr(run_invariants, "changed_paths_from_git", failing_git)
    exit_code = run_invariants.main(["--base", "no-such-ref", "--dry-run", "--json"], tmp_path)
    captured = capsys.readouterr()
    plan = json.loads(captured.out)
    assert exit_code == 0
    assert plan["selected_suites"] == ["ui", "db"]
    assert plan["selection_source"] == "git-unavailable"
    assert "bad revision no-such-ref" in captured.err


def test_main_auto_uses_the_git_diff_against_base(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setattr(
        run_invariants, "changed_paths_from_git", lambda _base, _root: ["omnigent/db/utils.py"]
    )
    assert run_invariants.main(["--dry-run", "--json"], tmp_path) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["selected_suites"] == ["db"]
    assert plan["selection_source"] == "git:origin/main"
    assert plan["changed_path_count"] == 1


@pytest.mark.parametrize(
    "argv", [["--repeats", "0"], ["--timeout", "0"], ["--suite", "nope"], ["--paths"]]
)
def test_main_rejects_invalid_arguments(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        run_invariants.main(argv)
    assert excinfo.value.code == 2


# ---------------------------------------------------------------------------
# Multi-lane suites and granular selectors
# ---------------------------------------------------------------------------


def test_run_suite_once_compat_runs_both_lanes_and_sums_counts(tmp_path: Path) -> None:
    executor = RunnerExecutor(
        vitest=FakeExecutor(vitest_report=_vitest_report()),
        pytest=FakeExecutor(output="....\n4 passed in 0.50s\n"),
    )
    result = run_invariants.run_suite_once(
        COMPAT, repo_root=_repo_with_suites(tmp_path), executor=executor
    )
    assert result.status == "passed"
    assert result.counts is not None and result.counts.as_dict() == {
        "passed": 9,
        "failed": 0,
        "skipped": 0,
        "errors": 0,
        "xfailed": 0,
        "xpassed": 0,
        "deselected": 0,
        "unrecognized": 0,
        "total": 9,
    }
    # Lanes run concurrently, so match each command by its runner rather than by call order.
    vitest_command = next(command for command in executor.commands if command[0] == "pnpm")
    pytest_command = next(command for command in executor.commands if command[0] != "pnpm")
    assert vitest_command[:4] == ["pnpm", "--filter", "web", "exec"]
    assert "tests/invariants/test_compat_invariants.py" in pytest_command


def test_run_suite_once_compat_product_failure_outranks_passing_lane(tmp_path: Path) -> None:
    executor = RunnerExecutor(
        vitest=FakeExecutor(
            returncode=1,
            vitest_report=_vitest_report(
                numPassedTests=4, numFailedTests=1, numFailedTestSuites=1, success=False
            ),
        ),
        pytest=FakeExecutor(output="3 passed in 0.10s\n"),
    )
    result = run_invariants.run_suite_once(
        COMPAT, repo_root=_repo_with_suites(tmp_path), executor=executor
    )
    assert result.status == "product_failed"
    assert "vitest web/src/invariants/compatAndPartialData" in result.reason
    assert result.counts is not None and result.counts.failed == 1


def test_run_suite_once_infra_lane_outranks_product_failure(tmp_path: Path) -> None:
    executor = RunnerExecutor(
        vitest=FakeExecutor(
            returncode=1,
            vitest_report=_vitest_report(numPassedTests=4, numFailedTests=1, success=False),
        ),
        pytest=FakeExecutor(returncode=3, output="INTERNALERROR> boom\n"),
    )
    result = run_invariants.run_suite_once(
        PARSER, repo_root=_repo_with_suites(tmp_path), executor=executor
    )
    assert result.status == "infra_failed"
    assert "no pytest summary line" in result.reason
    assert "1 test(s) failed" in result.reason


def test_run_suite_once_parser_skips_fail_the_whole_slice(tmp_path: Path) -> None:
    executor = RunnerExecutor(
        vitest=FakeExecutor(vitest_report=_vitest_report()),
        pytest=FakeExecutor(output="2 passed, 1 skipped in 0.10s\n"),
    )
    result = run_invariants.run_suite_once(
        PARSER, repo_root=_repo_with_suites(tmp_path), executor=executor
    )
    assert result.status == "infra_failed"
    assert "skipped" in result.reason


def test_run_suite_once_missing_granular_file_is_infra_failure(tmp_path: Path) -> None:
    (tmp_path / "tests" / "invariants").mkdir(parents=True)
    executor = RunnerExecutor(vitest=FakeExecutor(), pytest=FakeExecutor())
    result = run_invariants.run_suite_once(COMPAT, repo_root=tmp_path, executor=executor)
    assert result.status == "infra_failed"
    assert "tests/invariants/test_compat_invariants.py is missing" in result.reason
    assert executor.commands == []


def test_run_suite_once_ui_keeps_its_single_lane_reason(tmp_path: Path) -> None:
    result = run_invariants.run_suite_once(
        UI,
        repo_root=_repo_with_suites(tmp_path),
        executor=FakeExecutor(vitest_report=_vitest_report()),
    )
    assert result.status == "passed"
    assert result.reason == "5 passed"


def test_main_granular_suite_dry_run_lists_only_that_slice(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert (
        run_invariants.main(["--suite", "compat", "--dry-run", "--json"], repo_root=tmp_path) == 0
    )
    plan = json.loads(capsys.readouterr().out)
    assert plan["selected_suites"] == ["compat"]
    assert plan["suites"][0]["targets"] == [
        "tests/invariants/test_compat_invariants.py",
        "web/src/invariants/compatAndPartialData.invariant.test.ts",
    ]


def test_main_parser_suite_runs_only_parser_lanes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: dict[str, object] = {}

    def fake_run_suites(names: Sequence[str], **kwargs: object) -> list[object]:
        seen["names"] = list(names)
        return [_report(run_invariants.SUITES[name], "passed") for name in names]

    monkeypatch.setattr(run_invariants, "run_suites", fake_run_suites)
    assert run_invariants.main(["--suite", "parser"], repo_root=tmp_path) == 0
    assert seen["names"] == ["parser"]


def test_main_all_runs_each_primary_suite_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: dict[str, object] = {}

    def fake_run_suites(names: Sequence[str], **kwargs: object) -> list[object]:
        seen["names"] = list(names)
        return [_report(run_invariants.SUITES[name], "passed") for name in names]

    monkeypatch.setattr(run_invariants, "run_suites", fake_run_suites)
    assert run_invariants.main(["--suite", "all"], repo_root=tmp_path) == 0
    assert seen["names"] == ["ui", "db"]


def test_main_auto_on_compat_file_selects_primary_suite_without_slice(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert (
        run_invariants.main(
            ["--paths", "tests/invariants/test_compat_invariants.py", "--dry-run", "--json"],
            repo_root=tmp_path,
        )
        == 0
    )
    plan = json.loads(capsys.readouterr().out)
    assert plan["selected_suites"] == ["db"]
