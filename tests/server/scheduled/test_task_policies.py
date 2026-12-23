"""A scheduled task's policies on the sessions its runs start, against real stores."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest

from omnigent.entities import Conversation
from omnigent.entities.scheduled_task import ScheduledTaskPolicy
from omnigent.errors import OmnigentError
from omnigent.server.scheduled import task_policies
from omnigent.server.scheduled.task_policies import (
    TaskPoliciesNotSet,
    TaskPolicyConflict,
    keep_task_policies_on_session,
    launch_policies,
    resolve_launch_tree,
    set_launched_session_policies,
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


async def test_a_cancelled_sync_finishes_its_write_before_a_later_sync_starts(
    store: _CountingStore, session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run cancelled while it sets policies cannot overwrite the next sync's newer list."""
    started, release = threading.Event(), threading.Event()
    sync_managed = SqlAlchemyPolicyStore.sync_managed

    def paused_once(policy_store: SqlAlchemyPolicyStore, *args: Any, **kwargs: Any) -> int:
        if not started.is_set():
            started.set()
            assert release.wait(timeout=30)
        return sync_managed(policy_store, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyPolicyStore, "sync_managed", paused_once)
    evicted: list[str] = []
    monkeypatch.setattr(
        task_policies,
        "invalidate_session_policy_specs_cache",
        lambda session: evicted.append(session),
    )

    older = asyncio.create_task(sync_task_policies(store, _TASK_ID, (_ASK_POLICY,), session_id))
    assert await asyncio.to_thread(started.wait, 30)
    older.cancel()
    # Cancelled, it still holds its caller until the write is done.
    done, _pending = await asyncio.wait({older}, timeout=0.3)
    assert not done
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await older
    assert evicted == [session_id]

    await sync_task_policies(store, _TASK_ID, (_BLOCK_POLICY,), session_id)

    assert set(_saved(store, session_id)) == {_BLOCK_POLICY.name}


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


def _labelled(conversations: SqlAlchemyConversationStore, labels: dict[str, str]) -> Conversation:
    session = conversations.create_conversation()
    conversations.set_labels(session.id, labels)
    loaded = conversations.get_conversation(session.id)
    assert loaded is not None
    return loaded


_RUN_LABELS = {
    SCHEDULED_TASK_ORIGIN_LABEL_KEY: _TASK_ID,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "run",
}
# A run's session the automation set policies on.
_GUARDED_RUN_LABELS = {**_RUN_LABELS, SCHEDULED_TASK_POLICIES_LABEL_KEY: _TASK_ID}
_Found = tuple[str | None, str | None, tuple[ScheduledTaskPolicy, ...]]


def _found(
    source: Conversation, conversations: SqlAlchemyConversationStore, tasks: Any, store: Any
) -> _Found | None:
    """The run's automation, the policies' automation, and the policies a launch gets."""
    tree = resolve_launch_tree(
        source, conversation_store=conversations, scheduled_task_store=tasks
    )
    if tree is None:
        return None
    return tree.run_task_id, tree.policy_task_id, launch_policies(tree, store)


def _task(tasks: SqlAlchemyScheduledTaskStore, task_id: str, *policies: ScheduledTaskPolicy):
    return tasks.create(
        scheduled_task_id=task_id,
        name="n",
        prompt="p",
        rrule="FREQ=DAILY",
        user_id="alice",
        agent_id="a" * 32,
        timezone="UTC",
        policies=policies,
    )


def test_a_launch_gets_the_policies_of_the_automation_that_keeps_them_on_its_root(
    db_uri: str, conversations: SqlAlchemyConversationStore, store: _CountingStore
) -> None:
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    task = _task(tasks, _TASK_ID, _ASK_POLICY)
    other = _task(tasks, "f" * 32)
    kept = {SCHEDULED_TASK_POLICIES_LABEL_KEY: task.id}
    guarded = (task.id, task.id, (_ASK_POLICY,))

    def found(labels: dict[str, str]) -> _Found | None:
        return _found(_labelled(conversations, labels), conversations, tasks, store)

    assert found(_GUARDED_RUN_LABELS) == guarded
    assert found({SCHEDULED_TASK_LAUNCH_LABEL_KEY: task.id, **kept}) == guarded
    # A session its owner picked for the automation to continue has no run labels.
    assert found(kept) == (None, task.id, (_ASK_POLICY,))
    # Another automation started the session; this one continues it with policies.
    started_by_other = {
        SCHEDULED_TASK_ORIGIN_LABEL_KEY: other.id,
        SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "run",
    }
    assert found({**started_by_other, **kept}) == (other.id, task.id, (_ASK_POLICY,))
    # A run's session from before the automation had policies holds none to hand on.
    assert found(_RUN_LABELS) == (task.id, None, ())
    assert found({SCHEDULED_TASK_POLICIES_LABEL_KEY: SCHEDULED_TASK_POLICIES_CLEARED}) is None
    # A fork keeps only the origin label, which names no run tree.
    assert found({SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id}) is None
    assert _found(conversations.create_conversation(), conversations, tasks, store) is None

    # A deleted automation's session still hands its policies on.
    tasks.update(task.id, state="deleted")
    assert found(_GUARDED_RUN_LABELS) == guarded


async def test_a_refused_takeover_leaves_the_session_and_its_launches_with_the_first_automation(
    db_uri: str,
    conversations: SqlAlchemyConversationStore,
    store: _CountingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    first = _task(tasks, _TASK_ID, _BLOCK_POLICY)
    # The same name with nothing blocked: weaker than what the session enforces.
    weaker = ScheduledTaskPolicy("no_deploy", _BLOCK, {"blocked": []})
    second = _task(tasks, "f" * 32, weaker)
    session_id = conversations.create_conversation().id
    stores = (conversations, store)

    def label() -> str | None:
        session = conversations.get_conversation(session_id)
        assert session is not None
        return session.labels.get(SCHEDULED_TASK_POLICIES_LABEL_KEY)

    await keep_task_policies_on_session(
        *stores, first.id, first.policies, session_id, held_by=None
    )
    enforced = _saved(store, session_id)
    assert label() == first.id

    # What a launch would follow at the moment each write of policies starts.
    followed: list[str | None] = []
    # Each entry holds the next write of policies until ``release`` is set.
    holds: list[bool] = []
    started, release = threading.Event(), threading.Event()
    sync_managed = SqlAlchemyPolicyStore.sync_managed

    def observed(policy_store: SqlAlchemyPolicyStore, *args: Any, **kwargs: Any) -> int:
        followed.append(label())
        if holds:
            holds.pop()
            started.set()
            assert release.wait(timeout=30)
        return sync_managed(policy_store, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyPolicyStore, "sync_managed", observed)

    # The first automation's policy holds the name, so the second's is refused.
    with pytest.raises(TaskPolicyConflict):
        await keep_task_policies_on_session(
            *stores, second.id, second.policies, session_id, held_by=first.id
        )
    # The label never named the second automation, not even while it was trying.
    assert followed == [first.id]
    assert label() == first.id
    assert _saved(store, session_id) == enforced

    # A session launched now is given what its launcher enforces, not what was refused.
    launcher = conversations.get_conversation(session_id)
    assert launcher is not None
    tree = resolve_launch_tree(
        launcher, conversation_store=conversations, scheduled_task_store=tasks
    )
    launched = conversations.create_conversation().id
    await set_launched_session_policies(
        tree, launched, enabled=True, conversation_store=conversations, policy_store=store
    )
    assert [
        (policy.name, policy.factory_params) for policy in store.list_for_session(launched)
    ] == [("no_deploy", {"blocked": ["deploy"]})]

    # A caller whose read of the label is out of date takes nothing over and writes
    # nothing, so a policy the owner disabled is not switched back on.
    followed.clear()
    with pytest.raises(TaskPoliciesNotSet):
        await keep_task_policies_on_session(
            *stores, second.id, (_ASK_POLICY,), session_id, held_by=None
        )
    assert followed == []
    assert label() == first.id
    assert _saved(store, session_id) == enforced
    # Policies under other names are added, and then the label follows them, even
    # when the caller is cancelled while they are being written.
    holds.append(True)
    takeover = asyncio.create_task(
        keep_task_policies_on_session(
            *stores, second.id, (_ASK_POLICY,), session_id, held_by=first.id
        )
    )
    assert await asyncio.to_thread(started.wait, 30)
    takeover.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await takeover
    assert followed == [first.id]
    assert label() == second.id
    assert set(_saved(store, session_id)) == {"no_deploy", "ask"}

    # Two takeovers by one automation overlap, as a run and an edit can. The one
    # that loses the label leaves the policies the winner wrote.
    third = _task(tasks, "e" * 32, ScheduledTaskPolicy("ask_shell", _ASK))
    started.clear()
    release.clear()
    holds.append(True)
    loser = asyncio.create_task(
        keep_task_policies_on_session(
            *stores, third.id, third.policies, session_id, held_by=second.id
        )
    )
    assert await asyncio.to_thread(started.wait, 30)
    await keep_task_policies_on_session(
        *stores, third.id, third.policies, session_id, held_by=second.id
    )
    release.set()
    with pytest.raises(TaskPoliciesNotSet):
        await loser
    assert label() == third.id
    assert set(_saved(store, session_id)) == {"no_deploy", "ask", "ask_shell"}


class _NeverRead:
    def list_managed(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("a session no automation keeps policies on must not be read")


async def test_a_launch_after_its_automation_is_gone_gets_what_it_left_on_the_root(
    db_uri: str, conversations: SqlAlchemyConversationStore, store: _CountingStore
) -> None:
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    run = _labelled(conversations, _GUARDED_RUN_LABELS)
    await sync_task_policies(store, _TASK_ID, (_BLOCK_POLICY,), run.id)
    store.create(policy_id="f" * 32, session_id=run.id, name="mine", type="python", handler=_ASK)

    # Only what the automation set, not what the session's owner added.
    assert _found(run, conversations, tasks, store) == (_TASK_ID, _TASK_ID, (_BLOCK_POLICY,))
    # A run of an automation that never had policies costs no policy read.
    unguarded = _labelled(conversations, _RUN_LABELS)
    assert _found(unguarded, conversations, tasks, _NeverRead()) == (_TASK_ID, None, ())


class _Unreachable:
    def get(self, task_id: str) -> None:
        raise RuntimeError("store unreachable")


def test_a_failed_automation_lookup_is_not_taken_for_one_without_policies(
    conversations: SqlAlchemyConversationStore, store: _CountingStore
) -> None:
    guarded = _labelled(conversations, _GUARDED_RUN_LABELS)
    picked = _labelled(conversations, {SCHEDULED_TASK_POLICIES_LABEL_KEY: _TASK_ID})
    for source in (guarded, picked):
        with pytest.raises(RuntimeError, match="store unreachable"):
            _found(source, conversations, _Unreachable(), store)

    # Sharing is best effort: a run no automation keeps policies on still launches.
    unguarded = _labelled(conversations, _RUN_LABELS)
    assert _found(unguarded, conversations, _Unreachable(), _NeverRead()) == (_TASK_ID, None, ())
    # And a caller that will refuse the launch anyway does not read the automation.
    tree = resolve_launch_tree(
        picked,
        conversation_store=conversations,
        scheduled_task_store=_Unreachable(),
        read_policy_task=False,
    )
    assert tree is not None and tree.policy_task_id == _TASK_ID


def test_a_launch_from_a_sub_agent_uses_the_root_its_caller_already_read(
    conversations: SqlAlchemyConversationStore,
) -> None:
    root = _labelled(conversations, {SCHEDULED_TASK_POLICIES_LABEL_KEY: _TASK_ID})
    sub_agent = conversations.create_conversation(parent_conversation_id=root.id)
    other = _labelled(conversations, {})

    class _NoRootRead:
        def get_conversation(self, session_id: str) -> None:
            raise AssertionError("the root the caller passed must not be read again")

    def policy_task_id(conversation_store: Any, passed: Conversation | None) -> str | None:
        tree = resolve_launch_tree(
            sub_agent,
            conversation_store=conversation_store,
            scheduled_task_store=None,
            read_policy_task=False,
            root=passed,
        )
        return tree.policy_task_id if tree is not None else None

    assert policy_task_id(_NoRootRead(), root) == _TASK_ID
    # Anything but the sub-agent's own root is ignored, and the root is read.
    assert policy_task_id(conversations, other) == _TASK_ID
    assert policy_task_id(conversations, None) == _TASK_ID


async def test_while_the_feature_is_off_a_guarded_session_launches_nothing_and_reads_nothing(
    conversations: SqlAlchemyConversationStore, store: _CountingStore
) -> None:
    def tree(labels: dict[str, str]) -> Any:
        return resolve_launch_tree(
            _labelled(conversations, labels),
            conversation_store=conversations,
            scheduled_task_store=_Unreachable(),
            read_policy_task=False,
        )

    launched = conversations.create_conversation().id
    stores = {"conversation_store": conversations, "policy_store": _NeverRead()}

    with pytest.raises(OmnigentError, match="turned off"):
        await set_launched_session_policies(
            tree(_GUARDED_RUN_LABELS), launched, enabled=False, **stores
        )
    # Everything else launches as it did before automations had policies.
    await set_launched_session_policies(tree(_RUN_LABELS), launched, enabled=False, **stores)
    await set_launched_session_policies(None, launched, enabled=False, **stores)

    assert store.list_for_session(launched) == []
    # A launcher whose root could not be read may be guarded, so it launches nothing
    # either, whatever the feature says.
    for enabled in (False, True):
        with pytest.raises(OmnigentError, match="was not started"):
            await set_launched_session_policies(
                RuntimeError("down"), launched, enabled=enabled, **stores
            )
