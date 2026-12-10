"""Steers an interrupted Codex turn dropped are re-sent to the next turn."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from omnigent.harnesses.codex_native import forwarder as fwd
from omnigent.harnesses.codex_native.bridge import (
    CodexSteeredInput,
    read_bridge_state,
    record_steered_input,
    take_steered_inputs,
    update_active_turn_id,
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
_SECOND_STEER = CodexSteeredInput(
    turn_id="turn_1",
    client_message_id="client_second",
    turn_start_params={
        "threadId": "thread_123",
        "input": [{"type": "text", "text": "and one more thing"}],
        "clientUserMessageId": "client_second",
    },
)


class _TurnsCodexClient:
    """App-server stub that lists one turn, acknowledges ``turn/start`` and accepts steers.

    :param listed_items: Items ``thread/turns/list`` reports for ``turn_1``, or
        ``None`` to list only an unrelated turn.
    :param start_turn_id: Turn id ``turn/start`` acknowledges.
    :param on_start: Called when ``turn/start`` arrives, before it is acknowledged.
    """

    def __init__(
        self,
        listed_items: list[dict[str, Any]] | None,
        *,
        start_turn_id: str = "turn_2",
        on_start: Callable[[], None] | None = None,
    ) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.listed_items = listed_items
        self.start_turn_id = start_turn_id
        self.on_start = on_start

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.requests.append((method, params))
        if method == "thread/turns/list":
            turn = {"id": "turn_0", "items": []}
            if self.listed_items is not None:
                turn = {"id": "turn_1", "status": "interrupted", "items": self.listed_items}
            return {"result": {"data": [turn]}}
        if method == "turn/start":
            if self.on_start is not None:
                self.on_start()
            return {"result": {"turn": {"id": self.start_turn_id}}}
        if method == "turn/steer":
            return {"result": {"turnId": params["expectedTurnId"]}}
        return {"result": {}}

    def deliveries(self) -> list[tuple[str, dict[str, Any]]]:
        return [request for request in self.requests if request[0] in ("turn/start", "turn/steer")]


def _user_message(client_id: str) -> dict[str, Any]:
    return {"type": "userMessage", "clientId": client_id, "content": []}


async def _end_turn_1(
    tmp_path: Path,
    status: str,
    codex_client: _TurnsCodexClient,
    steers: Sequence[CodexSteeredInput] = (_STEER,),
) -> None:
    _seed_active_turn(tmp_path, "turn_1")
    for steer in steers:
        record_steered_input(tmp_path, steer)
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
    assert codex_client.deliveries() == [("turn/start", _STEER.turn_start_params)]
    state = read_bridge_state(tmp_path)
    assert state is not None and state.active_turn_id == "turn_2"
    assert take_steered_inputs(tmp_path, "turn_2", interrupted=True) == [
        replace(_STEER, turn_id="turn_2")
    ]


@pytest.mark.asyncio
async def test_later_dropped_steers_join_the_turn_the_first_one_started(tmp_path: Path) -> None:
    codex_client = _TurnsCodexClient(listed_items=[_user_message("client_first")])

    await _end_turn_1(tmp_path, "interrupted", codex_client, steers=(_STEER, _SECOND_STEER))

    assert codex_client.deliveries() == [
        ("turn/start", _STEER.turn_start_params),
        (
            "turn/steer",
            {
                "threadId": "thread_123",
                "expectedTurnId": "turn_2",
                "input": _SECOND_STEER.turn_start_params["input"],
                "clientUserMessageId": "client_second",
            },
        ),
    ]
    assert take_steered_inputs(tmp_path, "turn_2", interrupted=True) == [
        replace(_STEER, turn_id="turn_2"),
        replace(_SECOND_STEER, turn_id="turn_2"),
    ]


@pytest.mark.asyncio
async def test_resent_steer_is_kept_for_a_turn_that_started_first(tmp_path: Path) -> None:
    codex_client = _TurnsCodexClient(
        listed_items=[_user_message("client_first")],
        start_turn_id="turn_never_started",
        on_start=lambda: update_active_turn_id(tmp_path, "turn_other"),
    )

    await _end_turn_1(tmp_path, "interrupted", codex_client)

    state = read_bridge_state(tmp_path)
    assert state is not None and state.active_turn_id == "turn_other"
    assert take_steered_inputs(tmp_path, "turn_never_started", interrupted=True) == []
    assert take_steered_inputs(tmp_path, "turn_other", interrupted=True) == [
        replace(_STEER, turn_id="turn_other")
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

    assert codex_client.deliveries() == []
    assert take_steered_inputs(tmp_path, "turn_1", interrupted=True) == []
    state = read_bridge_state(tmp_path)
    assert state is not None and state.active_turn_id is None
