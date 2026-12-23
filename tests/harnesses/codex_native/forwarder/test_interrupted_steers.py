"""Steers an interrupted Codex turn dropped are re-sent to the next turn."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from omnigent.harnesses.codex_native import forwarder as fwd
from omnigent.harnesses.codex_native.app_server import CodexAppServerResponseError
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
    :param start_turn_ids: Turn ids successive ``turn/start`` requests acknowledge.
    :param on_start: Called when ``turn/start`` arrives, before it is acknowledged.
    :param errors: Raised once by the first request matching its
        ``(method, clientUserMessageId)`` key.
    """

    def __init__(
        self,
        listed_items: list[dict[str, Any]] | None,
        *,
        start_turn_ids: Sequence[str] = ("turn_2", "turn_3"),
        on_start: Callable[[], None] | None = None,
        errors: Mapping[tuple[str, str | None], BaseException] | None = None,
    ) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.listed_items = listed_items
        self.start_turn_ids = list(start_turn_ids)
        self.on_start = on_start
        self.errors = dict(errors or {})

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.requests.append((method, params))
        error = self.errors.pop((method, params.get("clientUserMessageId")), None)
        if error is not None:
            raise error
        if method == "thread/turns/list":
            turn = {"id": "turn_0", "items": []}
            if self.listed_items is not None:
                turn = {"id": "turn_1", "status": "interrupted", "items": self.listed_items}
            return {"result": {"data": [turn]}}
        if method == "turn/start":
            if self.on_start is not None:
                self.on_start()
            return {"result": {"turn": {"id": self.start_turn_ids.pop(0)}}}
        if method == "turn/steer":
            return {"result": {"turnId": params["expectedTurnId"]}}
        return {"result": {}}

    def deliveries(self) -> list[tuple[str, dict[str, Any]]]:
        return [request for request in self.requests if request[0] in ("turn/start", "turn/steer")]


def _user_message(client_id: str) -> dict[str, Any]:
    return {"type": "userMessage", "clientId": client_id, "content": []}


def _undelivered_notices(parent: _RecordingClient) -> list[str]:
    return [
        body["data"]["item_data"]["content"][0]["text"]
        for _url, body in parent.posts
        if str(body["data"].get("source_id", "")).startswith("steer-undelivered-")
    ]


def _notice_for(text: str) -> str:
    return (
        f'Your message "{text}" may not have reached Codex after the turn was stopped. '
        "Send it again if it isn't answered."
    )


async def _end_turn_1(
    tmp_path: Path,
    status: str,
    codex_client: _TurnsCodexClient,
    steers: Sequence[CodexSteeredInput] = (_STEER,),
) -> _RecordingClient:
    _seed_active_turn(tmp_path, "turn_1")
    for steer in steers:
        record_steered_input(tmp_path, steer)
    parent = _RecordingClient()
    await _deliver_to_parent(
        parent,
        tmp_path,
        fwd._CodexForwarderState(),
        {
            "method": "turn/completed",
            "params": {"threadId": "thread_123", "turn": {"id": "turn_1", "status": status}},
        },
        codex_client=codex_client,
    )
    return parent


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
async def test_steer_rejected_because_the_new_turn_ended_starts_another(tmp_path: Path) -> None:
    stale_turn = CodexAppServerResponseError(
        {"code": -32600, "message": "no active turn to steer"}
    )
    codex_client = _TurnsCodexClient(
        listed_items=[_user_message("client_first")],
        errors={("turn/steer", "client_second"): stale_turn},
    )

    parent = await _end_turn_1(
        tmp_path, "interrupted", codex_client, steers=(_STEER, _SECOND_STEER)
    )

    assert [method for method, _params in codex_client.deliveries()] == [
        "turn/start",
        "turn/steer",
        "turn/start",
    ]
    assert codex_client.deliveries()[2] == ("turn/start", _SECOND_STEER.turn_start_params)
    state = read_bridge_state(tmp_path)
    assert state is not None and state.active_turn_id == "turn_3"
    assert take_steered_inputs(tmp_path, "turn_2", interrupted=True) == [
        replace(_STEER, turn_id="turn_2")
    ]
    assert take_steered_inputs(tmp_path, "turn_3", interrupted=True) == [
        replace(_SECOND_STEER, turn_id="turn_3")
    ]
    assert _undelivered_notices(parent) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [TimeoutError(), CodexAppServerResponseError({"code": -32603, "message": "internal error"})],
    ids=["reply-lost", "rejected"],
)
async def test_steer_that_cannot_be_resent_gets_a_notice_and_the_rest_are_delivered(
    tmp_path: Path, error: BaseException
) -> None:
    codex_client = _TurnsCodexClient(
        listed_items=[_user_message("client_first")],
        errors={("turn/start", "client_steer"): error},
    )

    parent = await _end_turn_1(
        tmp_path, "interrupted", codex_client, steers=(_STEER, _SECOND_STEER)
    )

    assert codex_client.deliveries() == [
        ("turn/start", _STEER.turn_start_params),
        ("turn/start", _SECOND_STEER.turn_start_params),
    ]
    assert _undelivered_notices(parent) == [_notice_for("change of plan")]
    assert take_steered_inputs(tmp_path, "turn_2", interrupted=True) == [
        replace(_SECOND_STEER, turn_id="turn_2")
    ]


@pytest.mark.asyncio
async def test_resent_steer_is_kept_for_a_turn_that_started_first(tmp_path: Path) -> None:
    codex_client = _TurnsCodexClient(
        listed_items=[_user_message("client_first")],
        start_turn_ids=("turn_never_started",),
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
    "status,listed_items,listing_error,notices",
    [
        (
            "interrupted",
            [_user_message("client_first"), _user_message("client_steer")],
            None,
            [],
        ),
        ("interrupted", None, None, [_notice_for("change of plan")]),
        ("interrupted", [], TimeoutError(), [_notice_for("change of plan")]),
        ("completed", [_user_message("client_first")], None, []),
    ],
    ids=["read-before-interrupt", "turn-not-listed", "listing-failed", "completed"],
)
async def test_steer_is_not_resent_unless_codex_dropped_it(
    tmp_path: Path,
    status: str,
    listed_items: list[dict[str, Any]] | None,
    listing_error: BaseException | None,
    notices: list[str],
) -> None:
    codex_client = _TurnsCodexClient(
        listed_items=listed_items,
        errors={("thread/turns/list", None): listing_error} if listing_error else None,
    )

    parent = await _end_turn_1(tmp_path, status, codex_client)

    assert codex_client.deliveries() == []
    assert _undelivered_notices(parent) == notices
    assert take_steered_inputs(tmp_path, "turn_1", interrupted=True) == []
    state = read_bridge_state(tmp_path)
    assert state is not None and state.active_turn_id is None
