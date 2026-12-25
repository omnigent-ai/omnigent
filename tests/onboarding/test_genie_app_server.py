"""Genie's workspace methods through a real ``genie app-server`` process (a scripted fake)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from omnigent.onboarding import genie_app_server
from omnigent.onboarding.genie_app_server import (
    GenieAccessSelection,
    GenieAppServer,
    GenieAppServerError,
    GenieMethodsUnsupported,
    GenieProfile,
    GenieSignIn,
    GenieStartupCheck,
    find_genie_cli,
    genie_version_predates_workspace_methods,
)
from tests.onboarding.fake_genie import FakeGenie, install_fake_genie

Scenario = Callable[[dict[str, Any]], FakeGenie]


@pytest.fixture
def fake_genie(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scenario:
    """Return a function that scripts the fake ``genie`` and makes it the one Omnigent runs."""
    return lambda scenario: install_fake_genie(tmp_path, monkeypatch, scenario)


async def test_lists_profiles(fake_genie: Scenario) -> None:
    """Profiles keep Genie's sign-in commands; entries without a name or host are dropped."""
    fake = fake_genie(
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

    async with GenieAppServer.open(fake.binary) as genie:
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
    assert fake.calls() == [{"method": "account/databricks/discover", "params": {}}]


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (
            {
                "status": "blocked",
                "text": "Genie Code CLI is not available for this workspace.",
                "providerConfigured": True,
                "accessProfile": "work",
            },
            GenieStartupCheck(
                "blocked",
                True,
                "work",
                "Genie Code CLI is not available for this workspace.",
                None,
            ),
        ),
        (
            {"status": "available", "providerConfigured": True, "autoReviewAvailable": True},
            GenieStartupCheck("available", True, None, None, True),
        ),
        (
            {"status": "available", "providerConfigured": True, "autoReviewAvailable": False},
            GenieStartupCheck("available", True, None, None, False),
        ),
    ],
    ids=["blocked-with-reason", "approve-for-me-available", "approve-for-me-unavailable"],
)
async def test_reads_the_startup_check(
    fake_genie: Scenario, result: dict[str, object], expected: GenieStartupCheck
) -> None:
    """A blocked workspace keeps Genie's reason, and Approve for me's availability is read.

    A check without ``autoReviewAvailable`` (the blocked one) leaves it unknown.
    """
    fake = fake_genie({"replies": {"account/databricks/runStartupCheck": {"result": result}}})

    async with GenieAppServer.open(fake.binary) as genie:
        check = await genie.startup_check()

    assert check == expected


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
    fake = fake_genie({"replies": {"account/databricks/setup": {"result": reply}}})

    async with GenieAppServer.open(fake.binary) as genie:
        selection = await genie.select_access_profile("work")

    assert selection == expected
    assert fake.calls() == [{"method": "account/databricks/setup", "params": {"profile": "work"}}]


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
    fake = fake_genie({"call_error": error})

    async with GenieAppServer.open(fake.binary) as genie:
        with pytest.raises(GenieMethodsUnsupported):
            await genie.list_profiles()


async def test_keeps_genies_error_text(fake_genie: Scenario) -> None:
    """Any other error carries Genie's own message."""
    fake = fake_genie(
        {
            "replies": {
                "account/databricks/setup": {
                    "error": {"code": -32602, "message": "unknown profile 'gone'"}
                }
            }
        }
    )

    async with GenieAppServer.open(fake.binary) as genie:
        with pytest.raises(GenieAppServerError, match="unknown profile 'gone'"):
            await genie.select_access_profile("gone")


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
    fake = fake_genie({"login": login})
    profile = params["profile"]

    async with GenieAppServer.open(fake.binary) as genie:
        outcome = await genie.sign_in(profile, host=kwargs.get("host"))

    assert outcome == expected
    assert fake.calls() == [{"method": "account/databricks/login/start", "params": params}]


async def test_browser_none_is_a_sign_in_that_needs_the_command(fake_genie: Scenario) -> None:
    """Genie refuses a browser sign-in under BROWSER=none; that is its own outcome."""
    fake = fake_genie({"login": {"browser_disabled": True}})

    async with GenieAppServer.open(fake.binary) as genie:
        outcome = await genie.sign_in("work")

    assert outcome.status == "browserDisabled"
    assert "BROWSER=none" in (outcome.message or "")
    assert outcome.profile == "work"


async def test_a_sign_in_that_runs_too_long_is_cancelled(fake_genie: Scenario) -> None:
    """Running out of time cancels the browser sign-in on the host."""
    fake = fake_genie({"login": {"hold": True}})

    async with GenieAppServer.open(fake.binary) as genie:
        outcome = await genie.sign_in("work", timeout_s=0.2)

    assert outcome == GenieSignIn("timedOut", "The sign-in did not finish in time.", "work")
    assert fake.calls() == [
        {"method": "account/databricks/login/start", "params": {"profile": "work"}},
        {"method": "account/login/cancel", "params": {"loginId": "login-1"}},
    ]


@pytest.mark.parametrize(
    ("version", "predates"),
    [("0.5.2", True), ("0.6.0", False), ("0.0.0", False), (None, False)],
    ids=["last-release-without", "first-release-with", "dev-build", "unknown"],
)
def test_a_release_before_the_workspace_methods_predates_them(
    version: str | None, predates: bool
) -> None:
    """Releases before 0.6.0 are refused; a dev build or unknown version is asked instead."""
    assert genie_version_predates_workspace_methods(version) is predates


async def test_a_cancelled_sign_in_is_cancelled_not_failed(fake_genie: Scenario) -> None:
    """Genie reports a cancelled login as a failure; the client names it cancelled."""
    fake = fake_genie({"login": {"hold": True}})

    async with GenieAppServer.open(fake.binary) as genie:
        sign_in = asyncio.create_task(genie.sign_in("work"))
        for _ in range(500):
            if genie._login_id is not None:
                break
            await asyncio.sleep(0.01)
        await genie.cancel_sign_in()
        outcome = await asyncio.wait_for(sign_in, timeout=5)

    assert outcome.status == "cancelled"


async def test_a_genie_that_does_not_answer_in_time_is_a_refusal_with_a_reason(
    fake_genie: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request Genie never answers ends as an error the caller can show, not a bare timeout."""
    fake = fake_genie({"no_reply": ["account/databricks/runStartupCheck"]})
    monkeypatch.setattr(genie_app_server, "_CHECK_TIMEOUT_S", 0.3)

    async with GenieAppServer.open(fake.binary) as genie:
        with pytest.raises(
            GenieAppServerError,
            match=r"^Genie did not answer account/databricks/runStartupCheck in time\.$",
        ):
            await genie.startup_check()


def test_finds_genie_through_its_path_override(fake_genie: Scenario) -> None:
    """``OMNIGENT_GENIE_PATH`` names the Genie that setup and sessions run."""
    fake = fake_genie({})

    assert find_genie_cli() == fake.binary


def _no_genie_anywhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave no ``genie`` to find: no override, an empty PATH, no install dirs."""
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.delenv("OMNIGENT_GENIE_PATH", raising=False)
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setattr("omnigent._platform._cli_fallback_dirs", lambda: (empty,))


def _not_executable(tmp_path: Path, _monkeypatch: pytest.MonkeyPatch) -> str:
    """Leave a ``genie`` file that can't be run."""
    binary = tmp_path / "genie"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o644)
    return str(binary)


@pytest.mark.parametrize(
    ("arrange", "reason"),
    [
        (
            lambda tmp_path, monkeypatch: _no_genie_anywhere(tmp_path, monkeypatch),
            r"^genie is not installed$",
        ),
        (_not_executable, r"^/.*/genie is not executable$"),
        (
            lambda tmp_path, monkeypatch: (
                install_fake_genie(
                    tmp_path,
                    monkeypatch,
                    {"exit_before_initialize": "Error\nGenie needs a newer config file."},
                ).binary
            ),
            r"^Genie needs a newer config file\.$",
        ),
    ],
    ids=["not-installed", "not-executable", "exits-before-answering"],
)
async def test_a_genie_that_does_not_start_says_why(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arrange: Callable[[Path, pytest.MonkeyPatch], str | None],
    reason: str,
) -> None:
    """Every way Genie fails to start is a refusal with a reason the menu can show."""
    binary = arrange(tmp_path, monkeypatch)

    with pytest.raises(GenieAppServerError, match=reason):
        async with GenieAppServer.open(binary):
            pass
