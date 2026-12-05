"""The runner holds its sessions' credentials and sends each only while doing that session's work.

A tool call for one session that targets another session must not pick up the other's
credential, so the credential follows the work the runner is doing, never a request's path.
Each harness gets only its own session's credential, in a config only the user can read.
"""

from __future__ import annotations

import asyncio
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

from omnigent.harnesses.claude_native import bridge as claude_bridge
from omnigent.harnesses.codex_native.bridge import write_policy_hook_config
from omnigent.harnesses.kimi_native.bridge import write_hook_config
from omnigent.harnesses.pi_native.bridge import write_extension_files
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
)
from omnigent.runner.session_init_protocol import RunnerSessionInitEnvelope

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


async def test_the_claude_hook_refresh_follows_a_new_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = claude_bridge.prepare_bridge_dir(
        "own", bridge_id="bridge_credential", workspace=tmp_path
    )
    claude_bridge.build_hook_settings(
        bridge_dir,
        ap_server_url="http://127.0.0.1:8787",
        ap_auth_headers={"Authorization": "Bearer launch"},
    )

    def snapshot() -> dict[str, str]:
        return claude_bridge.read_permission_hook_config(bridge_dir)["ap_auth_headers"]

    task = asyncio.create_task(
        orchestration._refresh_claude_permission_hook_auth(
            bridge_dir=bridge_dir,
            server_url="http://127.0.0.1:8787",
            auth_token_factory=lambda: "same-bearer",
            session_id="own",
            refresh_interval_s=0.01,
        )
    )
    try:
        for _ in range(200):
            if snapshot().get(SESSION_CREDENTIAL_HEADER) == _OWN:
                break
            await asyncio.sleep(0.01)
        # The session is initialized again with a new credential; the bearer is unchanged.
        remember_session_credential("own", "d" * 64)
        for _ in range(200):
            if snapshot().get(SESSION_CREDENTIAL_HEADER) == "d" * 64:
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert snapshot()[SESSION_CREDENTIAL_HEADER] == "d" * 64
    assert snapshot()["Authorization"] == "Bearer same-bearer"


def _owner_only(path: Path) -> bool:
    return stat.S_IMODE(path.stat().st_mode) & 0o077 == 0


def test_every_hook_config_holding_a_credential_is_owner_only(tmp_path: Path) -> None:
    headers = {SESSION_CREDENTIAL_HEADER: _OWN}
    written: dict[str, Path] = {}

    codex = tmp_path / "codex"
    write_policy_hook_config(codex, ap_server_url="http://s", ap_auth_headers=headers)
    written["codex"] = next(codex.glob("*.json"))

    kimi = tmp_path / "kimi"
    kimi.mkdir(mode=0o700)
    write_hook_config(kimi, server_url="http://s", headers=headers, session_id="own")
    written["kimi"] = next(kimi.glob("*.json"))

    pi = tmp_path / "pi"
    _extension, written["pi"] = write_extension_files(
        pi,
        session_id="own",
        server_url="http://s",
        conversation_url="http://s/c",
        auth_headers=headers,
    )

    for harness, path in written.items():
        assert _OWN in path.read_text(), harness
        assert _owner_only(path), (harness, oct(path.stat().st_mode))
