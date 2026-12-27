"""Which member stands for a session family in project lists."""

from __future__ import annotations

import pytest

from omnigent.server.session_families import project_families
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_PROJECT_ID = "a" * 32


@pytest.mark.parametrize(
    ("head", "joined", "expected"),
    [
        # A person's session keeps heading the workers its agent created.
        ("person", [], "head"),
        # A role session another session started still counts as the role.
        ("role-created-by-agent", [], "head"),
        # A worker heading a family yields to the person-made session nested beside it.
        ("worker", ["person"], "joined"),
        # With only workers left active, the oldest still stands for the family.
        ("worker", [], "head"),
    ],
)
def test_agent_created_sessions_head_a_family_only_without_a_person_made_member(
    tmp_path, head: str, joined: list[str], expected: str
) -> None:
    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'families.db'}")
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
