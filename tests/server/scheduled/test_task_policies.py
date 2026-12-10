"""A scheduled task's policies on the sessions its runs start, against a real policy store."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.entities import ScheduledTask
from omnigent.entities.scheduled_task import ScheduledTaskPolicy
from omnigent.server.scheduled.task_policies import (
    TaskPoliciesNotSet,
    TaskPolicyConflict,
    remove_task_policies,
    set_task_policies,
    task_policy_id,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore

_ASK = "omnigent.policies.builtins.safety.ask_on_os_tools"
_BLOCK = "omnigent.policies.builtins.safety.block_skills"
_TASK_ID = "0123456789abcdef0123456789abcdef"


class _CountingStore(SqlAlchemyPolicyStore):
    """The real store, counting the writes a run makes."""

    def __init__(self, db_uri: str) -> None:
        super().__init__(db_uri)
        self.writes = 0

    def create(self, *args: Any, **kwargs: Any) -> Any:
        self.writes += 1
        return super().create(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> bool:
        self.writes += 1
        return super().delete(*args, **kwargs)


@pytest.fixture()
def store(db_uri: str) -> _CountingStore:
    return _CountingStore(db_uri)


@pytest.fixture()
def session_id(db_uri: str) -> str:
    return SqlAlchemyConversationStore(db_uri).create_conversation().id


def _task(*policies: ScheduledTaskPolicy) -> ScheduledTask:
    return ScheduledTask(
        id=_TASK_ID,
        name="nightly",
        prompt="p",
        rrule="FREQ=DAILY",
        user_id="alice@example.com",
        agent_id="a" * 32,
        timezone="UTC",
        created_at=1,
        policies=policies,
    )


def _saved(store: SqlAlchemyPolicyStore, session_id: str) -> dict[str, tuple[Any, ...]]:
    return {
        policy.name: (
            policy.id,
            policy.type,
            policy.handler,
            policy.factory_params,
            policy.enabled,
        )
        for policy in store.list_for_session(session_id)
    }


async def test_a_new_session_gets_each_policy_under_the_tasks_own_id(
    store: _CountingStore, session_id: str
) -> None:
    task = _task(
        ScheduledTaskPolicy("ask", _ASK),
        ScheduledTaskPolicy("no_deploy", _BLOCK, {"blocked": ["deploy"]}),
    )

    await set_task_policies(store, task, session_id, continued=False)

    assert _saved(store, session_id) == {
        "ask": (task_policy_id(_TASK_ID, session_id, "ask"), "python", _ASK, None, True),
        "no_deploy": (
            task_policy_id(_TASK_ID, session_id, "no_deploy"),
            "python",
            _BLOCK,
            {"blocked": ["deploy"]},
            True,
        ),
    }


async def test_a_task_without_policies_needs_no_store_and_writes_nothing(
    store: _CountingStore, session_id: str
) -> None:
    await set_task_policies(None, _task(), session_id, continued=False)
    await set_task_policies(store, _task(), session_id, continued=True)

    assert store.writes == 0


async def test_policies_without_a_store_fail_the_run(session_id: str) -> None:
    with pytest.raises(TaskPoliciesNotSet):
        await set_task_policies(
            None, _task(ScheduledTaskPolicy("ask", _ASK)), session_id, continued=False
        )


async def test_a_continued_session_is_rewritten_only_where_the_task_changed(
    store: _CountingStore, session_id: str
) -> None:
    first = _task(
        ScheduledTaskPolicy("ask", _ASK),
        ScheduledTaskPolicy("no_deploy", _BLOCK, {"blocked": ["deploy"]}),
    )
    await set_task_policies(store, first, session_id, continued=False)
    store.writes = 0

    await set_task_policies(store, first, session_id, continued=True)
    assert store.writes == 0

    # The owner turned one off in the session, and the task's arguments changed.
    store.update(task_policy_id(_TASK_ID, session_id, "ask"), session_id, enabled=False)
    changed = _task(
        ScheduledTaskPolicy("ask", _ASK),
        ScheduledTaskPolicy("no_deploy", _BLOCK, {"blocked": ["deploy", "release"]}),
    )
    await set_task_policies(store, changed, session_id, continued=True)

    saved = _saved(store, session_id)
    assert saved["ask"][4] is True
    assert saved["no_deploy"][3] == {"blocked": ["deploy", "release"]}
    assert len(saved) == 2


async def test_a_policy_the_owner_added_under_the_same_name_is_a_conflict(
    store: _CountingStore, session_id: str
) -> None:
    store.create(
        policy_id="f" * 32, session_id=session_id, name="ask", type="python", handler=_BLOCK
    )

    with pytest.raises(TaskPolicyConflict) as conflict:
        await set_task_policies(
            store, _task(ScheduledTaskPolicy("ask", _ASK)), session_id, continued=True
        )

    assert conflict.value.name == "ask"
    # The owner's policy is untouched.
    assert _saved(store, session_id) == {"ask": ("f" * 32, "python", _BLOCK, None, True)}


async def test_removing_dropped_policies_leaves_the_owners_and_the_kept_ones(
    store: _CountingStore, session_id: str
) -> None:
    task = _task(ScheduledTaskPolicy("ask", _ASK), ScheduledTaskPolicy("no_deploy", _BLOCK))
    await set_task_policies(store, task, session_id, continued=False)
    # Not the task's: it is under another ID, though the task once had this name.
    store.create(
        policy_id="f" * 32, session_id=session_id, name="mine", type="python", handler=_ASK
    )

    await remove_task_policies(store, _TASK_ID, session_id, ["no_deploy", "mine"])

    assert set(_saved(store, session_id)) == {"ask", "mine"}
