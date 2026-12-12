"""Tests for the trigger check: the no-model pre-check before a trigger automation's poll."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from omnigent.db.account_authority import current_account_user
from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.managed_hosts import MANAGED_REPO_LABEL_KEY
from omnigent.server.routes import sessions
from omnigent.server.routes._host_worktree import (
    WORKTREE_ROOT_LABEL_KEY,
    worktree_root_fingerprint,
)
from omnigent.server.routes._sessions.common import (
    _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
    _LAST_TASK_ERROR_CODE_LABEL_KEY,
    _LAST_TASK_ERROR_MESSAGE_LABEL_KEY,
)
from omnigent.server.scheduled import fire as fire_mod
from omnigent.server.scheduled import trigger_check as trigger_check_module
from omnigent.server.scheduled.dispatch_scheduler import (
    FireIdentityRevoked,
    PersistentTaskScheduler,
)
from omnigent.server.scheduled.fire import (
    CONTINUED_SESSION_LABEL_KEYS,
    CONTINUED_SESSION_MAX_REPOSITORIES,
    FireDeps,
    build_trigger_check,
    continued_session_problem,
)
from omnigent.server.scheduled.schedule import continued_task_sandbox_host_id
from omnigent.server.scheduled.trigger_check import (
    TRIGGER_CHECK_BACKSTOP_MARGIN_SECONDS,
    TRIGGER_CHECK_LABEL_MAX_LENGTH,
    TRIGGER_CHECK_LOOKBACK,
    TRIGGER_CHECK_MAX_CALLS,
    TRIGGER_CHECK_MAX_HANDLED_PER_POLL,
    TRIGGER_CHECK_MAX_IN_FLIGHT,
    TRIGGER_CHECK_MAX_RECORDED_KEYS,
    TRIGGER_CHECK_MAX_SKIP_SECONDS,
    TRIGGER_CHECK_OVERLAP,
    TRIGGER_CHECK_TIMEOUT_SECONDS,
    TRIGGER_POLL_DEFAULT_SECONDS,
    CheckResult,
    PlannedCall,
    ResolvedTriggerPoll,
    TriggerPollResolver,
    TriggerPollSettings,
    combine_results,
    decide_check,
    find_tool_name,
    format_check_time,
    format_seen,
    format_since,
    item_key_hash,
    parse_seen,
    parse_trigger_config,
    plan_calls,
    query_since,
    register_trigger_check_adapter,
    seen_keys,
    trigger_check_label_keys,
    trigger_config_fingerprint,
)
from omnigent.server.scheduled.trigger_check_adapters import (
    register_builtin_trigger_check_adapters,
)
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY,
)
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements

NOW = 1_800_000_000
FAKE_CONFIG = {"source": "fake", "event": "new"}
FAKE_FP = trigger_config_fingerprint(FAKE_CONFIG)
TRIGGER_HEADER = f"<!-- omnigent-trigger v1 {json.dumps(FAKE_CONFIG)} -->\n"
TRIGGER_BODY = "This automation watches Slack and starts one Omnigent session per message."
TRIGGER_PROMPT = TRIGGER_HEADER + TRIGGER_BODY
SESSION_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "trigger-check-session").hex
AGENT_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "trigger-check-agent").hex
TOOL = "fake_source__list_items"
GITHUB_CONFIG = {"source": "github", "event": "issue", "scope": "owner/repo"}
GITHUB_FP = trigger_config_fingerprint(GITHUB_CONFIG)
GITHUB_PROMPT = f"<!-- omnigent-trigger v1 {json.dumps(GITHUB_CONFIG)} -->\n" + TRIGGER_BODY
ITEM_A = "https://example.test/owner/repo/issues/1"
ITEM_B = "https://example.test/owner/repo/issues/2"


@pytest.fixture(autouse=True)
def frozen_store_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Task creation takes its time from the test clock, so scenarios ignore the date."""
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: NOW)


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


@pytest.fixture
def github_builtin(no_adapters) -> None:
    register_builtin_trigger_check_adapters()


# The check state of the default trigger task that ``_task`` creates.
DEFAULT_TASK_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "trigger-check").hex
SINCE_LABEL, SEEN_LABEL = trigger_check_label_keys(DEFAULT_TASK_ID)


def _task(
    store: SqlAlchemyScheduledTaskStore,
    *,
    prompt: str = TRIGGER_PROMPT,
    last_run_at: int | None = NOW - 600,
    seed: str = "trigger-check",
    session_id: str = SESSION_ID,
    user_id: str | None = None,
):
    task = store.create(
        uuid.uuid5(uuid.NAMESPACE_DNS, seed).hex,
        seed,
        prompt,
        "FREQ=MINUTELY;INTERVAL=10",
        user_id,
        AGENT_ID,
        "UTC",
        session_mode="continue",
        session_id=session_id,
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
    """A runner whose ``/mcp/execute`` lists ``schemas`` and answers calls with ``reply``.

    A listing that carries ``harness_tools`` is answered from ``harness_schemas`` when set,
    from ``harness_reply`` when set, and otherwise with the session's own listing, as a
    runner without the harness bridge does.
    """

    def __init__(
        self,
        *,
        schemas=None,
        reply=None,
        status=200,
        delay: float = 0.0,
        session_id=SESSION_ID,
        failures=None,
        harness_schemas=None,
        harness_failures=None,
        harness_status=200,
        harness_reply=None,
    ) -> None:
        self.schemas = [{"name": TOOL, "parameters": {}}] if schemas is None else schemas
        self.reply = {"result": {"output": {"items": []}}} if reply is None else reply
        self.failures = {} if failures is None else failures
        self.status = status
        self.delay = delay
        self.session_id = session_id
        self.harness_schemas = harness_schemas
        self.harness_failures = {} if harness_failures is None else harness_failures
        self.harness_status = harness_status
        self.harness_reply = harness_reply
        self.calls: list[dict] = []

    async def post(self, path: str, *, json: dict, timeout: float) -> _Response:
        assert path == f"/v1/sessions/{self.session_id}/mcp/execute"
        self.calls.append(json)
        if self.delay:
            await asyncio.sleep(self.delay)
        if json["method"] == "tools/list":
            if "harness_tools" not in json:
                listed = {"schemas": self.schemas, "tool_names": [], "failures": self.failures}
                return _Response({"result": listed}, self.status)
            if self.harness_reply is not None:
                return _Response(self.harness_reply, self.harness_status)
            if self.harness_schemas is None:
                # An older runner ignores the field and answers with its session listing.
                listed = {"schemas": self.schemas, "tool_names": [], "failures": self.failures}
                return _Response({"result": listed}, self.status)
            listed = {
                "schemas": self.harness_schemas,
                "tool_names": [],
                "failures": self.harness_failures,
            }
            return _Response({"result": listed}, self.harness_status)
        return _Response(self.reply, self.status)


class _HeldListRunner(_Runner):
    """A runner whose ``tools/list`` waits for ``gate``; ``entered`` is set once it is reached."""

    def __init__(self, gate: asyncio.Event, entered: asyncio.Event, **kwargs) -> None:
        super().__init__(**kwargs)
        self.gate = gate
        self.entered = entered

    async def post(self, path: str, *, json: dict, timeout: float) -> _Response:
        if json["method"] == "tools/list":
            self.entered.set()
            await self.gate.wait()
        return await super().post(path, json=json, timeout=timeout)


class _FakeAdapter:
    """Plans a call to the ``list_items`` tool and answers ``answer`` for its output."""

    def __init__(self, answer: bool | None) -> None:
        self.answer = answer
        self.since: list = []

    def plan(self, config, tools, since, now):
        self.since.append(since)
        name = find_tool_name(tools, "list_items")
        return None if name is None else PlannedCall(name, {"since": since.isoformat()})

    def items(self, output, since, call):
        if self.answer is None:
            return None
        return CheckResult(("item-1",) if self.answer else (), True)


class _Conversations:
    """An in-memory conversation store that honors the ``label_keys`` projection."""

    def __init__(self, labels: dict[str, str] | None = None) -> None:
        self.labels = dict(labels or {})
        self.writes: list[dict] = []
        self.workspaces: list[int] = []

    def get_conversation(self, conversation_id: str, *, label_keys=None):
        self.workspaces.append(current_workspace_id())
        projected = {
            key: value
            for key, value in self.labels.items()
            if label_keys is None or key in label_keys
        }
        # The fields the session rules read: an unarchived top-level session of the task's agent.
        return SimpleNamespace(
            id=conversation_id,
            host_id=None,
            labels=projected,
            archived=False,
            parent_conversation_id=None,
            agent_id=AGENT_ID,
            live_status=None,
        )

    def set_labels(self, conversation_id: str, updates: dict[str, str]) -> None:
        self.writes.append(updates)
        self.labels.update(updates)


def _deps(conversation_store, runner_router=None, permission_store=None) -> FireDeps:
    return FireDeps(
        scheduled_task_store=Mock(),
        agent_store=Mock(),
        conversation_store=conversation_store,
        permission_store=permission_store,
        host_store=None,
        host_registry=None,
        runner_router=runner_router,
    )


def _connect(monkeypatch: pytest.MonkeyPatch, runner) -> AsyncMock:
    # The check reads a live runner only; it never wakes one.
    lookup = AsyncMock(return_value=runner)
    monkeypatch.setattr(sessions, "_get_runner_client", lookup)
    return lookup


async def _check(store, conversations, task, adapter_answer=False, *, now=NOW):
    register_trigger_check_adapter("fake", _FakeAdapter(adapter_answer))
    return await build_trigger_check(_deps(conversations))(task, now)


def _resolver(enabled=True, hook=None, defaults=None) -> TriggerPollResolver:
    """A resolver whose feature flag is ``enabled`` (a bool, or a callable read at each use)."""
    flag = enabled if callable(enabled) else (lambda: enabled)
    return TriggerPollResolver(feature_enabled=flag, defaults=defaults, hook=hook)


async def _check_stored(store, conversations, task_id: str, at: int, enabled=None) -> bool:
    check = build_trigger_check(
        _deps(conversations), _resolver(enabled if enabled is not None else True)
    )
    return await check(store.get(task_id), at)


def _search(*urls: str) -> str:
    return json.dumps({"total_count": len(urls), "items": [{"html_url": url} for url in urls]})


def _held_check(gate: asyncio.Event):
    """A check that answers "nothing new" only once ``gate`` is set."""

    async def held(task, now):
        await gate.wait()
        return True

    return held


class _NoRunnerRouter:
    """A runner router with no runner bound to any session."""

    def client_for_session_resources(self, session_id, *, conversation=None):
        raise LookupError(f"no runner bound for session {session_id}")

    client_for_session_control = client_for_session_resources


def _github_runner(output: str, session_id: str = SESSION_ID) -> _Runner:
    return _Runner(
        session_id=session_id,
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


# Pure helpers


def test_parse_trigger_config_reads_the_header_object_only() -> None:
    assert parse_trigger_config(TRIGGER_PROMPT) == FAKE_CONFIG
    assert parse_trigger_config(TRIGGER_BODY) is None
    assert parse_trigger_config("<!-- omnigent-trigger v1 [1] -->\n" + TRIGGER_BODY) is None
    assert parse_trigger_config("<!-- omnigent-trigger v1 {not json} -->\n" + TRIGGER_BODY) is None


def test_the_fingerprint_binds_the_searched_fields_and_nothing_else() -> None:
    base = trigger_config_fingerprint({"source": "github", "event": "issue", "scope": "a/b"})
    assert len(base) == 8
    assert base == trigger_config_fingerprint(
        {"source": "github", "event": "issue", "scope": "a/b", "conditions": ["changed"]}
    )
    assert base != trigger_config_fingerprint(
        {"source": "github", "event": "issue", "scope": "a/c"}
    )
    assert base != trigger_config_fingerprint({"source": "github", "event": "pr", "scope": "a/b"})


def test_query_since_defaults_to_the_lookback_without_a_valid_check_time() -> None:
    lookback_start = datetime.fromtimestamp(NOW, tz=UTC) - TRIGGER_CHECK_LOOKBACK
    assert query_since(None, None, None, NOW, FAKE_FP) == lookback_start
    assert query_since("not a time", None, None, NOW, FAKE_FP) == lookback_start
    # A naive stored time is unusable, so it does not move the window.
    assert query_since(f"{FAKE_FP} 2030-01-01T12:00:00", None, None, NOW, FAKE_FP) == (
        lookback_start
    )


def test_last_run_at_never_anchors_the_window() -> None:
    # A run can end long after its search, so the end stamp must not move the window.
    lookback_start = datetime.fromtimestamp(NOW, tz=UTC) - TRIGGER_CHECK_LOOKBACK
    assert query_since(None, None, NOW + 5000, NOW, FAKE_FP) == lookback_start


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
    seen_label = format_seen(int(seen_at.timestamp()), [ITEM_A], FAKE_FP)
    last_run_at = int(seen_at.timestamp()) + 600  # a poll was recorded after the seen check

    assert query_since(
        format_since(int(since.timestamp()), FAKE_FP), seen_label, last_run_at, NOW, FAKE_FP
    ) == (seen_at - TRIGGER_CHECK_OVERLAP)


def test_an_invalid_seen_label_leaves_the_window_at_the_since_label() -> None:
    since = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    seen_at = since + timedelta(minutes=30)
    seen_label = format_seen(int(seen_at.timestamp()), [ITEM_A], FAKE_FP)
    last_run_at = int(seen_at.timestamp()) - 60  # the poll was deferred: not valid

    assert query_since(
        format_since(int(since.timestamp()), FAKE_FP), seen_label, last_run_at, NOW, FAKE_FP
    ) == (since - TRIGGER_CHECK_OVERLAP)


def test_a_later_since_label_wins_over_an_older_valid_seen_time() -> None:
    seen_at = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    since = seen_at + timedelta(minutes=5)
    seen_label = format_seen(int(seen_at.timestamp()), [ITEM_A], FAKE_FP)

    assert query_since(
        format_since(int(since.timestamp()), FAKE_FP),
        seen_label,
        int(seen_at.timestamp()),
        NOW,
        FAKE_FP,
    ) == (since - TRIGGER_CHECK_OVERLAP)


def test_labels_written_for_another_configuration_are_ignored() -> None:
    other = trigger_config_fingerprint({**FAKE_CONFIG, "scope": "elsewhere"})
    stored = int(datetime(2030, 1, 1, 12, 0, tzinfo=UTC).timestamp())

    assert query_since(format_since(stored, other), None, None, NOW, FAKE_FP) == (
        datetime.fromtimestamp(NOW, tz=UTC) - TRIGGER_CHECK_LOOKBACK
    )
    assert seen_keys(format_seen(stored, [ITEM_A], other), stored + 60, FAKE_FP) == frozenset()


# Check outcome (fire side)


async def test_nothing_new_skips_and_advances_the_cursor(store, monkeypatch) -> None:
    runner = _Runner()
    _connect(monkeypatch, runner)
    conversations = _Conversations()
    adapter = _FakeAdapter(False)
    register_trigger_check_adapter("fake", adapter)

    assert await build_trigger_check(_deps(conversations))(_task(store), NOW) is True

    stamped = format_since(NOW, FAKE_FP)
    assert conversations.writes == [{SINCE_LABEL: stamped}]
    # With no check time stored, the window starts an hour back.
    assert adapter.since == [datetime.fromtimestamp(NOW, tz=UTC) - TRIGGER_CHECK_LOOKBACK]
    assert [call["method"] for call in runner.calls] == ["tools/list", "tools/call"]
    assert runner.calls[1]["params"] == {
        "name": TOOL,
        "arguments": {"since": adapter.since[0].isoformat()},
    }


# The harness fallback: a check whose session tools serve nothing asks the runner for the
# MCP servers the harness itself is configured with.
HARNESS_TOOL = "harness_mcp__fake_source__list_items"


async def test_session_tools_win_without_asking_the_harness(store, monkeypatch) -> None:
    runner = _Runner(harness_schemas=[{"name": HARNESS_TOOL, "parameters": {}}])
    _connect(monkeypatch, runner)
    conversations = _Conversations()
    register_trigger_check_adapter("fake", _FakeAdapter(False))

    assert await build_trigger_check(_deps(conversations))(_task(store), NOW) is True

    assert [call["method"] for call in runner.calls] == ["tools/list", "tools/call"]
    assert all("harness_tools" not in call for call in runner.calls)


async def test_a_session_without_the_tool_falls_back_to_the_harness(store, monkeypatch) -> None:
    runner = _Runner(schemas=[], harness_schemas=[{"name": HARNESS_TOOL, "parameters": {}}])
    _connect(monkeypatch, runner)
    conversations = _Conversations()

    assert await _check(store, conversations, _task(store), adapter_answer=False) is True

    assert [call["method"] for call in runner.calls] == ["tools/list", "tools/list", "tools/call"]
    assert "harness_tools" not in runner.calls[0]
    assert runner.calls[1]["harness_tools"] == {"source": "fake"}
    assert runner.calls[2]["harness_tools"] == {"source": "fake"}
    assert runner.calls[2]["params"]["name"] == HARNESS_TOOL
    assert conversations.writes == [{SINCE_LABEL: format_since(NOW, FAKE_FP)}]


@pytest.mark.parametrize(
    "runner",
    [
        pytest.param(
            _Runner(schemas=[], harness_schemas=[], harness_failures={"fake": "unreachable"}),
            id="partial-listing",
        ),
        pytest.param(
            _Runner(schemas=[], harness_reply={"error": {"code": -32000, "message": "boom"}}),
            id="error-reply",
        ),
        pytest.param(_Runner(schemas=[], harness_schemas=[], harness_status=500), id="http-error"),
    ],
)
async def test_an_unavailable_harness_listing_sends_the_poll(
    store, monkeypatch, caplog, runner
) -> None:
    caplog.set_level(logging.INFO)
    _connect(monkeypatch, runner)
    conversations = _Conversations()

    assert await _check(store, conversations, _task(store), adapter_answer=False) is False

    assert [call["method"] for call in runner.calls] == ["tools/list", "tools/list"]
    assert conversations.writes == []
    assert _inconclusive_reasons(caplog) == ["harness_tools_unavailable"]


async def test_an_older_runner_without_the_bridge_declines_again(
    store, monkeypatch, caplog
) -> None:
    # The runner ignores the field and repeats its session listing, whose tools the
    # adapter already declined, so the check declines again and the poll is sent.
    caplog.set_level(logging.INFO)
    runner = _Runner(schemas=[])
    _connect(monkeypatch, runner)
    conversations = _Conversations()

    assert await _check(store, conversations, _task(store), adapter_answer=False) is False

    assert [call["method"] for call in runner.calls] == ["tools/list", "tools/list"]
    assert runner.calls[1]["harness_tools"] == {"source": "fake"}
    assert conversations.writes == []
    assert _inconclusive_reasons(caplog) == ["adapter_declined"]


async def test_a_check_disabled_after_its_first_listing_never_asks_the_harness(
    store, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.INFO)
    enabled = {"on": True}

    class _Disabling(_Runner):
        """A runner that turns the feature flag off once its session listing was read."""

        async def post(self, path: str, *, json: dict, timeout: float) -> _Response:
            response = await super().post(path, json=json, timeout=timeout)
            if json["method"] == "tools/list" and "harness_tools" not in json:
                enabled["on"] = False
            return response

    runner = _Disabling(schemas=[])
    _connect(monkeypatch, runner)
    conversations = _Conversations()
    register_trigger_check_adapter("fake", _FakeAdapter(False))

    check = build_trigger_check(_deps(conversations), _resolver(enabled=lambda: enabled["on"]))

    assert await check(_task(store), NOW) is False

    assert [call["method"] for call in runner.calls] == ["tools/list"]
    assert conversations.writes == []
    assert _inconclusive_reasons(caplog) == ["disabled"]


async def test_a_label_for_another_scope_does_not_move_this_window(store, monkeypatch) -> None:
    _connect(monkeypatch, _Runner())
    scoped = {**FAKE_CONFIG, "scope": "project-b"}
    prompt = f"<!-- omnigent-trigger v1 {json.dumps(scoped)} -->\n" + TRIGGER_BODY
    other_scope = trigger_config_fingerprint({**FAKE_CONFIG, "scope": "project-a"})
    stored = int(datetime(2030, 1, 1, 12, 0, tzinfo=UTC).timestamp())
    conversations = _Conversations({SINCE_LABEL: format_since(stored, other_scope)})
    adapter = _FakeAdapter(False)
    register_trigger_check_adapter("fake", adapter)

    await build_trigger_check(_deps(conversations))(_task(store, prompt=prompt), NOW)

    assert adapter.since == [datetime.fromtimestamp(NOW, tz=UTC) - TRIGGER_CHECK_LOOKBACK]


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


async def test_an_adapter_error_sends_the_poll(store, monkeypatch) -> None:
    _connect(monkeypatch, _Runner())
    conversations = _Conversations()

    class _Broken(_FakeAdapter):
        def plan(self, config, tools, since, now):
            raise RuntimeError("adapter bug")

    register_trigger_check_adapter("fake", _Broken(False))

    assert await build_trigger_check(_deps(conversations))(_task(store), NOW) is False
    assert conversations.writes == []


@pytest.mark.parametrize(
    "failures",
    [
        pytest.param({"second-server": "connection refused"}, id="dict"),
        pytest.param(["second-server"], id="list"),
    ],
)
async def test_a_partial_tool_discovery_sends_the_poll_without_a_search(
    store, monkeypatch, caplog, failures
) -> None:
    # One server's tools were not listed; the surviving match searches empty, yet the failed
    # server may hold new items, so nothing is concluded and no state moves.
    caplog.set_level(logging.INFO)
    runner = _Runner(failures=failures, reply={"result": {"output": {"items": []}}})
    connect = _connect(monkeypatch, runner)
    conversations = _Conversations()

    assert await _check(store, conversations, _task(store), adapter_answer=False) is False

    assert [call["method"] for call in runner.calls] == ["tools/list"]
    assert conversations.writes == []
    assert _inconclusive_reasons(caplog) == ["tools_unavailable"]
    connect.assert_awaited()


async def test_two_triggers_on_one_manager_keep_separate_check_state(store, monkeypatch) -> None:
    # Both triggers share the manager session and scope. A's checks must not move B's window.
    _connect(monkeypatch, _Runner())
    conversations = _Conversations()
    adapter = _FakeAdapter(False)
    register_trigger_check_adapter("fake", adapter)
    check = build_trigger_check(_deps(conversations))
    task_a = _task(store, seed="trigger-a")
    task_b = _task(store, seed="trigger-b")

    assert await check(task_a, NOW) is True
    assert await check(task_b, NOW + 60) is True

    # B has no state of its own, so its window is the lookback from its check, not A's start.
    assert adapter.since[-1] == datetime.fromtimestamp(NOW + 60, tz=UTC) - TRIGGER_CHECK_LOOKBACK
    a_since, a_seen = trigger_check_label_keys(task_a.id)
    b_since, b_seen = trigger_check_label_keys(task_b.id)
    assert a_since != b_since and a_seen != b_seen
    # Each stored value is "<fingerprint> <ISO start time>"; A keeps its own start after B's check.
    assert conversations.labels[a_since].split(" ", 1)[1] == format_check_time(NOW)
    assert conversations.labels[b_since].split(" ", 1)[1] == format_check_time(NOW + 60)


# Scheduler side


def _scheduler(store, *, trigger_check, enabled=True, busy_until=None, hook=None, defaults=None):
    clock = {"now": 0}
    scheduler = PersistentTaskScheduler(
        store,
        AsyncMock(),
        AsyncMock(return_value=None),
        now=lambda: clock["now"],
        busy_until=busy_until if busy_until is not None else AsyncMock(return_value=None),
        trigger_check=trigger_check,
        trigger_poll=_resolver(enabled, hook, defaults),
    )
    return scheduler, clock


async def _drain(scheduler) -> None:
    await asyncio.gather(*list(scheduler._startups.values()))


async def _settle_checks(scheduler) -> None:
    await asyncio.gather(
        *[run.check for run in scheduler._trigger_checks.values()], return_exceptions=True
    )


async def test_no_registered_source_polls_at_once_without_a_check(store) -> None:
    task = _task(store)
    check = AsyncMock(return_value=True)
    scheduler, clock = _scheduler(store, trigger_check=check)
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)

    check.assert_not_awaited()
    fire.assert_awaited_once()
    # The poll was claimed for its occurrence, which has a run, and the schedule moved on.
    runs, _ = store.list_runs(task.id)
    [run] = runs
    assert run.scheduled_at == task.next_run_at
    assert store.get(task.id).next_run_at > task.next_run_at


async def test_a_busy_session_wins_over_the_check(store) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    task = _task(store)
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


async def test_a_pending_check_does_not_hold_up_another_due_task(store) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    gate = asyncio.Event()
    trigger = _task(store)
    plain = _task(store, prompt="A plain automation.", last_run_at=None, seed="plain")
    scheduler, clock = _scheduler(store, trigger_check=_held_check(gate))
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = max(trigger.next_run_at, plain.next_run_at)

    await scheduler.poll_once()
    await _drain(scheduler)

    fire.assert_awaited_once()
    assert fire.await_args.args[0].id == plain.id
    await scheduler.stop()


async def test_stop_cancels_a_pending_check(store) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    gate = asyncio.Event()
    task = _task(store)
    scheduler, clock = _scheduler(store, trigger_check=_held_check(gate))
    scheduler._on_fire = AsyncMock()
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    [pending] = [run.check for run in scheduler._trigger_checks.values()]
    await scheduler.stop()

    assert pending.cancelled()
    assert not scheduler._trigger_checks


async def test_no_more_than_the_in_flight_bound_of_checks_run_at_once(store) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    gate = asyncio.Event()
    tasks = [_task(store, seed=f"trigger-{n}") for n in range(TRIGGER_CHECK_MAX_IN_FLIGHT + 1)]
    scheduler, clock = _scheduler(store, trigger_check=_held_check(gate))
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = max(task.next_run_at for task in tasks)

    await scheduler.poll_once()
    await _drain(scheduler)

    assert len(scheduler._trigger_checks) == TRIGGER_CHECK_MAX_IN_FLIGHT
    fire.assert_awaited_once()
    await scheduler.stop()


# Reported keys: the sequence across sent polls, with the real GitHub adapter.


async def test_reported_items_are_not_reported_again_after_their_poll(
    store, monkeypatch, github_builtin
) -> None:
    runner = _github_runner(_search(ITEM_A))
    _connect(monkeypatch, runner)
    task_id = _task(store, prompt=GITHUB_PROMPT).id
    conversations = _Conversations()

    # A is new: the poll is sent, and the seen label records A with this check's time. A new
    # answer never writes the since label, so the window keeps starting at the last sent poll.
    assert await _check_stored(store, conversations, task_id, NOW) is False
    assert not any(SINCE_LABEL in write for write in conversations.writes)
    assert parse_seen(conversations.labels[SEEN_LABEL], GITHUB_FP) == (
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
    assert parse_seen(conversations.labels[SEEN_LABEL], GITHUB_FP) == (
        datetime.fromtimestamp(NOW + 240, tz=UTC),
        frozenset({item_key_hash(ITEM_A), item_key_hash(ITEM_B)}),
    )

    # Both were reported by a poll sent after their check: skipped.
    store.update(task_id, last_run_at=NOW + 300)
    assert await _check_stored(store, conversations, task_id, NOW + 360) is True


async def test_an_item_without_a_key_cannot_be_told_apart_and_writes_nothing(
    store, monkeypatch, github_builtin
) -> None:
    _connect(
        monkeypatch, _github_runner(json.dumps({"total_count": 1, "items": [{"title": "x"}]}))
    )
    task_id = _task(store, prompt=GITHUB_PROMPT).id
    conversations = _Conversations()

    assert await _check_stored(store, conversations, task_id, NOW) is False
    assert conversations.writes == []


def test_a_malformed_seen_label_counts_as_empty() -> None:
    for value in [
        "",
        "not a time",
        f"{GITHUB_FP} 2030-01-01T12:00:00+00:00 nothex",
        f"{GITHUB_FP} 2030-01-01T12:00:00+00:00  ab",
        GITHUB_FP,
        "2030-01-01T12:00:00+00:00",  # an older label without a fingerprint
    ]:
        assert seen_keys(value, NOW, GITHUB_FP) == frozenset(), value
    naive = f"{GITHUB_FP} 2030-01-01T12:00:00"
    assert seen_keys(naive, NOW, GITHUB_FP) == frozenset()  # naive time is malformed


def test_seen_keys_count_only_after_the_check_that_stored_them() -> None:
    stored = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    label = format_seen(int(stored.timestamp()), [ITEM_A], GITHUB_FP)

    assert seen_keys(label, int(stored.timestamp()) - 1, GITHUB_FP) == frozenset()
    assert seen_keys(label, int(stored.timestamp()), GITHUB_FP) == frozenset(
        {item_key_hash(ITEM_A)}
    )
    assert seen_keys(label, None, GITHUB_FP) == frozenset()
    assert seen_keys(label, int(stored.timestamp()), "00000000") == frozenset()


def test_the_seen_label_stays_within_its_cap_and_keeps_the_first_keys() -> None:
    stored = int(datetime(2030, 1, 1, 12, 0, tzinfo=UTC).timestamp())
    keys = [f"https://example.test/items/{n}" for n in range(100)]

    label = format_seen(stored, keys, GITHUB_FP)

    assert len(label) <= TRIGGER_CHECK_LABEL_MAX_LENGTH
    hashes = label.split(" ")[2:]
    assert hashes == [item_key_hash(key) for key in keys[: len(hashes)]]
    assert len(hashes) == 20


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
    task_id = _task(store, prompt=GITHUB_PROMPT).id
    conversations = _Conversations()

    # The check at T finds A and sends. B is created at T+300, while the run is still going.
    assert await _check_stored(store, conversations, task_id, NOW) is False
    # The run ends at T+600, and that end time is stamped as last_run_at.
    store.update(task_id, last_run_at=NOW + 600)
    runner.reply = {"result": {"output": _search(ITEM_A, ITEM_B)}}

    # The window starts at the check time T less the overlap, so B is in it and unseen.
    assert await _check_stored(store, conversations, task_id, NOW + 700) is False
    query = runner.calls[-1]["params"]["arguments"]["query"]
    window_start = datetime.fromtimestamp(
        NOW - int(TRIGGER_CHECK_OVERLAP.total_seconds()), tz=UTC
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert query.endswith(f"created:>={window_start}")


@pytest.mark.parametrize("workspace", [0, 7], ids=["default-workspace", "other-workspace"])
async def test_the_label_read_and_write_round_trip_through_the_real_conversation_store(
    store, monkeypatch, github_builtin, db_uri: str, workspace: int
) -> None:
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    conversation_store = SqlAlchemyConversationStore(db_uri)
    unrelated = "omnigent.unrelated.large"
    with workspace_scope(workspace):
        conversation = conversation_store.create_conversation(agent_id=AGENT_ID)
        conversation_store.set_labels(conversation.id, {unrelated: "x" * 200})
        task = _task(store, prompt=GITHUB_PROMPT, session_id=conversation.id)
    _connect(monkeypatch, _github_runner('{"total_count": 0, "items": []}', conversation.id))

    # Record what each read loads: only the projected keys, never the unrelated large label.
    reads: list[tuple[tuple[str, ...] | None, set[str], int]] = []
    real_get = conversation_store.get_conversation

    def recording_get(conversation_id, *, label_keys=None):
        found = real_get(conversation_id, label_keys=label_keys)
        reads.append((label_keys, set(found.labels), current_workspace_id()))
        return found

    monkeypatch.setattr(conversation_store, "get_conversation", recording_get)

    # The check runs from the default context, and binds the task's own workspace itself.
    assert await build_trigger_check(_deps(conversation_store))(task, NOW) is True

    [(keys, loaded, read_workspace)] = reads
    assert keys is not None and {SINCE_LABEL, SEEN_LABEL} <= set(keys)
    assert unrelated not in loaded
    assert read_workspace == workspace
    with workspace_scope(workspace):
        saved = conversation_store.get_conversation(conversation.id, label_keys=(SINCE_LABEL,))
    assert saved.labels == {SINCE_LABEL: format_since(NOW, GITHUB_FP)}


def _review_runner(*items: dict) -> _Runner:
    return _github_runner(json.dumps({"total_count": len(items), "items": list(items)}))


async def test_a_review_request_is_new_again_after_its_update_time_changes(
    store, monkeypatch, github_builtin
) -> None:
    review_config = {"source": "github", "event": "review", "scope": "owner/repo"}
    prompt = f"<!-- omnigent-trigger v1 {json.dumps(review_config)} -->\n" + TRIGGER_BODY
    task_id = _task(store, prompt=prompt).id
    conversations = _Conversations()
    first = {"html_url": ITEM_A, "updated_at": "2030-01-01T12:00:00Z"}
    runner = _review_runner(first)
    _connect(monkeypatch, runner)

    # The request is new: the poll is sent and records the item's update time.
    assert await _check_stored(store, conversations, task_id, NOW) is False
    store.update(task_id, last_run_at=NOW + 60)

    # The same request, unchanged since its poll: nothing new.
    assert await _check_stored(store, conversations, task_id, NOW + 120) is True

    # The same pull request, re-requested later: its update time is new, so it is sent.
    runner.reply = {
        "result": {
            "output": json.dumps(
                {
                    "total_count": 1,
                    "items": [{"html_url": ITEM_A, "updated_at": "2030-01-01T13:00:00Z"}],
                }
            )
        }
    }
    store.update(task_id, last_run_at=NOW + 180)
    assert await _check_stored(store, conversations, task_id, NOW + 240) is False


async def test_a_review_result_without_update_times_writes_nothing(
    store, monkeypatch, github_builtin
) -> None:
    review_config = {"source": "github", "event": "review", "scope": "owner/repo"}
    prompt = f"<!-- omnigent-trigger v1 {json.dumps(review_config)} -->\n" + TRIGGER_BODY
    task_id = _task(store, prompt=prompt).id
    conversations = _Conversations()
    _connect(monkeypatch, _review_runner({"html_url": ITEM_A}))

    assert await _check_stored(store, conversations, task_id, NOW) is False
    assert conversations.writes == []


async def test_an_inconclusive_check_logs_one_reason_and_sends(
    store, monkeypatch, caplog, github_builtin
) -> None:
    caplog.set_level(logging.INFO)
    _connect(monkeypatch, None)
    task_id = _task(store, prompt=GITHUB_PROMPT).id

    assert await _check_stored(store, _Conversations(), task_id, NOW) is False

    reasons = [
        getattr(record, "attributes", {}).get("reason")
        for record in caplog.records
        if getattr(record, "attributes", {}).get("reason") is not None
    ]
    assert reasons == ["no_runner"]


async def test_the_runner_is_read_without_being_woken(store, monkeypatch) -> None:
    def no_wake(**_kwargs):
        raise AssertionError("the check must not wake a runner")

    monkeypatch.setattr(sessions, "ensure_runner_connected", no_wake)
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    conversations = _Conversations()
    deps = _deps(conversations, runner_router=_NoRunnerRouter())

    assert await build_trigger_check(deps)(_task(store), NOW) is False
    assert conversations.writes == []


@pytest.mark.parametrize(
    "check",
    [
        pytest.param(AsyncMock(return_value=False), id="new-items"),
        pytest.param(AsyncMock(side_effect=RuntimeError("check bug")), id="failed-check"),
        pytest.param(AsyncMock(side_effect=asyncio.CancelledError()), id="cancelled-check"),
    ],
)
async def test_a_poll_is_sent_when_its_check_does_not_say_nothing_new(store, check) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    task = _task(store)
    scheduler, clock = _scheduler(store, trigger_check=check)
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)
    await _settle_checks(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)

    fire.assert_awaited_once()

    # The poll was claimed for its occurrence, which has a run, and the schedule moved on.
    runs, _ = store.list_runs(task.id)
    [run] = runs
    assert run.scheduled_at == task.next_run_at
    assert store.get(task.id).next_run_at > task.next_run_at


async def test_cancelling_the_caller_of_a_check_cancels_the_check(
    store, monkeypatch, github_builtin
) -> None:
    # The check answers, then its identity exit ignores cancellation, so the lifecycle child is
    # still running when the caller is cancelled. The child is then tracked, and it finishes
    # once the exit is released.
    identity = _HeldIdentity("identity-exit")
    _connect(monkeypatch, _Runner())
    check = build_trigger_check(_deps(_Conversations()), _resolver(True), identity)
    caller = asyncio.create_task(check(_task(store, prompt=GITHUB_PROMPT), NOW))
    await asyncio.sleep(0.05)

    caller.cancel()

    with pytest.raises(asyncio.CancelledError):
        await caller
    [child] = check._abandoned
    assert not child.done()

    identity.release.set()
    await poll_until_async(lambda: child.done() and not check._abandoned, timeout_s=5)

    assert child.done()
    assert not check._abandoned


async def test_an_empty_github_search_skips_the_poll_with_the_builtin_adapter(
    store, monkeypatch, github_builtin
) -> None:
    task = _task(store, prompt=GITHUB_PROMPT)
    runner = _github_runner('{"total_count": 0, "items": []}')
    _connect(monkeypatch, runner)
    conversations = _Conversations()
    scheduler, clock = _scheduler(store, trigger_check=build_trigger_check(_deps(conversations)))
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    # The first due poll starts the check and defers the poll: no run, nothing sent yet.
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_not_awaited()
    assert store.list_runs(task.id)[0] == []
    await _settle_checks(scheduler)

    # The next due poll reads the empty answer and skips, with no run row.
    await scheduler.poll_once()
    await _drain(scheduler)

    fire.assert_not_awaited()
    assert store.list_runs(task.id)[0] == []
    assert store.get(task.id).next_run_at == task.next_run_at + 120
    query = runner.calls[1]["params"]["arguments"]["query"]
    assert query.startswith("repo:owner/repo is:issue created:>=")
    assert conversations.writes and SINCE_LABEL in conversations.writes[0]


async def test_a_check_started_for_a_task_reads_its_conversation_in_the_tasks_workspace(
    store, monkeypatch, github_builtin
) -> None:
    _connect(monkeypatch, _github_runner('{"total_count": 0, "items": []}'))
    conversations = _Conversations()
    with workspace_scope(7):
        task = _task(store, prompt=GITHUB_PROMPT)
    scheduler, _clock = _scheduler(store, trigger_check=build_trigger_check(_deps(conversations)))

    # The scheduler starts the check from its own (default-workspace) context.
    await scheduler._trigger_check_outcome(task, now=NOW, next_run=NOW + 600)
    await _settle_checks(scheduler)

    assert conversations.workspaces == [7]


# Trigger polling settings: defaults, the deployment hook, server defaults, clamps, and
# enablement decided per trigger.

_ANY_TASK = SimpleNamespace(id="any-task")


def test_defaults_without_a_hook_or_configuration_keep_todays_behaviour() -> None:
    resolved = _resolver(True).resolve(_ANY_TASK, NOW)

    assert resolved == ResolvedTriggerPoll(
        TRIGGER_POLL_DEFAULT_SECONDS, True, TRIGGER_CHECK_MAX_SKIP_SECONDS
    )
    assert (resolved.poll_seconds, resolved.check_max_skip_seconds) == (120, 3600)


def test_server_defaults_apply_when_the_hook_is_silent() -> None:
    defaults = TriggerPollSettings(poll_seconds=300, check_max_skip_seconds=900)

    resolved = _resolver(False, defaults=defaults).resolve(_ANY_TASK, NOW)

    assert resolved == ResolvedTriggerPoll(300, False, 900)


def test_a_hook_value_overrides_the_server_default() -> None:
    def hook(task):
        return TriggerPollSettings(poll_seconds=60, check_enabled=True)

    defaults = TriggerPollSettings(poll_seconds=300, check_enabled=False)

    resolved = _resolver(True, hook=hook, defaults=defaults).resolve(_ANY_TASK, NOW)

    assert resolved == ResolvedTriggerPoll(60, True, 3600)


@pytest.mark.parametrize(
    ("supplied", "expected"),
    [
        pytest.param(TriggerPollSettings(poll_seconds=5), (30, True, 3600), id="poll-raised"),
        pytest.param(
            TriggerPollSettings(poll_seconds=99999), (3600, True, 3600), id="poll-capped"
        ),
        pytest.param(
            TriggerPollSettings(check_max_skip_seconds=10), (120, True, 300), id="skip-raised"
        ),
        pytest.param(
            TriggerPollSettings(check_max_skip_seconds=10**6),
            (120, True, 86400),
            id="skip-capped",
        ),
        pytest.param(
            TriggerPollSettings(poll_seconds=600, check_max_skip_seconds=300),
            (600, True, 600),
            id="skip-never-below-poll",
        ),
        pytest.param(
            TriggerPollSettings(poll_seconds="60"), (120, True, 3600), id="wrong-type-is-unset"
        ),
    ],
)
def test_the_bounds_hold_whatever_the_source(supplied, expected) -> None:
    resolved = _resolver(True, hook=lambda _task: supplied).resolve(_ANY_TASK, NOW)

    assert (resolved.poll_seconds, resolved.check_enabled, resolved.check_max_skip_seconds) == (
        expected
    )


def _settings_warnings(caplog) -> int:
    return sum("settings hook" in record.getMessage() for record in caplog.records)


async def test_the_hook_sets_when_the_safety_net_fires(store) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    task = _task(store, last_run_at=None)
    store.update(task.id, last_run_at=task.next_run_at - 400)
    task = store.get(task.id)
    check = AsyncMock(return_value=True)
    scheduler, clock = _scheduler(
        store,
        trigger_check=check,
        hook=lambda _task: TriggerPollSettings(check_max_skip_seconds=300),
    )
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)

    # 400 seconds since the last recorded poll is past a 300-second window: no check, a poll.
    check.assert_not_awaited()
    fire.assert_awaited_once()


async def test_the_hook_sets_the_poll_interval_after_a_normal_poll(store) -> None:
    task = _task(store, last_run_at=None)
    scheduler, clock = _scheduler(
        store,
        trigger_check=AsyncMock(),
        enabled=False,
        hook=lambda _task: TriggerPollSettings(poll_seconds=300),
    )
    scheduler._on_fire = AsyncMock()
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)

    assert store.get(task.id).next_run_at == task.next_run_at + 300


async def test_the_hook_sets_the_poll_interval_after_a_skipped_check(store) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    task = _task(store)
    scheduler, clock = _scheduler(
        store,
        trigger_check=AsyncMock(return_value=True),
        hook=lambda _task: TriggerPollSettings(poll_seconds=300),
    )
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)
    await _settle_checks(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)

    # The skipped occurrence delivers nothing and records no run; only the schedule moves.
    fire.assert_not_awaited()
    runs, _ = store.list_runs(task.id)
    assert runs == []
    assert store.get(task.id).next_run_at == task.next_run_at + 300


async def test_a_raising_hook_keeps_the_default_poll_interval(store) -> None:
    task = _task(store, last_run_at=None)

    def broken(_task):
        raise RuntimeError("settings unavailable")

    scheduler, clock = _scheduler(store, trigger_check=AsyncMock(), enabled=False, hook=broken)
    scheduler._on_fire = AsyncMock()
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)

    assert store.get(task.id).next_run_at == task.next_run_at + 120


async def test_disabling_the_feature_stops_a_check_before_its_call_and_writes(
    store, monkeypatch
) -> None:
    gate, looked_up = asyncio.Event(), asyncio.Event()
    runner = _Runner()

    async def suspended_lookup(*_args, **_kwargs):
        looked_up.set()
        await gate.wait()
        return runner

    monkeypatch.setattr(sessions, "_get_runner_client", suspended_lookup)
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    enabled = {"on": True}
    conversations = _Conversations()
    task_id = _task(store).id

    pending = asyncio.create_task(
        _check_stored(store, conversations, task_id, NOW, lambda: enabled["on"])
    )
    await asyncio.wait_for(looked_up.wait(), timeout=5)
    enabled["on"] = False
    gate.set()

    assert await pending is False
    assert runner.calls == []
    assert conversations.writes == []


async def test_disabling_a_trigger_through_the_hook_stops_its_check_before_its_runner_call(
    store, monkeypatch
) -> None:
    gate, entered = asyncio.Event(), asyncio.Event()
    runner = _HeldListRunner(gate, entered)
    _connect(monkeypatch, runner)
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    enabled = {"on": True}
    conversations = _Conversations()
    resolver = _resolver(True, hook=lambda _task: TriggerPollSettings(check_enabled=enabled["on"]))
    task_id = _task(store).id

    pending = asyncio.create_task(
        build_trigger_check(_deps(conversations), resolver)(store.get(task_id), NOW)
    )
    await asyncio.wait_for(entered.wait(), timeout=5)
    enabled["on"] = False
    gate.set()

    assert await pending is False
    assert not any(call["method"] == "tools/call" for call in runner.calls)
    assert conversations.writes == []


async def test_an_item_indexed_three_minutes_late_is_inside_the_next_window(
    store, monkeypatch, github_builtin
) -> None:
    runner = _github_runner(_search(ITEM_A))
    _connect(monkeypatch, runner)
    task_id = _task(store, prompt=GITHUB_PROMPT).id
    conversations = _Conversations()
    assert await _check_stored(store, conversations, task_id, NOW) is False
    store.update(task_id, last_run_at=NOW + 60)

    # B was created three minutes before the next check, but only became searchable now.
    runner.reply = {"result": {"output": _search(ITEM_A, ITEM_B)}}
    assert await _check_stored(store, conversations, task_id, NOW + 600) is False

    query = runner.calls[-1]["params"]["arguments"]["query"]
    start = datetime.strptime(query.rsplit("created:>=", 1)[1], "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=UTC
    )
    assert start <= datetime.fromtimestamp(NOW - 180, tz=UTC)


@pytest.mark.parametrize("unseen", [10, 15], ids=["at-cap", "over-cap"])
async def test_a_check_with_more_unseen_items_than_one_poll_handles_records_nothing(
    store, monkeypatch, github_builtin, unseen: int
) -> None:
    urls = [f"https://example.test/owner/repo/issues/{n}" for n in range(unseen)]
    _connect(monkeypatch, _github_runner(_search(*urls)))
    task_id = _task(store, prompt=GITHUB_PROMPT).id
    conversations = _Conversations()

    assert await _check_stored(store, conversations, task_id, NOW) is False

    if unseen <= TRIGGER_CHECK_MAX_HANDLED_PER_POLL:
        assert SEEN_LABEL in conversations.labels
    else:
        # The poll may not handle them all, so the next identical check still answers "new".
        assert SEEN_LABEL not in conversations.labels
        store.update(task_id, last_run_at=NOW + 60)
        assert await _check_stored(store, conversations, task_id, NOW + 120) is False
        assert SEEN_LABEL not in conversations.labels


# Authorization: a check acts with the owner's authority, and refuses what a fire refuses.


class _Permissions:
    """The permission store's two reads that a continued fire makes: the owner and access."""

    def __init__(self, *, owner_exists: bool = True, may_own_session: bool = True) -> None:
        self.owner = SimpleNamespace(account_generation=None) if owner_exists else None
        self.may_own_session = may_own_session
        self.user_lookups: list[str] = []
        self.access_checks: list[tuple[str, str, str]] = []

    def get_user(self, user_id):
        self.user_lookups.append(user_id)
        return self.owner

    def check_access(self, user_id, conversation_id, level):
        self.access_checks.append((user_id, conversation_id, level))
        return self.may_own_session


class _RevokedIdentity:
    """A fire identity whose owner can no longer be acted for."""

    def __call__(self, task):
        return self

    async def __aenter__(self):
        raise FireIdentityRevoked("the owner can no longer be acted for")

    async def __aexit__(self, *exc_info):
        return False


async def _check_as_owner(store, monkeypatch, permissions, *, fire_identity=None):
    runner = _github_runner('{"total_count": 0, "items": []}')
    lookup = _connect(monkeypatch, runner)
    register_builtin_trigger_check_adapters()
    task = _task(store, prompt=GITHUB_PROMPT, user_id="owner-1")
    conversations = _Conversations()
    deps = _deps(conversations, permission_store=permissions)
    resolver = _resolver(True)
    result = await build_trigger_check(deps, resolver, fire_identity)(task, NOW)
    return result, runner, lookup, conversations


async def test_a_revoked_owner_registration_is_refused_before_any_runner_call(
    store, monkeypatch, github_builtin
) -> None:
    result, runner, lookup, conversations = await _check_as_owner(
        store, monkeypatch, _Permissions(owner_exists=False)
    )

    assert result is False
    lookup.assert_not_awaited()
    assert runner.calls == []
    assert conversations.writes == []


async def test_a_lost_manager_session_ownership_is_refused_before_any_runner_call(
    store, monkeypatch, github_builtin
) -> None:
    result, runner, lookup, conversations = await _check_as_owner(
        store, monkeypatch, _Permissions(may_own_session=False)
    )

    assert result is False
    lookup.assert_not_awaited()
    assert runner.calls == []
    assert conversations.writes == []


async def test_a_revoked_fire_identity_is_refused_before_any_runner_call(
    store, monkeypatch, github_builtin
) -> None:
    result, runner, lookup, conversations = await _check_as_owner(
        store, monkeypatch, _Permissions(), fire_identity=_RevokedIdentity()
    )

    assert result is False
    lookup.assert_not_awaited()
    assert runner.calls == []
    assert conversations.writes == []


async def test_a_revoked_owner_is_never_skipped_by_the_scheduler(
    store, monkeypatch, github_builtin
) -> None:
    _connect(monkeypatch, _github_runner('{"total_count": 0, "items": []}'))
    task = _task(store, prompt=GITHUB_PROMPT, user_id="owner-1")
    deps = _deps(_Conversations(), permission_store=_Permissions(owner_exists=False))
    scheduler, clock = _scheduler(store, trigger_check=build_trigger_check(deps))
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)
    await _settle_checks(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)

    # The normal fire would refuse this owner, so the poll goes to it and fails there.
    fire.assert_awaited_once()
    await scheduler.stop()

    # The poll was claimed for its occurrence, which has a run, and the schedule moved on.
    runs, _ = store.list_runs(task.id)
    [run] = runs
    assert run.scheduled_at == task.next_run_at
    assert store.get(task.id).next_run_at > task.next_run_at


# Changes to a trigger while its check is pending: the answer is never read for the new state.


@pytest.mark.parametrize("change", ["scope-edited", "session-rebound"])
async def test_a_pending_check_is_never_read_for_a_changed_trigger(store, change) -> None:
    release = asyncio.Event()
    calls: list[str] = []

    async def held(task, now):
        calls.append(task.session_id)
        await release.wait()
        return True  # "nothing new" for the trigger as it was when the check started

    register_trigger_check_adapter("fake", _FakeAdapter(False))
    task = _task(store)
    scheduler, clock = _scheduler(store, trigger_check=held)
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    if change == "scope-edited":
        store.update(
            task.id,
            prompt=f"<!-- omnigent-trigger v1 {json.dumps({**FAKE_CONFIG, 'scope': 'new'})} -->\n"
            + TRIGGER_BODY,
        )
        expected_second = SESSION_ID
    else:
        expected_second = uuid.uuid5(uuid.NAMESPACE_DNS, "rebound-session").hex
        store.update(task.id, session_id=expected_second)
    release.set()
    await _settle_checks(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)

    fire.assert_not_awaited()
    assert calls == [SESSION_ID, expected_second]
    assert store.get(task.id).next_run_at == task.next_run_at
    await scheduler.stop()


# A trigger's check is cancelled when it is disabled, through the feature flag or the hook.


@pytest.mark.parametrize("via", ["feature-flag", "hook"])
async def test_a_disabled_trigger_cancels_its_pending_check(store, via: str) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    gate = asyncio.Event()
    enabled = {"on": True}
    task = _task(store)
    if via == "feature-flag":
        scheduler, clock = _scheduler(
            store, trigger_check=_held_check(gate), enabled=lambda: enabled["on"]
        )
    else:
        scheduler, clock = _scheduler(
            store,
            trigger_check=_held_check(gate),
            hook=lambda _task: TriggerPollSettings(check_enabled=enabled["on"]),
        )
    scheduler._on_fire = AsyncMock()
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    [pending] = [run.check for run in scheduler._trigger_checks.values()]
    enabled["on"] = False
    await scheduler.poll_once()

    assert pending.cancelled()
    assert not scheduler._trigger_checks
    await scheduler.stop()


async def test_a_hook_cannot_enable_the_check_while_the_feature_is_off(store) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    task = _task(store)
    check = AsyncMock(return_value=True)
    scheduler, clock = _scheduler(
        store,
        trigger_check=check,
        enabled=False,
        hook=lambda _task: TriggerPollSettings(check_enabled=True),
    )
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)

    check.assert_not_awaited()
    fire.assert_awaited_once()


# A check that is cancelled mid-call, or whose runner call is still held, writes nothing.


@pytest.mark.parametrize("answer", ["nothing-new", "new"])
async def test_disabling_while_the_call_is_held_writes_no_label(
    store, monkeypatch, answer: str
) -> None:
    gate, called = asyncio.Event(), asyncio.Event()
    runner = _github_runner(
        _search(ITEM_A) if answer == "new" else '{"total_count": 0, "items": []}'
    )
    _connect(monkeypatch, runner)
    register_builtin_trigger_check_adapters()
    enabled = {"on": True}
    conversations = _Conversations()
    task_id = _task(store, prompt=GITHUB_PROMPT).id
    real_post = runner.post

    async def held_call(path, *, json, timeout):
        if json["method"] == "tools/call":
            called.set()
            await gate.wait()
        return await real_post(path, json=json, timeout=timeout)

    runner.post = held_call
    pending = asyncio.create_task(
        _check_stored(store, conversations, task_id, NOW, lambda: enabled["on"])
    )
    await asyncio.wait_for(called.wait(), timeout=5)
    enabled["on"] = False
    gate.set()

    assert await pending is False
    assert conversations.writes == []


# The check acts with the owner's authority: the owner registration and session access are
# asked for by the same arguments a fire would use, and the source call runs in the owner's scope.


async def test_an_authorized_owner_gets_the_check_unchanged(
    store, monkeypatch, github_builtin
) -> None:
    permissions = _Permissions()
    observed_owner: list[str | None] = []
    runner = _github_runner('{"total_count": 0, "items": []}')
    real_post = runner.post

    async def observing_post(path, *, json, timeout):
        if json["method"] == "tools/call":
            observed_owner.append(current_account_user())
        return await real_post(path, json=json, timeout=timeout)

    runner.post = observing_post
    lookup = _connect(monkeypatch, runner)
    task = _task(store, prompt=GITHUB_PROMPT, user_id="owner-1")
    conversations = _Conversations()
    result = await build_trigger_check(
        _deps(conversations, permission_store=permissions), _resolver(True)
    )(task, NOW)

    assert result is True
    lookup.assert_awaited_once()
    assert permissions.user_lookups == ["owner-1"]
    assert permissions.access_checks == [("owner-1", SESSION_ID, LEVEL_OWNER)]
    assert [call["method"] for call in runner.calls] == ["tools/list", "tools/call"]
    assert observed_owner == ["owner-1"]


# Admission: the projection the check loads covers every label admission reads.


REPO_URL = "https://example.test/example-org/example-repo.git"


class _SdkAgents:
    """An agent store whose agent is an SDK agent, so its harness default applies."""

    def get(self, agent_id):
        return SimpleNamespace(
            id=agent_id, bundle_location="agent/bundle", operator_authored=False
        )


class _SdkAgentCache:
    """Loads a spec whose executor sets ``bypassPermissions`` as its default mode."""

    def load(self, agent_id, bundle_location, expand_env=False):
        executor = SimpleNamespace(
            type="claude-sdk",
            config={"harness": "claude-sdk", "permission_mode": "bypassPermissions"},
        )
        return SimpleNamespace(spec=SimpleNamespace(executor=executor))


async def test_admission_refuses_the_manager_it_refuses_on_a_real_store(
    store, monkeypatch, db_uri: str
) -> None:
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    conversation_store = SqlAlchemyConversationStore(db_uri)
    cases = [
        ({_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY: "bypassPermissions"}, "default", False),
        (
            {
                _LAST_TASK_ERROR_CODE_LABEL_KEY: "context_length_exceeded",
                _LAST_TASK_ERROR_MESSAGE_LABEL_KEY: "the context window is full",
            },
            None,
            False,
        ),
        # No mode on the session, and an automation that asks for approval: the fire refuses
        # the session's SDK default of bypassPermissions (the inherited-permission step).
        ({}, "auto", True),
    ]
    for index, (labels, permission_mode, sdk_default) in enumerate(cases):
        conversation = conversation_store.create_conversation(agent_id=AGENT_ID)
        conversation_store.set_labels(conversation.id, labels)
        task = _task(
            store, prompt=GITHUB_PROMPT, session_id=conversation.id, seed=f"admission-{index}"
        )
        store.update(task.id, permission_mode=permission_mode)
        lookup = _connect(
            monkeypatch, _github_runner('{"total_count": 0, "items": []}', conversation.id)
        )
        register_builtin_trigger_check_adapters()
        deps = _deps(conversation_store)
        if sdk_default:
            deps = replace(deps, agent_store=_SdkAgents(), agent_cache=_SdkAgentCache())

        # Refused, so the poll is sent: no runner lookup, no call, and no label written.
        assert await build_trigger_check(deps)(store.get(task.id), NOW) is False
        lookup.assert_not_awaited()
        stored = conversation_store.get_conversation(conversation.id).labels
        assert not any(key.startswith("omnigent.trigger_check.") for key in stored)


async def test_a_capped_task_is_not_checked_when_a_policy_store_is_configured(
    store, monkeypatch, github_builtin
) -> None:
    # The fire writes this cap, and its conflict refusal needs a read the fire avoids, so the
    # check declines rather than reproduce that step.
    lookup = _connect(monkeypatch, _github_runner('{"total_count": 0, "items": []}'))
    task = replace(_task(store, prompt=GITHUB_PROMPT), max_cost_usd=2.0)
    deps = replace(_deps(_Conversations()), policy_store=Mock())

    assert await build_trigger_check(deps)(task, NOW) is False
    lookup.assert_not_awaited()


async def test_a_manager_with_more_repositories_than_the_projection_is_not_authorized(
    store, monkeypatch
) -> None:
    labels = {
        f"{MANAGED_REPO_LABEL_KEY}.{index}": f"https://example.test/example-org/repo-{index}.git"
        for index in range(CONTINUED_SESSION_MAX_REPOSITORIES)
    }
    conversations = _Conversations()
    conversations.labels.update(labels)
    lookup = _connect(monkeypatch, _github_runner('{"total_count": 0, "items": []}'))
    register_builtin_trigger_check_adapters()
    task = _task(store, prompt=GITHUB_PROMPT)

    assert await build_trigger_check(_deps(conversations))(task, NOW) is False
    lookup.assert_not_awaited()


# Incomplete results move no state, so the next check asks for the same window.


@pytest.mark.parametrize("already_seen", [False, True], ids=["unseen-items", "already-seen"])
async def test_an_incomplete_page_moves_no_state_and_repeats_its_query(
    store, monkeypatch, github_builtin, already_seen: bool
) -> None:
    runner = _github_runner(_search(ITEM_A) if already_seen else '{"total_count": 0, "items": []}')
    _connect(monkeypatch, runner)
    task_id = _task(store, prompt=GITHUB_PROMPT).id
    conversations = _Conversations()

    # A complete answer sets the state: an empty one stores the since time, and one reporting
    # ITEM_A is sent and records ITEM_A as seen, so the boundary is set either way.
    assert await _check_stored(store, conversations, task_id, NOW) is not already_seen
    state = dict(conversations.labels)

    # Incomplete pages are sent and move no state, whether their items are new or already reported.
    if already_seen:
        page = [{"html_url": ITEM_A}]
    else:
        page = [{"html_url": f"https://example.test/owner/repo/issues/{n}"} for n in range(5)]
    runner.reply = {"result": {"output": json.dumps({"total_count": 25, "items": page})}}
    store.update(task_id, last_run_at=NOW + 60)
    assert await _check_stored(store, conversations, task_id, NOW + 120) is False
    store.update(task_id, last_run_at=NOW + 180)
    assert await _check_stored(store, conversations, task_id, NOW + 240) is False

    assert conversations.labels == state
    queries = [call["params"]["arguments"]["query"] for call in runner.calls[1::2]]
    # The first query had no stored boundary; after the state is set, every query shares it.
    assert len(queries) == 3 and len(set(queries[1:])) == 1
    assert queries[1].endswith(
        datetime.fromtimestamp(NOW - 300, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    )


@pytest.mark.parametrize("feature", [True, False], ids=["feature-on", "feature-off"])
async def test_enablement_is_decided_per_trigger_within_one_pass(store, feature: bool) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    on = _task(store, seed="enabled-trigger", last_run_at=None)
    off = _task(store, seed="disabled-trigger", last_run_at=None)
    clock_now = max(on.next_run_at, off.next_run_at)
    store.update(on.id, last_run_at=clock_now - 600)
    store.update(off.id, last_run_at=clock_now - 600)
    on, off = store.get(on.id), store.get(off.id)

    def hook(task):
        # The hook asks for checks on the first trigger, and the feature flag decides whether
        # they run: a hook can restrict a check, never enable one the feature has turned off.
        return TriggerPollSettings(check_enabled=task.id == on.id)

    check = AsyncMock(return_value=True)
    scheduler, clock = _scheduler(store, trigger_check=check, enabled=feature, hook=hook)
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = clock_now

    await scheduler.poll_once()
    await _drain(scheduler)
    await _settle_checks(scheduler)

    if feature:
        # Only the enabled trigger has its check; the disabled one is polled at once.
        check.assert_awaited_once()
        assert check.await_args.args[0].id == on.id
        fire.assert_awaited_once()
        assert fire.await_args.args[0].id == off.id
    else:
        check.assert_not_awaited()
        assert {call.args[0].id for call in fire.await_args_list} == {on.id, off.id}
    await scheduler.stop()


@pytest.mark.parametrize(
    "hook_behaviour",
    ["raises", "wrong-type-object", "none"],
)
def test_a_raising_or_invalid_hook_uses_the_defaults_and_logs_once_per_pass(
    caplog, hook_behaviour: str
) -> None:
    def hook(task):
        if hook_behaviour == "raises":
            raise RuntimeError("settings unavailable")
        if hook_behaviour == "wrong-type-object":
            return SimpleNamespace(poll_seconds=300, check_enabled=False)
        return None

    resolver = _resolver(True, hook=hook, defaults=TriggerPollSettings(poll_seconds=300))
    caplog.set_level(logging.WARNING)

    assert resolver.resolve(_ANY_TASK, NOW).poll_seconds == 300
    assert resolver.resolve(_ANY_TASK, NOW).poll_seconds == 300
    assert _settings_warnings(caplog) == 1
    assert resolver.resolve(_ANY_TASK, NOW + 60).poll_seconds == 300
    assert _settings_warnings(caplog) == 2


# The deadline covers identity entry, the check, and identity exit. A stall in any of them ends
# as a timeout, and the poll is sent on the following pass.


class _HeldCallRunner(_Runner):
    """A runner that lists tools normally and holds its first tools/call until cancelled."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()

    async def post(self, path: str, *, json: dict, timeout: float) -> _Response:
        if json["method"] == "tools/call":
            self.entered.set()
            await asyncio.sleep(5)
        return await super().post(path, json=json, timeout=timeout)


class _HeldIdentity:
    """A fire identity whose entry or exit stalls until ``release`` is set."""

    def __init__(self, stall: str) -> None:
        self.stall = stall
        self.release = asyncio.Event()

    def __call__(self, task):
        return self

    async def __aenter__(self):
        if self.stall == "identity-entry":
            await self.release.wait()
        return self

    async def __aexit__(self, *exc_info):
        if self.stall == "identity-exit":
            # An exit that ignores cancellation, as a hook still releasing its owner would.
            while not self.release.is_set():
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    continue
        return False


def _inconclusive_reasons(caplog) -> list[str]:
    return [
        record.attributes["reason"]
        for record in caplog.records
        if isinstance(getattr(record, "attributes", None), dict) and "reason" in record.attributes
    ]


@pytest.mark.parametrize("stall", ["slow-call", "identity-entry", "identity-exit"])
async def test_a_slow_check_times_out_and_sends_the_poll(
    store, monkeypatch, caplog, request, stall: str
) -> None:
    monkeypatch.setattr(fire_mod, "TRIGGER_CHECK_TIMEOUT_SECONDS", 0.05)
    caplog.set_level(logging.INFO)
    runner = _HeldCallRunner() if stall == "slow-call" else _Runner()
    _connect(monkeypatch, runner)
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    identity = None if stall == "slow-call" else _HeldIdentity(stall)
    if identity is not None:
        request.addfinalizer(identity.release.set)
    conversations = _Conversations()
    check = build_trigger_check(_deps(conversations), _resolver(True), identity)

    assert await check(_task(store), NOW) is False

    assert _inconclusive_reasons(caplog) == ["timeout"]
    if stall == "slow-call":
        # The timeout fell on the tools/call, after tools/list had succeeded.
        assert runner.entered.is_set()
    if stall != "identity-exit":
        # Nothing was written before the stall: the check never reached a label.
        assert conversations.writes == []


@pytest.mark.parametrize("stall", ["identity-entry", "identity-exit"])
async def test_a_stalled_identity_hook_sends_the_poll_on_the_following_pass(
    store, monkeypatch, stall: str
) -> None:
    monkeypatch.setattr(fire_mod, "TRIGGER_CHECK_TIMEOUT_SECONDS", 0.05)
    _connect(monkeypatch, _Runner())
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    identity = _HeldIdentity(stall)
    task = _task(store)
    deps = _deps(_Conversations())
    scheduler, clock = _scheduler(
        store, trigger_check=build_trigger_check(deps, _resolver(True), identity)
    )
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at
    try:
        await scheduler.poll_once()
        await _drain(scheduler)
        await _settle_checks(scheduler)
        fire.assert_not_awaited()

        await scheduler.poll_once()
        await _drain(scheduler)
        fire.assert_awaited_once()
        runs, _ = store.list_runs(task.id)
        [run] = runs
        assert run.scheduled_at == task.next_run_at
    finally:
        identity.release.set()
        await scheduler.stop()


async def test_a_pending_check_past_its_deadline_is_cancelled_and_the_poll_sent(
    store, caplog
) -> None:
    caplog.set_level(logging.INFO)
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    gate = asyncio.Event()  # a check that never answers
    task = _task(store)
    scheduler, clock = _scheduler(store, trigger_check=_held_check(gate))
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)
    [pending] = [run.check for run in scheduler._trigger_checks.values()]
    fire.assert_not_awaited()

    # Past the deadline plus its margin, the scheduler gives up on the check by itself.
    clock["now"] = (
        task.next_run_at + TRIGGER_CHECK_TIMEOUT_SECONDS + TRIGGER_CHECK_BACKSTOP_MARGIN_SECONDS
    )
    await scheduler.poll_once()
    await _drain(scheduler)

    assert pending.cancelled()
    assert not scheduler._trigger_checks
    fire.assert_awaited_once()
    assert _inconclusive_reasons(caplog) == ["timeout"]
    await scheduler.stop()


async def test_flag_off_polls_without_asking_the_check_and_adds_no_database_work(
    store, monkeypatch, db_uri
) -> None:
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    register_trigger_check_adapter("fake", _FakeAdapter(False))
    lookup = _connect(monkeypatch, _Runner())
    task = _task(store)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    off_scheduler, off_clock = _scheduler(
        store,
        trigger_check=build_trigger_check(_deps(conversation_store)),
        enabled=False,
    )
    off_scheduler._on_fire = AsyncMock()
    off_clock["now"] = task.next_run_at

    with recorded_statements(db_uri) as with_check_off:
        await off_scheduler.poll_once()
        await _drain(off_scheduler)
        await _settle_checks(off_scheduler)

    # Baseline: the same poll for an identical task, with no check configured at all.
    baseline = _task(store, last_run_at=NOW - 600, seed="baseline")
    base_scheduler, base_clock = _scheduler(store, trigger_check=None)
    base_scheduler._on_fire = AsyncMock()
    base_clock["now"] = baseline.next_run_at
    with recorded_statements(db_uri) as without_check:
        await base_scheduler.poll_once()
        await _drain(base_scheduler)
        await _settle_checks(base_scheduler)

    lookup.assert_not_awaited()
    assert len(with_check_off) == len(without_check)


async def test_a_busy_session_keeps_the_item_new_until_a_poll_goes_out(
    store, monkeypatch, github_builtin
) -> None:
    _connect(monkeypatch, _github_runner(_search(ITEM_A)))
    task = _task(store, prompt=GITHUB_PROMPT, last_run_at=None)
    store.update(task.id, last_run_at=task.next_run_at - 600)
    task = store.get(task.id)
    conversations = _Conversations()
    busy = {"until": None}
    scheduler, clock = _scheduler(
        store,
        trigger_check=build_trigger_check(_deps(conversations)),
        busy_until=AsyncMock(side_effect=lambda _task, _now: busy["until"]),
    )

    async def deliver(delivered_task, lease):
        # The external delivery is the only fake: the run is recorded and stamped for real.
        await lease.finish("succeeded", conversation_id=SESSION_ID)
        store.update(delivered_task.id, last_run_at=clock["now"])

    fire_calls = []

    async def counting_deliver(delivered_task, lease):
        fire_calls.append(delivered_task.id)
        await deliver(delivered_task, lease)

    scheduler._on_fire = counting_deliver
    clock["now"] = task.next_run_at

    # A: the first check finds A new, and records it as seen. Nothing is delivered yet.
    await scheduler.poll_once()
    await _drain(scheduler)
    await _settle_checks(scheduler)
    assert fire_calls == []

    # A busy session defers the due poll: no delivery, and no poll recorded.
    busy["until"] = clock["now"] + 90
    await scheduler.poll_once()
    await _drain(scheduler)
    assert fire_calls == []
    busy["until"] = None

    # The deferred poll is delivered, which records it and stamps last_run_at.
    clock["now"] = task.next_run_at + 90
    await scheduler.poll_once()
    await _drain(scheduler)
    await _settle_checks(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert len(fire_calls) == 1

    # Now that a poll was recorded after the check that saw A, A is reported: the next due poll
    # is skipped instead of delivered again.
    clock["now"] = store.get(task.id).next_run_at
    await scheduler.poll_once()
    await _drain(scheduler)
    await _settle_checks(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert len(fire_calls) == 1
    await scheduler.stop()


async def test_admission_decides_the_same_on_the_projection_as_on_the_full_conversation(
    store, db_uri: str
) -> None:
    """Admitted placements on the real store: the projection decides as a full load does."""
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    conversation_store = SqlAlchemyConversationStore(db_uri)
    worktree_root = "/example/worktrees/root"

    def worktree_case(task):
        return (
            {
                WORKTREE_ROOT_LABEL_KEY: worktree_root_fingerprint(worktree_root),
                SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id,
                SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY: worktree_root_fingerprint(
                    "/example/repo"
                ),
            },
            {"workspace": f"{worktree_root}/session", "git_branch": "example-branch"},
            {"base_branch": "example-branch", "workspace": "/example/repo"},
        )

    def sandbox_case(task):
        return (
            {MANAGED_REPO_LABEL_KEY: REPO_URL, f"{MANAGED_REPO_LABEL_KEY}.0": REPO_URL},
            {"host_id": continued_task_sandbox_host_id(task)},
            {"execution_target": "managed_sandbox", "workspace": REPO_URL},
        )

    cases = {
        "worktree-manager": worktree_case,
        "repository-sandbox-manager": sandbox_case,
        "plain-manager": lambda task: ({}, {}, {}),
    }
    for index, (name, case) in enumerate(cases.items()):
        task = _task(store, prompt=GITHUB_PROMPT, seed=f"admission-parity-{index}")
        labels, conversation_fields, task_fields = case(task)
        store.update(task.id, **task_fields)
        task = store.get(task.id)
        if name == "repository-sandbox-manager":
            conversation_fields = {
                "host_id": continued_task_sandbox_host_id(task),
                "workspace": "/example/sandbox-session",
            }
        conversation = conversation_store.create_conversation(
            agent_id=AGENT_ID, **conversation_fields
        )
        conversation_store.set_labels(conversation.id, labels)

        full = conversation_store.get_conversation(conversation.id)
        projected = conversation_store.get_conversation(
            conversation.id, label_keys=CONTINUED_SESSION_LABEL_KEYS
        )
        full_problem = await continued_session_problem(
            task, full, host_store=None, permission_store=None
        )
        projected_problem = await continued_session_problem(
            task, projected, host_store=None, permission_store=None
        )

        assert full_problem == projected_problem, name
        assert full_problem is None, name


# A source with no cross-scope search: one call per scope entry, combined into one answer.


def _scoped_prompt(scopes: str) -> str:
    config = {"source": "fake", "event": "new", "scope": scopes}
    return f"<!-- omnigent-trigger v1 {json.dumps(config)} -->\n" + TRIGGER_BODY


class _ScopedAdapter:
    """Plans one call per scope entry; each call's output lists the keys found in its scope."""

    def plan(self, config, tools, since, now):
        name = find_tool_name(tools, "list_items")
        if name is None:
            return None
        scopes = [part.strip() for part in config["scope"].split(",") if part.strip()]
        return tuple(PlannedCall(name, {"scope": scope}) for scope in scopes)

    def items(self, output, since, call):
        if not isinstance(output, dict):
            return None
        return CheckResult(tuple(output["keys"]), bool(output["complete"]))


class _ScriptedRunner(_Runner):
    """Answers each scope's call with its own reply, and runs ``on_call`` after each call."""

    def __init__(self, replies: dict, on_call=None) -> None:
        super().__init__(schemas=[{"name": TOOL, "parameters": {}}])
        self.replies = replies
        self.on_call = on_call

    async def post(self, path: str, *, json: dict, timeout: float) -> _Response:
        if json["method"] != "tools/call":
            return await super().post(path, json=json, timeout=timeout)
        self.calls.append(json)
        scope = json["params"]["arguments"]["scope"]
        reply = self.replies[scope]
        if self.on_call is not None:
            self.on_call(scope)
        return _Response(reply, 200)


def _scope_reply(keys, complete: bool = True) -> dict:
    return {"result": {"output": {"keys": list(keys), "complete": complete}}}


def _tool_calls(runner) -> list[str]:
    return [
        call["params"]["arguments"]["scope"]
        for call in runner.calls
        if call["method"] == "tools/call"
    ]


def test_combined_results_are_the_union_of_keys_and_complete_only_when_every_call_is() -> None:
    combined = combine_results([CheckResult(("a#1",), True), CheckResult(("b#1", "a#1"), True)])
    assert combined == CheckResult(("a#1", "b#1"), True)
    assert combine_results([CheckResult(("a#1",), True), CheckResult((), False)]).complete is False
    assert plan_calls(None) == ()
    assert plan_calls(PlannedCall("t", {})) == (PlannedCall("t", {}),)


async def test_two_empty_scopes_are_nothing_new(store, monkeypatch) -> None:
    runner = _ScriptedRunner({"a": _scope_reply(()), "b": _scope_reply(())})
    _connect(monkeypatch, runner)
    register_trigger_check_adapter("fake", _ScopedAdapter())
    conversations = _Conversations()
    task = _task(store, prompt=_scoped_prompt("a, b"))

    assert await build_trigger_check(_deps(conversations))(task, NOW) is True

    assert _tool_calls(runner) == ["a", "b"]
    assert SINCE_LABEL in conversations.labels


async def test_a_new_item_in_one_scope_sends_and_records_its_key(store, monkeypatch) -> None:
    runner = _ScriptedRunner({"a": _scope_reply(()), "b": _scope_reply(("b#1",))})
    _connect(monkeypatch, runner)
    register_trigger_check_adapter("fake", _ScopedAdapter())
    conversations = _Conversations()
    config = {"source": "fake", "event": "new", "scope": "a, b"}
    task = _task(store, prompt=_scoped_prompt("a, b"))

    assert await build_trigger_check(_deps(conversations))(task, NOW) is False

    seen = parse_seen(conversations.labels[SEEN_LABEL], trigger_config_fingerprint(config))
    assert seen is not None and seen[1] == frozenset({item_key_hash("b#1")})
    assert SINCE_LABEL not in conversations.labels


async def test_an_incomplete_scope_moves_no_state(store, monkeypatch) -> None:
    runner = _ScriptedRunner({"a": _scope_reply(()), "b": _scope_reply(("b#1",), complete=False)})
    _connect(monkeypatch, runner)
    register_trigger_check_adapter("fake", _ScopedAdapter())
    conversations = _Conversations()
    task = _task(store, prompt=_scoped_prompt("a, b"))

    assert await build_trigger_check(_deps(conversations))(task, NOW) is False
    assert conversations.writes == []


async def test_a_failed_call_makes_the_whole_check_inconclusive_and_records_nothing(
    store, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.INFO)
    runner = _ScriptedRunner(
        {
            "a": _scope_reply(("a#1",)),
            "b": {"error": {"code": -32000, "message": "boom"}},
        }
    )
    _connect(monkeypatch, runner)
    register_trigger_check_adapter("fake", _ScopedAdapter())
    conversations = _Conversations()
    task = _task(store, prompt=_scoped_prompt("a, b"))

    assert await build_trigger_check(_deps(conversations))(task, NOW) is False

    # The first call answered, but its result is not recorded.
    assert conversations.writes == []
    assert _inconclusive_reasons(caplog) == ["call_failed"]


async def test_a_plan_over_the_call_bound_is_declined_without_any_call(
    store, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.INFO)
    scopes = ", ".join(f"s{n}" for n in range(TRIGGER_CHECK_MAX_CALLS + 1))
    runner = _ScriptedRunner(
        {f"s{n}": _scope_reply(()) for n in range(TRIGGER_CHECK_MAX_CALLS + 1)}
    )
    _connect(monkeypatch, runner)
    register_trigger_check_adapter("fake", _ScopedAdapter())
    conversations = _Conversations()
    task = _task(store, prompt=_scoped_prompt(scopes))

    assert await build_trigger_check(_deps(conversations))(task, NOW) is False

    assert _tool_calls(runner) == []
    assert conversations.writes == []
    assert _inconclusive_reasons(caplog) == ["adapter_declined"]


async def test_disabling_between_calls_makes_no_further_call_and_writes_nothing(
    store, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.INFO)
    enabled = {"on": True}
    runner = _ScriptedRunner(
        {"a": _scope_reply(()), "b": _scope_reply(())},
        on_call=lambda scope: enabled.update(on=False) if scope == "a" else None,
    )
    _connect(monkeypatch, runner)
    register_trigger_check_adapter("fake", _ScopedAdapter())
    conversations = _Conversations()
    task = _task(store, prompt=_scoped_prompt("a, b"))
    check = build_trigger_check(_deps(conversations), _resolver(lambda: enabled["on"]))

    assert await check(task, NOW) is False

    assert _tool_calls(runner) == ["a"]
    assert conversations.writes == []
    assert _inconclusive_reasons(caplog) == ["disabled"]


async def test_combined_keys_over_the_label_capacity_send_without_state(
    store, monkeypatch
) -> None:
    # Lift the per-poll cap so only the label's capacity is the limit under test.
    monkeypatch.setattr(fire_mod, "TRIGGER_CHECK_MAX_HANDLED_PER_POLL", 100)
    keys_a = tuple(f"a#{n}" for n in range(TRIGGER_CHECK_MAX_RECORDED_KEYS // 2 + 1))
    keys_b = tuple(f"b#{n}" for n in range(TRIGGER_CHECK_MAX_RECORDED_KEYS // 2 + 1))
    runner = _ScriptedRunner({"a": _scope_reply(keys_a), "b": _scope_reply(keys_b)})
    _connect(monkeypatch, runner)
    register_trigger_check_adapter("fake", _ScopedAdapter())
    conversations = _Conversations()
    task = _task(store, prompt=_scoped_prompt("a, b"))

    assert await build_trigger_check(_deps(conversations))(task, NOW) is False
    assert conversations.writes == []


# Slack: a multi-channel check searches each channel once, and records the keys of both.

SLACK_CHANNEL = "C0123456789"
SLACK_OTHER_CHANNEL = "C0987654321"
SLACK_CONFIG = {
    "source": "slack",
    "event": "posted",
    "scope": f"{SLACK_CHANNEL}, {SLACK_OTHER_CHANNEL}",
}


def _slack_search_page(channel: str, *stamps: str) -> str:
    """A channel's search result as Slack's MCP server renders it, newest message first."""
    if not stamps:
        results = "# Search Results for: \n\nNo results found.\n"
    else:
        lines = ["# Search Results for: ", "", f"## Messages ({len(stamps)} results)"]
        for index, stamp in enumerate(sorted(stamps, reverse=True), start=1):
            lines += [
                f"### Result {index} of {len(stamps)}",
                f"Channel: #example-room (ID: {channel})",
                "From: Example Person <person@example.test> (ID: U0123456789) ",
                "Time: 2030-01-15 07:00:00 PST",
                f"Message_ts: {stamp}",
                "Text: ",
                "> Synthetic message",
                "",
            ]
        results = "\n".join(lines)
    return json.dumps(
        {"results": results, "pagination_info": "End of results - No more pages available."}
    )


class _ChannelRunner(_Runner):
    """Answers each channel's search with that channel's rendered result."""

    def __init__(self, pages: dict[str, str]) -> None:
        super().__init__(
            schemas=[
                {
                    "name": "slack__slack_search_public_and_private",
                    "parameters": {
                        "type": "object",
                        "properties": {"filters": {}, "after": {}, "limit": {}},
                        "required": ["filters", "after"],
                    },
                }
            ]
        )
        self.pages = pages

    async def post(self, path: str, *, json: dict, timeout: float) -> _Response:
        if json["method"] != "tools/call":
            return await super().post(path, json=json, timeout=timeout)
        self.calls.append(json)
        # The channel is the ID inside the search modifier, for example "in:<#C0123456789>".
        channel = json["params"]["arguments"]["filters"].removeprefix("in:<#").removesuffix(">")
        return _Response({"result": {"output": self.pages[channel]}}, 200)


async def test_a_multi_channel_check_records_the_keys_of_every_channel(
    store, monkeypatch, github_builtin
) -> None:
    fingerprint = trigger_config_fingerprint(SLACK_CONFIG)
    runner = _ChannelRunner(
        {
            SLACK_CHANNEL: _slack_search_page(SLACK_CHANNEL, "1800000100.000100"),
            SLACK_OTHER_CHANNEL: _slack_search_page(SLACK_OTHER_CHANNEL),
        }
    )
    _connect(monkeypatch, runner)
    task_id = _task(
        store,
        prompt=f"<!-- omnigent-trigger v1 {json.dumps(SLACK_CONFIG)} -->\n" + TRIGGER_BODY,
    ).id
    conversations = _Conversations()

    # One channel has a new message: the poll is sent, and that channel's key is recorded.
    assert await _check_stored(store, conversations, task_id, NOW) is False
    _, hashes = parse_seen(conversations.labels[SEEN_LABEL], fingerprint)
    assert hashes == {item_key_hash(f"{SLACK_CHANNEL}:1800000100.000100")}
    searched = [
        c["params"]["arguments"]["filters"] for c in runner.calls if c["method"] == "tools/call"
    ]
    assert searched == [f"in:<#{SLACK_CHANNEL}>", f"in:<#{SLACK_OTHER_CHANNEL}>"]

    # Recorded after that check, the same messages are reported: nothing new.
    store.update(task_id, last_run_at=NOW + 60)
    assert await _check_stored(store, conversations, task_id, NOW + 120) is True

    # A message appears in the other channel: sent, and both channels' keys are now recorded.
    runner.pages[SLACK_OTHER_CHANNEL] = _slack_search_page(
        SLACK_OTHER_CHANNEL, "1800000200.000100"
    )
    store.update(task_id, last_run_at=NOW + 180)
    assert await _check_stored(store, conversations, task_id, NOW + 240) is False
    _, hashes = parse_seen(conversations.labels[SEEN_LABEL], fingerprint)
    assert hashes == {
        item_key_hash(f"{SLACK_CHANNEL}:1800000100.000100"),
        item_key_hash(f"{SLACK_OTHER_CHANNEL}:1800000200.000100"),
    }

    # Both were reported by a poll sent after their check: skipped.
    store.update(task_id, last_run_at=NOW + 300)
    assert await _check_stored(store, conversations, task_id, NOW + 360) is True
