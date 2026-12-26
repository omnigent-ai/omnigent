"""E2E: drive an Omnigent session from an AHP client over ``WS /v1/ahp``.

The user journey VS Code follows: connect, list sessions, open one session's
chat, send a message, and watch the reply stream in until the turn completes.
Runs against a real local server and runner with the mock LLM::

    pytest tests/e2e/test_ahp_host_e2e.py -v
"""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from websockets.asyncio.client import ClientConnection, connect

from tests.e2e.conftest import configure_mock_llm, find_free_port, reset_mock_llm
from tests.e2e.test_chat_e2e import (
    _create_runner_bound_session_for_builtin,
    _make_inline_agent_yaml,
)


class _AhpClient:
    """A minimal AHP client: numbered requests and a log of every frame."""

    def __init__(self, socket: ClientConnection) -> None:
        self.socket = socket
        self.frames: list[dict[str, Any]] = []
        self._next_id = 0

    async def _read_until(self, predicate: Any, timeout: float) -> dict[str, Any]:
        async with asyncio.timeout(timeout):
            while True:
                frame = json.loads(await self.socket.recv())
                self.frames.append(frame)
                if predicate(frame):
                    return frame

    async def request(self, method: str, params: dict[str, Any]) -> Any:
        self._next_id += 1
        request_id = self._next_id
        await self.socket.send(
            json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        )
        frame = await self._read_until(lambda f: f.get("id") == request_id, timeout=30)
        assert "error" not in frame, frame
        return frame["result"]

    async def dispatch(self, channel: str, client_seq: int, action: dict[str, Any]) -> None:
        await self.socket.send(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "dispatchAction",
                    "params": {"channel": channel, "clientSeq": client_seq, "action": action},
                }
            )
        )

    async def wait_for_action(self, channel: str, action_type: str, timeout: float) -> Any:
        frame = await self._read_until(
            lambda f: (
                f.get("method") == "action"
                and f["params"]["channel"] == channel
                and f["params"]["action"]["type"] == action_type
            ),
            timeout=timeout,
        )
        return frame["params"]

    def streamed_text(self, channel: str) -> str:
        text = ""
        for frame in self.frames:
            if frame.get("method") != "action" or frame["params"]["channel"] != channel:
                continue
            action = frame["params"]["action"]
            if action["type"] == "chat/delta":
                text += action["content"]
            elif action["type"] == "chat/responsePart" and action["part"]["kind"] == "markdown":
                text += action["part"]["content"]
        return text


@pytest.mark.compat_smoke
async def test_ahp_client_sends_a_message_and_streams_the_reply(
    mock_llm_server_url: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An AHP client opens an existing session, sends a message and sees the
    agent's reply stream in until the turn completes.

    **What breaks if this fails:**
    - The ``ahp_host`` route isn't mounted or refuses the handshake.
    - ``listSessions`` stops listing the user's sessions.
    - The chat snapshot or session stream translation breaks, so the
      client never sees the reply or the turn never completes.
    - ``chat/turnStarted`` no longer reaches the session as a user message.
    """
    from omnigent.chat import _start_local_server, _stop_local_server, _wait_for_server

    marker = f"AHP_REPLY_OK_{uuid.uuid4().hex[:6]}"
    model = f"mock-ahp-{uuid.uuid4().hex[:6]}"
    agent_name = f"ahp-probe-{uuid.uuid4().hex[:6]}"
    yaml_path = _make_inline_agent_yaml(
        tmp_path, agent_name=agent_name, model=model, mock_llm_server_url=mock_llm_server_url
    )
    # The spawned server inherits these through os.environ.
    monkeypatch.setenv("OMNIGENT_FEATURES", "ahp_host")
    monkeypatch.setenv("OPENAI_API_KEY", "mock-key")
    monkeypatch.setenv("OPENAI_BASE_URL", f"{mock_llm_server_url}/v1")
    reset_mock_llm(mock_llm_server_url)
    configure_mock_llm(mock_llm_server_url, [{"text": marker}], key=model)

    port = find_free_port()
    server = _start_local_server(yaml_path, port, ephemeral=True)
    try:
        _wait_for_server(port, server)
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30.0) as http:
            session_id = _create_runner_bound_session_for_builtin(
                http, agent_name=agent_name, runner_id=server.runner_id or ""
            )
        session = f"ahp-session:/{session_id}"
        chat = f"ahp-chat:/{session_id}"

        async with connect(f"ws://127.0.0.1:{port}/v1/ahp") as socket:
            client = _AhpClient(socket)
            initialized = await client.request(
                "initialize", {"protocolVersions": ["1.0.0"], "clientId": "e2e-client"}
            )
            listed = await client.request("listSessions", {})
            snapshot = await client.request("subscribe", {"channel": chat})
            await client.dispatch(
                chat,
                1,
                {
                    "type": "chat/turnStarted",
                    "turnId": "turn-e2e-1",
                    "message": {"text": "Say hello briefly.", "origin": {"kind": "user"}},
                },
            )
            echo = await client.wait_for_action(chat, "chat/turnStarted", timeout=10)
            complete = await client.wait_for_action(chat, "chat/turnComplete", timeout=120)

        assert initialized["protocolVersion"] == "1.0.0"
        assert session in [item["resource"] for item in listed["items"]]
        assert snapshot["snapshot"]["state"]["turns"] == []
        assert echo["origin"] == {"clientId": "e2e-client", "clientSeq": 1}
        assert "rejectionReason" not in echo
        assert complete["action"]["turnId"] == "turn-e2e-1"
        assert client.streamed_text(chat).count(marker) == 1
    finally:
        _stop_local_server(server)
