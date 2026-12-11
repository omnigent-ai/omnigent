"""A scheduled task's policies on the sessions its runs start, against real stores."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.entities import Conversation
from omnigent.entities.scheduled_task import ScheduledTaskPolicy
from omnigent.server.scheduled.task_policies import (
    TaskPoliciesNotSet,
    TaskPolicyConflict,
    launch_policies,
    sync_task_policies,
    task_policy_id,
)
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

_ASK = "omnigent.policies.builtins.safety.ask_on_os_tools"
_BLOCK = "omnigent.policies.builtins.safety.block_skills"
_TASK_ID = "0123456789abcdef0123456789abcdef"
_ASK_POLICY = ScheduledTaskPolicy("ask", _ASK)
_BLOCK_POLICY = ScheduledTaskPolicy("no_deploy", _BLOCK, {"blocked": ["deploy"]})


class _CountingStore(SqlAlchemyPolicyStore):
    """The real store, recording how many rows each sync wrote."""

    def __init__(self, db_uri: str) -> None:
        super().__init__(db_uri)
        self.writes: list[int] = []

    def sync_managed(self, *args: Any, **kwargs: Any) -> int:
        changed = super().sync_managed(*args, **kwargs)
        self.writes.append(changed)
        return changed


@pytest.fixture()
def store(db_uri: str) -> _CountingStore:
    return _CountingStore(db_uri)


@pytest.fixture()
def conversations(db_uri: str) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(db_uri)


@pytest.fixture()
def session_id(conversations: SqlAlchemyConversationStore) -> str:
    return conversations.create_conversation().id


def _saved(store: SqlAlchemyPolicyStore, session_id: str) -> dict[str, tuple[Any, ...]]:
    return {
        saved.name: (saved.id, saved.type, saved.handler, saved.factory_params, saved.enabled)
        for saved in store.list_for_session(session_id)
    }


async def test_a_session_gets_each_policy_under_the_tasks_own_id(
    store: _CountingStore, session_id: str
) -> None:
    await sync_task_policies(store, _TASK_ID, (_ASK_POLICY, _BLOCK_POLICY), session_id)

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


async def test_policies_without_a_store_are_not_set(session_id: str) -> None:
    with pytest.raises(TaskPoliciesNotSet):
        await sync_task_policies(None, _TASK_ID, (_ASK_POLICY,), session_id)


async def test_a_session_already_up_to_date_is_not_written(
    store: _CountingStore, session_id: str
) -> None:
    # Empty arguments are stored as none, and still count as unchanged.
    policies = (_ASK_POLICY, ScheduledTaskPolicy("no_skills", _BLOCK, {}))
    await sync_task_policies(store, _TASK_ID, policies, session_id)
    await sync_task_policies(store, _TASK_ID, policies, session_id)

    assert store.writes == [2, 0]


async def test_a_sync_rewrites_what_changed_and_removes_what_the_task_dropped(
    store: _CountingStore, session_id: str
) -> None:
    await sync_task_policies(store, _TASK_ID, (_ASK_POLICY, _BLOCK_POLICY), session_id)
    # The owner turned one off in the session and added one of their own.
    store.update(task_policy_id(_TASK_ID, session_id, "ask"), session_id, enabled=False)
    store.create(
        policy_id="f" * 32, session_id=session_id, name="mine", type="python", handler=_ASK
    )

    await sync_task_policies(store, _TASK_ID, (_ASK_POLICY,), session_id)

    assert _saved(store, session_id) == {
        "ask": (task_policy_id(_TASK_ID, session_id, "ask"), "python", _ASK, None, True),
        "mine": ("f" * 32, "python", _ASK, None, True),
    }

    await sync_task_policies(store, _TASK_ID, (), session_id)

    assert set(_saved(store, session_id)) == {"mine"}


async def test_a_policy_the_owner_added_under_the_same_name_is_a_conflict(
    store: _CountingStore, session_id: str
) -> None:
    store.create(
        policy_id="f" * 32, session_id=session_id, name="ask", type="python", handler=_BLOCK
    )

    with pytest.raises(TaskPolicyConflict) as conflict:
        await sync_task_policies(store, _TASK_ID, (_BLOCK_POLICY, _ASK_POLICY), session_id)

    assert conflict.value.name == "ask"
    # Nothing was written, the task's other policy included.
    assert _saved(store, session_id) == {"ask": ("f" * 32, "python", _BLOCK, None, True)}


async def test_a_sync_that_fails_part_way_keeps_the_policies_the_session_had(
    store: _CountingStore, session_id: str
) -> None:
    await sync_task_policies(store, _TASK_ID, (_ASK_POLICY, _BLOCK_POLICY), session_id)
    before = _saved(store, session_id)
    # The first is dropped and the second changed before the third cannot be stored.
    unstorable = ScheduledTaskPolicy("broken", _BLOCK, {"blocked": {"not", "json"}})
    changed = ScheduledTaskPolicy("no_deploy", _BLOCK, {"blocked": ["release"]})

    with pytest.raises(TaskPoliciesNotSet):
        await sync_task_policies(store, _TASK_ID, (changed, unstorable), session_id)

    assert _saved(store, session_id) == before


def _run_session(
    conversations: SqlAlchemyConversationStore, task_id: str, labels: dict[str, str]
) -> Conversation:
    session = conversations.create_conversation()
    conversations.set_labels(session.id, {SCHEDULED_TASK_ORIGIN_LABEL_KEY: task_id, **labels})
    loaded = conversations.get_conversation(session.id)
    assert loaded is not None
    return loaded


def test_a_launch_gets_the_automations_policies_and_a_deleted_automations(
    db_uri: str, conversations: SqlAlchemyConversationStore, store: _CountingStore
) -> None:
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    task = tasks.create(
        scheduled_task_id=_TASK_ID,
        name="n",
        prompt="p",
        rrule="FREQ=DAILY",
        user_id="alice",
        agent_id="a" * 32,
        timezone="UTC",
        policies=(_ASK_POLICY,),
    )
    run = _run_session(conversations, task.id, {SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "run"})
    plain = conversations.create_conversation()
    # A session with the origin label that is neither a run's nor the continued one.
    fork = _run_session(conversations, task.id, {})
    stores = {
        "conversation_store": conversations,
        "scheduled_task_store": tasks,
        "policy_store": store,
    }

    assert launch_policies(plain, **stores) is None
    assert launch_policies(fork, **stores) is None
    assert launch_policies(run, **stores) == (task.id, (_ASK_POLICY,))

    tasks.update(task.id, state="deleted")
    assert launch_policies(run, **stores) == (task.id, (_ASK_POLICY,))


async def test_a_launch_from_a_run_whose_automation_is_gone_gets_the_run_sessions_policies(
    db_uri: str, conversations: SqlAlchemyConversationStore, store: _CountingStore
) -> None:
    run = _run_session(conversations, _TASK_ID, {SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "run"})
    await sync_task_policies(store, _TASK_ID, (_BLOCK_POLICY,), run.id)
    store.create(policy_id="f" * 32, session_id=run.id, name="mine", type="python", handler=_ASK)

    found = launch_policies(
        run,
        conversation_store=conversations,
        scheduled_task_store=SqlAlchemyScheduledTaskStore(db_uri),
        policy_store=store,
    )

    # Only what the automation set, not what the session's owner added.
    assert found == (_TASK_ID, (_BLOCK_POLICY,))


def test_a_launch_that_cannot_look_up_its_automation_is_not_taken_for_one_without_policies(
    conversations: SqlAlchemyConversationStore, store: _CountingStore
) -> None:
    run = _run_session(conversations, _TASK_ID, {SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "run"})

    class _Unreachable:
        def get(self, task_id: str) -> None:
            raise RuntimeError("store unreachable")

    with pytest.raises(RuntimeError, match="store unreachable"):
        launch_policies(
            run,
            conversation_store=conversations,
            scheduled_task_store=_Unreachable(),
            policy_store=store,
        )
