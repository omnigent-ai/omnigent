"""Setup's Genie steps: the version gate, profile naming and lookup, ordering, and sign-in."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest

from omnigent.onboarding import databricks_config, genie_setup
from omnigent.onboarding.genie_app_server import GenieAppServer, GenieProfile, GenieSignIn
from tests.onboarding.fake_genie import ctrl_c_once, install_fake_genie

_WORK = GenieProfile("work", "https://work.example.com")
_TEAM = GenieProfile("team", "https://team.example.com")


@pytest.fixture(autouse=True)
def databrickscfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the profile reader at an empty ``.databrickscfg`` under *tmp_path*."""
    path = tmp_path / ".databrickscfg"
    monkeypatch.setattr(databricks_config, "_DATABRICKSCFG_PATH", path)
    return path


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("genie 0.5.1", (True, "0.5.1")),
        ("genie 0.6.0", (False, "0.6.0")),
        (None, (False, None)),
    ],
    ids=["older-release", "first-release-with-requests", "not-installed"],
)
def test_the_installed_genie_is_checked_with_its_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str | None, expected: tuple
) -> None:
    """``genie --version`` decides whether setup can ask Genie, before any app-server starts."""
    fake = install_fake_genie(tmp_path, monkeypatch, {"version": version or ""})
    if version is None:
        monkeypatch.setenv("OMNIGENT_GENIE_PATH", str(tmp_path / "missing" / "genie"))

    assert genie_setup.installed_genie_predates_setup_requests() == expected
    assert fake.methods() == []


def test_ctrl_c_during_the_version_check_stops_genie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``genie --version`` that hangs is not left running when the person presses Ctrl-C."""
    pid_file = tmp_path / "genie.pid"
    binary = tmp_path / "genie"
    # The pid file appears whole, once Genie runs; then Genie hangs.
    write_pid = f'echo $$ > "{pid_file}.tmp" && mv "{pid_file}.tmp" "{pid_file}"'
    binary.write_text(f"#!/bin/sh\n{write_pid}\nexec sleep 30\n")
    binary.chmod(0o755)
    monkeypatch.setenv("OMNIGENT_GENIE_PATH", str(binary))

    with ctrl_c_once(pid_file.exists), pytest.raises(KeyboardInterrupt):
        genie_setup.installed_genie_predates_setup_requests()

    assert _exits(int(pid_file.read_text()))


def _exits(pid: int, timeout_s: float = 5.0) -> bool:
    """Return whether child *pid* exits within *timeout_s*, reaping it if no one has."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            reaped, _status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return True  # already reaped
        if reaped == pid:
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize(
    ("listed", "sections", "url", "expected"),
    [
        ([], "", "https://my-ws.example.com", "my-ws"),
        (["my-ws"], "", "https://my-ws.example.com", "my-ws-2"),
        (["MY-WS", "my-ws-2"], "", "https://my-ws.example.com", "my-ws-3"),
        # Genie lists only workspace profiles it can use; an account-level section keeps its name.
        ([], "[my-ws]\naccount_id = 1234\n", "https://my-ws.example.com", "my-ws-2"),
        # A port can't go in a profile name.
        ([], "", "http://localhost:8080", "localhost-8080"),
    ],
    ids=["free", "listed", "listed-twice-any-case", "unlisted-section", "host-with-port"],
)
def test_a_new_profile_gets_a_free_name_from_the_host(
    databrickscfg: Path, listed: list[str], sections: str, url: str, expected: str
) -> None:
    """Genie creates a profile only under a free, valid name, so a taken one gets a number."""
    databrickscfg.write_text(sections)

    assert genie_setup.new_profile_name(url, listed) == expected


@pytest.mark.parametrize(
    ("entered", "url", "profile"),
    [
        ("https://WORK.example.com/", "https://work.example.com", "work"),
        ("https://work.example.com/browse?o=1", "https://work.example.com", "work"),
        ("work.example.com", "https://work.example.com", "work"),
        ("https://new.example.com", "https://new.example.com", None),
        ("alice:s3cret@work.example.com", "https://work.example.com", "work"),
        ("https://[bad", None, None),
        ("https://", None, None),
        ("my workspace", None, None),
    ],
    ids=[
        "case",
        "path-and-query",
        "no-scheme",
        "new",
        "credentials",
        "malformed",
        "no-host",
        "spaces",
    ],
)
def test_a_typed_workspace_url_finds_its_profile(
    entered: str, url: str | None, profile: str | None
) -> None:
    """The host decides, whatever case, path or scheme the URL was typed with."""
    assert genie_setup.workspace_url_from_input(entered) == url
    if url is not None:
        assert genie_setup.profile_for_workspace(url, [_TEAM, _WORK]) == profile


@pytest.mark.parametrize(
    ("host", "label"),
    [
        ("https://work.example.com/", "work.example.com · profile work"),
        ("https://alice:s3cret@work.example.com", "work.example.com · profile work"),
        ("https://alice:s3cret@[", "[ · profile work"),
    ],
    ids=["plain", "credentials", "malformed-with-credentials"],
)
def test_a_profile_row_shows_its_host_without_credentials(host: str, label: str) -> None:
    """A ``~/.databrickscfg`` host may hold a password or be malformed; neither reaches the row."""
    profile = GenieProfile("work", host)

    assert genie_setup.profile_label(profile, {}) == label
    assert genie_setup.profile_for_workspace("https://new.example.com", [profile]) is None


def test_profiles_other_harnesses_use_come_first() -> None:
    """Claude's or Codex's Databricks workspace leads; the rest keep Genie's order."""
    other = GenieProfile("other", "https://other.example.com")
    ordered = genie_setup.order_profiles([_WORK, other, _TEAM], {"team": ["Claude"]})
    assert [profile.name for profile in ordered] == ["team", "work", "other"]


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


@pytest.mark.parametrize(
    ("when", "login", "expected"),
    [
        ("started", {"hold": True}, GenieSignIn("cancelled", None, "new")),
        ("before-start", {"hold": True}, GenieSignIn("cancelled", None, "new")),
        (
            "started",
            {"hold": True, "finish_on_cancel": True},
            GenieSignIn("completed", None, "new"),
        ),
    ],
    ids=["started", "before-start", "finished-first"],
)
async def test_cancelling_the_wait_cancels_genies_sign_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    when: str,
    login: dict[str, bool],
    expected: GenieSignIn,
) -> None:
    """Ctrl-C (a cancelled task) sends Genie's cancel and reads as cancelled, not failed.

    A cancel before Genie answered login/start still reaches Genie once it does. A
    sign-in that finished before Genie saw the cancel did create the profile.
    """
    fake = install_fake_genie(tmp_path, monkeypatch, {"login": login})

    async with GenieAppServer.open(fake.binary) as genie:
        waiting = asyncio.ensure_future(
            genie_setup.sign_in_until_cancelled(genie, "new", "https://new.example.com")
        )
        if when == "started":
            for _ in range(500):
                if "account/databricks/login/start" in fake.methods():
                    break
                await asyncio.sleep(0.01)
            else:
                pytest.fail("Genie never received login/start")
        else:
            await asyncio.sleep(0)
        waiting.cancel()
        result = await waiting

    assert result == expected
    assert "account/login/cancel" in fake.methods()
    assert fake.profile_names() == (["new"] if expected.status == "completed" else [])


def test_a_failed_startup_check_still_keeps_the_chosen_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Genie took the profile; a check that errors afterwards is no reason to report a failure."""
    install_fake_genie(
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

    selection, check = genie_setup.use_genie_profile("work")

    assert selection.outcome == "selected"
    assert check is None
