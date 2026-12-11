"""Exercise Polly's workflow cleanup and GitHub output handoff in a real shell."""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.posix_only

_WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/polly-review.yml"
_MARKER = "<!-- POLLY_REVIEW_START -->"
_REVIEW = "## Blocking issues\nNone.\n## Summary\nDone.\n"
_QUOTED_REVIEW = f"## Blocking issues\nDo not strip inline `{_MARKER}` text.\n"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(f"{_MARKER}\n{_REVIEW}", _REVIEW, id="single-review"),
        pytest.param(_REVIEW.rstrip(), _REVIEW.rstrip(), id="no-final-newline"),
        pytest.param("## Review\n" + "é" * 40000, "## Review\n" + "é" * 40000, id="large-review"),
        pytest.param(
            f"{_MARKER}\n## Blocking issues\nPartial draft\n{_MARKER}\n{_REVIEW}",
            _REVIEW,
            id="draft-then-final",
        ),
        pytest.param(f"{_MARKER}\n{_QUOTED_REVIEW}", _QUOTED_REVIEW, id="inline-quote"),
        pytest.param(
            f"{_MARKER}\nPartial draft\n{_MARKER}\n{_QUOTED_REVIEW}",
            _QUOTED_REVIEW,
            id="draft-then-inline-quote",
        ),
        pytest.param(f"Starting review.\n{_REVIEW}", _REVIEW, id="heading-fallback"),
        pytest.param(_QUOTED_REVIEW, _QUOTED_REVIEW, id="heading-with-inline-quote"),
        pytest.param(f"Will emit `{_MARKER}` later.\n", "", id="narration-with-inline-quote"),
        pytest.param("Waiting for results.\n", "", id="narration-only"),
        pytest.param("", "", id="empty"),
        pytest.param(" \n\t", "", id="whitespace-only"),
        pytest.param(f"{_MARKER}\n{_REVIEW}{_MARKER}\n", "", id="empty-final-review"),
        pytest.param(f"{_MARKER}\n \t\n", "", id="whitespace-final-review"),
        pytest.param(_MARKER, "", id="marker-at-eof"),
    ],
)
def test_review_output_preserves_final_review(tmp_path: Path, raw: str, expected: str) -> None:
    workflow = yaml.safe_load(_WORKFLOW.read_text())
    step = next(s for s in workflow["jobs"]["review"]["steps"] if s.get("id") == "polly")
    # Replay the workflow from captured CLI stdout through GITHUB_OUTPUT.
    script = step["run"][step["run"].index('python3 -c "') :]
    output = tmp_path / "polly_output.txt"
    review = tmp_path / "polly_review.txt"
    output.write_text(raw)
    script = script.replace("/tmp/polly_output.txt", str(output))
    script = script.replace("/tmp/polly_review.txt", str(review))
    github_output = tmp_path / "github_output"
    (tmp_path / "python3").symlink_to(sys.executable)
    env = {
        "PATH": f"{tmp_path}{os.pathsep}{os.defpath}",
        "GITHUB_OUTPUT": str(github_output),
    }
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert output.read_text() == raw
    if not expected:
        assert result.returncode != 0
        assert "Polly produced no publishable review" in result.stderr
        assert not github_output.exists()
        assert not review.exists()
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert review.read_text() == expected
    assert github_output.read_text() == "review_ready=true\n"
    publish = next(s for s in workflow["jobs"]["review"]["steps"] if s.get("id") == "publish")
    assert publish["if"] == "steps.polly.outputs.review_ready == 'true'"


@pytest.mark.parametrize(
    ("stderr_log", "at_capacity"),
    [
        pytest.param("Error: Selected model is at capacity.", True, id="at-capacity"),
        pytest.param('inner executor error: {"type": "overloaded_error"}', True, id="overloaded"),
        pytest.param("Traceback: some unrelated crash", False, id="other-failure"),
    ],
)
def test_empty_review_flags_model_capacity(
    tmp_path: Path, stderr_log: str, at_capacity: bool
) -> None:
    """An empty review from a model-capacity failure is flagged; other empties aren't."""
    workflow = yaml.safe_load(_WORKFLOW.read_text())
    step = next(s for s in workflow["jobs"]["review"]["steps"] if s.get("id") == "polly")
    script = step["run"][step["run"].index('python3 -c "') :]
    output = tmp_path / "polly_output.txt"
    review = tmp_path / "polly_review.txt"
    output.write_text("Waiting for results.\n")
    (tmp_path / "polly-stderr.log").write_text(stderr_log)
    script = script.replace("/tmp/polly_output.txt", str(output))
    script = script.replace("/tmp/polly_review.txt", str(review))
    github_output = tmp_path / "github_output"
    (tmp_path / "python3").symlink_to(sys.executable)
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path,
        env={"PATH": f"{tmp_path}{os.pathsep}{os.defpath}", "GITHUB_OUTPUT": str(github_output)},
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode != 0
    assert not review.exists()
    if at_capacity:
        assert "at capacity" in result.stderr
        assert "model_at_capacity=true" in github_output.read_text()
    else:
        assert "Polly produced no publishable review" in result.stderr
        assert not github_output.exists()


@pytest.mark.parametrize("gateway_path", ["", "/serving-endpoints"])
def test_failure_diagnostics_preserves_logs_without_gateway_secrets(
    tmp_path: Path, gateway_path: str
) -> None:
    workflow = yaml.safe_load(_WORKFLOW.read_text())
    step = next(
        s
        for s in workflow["jobs"]["review"]["steps"]
        if s.get("name") == "Prepare Polly diagnostics"
    )
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "runner.log").write_text("request failed: test-api-secret at https://gateway.test")
    (logs / "codex.log").write_text("gateway: https://gateway.test/ai-gateway/codex/v1")
    (logs / "config.yaml").write_text("not a process log")
    (tmp_path / "polly-stderr.log").write_text("stderr: test-api-secret")
    output = tmp_path / "polly_output.txt"
    output.write_text("Waiting for results. https://gateway.test")
    destination = tmp_path / "diagnostics"
    script = step["run"].replace("/tmp/polly_output.txt", str(output))
    script = script.replace("/tmp/polly_review.txt", str(tmp_path / "polly_review.txt"))
    script = script.replace("/tmp/polly-diagnostics", str(destination))
    script = script.replace("/tmp/polly-process-logs", str(logs))
    script = script.replace(
        ".github/scripts/polly-review-summary.py",
        str(_WORKFLOW.parent.parent / "scripts/polly-review-summary.py"),
    )
    script = script.replace(
        "pathlib.Path.home() / '.omnigent' / 'logs'", f"pathlib.Path({str(logs)!r})"
    )
    (tmp_path / "python3").symlink_to(sys.executable)
    result = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.defpath}",
            "LLM_API_KEY": "test-api-secret",
            "GATEWAY_BASE_URL": f"https://gateway.test{gateway_path}",
        },
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (destination / "polly-stderr.log").read_text() == "stderr: [REDACTED]"
    assert (destination / "polly-output.txt").read_text() == "Waiting for results. [REDACTED]"
    assert (destination / "process-logs/runner.log").read_text() == (
        "request failed: [REDACTED] at [REDACTED]"
    )
    assert (destination / "process-logs/codex.log").read_text() == (
        "gateway: [REDACTED]/ai-gateway/codex/v1"
    )
    assert not (destination / "process-logs/config.yaml").exists()
    assert not (destination / "polly-review.txt").exists()


@pytest.mark.parametrize(
    ("failure_step", "scope_suffix"),
    [
        pytest.param(failure_step, scope_suffix, id=f"{scope_id}-{failure_step}")
        for scope_id, scope_suffix in [
            ("plain-prose", ""),
            (
                "malformed-legacy-scope",
                "<!-- POLLY_SCOPE_START -->\n{malformed\n<!-- POLLY_SCOPE_END -->\n",
            ),
            (
                "duplicate-legacy-scope",
                "<!-- POLLY_SCOPE_START -->\n{}\n<!-- POLLY_SCOPE_END --> (see above)\n" * 2,
            ),
        ]
        for failure_step in ["secret-scan", "posting", "timeout", None]
    ]
    + [pytest.param("setup-timeout", "", id="plain-prose-setup-timeout")],
)
def test_review_diagnostics_retain_raw_stdout(
    tmp_path: Path, failure_step: str | None, scope_suffix: str
) -> None:
    timeout_command = shutil.which("timeout") or shutil.which("gtimeout")
    if timeout_command is None:
        pytest.skip("The Ubuntu workflow requires GNU timeout.")
    (tmp_path / "timeout").symlink_to(timeout_command)
    workflow = yaml.safe_load(_WORKFLOW.read_text())
    steps = {step["name"]: step for step in workflow["jobs"]["review"]["steps"]}
    review = _REVIEW + scope_suffix
    if failure_step == "secret-scan":
        review += "é" * 35000 + "\ntest-api-secret\n"
    raw = f"Starting review: test-api-secret at https://gateway.test\n{_MARKER}\n{review}"
    (tmp_path / "stdout.txt").write_text(raw)
    (tmp_path / "review_prompt.txt").write_text("Synthetic review; no model calls.")
    (tmp_path / "python3").symlink_to(sys.executable)
    commands = {
        "uv": (
            'printf "%s" "$OMNIGENT_HEADLESS_TIMEOUT_S" > headless-timeout.txt\n'
            'mkdir -p "$POLLY_TEST_PROCESS_LOGS/runner"\n'
            'echo "process: test-api-secret" > "$POLLY_TEST_PROCESS_LOGS/runner/run.log"\n'
            'cat "$POLLY_TEST_STDOUT"\necho "stderr: test-api-secret" >&2\n'
        ),
        "gh": 'echo "Forced posting failure" >&2\nexit 42\n' if failure_step else "exit 0\n",
    }
    if failure_step == "timeout":
        commands["uv"] += (
            "trap 'echo cleaned > cleanup-marker; exit 130' INT\nwhile :; do sleep 1; done\n"
        )
    for name, command in commands.items():
        executable = tmp_path / name
        executable.write_text("#!/bin/sh\n" + command)
        executable.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}{os.pathsep}{os.defpath}",
        "POLLY_TEST_STDOUT": str(tmp_path / "stdout.txt"),
        "POLLY_TEST_PROCESS_LOGS": str(tmp_path / "polly-process-logs"),
        "GITHUB_ENV": str(tmp_path / "github_env"),
        "GITHUB_OUTPUT": str(tmp_path / "github_output"),
        "OMNIGENT_POLLY_HARNESS": "unused",
        "OMNIGENT_POLLY_MODEL": "unused",
        "LLM_API_KEY": "test-api-secret",
        "GATEWAY_BASE_URL": "https://gateway.test",
        "PR_NUMBER": "1",
        "REPO": "test/repo",
        "HEAD_SHA": "test-sha",
        "RUN_URL": "https://example.test/run",
        "GITHUB_RUN_ID": "10",
        "GITHUB_RUN_ATTEMPT": "1",
    }

    def run_step(name: str) -> subprocess.CompletedProcess[str]:
        script = steps[name]["run"].replace("/tmp/", str(tmp_path) + "/")
        script = script.replace(
            ".github/scripts/polly-review-summary.py",
            str(_WORKFLOW.parent.parent / "scripts/polly-review-summary.py"),
        )
        script = script.replace(
            "pathlib.Path.home() / '.omnigent' / 'logs'",
            f"pathlib.Path({str(tmp_path / 'logs')!r})",
        )
        return subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", script],
            cwd=tmp_path,
            env=env,
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )

    assert run_step("Set review deadline").returncode == 0
    env.update(line.split("=", 1) for line in (tmp_path / "github_env").read_text().splitlines())
    remaining = int(env["POLLY_REVIEW_DEADLINE"]) - int(time.time())
    assert 0 < remaining < workflow["jobs"]["review"]["timeout-minutes"] * 60
    if failure_step == "timeout":
        env["POLLY_REVIEW_DEADLINE"] = str(int(time.time()) + 2)
    elif failure_step == "setup-timeout":
        env["POLLY_REVIEW_DEADLINE"] = str(int(time.time()) - 1)
    before_review = int(time.time())
    result = run_step("Run Polly review")
    after_review = int(time.time())
    if failure_step == "setup-timeout":
        assert result.returncode == 124, result.stdout + result.stderr
        assert "time budget was exhausted during setup" in result.stdout
        assert not (tmp_path / "headless-timeout.txt").exists()
        assert not (tmp_path / "github_output").exists()
        assert not (tmp_path / "polly_review.txt").exists()
        return
    headless_timeout = float((tmp_path / "headless-timeout.txt").read_text())
    deadline = int(env["POLLY_REVIEW_DEADLINE"])
    assert 0 < headless_timeout <= deadline - before_review
    assert deadline - after_review <= headless_timeout
    if failure_step != "timeout":
        assert headless_timeout > 1800
    if failure_step == "timeout":
        assert result.returncode == 124, result.stdout + result.stderr
        assert "no review was published" in result.stdout
        assert (tmp_path / "cleanup-marker").exists()
        assert not (tmp_path / "github_output").exists()
        assert not (tmp_path / "polly_review.txt").exists()
        assert run_step("Prepare Polly diagnostics").returncode == 0
        diagnostics = tmp_path / "polly-diagnostics"
        assert _REVIEW in (diagnostics / "polly-output.txt").read_text()
        assert "timed out or was killed" in (diagnostics / "polly-stderr.log").read_text()
        assert (diagnostics / "process-logs/runner/run.log").read_text() == "process: [REDACTED]\n"
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "github_output").read_text() == "review_ready=true\n"
    result = run_step("Scan review output for secrets before posting")
    if failure_step == "secret-scan":
        assert result.returncode != 0
        assert "Review output contains LLM_API_KEY" in result.stdout
        assert not (tmp_path / "comment.md").exists()
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        result = run_step("Post review comment")
        assert result.returncode == (42 if failure_step else 0)
        if failure_step:
            assert "Forced posting failure" in result.stderr
        assert (tmp_path / "polly-completed-sha.txt").exists() is not bool(failure_step)
        if not failure_step:
            assert (tmp_path / "polly-completed-sha.txt").read_text().strip() == "test-sha"
            assert "<!-- polly-review-run:10-1 -->" in (tmp_path / "comment.md").read_text()
        assert review in (tmp_path / "comment.md").read_text()
        assert "Starting review" not in (tmp_path / "comment.md").read_text()
    result = run_step("Prepare Polly diagnostics")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "polly_output.txt").read_text() == raw
    assert (tmp_path / "polly_review.txt").read_text() == review
    diagnostic_dir = tmp_path / "polly-diagnostics"
    assert (diagnostic_dir / "polly-output.txt").read_text() == raw.replace(
        "test-api-secret", "[REDACTED]"
    ).replace("https://gateway.test", "[REDACTED]")
    assert (diagnostic_dir / "polly-review.txt").read_text() == review.replace(
        "test-api-secret", "[REDACTED]"
    )
    assert (diagnostic_dir / "polly-stderr.log").read_text() == "stderr: [REDACTED]\n"
    assert (diagnostic_dir / "process-logs/runner/run.log").read_text() == "process: [REDACTED]\n"
