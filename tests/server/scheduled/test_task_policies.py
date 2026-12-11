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
    resolve_launch_tree,
    sync_task_policies,
    task_policy_id,
)
from omnigent.stores import policy_store as policy_store_module
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_POLICIES_CLEARED,
    SCHEDULED_TASK_POLICIES_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.policy_store import SessionPolicyLimitExceeded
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


async def test_a_session_with_more_policies_than_a_sync_reads_is_refused_unchanged(
    store: _CountingStore, session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(policy_store_module, "MANAGED_SESSION_POLICY_READ_LIMIT", 2)
    await sync_task_policies(store, _TASK_ID, (_ASK_POLICY, _BLOCK_POLICY), session_id)
    # The owner's third policy puts the session over what one sync may read.
    store.create(
        policy_id="f" * 32, session_id=session_id, name="mine", type="python", handler=_ASK
    )
    before = _saved(store, session_id)

    with pytest.raises(TaskPoliciesNotSet):
        await sync_task_policies(store, _TASK_ID, (), session_id)
    with pytest.raises(SessionPolicyLimitExceeded):
        store.list_managed(session_id, manages=lambda policy_id, name: True)

    assert _saved(store, session_id) == before


def _run_session(
    conversations: SqlAlchemyConversationStore, labels: dict[str, str]
) -> Conversation:
    session = conversations.create_conversation()
    conversations.set_labels(session.id, labels)
    loaded = conversations.get_conversation(session.id)
    assert loaded is not None
    return loaded


_RUN_LABELS = {
    SCHEDULED_TASK_ORIGIN_LABEL_KEY: _TASK_ID,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "run",
}


def _found(
    source: Conversation,
    conversations: SqlAlchemyConversationStore,
    tasks: Any,
    store: Any,
) -> tuple[str, tuple[ScheduledTaskPolicy, ...]] | None:
    tree = resolve_launch_tree(
        source, conversation_store=conversations, scheduled_task_store=tasks
    )
    return None if tree is None else (tree.via, launch_policies(tree, store))


def test_a_launch_gets_the_policies_of_the_automation_its_tree_belongs_to(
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
    run = _run_session(conversations, _RUN_LABELS)
    worker = _run_session(conversations, {SCHEDULED_TASK_LAUNCH_LABEL_KEY: task.id})
    # A session its owner picked for the automation to continue has no run labels.
    picked = _run_session(conversations, {SCHEDULED_TASK_POLICIES_LABEL_KEY: task.id})
    cleared = _run_session(
        conversations, {SCHEDULED_TASK_POLICIES_LABEL_KEY: SCHEDULED_TASK_POLICIES_CLEARED}
    )
    # A fork keeps the origin label, and is neither a run's session nor the continued one.
    fork = _run_session(conversations, {SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id})
    plain = conversations.create_conversation()

    assert _found(run, conversations, tasks, store) == ("origin", (_ASK_POLICY,))
    assert _found(worker, conversations, tasks, store) == ("launch", (_ASK_POLICY,))
    assert _found(picked, conversations, tasks, store) == ("policies", (_ASK_POLICY,))
    for outside in (cleared, fork, plain):
        assert _found(outside, conversations, tasks, store) is None

    # A deleted automation's run still hands its policies on.
    tasks.update(task.id, state="deleted")
    assert _found(run, conversations, tasks, store) == ("origin", (_ASK_POLICY,))


def test_a_launch_from_a_run_whose_automation_never_had_policies_reads_none(
    db_uri: str, conversations: SqlAlchemyConversationStore
) -> None:
    # The automation's row is gone, and nothing says it set policies on its run's session.
    run = _run_session(conversations, _RUN_LABELS)

    class _NeverRead:
        def list_managed(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("a policy-free tree must not read the policy table")

    found = _found(run, conversations, SqlAlchemyScheduledTaskStore(db_uri), _NeverRead())

    assert found == ("origin", ())


async def test_a_launch_from_a_run_whose_automation_is_gone_gets_the_run_sessions_policies(
    db_uri: str, conversations: SqlAlchemyConversationStore, store: _CountingStore
) -> None:
    run = _run_session(conversations, {**_RUN_LABELS, SCHEDULED_TASK_POLICIES_LABEL_KEY: _TASK_ID})
    await sync_task_policies(store, _TASK_ID, (_BLOCK_POLICY,), run.id)
    store.create(policy_id="f" * 32, session_id=run.id, name="mine", type="python", handler=_ASK)

    found = _found(run, conversations, SqlAlchemyScheduledTaskStore(db_uri), store)

    # Only what the automation set, not what the session's owner added.
    assert found == ("origin", (_BLOCK_POLICY,))


def test_a_launch_that_cannot_look_up_its_automation_is_not_taken_for_one_without_policies(
    conversations: SqlAlchemyConversationStore, store: _CountingStore
) -> None:
    run = _run_session(conversations, _RUN_LABELS)

    class _Unreachable:
        def get(self, task_id: str) -> None:
            raise RuntimeError("store unreachable")

    with pytest.raises(RuntimeError, match="store unreachable"):
        _found(run, conversations, _Unreachable(), store)
