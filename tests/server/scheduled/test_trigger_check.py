"""Tests for the trigger check: the no-model pre-check before a trigger automation's poll."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from omnigent.server.routes import sessions
from omnigent.server.scheduled import fire as fire_mod
from omnigent.server.scheduled import trigger_check as trigger_check_module
from omnigent.server.scheduled.dispatch_scheduler import PersistentTaskScheduler
from omnigent.server.scheduled.fire import FireDeps, build_trigger_check
from omnigent.server.scheduled.trigger_check import (
    TRIGGER_CHECK_LABEL_MAX_LENGTH,
    TRIGGER_CHECK_LOOKBACK,
    TRIGGER_CHECK_MAX_SKIP_SECONDS,
    TRIGGER_CHECK_OVERLAP,
    TRIGGER_CHECK_PAGE_SIZE,
    TRIGGER_CHECK_SEEN_LABEL,
    TRIGGER_CHECK_SINCE_LABEL,
    CheckResult,
    PlannedCall,
    decide_check,
    find_tool_name,
    format_seen,
    item_key_hash,
    parse_seen,
    parse_trigger_config,
    query_since,
    register_trigger_check_adapter,
    seen_keys,
)
from omnigent.server.scheduled.trigger_check_adapters import (
    register_builtin_trigger_check_adapters,
)
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

NOW = 1_800_000_000
TRIGGER_HEADER = '<!-- omnigent-trigger v1 {"source": "fake", "event": "new"} -->\n'
TRIGGER_BODY = "This automation watches Slack and starts one Omnigent session per message."
TRIGGER_PROMPT = TRIGGER_HEADER + TRIGGER_BODY
SESSION_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "trigger-check-session").hex
TOOL = "fake_source__list_items"


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyScheduledTaskStore:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    store.configure_dispatch(True)
    return store


@pytest.fixture(autouse=True)
def no_adapters(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Each test starts with an empty registry, and registers its own fake adapter if needed."""
    adapters: dict = {}
    monkeypatch.setattr(trigger_check_module, "_ADAPTERS", adapters)
    return adapters


def _task(store: SqlAlchemyScheduledTaskStore, *, prompt=TRIGGER_PROMPT, last_run_at=NOW - 600):
    task = store.create(
        uuid.uuid5(uuid.NAMESPACE_DNS, "trigger-check").hex,
        "trigger-check",
        prompt,
        "FREQ=MINUTELY;INTERVAL=10",
        None,
        uuid.uuid4().hex,
        "UTC",
        session_mode="continue",
        session_id=SESSION_ID,
    )
    if last_run_at is not None:
        store.update(task.id, last_run_at=last_run_at)
    return store.get(task.id)


class _Response:
    def __init__(self, body: dict, status_code: int = 200) -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> dict:
        return self._body


class _Runner:
    """A runner whose ``/mcp/execute`` lists ``schemas`` and answers calls with ``reply``."""

    def __init__(self, *, schemas=None, reply=None, status=200, delay: float = 0.0) -> None:
        self.schemas = [{"name": TOOL, "parameters": {}}] if schemas is None else schemas
        self.reply = {"result": {"output": {"items": []}}} if reply is None else reply
        self.status = status
        self.delay = delay
        self.calls: list[dict] = []

    async def post(self, path: str, *, json: dict, timeout: float) -> _Response:
        assert path == f"/v1/sessions/{SESSION_ID}/mcp/execute"
        self.calls.append(json)
        if self.delay:
            await asyncio.sleep(self.delay)
        if json["method"] == "tools/list":
            return _Response({"result": {"schemas": self.schemas}}, self.status)
        return _Response(self.reply, self.status)


class _FakeAdapter:
    """Plans a call to the ``list_items`` tool and answers ``answer`` for its output."""

    def __init__(self, answer: bool | None) -> None:
        self.answer = answer
        self.since: list = []

    def plan(self, config, tools, since, now):
        self.since.append(since)
        name = find_tool_name(tools, "list_items")
        return None if name is None else PlannedCall(name, {"since": since.isoformat()})

    def items(self, output, since, page_size):
        if self.answer is None:
            return None
        return CheckResult(("item-1",) if self.answer else (), True)


class _Conversations:
    def __init__(self, labels: dict[str, str] | None = None) -> None:
        self.labels = dict(labels or {})
        self.writes: list[dict] = []

    def get_conversation(self, conversation_id: str):
        return SimpleNamespace(id=conversation_id, host_id=None)

    def get_labels(self, conversation_id: str, keys: tuple[str, ...]) -> dict[str, str]:
        return {key: value for key, value in self.labels.items() if key in keys}

    def set_labels(self, conversation_id: str, updates: dict[str, str]) -> None:
        self.writes.append(updates)
        self.labels.update(updates)


def _deps(conversations: _Conversations) -> FireDeps:
    return FireDeps(
        scheduled_task_store=Mock(),
        agent_store=Mock(),
        conversation_store=conversations,
        permission_store=None,
        host_store=None,
        host_registry=None,
    )


def _connect(monkeypatch: pytest.MonkeyPatch, runner) -> AsyncMock:
    # The check reads a live runner only; it never wakes one.
    lookup = AsyncMock(return_value=runner)
    monkeypatch.setattr(sessions, "_get_runner_client", lookup)
    return lookup


async def _check(store, conversations, task, adapter_answer=False, *, now=NOW):
    register_trigger_check_adapter("fake", _FakeAdapter(adapter_answer))
    return await build_trigger_check(_deps(conversations))(task, now)


# Pure helpers


def test_parse_trigger_config_reads_the_header_object_only() -> None:
    assert parse_trigger_config(TRIGGER_PROMPT) == {"source": "fake", "event": "new"}
    assert parse_trigger_config(TRIGGER_BODY) is None
    assert parse_trigger_config("<!-- omnigent-trigger v1 [1] -->\n" + TRIGGER_BODY) is None
    assert parse_trigger_config("<!-- omnigent-trigger v1 {not json} -->\n" + TRIGGER_BODY) is None


def test_query_since_defaults_to_the_lookback_without_a_valid_check_time() -> None:
    lookback_start = datetime.fromtimestamp(NOW, tz=UTC) - TRIGGER_CHECK_LOOKBACK
    assert query_since(None, None, None, NOW) == lookback_start
    assert query_since("not a time", None, None, NOW) == lookback_start
    assert query_since("2030-01-01T12:00:00", None, None, NOW) == lookback_start  # naive


def test_last_run_at_never_anchors_the_window() -> None:
    # A run can end long after its search, so the end stamp must not move the window.
    lookback_start = datetime.fromtimestamp(NOW, tz=UTC) - TRIGGER_CHECK_LOOKBACK
    assert query_since(None, None, NOW + 5000, NOW) == lookback_start


def test_registering_a_source_twice_is_refused_unless_replaced(no_adapters) -> None:
    first, second = _FakeAdapter(False), _FakeAdapter(True)
    register_trigger_check_adapter("fake", first)
    with pytest.raises(ValueError):
        register_trigger_check_adapter("fake", second)
    register_trigger_check_adapter("fake", second, replace=True)
    assert no_adapters["fake"] is second


def test_a_valid_seen_time_later_than_the_since_label_starts_the_window() -> None:
    since = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    seen_at = since + timedelta(minutes=30)
    seen_label = format_seen(int(seen_at.timestamp()), [ITEM_A])
    last_run_at = int(seen_at.timestamp()) + 600  # a poll was recorded after the seen check

    assert query_since(since.isoformat(), seen_label, last_run_at, NOW) == (
        seen_at - TRIGGER_CHECK_OVERLAP
    )


def test_an_invalid_seen_label_leaves_the_window_at_the_since_label() -> None:
    since = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    seen_at = since + timedelta(minutes=30)
    seen_label = format_seen(int(seen_at.timestamp()), [ITEM_A])
    last_run_at = int(seen_at.timestamp()) - 60  # the poll was deferred: not valid

    assert query_since(since.isoformat(), seen_label, last_run_at, NOW) == (
        since - TRIGGER_CHECK_OVERLAP
    )


def test_a_later_since_label_wins_over_an_older_valid_seen_time() -> None:
    seen_at = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    since = seen_at + timedelta(minutes=5)
    seen_label = format_seen(int(seen_at.timestamp()), [ITEM_A])

    assert query_since(since.isoformat(), seen_label, int(seen_at.timestamp()), NOW) == (
        since - TRIGGER_CHECK_OVERLAP
    )


# Check outcome (fire side)


async def test_nothing_new_skips_and_advances_the_cursor(store, monkeypatch) -> None:
    runner = _Runner()
    _connect(monkeypatch, runner)
    conversations = _Conversations()
    adapter = _FakeAdapter(False)
    register_trigger_check_adapter("fake", adapter)

    assert await build_trigger_check(_deps(conversations))(_task(store), NOW) is True

    stamped = datetime.fromtimestamp(NOW, tz=UTC).isoformat()
    assert conversations.writes == [{TRIGGER_CHECK_SINCE_LABEL: stamped}]
    # With no stored time, the first check looks back the same hour the prompt names.
    # With no check time stored, the window starts an hour back.
    assert adapter.since == [datetime.fromtimestamp(NOW, tz=UTC) - TRIGGER_CHECK_LOOKBACK]
    assert [call["method"] for call in runner.calls] == ["tools/list", "tools/call"]
    assert runner.calls[1]["params"] == {
        "name": TOOL,
        "arguments": {"since": adapter.since[0].isoformat()},
    }


async def test_a_stored_time_moves_the_query_start_back_by_the_overlap(store, monkeypatch) -> None:
    _connect(monkeypatch, _Runner())
    stored = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    conversations = _Conversations({TRIGGER_CHECK_SINCE_LABEL: stored.isoformat()})
    adapter = _FakeAdapter(False)
    register_trigger_check_adapter("fake", adapter)

    await build_trigger_check(_deps(conversations))(_task(store), NOW)

    assert adapter.since == [stored - TRIGGER_CHECK_OVERLAP]


async def test_the_runner_is_read_without_being_woken(store, monkeypatch) -> None:
    lookup = _connect(monkeypatch, _Runner())
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    conversations = _Conversations()

    await build_trigger_check(_deps(conversations))(_task(store), NOW)

    lookup.assert_awaited_once()
    assert lookup.await_args.kwargs["conversation"].id == SESSION_ID


async def test_new_items_send_the_poll_and_still_advance_the_cursor(store, monkeypatch) -> None:
    _connect(monkeypatch, _Runner())
    conversations = _Conversations()

    assert await _check(store, conversations, _task(store), adapter_answer=True) is False

    # A "new" answer stores no check time: the window stays where the last sent poll put it.
    assert not any(TRIGGER_CHECK_SINCE_LABEL in write for write in conversations.writes)
    # The sent poll records the keys it was sent with.
    [write] = conversations.writes
    assert set(write) == {TRIGGER_CHECK_SEEN_LABEL}


async def test_a_new_answer_is_checked_again_from_before_the_item(store, monkeypatch) -> None:
    # The poll after a "new" answer can be deferred by a busy session. Until a poll is sent
    # (which moves last_run_at), the next check must still query from before the item.
    _connect(monkeypatch, _Runner())
    conversations = _Conversations()
    adapter = _FakeAdapter(True)
    register_trigger_check_adapter("fake", adapter)
    task = _task(store)

    await build_trigger_check(_deps(conversations))(task, NOW)
    await build_trigger_check(_deps(conversations))(task, NOW + 120)

    # With no valid check time, each check looks back an hour from its own start.
    assert adapter.since == [
        datetime.fromtimestamp(NOW, tz=UTC) - TRIGGER_CHECK_LOOKBACK,
        datetime.fromtimestamp(NOW + 120, tz=UTC) - TRIGGER_CHECK_LOOKBACK,
    ]
    assert not any(TRIGGER_CHECK_SINCE_LABEL in write for write in conversations.writes)


async def test_a_first_poll_is_sent_without_touching_the_runner(store, monkeypatch) -> None:
    connect = _connect(monkeypatch, _Runner())
    conversations = _Conversations()

    task = _task(store, last_run_at=None)

    assert await _check(store, conversations, task) is False
    connect.assert_not_awaited()
    assert conversations.writes == []


async def test_the_safety_net_sends_a_poll_an_hour_after_the_last_sent_one(
    store, monkeypatch
) -> None:
    connect = _connect(monkeypatch, _Runner())
    conversations = _Conversations()
    task = _task(store, last_run_at=NOW - TRIGGER_CHECK_MAX_SKIP_SECONDS)

    assert await _check(store, conversations, task) is False
    connect.assert_not_awaited()
    assert conversations.writes == []


@pytest.mark.parametrize(
    "prompt",
    [TRIGGER_BODY, "<!-- omnigent-trigger v1 {broken} -->\n" + TRIGGER_BODY],
    ids=["no-header", "malformed-header"],
)
async def test_a_missing_or_malformed_header_sends_the_poll(store, monkeypatch, prompt) -> None:
    connect = _connect(monkeypatch, _Runner())
    conversations = _Conversations()

    assert await _check(store, conversations, _task(store, prompt=prompt)) is False
    connect.assert_not_awaited()


async def test_no_registered_adapter_sends_the_poll_without_touching_the_runner(
    store, monkeypatch
) -> None:
    connect = _connect(monkeypatch, _Runner())
    conversations = _Conversations()

    assert await build_trigger_check(_deps(conversations))(_task(store), NOW) is False
    connect.assert_not_awaited()


@pytest.mark.parametrize(
    ("runner", "adapter_answer", "reason"),
    [
        pytest.param(None, False, "runner offline", id="runner-offline"),
        pytest.param(_Runner(status=500), False, "http-error", id="http-error"),
        pytest.param(_Runner(schemas=[]), False, "tool-missing", id="tool-missing"),
        pytest.param(
            _Runner(reply={"error": {"code": -32000, "message": "boom"}}),
            False,
            "jsonrpc-error",
            id="jsonrpc-error",
        ),
        pytest.param(
            _Runner(reply={"result": {"input_required": {"inputRequests": []}}}),
            False,
            "input-required",
            id="input-required",
        ),
        pytest.param(_Runner(), None, "cannot-tell", id="cannot-tell"),
    ],
)
async def test_an_unusable_answer_sends_the_poll_and_keeps_the_cursor(
    store, monkeypatch, runner, adapter_answer, reason
) -> None:
    _connect(monkeypatch, runner)
    conversations = _Conversations()

    assert await _check(store, conversations, _task(store), adapter_answer) is False, reason
    assert conversations.writes == []


async def test_a_slow_check_times_out_and_sends_the_poll(store, monkeypatch) -> None:
    _connect(monkeypatch, _Runner(delay=5))
    monkeypatch.setattr(fire_mod, "TRIGGER_CHECK_TIMEOUT_SECONDS", 0.01)
    conversations = _Conversations()

    assert await _check(store, conversations, _task(store)) is False
    assert conversations.writes == []


async def test_an_adapter_error_sends_the_poll(store, monkeypatch) -> None:
    _connect(monkeypatch, _Runner())
    conversations = _Conversations()

    class _Broken(_FakeAdapter):
        def plan(self, config, tools, since, now):
            raise RuntimeError("adapter bug")

    register_trigger_check_adapter("fake", _Broken(False))

    assert await build_trigger_check(_deps(conversations))(_task(store), NOW) is False
    assert conversations.writes == []


# Scheduler side


def _scheduler(store, *, trigger_check, enabled=True, busy_until=None):
    clock = {"now": 0}
    scheduler = PersistentTaskScheduler(
        store,
        AsyncMock(),
        AsyncMock(return_value=None),
        now=lambda: clock["now"],
        busy_until=busy_until if busy_until is not None else AsyncMock(return_value=None),
        trigger_check=trigger_check,
        trigger_check_enabled=lambda: enabled,
    )
    return scheduler, clock


async def _drain(scheduler) -> None:
    await asyncio.gather(*list(scheduler._startups.values()))


async def _settle_checks(scheduler) -> None:
    await asyncio.gather(
        *[run.check for run in scheduler._trigger_checks.values()], return_exceptions=True
    )


def _trigger_task(store, last_run_at=NOW - 600):
    return _task(store, last_run_at=last_run_at)


async def test_flag_off_polls_without_asking_the_check(store) -> None:
    task = _trigger_task(store)
    check = AsyncMock(return_value=True)
    scheduler, clock = _scheduler(store, trigger_check=check, enabled=False)
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)

    check.assert_not_awaited()
    fire.assert_awaited_once()


async def test_an_unchanged_source_skips_the_poll_after_its_check(store) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    task = _trigger_task(store)
    check = AsyncMock(return_value=True)
    scheduler, clock = _scheduler(store, trigger_check=check)
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    # The first due poll starts the check and defers the poll.
    await scheduler.poll_once()
    await _drain(scheduler)
    await _settle_checks(scheduler)
    fire.assert_not_awaited()
    assert store.list_runs(task.id)[0] == []
    check.assert_awaited_once_with(task, task.next_run_at)

    # The next due poll reads the answer and skips without a run row.
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_not_awaited()
    assert store.list_runs(task.id)[0] == []
    assert store.get(task.id).next_run_at == task.next_run_at + 120


async def test_new_items_send_the_poll(store) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    task = _trigger_task(store)
    scheduler, clock = _scheduler(store, trigger_check=AsyncMock(return_value=False))
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)
    await _settle_checks(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)

    fire.assert_awaited_once()


async def test_a_failed_check_sends_the_poll(store) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    task = _trigger_task(store)
    scheduler, clock = _scheduler(
        store, trigger_check=AsyncMock(side_effect=RuntimeError("check bug"))
    )
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)
    await _settle_checks(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)

    fire.assert_awaited_once()


async def test_no_registered_source_polls_at_once_without_a_check(store) -> None:
    task = _trigger_task(store)
    check = AsyncMock(return_value=True)
    scheduler, clock = _scheduler(store, trigger_check=check)
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)

    check.assert_not_awaited()
    fire.assert_awaited_once()


async def test_a_busy_session_wins_over_the_check(store) -> None:
    task = _trigger_task(store)
    check = AsyncMock(return_value=True)
    busy = AsyncMock(return_value=task.next_run_at + 90)
    scheduler, clock = _scheduler(store, trigger_check=check, busy_until=busy)
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)

    busy.assert_awaited_once()
    check.assert_not_awaited()
    fire.assert_not_awaited()


async def test_an_empty_github_search_skips_the_poll_with_the_builtin_adapter(
    store, monkeypatch
) -> None:
    from omnigent.server.scheduled.trigger_check_adapters import (
        register_builtin_trigger_check_adapters,
    )

    register_builtin_trigger_check_adapters()
    config = '{"source": "github", "event": "issue", "scope": "owner/repo"}'
    github_header = f"<!-- omnigent-trigger v1 {config} -->\n"
    task = _task(store, prompt=github_header + TRIGGER_BODY)
    runner = _Runner(
        schemas=[
            {
                "name": "github__search_issues",
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}, "perPage": {"type": "number"}},
                    "required": ["query"],
                },
            }
        ],
        reply={"result": {"output": '{"total_count": 0, "items": []}'}},
    )
    _connect(monkeypatch, runner)
    conversations = _Conversations()
    scheduler, clock = _scheduler(store, trigger_check=build_trigger_check(_deps(conversations)))
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)
    await _settle_checks(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)

    fire.assert_not_awaited()
    assert store.list_runs(task.id)[0] == []
    assert store.get(task.id).next_run_at == task.next_run_at + 120
    query = runner.calls[1]["params"]["arguments"]["query"]
    assert query.startswith("repo:owner/repo is:issue created:>=")
    assert conversations.writes and TRIGGER_CHECK_SINCE_LABEL in conversations.writes[0]


# Reported keys: the sequence across sent polls, with the real GitHub adapter.

ITEM_A = "https://example.test/owner/repo/issues/1"
ITEM_B = "https://example.test/owner/repo/issues/2"


def _search(*urls: str) -> str:
    return json.dumps({"total_count": len(urls), "items": [{"html_url": url} for url in urls]})


def _github_task(store, last_run_at: int | None = NOW - 600):
    config = '{"source": "github", "event": "issue", "scope": "owner/repo"}'
    prompt = f"<!-- omnigent-trigger v1 {config} -->\n" + TRIGGER_BODY
    return _task(store, prompt=prompt, last_run_at=last_run_at)


def _github_runner(output: str) -> _Runner:
    return _Runner(
        schemas=[
            {
                "name": "github__search_issues",
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}, "perPage": {"type": "number"}},
                    "required": ["query"],
                },
            }
        ],
        reply={"result": {"output": output}},
    )


async def _check_stored(store, conversations, task_id: str, at: int) -> bool:
    return await build_trigger_check(_deps(conversations))(store.get(task_id), at)


@pytest.fixture
def github_builtin(no_adapters) -> None:
    register_builtin_trigger_check_adapters()


async def test_reported_items_are_not_reported_again_after_their_poll(
    store, monkeypatch, github_builtin
) -> None:
    runner = _github_runner(_search(ITEM_A))
    _connect(monkeypatch, runner)
    task_id = _github_task(store).id
    conversations = _Conversations()

    # A is new: the poll is sent, and the seen label records A with this check's time.
    assert await _check_stored(store, conversations, task_id, NOW) is False
    assert parse_seen(conversations.labels[TRIGGER_CHECK_SEEN_LABEL]) == (
        datetime.fromtimestamp(NOW, tz=UTC),
        frozenset({item_key_hash(ITEM_A)}),
    )

    # The poll went out after that check, so A counts as reported: nothing new.
    store.update(task_id, last_run_at=NOW + 60)
    assert await _check_stored(store, conversations, task_id, NOW + 120) is True

    # B appears beside A: the poll is sent, and the seen label now holds A and B.
    runner.reply = {"result": {"output": _search(ITEM_A, ITEM_B)}}
    store.update(task_id, last_run_at=NOW + 180)
    assert await _check_stored(store, conversations, task_id, NOW + 240) is False
    assert parse_seen(conversations.labels[TRIGGER_CHECK_SEEN_LABEL]) == (
        datetime.fromtimestamp(NOW + 240, tz=UTC),
        frozenset({item_key_hash(ITEM_A), item_key_hash(ITEM_B)}),
    )

    # Both were reported by a poll sent after their check: skipped.
    store.update(task_id, last_run_at=NOW + 300)
    assert await _check_stored(store, conversations, task_id, NOW + 360) is True


async def test_a_busy_session_keeps_the_item_new_until_a_poll_goes_out(
    store, monkeypatch, github_builtin
) -> None:
    _connect(monkeypatch, _github_runner(_search(ITEM_A)))
    task_id = _github_task(store).id
    conversations = _Conversations()

    assert await _check_stored(store, conversations, task_id, NOW) is False
    # The poll was deferred by a busy session, so last_run_at is still older than the check.
    assert await _check_stored(store, conversations, task_id, NOW + 120) is False


async def test_an_incomplete_result_is_sent_even_when_every_key_was_reported(
    store, monkeypatch, github_builtin
) -> None:
    runner = _github_runner(_search(ITEM_A))
    _connect(monkeypatch, runner)
    task_id = _github_task(store).id
    conversations = _Conversations()
    assert await _check_stored(store, conversations, task_id, NOW) is False
    store.update(task_id, last_run_at=NOW + 60)

    # A's count says more matches exist than were returned, so A alone cannot prove nothing new.
    runner.reply = {
        "result": {"output": json.dumps({"total_count": 5, "items": [{"html_url": ITEM_A}]})}
    }
    assert await _check_stored(store, conversations, task_id, NOW + 120) is False


async def test_a_full_page_without_a_count_is_sent_even_when_every_key_was_reported(
    store, monkeypatch, github_builtin
) -> None:
    urls = [f"https://example.test/owner/repo/issues/{n}" for n in range(TRIGGER_CHECK_PAGE_SIZE)]
    runner = _github_runner(json.dumps({"items": [{"html_url": url} for url in urls]}))
    _connect(monkeypatch, runner)
    task_id = _github_task(store).id
    conversations = _Conversations()
    assert await _check_stored(store, conversations, task_id, NOW) is False
    store.update(task_id, last_run_at=NOW + 60)

    assert await _check_stored(store, conversations, task_id, NOW + 120) is False


async def test_an_item_without_a_key_cannot_be_told_apart_and_writes_nothing(
    store, monkeypatch, github_builtin
) -> None:
    _connect(
        monkeypatch, _github_runner(json.dumps({"total_count": 1, "items": [{"title": "x"}]}))
    )
    task_id = _github_task(store).id
    conversations = _Conversations()

    assert await _check_stored(store, conversations, task_id, NOW) is False
    assert conversations.writes == []


def test_a_malformed_seen_label_counts_as_empty() -> None:
    for value in [
        "",
        "not a time",
        "2030-01-01T12:00:00+00:00 nothex",
        "2030-01-01T12:00:00+00:00  ab",
    ]:
        assert seen_keys(value, NOW) == frozenset(), value
    assert seen_keys("2030-01-01T12:00:00", NOW) == frozenset()  # naive time is malformed


def test_seen_keys_count_only_after_the_check_that_stored_them() -> None:
    stored = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    label = format_seen(int(stored.timestamp()), [ITEM_A])

    assert seen_keys(label, int(stored.timestamp()) - 1) == frozenset()
    assert seen_keys(label, int(stored.timestamp())) == frozenset({item_key_hash(ITEM_A)})
    assert seen_keys(label, None) == frozenset()


def test_the_seen_label_stays_within_its_cap_and_keeps_the_first_keys() -> None:
    stored = int(datetime(2030, 1, 1, 12, 0, tzinfo=UTC).timestamp())
    keys = [f"https://example.test/items/{n}" for n in range(100)]

    label = format_seen(stored, keys)

    assert len(label) <= TRIGGER_CHECK_LABEL_MAX_LENGTH
    hashes = label.split(" ")[1:]
    assert hashes == [item_key_hash(key) for key in keys[: len(hashes)]]
    assert len(hashes) == 20


def test_item_key_hashes_are_stable_and_short() -> None:
    assert item_key_hash(ITEM_A) == item_key_hash(ITEM_A)
    assert item_key_hash(ITEM_A) != item_key_hash(ITEM_B)
    assert len(item_key_hash(ITEM_A)) == 10


def test_decide_check_separates_nothing_new_new_and_unknown() -> None:
    handled = frozenset({item_key_hash(ITEM_A)})
    complete_a = CheckResult((ITEM_A,), True)

    assert decide_check(None, handled) == "unknown"
    assert decide_check(CheckResult((), True), handled) == "nothing_new"
    assert decide_check(complete_a, handled) == "nothing_new"
    assert decide_check(CheckResult((ITEM_A,), False), handled) == "new"
    assert decide_check(CheckResult((ITEM_A, ITEM_B), True), handled) == "new"


async def test_an_item_created_during_a_long_run_is_reported_by_the_next_check(
    store, monkeypatch, github_builtin
) -> None:
    runner = _github_runner(_search(ITEM_A))
    _connect(monkeypatch, runner)
    task_id = _github_task(store).id
    conversations = _Conversations()

    # The check at T finds A and sends. B is created at T+300, while the run is still going.
    assert await _check_stored(store, conversations, task_id, NOW) is False
    # The run ends at T+600, and that end time is stamped as last_run_at.
    store.update(task_id, last_run_at=NOW + 600)
    runner.reply = {"result": {"output": _search(ITEM_A, ITEM_B)}}

    # The window starts at the check time T less the overlap, so B is in it and unseen.
    assert await _check_stored(store, conversations, task_id, NOW + 700) is False
    query = runner.calls[-1]["params"]["arguments"]["query"]
    window_start = datetime.fromtimestamp(NOW - 120, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert query.endswith(f"created:>={window_start}")
