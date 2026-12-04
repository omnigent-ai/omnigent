"""A finished scheduled run's session gives its runner back once it settles."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import Any

import pytest

from omnigent.entities import Conversation
from omnigent.server.scheduled import run_release
from omnigent.server.scheduled.run_release import RunnerRelease
from omnigent.stores.conversation_store import SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY
from tests._helpers.polling import poll_until_async


def _session(session_id: str = "conv_run", **changes: Any) -> Conversation:
    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        host_id="host_1",
        runner_id="runner_1",
        labels={SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "run_1"},
        runner_last_seen=int(time.time()),
    )
    return replace(conv, **changes)


class _Conversations:
    def __init__(self, *sessions: Conversation) -> None:
        self.rows = {conv.id: conv for conv in sessions}

    def get_conversation(self, session_id: str) -> Conversation | None:
        return self.rows.get(session_id)

    def list_runner_session_statuses(
        self, runner_id: str, *, after: str | None = None, limit: int = 200
    ) -> list[tuple[str, str | None]]:
        bound = sorted(
            (conv.id, conv.live_status)
            for conv in self.rows.values()
            if conv.runner_id == runner_id
        )
        return [row for row in bound if after is None or row[0] > after][:limit]


class _Runs:
    def __init__(self) -> None:
        self.running: set[str] = set()
        self.starting: set[str] = set()

    def get_running_run_by_conversation(self, conversation_id: str) -> object | None:
        return object() if conversation_id in self.running else None

    def has_starting_run_for_conversation(self, conversation_id: str) -> bool:
        return conversation_id in self.starting


class _Harness:
    """A releaser whose settle answers come from a script, recording each stop."""

    def __init__(self, *sessions: Conversation, settled: list[bool] | None = None) -> None:
        self.conversations = _Conversations(*sessions)
        self.runs = _Runs()
        self.settled_answers = list(settled or [])
        self.stopped: list[str] = []
        self.release = RunnerRelease(
            self.conversations,  # type: ignore[arg-type]
            self.runs,  # type: ignore[arg-type]
            settled=self._settled,
            owns_runner=self._owns_runner,
            stop=self._stop,
            poll_seconds=0,
        )

    async def _settled(self, conv: Conversation) -> bool:
        return self.settled_answers.pop(0) if self.settled_answers else True

    async def _owns_runner(self, conv: Conversation) -> bool:
        return conv.parent_conversation_id is None

    async def _stop(self, conv: Conversation) -> bool:
        self.stopped.append(conv.id)
        return True


@pytest.mark.asyncio
async def test_a_finished_runs_runner_stops_once_it_stays_settled() -> None:
    """A run still finishing its turn is waited for; then two settled checks in a row stop it."""
    harness = _Harness(_session(), settled=[False, False, True, True])

    assert await harness.release.release_when_settled("conv_run", delay=0)
    assert harness.stopped == ["conv_run"]
    assert harness.settled_answers == []


@pytest.mark.asyncio
async def test_a_session_someone_uses_after_the_run_keeps_its_runner() -> None:
    """Busy again once the run settled means a person or agent is working in it."""
    harness = _Harness(_session(), settled=[True, False, True, True])

    assert not await harness.release.release_when_settled("conv_run", delay=0)
    assert harness.stopped == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"labels": {}}, id="a-session-a-person-picked"),
        pytest.param({"archived": True}, id="archived"),
        pytest.param({"runner_last_seen": None}, id="runner-already-gone"),
        pytest.param({"pending_elicitation_count": 1}, id="waiting-on-a-person"),
        pytest.param({"parent_conversation_id": "conv_parent"}, id="rides-a-parents-runner"),
    ],
)
async def test_only_a_live_scheduler_session_that_owns_its_runner_is_released(
    changes: dict[str, Any],
) -> None:
    harness = _Harness(_session(**changes))

    assert not await harness.release.release_when_settled("conv_run", delay=0)
    assert harness.stopped == []


@pytest.mark.asyncio
async def test_a_runner_shared_with_another_session_is_left_up() -> None:
    """A role chat on the same runner would go down with it; the run's own sub-agents wouldn't."""
    child = _session("conv_child", labels={}, parent_conversation_id="conv_run")
    harness = _Harness(_session(), child)
    assert await harness.release.release_when_settled("conv_run", delay=0)

    other = _session("conv_role", labels={})
    harness = _Harness(_session(), other)
    assert not await harness.release.release_when_settled("conv_run", delay=0)
    assert harness.stopped == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["running", "starting"])
async def test_a_new_run_on_the_session_holds_the_release(state: str) -> None:
    harness = _Harness(_session())
    getattr(harness.runs, state).add("conv_run")
    task = asyncio.create_task(harness.release.release_when_settled("conv_run", delay=0))
    await asyncio.sleep(0.01)  # custom-lint: disable=sleep-then-assert -- proves it still waits
    assert not task.done() and harness.stopped == []

    getattr(harness.runs, state).discard("conv_run")
    assert await asyncio.wait_for(task, timeout=1)
    assert harness.stopped == ["conv_run"]


@pytest.mark.asyncio
async def test_schedule_keeps_one_release_per_session_and_can_be_turned_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(_session())
    run_release.configure(harness.release)
    try:
        monkeypatch.setenv(run_release.RELEASE_SECONDS_ENV, "0")
        run_release.schedule("conv_run", delay=0)
        assert not run_release.pending("conv_run")

        monkeypatch.setenv(run_release.RELEASE_SECONDS_ENV, "30")
        run_release.schedule("conv_run")
        run_release.schedule("conv_run", delay=0)
        assert run_release.pending("conv_run")
        await asyncio.sleep(0.01)
        # The first request's 30 s wait still holds; the repeat did not start another.
        assert harness.stopped == []
    finally:
        run_release.configure(None)


@pytest.mark.asyncio
async def test_a_worker_thread_can_schedule_a_release(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run-completion hook runs off the event loop, so it hands the release over."""
    harness = _Harness(_session())
    monkeypatch.setenv(run_release.RELEASE_SECONDS_ENV, "30")
    run_release.configure(harness.release)
    try:
        await asyncio.to_thread(run_release.schedule_from_thread, "conv_run")
        await poll_until_async(lambda: run_release.pending("conv_run"), timeout_s=5)
    finally:
        run_release.configure(None)


def test_release_seconds_reads_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(run_release.RELEASE_SECONDS_ENV, raising=False)
    assert run_release.release_seconds() == run_release.DEFAULT_RELEASE_SECONDS
    monkeypatch.setenv(run_release.RELEASE_SECONDS_ENV, "45")
    assert run_release.release_seconds() == 45
    monkeypatch.setenv(run_release.RELEASE_SECONDS_ENV, "soon")
    assert run_release.release_seconds() == run_release.DEFAULT_RELEASE_SECONDS
