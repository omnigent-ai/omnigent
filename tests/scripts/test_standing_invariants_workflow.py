"""Wiring of the ``standing-invariants`` check in ``.github/workflows/standing-invariants.yml``."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/standing-invariants.yml").read_text())
CI_WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
JOB = WORKFLOW["jobs"]["standing-invariants"]
STEPS = {step["name"]: step for step in JOB["steps"]}
RUN_STEP = STEPS["Run standing invariant suites"]
SUMMARY_STEP = STEPS["Summarize suites"]
UPLOAD_STEP = next(
    step for step in JOB["steps"] if step.get("uses", "").startswith("actions/upload-artifact@")
)
REPORT_PATH = "artifacts/standing-invariants.json"

# Load by file path: ``tests/scripts`` shadows the top-level ``scripts`` namespace.
_SPEC = importlib.util.spec_from_file_location(
    "_run_invariants_for_workflow", ROOT / "scripts" / "run_invariants.py"
)
assert _SPEC is not None and _SPEC.loader is not None
run_invariants = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = run_invariants
_SPEC.loader.exec_module(run_invariants)


def _triggers(workflow: dict[Any, Any]) -> dict[str, Any]:
    # PyYAML reads the bare ``on`` key as the boolean True.
    return workflow.get("on", workflow.get(True))


def _summarize(tmp_path: Path, report: dict[str, Any] | None) -> tuple[str, str]:
    """Run the summary step in ``tmp_path``; return the step summary and the log."""
    if report is not None:
        (tmp_path / REPORT_PATH).parent.mkdir(parents=True)
        (tmp_path / REPORT_PATH).write_text(json.dumps(report), encoding="utf-8")
    summary = tmp_path / "step-summary.md"
    completed = subprocess.run(
        ["bash", "-e", "-c", SUMMARY_STEP["run"]],
        cwd=tmp_path,
        env={**os.environ, "GITHUB_STEP_SUMMARY": str(summary)},
        capture_output=True,
        text=True,
        check=True,
    )
    return summary.read_text(encoding="utf-8"), completed.stdout


def test_check_run_is_named_standing_invariants() -> None:
    assert JOB["name"] == "standing-invariants"


def test_runs_every_suite_on_each_pull_request_update() -> None:
    pull_request = _triggers(WORKFLOW)["pull_request"]
    assert set(_triggers(WORKFLOW)) == {"pull_request"}
    assert pull_request["types"] == _triggers(CI_WORKFLOW)["pull_request"]["types"]
    # Path filters would let a PR skip suites that guard the code it changes.
    assert "paths" not in pull_request and "paths-ignore" not in pull_request
    assert "scripts/run_invariants.py --suite all --json" in RUN_STEP["run"]


def test_runs_after_the_security_gate_and_skips_drafts() -> None:
    assert WORKFLOW["jobs"]["gate"]["uses"] == "./.github/workflows/security-gate.yml"
    assert WORKFLOW["permissions"] == {"contents": "read"}
    assert JOB["needs"] == "gate"
    assert JOB["if"] == "${{ !github.event.pull_request.draft }}"


def test_check_conclusion_follows_the_runner_exit_code() -> None:
    assert "continue-on-error" not in JOB
    assert "continue-on-error" not in RUN_STEP
    assert "if" not in RUN_STEP
    assert "||" not in RUN_STEP["run"]
    assert f"> {REPORT_PATH}" in RUN_STEP["run"]


def test_ci_run_never_lets_skipped_tests_pass() -> None:
    assert "--allow-skips" not in RUN_STEP["run"]


def test_report_is_summarized_and_uploaded_even_when_a_suite_fails() -> None:
    assert SUMMARY_STEP["if"] == "always()"
    assert UPLOAD_STEP["if"] == "always()"
    assert UPLOAD_STEP["with"]["path"] == REPORT_PATH
    assert "continue-on-error" not in UPLOAD_STEP


def test_summary_tables_each_suite_and_flags_failures(tmp_path: Path) -> None:
    def suite_report(name: str, run: Any) -> Any:
        report = run_invariants.SuiteReport(suite=run_invariants.SUITES[name], commands=[])
        report.runs.append(run)
        return report

    report = run_invariants.build_report(
        [
            suite_report(
                "ui",
                run_invariants.RunResult(
                    status=run_invariants.STATUS_PASSED,
                    reason="166 passed",
                    duration_s=6.25,
                    returncode=0,
                    counts=run_invariants.Counts(passed=166, total=166),
                ),
            ),
            suite_report(
                "db",
                run_invariants.RunResult(
                    status=run_invariants.STATUS_INFRA_FAILED,
                    reason="no pytest summary line in the tests/invariants output",
                    duration_s=1.5,
                    returncode=4,
                    output_tail="ERROR: usage",
                ),
            ),
        ],
        suite_arg="all",
        selection_source="explicit",
        changed_paths=None,
        wall_s=6.3,
    )

    summary, log = _summarize(tmp_path, report)

    assert "Overall: **infra_failed** in 6.3 s" in summary
    assert "| ui | passed | 166/166 passed, 0 failed, 0 skipped, 0 errors | 6.25 |" in summary
    assert "| db | infra_failed | not counted | 1.5 |" in summary
    assert "::error::db infra_failed: no pytest summary line" in log
    assert "ERROR: usage" in log


def test_summary_fences_the_output_tail_from_workflow_commands(tmp_path: Path) -> None:
    # The tail is printed by the code under test; a `::` line in it must not run as a command.
    tail = "::error file=x.py::injected\n::stop-commands::guess\n::guess::\n::add-mask::y"
    report = run_invariants.build_report(
        [
            run_invariants.SuiteReport(
                suite=run_invariants.SUITES["db"],
                commands=[],
                runs=[
                    run_invariants.RunResult(
                        status=run_invariants.STATUS_PRODUCT_FAILED,
                        reason="1 test(s) failed",
                        duration_s=1.0,
                        returncode=1,
                        output_tail=tail,
                    )
                ],
            )
        ],
        suite_arg="all",
        selection_source="explicit",
        changed_paths=None,
        wall_s=1.0,
    )

    summary, log = _summarize(tmp_path, report)

    lines = log.splitlines()
    stop = next(i for i, line in enumerate(lines) if line.startswith("::stop-commands::"))
    token = lines[stop].removeprefix("::stop-commands::")
    assert len(token) >= 32 and token not in tail
    resume = lines.index(f"::{token}::")
    assert lines[stop + 1 : resume] == tail.splitlines()
    assert lines.index("::error::db product_failed: 1 test(s) failed") < stop
    assert "injected" not in summary


def test_summary_shows_the_outcomes_that_failed_a_suite(tmp_path: Path) -> None:
    counts = run_invariants.Counts(passed=1, xfailed=1, deselected=1, total=3)
    status, reason = run_invariants.classify(counts, 0, allow_skips=False)
    suite = run_invariants.SuiteReport(suite=run_invariants.SUITES["db"], commands=[])
    suite.runs.append(
        run_invariants.RunResult(
            status=status, reason=reason, duration_s=1.0, returncode=0, counts=counts
        )
    )
    report = run_invariants.build_report(
        [suite], suite_arg="all", selection_source="explicit", changed_paths=None, wall_s=1.0
    )

    summary, log = _summarize(tmp_path, report)

    row = (
        "| db | infra_failed | 1/3 passed, 0 failed, 0 skipped, 0 errors, "
        "1 xfailed, 1 deselected |"
    )
    assert row in summary
    assert "::error::db infra_failed: 1 xfailed, 1 deselected: " in log


def test_summary_reports_a_missing_report_without_failing(tmp_path: Path) -> None:
    summary, _ = _summarize(tmp_path, None)

    assert "No readable report" in summary
