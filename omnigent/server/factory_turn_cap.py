"""Keep forwarded inputs capped until their own terminal events arrive."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from omnigent.db.db_models import LABEL_VALUE_MAX_LEN
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL, TURN_LEVEL_CAP_LABEL
from omnigent.stores.conversation_store import ConversationStore

MAX_OUTSTANDING_INPUTS = 6
CAS_ATTEMPTS = 8
_ENTRY_KEY = r"(?:[0-9a-f]{32}|@[0-9a-f]{32})"
REMEDY = (
    "This session is capped by an earlier Slack request. "
    "Starting the Lead again clears it; you can also use /clear."
)
TERMINAL_INPUT_EVENTS = frozenset(
    {"response.completed", "response.failed", "response.cancelled", "response.incomplete"}
)


def enabled(app: Any, owner_id: str | None) -> bool:
    """Check the deployment's forwarded cap switch, then Factory for *owner_id*.

    Runs before any cap storage work. A switch that can't be read raises instead of
    counting as off.
    """
    factory = getattr(app.state, "factory", None)
    switch = getattr(app.state, "factory_forwarded_caps_enabled", None)
    return bool(
        factory is not None
        and factory.may_be_enabled()
        and switch is not None
        and switch()
        and factory.enabled_for(owner_id)
    )


def _refusal() -> OmnigentError:
    return OmnigentError(
        f"The forwarded input's cap cannot be saved or read. {REMEDY}",
        code=ErrorCode.FORBIDDEN,
    )


def _full() -> OmnigentError:
    return OmnigentError(
        "The project router's outstanding Slack request set is full; retry on a later poll. "
        f"{REMEDY}",
        code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE,
    )


def entries(written: str | None) -> dict[str, int]:
    """Decode the bounded, server-owned set, refusing damaged metadata."""
    if written is None:
        return {}
    try:
        parsed = json.loads(written)
        if not isinstance(parsed, dict) or len(parsed) > MAX_OUTSTANDING_INPUTS:
            raise ValueError("invalid outstanding set")
        if any(
            not re.fullmatch(_ENTRY_KEY, key)
            or type(cap) is not int
            or cap not in (LEVEL_READ, LEVEL_EDIT)
            for key, cap in parsed.items()
        ):
            raise ValueError("invalid outstanding input")
        return parsed
    except (ValueError, TypeError) as exc:
        raise _refusal() from exc


def effective_level_cap(
    labels: Mapping[str, str], *, forwarded: bool, actor: Mapping[str, str] | None = None
) -> int | None:
    """Take the lower of the immutable, outstanding-input and recorded actor caps."""
    from omnigent.factory.notifications import LEVEL_CAP_ACTOR_KEY, read_level_cap

    caps = []
    for written in (labels.get(TURN_LEVEL_CAP_LABEL), (actor or {}).get(LEVEL_CAP_ACTOR_KEY)):
        if written is not None:
            caps.append(read_level_cap(written))
    if forwarded:
        caps.extend(entries(labels.get(FORWARDED_INPUT_CAP_LABEL)).values())
    return min(caps) if caps else None


def reserve_input(store: ConversationStore, session_id: str, input_id: str, cap: int) -> None:
    """Reserve before saving the input, so no queue worker can start it uncapped."""
    if type(cap) is not int or cap not in (LEVEL_READ, LEVEL_EDIT):
        raise _refusal()
    _change_entry(store, session_id, input_id, cap)


def finish_input(store: ConversationStore, session_id: str, input_id: str) -> None:
    """Remove only this input; duplicates cannot remove a later input's cap."""
    _change_entry(store, session_id, input_id, None)


def _change_entry(
    store: ConversationStore, session_id: str, input_id: str, cap: int | None
) -> None:
    if not re.fullmatch(_ENTRY_KEY if cap is None else r"[0-9a-f]{32}", input_id):
        raise _refusal()

    def change(current: dict[str, int]) -> None:
        if cap is None:
            current.pop(input_id, None)
        else:
            if input_id not in current and len(current) >= MAX_OUTSTANDING_INPUTS:
                raise _full()
            current[input_id] = min(current.get(input_id, cap), cap)

    _update_entries(store, session_id, change, reserve=cap is not None)


def collapse_inputs(
    store: ConversationStore, session_id: str, input_ids: list[str], marker: str
) -> None:
    """Keep a candidate end capped in one slot until its next input proves finality."""
    if (
        not re.fullmatch(r"@[0-9a-f]{32}", marker)
        or len(input_ids) > MAX_OUTSTANDING_INPUTS
        or any(not re.fullmatch(_ENTRY_KEY, value) for value in input_ids)
    ):
        raise _refusal()

    def change(current: dict[str, int]) -> None:
        caps = [current.pop(value) for value in set(input_ids) if value in current]
        if caps:
            current[marker] = min([*caps, current.get(marker, LEVEL_EDIT)])

    _update_entries(store, session_id, change)


def _update_entries(
    store: ConversationStore,
    session_id: str,
    change: Callable[[dict[str, int]], None],
    *,
    reserve: bool = False,
) -> None:
    try:
        if type(store).replace_label_if is ConversationStore.replace_label_if:
            raise _refusal()  # Concurrent writers need the store's atomic implementation.
        for _ in range(CAS_ATTEMPTS):
            previous = store.get_labels(session_id, (FORWARDED_INPUT_CAP_LABEL,)).get(
                FORWARDED_INPUT_CAP_LABEL
            )
            current = entries(previous)
            change(current)
            value = json.dumps(current, sort_keys=True, separators=(",", ":")) if current else None
            if value is not None and len(value) > LABEL_VALUE_MAX_LEN:
                raise _full() if reserve else _refusal()
            if value == previous or store.replace_label_if(
                session_id, FORWARDED_INPUT_CAP_LABEL, expected=previous, value=value
            ):
                return
    except OmnigentError:
        raise
    except Exception as exc:
        raise _refusal() from exc
    raise _refusal()


async def terminal_input(
    app: Any,
    store: ConversationStore,
    session_id: str,
    event: Mapping[str, Any],
    owner: str | None,
) -> None:
    """Handle a trusted relay event on the replica that received it; off does no I/O."""
    import asyncio

    if not enabled(app, owner) or event.get("type") not in (
        TERMINAL_INPUT_EVENTS | {"input.native_turn_ended", "input.native_turn_candidate"}
    ):
        return
    if event.get("type") == "input.native_turn_candidate":
        input_ids, marker = event.get("input_ids"), event.get("marker")
        if (
            isinstance(input_ids, list)
            and all(isinstance(value, str) for value in input_ids)
            and isinstance(marker, str)
        ):
            await asyncio.to_thread(collapse_inputs, store, session_id, input_ids, marker)
        return
    input_id = event.get("input_stable_id")
    if not isinstance(input_id, str):
        return
    await asyncio.to_thread(finish_input, store, session_id, input_id)
