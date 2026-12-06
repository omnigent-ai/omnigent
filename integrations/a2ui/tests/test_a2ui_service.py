"""Tests for :class:`A2uiService` against a migrated database."""

from __future__ import annotations

import asyncio
import json
import random
import string
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlA2uiSurface
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent_a2ui import service as service_module
from omnigent_a2ui.protocol import CATALOG_ID, A2uiValidationError
from omnigent_a2ui.service import A2uiService, AcceptedSurface, Producer
from omnigent_a2ui.stores.surface_store import A2uiSurfaceStore

SESSION = "4e92b5a0c0ee6db3f874f9c4a3f855a5"
LETTERS = string.ascii_letters + string.digits
TOOL = Producer(kind="tool", name="my-agent")
BUTTON = [
    {"id": "root", "component": "Column", "children": ["go"]},
    {"id": "go", "component": "Button", "child": "go_label", "action": {"event": {"name": "go"}}},
    {"id": "go_label", "component": "Text", "text": "Go"},
]


def _create(sid: str = "booking", **extra: Any) -> dict[str, Any]:
    return {
        "version": "1.0",
        "createSurface": {"surfaceId": sid, "catalogId": CATALOG_ID, **extra},
    }


def _titled(title: str) -> dict[str, Any]:
    return {"extensions": {"omnigent_title": title}}


def _components(sid: str, components: list[dict[str, Any]]) -> dict[str, Any]:
    return {"version": "1.0", "updateComponents": {"surfaceId": sid, "components": components}}


def _data(sid: str, value: Any) -> dict[str, Any]:
    return {"version": "1.0", "updateDataModel": {"surfaceId": sid, "path": "/v", "value": value}}


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    now = [1_000]
    monkeypatch.setattr("omnigent_a2ui.stores.surface_store.now_epoch", lambda: now[0])
    return now


@pytest.fixture()
def conversations(db_uri: str) -> SqlAlchemyConversationStore:
    store = SqlAlchemyConversationStore(db_uri)
    store.create_conversation(conversation_id=SESSION)
    return store


@pytest.fixture()
def surfaces(db_uri: str, clock: list[int]) -> A2uiSurfaceStore:
    del clock
    return A2uiSurfaceStore(db_uri)


@pytest.fixture()
def published(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(
        service_module.session_stream, "publish", lambda _sid, event: events.append(event)
    )
    return events


@pytest.fixture()
def service(
    surfaces: A2uiSurfaceStore,
    conversations: SqlAlchemyConversationStore,
    published: list[dict[str, Any]],
) -> A2uiService:
    del published
    return A2uiService(surface_store=surfaces, conversation_store=conversations)


def _items(conversations: SqlAlchemyConversationStore) -> list[Any]:
    return [
        item
        for item in conversations.list_items(SESSION).data
        if item.type == "a2ui_surface_mutation"
    ]


async def _render(service: A2uiService, messages: list[dict[str, Any]], op_id: str, **kwargs: Any):
    return await service.accept_render(
        session_id=SESSION,
        messages=messages,
        op_id=op_id,
        producer=kwargs.pop("producer", TOOL),
        owner_invocation_id=kwargs.pop("owner_invocation_id", "inv_1"),
        **kwargs,
    )


async def test_create_appends_revision_one_and_anchors_it(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    published: list[dict[str, Any]],
) -> None:
    accepted, waiter_id = await _render(
        service,
        [_create(metadata=_titled("Booking form")), _components("booking", BUTTON)],
        "call_1",
    )

    [item] = _items(conversations)
    assert waiter_id is None
    assert accepted == [AcceptedSurface("booking", item.data.instance_id, 1, item.id)]
    assert item.data.revision == 1 and item.data.title == "Booking form"
    assert item.data.interactive is True and item.data.owner_invocation_id == "inv_1"
    assert item.response_id.startswith("a2ui_") and len(item.data.messages) == 2
    [surface] = service.open_surfaces(SESSION)
    assert surface == {
        "instance_id": item.data.instance_id,
        "surface_id": "booking",
        "anchor_item_id": item.id,
        "revision": 1,
        "title": "Booking form",
        "producer": {"kind": "tool", "name": "my-agent"},
        "interactive": True,
        "waiter_open": False,
        "action_cursor": 0,
        "consumed_component_ids": [],
    }
    assert [event["item"]["id"] for event in published] == [item.id]


async def test_update_keeps_the_instance_and_bumps_the_revision(
    service: A2uiService, conversations: SqlAlchemyConversationStore
) -> None:
    [created], _ = await _render(service, [_create()], "call_1")
    [updated], _ = await _render(service, [_data("booking", "x")], "call_2")

    assert updated.instance_id == created.instance_id and updated.revision == 2
    first, second = _items(conversations)
    assert second.data.messages == [_data("booking", "x")] and second.data.title == "booking"
    assert service.open_surfaces(SESSION)[0]["anchor_item_id"] == first.id


async def test_retrying_an_op_appends_nothing_and_returns_the_same_result(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    published: list[dict[str, Any]],
) -> None:
    first = await _render(service, [_create()], "call_1")
    again = await _render(service, [_create()], "call_1")

    assert again == first
    assert len(_items(conversations)) == 1 and len(published) == 1


async def test_a_retry_after_a_failed_append_renders_the_surface(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    surfaces: A2uiSurfaceStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_append = conversations.append
    calls = {"n": 0}

    def flaky_append(*args: Any, **kwargs: Any):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("conversation database unavailable")
        return real_append(*args, **kwargs)

    monkeypatch.setattr(conversations, "append", flaky_append)

    with pytest.raises(RuntimeError):
        await _render(service, [_create()], "call_1")
    # The item never landed, so the creation was undone at once.
    assert surfaces.list_live(SESSION) == [] and service.open_surfaces(SESSION) == []

    [accepted], _ = await _render(service, [_create()], "call_1")

    [item] = _items(conversations)
    assert (accepted.revision, accepted.item_id) == (1, item.id)
    committed = surfaces.get(SESSION, accepted.instance_id)
    assert committed is not None and committed.committed_revision == 1


def _unknown_outcome(
    conversations: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], None]:
    """Fail appends and the read that would tell whether one landed; returns a restore."""
    real_append, real_get_item = conversations.append, conversations.get_item

    def down(*_: Any, **__: Any) -> Any:
        raise RuntimeError("conversation database unavailable")

    monkeypatch.setattr(conversations, "append", down)
    monkeypatch.setattr(conversations, "get_item", down)

    def restore() -> None:
        monkeypatch.setattr(conversations, "append", real_append)
        monkeypatch.setattr(conversations, "get_item", real_get_item)

    return restore


async def test_a_pending_revision_of_unknown_outcome_blocks_other_writes(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _render(service, [_create()], "call_1")
    restore = _unknown_outcome(conversations, monkeypatch)
    with pytest.raises(RuntimeError):
        await _render(service, [_data("booking", 1)], "call_2")
    restore()

    with pytest.raises(A2uiValidationError) as err:
        await _render(service, [_data("booking", 2)], "call_3")
    assert err.value.code == "VALIDATION_FAILED" and err.value.surface_id == "booking"


async def test_a_stale_pending_revision_is_rolled_back_by_the_next_write(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    clock: list[int],
) -> None:
    await _render(service, [_create()], "call_1")
    restore = _unknown_outcome(conversations, monkeypatch)
    with pytest.raises(RuntimeError):
        await _render(service, [_data("booking", 1)], "call_2")
    restore()
    clock[0] += 301

    [accepted], _ = await _render(service, [_data("booking", 2)], "call_3")

    assert accepted.revision == 2
    assert [item.data.messages for item in _items(conversations)][-1] == [_data("booking", 2)]


def _never_validated(*_: Any) -> Any:
    raise AssertionError("a call refused anyway was validated first")


async def test_a_render_over_the_rate_cap_is_refused_before_it_is_validated(
    service: A2uiService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_module, "MAX_MUTATIONS_PER_MINUTE", 1)
    await _render(service, [_create()], "call_1")
    monkeypatch.setattr(service_module, "apply_batch", _never_validated)

    with pytest.raises(A2uiValidationError) as err:
        await _render(service, [_data("booking", 1)], "call_2")

    assert err.value.code == "LIMIT_EXCEEDED"


async def test_a_render_to_a_surface_still_being_saved_is_refused_before_it_is_validated(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _render(service, [_create()], "call_1")
    restore = _unknown_outcome(conversations, monkeypatch)
    with pytest.raises(RuntimeError):
        await _render(service, [_data("booking", 1)], "call_2")
    restore()
    monkeypatch.setattr(service_module, "apply_batch", _never_validated)

    with pytest.raises(A2uiValidationError) as err:
        await _render(service, [_data("booking", 2)], "call_3")

    assert err.value.surface_id == "booking" and "still being saved" in err.value.message


async def test_recreating_a_live_surface_is_refused_until_it_closes(
    service: A2uiService, conversations: SqlAlchemyConversationStore
) -> None:
    [first], _ = await _render(service, [_create()], "call_1")
    with pytest.raises(A2uiValidationError) as err:
        await _render(service, [_create()], "call_2")
    assert err.value.code == "VALIDATION_FAILED"

    closed = await service.close_surface(session_id=SESSION, surface_id="booking", op_id="call_3")
    [second], _ = await _render(service, [_create()], "call_4")

    assert closed.instance_id == first.instance_id and closed.revision == 2
    assert second.instance_id != first.instance_id and second.revision == 1
    close_item = _items(conversations)[1]
    assert close_item.data.closed is True and close_item.data.messages == []
    assert [surface["instance_id"] for surface in service.open_surfaces(SESSION)] == [
        second.instance_id
    ]


async def test_closing_an_unknown_surface_is_refused(service: A2uiService) -> None:
    with pytest.raises(A2uiValidationError) as err:
        await service.close_surface(session_id=SESSION, surface_id="missing", op_id="call_1")
    assert err.value.code == "VALIDATION_FAILED"


async def test_retrying_a_close_returns_the_same_result(
    service: A2uiService, conversations: SqlAlchemyConversationStore
) -> None:
    await _render(service, [_create()], "call_1")
    first = await service.close_surface(session_id=SESSION, surface_id="booking", op_id="call_2")
    again = await service.close_surface(session_id=SESSION, surface_id="booking", op_id="call_2")

    assert again == first and len(_items(conversations)) == 2


async def test_the_waiter_hook_runs_while_staging_and_its_id_is_returned(
    service: A2uiService, conversations: SqlAlchemyConversationStore
) -> None:
    seen: list[tuple[list[str], int]] = []

    def hook(session: Session, instance_ids: list[str]) -> str:
        staged = session.get(SqlA2uiSurface, (0, SESSION, instance_ids[0]))
        seen.append((instance_ids, staged.committed_revision))
        assert _items(conversations) == []  # the waiter exists before the surface is visible
        return "waiter_1"

    messages = [_create(), _components("booking", BUTTON)]
    [accepted], waiter_id = await _render(service, messages, "call_1", waiter_hook=hook)
    retried = await _render(service, messages, "call_1", waiter_hook=hook)

    assert waiter_id == "waiter_1" and seen == [([accepted.instance_id], 0)]
    assert retried == ([accepted], "waiter_1")


async def test_waiting_needs_a_reachable_untemplated_button(
    service: A2uiService, surfaces: A2uiSurfaceStore
) -> None:
    templated = [
        {"id": "root", "component": "List", "children": {"componentId": "row", "path": "/items"}},
        {"id": "row", "component": "Button", "child": "l", "action": {"event": {"name": "pick"}}},
        {"id": "l", "component": "Text", "text": "Pick"},
    ]

    with pytest.raises(A2uiValidationError) as err:
        await _render(
            service,
            [_create(), _components("booking", templated)],
            "call_1",
            waiter_hook=lambda s, i: "w",
        )

    assert err.value.code == "WAIT_UNREACHABLE"
    assert surfaces.list_live(SESSION) == []


async def test_each_item_carries_only_its_surfaces_messages(
    service: A2uiService, conversations: SqlAlchemyConversationStore
) -> None:
    accepted, _ = await _render(service, [_create("a"), _create("b"), _data("a", 1)], "call_1")

    assert [surface.surface_id for surface in accepted] == ["a", "b"]
    by_surface = {item.data.surface_id: item.data.messages for item in _items(conversations)}
    assert by_surface == {"a": [_create("a"), _data("a", 1)], "b": [_create("b")]}


async def test_the_active_surface_cap(
    service: A2uiService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_module, "MAX_ACTIVE_SURFACES_PER_SESSION", 2)
    await _render(service, [_create("a"), _create("b")], "call_1")

    with pytest.raises(A2uiValidationError) as err:
        await _render(service, [_create("c")], "call_2")
    assert err.value.code == "LIMIT_EXCEEDED"


async def test_the_mutation_rate_cap(
    service: A2uiService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_module, "MAX_MUTATIONS_PER_MINUTE", 2)
    await _render(service, [_create("a"), _create("b")], "call_1")

    with pytest.raises(A2uiValidationError) as err:
        await _render(service, [_data("a", 1)], "call_2")
    assert err.value.code == "LIMIT_EXCEEDED"


async def test_a_batch_is_charged_once_per_surface_it_changes(
    service: A2uiService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_module, "MAX_MUTATIONS_PER_MINUTE", 2)
    await _render(service, [_create("a")], "call_1")

    with pytest.raises(A2uiValidationError) as err:
        await _render(service, [_create("b"), _create("c")], "call_2")

    assert err.value.code == "LIMIT_EXCEEDED" and len(service.open_surfaces(SESSION)) == 1


async def test_a_close_is_charged_like_any_other_change(
    service: A2uiService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_module, "MAX_MUTATIONS_PER_MINUTE", 1)
    await _render(service, [_create()], "call_1")

    with pytest.raises(A2uiValidationError) as err:
        await service.close_surface(session_id=SESSION, surface_id="booking", op_id="call_2")

    assert err.value.code == "LIMIT_EXCEEDED"


async def test_tool_producers_cannot_use_the_mcp_prefix(service: A2uiService) -> None:
    with pytest.raises(A2uiValidationError) as err:
        await _render(service, [_create("mcp:docs:form")], "call_1")
    assert err.value.code == "VALIDATION_FAILED"
    assert err.value.path == "/0/createSurface/surfaceId"


async def test_mcp_surfaces_are_display_only(
    service: A2uiService, conversations: SqlAlchemyConversationStore
) -> None:
    await _render(
        service,
        [_create("mcp:docs:form")],
        "base:mcp:0",
        producer=Producer("mcp", "docs"),
        owner_invocation_id=None,
    )

    [item] = _items(conversations)
    assert item.data.interactive is False and item.data.producer.kind == "mcp"
    assert service.open_surfaces(SESSION)[0]["interactive"] is False


async def test_current_index_reads_the_committed_revision(service: A2uiService) -> None:
    [accepted], _ = await _render(service, [_create(), _components("booking", BUTTON)], "call_1")

    found = service.current_index(SESSION, accepted.instance_id)

    assert found is not None
    row, index = found
    assert row.committed_revision == 1 and index.actions["go"].name == "go"
    assert index.has_reachable_unconditional_button() is True
    assert service.current_index(SESSION, "f" * 32) is None


def _fail_first_commit(surfaces: A2uiSurfaceStore, monkeypatch: pytest.MonkeyPatch) -> None:
    real_commit = surfaces.commit_revision
    calls = {"n": 0}

    def flaky_commit(*args: Any, **kwargs: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database unavailable")
        real_commit(*args, **kwargs)

    monkeypatch.setattr(surfaces, "commit_revision", flaky_commit)


async def test_a_pending_revision_whose_item_landed_is_rolled_forward(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    surfaces: A2uiSurfaceStore,
    monkeypatch: pytest.MonkeyPatch,
    clock: list[int],
) -> None:
    [created], _ = await _render(service, [_create()], "call_1")
    _fail_first_commit(surfaces, monkeypatch)
    with pytest.raises(RuntimeError):
        await _render(service, [_data("booking", "FIRST")], "call_2")
    clock[0] += 301

    [accepted], _ = await _render(service, [_data("booking", "SECOND")], "call_3")

    items = _items(conversations)
    assert [item.data.revision for item in items] == [1, 2, 3]
    assert [item.data.messages for item in items[1:]] == [
        [_data("booking", "FIRST")],
        [_data("booking", "SECOND")],
    ]
    assert accepted.revision == 3 and accepted.item_id == items[2].id
    found = service.current_index(SESSION, created.instance_id)
    assert found is not None and found[0].committed_revision == 3


THEIRS = {
    "version": "1.0",
    "updateDataModel": {"surfaceId": "booking", "path": "/theirs", "value": 1},
}


async def _land_lost_item(
    service: A2uiService, surfaces: A2uiSurfaceStore, instance_id: str, revision: int
) -> None:
    """The item a replica wrote for ``revision`` after another rolled that revision back."""
    row = surfaces.get(SESSION, instance_id)
    assert row is not None
    await service._append(SESSION, row, revision, [THEIRS], "call_lost", None, False)


def _model(surfaces: A2uiSurfaceStore, instance_id: str) -> tuple[int, Any]:
    row = surfaces.get(SESSION, instance_id)
    assert row is not None
    return row.committed_revision, json.loads(row.state_json)["data_model"]


async def test_a_revision_another_call_already_landed_is_taken_from_its_item(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    surfaces: A2uiSurfaceStore,
) -> None:
    [created], _ = await _render(service, [_create()], "call_1")
    await _land_lost_item(service, surfaces, created.instance_id, 2)

    with pytest.raises(A2uiValidationError) as err:
        await _render(service, [_data("booking", "MINE")], "call_2")
    assert err.value.surface_id == "booking" and "landed first" in err.value.message
    assert _model(surfaces, created.instance_id) == (2, {"theirs": 1})

    [accepted], _ = await _render(service, [_data("booking", "MINE")], "call_2")

    assert accepted.revision == 3
    assert [(item.data.revision, item.data.op_id) for item in _items(conversations)] == [
        (1, "call_1"),
        (2, "call_lost"),
        (3, "call_2"),
    ]
    assert _model(surfaces, created.instance_id) == (3, {"theirs": 1, "v": "MINE"})


async def test_a_pending_revision_another_call_landed_is_taken_from_its_item(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    surfaces: A2uiSurfaceStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    [created], _ = await _render(service, [_create()], "call_1")
    restore = _unknown_outcome(conversations, monkeypatch)
    with pytest.raises(RuntimeError):
        await _render(service, [_data("booking", "MINE")], "call_2")
    restore()
    await _land_lost_item(service, surfaces, created.instance_id, 2)

    [accepted], _ = await _render(service, [_data("booking", "NEXT")], "call_3")

    assert accepted.revision == 3
    assert [item.data.op_id for item in _items(conversations)] == ["call_1", "call_lost", "call_3"]
    assert _model(surfaces, created.instance_id) == (3, {"theirs": 1, "v": "NEXT"})


async def test_a_landed_close_is_rolled_forward(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    surfaces: A2uiSurfaceStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    [created], _ = await _render(service, [_create()], "call_1")
    _fail_first_commit(surfaces, monkeypatch)
    with pytest.raises(RuntimeError):
        await service.close_surface(session_id=SESSION, surface_id="booking", op_id="call_2")

    [recreated], _ = await _render(service, [_create()], "call_3")

    assert recreated.instance_id != created.instance_id and recreated.revision == 1
    closed = surfaces.get(SESSION, created.instance_id)
    assert closed is not None and closed.status == "closed" and closed.committed_revision == 2
    assert [surface["instance_id"] for surface in service.open_surfaces(SESSION)] == [
        recreated.instance_id
    ]


async def test_a_replayed_staging_transaction_keeps_the_last_waiter(
    service: A2uiService, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent_a2ui.stores import surface_store as surface_store_module

    real_run = surface_store_module.run_write_transaction

    def replaying(maker: Any, name: str, callback: Any, **kwargs: Any) -> Any:
        if name == "stage":
            # The first attempt is rolled back, as a deadlock victim's would be.
            with maker(name) as session:
                callback(session)
                session.rollback()
        return real_run(maker, name, callback, **kwargs)

    monkeypatch.setattr(surface_store_module, "run_write_transaction", replaying)
    waiter_ids = iter(["waiter_rolled_back", "waiter_kept"])
    messages = [_create(), _components("booking", BUTTON)]

    _, waiter_id = await _render(
        service, messages, "call_1", waiter_hook=lambda session, ids: next(waiter_ids)
    )
    _, retried = await _render(service, messages, "call_1", waiter_hook=lambda s, i: "unused")

    assert waiter_id == retried == "waiter_kept"


async def test_long_titles_and_producer_names_are_kept_the_same_everywhere(
    service: A2uiService, conversations: SqlAlchemyConversationStore
) -> None:
    long_title, long_name = "t" * 200, "n" * 150
    producer = Producer(kind="tool", name=long_name)

    await _render(service, [_create(metadata=_titled(long_title))], "call_1", producer=producer)
    await _render(service, [_data("booking", 1)], "call_2", producer=producer)

    first, second = _items(conversations)
    assert first.data.title == second.data.title == "t" * 200
    assert first.data.producer.name == second.data.producer.name == "n" * 128
    [surface] = service.open_surfaces(SESSION)
    assert surface["title"] == "t" * 200 and surface["producer"]["name"] == "n" * 128


async def test_tool_producers_cannot_delete_mcp_surfaces(service: A2uiService) -> None:
    mcp = Producer("mcp", "docs")
    await _render(
        service, [_create("mcp:docs:form")], "base:mcp:0", producer=mcp, owner_invocation_id=None
    )

    with pytest.raises(A2uiValidationError) as err:
        await service.close_surface(session_id=SESSION, surface_id="mcp:docs:form", op_id="call_1")
    closed = await service.close_surface(
        session_id=SESSION, surface_id="mcp:docs:form", op_id="base:mcp:close", producer=mcp
    )

    assert err.value.code == "VALIDATION_FAILED" and err.value.surface_id == "mcp:docs:form"
    assert closed.revision == 2


async def test_a_retry_with_different_messages_is_refused(
    service: A2uiService, conversations: SqlAlchemyConversationStore
) -> None:
    await _render(service, [_create(), _data("booking", 1)], "call_1")

    with pytest.raises(A2uiValidationError) as err:
        await _render(service, [_create(), _data("booking", 2)], "call_1")

    assert err.value.code == "VALIDATION_FAILED"
    assert err.value.message == "op_id reused with different messages"
    assert len(_items(conversations)) == 1


async def test_a_retry_with_the_same_messages_in_another_key_order_replays(
    service: A2uiService, conversations: SqlAlchemyConversationStore
) -> None:
    create = _create()
    reordered = {
        "createSurface": dict(reversed(create["createSurface"].items())),
        "version": "1.0",
    }
    first = await _render(service, [create], "call_1")

    assert await _render(service, [reordered], "call_1") == first
    assert len(_items(conversations)) == 1


async def test_a_close_op_id_cannot_be_reused_for_a_render(
    service: A2uiService, conversations: SqlAlchemyConversationStore
) -> None:
    await _render(service, [_create()], "call_1")
    await service.close_surface(session_id=SESSION, surface_id="booking", op_id="call_2")

    with pytest.raises(A2uiValidationError) as err:
        await _render(service, [_create()], "call_2")

    assert err.value.message == "op_id reused with different messages"
    assert len(_items(conversations)) == 2


async def test_a_render_op_id_cannot_be_reused_for_a_close(
    service: A2uiService, conversations: SqlAlchemyConversationStore
) -> None:
    await _render(service, [_create()], "call_1")

    with pytest.raises(A2uiValidationError) as err:
        await service.close_surface(session_id=SESSION, surface_id="booking", op_id="call_1")

    assert err.value.message == "op_id reused with different messages"
    assert len(_items(conversations)) == 1 and service.open_surfaces(SESSION)


async def test_a_failed_append_releases_its_surface_at_once(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _render(service, [_create()], "call_1")
    real_append = conversations.append
    monkeypatch.setattr(
        conversations, "append", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down"))
    )
    with pytest.raises(RuntimeError):
        await _render(service, [_data("booking", 1)], "call_2")
    monkeypatch.setattr(conversations, "append", real_append)

    [accepted], _ = await _render(service, [_data("booking", 2)], "call_3")

    assert accepted.revision == 2
    assert [item.data.messages for item in _items(conversations)][-1] == [_data("booking", 2)]


async def test_a_writer_whose_pending_op_expired_aborts_before_appending(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    surfaces: A2uiSurfaceStore,
    monkeypatch: pytest.MonkeyPatch,
    clock: list[int],
) -> None:
    [created], _ = await _render(service, [_create()], "call_1")
    real_stage = service._stage

    async def stage_then_stall(*args: Any, **kwargs: Any) -> None:
        await real_stage(*args, **kwargs)
        # The writer stalls; another replica expires its pending revision.
        clock[0] += 301
        surfaces.rollback_stale_pending(SESSION, created.instance_id)

    monkeypatch.setattr(service, "_stage", stage_then_stall)

    with pytest.raises(A2uiValidationError) as err:
        await _render(service, [_data("booking", 1)], "call_2")

    assert err.value.code == "VALIDATION_FAILED" and "retry" in err.value.message
    assert len(_items(conversations)) == 1
    monkeypatch.setattr(service, "_stage", real_stage)
    [accepted], _ = await _render(service, [_data("booking", 1)], "call_2")
    assert accepted.revision == 2 and len(_items(conversations)) == 2


async def test_two_replicas_cannot_open_more_than_the_cap_together(
    service: A2uiService,
    db_uri: str,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # On SQLite the immediate transaction already serializes staging, so this checks
    # that the limit is enforced inside it, not the head-row lock other engines need.
    monkeypatch.setattr(service_module, "MAX_ACTIVE_SURFACES_PER_SESSION", 2)
    await _render(service, [_create("a")], "call_1")
    # A second replica: its own service and per-session lock over the same database.
    other = A2uiService(surface_store=A2uiSurfaceStore(db_uri), conversation_store=conversations)
    both_checked = asyncio.Barrier(2)
    for replica in (service, other):
        real_stage = replica._stage

        async def stage_together(*args: Any, real_stage: Any = real_stage, **kwargs: Any) -> None:
            await both_checked.wait()  # both read one live surface before either writes
            await real_stage(*args, **kwargs)

        monkeypatch.setattr(replica, "_stage", stage_together)

    results = await asyncio.gather(
        _render(service, [_create("b")], "call_2"),
        _render(other, [_create("c")], "call_3"),
        return_exceptions=True,
    )

    refused = [result for result in results if isinstance(result, A2uiValidationError)]
    assert [error.code for error in refused] == ["LIMIT_EXCEEDED"]
    assert len(service.open_surfaces(SESSION)) == 2


async def test_two_replicas_cannot_both_create_a_surface_id(
    service: A2uiService,
    db_uri: str,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # On SQLite the immediate transaction already serializes staging, so this checks
    # that the limit is enforced inside it, not the head-row lock other engines need.
    other = A2uiService(surface_store=A2uiSurfaceStore(db_uri), conversation_store=conversations)
    both_checked = asyncio.Barrier(2)
    for replica in (service, other):
        real_stage = replica._stage

        async def stage_together(*args: Any, real_stage: Any = real_stage, **kwargs: Any) -> None:
            await both_checked.wait()
            await real_stage(*args, **kwargs)

        monkeypatch.setattr(replica, "_stage", stage_together)

    results = await asyncio.gather(
        _render(service, [_create()], "call_1"),
        _render(other, [_create()], "call_2"),
        return_exceptions=True,
    )

    assert sum(isinstance(result, A2uiValidationError) for result in results) == 1
    assert len(service.open_surfaces(SESSION)) == 1 and len(_items(conversations)) == 1


@pytest.mark.parametrize("op_id", ["日" * 10, "call\n1", ""])
async def test_op_ids_must_be_printable_ascii(service: A2uiService, op_id: str) -> None:
    # Fifty 128-character CJK ids would overflow the instance's stored op list.
    with pytest.raises(A2uiValidationError) as err:
        await _render(service, [_create()], op_id)

    assert err.value.code == "VALIDATION_FAILED"


async def test_two_replicas_cannot_pass_the_rate_cap_together(
    service: A2uiService,
    db_uri: str,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # On SQLite the immediate transaction already serializes staging, so this checks
    # that the limit is enforced inside it, not the head-row lock other engines need.
    monkeypatch.setattr(service_module, "MAX_MUTATIONS_PER_MINUTE", 2)
    await _render(service, [_create("a")], "call_1")
    other = A2uiService(surface_store=A2uiSurfaceStore(db_uri), conversation_store=conversations)
    both_checked = asyncio.Barrier(2)
    for replica in (service, other):
        real_stage = replica._stage

        async def stage_together(*args: Any, real_stage: Any = real_stage, **kwargs: Any) -> None:
            await both_checked.wait()
            await real_stage(*args, **kwargs)

        monkeypatch.setattr(replica, "_stage", stage_together)

    results = await asyncio.gather(
        _render(service, [_create("b")], "call_2"),
        _render(other, [_create("c")], "call_3"),
        return_exceptions=True,
    )

    refused = [result for result in results if isinstance(result, A2uiValidationError)]
    assert [error.code for error in refused] == ["LIMIT_EXCEEDED"]


def _incompressible_texts(count: int, chars: int) -> list[dict[str, Any]]:
    draw = random.Random(0)
    texts = [
        {"id": f"t{index}", "component": "Text", "text": "".join(draw.choices(LETTERS, k=chars))}
        for index in range(count)
    ]
    return [
        {"id": "root", "component": "Column", "children": [text["id"] for text in texts]},
        *texts,
    ]


async def test_a_surface_that_would_not_fit_its_stored_state_is_refused_first(
    service: A2uiService, surfaces: A2uiSurfaceStore
) -> None:
    components = _incompressible_texts(count=40, chars=700)  # about 21 KB stored

    with pytest.raises(A2uiValidationError) as err:
        await _render(service, [_create(), _components("booking", components)], "call_1")

    assert err.value.code == "LIMIT_EXCEEDED" and err.value.surface_id == "booking"
    assert "16383" in err.value.message and "smaller surfaces" in err.value.message
    assert surfaces.list_live(SESSION) == []


def _second_append_fails(
    conversations: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_append = conversations.append
    appends = {"n": 0}

    def second_append_fails(*args: Any, **kwargs: Any):
        appends["n"] += 1
        if appends["n"] == 2:
            raise RuntimeError("conversation database unavailable")
        return real_append(*args, **kwargs)

    monkeypatch.setattr(conversations, "append", second_append_fails)


async def test_a_retry_completes_a_partly_saved_batch(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _second_append_fails(conversations, monkeypatch)
    batch = [_create("a"), _create("b")]
    with pytest.raises(RuntimeError):
        await _render(service, batch, "call_1")  # a's item landed, b's didn't

    accepted, _ = await _render(service, batch, "call_1")

    assert [surface.surface_id for surface in accepted] == ["a", "b"]
    assert sorted(item.data.surface_id for item in _items(conversations)) == ["a", "b"]
    assert sorted(surface["surface_id"] for surface in service.open_surfaces(SESSION)) == [
        "a",
        "b",
    ]


async def test_a_retry_of_a_partly_saved_batch_says_which_changes_expired(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    clock: list[int],
) -> None:
    _second_append_fails(conversations, monkeypatch)
    batch = [_create("a"), _create("b")]
    with pytest.raises(RuntimeError):
        await _render(service, batch, "call_1")
    clock[0] += 301
    await _render(service, [_data("a", 1)], "call_2")  # rolls back b's stale creation

    with pytest.raises(A2uiValidationError) as err:
        await _render(service, batch, "call_1")

    assert err.value.code == "VALIDATION_FAILED" and err.value.surface_id == "b"
    assert "only partly saved" in err.value.message
