"""The ``gh`` call count and the opt-in tally the host logs."""

from __future__ import annotations

import logging
import threading

import pytest

from omnigent.runner import gh_call_tally, github_resource
from omnigent.runner.gh_call_tally import TALLY_ENV, TALLY_LOG_SECONDS, GhCallTally


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (
            ["pr", "view", "7", "-R", "ghe.example.com/o/r", "--json", "title"],
            ("pr view", "ghe.example.com"),
        ),
        (["pr", "view", "--json", "title"], ("pr view", None)),
        (["auth", "status", "--json", "hosts"], ("auth status", None)),
        (["auth", "token", "-h", "GitHub.com"], ("auth token", "github.com")),
        (
            ["api", "--hostname", "ghe.example.com", "graphql", "-f", "query=q"],
            ("api graphql", "ghe.example.com"),
        ),
        (
            ["api", "--hostname", "ghe.example.com", "-X", "POST", "graphql", "--input", "f"],
            ("api graphql", "ghe.example.com"),
        ),
        (
            ["api", "--hostname", "github.com", "--method", "GET", "repos/o/r/pulls"],
            ("api rest", "github.com"),
        ),
        (["api", "repos/o/r/commits/abc/pulls"], ("api rest", None)),
        ([], ("", None)),
    ],
)
def test_gh_command_names_the_command_and_host(
    argv: list[str], expected: tuple[str, str | None]
) -> None:
    assert gh_call_tally.gh_command(argv) == expected


def test_the_count_scope_counts_each_start_by_command_and_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(github_resource, "_run", lambda argv, **_: (0, "", ""))
    with github_resource._gh_call_count_scope() as calls:
        github_resource._gh(["pr", "view", "1", "-R", "ghe.example.com/o/r"], cwd="/root")
        github_resource._gh(["pr", "view", "2", "-R", "ghe.example.com/o/r"], cwd="/root")
        with github_resource.gh_target_host_scope("ghe.example.com"):
            github_resource._gh(["auth", "status", "--json", "hosts"], cwd="/root")
    assert calls.started == 3
    assert calls.by_command == {
        ("pr view", "ghe.example.com"): 2,
        ("auth status", "ghe.example.com"): 1,
    }


def test_the_tally_off_reads_only_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(TALLY_ENV, raising=False)

    def must_not_run(*_: object) -> None:
        raise AssertionError("the tally did work while off")

    monkeypatch.setattr(gh_call_tally, "gh_command", must_not_run)
    monkeypatch.setattr(gh_call_tally, "_caller", must_not_run)
    clock_reads: list[float] = []
    tally = GhCallTally(clock=lambda: clock_reads.append(0.0) or 0.0)
    threads = threading.active_count()

    for _ in range(100):
        tally.record(["pr", "view"], "github.com")

    assert tally.snapshot() == {}
    assert clock_reads == []
    assert threading.active_count() == threads


def _poll_the_pull_request(tally: GhCallTally) -> None:
    tally.record(["pr", "view", "1", "-R", "ghe.example.com/o/r"])


def test_the_tally_on_logs_once_per_window_by_caller(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(TALLY_ENV, "1")
    monkeypatch.setattr(gh_call_tally, "CALLER_MODULES", (__name__,))
    now = [1000.0]
    tally = GhCallTally(clock=lambda: now[0])
    caplog.set_level(logging.INFO, logger=gh_call_tally.__name__)

    _poll_the_pull_request(tally)
    now[0] += TALLY_LOG_SECONDS - 1
    _poll_the_pull_request(tally)
    tally.record(["auth", "status"], "ghe.example.com")
    assert caplog.records == []
    (key,) = [key for key in tally.snapshot() if key[0] == "pr view"]
    assert key[1] == "ghe.example.com"
    assert key[2].startswith("_poll_the_pull_request")

    now[0] += 1
    _poll_the_pull_request(tally)
    (line,) = [record.getMessage() for record in caplog.records]
    assert line.startswith("gh calls: 4 in 300s: 3x pr view @ghe.example.com by _poll_the")
    assert "1x auth status @ghe.example.com" in line
    assert tally.snapshot() == {}


def test_every_gh_start_reaches_the_tally_with_its_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_gh`` hands each start to the tally, naming the step's host when the argv doesn't."""
    tally = GhCallTally(clock=lambda: 0.0)
    monkeypatch.setattr(gh_call_tally, "TALLY", tally)
    monkeypatch.setattr(github_resource, "_run", lambda argv, **_: (0, "", ""))

    monkeypatch.delenv(TALLY_ENV, raising=False)
    github_resource._gh(["pr", "view", "1", "-R", "ghe.example.com/o/r"], cwd="/root")
    assert tally.snapshot() == {}

    monkeypatch.setenv(TALLY_ENV, "1")
    github_resource._gh(["pr", "view", "1", "-R", "ghe.example.com/o/r"], cwd="/root")
    with github_resource.gh_target_host_scope("Other.example.com"):
        github_resource._gh(["auth", "status", "--json", "hosts"], cwd="/root")
    assert {(command, host) for command, host, _caller in tally.snapshot()} == {
        ("pr view", "ghe.example.com"),
        ("auth status", "other.example.com"),
    }
