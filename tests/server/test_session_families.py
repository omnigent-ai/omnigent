"""Which member stands for a session family in project lists."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.session_families import order_session_family, project_families
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_PROJECT_ID = "a" * 32


@pytest.mark.parametrize(
    ("head", "joined", "expected"),
    [
        # A worker heading a family yields to the person-made session nested beside it.
        ("worker", ["person"], "joined"),
        # A role session another session started still counts as the role, not as a worker.
        ("worker", ["role-created-by-agent"], "joined"),
    ],
)
def test_agent_created_sessions_head_a_family_only_without_a_person_made_member(
    db_uri: str, head: str, joined: list[str], expected: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    lead = store.create_conversation(project_id=_PROJECT_ID).id
    labels = {
        "person": {},
        "role-created-by-agent": {
            PROJECT_IDENTITY_LABEL_KEY: "role",
            CREATED_BY_SESSION_LABEL_KEY: lead,
        },
        "worker": {CREATED_BY_SESSION_LABEL_KEY: lead},
    }
    source = store.create_conversation(project_id=_PROJECT_ID, labels=labels[head])
    worker = store.create_conversation(
        project_id=_PROJECT_ID, labels={CREATED_BY_SESSION_LABEL_KEY: source.id}
    )
    store.add_new_sibling(source.id, worker.id, user_id=None)
    nested = [
        store.create_conversation(project_id=_PROJECT_ID, labels=labels[kind]) for kind in joined
    ]
    for member in nested:
        store.add_new_sibling(source.id, member.id, user_id=None)
    rows = [store.get_conversation(item.id) for item in (source, worker, *nested)]

    _, families = project_families(store, None, rows, None)

    expected_id = source.id if expected == "head" else nested[0].id
    assert {info.representative_id for info in families.values()} == {expected_id}
    assert not any(info.role_created for info in families.values())
    # The store moves and pins a family from the member the list names, and from no other.
    other = next(item.id for item in rows if item.id != expected_id)
    with pytest.raises(OmnigentError) as refused:
        store.set_family_pin(other, "1721760000000", user_id=None)
    assert refused.value.code is ErrorCode.CONFLICT
    store.set_family_pin(expected_id, "1721760000000", user_id=None)
    assert store.set_conversation_project(expected_id, "b" * 32)


@pytest.mark.parametrize(("creator_is_role", "role_created"), [(True, True), (False, False)])
def test_a_worker_left_heading_an_archived_role_family_is_marked_role_created(
    db_uri: str, creator_is_role: bool, role_created: bool
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    creator_labels = {PROJECT_IDENTITY_LABEL_KEY: "role"} if creator_is_role else {}
    creator = store.create_conversation(project_id=_PROJECT_ID, labels=creator_labels)
    worker = store.create_conversation(
        project_id=_PROJECT_ID, labels={CREATED_BY_SESSION_LABEL_KEY: creator.id}
    )
    store.add_new_sibling(creator.id, worker.id, user_id=None)
    store.update_conversation(creator.id, archived=True)

    _, families = project_families(store, None, [store.get_conversation(worker.id)], None)

    assert families[worker.id].representative_id == worker.id
    assert families[worker.id].role_created is role_created


@pytest.mark.parametrize("action", ["nest", "order"])
def test_family_writes_read_only_fixed_label_keys(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    from omnigent.stores.conversation_store import sqlalchemy_store

    store = SqlAlchemyConversationStore(db_uri)
    notes = {f"note.{index}": "x" for index in range(30)}
    source = store.create_conversation(project_id=_PROJECT_ID, labels=notes)
    joining = store.create_conversation(project_id=_PROJECT_ID, labels=notes)
    if action == "order":
        store.add_new_sibling(source.id, joining.id, user_id=None)
    reads: list[tuple[str, ...] | None] = []
    for name in ("_fetch_labels", "_fetch_labels_bulk"):
        original = getattr(sqlalchemy_store, name)

        def recording(*args: Any, _original: Any = original, **kwargs: Any) -> Any:
            reads.append(kwargs.get("keys"))
            return _original(*args, **kwargs)

        monkeypatch.setattr(sqlalchemy_store, name, recording)

    if action == "nest":
        store.set_session_nest(joining.id, source.id, user_id=None)
    else:
        order_session_family(store, None, source.id, [joining.id], user_id=None)

    assert reads and None not in reads
    assert store.get_conversation(joining.id).family_id == source.id


def test_each_member_carries_its_saved_place_in_the_nest(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    head, first, second, unordered = (store.create_conversation() for _ in range(4))
    for member in (first, second, unordered):
        store.add_new_sibling(head.id, member.id, user_id=None)
    store.set_family_order(head.id, [second.id, first.id])
    rows = [store.get_conversation(item.id) for item in (head, first, second, unordered)]

    _, families = project_families(store, None, rows, None)

    assert [families[row.id].position for row in rows] == [None, 1, 0, None]
    assert {families[row.id].representative_id for row in rows} == {head.id}
