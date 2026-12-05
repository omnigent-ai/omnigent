"""Pi's extension config keeps the runner binding token only where it is the sole login."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnigent.harnesses.pi_native.bridge import config_path, refresh_config_auth_headers
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, SESSION_CREDENTIAL_HEADER
from omnigent.runner.native import orchestration
from omnigent.runner.session_credentials import (
    binding_token_header_drop,
    forget_session_credential,
    harness_needs_binding_token,
    harness_server_headers,
    remember_session_credential,
    watch_session_credential,
)

_SESSION_ID = "pi-session-binding-canary"
_SERVER_URL = "https://workspace.example.test/omnigent"


@pytest.fixture(autouse=True)
def _forget_credential() -> None:
    """Drop the session credential so tests do not share state."""
    forget_session_credential(_SESSION_ID)
    yield
    forget_session_credential(_SESSION_ID)


def _write_config(bridge_dir: Path, auth_headers: dict[str, str]) -> None:
    """Write a minimal extension config with the given ``authHeaders``.

    :param bridge_dir: The bridge directory to write into.
    :param auth_headers: The launch-time headers.
    """
    bridge_dir.mkdir(parents=True, exist_ok=True)
    config_path(bridge_dir).write_text(
        json.dumps({"serverUrl": _SERVER_URL, "authHeaders": auth_headers}), encoding="utf-8"
    )


def test_a_bearer_and_a_session_credential_retire_the_binding_token() -> None:
    """With both, the config stops carrying the token, and the credential replaces it."""
    remember_session_credential(_SESSION_ID, "credential-canary")

    assert binding_token_header_drop(bearer_token="bearer", session_id=_SESSION_ID) == (
        RUNNER_TUNNEL_TOKEN_HEADER,
    )
    assert harness_needs_binding_token(bearer_token="bearer", session_id=_SESSION_ID) is False


def test_a_guest_without_a_bearer_keeps_the_binding_token() -> None:
    """A guest-on-shared-host runner's token is the extension's only login."""
    remember_session_credential(_SESSION_ID, "credential-canary")

    assert binding_token_header_drop(bearer_token=None, session_id=_SESSION_ID) == ()
    assert harness_needs_binding_token(bearer_token=None, session_id=_SESSION_ID) is True


def test_a_bearer_without_a_credential_keeps_the_binding_token() -> None:
    """An older server sends no credential, so the token is still the runner's proof."""
    assert binding_token_header_drop(bearer_token="bearer", session_id=_SESSION_ID) == ()


def test_launch_headers_carry_the_credential_and_no_binding_token(tmp_path: Path) -> None:
    """With bearer and credential, the headers written at launch hold the credential only.

    :param tmp_path: Pytest temp dir for the bridge.
    """
    remember_session_credential(_SESSION_ID, "credential-canary")
    headers = harness_server_headers(_SERVER_URL, bearer_token="bearer", session_id=_SESSION_ID)
    if harness_needs_binding_token(bearer_token="bearer", session_id=_SESSION_ID):
        headers[RUNNER_TUNNEL_TOKEN_HEADER] = "binding-canary"
    _write_config(tmp_path / "bridge", headers)

    stored = json.loads(config_path(tmp_path / "bridge").read_text(encoding="utf-8"))[
        "authHeaders"
    ]
    assert stored[SESSION_CREDENTIAL_HEADER] == "credential-canary"
    assert RUNNER_TUNNEL_TOKEN_HEADER not in stored


def test_a_refresh_drops_a_token_written_before_the_credential_arrived(tmp_path: Path) -> None:
    """A merge must not keep a binding token that launch wrote before the credential was known.

    :param tmp_path: Pytest temp dir for the bridge.
    """
    bridge_dir = tmp_path / "bridge"
    _write_config(
        bridge_dir,
        {
            "Authorization": "Bearer old",
            RUNNER_TUNNEL_TOKEN_HEADER: "binding-canary",
            SESSION_CREDENTIAL_HEADER: "credential-canary",
        },
    )
    remember_session_credential(_SESSION_ID, "credential-canary")

    changed = refresh_config_auth_headers(
        bridge_dir,
        harness_server_headers(_SERVER_URL, bearer_token="fresh", session_id=_SESSION_ID),
        drop_names=binding_token_header_drop(bearer_token="fresh", session_id=_SESSION_ID),
    )

    stored = json.loads(config_path(bridge_dir).read_text(encoding="utf-8"))["authHeaders"]
    assert changed is True
    assert RUNNER_TUNNEL_TOKEN_HEADER not in stored
    assert stored[SESSION_CREDENTIAL_HEADER] == "credential-canary"
    assert stored["Authorization"] == "Bearer fresh"


def test_a_guest_refresh_keeps_the_binding_token(tmp_path: Path) -> None:
    """Without a bearer, the refresh leaves the token in place.

    :param tmp_path: Pytest temp dir for the bridge.
    """
    bridge_dir = tmp_path / "bridge"
    _write_config(bridge_dir, {RUNNER_TUNNEL_TOKEN_HEADER: "binding-canary"})

    refresh_config_auth_headers(
        bridge_dir,
        {RUNNER_TUNNEL_TOKEN_HEADER: "binding-canary"},
        drop_names=binding_token_header_drop(bearer_token=None, session_id=_SESSION_ID),
    )

    stored = json.loads(config_path(bridge_dir).read_text(encoding="utf-8"))["authHeaders"]
    assert stored[RUNNER_TUNNEL_TOKEN_HEADER] == "binding-canary"


def test_a_first_credential_retires_the_launch_token_at_once(tmp_path: Path) -> None:
    """When the credential arrives after launch, Pi's watched config drops the token then,
    not at the next bearer refresh.

    :param tmp_path: Pytest temp dir for the bridge.
    """
    bridge_dir = tmp_path / "bridge"
    _write_config(
        bridge_dir,
        {"Authorization": "Bearer person", RUNNER_TUNNEL_TOKEN_HEADER: "binding-canary"},
    )
    watch_session_credential(
        _SESSION_ID,
        "pi-config",
        orchestration._pi_config_credential_rewrite(
            bridge_dir, bearer_token="person", session_id=_SESSION_ID
        ),
    )

    remember_session_credential(_SESSION_ID, "credential-canary")

    stored = json.loads(config_path(bridge_dir).read_text(encoding="utf-8"))["authHeaders"]
    assert stored[SESSION_CREDENTIAL_HEADER] == "credential-canary"
    assert RUNNER_TUNNEL_TOKEN_HEADER not in stored
    assert stored["Authorization"] == "Bearer person"


def test_a_guest_config_keeps_its_token_when_the_credential_arrives(tmp_path: Path) -> None:
    """With no bearer the token is the extension's only login, so a credential leaves it.

    :param tmp_path: Pytest temp dir for the bridge.
    """
    bridge_dir = tmp_path / "bridge"
    _write_config(bridge_dir, {RUNNER_TUNNEL_TOKEN_HEADER: "binding-canary"})
    watch_session_credential(
        _SESSION_ID,
        "pi-config",
        orchestration._pi_config_credential_rewrite(
            bridge_dir, bearer_token=None, session_id=_SESSION_ID
        ),
    )

    remember_session_credential(_SESSION_ID, "credential-canary")

    stored = json.loads(config_path(bridge_dir).read_text(encoding="utf-8"))["authHeaders"]
    assert stored[SESSION_CREDENTIAL_HEADER] == "credential-canary"
    assert stored[RUNNER_TUNNEL_TOKEN_HEADER] == "binding-canary"
