"""Steers an interrupted Codex turn dropped are re-sent to the next turn."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from omnigent.harnesses.codex_native import forwarder as fwd
from omnigent.harnesses.codex_native.bridge import (
    CodexSteeredInput,
    read_bridge_state,
    record_steered_input,
    take_steered_inputs,
)
from tests.harnesses.codex_native.forwarder._support import (
    _deliver_to_parent,
    _RecordingClient,
    _seed_active_turn,
)

_STEER = CodexSteeredInput(
    turn_id="turn_1",
    client_message_id="client_steer",
    turn_start_params={
        "threadId": "thread_123",
        "input": [{"type": "text", "text": "change of plan"}],
        "clientUserMessageId": "client_steer",
    },
)


class _TurnsCodexClient:
    """App-server stub that lists one turn and starts ``turn_2``.

    :param listed_items: Items ``thread/turns/list`` reports for ``turn_1``, or
        ``None`` to list only an unrelated turn.
    """

    def __init__(self, listed_items: list[dict[str, Any]] | None) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.listed_items = listed_items

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.requests.append((method, params))
        if method == "thread/turns/list":
            turn = {"id": "turn_0", "items": []}
            if self.listed_items is not None:
                turn = {"id": "turn_1", "status": "interrupted", "items": self.listed_items}
            return {"result": {"data": [turn]}}
        if method == "turn/start":
            return {"result": {"turn": {"id": "turn_2"}}}
        return {"result": {}}

    def starts(self) -> list[dict[str, Any]]:
        return [params for method, params in self.requests if method == "turn/start"]


def _user_message(client_id: str) -> dict[str, Any]:
    return {"type": "userMessage", "clientId": client_id, "content": []}


async def _end_turn_1(tmp_path: Path, status: str, codex_client: _TurnsCodexClient) -> None:
    _seed_active_turn(tmp_path, "turn_1")
    record_steered_input(tmp_path, _STEER)
    await _deliver_to_parent(
        _RecordingClient(),
        tmp_path,
        fwd._CodexForwarderState(),
        {
            "method": "turn/completed",
            "params": {"threadId": "thread_123", "turn": {"id": "turn_1", "status": status}},
        },
        codex_client=codex_client,
    )


@pytest.mark.asyncio
async def test_interrupted_turn_resends_a_steer_codex_never_read(tmp_path: Path) -> None:
    codex_client = _TurnsCodexClient(listed_items=[_user_message("client_first")])

    await _end_turn_1(tmp_path, "interrupted", codex_client)

    [listing] = [
        params for method, params in codex_client.requests if method == "thread/turns/list"
    ]
    assert listing["threadId"] == "thread_123" and listing["itemsView"] == "full"
    assert codex_client.starts() == [_STEER.turn_start_params]
    state = read_bridge_state(tmp_path)
    assert state is not None and state.active_turn_id == "turn_2"
    assert take_steered_inputs(tmp_path, "turn_2") == [
        CodexSteeredInput("turn_2", "client_steer", _STEER.turn_start_params)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,listed_items",
    [
        ("interrupted", [_user_message("client_first"), _user_message("client_steer")]),
        ("interrupted", None),
        ("completed", [_user_message("client_first")]),
    ],
    ids=["read-before-interrupt", "turn-not-listed", "completed"],
)
async def test_steer_is_not_resent_unless_codex_dropped_it(
    tmp_path: Path, status: str, listed_items: list[dict[str, Any]] | None
) -> None:
    codex_client = _TurnsCodexClient(listed_items=listed_items)

    await _end_turn_1(tmp_path, status, codex_client)

    assert codex_client.starts() == []
    assert take_steered_inputs(tmp_path, "turn_1") == []
    state = read_bridge_state(tmp_path)
    assert state is not None and state.active_turn_id is None
