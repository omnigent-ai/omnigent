"""Durable outstanding-input caps, independent of turn order or process-local state."""

from __future__ import annotations

import asyncio
import json
import re
import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import event as db_event
from starlette.datastructures import Headers

from omnigent.db.db_models import current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.factory_turn_cap import (
    MAX_OUTSTANDING_INPUTS,
    close_request_for_continuation,
    collapse_inputs,
    effective_level_cap,
    entries,
    finish_input,
    release_request_closure,
    reserve_input,
    terminal_input,
)
from omnigent.server.schemas import SessionEventInput
from omnigent.server.startup_inputs import (
    STARTUP_LABEL,
    ManagedStartupInputs,
    StartupInputContext,
)
from omnigent.session_level_cap import (
    FORWARDED_INPUT_CAP_LABEL,
    FORWARDED_INPUTS_CLOSED_LABEL,
    TURN_LEVEL_CAP_LABEL,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.statements import recorded_statements


@pytest.fixture
def capped_input(db_uri: str) -> tuple[SqlAlchemyConversationStore, str]:
    store = SqlAlchemyConversationStore(db_uri)
    return store, store.create_conversation(agent_id="a" * 32).id


@pytest.mark.parametrize("session_cap,actor_cap", [(None, None), (1, None), (None, "1")])
def test_one_effective_cap_preserves_every_lower_level(session_cap, actor_cap):
    labels = {FORWARDED_INPUT_CAP_LABEL: json.dumps({"a" * 32: LEVEL_EDIT})}
    if session_cap is not None:
        labels[TURN_LEVEL_CAP_LABEL] = str(session_cap)
    assert effective_level_cap(
        labels, forwarded=True, actor={"level_cap": actor_cap} if actor_cap else None
    ) == (LEVEL_READ if session_cap or actor_cap else LEVEL_EDIT)


@pytest.mark.parametrize(
    "written",
    [
        "",
        "[]",
        '{"bad":2}',
        '{"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa":true}',
        '{"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa":3}',
    ],
)
def test_damaged_outstanding_metadata_refuses(written: str):
    with pytest.raises(OmnigentError, match="cannot be saved or read"):
        effective_level_cap({FORWARDED_INPUT_CAP_LABEL: written}, forwarded=True)
    assert effective_level_cap({FORWARDED_INPUT_CAP_LABEL: written}, forwarded=False) is None


def test_cas_retry_keeps_a_concurrent_input(capped_input, db_uri, monkeypatch):
    store, sid = capped_input
    reserve_input(store, sid, "a" * 32, LEVEL_EDIT)
    other_replica = SqlAlchemyConversationStore(db_uri)
    replace = store.replace_label_if
    raced = False

    def replace_after_another_writer(*args, **kwargs):
        nonlocal raced
        if not raced:
            raced = True
            reserve_input(other_replica, sid, "b" * 32, LEVEL_EDIT)
        return replace(*args, **kwargs)

    monkeypatch.setattr(store, "replace_label_if", replace_after_another_writer)
    finish_input(store, sid, "a" * 32)
    assert entries(
        other_replica.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,)).get(FORWARDED_INPUT_CAP_LABEL)
    ) == {"b" * 32: LEVEL_EDIT}
    finish_input(other_replica, sid, "a" * 32)
    assert entries(
        store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,)).get(FORWARDED_INPUT_CAP_LABEL)
    ) == {"b" * 32: LEVEL_EDIT}

    # A deployment's metering proxy forwards attribute reads to the real store and has no
    # class-level methods of its own; it must still count as atomic, or every forward fails.
    class ForwardingProxy:
        def __init__(self, inner: SqlAlchemyConversationStore) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> object:
            return getattr(self._inner, name)

    reserve_input(ForwardingProxy(other_replica), sid, "c" * 32, LEVEL_EDIT)  # type: ignore[arg-type]
    assert entries(
        store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,)).get(FORWARDED_INPUT_CAP_LABEL)
    ) == {"b" * 32: LEVEL_EDIT, "c" * 32: LEVEL_EDIT}


def test_stale_entries_count_toward_the_bound(capped_input):
    store, sid = capped_input
    # Maximum-width opaque markers and full input ids share the six-entry budget.
    full = {
        ("@" if n % 2 else "") + f"{n:032x}": LEVEL_EDIT for n in range(MAX_OUTSTANDING_INPUTS)
    }
    written = json.dumps(full, separators=(",", ":"))
    assert MAX_OUTSTANDING_INPUTS == 6 and len(written) <= 256
    store.set_labels(sid, {FORWARDED_INPUT_CAP_LABEL: written})
    with pytest.raises(OmnigentError, match="Starting the Lead again"):
        reserve_input(store, sid, "f" * 32, LEVEL_EDIT)
    assert (
        entries(store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL])
        == full
    )


def test_a_serialized_size_overflow_is_retryable_without_a_partial_write(
    capped_input, monkeypatch
):
    from omnigent.server import factory_turn_cap

    store, sid = capped_input
    monkeypatch.setattr(factory_turn_cap, "LABEL_VALUE_MAX_LEN", 1)
    with pytest.raises(OmnigentError) as refused:
        reserve_input(store, sid, "a" * 32, LEVEL_EDIT)
    assert refused.value.code == ErrorCode.FACTORY_ROUTER_UNAVAILABLE
    assert store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,)) == {}


def test_a_candidate_keeps_the_lowest_cap_and_makes_room_for_another_forward(capped_input):
    store, sid = capped_input
    for n in range(MAX_OUTSTANDING_INPUTS):
        reserve_input(store, sid, f"{n:032x}", LEVEL_READ if n == 0 else LEVEL_EDIT)
    marker = "@" + "a" * 32
    collapse_inputs(store, sid, [f"{n:032x}" for n in range(MAX_OUTSTANDING_INPUTS)], marker)
    assert entries(
        store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL]
    ) == {marker: LEVEL_READ}
    # One full marker plus five full stable ids still fits the existing label.
    for n in range(6, 11):
        reserve_input(store, sid, f"{n:032x}", LEVEL_EDIT)
    written = store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL]
    assert len(written) <= 256 and len(entries(written)) == MAX_OUTSTANDING_INPUTS
    with pytest.raises(OmnigentError):
        reserve_input(store, sid, "f" * 32, LEVEL_EDIT)
    finish_input(store, sid, "a" * 32)  # A receipt for an old full id proves no finality.
    assert marker in entries(
        store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL]
    )
    finish_input(store, sid, marker)
    reserve_input(store, sid, "f" * 32, LEVEL_EDIT)
    assert (
        effective_level_cap(store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,)), forwarded=True)
        == LEVEL_EDIT
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("off", ["factory", "owner", "switch"])
async def test_an_end_while_off_does_no_cap_io_and_leaves_a_safe_overcap(
    capped_input, db_uri, off
):
    store, sid = capped_input
    reserve_input(store, sid, "a" * 32, LEVEL_EDIT)
    app = SimpleNamespace(
        state=SimpleNamespace(
            factory=SimpleNamespace(
                may_be_enabled=lambda: off != "factory", enabled_for=lambda _owner: off != "owner"
            ),
            factory_forwarded_caps_enabled=lambda: off != "switch",
        )
    )
    with recorded_statements(engines=[store._engine]) as statements:
        for event in (
            {"type": "response.completed", "input_stable_id": "a" * 32},
            {
                "type": "input.native_turn_candidate",
                "input_ids": ["a" * 32],
                "marker": "@" + "b" * 32,
            },
            {"type": "input.native_turn_ended", "input_stable_id": "a" * 32},
        ):
            await terminal_input(app, store, sid, event, "owner@example.com")
    assert statements == []
    restored = SqlAlchemyConversationStore(db_uri).get_conversation(sid)
    assert restored is not None
    assert effective_level_cap(restored.labels, forwarded=True) == LEVEL_EDIT


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["completed", "failed", "cancelled", "incomplete"])
async def test_only_its_own_terminal_event_clears_an_input_on_another_replica(
    capped_input, db_uri, end
):
    store, sid = capped_input
    reserve_input(store, sid, "a" * 32, LEVEL_EDIT)
    reserve_input(store, sid, "b" * 32, LEVEL_EDIT)
    app = SimpleNamespace(
        state=SimpleNamespace(
            factory=SimpleNamespace(may_be_enabled=lambda: True, enabled_for=lambda _owner: True),
            factory_forwarded_caps_enabled=lambda: True,
        )
    )
    replica = SqlAlchemyConversationStore(db_uri)
    for event in (
        {"type": "response.in_progress", "input_stable_id": "a" * 32},
        {"type": "response.completed"},
        {"type": "response.completed", "input_stable_id": "c" * 32},
    ):
        await terminal_input(app, replica, sid, event, "owner@example.com")
    assert (
        len(
            entries(store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL])
        )
        == 2
    )
    for _ in range(2):
        await terminal_input(
            app,
            replica,
            sid,
            {"type": f"response.{end}", "input_stable_id": "a" * 32},
            "owner@example.com",
        )
    assert entries(
        store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL]
    ) == {"b" * 32: LEVEL_EDIT}
    await terminal_input(
        app,
        replica,
        sid,
        {"type": f"response.{end}", "input_stable_id": "b" * 32},
        "owner@example.com",
    )
    assert store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,)) == {}


@pytest.mark.asyncio
async def test_unsavable_cap_refuses_before_the_input_is_saved(capped_input, monkeypatch):
    store, sid = capped_input
    inputs = ManagedStartupInputs(store, None)
    store.set_labels(sid, {FORWARDED_INPUT_CAP_LABEL: "damaged"})
    event = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "Investigate."}]},
    )
    with pytest.raises(OmnigentError, match="cannot be saved or read"):
        await inputs.enqueue(
            sid, event, user_id=None, headers=Headers(), first=False, factory_level_cap=LEVEL_EDIT
        )
    assert store.list_pending_inputs(sid) == []


def _forwarded_caps_app() -> SimpleNamespace:
    return SimpleNamespace(
        state=SimpleNamespace(
            factory=SimpleNamespace(may_be_enabled=lambda: True, enabled_for=lambda _owner: True),
            factory_forwarded_caps_enabled=lambda: True,
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["cancelled-save", "lost-commit", "late-commit"])
async def test_input_and_cap_are_published_together_at_commit(capped_input, monkeypatch, outcome):
    store, sid = capped_input
    engine = store._conv_engine
    commit = engine.dialect.do_commit
    entered, resume = threading.Event(), threading.Event()
    reserve_input(store, sid, "c" * 32, LEVEL_READ)
    input_id = "a" * 32
    event = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "stable_id": input_id,
            "content": [{"type": "input_text", "text": "Investigate."}],
        },
    )

    def mark_input_insert(connection, cursor, statement, parameters, context, executemany):
        if "INSERT INTO conversation_items" in statement:
            connection.info["pause_input_commit"] = True

    def commit_input(connection):
        if not connection.info.pop("pause_input_commit", False):
            commit(connection)
            return
        entered.set()
        assert resume.wait(10)
        commit(connection)
        if outcome == "lost-commit":
            raise RuntimeError("Commit acknowledgement lost")

    def caps():
        return entries(
            store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL]
        )

    monkeypatch.setattr(engine.dialect, "do_commit", commit_input)
    db_event.listen(engine, "after_cursor_execute", mark_input_insert)
    enqueue = asyncio.create_task(
        ManagedStartupInputs(store, None).enqueue(
            sid, event, user_id=None, headers=Headers(), first=False, factory_level_cap=LEVEL_EDIT
        )
    )
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        if outcome == "cancelled-save":
            enqueue.cancel()
        if outcome == "late-commit":
            assert store.list_pending_inputs(sid) == []
            assert caps() == {"c" * 32: LEVEL_READ}
    except BaseException:
        resume.set()
        await enqueue
        raise
    finally:
        resume.set()
        db_event.remove(engine, "after_cursor_execute", mark_input_insert)
    if outcome == "lost-commit":
        with pytest.raises(RuntimeError, match="acknowledgement lost"):
            await enqueue
    elif outcome == "cancelled-save":
        with pytest.raises(asyncio.CancelledError):
            await enqueue
    else:
        assert (await enqueue).id == input_id
    assert [item.id for item in store.list_pending_inputs(sid)] == [input_id]
    assert caps() == {"c" * 32: LEVEL_READ, input_id: LEVEL_EDIT}
    if outcome == "late-commit":
        context = StartupInputContext(
            _forwarded_caps_app(), Headers(), None, input_id, factory_level_cap=LEVEL_EDIT
        )
        assert await context.claim(store, sid)
        assert caps() == {"c" * 32: LEVEL_READ, input_id: LEVEL_EDIT}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "failed-insert",
        "sent-before-cleanup",
    ],
)
async def test_a_failed_enqueue_keeps_a_reservation_only_for_a_saved_input(
    capped_input, monkeypatch, failure
):
    """A reservation whose input was never saved would cap the session and hold a slot for
    good, since no terminal event can remove it. A saved input stays capped, even when it
    was sent, and its queue row replaced, before the caller learned about the failure."""
    from omnigent.entities.conversation import MessageData, NewConversationItem

    store, sid = capped_input
    inputs = ManagedStartupInputs(store, None)
    app = _forwarded_caps_app()
    loop = asyncio.get_running_loop()
    reserve_input(store, sid, "c" * 32, LEVEL_READ)
    event = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "Investigate."}]},
    )
    append = store.append
    sent: list[str] = []

    def outstanding() -> dict[str, int]:
        return entries(
            store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL]
        )

    async def fail_once() -> None:
        def failing_append(session_id, items, **kwargs):
            if failure == "sent-before-cleanup":
                append(session_id, items, **kwargs)
                # A queue worker sends the input, and its native receipt replaces the
                # queue row under another id, before this enqueue reports its error.
                [item] = items
                sent.append(item.stable_id)
                context = StartupInputContext(
                    app, Headers(), None, item.stable_id, factory_level_cap=LEVEL_EDIT
                )
                claim = asyncio.run_coroutine_threadsafe(context.claim(store, sid), loop)
                assert claim.result(5)
                append(
                    sid,
                    [
                        NewConversationItem(
                            type="message",
                            response_id="turn_" + "d" * 32,
                            data=MessageData(
                                role="user",
                                content=[{"type": "input_text", "text": "Investigate."}],
                            ),
                            stable_id="d" * 32,
                            replaces_pending_id=item.stable_id,
                        )
                    ],
                )
            raise RuntimeError("The database connection was lost")

        monkeypatch.setattr(store, "append", failing_append)
        with pytest.raises(RuntimeError, match="connection was lost"):
            await inputs.enqueue(
                sid,
                event,
                user_id=None,
                headers=Headers(),
                first=False,
                factory_level_cap=LEVEL_EDIT,
            )
        monkeypatch.setattr(store, "append", append)

    await fail_once()
    if failure == "sent-before-cleanup":
        assert store.list_pending_inputs(sid) == []
        assert store.get_item(sid, sent[0]) is None
        assert outstanding() == {"c" * 32: LEVEL_READ, sent[0]: LEVEL_EDIT}
        return
    assert store.list_pending_inputs(sid) == []
    assert outstanding() == {"c" * 32: LEVEL_READ}
    # Retries come with fresh ids, so unsaved inputs must not use up the set's slots.
    for _ in range(MAX_OUTSTANDING_INPUTS):
        await fail_once()
    saved = await inputs.enqueue(
        sid, event, user_id=None, headers=Headers(), first=False, factory_level_cap=LEVEL_EDIT
    )
    assert outstanding() == {"c" * 32: LEVEL_READ, saved.id: LEVEL_EDIT}


@pytest.mark.asyncio
async def test_a_full_set_drops_the_entries_of_inputs_never_saved(capped_input):
    """Entries left by enqueues that died before saving their input must not hold the set
    full for good. An enqueue's entry still counts toward the cap like any other."""
    store, sid = capped_input
    assert (
        effective_level_cap(
            {FORWARDED_INPUT_CAP_LABEL: json.dumps({"+" + "d" * 32: 1})}, forwarded=True
        )
        == 1
    )
    inputs = ManagedStartupInputs(store, None)
    event = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "Investigate."}]},
    )

    async def enqueue():
        return await inputs.enqueue(
            sid, event, user_id=None, headers=Headers(), first=False, factory_level_cap=LEVEL_EDIT
        )

    queued = await enqueue()
    # The queued input keeps a tentative entry, as after a save whose result was lost.
    unsaved = {"+" + f"{n:032x}": LEVEL_EDIT for n in range(MAX_OUTSTANDING_INPUTS - 2)}
    store.set_labels(
        sid,
        {
            FORWARDED_INPUT_CAP_LABEL: json.dumps(
                {"c" * 32: LEVEL_READ, "+" + queued.id: LEVEL_EDIT, **unsaved}
            )
        },
    )
    later = await enqueue()
    written = store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL]
    assert entries(written) == {
        "c" * 32: LEVEL_READ,
        "+" + queued.id: LEVEL_EDIT,
        later.id: LEVEL_EDIT,
    }
    # An input's own end also removes its enqueue's entry, if no claim replaced it.
    finish_input(store, sid, queued.id)
    written = store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL]
    assert entries(written) == {"c" * 32: LEVEL_READ, later.id: LEVEL_EDIT}


@pytest.mark.asyncio
async def test_claim_preserves_concurrent_legacy_postgres_reservation(capped_input):
    from sqlalchemy import event, insert

    from omnigent.db.db_models import SqlConversationLabel

    store, sid = capped_input
    engine = store._conv_engine
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL does not lock an absent label with SELECT FOR UPDATE")
    message = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "Investigate."}]},
    )
    saved = await ManagedStartupInputs(store, None).enqueue(
        sid, message, user_id=None, headers=Headers(), first=False, factory_level_cap=LEVEL_EDIT
    )
    finish_input(store, sid, saved.id)
    legacy = {"+" + "c" * 32: LEVEL_READ}
    reads = 0

    def insert_after_read(connection, cursor, statement, parameters, context, executemany):
        nonlocal reads
        if "conversation_labels" not in statement or "FOR UPDATE" not in statement:
            return
        reads += 1
        if reads == 1:
            # The older writer inserts directly without taking the conversation lock.
            with engine.begin() as other:
                other.execute(
                    insert(SqlConversationLabel).values(
                        workspace_id=current_workspace_id(),
                        conversation_id=sid,
                        key=FORWARDED_INPUT_CAP_LABEL,
                        value=json.dumps(legacy),
                        updated_at=1,
                    )
                )

    context = StartupInputContext(
        _forwarded_caps_app(), Headers(), None, saved.id, factory_level_cap=LEVEL_EDIT
    )
    event.listen(engine, "after_cursor_execute", insert_after_read)
    try:
        assert await context.claim(store, sid)
    finally:
        event.remove(engine, "after_cursor_execute", insert_after_read)
    assert reads == 2
    assert store.get_item(sid, saved.id).status == "incomplete"
    assert entries(
        store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL]
    ) == {**legacy, saved.id: LEVEL_EDIT}


@pytest.mark.asyncio
async def test_full_cap_rolls_back_claim_and_leaves_input_retryable(capped_input):
    store, sid = capped_input
    inputs = ManagedStartupInputs(store, None)
    event = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "Investigate."}]},
    )
    saved = await inputs.enqueue(
        sid, event, user_id=None, headers=Headers(), first=False, factory_level_cap=LEVEL_EDIT
    )
    # A replica still using pre-save reservations can leave a queued input without its slot.
    full = {f"{index:032x}": LEVEL_EDIT for index in range(MAX_OUTSTANDING_INPUTS)}
    store.set_labels(sid, {FORWARDED_INPUT_CAP_LABEL: json.dumps(full)})
    context = StartupInputContext(
        _forwarded_caps_app(), Headers(), None, saved.id, factory_level_cap=LEVEL_EDIT
    )
    assert not await context.claim(store, sid)
    assert context.deferred
    assert store.get_item(sid, saved.id).status == "in_progress"
    assert (
        entries(store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL])
        == full
    )
    finish_input(store, sid, next(iter(full)))
    assert await context.claim(store, sid)
    assert store.get_item(sid, saved.id).status == "incomplete"
    assert (
        entries(store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL])[
            saved.id
        ]
        == LEVEL_EDIT
    )


# A committed claim cancelled before submission requeues unless Stop has settled startup.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cap", "race"),
    [
        (LEVEL_EDIT, None),
        (None, None),
        (LEVEL_EDIT, "requeue-fails"),
        (LEVEL_EDIT, "stop-wins-the-race"),
    ],
    ids=["capped", "uncapped", "requeue-fails", "stop-wins-the-race"],
)
async def test_a_claim_cancelled_after_it_commits_leaves_its_input_queued(capped_input, cap, race):
    import sqlalchemy as sa
    from sqlalchemy.exc import OperationalError

    store, sid = capped_input
    inputs = ManagedStartupInputs(store, None)
    event = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "Investigate."}]},
    )
    saved = await inputs.enqueue(
        sid, event, user_id=None, headers=Headers(), first=False, factory_level_cap=cap
    )
    context = StartupInputContext(
        _forwarded_caps_app(), Headers(), None, saved.id, factory_level_cap=cap
    )
    reached, release = threading.Event(), threading.Event()
    updates: list[str] = []
    claim_committed: list[bool] = []
    stopped: list[bool] = []

    def after_claim_commits(_conn: object) -> None:
        if updates and not claim_committed:
            claim_committed.append(True)

    def hold_claim(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        # Another replica's Stop commits just before the requeue's transaction starts.
        if (
            race == "stop-wins-the-race"
            and claim_committed
            and not stopped
            and _opens_conversation_write(statement)
        ):
            stopped.append(True)
            store.settle_pending_inputs(sid, cancel=True)
        # Pause the claim's own transition, so the cancel lands while its thread still runs.
        if statement.lstrip().upper().startswith("UPDATE") and "conversation_items" in statement:
            updates.append(statement)
            if len(updates) == 1:
                reached.set()
                release.wait(30)
            elif race == "requeue-fails":
                raise OperationalError(statement, {}, Exception("the requeue write failed"))

    db_event.listen(sa.Engine, "before_cursor_execute", hold_claim)
    db_event.listen(sa.Engine, "commit", after_claim_commits)
    try:
        claim = asyncio.create_task(context.claim(store, sid))
        assert await asyncio.to_thread(reached.wait, 30)
        claim.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await claim
    finally:
        db_event.remove(sa.Engine, "before_cursor_execute", hold_claim)
        db_event.remove(sa.Engine, "commit", after_claim_commits)
    if race is None:
        assert store.get_item(sid, saved.id).status == "in_progress"
        assert await context.claim(store, sid)
        return
    # A failed requeue is logged, and a stop that won keeps the input: either way the cancel
    # propagates, the input stays claimed, and no later claim can deliver it.
    assert store.get_item(sid, saved.id).status == "incomplete"
    assert not await context.claim(store, sid)
    if race == "stop-wins-the-race":
        assert stopped and store.get_labels(sid, (STARTUP_LABEL,))[STARTUP_LABEL] == "cancelled"


def _opens_conversation_write(statement: str) -> bool:
    """Whether *statement* starts a write transaction: SQLite's BEGIN, or a row lock elsewhere."""
    upper = statement.upper().strip()
    return upper == "BEGIN IMMEDIATE" or (
        re.search(r"\bFROM CONVERSATIONS\b", upper) is not None and "FOR UPDATE" in upper
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("original_cap", [None, LEVEL_EDIT])
async def test_conflicting_retry_preserves_original_cap(capped_input, original_cap):
    store, sid = capped_input
    inputs = ManagedStartupInputs(store, None)
    event = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "stable_id": "a" * 32,
            "content": [{"type": "input_text", "text": "Original"}],
        },
    )
    options = {"user_id": None, "headers": Headers(), "first": False}
    await inputs.enqueue(sid, event, factory_level_cap=original_cap, **options)
    before = store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))
    with pytest.raises(OmnigentError, match="different message"):
        await inputs.enqueue(sid, event, factory_level_cap=LEVEL_READ, **options)
    assert store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,)) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("end_after_state_read", [False, True])
async def test_an_input_that_ends_before_its_enqueue_returns_is_not_capped_again(
    capped_input, monkeypatch, end_after_state_read
):
    """A worker can finish while enqueue still holds a snapshot of the queued input."""
    store, sid = capped_input
    inputs = ManagedStartupInputs(store, None)
    app = _forwarded_caps_app()
    loop = asyncio.get_running_loop()
    input_id = "a" * 32
    engine = store._conv_engine
    commit = engine.dialect.do_commit
    pending_insert = threading.local()
    published = ended = False

    def claim_and_finish():
        nonlocal ended
        ended = True
        context = StartupInputContext(app, Headers(), None, input_id, factory_level_cap=LEVEL_EDIT)
        assert asyncio.run_coroutine_threadsafe(context.claim(store, sid), loop).result(5)
        assert store.transition_pending_input(sid, input_id, expected="incomplete", status=None)
        finish_input(store, sid, input_id)

    def after_statement(connection, cursor, statement, parameters, context, executemany):
        if "INSERT INTO conversation_items" in statement:
            pending_insert.seen = True
        if (
            published
            and not ended
            and statement.lstrip().startswith("SELECT")
            and ("FROM conversation_items" in statement or "FROM conversations" in statement)
        ):
            claim_and_finish()

    def commit_input(connection):
        nonlocal published
        commit(connection)
        if getattr(pending_insert, "seen", False) and not published:
            pending_insert.seen = False
            if end_after_state_read:
                # Reclamation can remove an old writer's tentative slot before confirmation.
                finish_input(store, sid, "+" + input_id)
                published = True
            else:
                published = True
                claim_and_finish()

    monkeypatch.setattr(engine.dialect, "do_commit", commit_input)
    db_event.listen(engine, "after_cursor_execute", after_statement)
    event = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "stable_id": input_id,
            "content": [{"type": "input_text", "text": "Investigate."}],
        },
    )
    try:
        await inputs.enqueue(
            sid, event, user_id=None, headers=Headers(), first=False, factory_level_cap=LEVEL_EDIT
        )
    finally:
        db_event.remove(engine, "after_cursor_execute", after_statement)
    assert ended
    assert FORWARDED_INPUT_CAP_LABEL not in store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))


@pytest.mark.asyncio
@pytest.mark.parametrize("requester", ["owner@example.com", "manager@example.com"])
async def test_saved_cap_survives_a_queue_restart_and_is_bound_before_dispatch(
    capped_input, db_uri, requester
):
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    store, sid = capped_input
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.grant("owner@example.com", sid, LEVEL_OWNER)
    event = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "Investigate."}],
            "startup_options": {"factory_level_cap": LEVEL_READ},
        },
    )
    saved = await ManagedStartupInputs(store, None).enqueue(
        sid, event, user_id=requester, headers=Headers(), first=False, factory_level_cap=LEVEL_EDIT
    )
    replica = SqlAlchemyConversationStore(db_uri)
    recovered = ManagedStartupInputs(replica, None)
    app = SimpleNamespace(
        state=SimpleNamespace(
            factory=SimpleNamespace(
                may_be_enabled=lambda: True, enabled_for=lambda owner: owner == "owner@example.com"
            ),
            factory_forwarded_caps_enabled=lambda: True,
            permission_store=permissions,
        )
    )
    observed = []

    async def dispatch(context, session_id, body):
        assert context.factory_level_cap == LEVEL_EDIT
        assert context.user_id == requester
        assert await context.claim(replica, session_id)
        observed.append(
            entries(
                replica.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL]
            )
        )
        return {"queued": True, "item_id": saved.id}

    recovered.dispatch = dispatch
    [restored] = replica.list_pending_inputs(sid)
    assert restored.created_by == requester
    assert restored.data.startup_options.factory_level_cap == LEVEL_EDIT
    await recovered._deliver(app, sid, restored)
    assert observed == [{saved.id: LEVEL_EDIT}]
    # A replica that loses the claim after the winner's input ended must not save the cap
    # again: an outdated reservation here would keep a finished input capped for good.
    finish_input(replica, sid, saved.id)
    loser = StartupInputContext(app, Headers(), requester, saved.id, factory_level_cap=LEVEL_EDIT)
    assert not await loser.claim(SqlAlchemyConversationStore(db_uri), sid)
    assert FORWARDED_INPUT_CAP_LABEL not in store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))
    # A retried input is capped again when it is claimed, though its earlier end cleared the
    # cap; dropping the claim-time reservation would let the retry run uncapped.
    assert replica.transition_pending_input(sid, saved.id, expected="incomplete", status="failed")
    assert (await recovered.retry(sid)).changed
    retried = StartupInputContext(
        app, Headers(), requester, saved.id, factory_level_cap=LEVEL_EDIT
    )
    assert await retried.claim(SqlAlchemyConversationStore(db_uri), sid)
    assert entries(
        store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL]
    ) == {saved.id: LEVEL_EDIT}
    # A winner whose cap can't be saved puts the unsent input back, so it fails cleanly
    # rather than looking sent and waiting out a receipt that never comes.
    assert replica.transition_pending_input(sid, saved.id, expected="incomplete", status="failed")
    assert (await recovered.retry(sid)).changed
    store.set_labels(sid, {FORWARDED_INPUT_CAP_LABEL: "damaged"})
    with pytest.raises(OmnigentError, match="cannot be saved or read"):
        await retried.claim(SqlAlchemyConversationStore(db_uri), sid)
    assert store.get_item(sid, saved.id).status == "in_progress"

    def unreadable_switch() -> bool:
        raise RuntimeError("The flag service is unavailable")

    # A switch that can't be read leaves the input queued and unsent, not claimed.
    broken_app = SimpleNamespace(
        state=SimpleNamespace(
            factory=app.state.factory,
            factory_forwarded_caps_enabled=unreadable_switch,
            permission_store=permissions,
        )
    )
    broken = StartupInputContext(
        broken_app, Headers(), requester, saved.id, factory_level_cap=LEVEL_EDIT
    )
    with pytest.raises(RuntimeError, match="flag service is unavailable"):
        await broken.claim(SqlAlchemyConversationStore(db_uri), sid)
    assert store.get_item(sid, saved.id).status == "in_progress"
    # While a continuation holds the queue closed, a delivery leaves the input queued and
    # waits out a growing back-off instead of trying again every quarter second.
    store.set_labels(sid, {FORWARDED_INPUT_CAP_LABEL: json.dumps({saved.id: LEVEL_EDIT})})
    store.set_labels(sid, {FORWARDED_INPUTS_CLOSED_LABEL: "a" * 32})
    deferred = []

    async def claim_once(context, session_id, body):
        deferred.append(await context.claim(replica, session_id))
        return {"queued": True, "item_id": saved.id}

    recovered.dispatch = claim_once
    await recovered._deliver(app, sid, store.get_item(sid, saved.id))
    assert deferred == [False]
    assert store.get_item(sid, saved.id).status == "in_progress"
    assert recovered._closed_retry_wait((current_workspace_id(), sid)) >= 0.5
    app.state.factory_forwarded_caps_enabled = lambda: False
    with recorded_statements(db_uri) as statements:
        assert not await retried.factory_cap_enabled(replica, sid)
    assert not statements
    app.state.factory_forwarded_caps_enabled = lambda: True
    uncapped = StartupInputContext(app, Headers(), requester, saved.id)
    with recorded_statements(db_uri) as statements:
        assert not await uncapped.factory_cap_enabled(replica, sid)
    assert not statements
    await recovered.shutdown()


@pytest.mark.asyncio
async def test_a_cancelled_close_still_records_what_reopens_the_queue(capped_input, monkeypatch):
    """A continuation cancelled while it closes the queue still leaves its create's cleanup
    able to reopen it: the closure's value is recorded first and its write finishes."""
    store, sid = capped_input
    entered, resume = threading.Event(), threading.Event()
    replace = store.replace_label_if

    def paused_closure(*args, **kwargs):
        if kwargs.get("expected") is None:
            entered.set()
            resume.wait(5)
        return replace(*args, **kwargs)

    monkeypatch.setattr(store, "replace_label_if", paused_closure)
    request = SimpleNamespace(state=SimpleNamespace())
    closing = asyncio.create_task(close_request_for_continuation(request, store, sid))
    assert await asyncio.to_thread(entered.wait, 5)
    closing.cancel()
    for _ in range(2):
        await asyncio.sleep(0)
    # Still waiting on its write, so cleanup can't run before the closure is in place.
    assert not closing.done()
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert store.get_labels(sid, (FORWARDED_INPUTS_CLOSED_LABEL,))
    await release_request_closure(request, store)
    assert not store.get_labels(sid, (FORWARDED_INPUTS_CLOSED_LABEL,))
    # Cleanup holding an old closure's value leaves a later request's closure in place.
    later = SimpleNamespace(state=SimpleNamespace())
    await close_request_for_continuation(later, store, sid)
    request.state.factory_inputs_closure = (sid, "0" * 32)
    await release_request_closure(request, store)
    assert store.get_labels(sid, (FORWARDED_INPUTS_CLOSED_LABEL,))


@pytest.mark.parametrize("session_cap", [None, LEVEL_READ])
def test_a_fork_drops_stale_inputs_but_keeps_the_immutable_session_cap(capped_input, session_cap):
    from omnigent.server.session_level_cap import continuation_level_cap

    store, sid = capped_input
    reserve_input(store, sid, "a" * 32, LEVEL_EDIT)
    if session_cap is not None:
        store.set_labels(sid, {TURN_LEVEL_CAP_LABEL: str(session_cap)})
    source = store.get_conversation(sid)
    cap = continuation_level_cap(source)
    continued = store.fork_conversation(
        sid,
        continue_source=True,
        extra_labels={TURN_LEVEL_CAP_LABEL: str(cap)} if cap is not None else {},
    )
    assert FORWARDED_INPUT_CAP_LABEL not in continued.labels
    assert effective_level_cap(continued.labels, forwarded=True) == session_cap


@pytest.mark.asyncio
@pytest.mark.parametrize("exact", ["matched", "fifo-fallback", "duplicate"])
async def test_only_an_exact_native_mirror_can_attribute_a_receipt(capped_input, exact):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from omnigent.runtime import pending_inputs
    from omnigent.server.routes._sessions.orchestration import _persist_external_conversation_item

    store, sid = capped_input
    input_id = uuid4().hex
    pending_id = pending_inputs.record(
        sid, [{"type": "input_text", "text": "Queued prompt"}], stable_id=input_id
    )
    duplicate_input_id = uuid4().hex
    duplicate = (
        pending_inputs.record(
            sid, [{"type": "input_text", "text": "Queued prompt"}], stable_id=duplicate_input_id
        )
        if exact == "duplicate"
        else None
    )
    reserve_input(store, sid, input_id, LEVEL_EDIT)
    if duplicate is not None:
        reserve_input(store, sid, duplicate_input_id, LEVEL_EDIT)
    before = store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))
    receipt = AsyncMock()
    try:
        await _persist_external_conversation_item(
            sid,
            store.get_conversation(sid),
            SessionEventInput(
                type="external_conversation_item",
                data={
                    "item_type": "message",
                    "source_id": uuid4().hex,
                    "response_id": "native-turn",
                    "item_data": {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": "Different native text"
                                if exact == "fifo-fallback"
                                else "Queued prompt",
                            }
                        ],
                    },
                },
            ),
            store,
            enabled=False,
            on_input_receipt=receipt,
        )
        assert receipt.await_args_list == ([((input_id,), {})] if exact == "matched" else [])
        assert store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,)) == before
    finally:
        pending_inputs.resolve(sid, pending_id)
        if duplicate is not None:
            pending_inputs.resolve(sid, duplicate)


@pytest.mark.asyncio
async def test_client_input_options_cannot_introduce_a_cap(capped_input):
    from omnigent.server.routes._sessions.helpers import _build_new_item
    from omnigent.session_level_cap import reject_level_cap_labels

    store, sid = capped_input
    with pytest.raises(OmnigentError, match="server-internal"):
        reject_level_cap_labels([FORWARDED_INPUT_CAP_LABEL])
    event = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "Ordinary input"}],
            "startup_options": {
                "factory_level_cap": LEVEL_EDIT,
                "factory_source_session_id": "a" * 32,
                "factory_delivery": True,
                "factory_connection_delivery": {"provider": "slack", "connection_id": "b" * 32},
            },
        },
    )
    parsed = _build_new_item(event, "example-response")
    assert parsed.data.startup_options.factory_delivery is False
    assert parsed.data.startup_options.factory_connection_delivery is None
    inputs = ManagedStartupInputs(store, None)
    saved = await inputs.enqueue(sid, event, user_id=None, headers=Headers(), first=False)
    assert saved.data.startup_options.factory_level_cap is None
    assert saved.data.startup_options.factory_source_session_id is None
    assert saved.data.startup_options.factory_delivery is False
    assert saved.data.startup_options.factory_connection_delivery is None
    assert store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,)) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["claude-sdk", "codex-native", "claude-native"])
async def test_the_installed_relay_hook_distinguishes_native_receipts_and_does_no_off_io(
    app,
    capped_input,
    monkeypatch,
    harness,
):
    from unittest.mock import Mock

    from omnigent.server.routes._sessions import helpers, orchestration

    store, sid = capped_input
    monkeypatch.setattr(
        app.state,
        "factory",
        SimpleNamespace(may_be_enabled=lambda: True, enabled_for=lambda _owner: True),
    )
    monkeypatch.setattr(app.state, "factory_forwarded_caps_enabled", lambda: True)
    monkeypatch.setattr(app.state.runner_router, "runner_owner", lambda _runner: None)
    hydrate = Mock(wraps=store.get_conversation)
    resolve = Mock(return_value=harness)
    monkeypatch.setattr(store, "get_conversation", hydrate)
    monkeypatch.setattr(helpers, "_resolve_harness", resolve)
    hook = orchestration._relay_input_terminal_hook
    assert hook is not None
    receipt = {"type": "response.completed", "input_stable_id": "a" * 32}
    await hook(sid, receipt, store, "runner")
    hydrate.assert_not_called()
    resolve.assert_not_called()
    reserve_input(store, sid, "a" * 32, LEVEL_EDIT)
    await hook(sid, receipt, store, "runner")
    hydrate.assert_called_once()
    resolve.assert_called_once()
    assert bool(store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))) is (harness != "claude-sdk")
    reserve_input(store, sid, "a" * 32, LEVEL_EDIT)
    monkeypatch.setattr(app.state, "factory_forwarded_caps_enabled", lambda: False)
    from omnigent.inner.executor import NativeTurnAcceptance
    from omnigent.native.input_completion import arm, disarm, observe
    from omnigent.runner.native_input_completion import NativeInputCompletions

    # A previously armed runner cannot observe the flag flip, but the server can.
    mappings = NativeInputCompletions()
    mappings.accept_codex(sid, NativeTurnAcceptance(sid, "thread", "codex_turn"), "a" * 32)
    reports = []
    arm(
        sid,
        lambda _kind, evidence: reports.extend(
            mappings.end_codex(sid, {**evidence, "native_turn_ended": True})
        ),
    )
    try:
        observe(sid, "codex_end", {"status": "idle", "response_id": "codex_turn"})
    finally:
        disarm(sid)
    assert len(reports) == 1
    with recorded_statements(engines=[store._engine]) as statements:
        for report in reports:
            await hook(sid, report, store, "runner")
        await hook(sid, receipt, store, "runner")
        await hook(
            sid, {"type": "input.native_turn_ended", "input_stable_id": "a" * 32}, store, "runner"
        )
    assert statements == []
    monkeypatch.setattr(app.state, "factory_forwarded_caps_enabled", lambda: True)
    await hook(
        sid,
        receipt
        if harness == "claude-sdk"
        else {"type": "input.native_turn_ended", "input_stable_id": "a" * 32},
        store,
        "runner",
    )
    assert store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,)) == {}

    store.set_labels(sid, {FORWARDED_INPUT_CAP_LABEL: "unreadable"})
    with pytest.raises(OmnigentError, match="cannot be saved or read"):
        await hook(
            sid,
            receipt
            if harness == "claude-sdk"
            else {"type": "input.native_turn_ended", "input_stable_id": "a" * 32},
            store,
            "runner",
        )
    assert store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,)) == {
        FORWARDED_INPUT_CAP_LABEL: "unreadable"
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", ["armed", "unarmed", "off"])
async def test_a_receipt_callback_requires_the_loaded_cap_and_both_gates(
    client, app, capped_input, monkeypatch, gate
):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from omnigent.runtime import pending_inputs
    from omnigent.server import factory_turn_cap
    from omnigent.server.routes.sessions import routes_events

    store, sid = capped_input
    input_id = uuid4().hex
    if gate != "unarmed":
        reserve_input(store, sid, input_id, LEVEL_EDIT)
    monkeypatch.setattr(factory_turn_cap, "enabled", lambda *_args: gate != "off")
    callback = AsyncMock()
    monkeypatch.setattr(routes_events, "_forward_session_change_to_runner", callback)
    pending_id = pending_inputs.record(
        sid, [{"type": "input_text", "text": "Exact input"}], stable_id=input_id
    )
    try:
        response = await client.post(
            f"/v1/sessions/{sid}/events",
            json={
                "type": "external_conversation_item",
                "data": {
                    "item_type": "message",
                    "source_id": "native-source",
                    "response_id": "native-turn",
                    "item_data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Exact input"}],
                    },
                },
            },
        )
        assert response.is_success, response.text
        assert callback.await_count == (1 if gate == "armed" else 0)
        if gate == "armed":
            assert callback.call_args.args[2] == {
                "type": "factory_input_receipt",
                "input_stable_id": input_id,
                "source_id": "native-source",
            }
    finally:
        pending_inputs.resolve(sid, pending_id)
