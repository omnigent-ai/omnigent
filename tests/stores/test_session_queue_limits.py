"""The saved and native queues refuse excess sends without inserting anything."""

from uuid import uuid4

import pytest
from starlette.datastructures import Headers

from omnigent.entities.conversation import MessageData, NewConversationItem, StartupInputOptions
from omnigent.entities.scheduled_task import ScheduledRunLogContext
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runtime import pending_inputs
from omnigent.server.host_registry import HostRegistry
from omnigent.server.schemas import SessionEventInput
from omnigent.server.startup_inputs import ManagedStartupInputs, restore_pending_inputs
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID, STARTUP_LABEL
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.saved_inputs import seed_saved_inputs
from tests._helpers.statements import recorded_statements


def _message(
    sender_class: str, index: int = 0, *, origin: str | None = None
) -> NewConversationItem:
    automatic = sender_class in {
        "runtime",
        "notice",
        "scheduler",
        "system",
        "workflow",
        "runner_tunnel",
    }
    sender = "automatic" if automatic else "agent" if sender_class == "agent" else "person"
    options = StartupInputOptions(
        user_authored=not automatic and sender_class != "agent",
        **(
            {"sender_class": sender}
            if origin is not None or sender_class in {"workflow", "runner_tunnel"}
            else {}
        ),
    )
    if sender_class == "notice":
        options.automatic = "ticket_update"
    elif sender_class == "scheduler":
        options.scheduled_run = ScheduledRunLogContext(
            task_id=uuid4().hex,
            run_id=uuid4().hex,
            task_workspace_id=0,
            scheduled_at=1000,
            target="managed_sandbox",
            session_mode="new",
        )
    return NewConversationItem(
        type="message",
        response_id=PENDING_INPUT_RESPONSE_ID,
        stable_id=uuid4().hex,
        status="in_progress",
        created_by=f"person-{index % 10}@example.com"
        if sender_class == "all_people"
        else "person@example.com",
        data=MessageData(
            role="user",
            content=[{"type": "input_text", "text": "Keep this text if the send is refused"}],
            user_authored=sender_class != "system",
            origin=origin or ("runtime" if sender_class == "runtime" else None),
            startup_options=options,
        ),
    )


@pytest.mark.parametrize("queue", ["saved", "native"])
@pytest.mark.parametrize("busy", [False, True], ids=["idle", "busy"])
@pytest.mark.parametrize("over", [False, True], ids=["cap", "cap-plus-one"])
@pytest.mark.parametrize(
    "sender_class,cap,origin",
    [("person", 20, None), ("all_people", 100, None), ("agent", 50, None)]
    + [
        (kind, 50, None)
        for kind in ("runtime", "notice", "scheduler", "system", "workflow", "runner_tunnel")
    ]
    + [
        pytest.param(sender, cap, origin, id=f"{sender}-forged-{origin}")
        for sender, cap in (("person", 20), ("all_people", 100))
        for origin in ("loop", "session_message")
    ],
)
def test_sender_class_admission_grid(
    conversation_store: SqlAlchemyConversationStore,
    queue: str,
    busy: bool,
    over: bool,
    sender_class: str,
    cap: int,
    origin: str | None,
) -> None:
    store = conversation_store
    store.saved_message_delivery_enabled = lambda: True
    conv = store.create_conversation(labels={STARTUP_LABEL: "pending"})
    existing = [_message(sender_class, index, origin=origin) for index in range(cap - 1 + over)]
    incoming = _message(sender_class, origin=origin)

    def record(item: NewConversationItem) -> str:
        return pending_inputs.record(
            conv.id,
            item.data.content,
            created_by=item.created_by,
            stable_id=item.stable_id,
            origin=item.data.origin,
            sender_class="agent"
            if sender_class == "agent"
            else ("person" if sender_class in {"person", "all_people"} else "automatic"),
            busy=busy,
        )

    try:
        if queue == "saved":
            seed_saved_inputs(store, conv.id, existing)
        else:
            for item in existing:
                record(item)
        saved_before = store.list_pending_inputs(conv.id)
        pending_before = pending_inputs.snapshot_for(conv.id)
        refusal = over and sender_class in {"person", "all_people", "agent"}
        with recorded_statements(engines=[store._conv_engine]) as statements:
            try:
                if queue == "saved":
                    store.append(
                        conv.id, [incoming], **({"pending_input_busy": True} if busy else {})
                    )
                else:
                    record(incoming)
            except OmnigentError as error:
                assert refusal, str(error)
                assert error.code == ErrorCode.CONFLICT
                source = {"person": "you", "all_people": "people", "agent": "other agents"}[
                    sender_class
                ]
                advice = (
                    "Wait, or stop its current turn."
                    if busy
                    else "Wait for it to take them, then send again."
                )
                assert (
                    error.message == f"{cap} messages from {source} are already waiting. {advice}"
                )
                assert error.fields == {"queue_limit": cap, "queued": cap}
            else:
                assert not refusal, "The over-cap send was accepted"
        if queue == "native":
            assert statements == []
            assert store.get_item(conv.id, incoming.stable_id) is None
        if refusal:
            assert store.list_pending_inputs(conv.id) == saved_before
            assert pending_inputs.snapshot_for(conv.id) == pending_before
            assert store.get_item(conv.id, incoming.stable_id) is None
            assert not any(sql.lstrip().upper().startswith("INSERT") for sql in statements)
        elif queue == "saved":
            assert len(store.list_pending_inputs(conv.id)) == cap + over
        else:
            assert len(pending_inputs.snapshot_for(conv.id)) == cap + over
            assert pending_inputs.dropped_count(conv.id) == 0
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.parametrize(
    "sender_class,count", [("person", 19), ("all_people", 99), ("agent", 49), ("runtime", 50)]
)
def test_saved_admission_keeps_main_statement_count(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    sender_class: str,
    count: int,
) -> None:
    monkeypatch.setattr("time.time", lambda: 1_800_000_000.0)
    store = conversation_store
    counts = []
    for enabled in (False, True):
        store.saved_message_delivery_enabled = lambda enabled=enabled: enabled
        conv = store.create_conversation(labels={STARTUP_LABEL: "pending"})
        seed_saved_inputs(
            store, conv.id, [_message(sender_class, index) for index in range(count)]
        )
        with recorded_statements(engines=[store._conv_engine]) as statements:
            store.append(conv.id, [_message(sender_class)])
        counts.append(
            len(
                [
                    sql
                    for sql in statements
                    if sql.lstrip().upper().startswith(("SELECT", "INSERT", "UPDATE", "DELETE"))
                ]
            )
        )
    # Admission adds one startup-label read and three bounded waiting-status reads.
    assert counts[1] == counts[0] + 4, counts
    # SQLite's flag-off baseline is seven statements; other dialects lock differently.
    if store._conv_engine.dialect.name == "sqlite":
        assert counts[0] == 7, counts


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True], ids=["flag-off", "flag-on"])
async def test_enqueue_reads_saved_delivery_gate_once(
    conversation_store: SqlAlchemyConversationStore, enabled: bool
) -> None:
    store = conversation_store
    gate_reads = 0

    def delivery_enabled() -> bool:
        nonlocal gate_reads
        gate_reads += 1
        return enabled

    store.saved_message_delivery_enabled = delivery_enabled
    conv = store.create_conversation(labels={STARTUP_LABEL: "pending"})
    inputs = ManagedStartupInputs(store, HostRegistry())
    try:
        await inputs.enqueue(
            conv.id,
            SessionEventInput(type="message", data=_message("person").data.model_dump()),
            user_id="person@example.com",
            headers=Headers(),
            first=False,
            user_authored=True,
        )
        assert gate_reads == 1
    finally:
        pending_inputs.reset_for_tests()
        await inputs.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["snapshot", "enqueue"])
@pytest.mark.parametrize("sender_class,cap", [("person", 20), ("agent", 50)])
async def test_saved_admission_includes_native_inputs_once(
    conversation_store: SqlAlchemyConversationStore, sender_class: str, cap: int, path: str
) -> None:
    store = conversation_store
    store.saved_message_delivery_enabled = lambda: True
    conv = store.create_conversation(labels={STARTUP_LABEL: "pending"})
    existing = [_message(sender_class) for _ in range(cap)]
    saved = seed_saved_inputs(store, conv.id, existing[: cap // 2])
    inputs = ManagedStartupInputs(store, HostRegistry())
    try:
        for item in existing:
            pending_inputs.record(
                conv.id,
                item.data.content,
                created_by=item.created_by,
                stable_id=item.stable_id,
                sender_class=sender_class,
            )
        before = pending_inputs.snapshot_for(conv.id)
        incoming = _message(sender_class)
        snapshot = pending_inputs.snapshot_waiting(conv.id)
        if path == "snapshot":
            pending_inputs.reset_for_tests()
        with pytest.raises(OmnigentError) as refusal:
            if path == "snapshot":
                store.append(conv.id, [incoming], pending_native_inputs=snapshot)
            else:
                await inputs.enqueue(
                    conv.id,
                    SessionEventInput(type="message", data=incoming.data.model_dump()),
                    user_id=incoming.created_by,
                    headers=Headers(),
                    first=False,
                    user_authored=sender_class == "person",
                    sender_class=sender_class,
                )
        assert refusal.value.fields["queued"] == cap
        assert store.list_pending_inputs(conv.id) == saved
        assert store.get_item(conv.id, incoming.stable_id) is None
        assert pending_inputs.snapshot_for(conv.id) == ([] if path == "snapshot" else before)
    finally:
        pending_inputs.reset_for_tests()
        await inputs.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source,origin,expected",
    [
        ("person", "loop", "person"),
        ("person", "session_message", "person"),
        ("workflow", None, "automatic"),
        ("runner_tunnel", None, "automatic"),
    ],
)
async def test_save_and_restore_preserve_server_sender_class(
    conversation_store: SqlAlchemyConversationStore,
    source: str,
    origin: str | None,
    expected: str,
) -> None:
    store = conversation_store
    store.saved_message_delivery_enabled = lambda: True
    conv = store.create_conversation(labels={STARTUP_LABEL: "pending"})
    inputs = ManagedStartupInputs(store, HostRegistry())
    event = SessionEventInput(
        type="message",
        workflow_run_id=uuid4().hex if source == "workflow" else None,
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "Keep the server's provenance"}],
            "origin": origin,
            "startup_options": {"sender_class": "automatic" if expected == "person" else "person"},
        },
    )
    headers = Headers(
        {ORCHESTRATION_SOURCE_HEADER: uuid4().hex}
        if source == "workflow"
        else {RUNNER_TUNNEL_TOKEN_HEADER: "test-runner-token"}
        if source == "runner_tunnel"
        else {}
    )
    try:
        saved = await inputs.enqueue(
            conv.id,
            event,
            user_id="person@example.com",
            headers=headers,
            first=False,
            user_authored=True,
            sender_class=expected,
        )
        assert saved.data.startup_options.sender_class == expected
        if source != "person":
            assert not saved.data.startup_options.user_authored
            assert saved.data.startup_options.automatic is None
        assert store.transition_pending_input(
            conv.id, saved.id, expected="in_progress", status="incomplete"
        )
        await restore_pending_inputs(store, conv.id)
        [waiting] = pending_inputs.snapshot_waiting(conv.id)
        assert waiting.sender_class == expected
    finally:
        pending_inputs.reset_for_tests()
        await inputs.shutdown()
