"""The runner holds its sessions' credentials and sends each only while doing that session's work.

A tool call for one session that targets another session must not pick up the other's
credential, so the credential follows the work the runner is doing, never a request's path.
Only Pi's extension, which sends the runner's markers, gets a copy, kept current.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from omnigent.harnesses.pi_native.bridge import refresh_config_auth_headers, write_extension_files
from omnigent.runner.identity import SESSION_CREDENTIAL_HEADER
from omnigent.runner.native import orchestration
from omnigent.runner.session_credentials import (
    ActingSessionMiddleware,
    acting_for_session,
    acting_session,
    acts_for_conversation,
    attach_session_credential,
    forget_session_credential,
    harness_needs_binding_token,
    harness_server_headers,
    remember_session_credential,
    session_credential,
    watch_session_credential,
)
from omnigent.runner.session_init_protocol import (
    SESSION_INIT_PAYLOAD_KEY,
    RunnerSessionInitEnvelope,
)

_OWN = "a" * 64
_OTHER = "b" * 64


@pytest.fixture(autouse=True)
def held_credentials() -> Iterator[None]:
    remember_session_credential("own", _OWN)
    remember_session_credential("other", _OTHER)
    yield
    for session_id in ("own", "other"):
        forget_session_credential(session_id)


def _sent_credential(path: str) -> str | None:
    request = httpx.Request("POST", f"http://server.example.com{path}")
    asyncio.run(attach_session_credential(request))
    return request.headers.get(SESSION_CREDENTIAL_HEADER)


def test_a_request_carries_the_acting_sessions_credential_whatever_it_targets() -> None:
    with acting_for_session("own"):
        assert _sent_credential("/v1/sessions/other/events") == _OWN
        assert _sent_credential("/v1/sessions/own/events") == _OWN
    # Outside any session's work, nothing is sent, even for a session's own path.
    assert _sent_credential("/v1/sessions/own/events") is None


def test_an_explicit_credential_on_the_request_is_left_alone() -> None:
    request = httpx.Request(
        "POST", "http://server.example.com/v1/x", headers={SESSION_CREDENTIAL_HEADER: "given"}
    )
    with acting_for_session("own"):
        asyncio.run(attach_session_credential(request))
    assert request.headers[SESSION_CREDENTIAL_HEADER] == "given"


def test_the_runner_keeps_the_last_credential_until_the_session_goes() -> None:
    remember_session_credential("own", None)
    assert session_credential("own") == _OWN
    remember_session_credential("own", "c" * 64)
    assert session_credential("own") == "c" * 64
    forget_session_credential("own")
    assert session_credential("own") is None


def test_the_envelope_never_shows_its_credential() -> None:
    assert "session_credential" in RunnerSessionInitEnvelope.model_fields
    assert RunnerSessionInitEnvelope.model_fields["session_credential"].repr is False


async def test_a_tool_call_acts_for_its_own_conversation() -> None:
    @acts_for_conversation
    async def tool(*, conversation_id: str | None) -> str | None:
        await asyncio.sleep(0)
        return acting_session()

    with acting_for_session("other"):
        assert await tool(conversation_id="own") == "own"
        assert acting_session() == "other"
    assert await tool(conversation_id=None) is None


def _acting_app() -> Any:
    async def seen(request: Request) -> JSONResponse:
        return JSONResponse({"acting": acting_session()})

    return ActingSessionMiddleware(Starlette(routes=[Route("/v1/sessions/{sid}/x", seen)]))


async def _acting_for(client: tuple[str, int]) -> Any:
    transport = httpx.ASGITransport(app=_acting_app(), client=client)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as http:
        return (await http.get("/v1/sessions/own/x")).json()["acting"]


async def test_only_a_request_the_server_sent_over_the_tunnel_acts_for_its_session() -> None:
    assert await _acting_for(("tunnel", 0)) == "own"
    # A local caller of the runner's API can't choose a session this way.
    assert await _acting_for(("127.0.0.1", 50000)) is None


def test_each_harness_gets_only_its_own_sessions_credential() -> None:
    own = harness_server_headers("http://server.example.com", bearer_token=None, session_id="own")
    unknown = harness_server_headers(
        "http://server.example.com", bearer_token=None, session_id="x"
    )

    assert own[SESSION_CREDENTIAL_HEADER] == _OWN
    assert SESSION_CREDENTIAL_HEADER not in unknown


@pytest.mark.parametrize(
    ("bearer", "session_id", "needed"),
    [
        ("bearer", "own", False),  # The bearer logs in; the credential proves the runner.
        (None, "own", True),  # Guest on a shared host: the token is the only login.
        ("bearer", "unknown", True),  # An older server sent no credential.
    ],
)
def test_pi_keeps_the_binding_token_only_where_it_is_still_needed(
    bearer: str | None, session_id: str, needed: bool
) -> None:
    assert harness_needs_binding_token(bearer_token=bearer, session_id=session_id) is needed


def _owner_only(path: Path) -> bool:
    return stat.S_IMODE(path.stat().st_mode) & 0o077 == 0


def test_pis_config_holding_a_credential_is_owner_only(tmp_path: Path) -> None:
    headers = {SESSION_CREDENTIAL_HEADER: _OWN}

    _extension, config = write_extension_files(
        tmp_path / "pi",
        session_id="own",
        server_url="http://s",
        conversation_url="http://s/c",
        auth_headers=headers,
    )

    assert _OWN in config.read_text()
    assert _owner_only(config), oct(config.stat().st_mode)


def test_pis_config_follows_a_new_credential_without_a_relaunch(tmp_path: Path) -> None:
    """After a server restart or a rebind, the running extension reads the new credential."""
    bridge = tmp_path / "pi"
    _extension, config = write_extension_files(
        bridge,
        session_id="own",
        server_url="http://s",
        conversation_url="http://s/c",
        auth_headers={"Authorization": "Bearer person", SESSION_CREDENTIAL_HEADER: _OWN},
    )
    watch_session_credential(
        "own",
        "pi-config",
        lambda credential: refresh_config_auth_headers(
            bridge, {SESSION_CREDENTIAL_HEADER: credential}
        ),
    )

    remember_session_credential("own", "e" * 64)

    headers = json.loads(config.read_text())["authHeaders"]
    assert headers[SESSION_CREDENTIAL_HEADER] == "e" * 64
    assert headers["Authorization"] == "Bearer person"


def test_a_failing_copy_never_fails_the_runner_holding_the_credential() -> None:
    def broken(credential: str) -> None:
        raise OSError("config gone")

    watch_session_credential("own", "gone", broken)
    remember_session_credential("own", "f" * 64)

    assert session_credential("own") == "f" * 64


def test_only_pis_launch_carries_a_credential_and_keeps_it_current() -> None:
    """The other native hooks send no runner marker, so the server takes them as the person.

    A credential in their configs would only go stale after a server restart or a rebind,
    and then fail their tool calls closed; OpenCode's copy would sit in a process env.
    """
    sources = {
        name: inspect.getsource(getattr(orchestration, name))
        for name in (
            "_auto_create_claude_terminal",
            "_auto_create_codex_terminal",
            "_auto_create_kimi_terminal",
            "_auto_create_opencode_terminal",
            "_refresh_claude_permission_hook_auth",
        )
    }
    pi = inspect.getsource(orchestration._auto_create_pi_terminal)

    for name, source in sources.items():
        assert "harness_server_headers" not in source, name
        assert "SESSION_CREDENTIAL_HEADER" not in source, name
    assert "harness_server_headers" in pi
    assert "watch_session_credential" in pi


async def test_session_init_from_the_server_acts_for_its_session() -> None:
    """Calls the runner makes while it initializes a session carry that session's credential.

    The server names the session in the body of ``POST /v1/sessions``, not its path, so the
    init itself, including a native launch's memory read or bridge-id write, must act for it.
    """
    from tests.runner.test_suppress_recovery_turn import (
        SESSION_ID,
        _build_sdk_app,
        _HistoryServerClient,
        _session_init_payload,
    )

    async def init_from(client: tuple[str, int]) -> list[str | None]:
        seen: list[str | None] = []

        class _Recording(_HistoryServerClient):
            async def get(self, url: str, **kwargs: Any) -> Any:
                acting = acting_session()
                seen.append(session_credential(acting) if acting else None)
                return await super().get(url, **kwargs)

        app, _manager, _harness = _build_sdk_app(_Recording())
        payload = _session_init_payload(suppress_recovery_turn=False)
        payload[SESSION_INIT_PAYLOAD_KEY]["session_credential"] = "9" * 64
        transport = httpx.ASGITransport(app=app, client=client)
        async with httpx.AsyncClient(transport=transport, base_url="http://runner") as http:
            assert (await http.post("/v1/sessions", json=payload)).status_code == 201
        forget_session_credential(SESSION_ID)
        return seen

    over_tunnel = await init_from(("tunnel", 0))
    local = await init_from(("127.0.0.1", 50000))

    assert over_tunnel and set(over_tunnel) == {"9" * 64}
    # A local caller of the runner's API can't make init act for a session.
    assert local and set(local) == {None}
