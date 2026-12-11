"""Archiving the idle sessions an automation's runs launched (:mod:`.idle_archive`).

Candidates come from the real scheduled task and conversation stores. The archive
through the session routes is covered end to end in ``test_session_orchestration.py``.
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from omnigent.entities import ScheduledTask
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.scheduled.idle_archive import (
    MAX_ARCHIVES_PER_RUN,
    RUN_SESSION_SCAN,
    archive_idle_launched_sessions,
    idle_launched_sessions,
)
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
    family_pinned_label_key,
    pinned_label_key,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.server.integration.conversation_helpers import set_updated_at

_OWNER = "alice@example.com"
_IDLE_BEFORE = 1_000_000


@pytest.fixture
def tasks(db_uri: str) -> SqlAlchemyScheduledTaskStore:
    return SqlAlchemyScheduledTaskStore(db_uri)


@pytest.fixture
def conversations(db_uri: str) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(db_uri)


@pytest.fixture
def task(tasks: SqlAlchemyScheduledTaskStore) -> ScheduledTask:
    return tasks.create(
        uuid.uuid4().hex,
        "triage",
        "Start a worker for each new item",
        "FREQ=HOURLY",
        _OWNER,
        uuid.uuid4().hex,
        "UTC",
        idle_archive_minutes=30,
    )


def _family_member(
    db_uri: str,
    conversations: SqlAlchemyConversationStore,
    root_id: str,
    *,
    updated_at: int,
    labels: dict[str, str],
    runner_id: str | None = None,
) -> str:
    member = conversations.create_conversation(labels=labels, runner_id=runner_id)
    conversations.add_new_sibling(root_id, member.id, user_id=_OWNER)
    set_updated_at(db_uri, member.id, updated_at)
    return member.id


def _run_session(
    db_uri: str,
    conversations: SqlAlchemyConversationStore,
    tasks: Any,
    task: ScheduledTask,
    *,
    scheduled_at: int = 0,
) -> str:
    root = conversations.create_conversation(runner_id="runner_root")
    tasks.create_run(uuid.uuid4().hex, task.id, "succeeded", scheduled_at, conversation_id=root.id)
    set_updated_at(db_uri, root.id, _IDLE_BEFORE - 3600)
    return root.id


def _idle_ids(task, tasks, conversations) -> list[str]:
    found = idle_launched_sessions(
        task,
        scheduled_task_store=tasks,
        conversation_store=conversations,
        idle_before=_IDLE_BEFORE,
    )
    return [session.id for session in found]


@pytest.mark.parametrize(
    ("case", "archives"),
    [
        ("idle", True),
        # The kept session of a continue automation has no run of its own here.
        ("kept_session_family", True),
        ("active_since", False),
        ("busy", False),
        ("pinned_by_owner", False),
        ("family_pinned_by_owner", False),
        ("launched_by_another_automation", False),
        ("already_archived", False),
        # Archiving can stop a runner another live family member still uses.
        ("shares_a_runner", False),
        ("shares_a_runner_with_another_idle_worker", False),
    ],
)
def test_a_run_archives_only_idle_sessions_its_automation_launched(
    db_uri, tasks, conversations, task, case, archives
) -> None:
    if case == "kept_session_family":
        root_id = conversations.create_conversation().id
        task = tasks.update(task.id, session_mode="continue", session_id=root_id)
    else:
        root_id = _run_session(db_uri, conversations, tasks, task)
    labels = {
        "launched_by_another_automation": {SCHEDULED_TASK_LAUNCH_LABEL_KEY: uuid.uuid4().hex},
    }.get(case, {SCHEDULED_TASK_LAUNCH_LABEL_KEY: task.id})
    if case == "pinned_by_owner":
        labels[pinned_label_key(_OWNER)] = "1"
    if case == "shares_a_runner_with_another_idle_worker":
        _family_member(
            db_uri,
            conversations,
            root_id,
            updated_at=_IDLE_BEFORE,
            labels=dict(labels),
            runner_id="runner_worker",
        )
    member_id = _family_member(
        db_uri,
        conversations,
        root_id,
        updated_at=_IDLE_BEFORE + 1 if case == "active_since" else _IDLE_BEFORE,
        labels=labels,
        runner_id="runner_root" if case == "shares_a_runner" else "runner_worker",
    )
    if case == "family_pinned_by_owner":
        conversations.set_family_pin(root_id, "1", user_id=_OWNER)
        # A family pin is written onto its members, not the session's own pin key.
        assert family_pinned_label_key(_OWNER) in conversations.get_conversation(member_id).labels
    if case == "busy":
        conversations.set_session_live_status(member_id, "running")
    elif case == "already_archived":
        conversations.update_conversation(member_id, archived=True)

    assert _idle_ids(task, tasks, conversations) == ([member_id] if archives else [])


def test_a_run_finds_idle_workers_of_a_run_more_than_its_scan_ago(
    db_uri, tasks, conversations, task
) -> None:
    root_id = _run_session(db_uri, conversations, tasks, task)
    worker_id = _family_member(
        db_uri,
        conversations,
        root_id,
        updated_at=_IDLE_BEFORE,
        labels={SCHEDULED_TASK_LAUNCH_LABEL_KEY: task.id},
    )
    # Runs scheduled after the cutoff cannot have launched an idle session.
    for offset in range(RUN_SESSION_SCAN + 2):
        _run_session(db_uri, conversations, tasks, task, scheduled_at=_IDLE_BEFORE + 1 + offset)

    assert _idle_ids(task, tasks, conversations) == [worker_id]


def test_a_run_archives_the_longest_idle_sessions_first_up_to_its_limit(
    db_uri, tasks, conversations, task
) -> None:
    root_id = _run_session(db_uri, conversations, tasks, task)
    labels = {SCHEDULED_TASK_LAUNCH_LABEL_KEY: task.id}
    members = [
        _family_member(
            db_uri, conversations, root_id, updated_at=_IDLE_BEFORE - offset, labels=labels
        )
        for offset in range(MAX_ARCHIVES_PER_RUN + 2)
    ]

    assert _idle_ids(task, tasks, conversations) == members[::-1][:MAX_ARCHIVES_PER_RUN]


def _app_state(enabled: bool, archive: Any) -> SimpleNamespace:
    features = {Feature.AUTOMATION_IDLE_ARCHIVE} if enabled else set()
    return SimpleNamespace(
        feature_flags=FeatureFlags(frozenset(features)), session_archive=archive
    )


@pytest.mark.parametrize("case", ["feature_off", "setting_off", "no_archive_hook"])
async def test_a_run_archives_nothing_unless_the_setting_and_feature_are_on(
    tasks, task, case
) -> None:
    archive = Mock()
    if case == "setting_off":
        task = tasks.update(task.id, idle_archive_minutes=None)
    state = _app_state(case != "feature_off", None if case == "no_archive_hook" else archive)
    store, conversation_store = Mock(wraps=tasks), Mock()

    archived = await archive_idle_launched_sessions(
        task, app_state=state, scheduled_task_store=store, conversation_store=conversation_store
    )

    assert archived == 0
    # Off means no reads, not just no archives.
    assert store.mock_calls == [] and conversation_store.mock_calls == []
    assert archive.mock_calls == []


async def test_a_run_goes_ahead_when_archiving_fails(
    db_uri, tasks, conversations, task, caplog
) -> None:
    root_id = _run_session(db_uri, conversations, tasks, task)
    labels = {SCHEDULED_TASK_LAUNCH_LABEL_KEY: task.id}
    first, second = (
        _family_member(
            db_uri, conversations, root_id, updated_at=_IDLE_BEFORE - 60, labels=labels
        ),
        _family_member(db_uri, conversations, root_id, updated_at=_IDLE_BEFORE, labels=labels),
    )
    calls: list[tuple[str, str, int]] = []

    async def archive(request, owner, session_id, *, expected_runner, idle_before):
        calls.append((owner, session_id, idle_before))
        if session_id == first:
            raise RuntimeError("runner is on another replica")
        return True

    now = _IDLE_BEFORE + 30 * 60
    state = _app_state(True, archive)
    with caplog.at_level(logging.INFO, logger="omnigent.server.scheduled.idle_archive"):
        archived = await archive_idle_launched_sessions(
            task,
            app_state=state,
            scheduled_task_store=tasks,
            conversation_store=conversations,
            now=now,
        )
        unreadable = Mock(wraps=conversations)
        unreadable.get_session_families.side_effect = RuntimeError("database unavailable")
        assert (
            await archive_idle_launched_sessions(
                task,
                app_state=state,
                scheduled_task_store=tasks,
                conversation_store=unreadable,
                now=now,
            )
            == 0
        )

    # Each archive is asked as the owner, only if still idle since the same cutoff.
    assert calls == [(_OWNER, first, _IDLE_BEFORE), (_OWNER, second, _IDLE_BEFORE)]
    assert archived == 1
    assert "runner is on another replica" in caplog.text
    assert "could not find idle sessions" in caplog.text
