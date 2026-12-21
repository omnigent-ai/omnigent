"""One-shot input identity on status edges caused by native deliveries."""

from dataclasses import dataclass
from uuid import uuid4

import cachetools


@dataclass
class _DeliveryStatus:
    codex: bool
    delivery: object
    input_id: str | None = None
    accepted_response_id: str | None = None
    response_id: str | None = None
    active: bool = False


_deliveries: cachetools.LRUCache[str, _DeliveryStatus] = cachetools.LRUCache(maxsize=1024)


def begin_delivery(session_id: str, input_id: object, *, codex: bool) -> object:
    delivery = object()
    state = _deliveries.setdefault(session_id, _DeliveryStatus(codex, delivery))
    state.codex = codex
    state.delivery = delivery
    state.input_id = input_id if isinstance(input_id, str) and 0 < len(input_id) <= 256 else None
    state.accepted_response_id = None
    return delivery


def accept_delivery(
    session_id: str, delivery: object, response_id: str, *, kind: str | None
) -> bool:
    """Return whether an accepted start needs its one additional running post."""
    state = _deliveries.get(session_id)
    if state is None or state.delivery is not delivery:
        return False
    if kind != "start":
        state.input_id = state.accepted_response_id = None
        return False
    state.accepted_response_id = response_id
    return (
        state.codex
        and state.input_id is not None
        and state.active
        and state.response_id == response_id
    )


def discard_delivery(session_id: str, delivery: object) -> None:
    state = _deliveries.get(session_id)
    if state is not None and state.delivery is delivery:
        state.input_id = state.accepted_response_id = None


def forget(session_id: str) -> None:
    _deliveries.pop(session_id, None)


def status_fields(session_id: str, status: str, response_id: str | None = None) -> dict[str, str]:
    state = _deliveries.get(session_id)
    if state is None:
        return {}
    if status in {"running", "waiting"}:
        response_id = (
            response_id
            or state.accepted_response_id
            or (state.response_id if state.active else None)
        )
        if response_id is None and not state.codex:
            response_id = f"native_{uuid4().hex}"
        if response_id is None:
            return {}
        fields = {"response_id": response_id}
        if state.input_id is not None and (
            state.accepted_response_id == response_id
            or (
                not state.codex
                and state.accepted_response_id is None
                and response_id != state.response_id
            )
        ):
            fields["opened_by_input_id"] = state.input_id
            state.input_id = None
        state.response_id, state.active = response_id, True
        return fields
    if response_id is None:
        response_id = state.response_id if state.active else None
    if response_id in {state.response_id, state.accepted_response_id}:
        state.response_id, state.active = response_id, False
    if state.accepted_response_id in {None, response_id}:
        state.input_id = state.accepted_response_id = None
    return {"response_id": response_id} if response_id is not None else {}
