"""Setup's Genie sign-in steps: profile naming, ordering, labels, and a cancelled sign-in."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from omnigent.onboarding import genie_setup
from omnigent.onboarding.genie_app_server import GenieAppServer, GenieProfile, GenieSignIn

_FAKE = Path(__file__).with_name("fake_genie_app_server.py")


@pytest.fixture(autouse=True)
def _no_databrickscfg_sections(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep naming tests off the machine's own ``~/.databrickscfg``."""
    monkeypatch.setattr("omnigent.onboarding.databricks_config.list_databricks_profiles", list)


_WORK = GenieProfile("work", "https://work.example.com")
_TEAM = GenieProfile("team", "https://team.example.com")


@pytest.mark.parametrize(
    ("taken", "expected"),
    [
        ([], "my-ws"),
        (["my-ws"], "my-ws-2"),
        (["MY-WS", "my-ws-2"], "my-ws-3"),
    ],
    ids=["free", "taken", "taken-twice-any-case"],
)
def test_a_new_profile_gets_a_free_name_from_the_host(taken: list[str], expected: str) -> None:
    """Genie creates a profile only under a free name, so a taken one gets a number."""
    assert genie_setup.new_profile_name("https://my-ws.example.com", taken) == expected


def test_a_name_held_by_an_unlisted_section_is_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    """Genie lists only usable profiles; an account-level ``[my-ws]`` still has the name."""
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.list_databricks_profiles", lambda: ["my-ws"]
    )
    assert genie_setup.new_profile_name("https://my-ws.example.com", []) == "my-ws-2"


def test_a_host_without_a_dns_label_still_gets_a_valid_name() -> None:
    """A port can't go in a profile name, so ``localhost:8080`` is named ``localhost-8080``."""
    assert genie_setup.new_profile_name("http://localhost:8080", []) == "localhost-8080"


@pytest.mark.parametrize(
    "entered",
    ["https://WORK.example.com/", "https://work.example.com/browse?o=1", "work.example.com"],
)
def test_a_workspace_with_a_profile_reuses_it(entered: str) -> None:
    """The host decides, whatever the case, path or scheme the URL was typed with."""
    assert genie_setup.profile_for_workspace(entered, [_TEAM, _WORK]) == "work"


def test_a_new_workspace_has_no_profile() -> None:
    """A host no profile names has none to reuse."""
    assert genie_setup.profile_for_workspace("https://new.example.com", [_TEAM, _WORK]) is None


def test_profiles_other_harnesses_use_come_first() -> None:
    """Claude's or Codex's Databricks workspace leads; the rest keep Genie's order."""
    other = GenieProfile("other", "https://other.example.com")
    ordered = genie_setup.order_profiles([_WORK, other, _TEAM], {"team": ["Claude"]})
    assert [profile.name for profile in ordered] == ["team", "work", "other"]


def test_a_profile_label_shows_host_profile_and_users() -> None:
    """A row names the host without its scheme, the profile, and the harnesses using it."""
    users = {"team": ["Claude", "Codex"]}
    assert genie_setup.profile_label(_TEAM, users) == (
        "team.example.com · profile team · used by Claude, Codex"
    )
    assert genie_setup.profile_label(_WORK, users) == "work.example.com · profile work"


def test_databricks_profile_users_reads_each_harness_default() -> None:
    """Harnesses whose effective default is a Databricks provider count, by its profile.

    Pi falls back to Claude's default, so it routes through the same workspace.
    """
    config: dict[str, object] = {
        "providers": {
            "databricks": {"kind": "databricks", "profile": "team", "default": "anthropic"},
            # Declared but no harness's default, so no harness uses it.
            "databricks-solo": {"kind": "databricks", "profile": "solo"},
        }
    }
    assert genie_setup.databricks_profile_users(config) == {"team": ["Claude", "Pi"]}


def test_databricks_profile_users_ignores_unreadable_providers() -> None:
    """A malformed providers block hides the hint instead of breaking Genie's sign-in."""
    config: dict[str, object] = {"providers": {"broken": {"kind": "databricks"}}}
    assert genie_setup.databricks_profile_users(config) == {}


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        (
            "https://work.example.com",
            "/opt/genie/databricks auth login --host https://work.example.com --profile 'a b'",
        ),
        (None, "/opt/genie/databricks auth login --profile 'a b'"),
    ],
    ids=["new-profile", "existing-profile"],
)
def test_the_manual_command_adds_host_and_profile(host: str | None, expected: str) -> None:
    """The fallback command creates the same profile the browser sign-in would."""
    command = genie_setup.manual_sign_in_command("/opt/genie/databricks auth login", "a b", host)
    assert command == expected


def _fake_genie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: dict
) -> tuple[str, Path]:
    """Script the fake ``genie app-server``; return its binary and request log."""
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps(scenario))
    log = tmp_path / "requests.jsonl"
    binary = tmp_path / "genie"
    binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{_FAKE}" "$@"\n')
    binary.chmod(0o755)
    monkeypatch.setenv("FAKE_GENIE_SCENARIO", str(scenario_path))
    monkeypatch.setenv("FAKE_GENIE_LOG", str(log))
    return str(binary), log


@pytest.mark.parametrize("wait_for_start", [True, False], ids=["started", "before-start"])
async def test_cancelling_the_wait_cancels_genies_sign_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait_for_start: bool
) -> None:
    """Ctrl-C (a cancelled task) sends Genie's cancel and reads as cancelled, not failed.

    A cancel before Genie answered login/start still reaches Genie once it does.
    """
    binary, log = _fake_genie(tmp_path, monkeypatch, {"login": {"hold": True}})

    async with GenieAppServer.open(binary) as genie:
        waiting = asyncio.ensure_future(
            genie_setup.sign_in_until_cancelled(genie, "new", "https://new.example.com")
        )
        if wait_for_start:
            while "login/start" not in log.read_text():
                await asyncio.sleep(0.01)
        else:
            await asyncio.sleep(0)
        waiting.cancel()
        result = await waiting

    assert result == GenieSignIn("cancelled", None, "new")
    methods = [json.loads(line)["method"] for line in log.read_text().splitlines()]
    assert "account/login/cancel" in methods


def test_a_failed_startup_check_still_keeps_the_chosen_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Genie took the profile; a check that errors afterwards is no reason to report a failure."""
    binary, _log = _fake_genie(
        tmp_path,
        monkeypatch,
        {
            "replies": {
                "account/databricks/setup": {"result": {"outcome": "selected"}},
                "account/databricks/runStartupCheck": {
                    "error": {"code": -32000, "message": "probe failed"}
                },
            }
        },
    )
    monkeypatch.setenv("OMNIGENT_GENIE_PATH", binary)

    selection, check = genie_setup.use_genie_profile("work")

    assert selection.outcome == "selected"
    assert check is None
