"""Keep forwarded inputs capped until their own terminal events arrive."""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from omnigent.db.db_models import LABEL_VALUE_MAX_LEN
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.session_level_cap import (
    FORWARDED_INPUT_CAP_LABEL,
    FORWARDED_INPUTS_CLOSED_LABEL,
    TURN_LEVEL_CAP_LABEL,
)
from omnigent.stores.conversation_store import (
    PENDING_INPUT_RESPONSE_ID,
    ConcurrentLabelInsert,
    ConversationStore,
    LabelChange,
)

_logger = logging.getLogger(__name__)

MAX_OUTSTANDING_INPUTS = 6
CAS_ATTEMPTS = 8
# An input's id, a candidate end's marker ("@") or an input still being saved ("+").
_ENTRY_KEY = r"[+@]?[0-9a-f]{32}"
# Older writers mark a reservation with "+" until they finish saving the input.
_SAVING = "+"
REMEDY = (
    "This session is capped by an earlier Slack request. "
    "Starting the Lead again clears it. /clear also works once the Slack request has finished."
)
TERMINAL_INPUT_EVENTS = frozenset(
    {"response.completed", "response.failed", "response.cancelled", "response.incomplete"}
)


def enabled(app: Any, owner_id: str | None) -> bool:
    """Check the deployment's forwarded cap switch, then Factory for *owner_id*.

    Runs before any cap storage work. A switch that can't be read raises instead of
    counting as off.
    """
    return deployment_enabled(app) and app.state.factory.enabled_for(owner_id)


def deployment_enabled(app: Any) -> bool:
    """Check the deployment gates before resolving a capped session's owner."""
    factory = getattr(app.state, "factory", None)
    switch = getattr(app.state, "factory_forwarded_caps_enabled", None)
    return bool(
        factory is not None and factory.may_be_enabled() and switch is not None and switch()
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


def cap_not_preserved() -> OmnigentError:
    """The refusal for a capped message whose cap can't be kept, when sent or queued."""
    return OmnigentError("The source session's cap cannot be preserved", code=ErrorCode.FORBIDDEN)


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


def _input_change(input_id: str, cap: int) -> Callable[[dict[str, int]], None]:
    if (
        not re.fullmatch(r"[0-9a-f]{32}", input_id)
        or type(cap) is not int
        or cap not in (LEVEL_READ, LEVEL_EDIT)
    ):
        raise _refusal()

    def change(current: dict[str, int]) -> None:
        old = current.pop(_SAVING + input_id, cap)
        if input_id not in current and len(current) >= MAX_OUTSTANDING_INPUTS:
            raise _full()
        current[input_id] = min(old, current.get(input_id, cap), cap)

    return change


def _serialized(current: dict[str, int], *, reserve: bool) -> str | None:
    value = json.dumps(current, sort_keys=True, separators=(",", ":")) if current else None
    if value is not None and len(value) > LABEL_VALUE_MAX_LEN:
        raise _full() if reserve else _refusal()
    return value


async def write_with_input_cap[T](
    store: ConversationStore, session_id: str, input_id: str, cap: int, write: Callable[..., T]
) -> T:
    """Reserve in the input transaction; retry once to drain legacy pre-save slots."""
    change = _input_change(input_id, cap)

    def apply(written: str | None) -> str | None:
        current = entries(written)
        change(current)
        return _serialized(current, reserve=True)

    label_change = LabelChange(FORWARDED_INPUT_CAP_LABEL, apply)

    def perform() -> T:
        try:
            return write(label_change=label_change)
        except ConcurrentLabelInsert:
            pass  # The entire input transaction rolled back. Retry against the winning value.
        except OmnigentError as error:
            if error.code != ErrorCode.FACTORY_ROUTER_UNAVAILABLE:
                raise
            reclaim_legacy_slots()

        try:
            return write(label_change=label_change)
        except ConcurrentLabelInsert as error:
            raise OmnigentError(
                "Another writer reserved a forwarded input concurrently; retry on a later poll.",
                code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE,
            ) from error

    def reclaim_legacy_slots() -> None:
        # Older servers can leave pre-save reservations behind. Reclaim only those
        # without a queued capped input, and retry the rolled-back write once.
        def reclaim(current: dict[str, int]) -> None:
            for key in list(current):
                if key.startswith(_SAVING) and not _queued_with_cap(store, session_id, key[1:]):
                    del current[key]

        _update_entries(store, session_id, reclaim)

    return await to_thread_joined(perform)


def reserve_input(store: ConversationStore, session_id: str, input_id: str, cap: int) -> None:
    _update_entries(store, session_id, _input_change(input_id, cap), reserve=True)


def finish_input(store: ConversationStore, session_id: str, input_id: str) -> None:
    """Remove only this input; duplicates cannot remove a later input's cap."""
    if not re.fullmatch(_ENTRY_KEY, input_id):
        raise _refusal()

    def remove(current: dict[str, int]) -> None:
        current.pop(input_id, None)
        current.pop(_SAVING + input_id, None)

    _update_entries(store, session_id, remove)


def _queued_with_cap(store: ConversationStore, session_id: str, input_id: str) -> bool:
    item = store.get_item(session_id, input_id)
    return (
        item is not None
        and item.response_id == PENDING_INPUT_RESPONSE_ID
        and getattr(getattr(item.data, "startup_options", None), "factory_level_cap", None)
        is not None
    )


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
        # An input's own id also covers its enqueue's entry, as in ``finish_input``.
        keys = {*input_ids, *(_SAVING + value for value in input_ids if value[0] != "@")}
        caps = [current.pop(key) for key in keys if key in current]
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
        # Concurrent writers need an atomic implementation. Read through the instance, so a
        # proxy that forwards attribute reads to such a store counts as one.
        if not getattr(store, "atomic_label_cas", False):
            raise _refusal()
        for _ in range(CAS_ATTEMPTS):
            previous = store.get_labels(session_id, (FORWARDED_INPUT_CAP_LABEL,)).get(
                FORWARDED_INPUT_CAP_LABEL
            )
            current = entries(previous)
            change(current)
            value = _serialized(current, reserve=reserve)
            if value == previous or store.replace_label_if(
                session_id, FORWARDED_INPUT_CAP_LABEL, expected=previous, value=value
            ):
                return
    except OmnigentError:
        raise
    except Exception as exc:
        raise _refusal() from exc
    raise _refusal()


def close_for_continuation(store: ConversationStore, session_id: str, token: str) -> None:
    """Close *session_id*'s queue to capped inputs before a native continuation reads it.

    A ``/clear`` at the prompt proves every earlier turn ended, so candidate markers and
    inputs with their receipt, or no longer saved, are dropped. Any other outstanding input
    may still run, so the continuation is refused and the session keeps running capped.

    The closure is written before the entries and saved inputs are read, and a capped
    claim reads it after its own transition, so one always sees the other. Every read
    here goes to the database, never to a cached conversation.

    :param token: The closure's value, which only :func:`release_closure` with the same
        value removes.
    :raises OmnigentError: ``CONFLICT`` while another continuation holds the closure or a
        forwarded input may still run.
    """
    if not store.replace_label_if(
        session_id, FORWARDED_INPUTS_CLOSED_LABEL, expected=None, value=token
    ):
        _logger.warning("Session %s is still closed by an earlier continuation", session_id)
        raise OmnigentError(
            "This session is already moving to a new conversation; try again shortly.",
            code=ErrorCode.CONFLICT,
        )
    try:
        written = store.get_labels(session_id, (FORWARDED_INPUT_CAP_LABEL,)).get(
            FORWARDED_INPUT_CAP_LABEL
        )
        finished, outstanding = set(), set()
        for key in entries(written):
            item = None if key.startswith("@") else store.get_item(session_id, key.lstrip("+"))
            if item is None or item.response_id != PENDING_INPUT_RESPONSE_ID:
                finished.add(key)
            else:
                outstanding.add(key)

        def drop(current: dict[str, int]) -> None:
            for key in finished:
                current.pop(key, None)

        if finished:
            _update_entries(store, session_id, drop)
        if outstanding:
            raise OmnigentError(
                "This session can't move to a new conversation while a Slack request is "
                f"outstanding. {REMEDY}",
                code=ErrorCode.CONFLICT,
            )
    except BaseException:
        release_closure(store, session_id, token)
        raise


async def close_request_for_continuation(
    request: Any, store: ConversationStore, session_id: str
) -> None:
    """Close *session_id*'s queue for the continuation *request* creates.

    The closure's value is recorded on the request before it's written, and the write
    finishes even if the request is cancelled, so the create's failure handling
    (:func:`release_request_closure`) can always reopen the queue.
    """
    from omnigent.inner._subprocess_lifecycle import to_thread_joined

    token = uuid.uuid4().hex
    request.state.factory_inputs_closure = (session_id, token)
    await to_thread_joined(close_for_continuation, store, session_id, token)


def release_closure(store: ConversationStore, session_id: str, token: str) -> None:
    """Reopen the queue, only if this continuation's closure is still the one set."""
    store.replace_label_if(session_id, FORWARDED_INPUTS_CLOSED_LABEL, expected=token, value=None)


async def release_request_closure(request: Any, store: ConversationStore) -> None:
    """Reopen the queue a continuation closed in *request*, when its create failed."""
    import asyncio

    state = getattr(request, "state", None)
    if state is None:
        return
    held = getattr(state, "factory_inputs_closure", None)
    if held is None:
        return
    state.factory_inputs_closure = None
    session_id, token = held
    try:
        await asyncio.shield(asyncio.to_thread(release_closure, store, session_id, token))
    except Exception:
        # The create's own error matters more; the queue stays closed, which is logged.
        _logger.exception("Could not reopen session %s after a failed continuation", session_id)


def inputs_closed(store: ConversationStore, session_id: str) -> bool:
    """Whether a continuation has closed the queue, read from the database."""
    return FORWARDED_INPUTS_CLOSED_LABEL in store.get_labels(
        session_id, (FORWARDED_INPUTS_CLOSED_LABEL,)
    )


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
