"""Genie's workspace methods through a real ``genie app-server`` process (a scripted fake)."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from omnigent.onboarding.genie_app_server import (
    GenieAccessSelection,
    GenieAppServer,
    GenieAppServerError,
    GenieMethodsUnsupported,
    GenieProfile,
    GenieSignIn,
    GenieStartupCheck,
    genie_cli_version,
    genie_version_predates_workspace_methods,
)

_FAKE = Path(__file__).with_name("fake_genie_app_server.py")

Scenario = Callable[[dict[str, Any]], tuple[str, Path]]


@pytest.fixture
def fake_genie(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scenario:
    """Return a function that scripts the fake and gives its binary and request log."""

    def _script(scenario: dict[str, Any]) -> tuple[str, Path]:
        scenario_path = tmp_path / "scenario.json"
        scenario_path.write_text(json.dumps(scenario))
        log = tmp_path / "requests.jsonl"
        binary = tmp_path / "genie"
        binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{_FAKE}" "$@"\n')
        binary.chmod(0o755)
        monkeypatch.setenv("FAKE_GENIE_SCENARIO", str(scenario_path))
        monkeypatch.setenv("FAKE_GENIE_LOG", str(log))
        return str(binary), log

    return _script


def _genie_calls(log: Path) -> list[dict[str, Any]]:
    """Return the Genie requests the fake received after ``initialize``, in order."""
    messages = [json.loads(line) for line in log.read_text().splitlines()]
    return [
        {"method": message["method"], "params": message.get("params")}
        for message in messages
        if "id" in message and message["method"] != "initialize"
    ]


async def test_lists_profiles(fake_genie: Scenario) -> None:
    """Profiles keep Genie's sign-in commands; entries without a name or host are dropped."""
    binary, log = fake_genie(
        {
            "replies": {
                "account/databricks/discover": {
                    "result": {
                        "profiles": [
                            {
                                "name": "work",
                                "host": "https://workspace.example.com",
                                "workspaceId": "123",
                                "loginCommand": "databricks auth login --profile work",
                            },
                            {"name": "no-host"},
                            "garbage",
                        ],
                        "loginCommand": "databricks auth login",
                    }
                }
            }
        }
    )

    async with GenieAppServer.open(binary) as genie:
        profiles = await genie.list_profiles()

    assert profiles.profiles == (
        GenieProfile(
            "work",
            "https://workspace.example.com",
            "123",
            "databricks auth login --profile work",
        ),
    )
    assert profiles.login_command == "databricks auth login"
    assert _genie_calls(log) == [{"method": "account/databricks/discover", "params": {}}]


async def test_reads_the_startup_check(fake_genie: Scenario) -> None:
    """A blocked access workspace comes back with Genie's own reason."""
    binary, _log = fake_genie(
        {
            "replies": {
                "account/databricks/runStartupCheck": {
                    "result": {
                        "status": "blocked",
                        "text": "Genie Code CLI is not available for this workspace.",
                        "providerConfigured": True,
                        "accessProfile": "work",
                    }
                }
            }
        }
    )

    async with GenieAppServer.open(binary) as genie:
        check = await genie.startup_check()

    assert check == GenieStartupCheck(
        "blocked", True, "work", "Genie Code CLI is not available for this workspace.", None
    )


@pytest.mark.parametrize(
    ("reported", "expected"),
    [(True, True), (False, False), (None, None)],
    ids=["approve-for-me-available", "approve-for-me-unavailable", "unset"],
)
async def test_reads_whether_approve_for_me_is_available(
    fake_genie: Scenario, reported: bool | None, expected: bool | None
) -> None:
    """Approve for me's availability comes from the check; an app-server without it gives None."""
    result: dict[str, object] = {"status": "available", "providerConfigured": True}
    if reported is not None:
        result["autoReviewAvailable"] = reported
    binary, _log = fake_genie(
        {"replies": {"account/databricks/runStartupCheck": {"result": result}}}
    )

    async with GenieAppServer.open(binary) as genie:
        check = await genie.startup_check()

    assert check.auto_review_available is expected


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            {"outcome": "selected", "serverRestartNeeded": True},
            GenieAccessSelection("selected"),
        ),
        (
            {"outcome": "signInRequired", "message": "Sign in to work first."},
            GenieAccessSelection("signInRequired", "Sign in to work first."),
        ),
        (
            {"outcome": "rejected", "message": "This workspace does not serve Genie."},
            GenieAccessSelection("rejected", "This workspace does not serve Genie."),
        ),
    ],
    ids=["selected", "sign-in-required", "rejected"],
)
async def test_selects_an_access_profile(
    fake_genie: Scenario, reply: dict[str, object], expected: GenieAccessSelection
) -> None:
    """Each of Genie's outcomes for choosing a workspace reaches the caller."""
    binary, log = fake_genie({"replies": {"account/databricks/setup": {"result": reply}}})

    async with GenieAppServer.open(binary) as genie:
        selection = await genie.select_access_profile("work")

    assert selection == expected
    assert _genie_calls(log) == [
        {"method": "account/databricks/setup", "params": {"profile": "work"}}
    ]


@pytest.mark.parametrize(
    "error",
    [
        # Genie 0.5.1 and older, which Codex's request enum refuses.
        {
            "code": -32600,
            "message": "Invalid request: unknown variant `account/databricks/discover`",
        },
        {"code": -32601, "message": "method not found"},
    ],
    ids=["unknown-variant", "method-not-found"],
)
async def test_an_older_genie_is_unsupported(
    fake_genie: Scenario, error: dict[str, object]
) -> None:
    """Callers fall back to the terminal steps when Genie lacks the method."""
    binary, _log = fake_genie({"call_error": error})

    async with GenieAppServer.open(binary) as genie:
        with pytest.raises(GenieMethodsUnsupported):
            await genie.list_profiles()


async def test_keeps_genies_error_text(fake_genie: Scenario) -> None:
    """Any other error carries Genie's own message."""
    binary, _log = fake_genie(
        {
            "replies": {
                "account/databricks/setup": {
                    "error": {"code": -32602, "message": "unknown profile 'gone'"}
                }
            }
        }
    )

    async with GenieAppServer.open(binary) as genie:
        with pytest.raises(GenieAppServerError, match="unknown profile 'gone'"):
            await genie.select_access_profile("gone")


async def test_reports_why_genie_exited_before_answering(fake_genie: Scenario) -> None:
    """A Genie that exits at startup is reported with the last line it printed."""
    binary, _log = fake_genie(
        {"exit_before_initialize": "Error\nGenie Code CLI is not available for this workspace."}
    )

    with pytest.raises(
        GenieAppServerError, match=r"^Genie Code CLI is not available for this workspace\.$"
    ):
        async with GenieAppServer.open(binary):
            pass


@pytest.mark.parametrize(
    ("kwargs", "params", "login", "expected"),
    [
        (
            {},
            {"profile": "work"},
            {},
            GenieSignIn("completed", None, "work"),
        ),
        (
            {"host": "https://workspace.example.com"},
            {"profile": "workspace", "host": "https://workspace.example.com"},
            {},
            GenieSignIn("completed", None, "workspace"),
        ),
        (
            {},
            {"profile": "work"},
            {"success": False, "error": "the browser was closed"},
            GenieSignIn("failed", "the browser was closed", "work"),
        ),
    ],
    ids=["profile", "new-workspace", "failed"],
)
async def test_signs_in_and_waits_for_the_end(
    fake_genie: Scenario,
    kwargs: dict[str, str],
    params: dict[str, str],
    login: dict[str, object],
    expected: GenieSignIn,
) -> None:
    """A sign-in names the profile it sends; the outcome carries that name, not Genie's answer."""
    binary, log = fake_genie({"login": login})
    profile = params["profile"]

    async with GenieAppServer.open(binary) as genie:
        outcome = await genie.sign_in(profile, host=kwargs.get("host"))

    assert outcome == expected
    assert _genie_calls(log) == [{"method": "account/databricks/login/start", "params": params}]


async def test_browser_none_is_a_sign_in_that_needs_the_command(fake_genie: Scenario) -> None:
    """Genie refuses a browser sign-in under BROWSER=none; that is its own outcome."""
    binary, _log = fake_genie({"login": {"browser_disabled": True}})

    async with GenieAppServer.open(binary) as genie:
        outcome = await genie.sign_in("work")

    assert outcome.status == "browserDisabled"
    assert "BROWSER=none" in (outcome.message or "")
    assert outcome.profile == "work"


async def test_a_sign_in_that_runs_too_long_is_cancelled(fake_genie: Scenario) -> None:
    """Running out of time cancels the browser sign-in on the host."""
    binary, log = fake_genie({"login": {"hold": True}})

    async with GenieAppServer.open(binary) as genie:
        outcome = await genie.sign_in("work", timeout_s=0.2)

    assert outcome == GenieSignIn("timedOut", "The sign-in did not finish in time.", "work")
    assert _genie_calls(log) == [
        {"method": "account/databricks/login/start", "params": {"profile": "work"}},
        {"method": "account/login/cancel", "params": {"loginId": "login-1"}},
    ]


@pytest.mark.parametrize(
    ("version", "predates"),
    [
        ("0.5.1", True),
        ("0.4.9", True),
        ("0.5.2", True),
        ("0.6.0", False),
        ("0.0.0", False),
        (None, False),
    ],
    ids=["0.5.1", "0.4.9", "0.5.2", "0.6.0", "dev-build", "unknown"],
)
def test_a_release_before_the_workspace_methods_predates_them(
    version: str | None, predates: bool
) -> None:
    """0.5.1 is refused on the Genie page; a dev build or unknown version is asked instead."""
    assert genie_version_predates_workspace_methods(version) is predates


async def test_reads_the_version_genie_reports(tmp_path: Path) -> None:
    """``genie --version`` answers the version without starting an app-server."""
    binary = tmp_path / "genie"
    binary.write_text("#!/bin/sh\necho 'genie 0.5.1'\n")
    binary.chmod(0o755)

    assert await genie_cli_version(str(binary)) == "0.5.1"


async def test_a_missing_genie_has_no_version() -> None:
    """A Genie that isn't installed has no version to report."""
    assert await genie_cli_version("/nonexistent/genie-for-test") is None


async def test_a_cancelled_sign_in_is_cancelled_not_failed(fake_genie: Scenario) -> None:
    """Genie reports a cancelled login as a failure; the client names it cancelled."""
    binary, _log = fake_genie({"login": {"hold": True}})

    async with GenieAppServer.open(binary) as genie:
        sign_in = asyncio.create_task(genie.sign_in("work"))
        for _ in range(500):
            if genie._login_id is not None:
                break
            await asyncio.sleep(0.01)
        await genie.cancel_sign_in()
        outcome = await asyncio.wait_for(sign_in, timeout=5)

    assert outcome.status == "cancelled"


async def test_a_genie_that_does_not_answer_in_time_is_a_refusal_with_a_reason(
    fake_genie: Scenario,
) -> None:
    """A request Genie never answers ends as an error the caller can show, not a bare timeout."""
    binary, _log = fake_genie({})

    async with GenieAppServer.open(binary) as genie:

        async def never_answers(*_args: object, **_kwargs: object) -> dict[str, object]:
            raise TimeoutError

        genie._session.request = never_answers  # type: ignore[method-assign]
        with pytest.raises(GenieAppServerError, match="did not answer"):
            await genie.startup_check()


async def test_a_missing_genie_is_reported_as_not_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no Genie to find, opening fails with a reason, not a TypeError."""
    monkeypatch.setattr("omnigent.onboarding.genie_app_server.find_genie_cli", lambda: None)
    with pytest.raises(GenieAppServerError, match="genie is not installed"):
        async with GenieAppServer.open():
            pass


async def test_a_genie_that_cannot_be_run_is_reported_not_raised(tmp_path: Path) -> None:
    """A Genie path without the exec bit is a "did not start" refusal, not a crash."""
    binary = tmp_path / "genie"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o644)

    with pytest.raises(GenieAppServerError):
        async with GenieAppServer.open(str(binary)):
            pass
