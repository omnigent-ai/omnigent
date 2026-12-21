"""Tests for Nexus CLI browser-login helpers."""

from __future__ import annotations

import json
import subprocess

import pytest

from omnigent.onboarding import nexus_auth


@pytest.fixture(autouse=True)
def _clear_status_cache() -> None:
    nexus_auth._STATUS_CACHE.clear()


def test_auth_command_is_home_scoped_and_shell_safe() -> None:
    command = nexus_auth.nexus_auth_command(
        executable="/opt/Nexus CLI/nexus",
        home="/tmp/Test Home",
    )

    assert command == ("'/opt/Nexus CLI/nexus' --home '/tmp/Test Home' key export --stored-only")


def test_default_auth_command_follows_the_execution_host() -> None:
    """The configured command runs PATH's nexus in the host's own home."""
    assert nexus_auth.nexus_auth_command() == "nexus key export --stored-only"


def test_login_detected_reads_nexus_status(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps({"auth": {"signedIn": True}}),
            stderr="",
        )

    monkeypatch.setattr(nexus_auth.subprocess, "run", run)

    assert nexus_auth.nexus_login_detected(executable="/usr/bin/nexus", home="/tmp/home")
    assert calls == [["/usr/bin/nexus", "--home", "/tmp/home", "status", "--json"]]
    # The positive verdict is cached, so ambient re-detection stays cheap.
    assert nexus_auth.nexus_login_detected(executable="/usr/bin/nexus", home="/tmp/home")
    assert len(calls) == 1


@pytest.mark.parametrize(
    "returncode,stdout",
    [
        (1, ""),
        (0, "not json"),
        (0, "{}"),
        (0, '{"auth": {"signedIn": false}}'),
    ],
)
def test_login_detected_rejects_unusable_status(
    monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: str
) -> None:
    monkeypatch.setattr(
        nexus_auth.subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, returncode, stdout=stdout),
    )

    assert not nexus_auth.nexus_login_detected(executable="/usr/bin/nexus", home="/tmp/home")


def test_login_short_circuits_when_already_signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nexus_auth, "nexus_login_detected", lambda **kwargs: True)
    monkeypatch.setattr(
        nexus_auth,
        "_run_interactive",
        lambda argv: (_ for _ in ()).throw(AssertionError("login should not run")),
    )

    assert nexus_auth.nexus_login(executable="/usr/bin/nexus", home="/tmp/home")


def test_login_runs_browser_flow_then_rechecks(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(nexus_auth, "nexus_login_detected", lambda **kwargs: False)
    monkeypatch.setattr(nexus_auth, "_run_interactive", calls.append)
    monkeypatch.setattr(nexus_auth, "_query_nexus_signed_in", lambda executable, home: True)

    assert nexus_auth.nexus_login(executable="/usr/bin/nexus", home="/tmp/home")
    assert calls == [["/usr/bin/nexus", "--home", "/tmp/home", "login"]]
