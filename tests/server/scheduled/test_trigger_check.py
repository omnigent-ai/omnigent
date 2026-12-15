"""Tests for the trigger check: the no-model pre-check before a trigger automation's poll."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from json import dumps as _json_dumps
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from omnigent.db.account_authority import current_account_user
from omnigent.db.db_models import LABEL_VALUE_MAX_LEN, current_workspace_id, workspace_scope
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER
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
    TRIGGER_POLL_SECONDS,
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
    TRIGGER_CHECK_MAX_CALLS,
    TRIGGER_CHECK_MAX_HANDLED_PER_POLL,
    TRIGGER_CHECK_MAX_IN_FLIGHT,
    TRIGGER_CHECK_MAX_RECORDED_KEYS,
    TRIGGER_CHECK_MAX_SKIP_SECONDS,
    TRIGGER_CHECK_OVERLAP,
    TRIGGER_CHECK_PAGE_SIZE,
    TRIGGER_CHECK_PROJECTED_HEADER,
    TRIGGER_CHECK_REQUEST_FIELD,
    TRIGGER_CHECK_TIMEOUT_SECONDS,
    CheckResult,
    PlannedCall,
    ResolvedTriggerPoll,
    TriggerPollResolver,
    TriggerPollSettings,
    find_tool_name,
    format_accepted,
    format_seen,
    format_since,
    item_key_hash,
    parse_accepted,
    parse_seen,
    parse_trigger_config,
    query_since,
    register_trigger_check_adapter,
    seen_keys,
    seen_label_room,
    tools_serving_source,
    trigger_body_fingerprint,
    trigger_check_accepted_key,
    trigger_check_label_keys,
    trigger_config_fingerprint,
    trigger_prompt_certifiable,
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
TRIGGER_BODY = "This automation watches Slack and starts one Omnigent session per message."


def _generated_prompt(config: dict, body: str = TRIGGER_BODY) -> str:
    """A prompt the trigger form could have saved: a v1 header with a valid fingerprint."""
    rendered = {**config, "fingerprint": trigger_body_fingerprint(config, body)}
    header = json.dumps(rendered, separators=(",", ":"), ensure_ascii=False)
    header = header.replace("<", "\\u003c").replace(">", "\\u003e")
    return f"<!-- omnigent-trigger v1 {header} -->\n{body}"


TRIGGER_PROMPT = _generated_prompt(FAKE_CONFIG)
SESSION_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "trigger-check-session").hex
AGENT_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "trigger-check-agent").hex
TOOL = "fake_source__list_items"
GITHUB_CONFIG = {"source": "github", "event": "issue", "scope": "owner/repo"}
GITHUB_FP = trigger_config_fingerprint(GITHUB_CONFIG)
GITHUB_PROMPT = _generated_prompt(GITHUB_CONFIG)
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
ACCEPTED_LABEL = trigger_check_accepted_key(DEFAULT_TASK_ID)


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


# The accepted-poll runs _task seeds as window anchors; occurrence runs are
# everything else.
_SEEDED_POLL_RUN_IDS: set[str] = set()


def _seed_accepted_poll(store, task_id: str, at: int) -> None:
    """A delivered poll the runner accepted, recorded as a window anchor."""
    run_id = uuid.uuid4().hex
    store.create_run(run_id, task_id, "succeeded", scheduled_at=at, fired_at=at, finished_at=at)
    _SEEDED_POLL_RUN_IDS.add(run_id)


def _occurrence_runs(store, task_id: str, *, limit: int = 10):
    runs, _ = store.list_runs(scheduled_task_id=task_id, limit=limit)
    return [run for run in runs if run.id not in _SEEDED_POLL_RUN_IDS]


def _delivering_executor(monkeypatch, deps, *, enabled: bool = True):
    """A claimed-run executor whose prompts reach a runner transport that accepts them.

    The real dispatch decides acceptance; only the agent revision lookup (the
    fake agent store has no bundle) is stubbed. Returns the executor and the
    runner's requests.
    """
    from omnigent.server.routes import sessions as route_sessions
    from omnigent.server.routes._sessions import orchestration

    monkeypatch.setattr(fire_mod, "_agent_revision", AsyncMock(return_value=None))
    # The real dispatch decides acceptance, even after a scenario stubbed it.
    monkeypatch.setattr(
        route_sessions,
        "_dispatch_session_event_to_runner",
        orchestration._dispatch_session_event_to_runner_impl,
    )
    requests: list[httpx.Request] = []

    def accept(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(202, json={"queued": True})

    async def dispatch(conv, task):
        async with httpx.AsyncClient(
            base_url="http://runner", transport=httpx.MockTransport(accept)
        ) as runner:
            await fire_mod._send_prompt(deps, conv, runner, task)

    deps.trigger_poll_resolver = _resolver(enabled=enabled)
    return fire_mod.ClaimedRunExecutor(deps, launch_dispatch=dispatch), requests


async def _fire_delivered(monkeypatch, deps, store, task_id: str, *, enabled: bool = True):
    """Claim the task's next occurrence and fire it through the real prompt path.

    Returns the claimed run and the runner's requests.
    """
    from omnigent.server.scheduled.dispatch_scheduler import StartupLease

    executor, requests = _delivering_executor(monkeypatch, deps, enabled=enabled)
    task = store.get(task_id)
    run = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 600,
        host_id=uuid.uuid4().hex,
        lease_seconds=600,
    )
    assert run is not None
    lease = StartupLease(store, run, now=lambda: task.next_run_at, lease_seconds=600)
    await executor.fire(task, lease)
    return run, requests


_build_trigger_check_real = build_trigger_check


def _seed_window_anchor(deps, task) -> None:
    """Give a stateless task the accepted label its last delivered poll implies.

    Production writes it while checks are on; a check that already has state
    (since, seen or accepted) needs nothing, and a task with no recorded poll
    has no anchor to seed.
    """
    if task.last_run_at is None:
        return
    config = parse_trigger_config(task.prompt)
    if config is None or trigger_prompt_certifiable(task.prompt) is not None:
        # Only a prompt the check would certify carries the anchor forward.
        return
    fingerprint = trigger_config_fingerprint(config)
    since_key, seen_key = trigger_check_label_keys(task.id)
    accepted_key = trigger_check_accepted_key(task.id)
    from omnigent.db.db_models import workspace_scope

    conversation_store = deps.conversation_store
    with workspace_scope(task.workspace_id):
        if isinstance(conversation_store, _Conversations):
            labels = conversation_store.labels
            if any(key in labels for key in (since_key, seen_key, accepted_key)):
                return
            labels[accepted_key] = format_accepted(fingerprint, "anchor-seed", task.last_run_at, 0)
            return
        try:
            current = conversation_store.get_conversation(
                task.session_id, label_keys=(since_key, seen_key, accepted_key)
            )
        except Exception:
            return
        if current is None or any(
            key in current.labels for key in (since_key, seen_key, accepted_key)
        ):
            return
        conversation_store.set_labels(
            task.session_id,
            {accepted_key: format_accepted(fingerprint, "anchor-seed", task.last_run_at, 0)},
        )


class _AnchoredCheck:
    """The real check, preceded by the anchor a delivered poll would have left.

    Everything but the call forwards to the real runner, so scheduler tests
    can still reach ``_abandoned`` and ``cancel_abandoned``.
    """

    def __init__(self, runner, deps) -> None:
        self._runner = runner
        self._deps = deps

    async def __call__(self, task, now):
        _seed_window_anchor(self._deps, task)
        return await self._runner(task, now)

    def __getattr__(self, name):
        return getattr(self.__dict__["_runner"], name)

    def abandoned_running(self) -> int:
        # The scheduler looks this up on the check's type, so it is spelled out here.
        return self._runner.abandoned_running()


def anchored_trigger_check(deps, resolver=None, fire_identity=None):
    """The real check with the accepted anchor a delivered poll would have left.

    Scenarios that must observe the absence of acceptance evidence call
    ``_build_trigger_check_real`` instead — the name is the visible choice.
    """
    return _AnchoredCheck(_build_trigger_check_real(deps, resolver, fire_identity), deps)


class _Response:
    """A runner reply, with its wire form carried so a size bound can read it."""

    def __init__(
        self,
        body: dict,
        status_code: int = 200,
        *,
        content: bytes | None = None,
        unparsable: bool = False,
        json_reads: list | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        # A check's reply comes from a runner that cut it down, unless told otherwise.
        self.headers = {TRIGGER_CHECK_PROJECTED_HEADER: "1"} if headers is None else headers
        self._body = body
        # Oversized replies never parse, so their body can be anything.
        self.content = content if content is not None else json.dumps(body).encode()
        self.unparsable = unparsable
        self.json_reads = json_reads if json_reads is not None else []

    def json(self) -> dict:
        self.json_reads.append(self)
        assert not self.unparsable, "this reply must never be parsed"
        return self._body


class _StreamedReply:
    """A reply read as the check reads it: status, then the body in chunks."""

    CHUNK = 64 * 1024

    def __init__(self, response: _Response, reads: list[int]) -> None:
        self.status_code = response.status_code
        self.headers = response.headers
        self._content = response.content
        self._reads = reads

    async def aiter_bytes(self):
        for start in range(0, len(self._content), self.CHUNK):
            chunk = self._content[start : start + self.CHUNK]
            self._reads.append(len(chunk))
            yield chunk


class _Runner:
    """A runner whose ``/mcp/execute`` lists ``schemas`` and answers calls with ``reply``.

    A listing that carries ``harness_tools`` is answered from ``harness_schemas`` when set,
    from ``harness_reply`` when set, and otherwise with the session's own listing, as a
    runner without the harness bridge does. A reply to a check's request carries the
    projection header unless ``projected`` is false, as from a runner that predates it;
    the fake sends its replies whole, so the check is shown reading any projected reply.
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
        reply_content: bytes | None = None,
        reply_unparsable: bool = False,
        projected: bool = True,
    ) -> None:
        self.projected = projected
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
        self.reply_content = reply_content
        self.reply_unparsable = reply_unparsable
        self.calls: list[dict] = []
        # The byte count of every chunk the check read from a streamed reply.
        self.bytes_read: list[int] = []

    @contextlib.asynccontextmanager
    async def stream(self, method: str, path: str, *, json: dict, timeout: float):
        assert method == "POST"
        response = await self.post(path, json=json, timeout=timeout)
        yield _StreamedReply(response, self.bytes_read)

    async def post(self, path: str, *, json: dict, timeout: float) -> _Response:
        assert path == f"/v1/sessions/{self.session_id}/mcp/execute"
        self.calls.append(json)
        self.json_reads = getattr(self, "json_reads", [])
        if self.delay:
            await asyncio.sleep(self.delay)
        headers = (
            {TRIGGER_CHECK_PROJECTED_HEADER: "1"}
            if self.projected and TRIGGER_CHECK_REQUEST_FIELD in json
            else {}
        )
        if json["method"] == "tools/list":
            if "harness_tools" not in json:
                listed = {"schemas": self.schemas, "tool_names": [], "failures": self.failures}
                return _Response({"result": listed}, self.status, headers=headers)
            if self.harness_reply is not None:
                return _Response(self.harness_reply, self.harness_status, headers=headers)
            if self.harness_schemas is None:
                # An older runner ignores the field and answers with its session listing.
                listed = {"schemas": self.schemas, "tool_names": [], "failures": self.failures}
                return _Response({"result": listed}, self.status, headers=headers)
            listed = {
                "schemas": self.harness_schemas,
                "tool_names": [],
                "failures": self.harness_failures,
            }
            return _Response({"result": listed}, self.harness_status, headers=headers)
        return _Response(
            self.reply,
            self.status,
            content=self.reply_content,
            unparsable=self.reply_unparsable,
            json_reads=self.json_reads,
            headers=headers,
        )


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


# The reply fields the fake adapters read; the runner fake sends replies whole anyway.
FAKE_REPLY_FIELDS = {"items": True}


class _FakeAdapter:
    """Plans a call to the ``list_items`` tool and answers ``answer`` for its output."""

    def __init__(self, answer: bool | None) -> None:
        self.answer = answer
        self.since: list = []

    def search_tool_names(self, config):
        return ("list_items",)

    def plan(self, config, tools, since, now):
        self.since.append(since)
        name = find_tool_name(tools, "list_items")
        return (
            None
            if name is None
            else PlannedCall(name, {"since": since.isoformat()}, reply_fields=FAKE_REPLY_FIELDS)
        )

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

    def delete_label(self, conversation_id: str, key: str) -> None:
        self.labels.pop(key, None)

    def set_labels_if(
        self,
        conversation_id: str,
        expected: dict[str, str | None],
        updates: dict[str, str],
        deletes: tuple[str, ...] = (),
    ) -> bool:
        if any(self.labels.get(key) != value for key, value in expected.items()):
            return False
        self.writes.append(updates)
        self.labels.update(updates)
        for key in deletes:
            self.labels.pop(key, None)
        return True


def _deps(
    conversation_store,
    runner_router=None,
    permission_store=None,
    task_store=None,
    host_registry=None,
) -> FireDeps:
    return FireDeps(
        scheduled_task_store=task_store,
        agent_store=Mock(),
        conversation_store=conversation_store,
        permission_store=permission_store,
        host_store=None,
        host_registry=host_registry,
        runner_router=runner_router,
    )


def _connect(monkeypatch: pytest.MonkeyPatch, runner) -> AsyncMock:
    # The check reads a live runner only; it never wakes one.
    lookup = AsyncMock(return_value=runner)
    monkeypatch.setattr(sessions, "_get_runner_client", lookup)
    return lookup


async def _check(store, conversations, task, adapter_answer=False, *, now=NOW):
    register_trigger_check_adapter("fake", _FakeAdapter(adapter_answer))
    return await anchored_trigger_check(_deps(conversations, task_store=store))(task, now)


def _resolver(enabled=True, hook=None, defaults=None) -> TriggerPollResolver:
    """A resolver whose feature flag is ``enabled`` (a bool, or a callable read at each use)."""
    flag = enabled if callable(enabled) else (lambda: enabled)
    return TriggerPollResolver(feature_enabled=flag, defaults=defaults, hook=hook)


async def _check_stored(store, conversations, task_id: str, at: int, enabled=None) -> bool:
    check = anchored_trigger_check(
        _deps(conversations, task_store=store),
        _resolver(enabled if enabled is not None else True),
    )
    return await check(store.get(task_id), at)


def _search(*urls: str) -> str:
    return json.dumps({"total_count": len(urls), "items": [{"html_url": url} for url in urls]})


class _NoRunnerRouter:
    """A runner router with no runner bound to any session."""

    def client_for_session_resources(self, session_id, *, conversation=None):
        raise LookupError(f"no runner bound for session {session_id}")

    client_for_session_control = client_for_session_resources


def _github_search_schema(name: str) -> dict[str, object]:
    return {
        "name": name,
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "perPage": {"type": "number"}},
            "required": ["query"],
        },
    }


def _github_runner(output: str, session_id: str = SESSION_ID) -> _Runner:
    return _Runner(
        session_id=session_id,
        schemas=[_github_search_schema("github__search_issues")],
        reply={"result": {"output": output}},
    )


# Pure helpers


def test_a_check_request_round_trips_within_its_bounds() -> None:
    from omnigent.server.scheduled.trigger_check import (
        TRIGGER_CHECK_MAX_REPLY_DEPTH,
        TRIGGER_CHECK_MAX_REQUEST_TOOLS,
        TriggerCheckRequest,
        parse_trigger_check_request,
        project_reply,
    )

    listing = TriggerCheckRequest("github", tools=("search_issues",))
    call = TriggerCheckRequest("github", reply_fields={"items": {"html_url": True}})
    assert parse_trigger_check_request(listing.to_json()) == listing
    assert parse_trigger_check_request(call.to_json()) == call

    deep: dict = {"leaf": True}
    for _ in range(TRIGGER_CHECK_MAX_REPLY_DEPTH):
        deep = {"nested": deep}
    for invalid in (
        None,
        {"source": "github"},
        {"source": "", "tools": ["search_issues"]},
        {"source": "github", "tools": ["t"] * (TRIGGER_CHECK_MAX_REQUEST_TOOLS + 1)},
        {"source": "github", "reply_fields": {"items": False}},
        {"source": "github", "reply_fields": {}},
        {"source": "github", "reply_fields": deep},
    ):
        assert parse_trigger_check_request(invalid) is None, invalid

    # A selection applies through lists, keeps selected values whole and drops the rest.
    reply = {"total": 2, "items": [{"id": "a", "body": "x"}, {"id": "b"}, "odd"], "extra": 1}
    assert project_reply(reply, {"total": True, "items": {"id": True}}) == {
        "total": 2,
        "items": [{"id": "a"}, {"id": "b"}, "odd"],
    }


def test_the_runner_reply_to_a_call_is_bounded_before_the_server_reads_it(monkeypatch) -> None:
    # The runner decodes and walks only so much of a tool output, and a reply the
    # server would refuse carries no output: the check is inconclusive, never handed a
    # truncated answer that looks complete.
    from omnigent.server.scheduled import trigger_check as module

    fields = {"items": {"id": True}}
    answer = json.dumps({"items": [{"id": "a", "body": "x"}]})
    assert json.loads(module.render_check_output(answer, fields)) == {
        "result": {"output": {"items": [{"id": "a"}]}}
    }
    assert json.loads(module.render_check_output("plain text", fields)) == {
        "result": {"output": "plain text"}
    }
    assert json.loads(module.render_check_output(answer, None)) == {"result": {"output": None}}

    monkeypatch.setattr(module, "TRIGGER_CHECK_MAX_TOOL_OUTPUT_CHARS", len(answer) - 1)
    assert json.loads(module.render_check_output(answer, fields)) == {"result": {"output": None}}
    monkeypatch.undo()

    monkeypatch.setattr(module, "TRIGGER_CHECK_MAX_PROJECTED_VALUES", 2)
    assert json.loads(module.render_check_output(answer, fields)) == {"result": {"output": None}}
    monkeypatch.undo()

    monkeypatch.setattr(module, "TRIGGER_CHECK_RESPONSE_MAX_BYTES", 16)
    assert module.render_check_output(answer, fields) == b'{"result":{"output":null}}'


def test_only_tools_of_a_server_named_for_the_source_serve_it() -> None:
    # A tool's name alone never says which source answers it: a bare name, or the same
    # name on a server named for another source, is not the source's tool.
    tools = [
        {"name": "github__search_issues"},
        {"name": "team-github__search_issues"},
        {"name": "harness_mcp__github__search_issues"},
        {"name": "other__search_issues"},
        {"name": "search_issues"},
        # A tool whose own name holds a separator: its operation cannot be told.
        {"name": "github__archive__search_issues"},
        {"name": "harness_mcp__github__archive__search_issues"},
        {"name": "atlassian__searchJiraIssuesUsingJql"},
        {"name": None},
    ]

    assert [tool["name"] for tool in tools_serving_source(tools, "github")] == [
        "github__search_issues",
        "team-github__search_issues",
        "harness_mcp__github__search_issues",
    ]
    assert [tool["name"] for tool in tools_serving_source(tools, "jira")] == [
        "atlassian__searchJiraIssuesUsingJql"
    ]


def test_parse_trigger_config_reads_the_header_object_only() -> None:
    assert parse_trigger_config(TRIGGER_PROMPT) == {
        **FAKE_CONFIG,
        "fingerprint": trigger_body_fingerprint(FAKE_CONFIG, TRIGGER_BODY),
    }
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


def test_oversized_equal_length_scopes_fingerprint_differently() -> None:
    # Two accepted scopes over the fingerprint bound, with the same length: their
    # content is digested, so they are different triggers — never one identity.
    first = ",".join(f"owner-{n}/repo-{n:04d}" for n in range(190))
    second = first[:-1] + "X"
    assert len(first) == len(second) and len(first) > 2048
    one = trigger_config_fingerprint({"source": "github", "event": "issue", "scope": first})
    two = trigger_config_fingerprint({"source": "github", "event": "issue", "scope": second})
    assert one != two
    assert one == trigger_config_fingerprint(
        {"source": "github", "event": "issue", "scope": first}
    )


def test_query_without_an_anchor_reaches_back_to_the_last_poll() -> None:
    # No valid anchor: the window reaches back to the task's last actual poll, so
    # an empty answer can never certify a gap that went unsearched — however long
    # the deployment's safety net is.
    last_poll = NOW - 2 * 60 * 60  # two hours ago, past the old one-hour default
    assert query_since(None, None, None, NOW, FAKE_FP, last_poll) == (
        datetime.fromtimestamp(last_poll, tz=UTC) - TRIGGER_CHECK_OVERLAP
    )
    # An accepted poll on its own cannot anchor the window either: it proves
    # delivery, not that the backlog was handled.
    assert (
        query_since(
            None,
            None,
            format_accepted(FAKE_FP, "run-1", NOW - 60, 3),
            NOW,
            FAKE_FP,
            last_poll,
        )
        == datetime.fromtimestamp(last_poll, tz=UTC) - TRIGGER_CHECK_OVERLAP
    )
    assert query_since("not a time", None, None, NOW, FAKE_FP, last_poll) == (
        datetime.fromtimestamp(last_poll, tz=UTC) - TRIGGER_CHECK_OVERLAP
    )
    # A naive stored time is unusable, so it does not move the window.
    assert query_since(f"{FAKE_FP} 2030-01-01T12:00:00", None, None, NOW, FAKE_FP, last_poll) == (
        datetime.fromtimestamp(last_poll, tz=UTC) - TRIGGER_CHECK_OVERLAP
    )
    # Without a last poll either there is no trustworthy window: the check must
    # poll instead of certifying anything.
    assert query_since(None, None, None, NOW, FAKE_FP, None) is None


def test_a_valid_seen_time_later_than_the_since_label_starts_the_window() -> None:
    since = datetime.fromtimestamp(NOW - 3000, tz=UTC)
    seen_at = since + timedelta(minutes=30)
    seen_label = format_seen(int(seen_at.timestamp()), [ITEM_A], FAKE_FP)
    # The check found one item and one accepted poll has been counted since.
    accepted = format_accepted(FAKE_FP, "run-1", int(seen_at.timestamp()) + 600, 1)

    # The covered check's time is the anchor: the window moves past it, not past
    # the accepted run that followed it.
    assert query_since(
        format_since(int(since.timestamp()), FAKE_FP), seen_label, accepted, NOW, FAKE_FP, None
    ) == (seen_at - TRIGGER_CHECK_OVERLAP)


def test_a_pending_poll_deficit_keeps_the_searched_bound() -> None:
    since = datetime.fromtimestamp(NOW - 3000, tz=UTC)
    seen_at = since + timedelta(minutes=30)
    # The debt's check searched from the since label less the overlap; a refused
    # fire can advance the task's run time past it, so the bound — not the run
    # time — must hold the window.
    searched_from = int((since - TRIGGER_CHECK_OVERLAP).timestamp())
    # A burst of fifteen items needs two accepted polls; one has been counted.
    seen_label = format_seen(
        int(seen_at.timestamp()),
        [ITEM_A, ITEM_B],
        FAKE_FP,
        polls_needed=2,
        searched_from=searched_from,
    )
    accepted = format_accepted(FAKE_FP, "run-1", int(seen_at.timestamp()) + 600, 1)

    # The deficit is not covered: the seen keys do not count and the window is
    # clamped to the searched bound, whatever the task's run time says.
    late_poll = int((seen_at + timedelta(minutes=20)).timestamp())
    assert query_since(None, seen_label, accepted, NOW, FAKE_FP, late_poll) == (
        since - TRIGGER_CHECK_OVERLAP
    )
    # A debt whose label carries no bound cannot hold a conservative window:
    # there is none, and the caller polls.
    unbounded = format_seen(int(seen_at.timestamp()), [ITEM_A, ITEM_B], FAKE_FP, polls_needed=2)
    assert (
        query_since(
            format_since(int(since.timestamp()), FAKE_FP), unbounded, accepted, NOW, FAKE_FP, None
        )
        is None
    )
    # The second acceptance covers it, and the window moves past the check.
    covered = format_accepted(FAKE_FP, "run-2", int(seen_at.timestamp()) + 1200, 2)
    assert query_since(
        format_since(int(since.timestamp()), FAKE_FP), seen_label, covered, NOW, FAKE_FP, None
    ) == (seen_at - TRIGGER_CHECK_OVERLAP)


def test_another_configurations_acceptance_is_no_evidence() -> None:
    since = datetime.fromtimestamp(NOW - 3000, tz=UTC)
    seen_at = since + timedelta(minutes=30)
    seen_label = format_seen(
        int(seen_at.timestamp()),
        [ITEM_A],
        FAKE_FP,
        searched_from=int((since - TRIGGER_CHECK_OVERLAP).timestamp()),
    )
    # An edited scope's acceptance carries its own fingerprint: none of it
    # counts, so the debt stays uncovered and the window holds the bound.
    accepted = format_accepted("other-fp", "run-1", int(seen_at.timestamp()) + 600, 5)

    assert query_since(
        format_since(int(since.timestamp()), FAKE_FP), seen_label, accepted, NOW, FAKE_FP, None
    ) == (since - TRIGGER_CHECK_OVERLAP)


def test_a_later_since_label_wins_over_an_older_valid_seen_time() -> None:
    seen_at = datetime.fromtimestamp(NOW - 3000, tz=UTC)
    since = seen_at + timedelta(minutes=5)
    seen_label = format_seen(int(seen_at.timestamp()), [ITEM_A], FAKE_FP)
    accepted = format_accepted(FAKE_FP, "run-1", int(seen_at.timestamp()), 1)

    assert query_since(
        format_since(int(since.timestamp()), FAKE_FP),
        seen_label,
        accepted,
        NOW,
        FAKE_FP,
        None,
    ) == (since - TRIGGER_CHECK_OVERLAP)


# Check outcome (fire side)


async def test_a_deployment_adapter_returning_an_oversized_part_declines(
    store, monkeypatch, db_uri: str, caplog
) -> None:
    # The built-in adapters bound their own parts; a deployment adapter that
    # returns an oversized one is bounded centrally before the on-loop
    # combining. The part is oversized by its combined bytes alone — fewer
    # keys than the record bound — so removing the byte guard changes this
    # outcome, not the record guard.
    from omnigent.server.scheduled.trigger_check import TRIGGER_CHECK_MAX_RESULT_BYTES

    conversation_store, conversation_id = _real_conversation(db_uri)
    _connect(monkeypatch, _Runner(session_id=conversation_id))
    task_id = _task(store, session_id=conversation_id).id
    check = anchored_trigger_check(_deps(conversation_store, task_store=store))

    class _Unbounded:
        def search_tool_names(self, config):
            return ("list_items",)

        def plan(self, config, tools, since, now):
            name = find_tool_name(tools, "list_items")
            return (
                None
                if name is None
                else PlannedCall(name, {"since": "x"}, reply_fields=FAKE_REPLY_FIELDS)
            )

        def items(self, output, since, call):
            # Two keys whose combined length is over the part byte bound.
            key = "x" * (TRIGGER_CHECK_MAX_RESULT_BYTES // 2 + 1)
            return CheckResult(
                [f"https://example.test/{key}", f"https://example.test/o{key}"], True
            )

    register_trigger_check_adapter("fake", _Unbounded())
    caplog.set_level(logging.INFO)

    assert await check(store.get(task_id), NOW) is None
    assert _inconclusive_reasons(caplog) == ["result_unknown"]

    saved = conversation_store.get_conversation(
        conversation_id, label_keys=(SINCE_LABEL, SEEN_LABEL)
    ).labels
    assert not any(key.startswith("omnigent.trigger") for key in saved)


async def test_nothing_new_skips_and_advances_the_cursor(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # The real adapter and store decide; only the runner transport is fake.
    conversation_store, conversation_id = _real_conversation(db_uri)
    runner = _github_runner('{"total_count": 0, "items": []}', conversation_id)
    _connect(monkeypatch, runner)
    task = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id)

    assert (
        await anchored_trigger_check(_deps(conversation_store, task_store=store))(task, NOW)
        is True
    )

    since_key, _ = trigger_check_label_keys(task.id)
    saved = conversation_store.get_conversation(conversation_id, label_keys=(since_key,))
    assert saved.labels == {since_key: format_since(NOW, GITHUB_FP)}
    # With no check time stored, the window reaches back to the task's last
    # actual poll, never past an unsearched gap.
    assert [call["method"] for call in runner.calls] == ["tools/list", "tools/call"]
    last_poll = store.get(task.id).last_run_at
    window_start = datetime.fromtimestamp(
        last_poll - int(TRIGGER_CHECK_OVERLAP.total_seconds()), tz=UTC
    )
    expected = window_start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert runner.calls[1]["params"]["arguments"]["query"].endswith(f"created:>={expected}")


# The harness fallback: a check whose session tools serve nothing asks the runner for the
# MCP servers the harness itself is configured with.
HARNESS_TOOL = "harness_mcp__fake_source__list_items"


async def test_session_tools_win_without_asking_the_harness(
    store, monkeypatch, db_uri: str
) -> None:
    conversation_store, conversation_id = _real_conversation(db_uri)
    runner = _Runner(
        session_id=conversation_id, harness_schemas=[{"name": HARNESS_TOOL, "parameters": {}}]
    )
    _connect(monkeypatch, runner)
    register_trigger_check_adapter("fake", _FakeAdapter(False))

    assert (
        await anchored_trigger_check(_deps(conversation_store, task_store=store))(
            _task(store, session_id=conversation_id), NOW
        )
        is True
    )

    assert [call["method"] for call in runner.calls] == ["tools/list", "tools/call"]
    assert all("harness_tools" not in call for call in runner.calls)
    saved = conversation_store.get_conversation(conversation_id, label_keys=(SINCE_LABEL,))
    assert SINCE_LABEL in saved.labels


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
    # Each request names what the runner may send back: the adapter's search tools for
    # a listing, and the reply fields it reads for a call.
    listing = {"source": "fake", "tools": ["list_items"]}
    assert [call[TRIGGER_CHECK_REQUEST_FIELD] for call in runner.calls] == [
        listing,
        listing,
        {"source": "fake", "tools": ["list_items"], "reply_fields": FAKE_REPLY_FIELDS},
    ]
    assert conversations.writes == [{SINCE_LABEL: format_since(NOW, FAKE_FP)}]


async def test_a_long_template_body_still_checks_but_an_oversized_header_does_not(
    store, monkeypatch, db_uri: str
) -> None:
    # Only the opening header is bounded: a small header followed by a
    # realistically long template body still checks, while a header line that
    # reaches past the bound does not.
    conversation_store, conversation_id = _real_conversation(db_uri)
    _connect(monkeypatch, _Runner(session_id=conversation_id))
    long_body = TRIGGER_BODY + "\n" + ("line of template body text\n" * 3000)
    prompt = _generated_prompt(FAKE_CONFIG, long_body)
    task = _task(store, session_id=conversation_id, prompt=prompt)
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    check = anchored_trigger_check(_deps(conversation_store, task_store=store))
    assert parse_trigger_config(task.prompt) is not None
    assert await check(task, NOW) is True

    huge_scope = ",".join(f"owner-{n}/repo-{n}" for n in range(5000))
    header = json.dumps({"source": "fake", "event": "new", "scope": huge_scope})
    oversized = f"<!-- omnigent-trigger v1 {header} -->\n" + long_body
    assert parse_trigger_config(oversized) is None
    assert await check(_task(store, seed="oversized-header", prompt=oversized), NOW) is False

    # A header version with thousands of digits fits the header bound but no
    # integer conversion: it is a version mismatch, never an exception, and the
    # poll is sent.
    enormous_version = "9" * 5000
    assert len(enormous_version) < 8192
    versioned = (
        f"<!-- omnigent-trigger v{enormous_version} "
        f"{json.dumps({'source': 'fake', 'event': 'new'})} -->\n" + TRIGGER_BODY
    )
    assert parse_trigger_config(versioned) == {"source": "fake", "event": "new"}
    assert trigger_prompt_certifiable(versioned) == "prompt_version_unsupported"
    assert await check(_task(store, seed="enormous-version", prompt=versioned), NOW) is None

    # A body longer than the certification bound is never hashed: the check is
    # inconclusive with its own reason and the poll is sent, before any
    # certification work runs.
    from omnigent.server.scheduled.trigger_check import TRIGGER_CERTIFIABLE_BODY_MAX_BYTES

    overlong = TRIGGER_BODY + "\n" + ("line of template body text\n" * 6000)
    assert len(overlong) > TRIGGER_CERTIFIABLE_BODY_MAX_BYTES
    task = _task(
        store,
        session_id=conversation_id,
        seed="oversized-body",
        prompt=_generated_prompt(FAKE_CONFIG, overlong),
    )
    assert parse_trigger_config(task.prompt) is not None
    assert trigger_prompt_certifiable(task.prompt) == "prompt_oversized"
    assert await check(task, NOW) is None


async def test_a_same_named_tool_of_another_source_never_answers_for_the_source(
    store, monkeypatch, github_builtin
) -> None:
    # The session's only search_issues tool belongs to an unrelated server; GitHub is
    # configured only in the harness. The other server's empty answer must not
    # certify GitHub: the check searches the harness's GitHub tool instead.
    runner = _Runner(
        schemas=[_github_search_schema("other__search_issues")],
        harness_schemas=[_github_search_schema("harness_mcp__github__search_issues")],
        reply={"result": {"output": '{"total_count": 0, "items": []}'}},
    )
    _connect(monkeypatch, runner)
    conversations = _Conversations()

    check = anchored_trigger_check(_deps(conversations, task_store=store))
    assert await check(_task(store, prompt=GITHUB_PROMPT), NOW) is True

    assert [call["method"] for call in runner.calls] == ["tools/list", "tools/list", "tools/call"]
    assert runner.calls[1]["harness_tools"] == {"source": "github"}
    assert runner.calls[2]["params"]["name"] == "harness_mcp__github__search_issues"


async def test_an_ambiguous_session_tool_never_falls_back_to_the_harness(
    store, monkeypatch, caplog
) -> None:
    # Two session tools share the search tool's name, so the adapter rightly declines to
    # choose. A usable harness tool answering "nothing new" must not turn that into a skip:
    # the check cannot say which of the two sources the session's own tools represent.
    caplog.set_level(logging.INFO)
    ambiguous = [
        {"name": "fake_one__list_items", "parameters": {}},
        {"name": "fake_two__list_items", "parameters": {}},
    ]
    runner = _Runner(schemas=ambiguous, harness_schemas=[{"name": HARNESS_TOOL, "parameters": {}}])
    _connect(monkeypatch, runner)
    conversations = _Conversations()

    assert await _check(store, conversations, _task(store), adapter_answer=False) is None

    assert [call["method"] for call in runner.calls] == ["tools/list"]
    assert conversations.writes == []
    assert _inconclusive_reasons(caplog) == ["adapter_declined"]


@pytest.mark.parametrize(
    ("runner", "adapter_answer", "reason"),
    [
        pytest.param(_Runner(status=500), False, "http-error", id="http-error"),
        pytest.param(_Runner(), None, "cannot-tell", id="cannot-tell"),
    ],
)
async def test_an_unusable_answer_sends_the_poll_and_keeps_the_cursor(
    store, monkeypatch, runner, adapter_answer, reason
) -> None:
    _connect(monkeypatch, runner)
    conversations = _Conversations()

    assert await _check(store, conversations, _task(store), adapter_answer) is None, reason
    assert conversations.writes == []


@pytest.mark.parametrize(
    ("body", "projected", "expected"),
    [
        pytest.param({"result": {"output": "[]"}}, True, {"output": "[]"}, id="an-answer"),
        pytest.param({"result": {"output": "[]"}}, False, None, id="no-projection-header"),
        pytest.param(
            {"error": {"code": -32000, "message": "boom"}, "result": {"output": "[]"}},
            True,
            None,
            id="jsonrpc-error",
        ),
        pytest.param(
            {"result": {"input_required": {"inputRequests": []}}},
            True,
            None,
            id="input-required",
        ),
        pytest.param({"result": ["not", "a", "mapping"]}, True, None, id="result-not-a-mapping"),
        pytest.param(["not", "an", "object"], True, None, id="not-a-dict"),
    ],
)
async def test_a_reply_that_cannot_be_an_answer_is_refused_before_the_adapter(
    body, projected, expected
) -> None:
    # The refusal guards: a reply without the projection header, an error reply and
    # an input request never reach the adapter, so no fabricated output can turn them
    # into a check answer. A real response envelope, so each case reaches its own
    # guard, and the answering control shows the rest of the envelope passes.
    import httpx

    from omnigent.server.scheduled.fire import _runner_result

    headers = {TRIGGER_CHECK_PROJECTED_HEADER: "1"} if projected else {}

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(body).encode(), headers=headers)

    async with httpx.AsyncClient(
        base_url="http://runner", transport=httpx.MockTransport(answer)
    ) as runner:
        assert await _runner_result(runner, "session-1", {"method": "tools/call"}) == expected


async def test_an_adapter_error_sends_the_poll(store, monkeypatch) -> None:
    _connect(monkeypatch, _Runner())
    conversations = _Conversations()

    class _Broken(_FakeAdapter):
        def plan(self, config, tools, since, now):
            raise RuntimeError("adapter bug")

    register_trigger_check_adapter("fake", _Broken(False))

    assert (
        await anchored_trigger_check(_deps(conversations, task_store=store))(_task(store), NOW)
        is None
    )
    assert conversations.writes == []


@pytest.mark.parametrize(
    "failures",
    [pytest.param({"second-server": "connection refused"}, id="dict")],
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

    assert await _check(store, conversations, _task(store), adapter_answer=False) is None

    assert [call["method"] for call in runner.calls] == ["tools/list"]
    assert conversations.writes == []
    assert _inconclusive_reasons(caplog) == ["tools_unavailable"]
    connect.assert_awaited()


async def test_two_triggers_on_one_manager_keep_separate_check_state(
    store, monkeypatch, db_uri: str
) -> None:
    # Both triggers share the manager session and scope. A's checks must not move B's
    # window; each keeps its own cursor in the shared conversation's labels.
    conversation_store, conversation_id = _real_conversation(db_uri)
    _connect(monkeypatch, _Runner(session_id=conversation_id))
    adapter = _FakeAdapter(False)
    register_trigger_check_adapter("fake", adapter)
    check = anchored_trigger_check(_deps(conversation_store, task_store=store))
    task_a = _task(store, seed="trigger-a", session_id=conversation_id)
    task_b = _task(store, seed="trigger-b", session_id=conversation_id)
    since_a, seen_a = trigger_check_label_keys(task_a.id)
    since_b, seen_b = trigger_check_label_keys(task_b.id)

    assert await check(task_a, NOW) is True
    assert await check(task_b, NOW) is True

    saved = conversation_store.get_conversation(
        conversation_id, label_keys=(since_a, seen_a, since_b, seen_b)
    ).labels
    assert saved == {
        since_a: format_since(NOW, FAKE_FP),
        since_b: format_since(NOW, FAKE_FP),
    }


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
    [run] = _occurrence_runs(store, task.id)
    assert run.scheduled_at == task.next_run_at
    assert store.get(task.id).next_run_at > task.next_run_at


async def test_a_busy_session_wins_over_the_check(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # The real check is eligible — the github adapter is registered and a live
    # runner would answer its search — but a busy session defers its occurrence
    # before the check is even asked, so no run is recorded and no source is read.
    conversation_store, conversation_id = _real_conversation(db_uri)
    runner = _github_runner('{"total_count": 0, "items": []}', conversation_id)
    lookup = _connect(monkeypatch, runner)
    task = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id)
    busy = AsyncMock(return_value=task.next_run_at + 90)
    scheduler, clock = _scheduler(
        store,
        trigger_check=anchored_trigger_check(_deps(conversation_store, task_store=store)),
        busy_until=busy,
    )
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)

    busy.assert_awaited_once()
    lookup.assert_not_awaited()
    assert runner.calls == []
    fire.assert_not_awaited()
    assert _occurrence_runs(store, task.id) == []


async def test_a_pending_check_does_not_hold_up_another_due_task(store, db_uri: str) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    conversation_store, conversation_id = _real_conversation(db_uri)
    gate, entered = asyncio.Event(), asyncio.Event()
    router = _SessionRouter()
    router.bind(conversation_id, _HeldListRunner(gate, entered))
    trigger = _task(store, session_id=conversation_id)
    plain = _task(store, prompt="A plain automation.", last_run_at=None, seed="plain")
    scheduler, clock = _scheduler(
        store,
        trigger_check=anchored_trigger_check(
            _deps(conversation_store, runner_router=router, task_store=store)
        ),
    )
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = max(trigger.next_run_at, plain.next_run_at)

    await scheduler.poll_once()
    await _drain(scheduler)
    await asyncio.wait_for(entered.wait(), timeout=5)

    fire.assert_awaited_once()
    assert fire.await_args.args[0].id == plain.id
    # The trigger's own run row stays unclaimed: its check is still holding.
    assert _occurrence_runs(store, trigger.id) == []
    gate.set()
    await scheduler.stop()


async def test_stop_cancels_a_pending_check(store, monkeypatch, db_uri: str) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    conversation_store, conversation_id = _real_conversation(db_uri)
    gate, entered = asyncio.Event(), asyncio.Event()
    runner = _HeldListRunner(gate, entered, session_id=conversation_id)
    _connect(monkeypatch, runner)
    task = _task(store, session_id=conversation_id)
    scheduler, clock = _scheduler(
        store, trigger_check=anchored_trigger_check(_deps(conversation_store, task_store=store))
    )
    scheduler._on_fire = AsyncMock()
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)
    await asyncio.wait_for(entered.wait(), timeout=5)
    [pending] = [run.check for run in scheduler._trigger_checks.values()]
    await scheduler.stop()

    assert pending.cancelled()
    assert not scheduler._trigger_checks
    # The held listing never answered, so no run was claimed for this occurrence.
    assert _occurrence_runs(store, task.id) == []
    assert runner.entered.is_set()


async def test_no_more_than_the_in_flight_bound_of_checks_run_at_once(store, db_uri: str) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    router = _SessionRouter()
    tasks = []
    for number in range(TRIGGER_CHECK_MAX_IN_FLIGHT + 1):
        conversation_store, conversation_id = _real_conversation(db_uri)
        router.bind(conversation_id, _HeldListRunner(asyncio.Event(), asyncio.Event()))
        tasks.append(_task(store, session_id=conversation_id, seed=f"trigger-{number}"))
    scheduler, clock = _scheduler(
        store,
        trigger_check=anchored_trigger_check(
            _deps(conversation_store, runner_router=router, task_store=store)
        ),
    )
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = max(task.next_run_at for task in tasks)

    await scheduler.poll_once()
    await _drain(scheduler)

    assert len(scheduler._trigger_checks) == TRIGGER_CHECK_MAX_IN_FLIGHT
    # The task over the bound gets its normal run at once: delivered, recorded for
    # its due occurrence, and its schedule advanced.
    fire.assert_awaited_once()
    checked = {key[1] for key in scheduler._trigger_checks}
    [overflow] = [task for task in tasks if task.id not in checked]
    assert fire.await_args.args[0].id == overflow.id
    [run] = _occurrence_runs(store, overflow.id)
    assert run.scheduled_at == overflow.next_run_at
    assert store.get(overflow.id).next_run_at > overflow.next_run_at
    await scheduler.stop()


async def test_a_timed_out_check_still_running_counts_against_the_bound(
    store, monkeypatch, request, db_uri: str
) -> None:
    # A check whose deadline passed while its identity hook still releases the owner
    # keeps running past its outer task. It holds its resources until it finishes, so
    # it still counts: with a bound of one, the next due trigger polls at once instead
    # of starting a second check beside it.
    from omnigent.server.scheduled import dispatch_scheduler

    monkeypatch.setattr(fire_mod, "TRIGGER_CHECK_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(dispatch_scheduler, "TRIGGER_CHECK_MAX_IN_FLIGHT", 1)
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    conversation_store, conversation_id = _real_conversation(db_uri)
    _connect(monkeypatch, _Runner(session_id=conversation_id))
    identity = _HeldIdentity("identity-exit")
    request.addfinalizer(identity.release.set)
    first = _task(store, session_id=conversation_id, seed="held-exit")
    check = anchored_trigger_check(
        _deps(conversation_store, task_store=store), _resolver(True), identity
    )
    scheduler, clock = _scheduler(store, trigger_check=check)
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = first.next_run_at
    try:
        await scheduler.poll_once()
        await _drain(scheduler)
        await _settle_checks(scheduler)
        assert check.abandoned_running() == 1, "the timed-out lifecycle is still running"

        second = _task(store, session_id=conversation_id, seed="next-due")
        clock["now"] = max(clock["now"], second.next_run_at)
        await scheduler.poll_once()
        await _drain(scheduler)

        assert (second.workspace_id, second.id) not in scheduler._trigger_checks
        assert second.id in {call.args[0].id for call in fire.await_args_list}
    finally:
        identity.release.set()
        await scheduler.stop()


# Reported keys: the sequence across sent polls, with the real GitHub adapter.


async def test_reported_items_are_not_reported_again_after_their_poll(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    conversation_store, conversation_id = _real_conversation(db_uri)
    runner = _github_runner(_search(ITEM_A), conversation_id)
    _connect(monkeypatch, runner)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    check = anchored_trigger_check(_deps(conversation_store, task_store=store))

    def labels() -> dict[str, str]:
        return conversation_store.get_conversation(
            conversation_id, label_keys=(SINCE_LABEL, SEEN_LABEL)
        ).labels

    # A is new: the poll is sent, and the seen label records A with this check's time. A new
    # answer never writes the since label, so the window keeps starting at the last sent poll.
    assert await check(store.get(task_id), NOW) is False
    assert SINCE_LABEL not in labels()
    assert parse_seen(labels()[SEEN_LABEL], GITHUB_FP) == (
        datetime.fromtimestamp(NOW, tz=UTC),
        frozenset({item_key_hash(ITEM_A)}),
        1,
        0,
        datetime.fromtimestamp(NOW - 600 - 300, tz=UTC),
    )

    # The poll went out after that check, so A counts as reported: nothing new.
    _record_poll(
        store,
        task_id,
        NOW + 60,
        conversation=conversation_store,
        conversation_id=conversation_id,
    )
    assert await check(store.get(task_id), NOW + 120) is True

    # B appears beside A: the poll is sent, and the seen label now holds A and B.
    runner.reply = {"result": {"output": _search(ITEM_A, ITEM_B)}}
    _record_poll(
        store,
        task_id,
        NOW + 180,
        conversation=conversation_store,
        conversation_id=conversation_id,
    )
    assert await check(store.get(task_id), NOW + 240) is False
    # The state starts from the two acceptances already counted.
    assert parse_seen(labels()[SEEN_LABEL], GITHUB_FP) == (
        datetime.fromtimestamp(NOW + 240, tz=UTC),
        frozenset({item_key_hash(ITEM_A), item_key_hash(ITEM_B)}),
        1,
        2,
        datetime.fromtimestamp(NOW + 120 - 300, tz=UTC),
    )

    # Both were reported by a poll sent after their check: skipped.
    _record_poll(
        store,
        task_id,
        NOW + 300,
        conversation=conversation_store,
        conversation_id=conversation_id,
    )
    assert await check(store.get(task_id), NOW + 360) is True


def test_a_malformed_seen_label_counts_as_empty() -> None:
    accepted = format_accepted(GITHUB_FP, "run-1", NOW, 1)
    for value in [
        "",
        "not a time",
        f"{GITHUB_FP} 2030-01-01T12:00:00+00:00 1 0 nothex",
        f"{GITHUB_FP} 2030-01-01T12:00:00+00:00 no 0 ab",
        f"{GITHUB_FP} 2030-01-01T12:00:00+00:00 0 x ab",
        GITHUB_FP,
        "2030-01-01T12:00:00+00:00",  # an older label without a fingerprint
    ]:
        assert seen_keys(value, accepted, GITHUB_FP) == frozenset(), value
    naive = f"{GITHUB_FP} 2030-01-01T12:00:00"
    assert seen_keys(naive, accepted, GITHUB_FP) == frozenset()  # naive time is malformed
    # Against a valid seen state that a valid acceptance covers, an acceptance
    # that is not a label, or names no count, is no evidence either.
    valid = format_seen(NOW, [ITEM_A], GITHUB_FP)
    assert seen_keys(valid, accepted, GITHUB_FP) == frozenset({item_key_hash(ITEM_A)})
    assert seen_keys(valid, format_accepted(GITHUB_FP, "run-1", NOW, 0), GITHUB_FP) == frozenset()
    assert seen_keys(valid, "run-1 123 4", GITHUB_FP) == frozenset()


def test_seen_keys_count_only_once_their_accepted_polls_are_counted() -> None:
    stored = int(datetime(2030, 1, 1, 12, 0, tzinfo=UTC).timestamp())
    label = format_seen(stored, [ITEM_A], GITHUB_FP)
    assert parse_seen(label, GITHUB_FP)[2] == 1  # one poll handles one item

    # No acceptance recorded yet: the keys stay new.
    assert seen_keys(label, None, GITHUB_FP) == frozenset()
    # One accepted poll since the state was written covers the deficit.
    accepted = format_accepted(GITHUB_FP, "run-1", stored, 1)
    assert seen_keys(label, accepted, GITHUB_FP) == frozenset({item_key_hash(ITEM_A)})
    # Another configuration's acceptance proves nothing here.
    assert (
        seen_keys(label, format_accepted("00000000", "run-1", stored, 1), GITHUB_FP) == frozenset()
    )

    # A fifteen-item burst needs two polls: one is not enough, two are.
    burst = format_seen(
        stored, [f"https://example.test/{n}" for n in range(15)], GITHUB_FP, polls_needed=2
    )
    assert (
        seen_keys(burst, format_accepted(GITHUB_FP, "run-1", stored, 1), GITHUB_FP) == frozenset()
    )
    assert (
        seen_keys(burst, format_accepted(GITHUB_FP, "run-2", stored, 2), GITHUB_FP) != frozenset()
    )


def test_the_seen_label_stays_within_its_cap_and_keeps_the_first_keys() -> None:
    stored = int(datetime(2030, 1, 1, 12, 0, tzinfo=UTC).timestamp())
    keys = [f"https://example.test/items/{n}" for n in range(100)]

    label = format_seen(stored, keys, GITHUB_FP)

    assert len(label) <= LABEL_VALUE_MAX_LEN
    hashes = label.split(" ")[4:]
    assert hashes == [item_key_hash(key) for key in keys[: len(hashes)]]
    assert len(hashes) == seen_label_room(GITHUB_FP)


class _WindowRunner(_Runner):
    """A github runner whose search answers only items the query window really holds.

    The item list carries each item's creation time, and the reply filters by the
    ``created:>=`` bound the check asked for — the way the real source does — and by
    the fake's clock: an item created after ``now`` does not exist yet, so a later
    check is the one that can first return it.
    """

    def __init__(self, items: list[tuple[str, int]], session_id: str, now: int) -> None:
        probe = _github_runner("", session_id)
        super().__init__(schemas=probe.schemas, session_id=session_id)
        self.items = items
        self.now = now
        self._forced_reply: str | None = None

    def force_reply(self, payload: str) -> None:
        """Answer every later search call with a scripted reply, window aside."""
        self._forced_reply = payload

    async def post(self, path: str, *, json: dict, timeout: float) -> _Response:
        if json.get("method") != "tools/call":
            return await super().post(path, json=json, timeout=timeout)
        self.calls.append(json)
        if self._forced_reply is not None:
            return _Response({"result": {"output": self._forced_reply}}, self.status)
        query = json["params"]["arguments"]["query"]
        bound = datetime.fromtimestamp(0, tz=UTC)
        marker = "created:>="
        if marker in query:
            bound = datetime.strptime(query.rsplit(marker, 1)[1], "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=UTC
            )
        present = datetime.fromtimestamp(self.now, tz=UTC)
        kept = [
            {"html_url": url, "created_at": datetime.fromtimestamp(at, tz=UTC).isoformat()}
            for url, at in self.items
            if bound <= datetime.fromtimestamp(at, tz=UTC) <= present
        ]
        return _Response(
            {"result": {"output": _json_dumps({"total_count": len(kept), "items": kept})}},
            self.status,
        )


async def test_an_item_created_during_a_long_run_is_reported_by_the_next_check(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    conversation_store, conversation_id = _real_conversation(db_uri)
    runner = _WindowRunner([(ITEM_A, NOW - 60), (ITEM_B, NOW + 300)], conversation_id, now=NOW)
    _connect(monkeypatch, runner)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    check = anchored_trigger_check(_deps(conversation_store, task_store=store))

    # The check at T finds A — the window reaches an hour back — and sends. B does
    # not exist yet, so only A is returned and recorded as pending one accepted poll.
    assert await check(store.get(task_id), NOW) is False
    saved = conversation_store.get_conversation(
        conversation_id, label_keys=(SINCE_LABEL, SEEN_LABEL)
    ).labels
    _, hashes, polls_needed, _base, _bound = parse_seen(saved[SEEN_LABEL], GITHUB_FP)
    assert hashes == {item_key_hash(ITEM_A)} and polls_needed == 1

    # The run starts at T+60 and only then finishes at T+600: a long run, with its
    # start and end recorded separately, and the end stamped as last_run_at. The
    # runner accepted its prompt, which counts the one poll the state needs.
    run_id = uuid.uuid4().hex
    store.create_run(
        run_id,
        task_id,
        "succeeded",
        scheduled_at=NOW + 60,
        fired_at=NOW + 60,
        finished_at=NOW + 600,
    )
    conversation_store.set_labels(
        conversation_id, {ACCEPTED_LABEL: format_accepted(GITHUB_FP, run_id, NOW + 60, 1)}
    )
    store.update(task_id, last_run_at=NOW + 600)

    # The window starts at the covered check's time less the overlap, so B — created
    # during the run, after that check — is inside it, exists by now, is unseen, and
    # answers "new".
    runner.now = NOW + 700
    assert await check(store.get(task_id), NOW + 700) is False
    query = runner.calls[-1]["params"]["arguments"]["query"]
    window_start = datetime.fromtimestamp(
        NOW - int(TRIGGER_CHECK_OVERLAP.total_seconds()), tz=UTC
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert query.endswith(f"created:>={window_start}")
    # An item indexed a minute after B's creation is still inside that window.
    start = datetime.strptime(query.rsplit("created:>=", 1)[1], "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=UTC
    )
    assert start <= datetime.fromtimestamp(NOW - 180, tz=UTC)


@pytest.mark.parametrize("workspace", [0, 7], ids=["default-workspace", "other-workspace"])
async def test_the_label_read_and_write_round_trip_through_the_real_conversation_store(
    store, monkeypatch, github_builtin, db_uri: str, workspace: int
) -> None:
    import sqlalchemy as sa

    from omnigent.db.utils import get_or_create_engine
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    conversation_store = SqlAlchemyConversationStore(db_uri)
    unrelated = "omnigent.unrelated.large"
    with workspace_scope(workspace):
        conversation = conversation_store.create_conversation(agent_id=AGENT_ID)
        conversation_store.set_labels(conversation.id, {unrelated: "x" * 200})
        task = _task(store, prompt=GITHUB_PROMPT, session_id=conversation.id)
    _connect(monkeypatch, _github_runner('{"total_count": 0, "items": []}', conversation.id))

    # SQL evidence, statements and bind parameters both: the check's label
    # read selects only the projected trigger keys — the unrelated large
    # label is never fetched — and its write inserts only the since label.
    observed: list[tuple[str, object]] = []

    def record(_conn, _cursor, statement, parameters, *_context):
        observed.append((statement, parameters))

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        assert (
            await anchored_trigger_check(_deps(conversation_store, task_store=store))(task, NOW)
            is True
        )
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)

    label_reads = [
        (statement, parameters)
        for statement, parameters in observed
        if "FROM conversation_labels" in statement
        and statement.lstrip().upper().startswith("SELECT")
    ]
    assert label_reads, "the check read its labels from SQL"
    for _statement, parameters in label_reads:
        bound = repr(parameters)
        assert SINCE_LABEL in bound and SEEN_LABEL in bound, (
            "the label read selects the projected trigger keys"
        )
        assert unrelated not in bound, "the unrelated large label is never fetched"
    label_writes = [
        (statement, parameters)
        for statement, parameters in observed
        if "INTO conversation_labels" in statement
    ]
    assert label_writes, "the check wrote its label"
    everything = repr(label_writes)
    assert SINCE_LABEL in everything, "the write inserts the since label"
    assert unrelated not in everything, "the unrelated label is never written"

    with workspace_scope(workspace):
        saved = conversation_store.get_labels(conversation.id, (SINCE_LABEL, unrelated))
    assert saved[SINCE_LABEL] == format_since(NOW, GITHUB_FP)
    assert saved[unrelated] == "x" * 200


def _record_poll(store, task_id: str, at: int, *, conversation=None, conversation_id=None) -> None:
    """Record a poll the runner accepted: a succeeded run counted in the accepted label."""
    run_id = uuid.uuid4().hex
    store.create_run(run_id, task_id, "succeeded", scheduled_at=at, fired_at=at, finished_at=at)
    store.update(task_id, last_run_at=at)
    if conversation is None:
        return
    config = parse_trigger_config(store.get(task_id).prompt)
    assert config is not None
    fingerprint = trigger_config_fingerprint(config)
    accepted_key = trigger_check_accepted_key(task_id)
    prior = parse_accepted(
        (conversation.get_conversation(conversation_id, label_keys=(accepted_key,))).labels.get(
            accepted_key
        ),
        fingerprint,
    )
    count = (prior[2] + 1) if prior is not None else 1
    conversation.set_labels(
        conversation_id or DEFAULT_TASK_ID,
        {accepted_key: format_accepted(fingerprint, run_id, at, count)},
    )


def _real_conversation(db_uri: str) -> tuple[object, str]:
    """A real conversation store with one manager conversation for a task's session."""
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    conversation_store = SqlAlchemyConversationStore(db_uri)
    with workspace_scope(current_workspace_id()):
        conversation = conversation_store.create_conversation(agent_id=AGENT_ID)
    return conversation_store, conversation.id


def _review_runner(*items: dict) -> _Runner:
    return _github_runner(json.dumps({"total_count": len(items), "items": list(items)}))


async def test_a_failed_dispatch_does_not_make_seen_keys_count(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # The refused-delivery sequence: the last poll went out ten minutes ago; X arrived
    # after it; the check finds X and records it; the fire's dispatch fails
    # before the runner accepts the prompt, which still stamps last_run_at
    # later than X. The next check's window is clamped to the bound the finding
    # search covered, so its query still includes X, and the outstanding debt
    # keeps the poll going: an empty answer never skips.
    conversation_store, conversation_id = _real_conversation(db_uri)
    arrived = NOW - 480  # X exists before the finding check, after the last poll
    runner = _WindowRunner([(ITEM_A, arrived)], conversation_id, now=NOW)
    _connect(monkeypatch, runner)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    check = anchored_trigger_check(_deps(conversation_store, task_store=store))

    assert await check(store.get(task_id), NOW) is False
    # The failed dispatch records a failed run and stamps the task's run time —
    # past X, which a window anchored there would drop.
    store.create_run(
        uuid.uuid4().hex,
        task_id,
        "failed",
        scheduled_at=NOW + 30,
        fired_at=NOW + 30,
        finished_at=NOW + 60,
        error="runner disconnected",
    )
    store.update(task_id, last_run_at=NOW + 60)

    runner.now = NOW + 120
    calls_before = len(runner.calls)
    assert await check(store.get(task_id), NOW + 120) is False

    # The outstanding debt answers without a search, and the window the state keeps
    # is the finding search's bound, not the failed fire's later stamp, so X stays in it.
    assert len(runner.calls) == calls_before, "debt sends the poll without searching"

    # The check re-answered "new", keeping X recorded and the window unmoved.
    saved = conversation_store.get_conversation(
        conversation_id, label_keys=(SINCE_LABEL, SEEN_LABEL)
    )
    _, hashes, _polls, _base, bound = parse_seen(saved.labels[SEEN_LABEL], GITHUB_FP)
    assert hashes == {item_key_hash(ITEM_A)}
    assert bound <= datetime.fromtimestamp(arrived, tz=UTC)
    assert SINCE_LABEL not in saved.labels


async def test_a_runner_refusing_the_prompt_does_not_make_seen_keys_count(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # The check finds A and records it; the fire's dispatch returns with the
    # runner having refused the prompt (accepted=False), which records a
    # succeeded run like any refused delivery. The next check, with the same
    # complete result, answers "new" and the poll is sent — a run that
    # delivered nothing never validates keys, because only an accepted
    # dispatch counts.
    from omnigent.server.routes import sessions as route_sessions

    conversation_store, conversation_id = _real_conversation(db_uri)
    runner = _github_runner(_search(ITEM_A), conversation_id)
    _connect(monkeypatch, runner)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    check = anchored_trigger_check(_deps(conversation_store, task_store=store))
    task = store.get(task_id)

    assert await check(task, NOW) is False

    # The real fire path, with the runner handing the prompt back untaken.
    refused = route_sessions._SessionEventDispatchResult(
        item_id=None, pending_id=None, accepted=False
    )
    monkeypatch.setattr(
        route_sessions, "_dispatch_session_event_to_runner", AsyncMock(return_value=refused)
    )
    monkeypatch.setattr(route_sessions, "_ensure_runner_session_initialized", AsyncMock())
    monkeypatch.setattr(fire_mod, "_agent_revision", AsyncMock(return_value=None))
    monkeypatch.setattr(fire_mod, "_check_timer_wake", AsyncMock())
    monkeypatch.setattr(
        route_sessions,
        "ensure_runner_connected",
        AsyncMock(side_effect=lambda **kwargs: (object(), kwargs["conv"])),
    )
    from omnigent.server.scheduled.dispatch_scheduler import StartupLease

    task = store.get(task_id)
    run = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 600,
        host_id=uuid.uuid4().hex,
        lease_seconds=600,
    )
    assert run is not None
    lease = StartupLease(store, run, now=lambda: task.next_run_at, lease_seconds=600)
    fire_deps = _deps(conversation_store, task_store=store)
    fire_deps.trigger_poll_resolver = _resolver(enabled=True)
    executor = fire_mod.ClaimedRunExecutor(fire_deps)
    # The executor's fire builds its own recorder; only the dispatch path is
    # replaced above, so the refused prompt lands as a succeeded run row —
    # its delivery was refused, not its launch failed.
    await executor.fire(task, lease)

    [refused_run] = _occurrence_runs(store, task_id)
    assert refused_run.status == "succeeded"
    # And the refused run never counted as an acceptance: the label still
    # names only the seeded anchor, with its count unchanged.
    saved_after = conversation_store.get_conversation(
        conversation_id, label_keys=(ACCEPTED_LABEL,)
    ).labels
    seeded = parse_accepted(saved_after.get(ACCEPTED_LABEL), GITHUB_FP)
    assert seeded is not None and seeded[0] == "anchor-seed" and seeded[2] == 0

    # The same complete result still answers "new": the poll is sent.
    assert await check(store.get(task_id), NOW + 120) is False

    saved = conversation_store.get_conversation(
        conversation_id, label_keys=(SINCE_LABEL, SEEN_LABEL)
    )
    _, hashes, _polls, _base, _bound = parse_seen(saved.labels[SEEN_LABEL], GITHUB_FP)
    assert hashes == {item_key_hash(ITEM_A)}
    assert SINCE_LABEL not in saved.labels


async def test_a_review_request_is_new_again_after_its_update_time_changes(
    store, monkeypatch, github_builtin
) -> None:
    review_config = {"source": "github", "event": "review", "scope": "owner/repo"}
    prompt = _generated_prompt(review_config)
    task_id = _task(store, prompt=prompt).id
    conversations = _Conversations()
    first = {"html_url": ITEM_A, "updated_at": "2030-01-01T12:00:00Z"}
    runner = _review_runner(first)
    _connect(monkeypatch, runner)

    # The request is new: the poll is sent and records the item's update time.
    assert await _check_stored(store, conversations, task_id, NOW) is False
    _record_poll(store, task_id, NOW + 60, conversation=conversations)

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
    _record_poll(store, task_id, NOW + 180, conversation=conversations)
    assert await _check_stored(store, conversations, task_id, NOW + 240) is False


async def test_an_offline_runner_logs_one_reason_and_sends(
    store, caplog, github_builtin, db_uri: str
) -> None:
    # Real routing with no runner bound: the check touches the router, not a patched
    # routing decision, and the poll is sent for exactly one reason.
    caplog.set_level(logging.INFO)
    conversation_store, conversation_id = _real_conversation(db_uri)
    deps = _deps(conversation_store, runner_router=_NoRunnerRouter(), task_store=store)

    assert (
        await anchored_trigger_check(deps)(
            _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id), NOW
        )
        is None
    )

    saved = conversation_store.get_conversation(conversation_id, label_keys=None)
    # The check wrote nothing: only the pre-seeded accepted anchor remains, the
    # accepted poll that made the check eligible to reach the runner at all.
    written = [
        key
        for key, value in saved.labels.items()
        if not (key.startswith("omnigent.trigger_check.accepted.") and "anchor-seed" in value)
    ]
    assert not any(key.startswith("omnigent.trigger") for key in written)
    assert _inconclusive_reasons(caplog) == ["no_runner"]


class _DirectRunnerRouter:
    """A router that hands out one runner client, as a connected runner would."""

    def __init__(self, runner) -> None:
        self._runner = runner

    def client_for_session_resources(self, session_id, *, conversation=None):
        return SimpleNamespace(client=self._runner)

    client_for_session_control = client_for_session_resources


async def test_the_runner_is_read_without_being_woken(store, monkeypatch) -> None:
    # The host wake boundary, observed at every door the check could reach:
    # the session wake ladder, the host-runner launch, and the host registry's
    # launch entry points all refuse.
    from omnigent.server.routes._sessions import orchestration

    def no_wake(**_kwargs):
        raise AssertionError("the check must not wake a runner")

    monkeypatch.setattr(sessions, "ensure_runner_connected", no_wake)
    monkeypatch.setattr(orchestration, "_launch_runner_on_host", no_wake)

    class _NoWakeRegistry:
        def __getattr__(self, name):
            if name.startswith("launch") or "wake" in name:
                raise AssertionError(f"the check must not wake a runner via {name}")
            raise AttributeError(name)

    register_trigger_check_adapter("fake", _FakeAdapter(False))
    conversations = _Conversations()
    deps = _deps(
        conversations,
        runner_router=_DirectRunnerRouter(_Runner()),
        task_store=store,
        host_registry=_NoWakeRegistry(),
    )

    # An available runner is read through the router, and the check never wakes
    # one: it even completes its answer here.
    assert await anchored_trigger_check(deps)(_task(store), NOW) is True


@pytest.mark.parametrize(
    "check",
    [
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
    [run] = _occurrence_runs(store, task.id)
    assert run.scheduled_at == task.next_run_at
    assert store.get(task.id).next_run_at > task.next_run_at


async def test_a_poll_is_sent_when_its_check_reports_new_items(
    store, monkeypatch, db_uri: str
) -> None:
    # The real check answers "new" through a real adapter response, so this occurrence
    # is claimed for its poll.
    register_trigger_check_adapter("fake", _FakeAdapter(True))
    conversation_store, conversation_id = _real_conversation(db_uri)
    _connect(monkeypatch, _Runner(session_id=conversation_id))
    task = _task(store, session_id=conversation_id)
    scheduler, clock = _scheduler(
        store, trigger_check=anchored_trigger_check(_deps(conversation_store, task_store=store))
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
    [run] = _occurrence_runs(store, task.id)
    assert run.scheduled_at == task.next_run_at


async def test_cancelling_the_caller_of_a_check_cancels_the_check(
    store, monkeypatch, github_builtin
) -> None:
    # The check answers, then its identity exit ignores cancellation, so the lifecycle child is
    # still running when the caller is cancelled. The child is then tracked, and it finishes
    # once the exit is released.
    identity = _HeldIdentity("identity-exit")
    _connect(monkeypatch, _Runner())
    check = anchored_trigger_check(
        _deps(_Conversations(), task_store=store), _resolver(True), identity
    )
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
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    conversation_store, conversation_id = _real_conversation(db_uri)
    task = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id)
    runner = _github_runner('{"total_count": 0, "items": []}', conversation_id)
    _connect(monkeypatch, runner)
    scheduler, clock = _scheduler(
        store, trigger_check=anchored_trigger_check(_deps(conversation_store, task_store=store))
    )
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    # The first due poll starts the check and defers the poll: no run, nothing sent yet.
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_not_awaited()
    assert _occurrence_runs(store, task.id) == []
    await _settle_checks(scheduler)

    # The next due poll reads the empty answer and skips, with no run row.
    await scheduler.poll_once()
    await _drain(scheduler)

    fire.assert_not_awaited()
    assert _occurrence_runs(store, task.id) == []
    assert store.get(task.id).next_run_at == task.next_run_at + 120
    query = runner.calls[1]["params"]["arguments"]["query"]
    assert query.startswith("repo:owner/repo is:issue created:>=")
    # The skip's cursor survives in the real store.
    saved = conversation_store.get_conversation(conversation_id, label_keys=(SINCE_LABEL,))
    assert SINCE_LABEL in saved.labels


# Trigger polling settings: defaults, the deployment hook, server defaults, clamps, and
# enablement decided per trigger.

_ANY_TASK = SimpleNamespace(id="any-task")


def test_server_defaults_apply_when_the_hook_is_silent() -> None:
    # Without server defaults, the built-in defaults keep main's behaviour.
    assert _resolver(True).resolve(_ANY_TASK, NOW) == ResolvedTriggerPoll(
        True, TRIGGER_CHECK_MAX_SKIP_SECONDS, 0
    )
    defaults = TriggerPollSettings(check_max_skip_seconds=900, check_seconds=45)

    resolved = _resolver(False, defaults=defaults).resolve(_ANY_TASK, NOW)

    # With the flag off the hook is never called and every field is inert.
    assert resolved == ResolvedTriggerPoll(False, TRIGGER_CHECK_MAX_SKIP_SECONDS, 0)


def test_a_hook_value_overrides_the_server_default() -> None:
    def hook(task):
        return TriggerPollSettings(check_enabled=True, check_seconds=60)

    defaults = TriggerPollSettings(check_enabled=False, check_seconds=45)

    resolved = _resolver(True, hook=hook, defaults=defaults).resolve(_ANY_TASK, NOW)

    assert resolved == ResolvedTriggerPoll(True, TRIGGER_CHECK_MAX_SKIP_SECONDS, 60)


@pytest.mark.parametrize(
    ("supplied", "expected"),
    [
        pytest.param(TriggerPollSettings(check_seconds=5), (True, 3600, 30), id="cadence-raised"),
        pytest.param(
            TriggerPollSettings(check_seconds=99999), (True, 3600, 600), id="cadence-capped"
        ),
        pytest.param(
            TriggerPollSettings(check_max_skip_seconds=10), (True, 300, 0), id="skip-raised"
        ),
        pytest.param(
            TriggerPollSettings(check_max_skip_seconds=10**6),
            (True, 86400, 0),
            id="skip-capped",
        ),
        pytest.param(
            TriggerPollSettings(check_seconds="60"), (True, 3600, 0), id="wrong-type-is-unset"
        ),
    ],
)
def test_the_bounds_hold_whatever_the_source(supplied, expected) -> None:
    resolved = _resolver(True, hook=lambda _task: supplied).resolve(_ANY_TASK, NOW)

    assert (
        resolved.check_enabled,
        resolved.check_max_skip_seconds,
        resolved.check_seconds,
    ) == expected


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
    [run] = _occurrence_runs(store, task.id)
    assert run.scheduled_at == task.next_run_at
    assert store.get(task.id).next_run_at > task.next_run_at


async def test_the_flag_off_keeps_main_poll_cadence(store) -> None:
    # With the flag off the hook is never called and the cadence is main's:
    # a normal poll sets the next due time a base interval later.
    calls: list = []

    def hook(task):
        calls.append(task.id)
        return TriggerPollSettings(check_seconds=30)

    task = _task(store, last_run_at=None)
    scheduler, clock = _scheduler(store, trigger_check=AsyncMock(), enabled=False, hook=hook)
    scheduler._on_fire = AsyncMock()
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)

    assert calls == [], "the hook is never called with the flag off"
    assert store.get(task.id).next_run_at == task.next_run_at + 120


async def test_the_hook_sets_the_check_cadence_after_a_skipped_check(store) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    task = _task(store)
    scheduler, clock = _scheduler(
        store,
        trigger_check=AsyncMock(return_value=True),
        hook=lambda _task: TriggerPollSettings(check_seconds=30),
    )
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)
    await _settle_checks(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)

    # The skipped occurrence delivers nothing and records no run; the next due
    # time is one check cadence later, not the base interval.
    fire.assert_not_awaited()
    assert _occurrence_runs(store, task.id) == []
    assert store.get(task.id).next_run_at == task.next_run_at + 30


class _SessionRouter:
    """A router with one runner per session, as separate connected runners would be."""

    def __init__(self) -> None:
        self._runners: dict[str, object] = {}

    def bind(self, session_id: str, runner) -> None:
        self._runners[session_id] = runner

    def client_for_session_resources(self, session_id, *, conversation=None):
        return SimpleNamespace(client=self._runners[session_id])

    client_for_session_control = client_for_session_resources


class _GatedRunnerRouter:
    """A router that hands out its client only once the gate opens, in a worker thread."""

    def __init__(self, runner, gate: threading.Event, entered: threading.Event) -> None:
        self._runner = runner
        self._gate = gate
        self._entered = entered

    def client_for_session_resources(self, session_id, *, conversation=None):
        self._entered.set()
        self._gate.wait()
        return SimpleNamespace(client=self._runner)

    client_for_session_control = client_for_session_resources


async def test_disabling_the_feature_stops_a_check_before_its_call_and_writes(store) -> None:
    runner = _Runner()
    gate, looked_up = threading.Event(), threading.Event()
    router = _GatedRunnerRouter(runner, gate, looked_up)
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    enabled = {"on": True}
    conversations = _Conversations()
    task_id = _task(store).id

    pending = asyncio.create_task(
        anchored_trigger_check(
            _deps(conversations, runner_router=router, task_store=store),
            _resolver(enabled=lambda: enabled["on"]),
        )(store.get(task_id), NOW)
    )
    await asyncio.wait_for(asyncio.to_thread(looked_up.wait), timeout=5)
    enabled["on"] = False
    gate.set()

    assert await pending is None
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
        anchored_trigger_check(_deps(conversations, task_store=store), resolver)(
            store.get(task_id), NOW
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=5)
    enabled["on"] = False
    gate.set()

    assert await pending is None
    assert not any(call["method"] == "tools/call" for call in runner.calls)
    assert conversations.writes == []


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
        # The poll cannot handle them all, so the state records the deficit: every
        # key is held, with as many accepted polls as covering them needs. Until
        # those are counted, an identical check still answers "new".
        state = parse_seen(conversations.labels[SEEN_LABEL], GITHUB_FP)
        assert state is not None
        _, hashes, polls_needed, _base, _bound = state
        assert len(hashes) == unseen
        assert polls_needed == -(-unseen // TRIGGER_CHECK_MAX_HANDLED_PER_POLL)
        store.update(task_id, last_run_at=NOW + 60)
        assert await _check_stored(store, conversations, task_id, NOW + 120) is False


# Authorization: a check acts with the owner's authority, and refuses what a fire refuses.


class _Permissions:
    """The permission store's reads a continued fire makes: the owner, access, grants."""

    def __init__(
        self,
        *,
        owner_exists: bool = True,
        grants: list[SimpleNamespace] | None = None,
    ) -> None:
        self.owner = SimpleNamespace(account_generation=None) if owner_exists else None
        self._grants = grants if grants is not None else []
        self.grant_lookups: list[str] = []
        self.user_lookups: list[str] = []
        self.access_checks: list[tuple[str, str, str]] = []

    def get_user(self, user_id):
        self.user_lookups.append(user_id)
        return self.owner

    def check_access(self, user_id, conversation_id, level):
        self.access_checks.append((user_id, conversation_id, level))
        return True

    def list_for_session(self, conversation_id, *, limit=100, after_user_id=None):
        """The grants the labels-trust gate reads: an owner-only session by default."""
        self.grant_lookups.append(conversation_id)
        return self._grants, None


class _RevokedIdentity:
    """A fire identity whose owner can no longer be acted for."""

    def __call__(self, task):
        return self

    async def __aenter__(self):
        raise FireIdentityRevoked("the owner can no longer be acted for")

    async def __aexit__(self, *exc_info):
        return False


async def _check_as_owner(store, monkeypatch, permissions, *, fire_identity=None, app_state=None):
    runner = _github_runner('{"total_count": 0, "items": []}')
    lookup = _connect(monkeypatch, runner)
    register_builtin_trigger_check_adapters()
    task = _task(store, prompt=GITHUB_PROMPT, user_id="owner-1")
    conversations = _Conversations()
    deps = _deps(conversations, permission_store=permissions, task_store=store)
    if app_state is not None:
        object.__setattr__(deps, "app_state", app_state)
    resolver = _resolver(True)
    result = await anchored_trigger_check(deps, resolver, fire_identity)(task, NOW)
    return result, runner, lookup, conversations


async def test_an_owner_whose_automations_gate_is_off_is_refused_before_any_runner_call(
    store, monkeypatch, github_builtin, caplog
) -> None:
    # The gate a fire reads right after the owner registration: with it off, the check
    # never reaches the conversation, the runner or the source, and the fire records
    # the refusal itself.
    caplog.set_level(logging.INFO)
    result, runner, lookup, conversations = await _check_as_owner(
        store, monkeypatch, _Permissions(), app_state=SimpleNamespace(automations=False)
    )

    assert result is None
    lookup.assert_not_awaited()
    assert runner.calls == []
    assert conversations.writes == []
    assert _inconclusive_reasons(caplog) == ["not_authorized"]


async def test_a_revoked_owner_registration_is_refused_before_any_runner_call(
    store, monkeypatch, github_builtin
) -> None:
    result, runner, lookup, conversations = await _check_as_owner(
        store, monkeypatch, _Permissions(owner_exists=False)
    )

    assert result is None
    lookup.assert_not_awaited()
    assert runner.calls == []
    assert conversations.writes == []


async def test_a_lost_manager_session_ownership_is_refused_before_any_runner_call(
    store, monkeypatch, github_builtin, db_uri: str, caplog
) -> None:
    # Real permission state: while the owner holds the manager session the
    # check reaches the runner; once that grant is revoked, the same check is
    # refused before any runner call.
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    caplog.set_level(logging.INFO, logger="omnigent.server.scheduled.fire")
    conversation_store, conversation_id = _real_conversation(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("owner-1")
    permissions.grant("owner-1", conversation_id, LEVEL_OWNER)
    runner = _github_runner('{"total_count": 0, "items": []}', conversation_id)
    lookup = _connect(monkeypatch, runner)
    task_id = _task(store, prompt=GITHUB_PROMPT, user_id="owner-1", session_id=conversation_id).id
    check = anchored_trigger_check(
        _deps(conversation_store, permission_store=permissions, task_store=store)
    )

    assert await check(store.get(task_id), NOW) is True, "the owner's check runs"
    lookup.assert_awaited()
    calls = len(runner.calls)
    lookup.reset_mock()

    permissions.revoke("owner-1", conversation_id)
    assert await check(store.get(task_id), NOW + 60) is None
    lookup.assert_not_awaited()
    assert len(runner.calls) == calls, "no runner call once ownership is gone"
    assert "not_authorized" in _inconclusive_reasons(caplog)


async def test_a_revoked_fire_identity_is_refused_before_any_runner_call(
    store, monkeypatch, github_builtin
) -> None:
    result, runner, lookup, conversations = await _check_as_owner(
        store, monkeypatch, _Permissions(), fire_identity=_RevokedIdentity()
    )

    assert result is None
    lookup.assert_not_awaited()
    assert runner.calls == []
    assert conversations.writes == []


# Changes to a trigger while its check is pending: the answer is never read for the new state.


@pytest.mark.parametrize(
    "change",
    [
        "scope-edited",
        "session-rebound",
        "version-unsupported",
        "enormous-version",
        "body-edited",
        "fingerprint-missing",
    ],
)
async def test_a_pending_check_is_never_read_for_a_changed_trigger(
    store, monkeypatch, no_adapters, change, caplog
) -> None:
    caplog.set_level(logging.INFO, logger="omnigent.server.scheduled.dispatch_scheduler")
    release = asyncio.Event()
    calls: list[str] = []

    async def held(task, now):
        calls.append(task.session_id)
        await release.wait()
        return True  # "nothing new" for the trigger as it was when the check started

    register_trigger_check_adapter("fake", _FakeAdapter(False))
    task = _task(store)
    scheduler, clock = _scheduler(store, trigger_check=held)
    fired: list[str] = []

    async def fire(delivered_task, lease):
        # A real delivery: the run finishes, so later occurrences can fire too.
        fired.append(delivered_task.id)
        await lease.finish("succeeded", conversation_id=delivered_task.session_id)

    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    expected_reason = None
    if change == "scope-edited":
        store.update(
            task.id,
            prompt=_generated_prompt({**FAKE_CONFIG, "scope": "new"}),
        )
        expected_second = SESSION_ID
    elif change == "version-unsupported":
        # A header version this code does not read: the form's newer release.
        store.update(task.id, prompt=TRIGGER_PROMPT.replace("v1 ", "v2 ", 1))
        expected_second = SESSION_ID
        expected_reason = "prompt_version_unsupported"
    elif change == "enormous-version":
        # A header version with thousands of digits: no unbounded integer
        # conversion, just a version this code does not read.
        store.update(task.id, prompt=TRIGGER_PROMPT.replace("v1 ", "v" + "9" * 5000 + " ", 1))
        expected_second = SESSION_ID
        expected_reason = "prompt_version_unsupported"
    elif change == "body-edited":
        # The body edited as free text: the stored fingerprint no longer matches.
        store.update(task.id, prompt=TRIGGER_PROMPT + "\nhand-edited")
        expected_second = SESSION_ID
        expected_reason = "prompt_edited"
    elif change == "fingerprint-missing":
        # A header without the form's fingerprint: nothing to verify against.
        header = json.dumps(FAKE_CONFIG, separators=(",", ":"))
        store.update(task.id, prompt=f"<!-- omnigent-trigger v1 {header} -->\n" + TRIGGER_BODY)
        expected_second = SESSION_ID
        expected_reason = "prompt_unverifiable"
    else:
        expected_second = uuid.uuid5(uuid.NAMESPACE_DNS, "rebound-session").hex
        store.update(task.id, session_id=expected_second)
    release.set()
    await _settle_checks(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)

    if expected_reason is None:
        # A certifiable change discards the pending answer and re-checks; no
        # occurrence is lost, so nothing fires while the check is pending.
        assert fired == []
        assert calls == [SESSION_ID, expected_second]
        assert store.get(task.id).next_run_at == task.next_run_at
    else:
        # An uncertifiable prompt polls at once, for its own reason: the pending
        # answer is discarded, no second check starts, and the due occurrence fires.
        reasons = [
            record.attributes["reason"]
            for record in caplog.records
            if getattr(record, "event_name", None) == "scheduled_trigger_check_inconclusive"
        ]
        assert expected_reason in reasons
        assert len(fired) == 1
        assert calls == [SESSION_ID]
        # Through the following passes the trigger polls at its normal cadence:
        # no new check starts, and every due occurrence fires.
        checks_before = len(calls)
        for _ in range(2):
            task = store.get(task.id)
            clock["now"] = task.next_run_at + 1
            await scheduler.poll_once()
            await _drain(scheduler)
        assert len(calls) == checks_before, "no new check starts for an uncertifiable prompt"
        assert len(fired) == 3, "every due occurrence polls normally"
    await scheduler.stop()

    if expected_reason is not None:
        # A real check on the uncertifiable prompt answers nothing: it polls
        # normally, with the reason logged, and never reaches the runner or
        # the conversation's state.
        conversations = _Conversations()
        _connect(monkeypatch, _Runner(session_id=SESSION_ID))
        edited = store.get(task.id)
        assert (
            await anchored_trigger_check(_deps(conversations, task_store=store))(edited, NOW)
            is None
        )
        assert conversations.labels == {}

        # Through the following scheduler passes the uncertifiable prompt polls
        # at once: no new check starts, and each due occurrence fires normally.
    if change == "scope-edited":
        # The edit must also defeat a persisted, completed old-scope acceptance:
        # an old-scope run the runner accepted is no evidence and no anchor for
        # the new scope, so its search starts from the last actual poll and an
        # old unhandled item is still found. The old and new scopes are both
        # oversized and equal in length, so only their digested content
        # distinguishes them.
        conversations = _Conversations()
        first = ",".join(f"owner-{n}/repo-{n:04d}" for n in range(190))
        second = first[:-1] + "X"
        assert len(first) == len(second) and len(first) > 2048
        old_fp = trigger_config_fingerprint({**FAKE_CONFIG, "scope": first})
        new_prompt = _generated_prompt({**FAKE_CONFIG, "scope": second})
        store.update(task.id, prompt=new_prompt)
        new_fp = trigger_config_fingerprint(parse_trigger_config(store.get(task.id).prompt))
        assert new_fp != old_fp
        run_id = uuid.uuid4().hex
        store.create_run(
            run_id,
            task.id,
            "succeeded",
            scheduled_at=NOW - 600,
            fired_at=NOW - 600,
            finished_at=NOW - 120,
        )
        since_key, seen_key = trigger_check_label_keys(task.id)
        conversations.labels.update(
            {
                since_key: format_since(NOW - 600, old_fp),
                seen_key: format_seen(NOW - 600, ["old-item"], old_fp),
                trigger_check_accepted_key(task.id): format_accepted(old_fp, run_id, NOW - 600, 1),
            }
        )
        adapter = _FakeAdapter(True)  # the old item is still there, unhandled
        no_adapters["fake"] = adapter
        _connect(monkeypatch, _Runner(session_id=SESSION_ID))
        store.update(task.id, last_run_at=NOW - 60)
        edited = store.get(task.id)
        result = await anchored_trigger_check(_deps(conversations, task_store=store))(edited, NOW)
        assert result is None  # no trustworthy window: the poll goes out
        # The old-scope acceptance is not evidence for the new scope — its
        # fingerprint does not match — so the check has no window at all: no
        # search runs, and the old unhandled item is left for the poll the
        # check sends, never silently covered by an empty answer over a
        # shorter window.
        assert adapter.since == []


# A trigger's check is cancelled when it is disabled, through the feature flag or the hook.


@pytest.mark.parametrize("via", ["feature-flag", "hook"])
async def test_a_disabled_trigger_cancels_its_pending_check(
    store, monkeypatch, db_uri: str, via: str
) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    conversation_store, conversation_id = _real_conversation(db_uri)
    gate = asyncio.Event()
    runner = _HeldListRunner(gate, asyncio.Event(), session_id=conversation_id)
    _connect(monkeypatch, runner)
    enabled = {"on": True}
    task = _task(store, session_id=conversation_id)
    check = anchored_trigger_check(_deps(conversation_store, task_store=store))
    if via == "feature-flag":
        scheduler, clock = _scheduler(store, trigger_check=check, enabled=lambda: enabled["on"])
    else:
        scheduler, clock = _scheduler(
            store,
            trigger_check=check,
            hook=lambda _task: TriggerPollSettings(check_enabled=enabled["on"]),
        )
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = task.next_run_at

    await scheduler.poll_once()
    await _drain(scheduler)
    [pending] = [run.check for run in scheduler._trigger_checks.values()]
    enabled["on"] = False
    await scheduler.poll_once()
    await _drain(scheduler)

    assert pending.cancelled()
    assert not scheduler._trigger_checks
    # The cancelled check's occurrence is claimed by the fallback poll.
    [run] = _occurrence_runs(store, task.id)
    assert run.scheduled_at == task.next_run_at
    assert store.get(task.id).next_run_at > task.next_run_at
    await scheduler.stop()


# A check that is cancelled mid-call, or whose runner call is still held, writes nothing.


@pytest.mark.parametrize(
    "answer",
    ["nothing-new", "new", "incomplete-page", "over-capacity"],
)
async def test_disabling_while_the_call_is_held_writes_no_label(
    store, monkeypatch, answer: str
) -> None:
    gate, called = asyncio.Event(), asyncio.Event()
    if answer == "incomplete-page":
        reply = json.dumps({"total_count": 30, "items": [{"html_url": ITEM_A}]})
    elif answer == "over-capacity":
        reply = _search(*[f"https://example.test/owner/repo/issues/{n}" for n in range(18)])
    else:
        reply = _search(ITEM_A) if answer == "new" else '{"total_count": 0, "items": []}'
    runner = _github_runner(reply)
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

    assert await pending is None
    assert conversations.writes == []


# The check acts with the owner's authority: the owner registration and session access are
# asked for by the same arguments a fire would use, and the source call runs in the owner's scope.


async def test_an_authorized_owner_gets_the_check_unchanged(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    permissions = _Permissions()
    observed_owner: list[str | None] = []
    conversation_store, conversation_id = _real_conversation(db_uri)
    runner = _github_runner('{"total_count": 0, "items": []}', conversation_id)
    real_post = runner.post

    async def observing_post(path, *, json, timeout):
        if json["method"] == "tools/call":
            observed_owner.append(current_account_user())
        return await real_post(path, json=json, timeout=timeout)

    runner.post = observing_post
    lookup = _connect(monkeypatch, runner)
    task = _task(store, prompt=GITHUB_PROMPT, user_id="owner-1", session_id=conversation_id)
    result = await anchored_trigger_check(
        _deps(conversation_store, task_store=store, permission_store=permissions),
        _resolver(True),
    )(task, NOW)

    assert result is True
    lookup.assert_awaited_once()
    assert permissions.user_lookups == ["owner-1"]
    assert permissions.access_checks == [("owner-1", conversation_id, LEVEL_OWNER)]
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
        deps = _deps(conversation_store, task_store=store)
        if sdk_default:
            deps = replace(deps, agent_store=_SdkAgents(), agent_cache=_SdkAgentCache())

        # Refused, so the poll is sent: no runner lookup, no call, and no label written.
        assert await anchored_trigger_check(deps)(store.get(task.id), NOW) is None
        lookup.assert_not_awaited()
        stored = conversation_store.get_conversation(conversation.id).labels
        written = [
            key
            for key, value in stored.items()
            if not (key.startswith("omnigent.trigger_check.accepted.") and "anchor-seed" in value)
        ]
        assert not any(key.startswith("omnigent.trigger_check.") for key in written)


async def test_a_capped_task_is_not_checked_when_a_policy_store_is_configured(
    store, monkeypatch, github_builtin
) -> None:
    # The fire writes this cap, and its conflict refusal needs a read the fire avoids, so the
    # check declines rather than reproduce that step.
    lookup = _connect(monkeypatch, _github_runner('{"total_count": 0, "items": []}'))
    task = replace(_task(store, prompt=GITHUB_PROMPT), max_cost_usd=2.0)
    deps = replace(_deps(_Conversations(), task_store=store), policy_store=Mock())

    assert await anchored_trigger_check(deps)(task, NOW) is None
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

    assert await anchored_trigger_check(_deps(conversations, task_store=store))(task, NOW) is None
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
    # The check's own state labels only; the accepted label names the poll's run.
    state = {k: v for k, v in conversations.labels.items() if k != ACCEPTED_LABEL}

    # Incomplete pages are sent and move no state, whether their items are new or already reported.
    if already_seen:
        page = [{"html_url": ITEM_A}]
    else:
        page = [{"html_url": f"https://example.test/owner/repo/issues/{n}"} for n in range(5)]
    runner.reply = {"result": {"output": json.dumps({"total_count": 25, "items": page})}}
    _record_poll(store, task_id, NOW + 60, conversation=conversations)
    # A page showing an unseen item is new; one of handled items decides nothing.
    expected = None if already_seen else False
    assert await _check_stored(store, conversations, task_id, NOW + 120) is expected
    marker_state = {k: v for k, v in conversations.labels.items() if k != ACCEPTED_LABEL}
    assert SEEN_LABEL in marker_state

    # The marker stands: no later check retries the window — the window from its
    # bound cannot become complete, so retrying would pay for discovery and a
    # search on every interval and then poll anyway. The poll is sent with no
    # source call at all.
    searches_before = len(runner.calls)
    _record_poll(store, task_id, NOW + 180, conversation=conversations)
    assert await _check_stored(store, conversations, task_id, NOW + 240) is None
    assert len(runner.calls) == searches_before, "the marker is not retried"
    later = {k: v for k, v in conversations.labels.items() if k != ACCEPTED_LABEL}
    assert later == marker_state, "the standing marker is left unchanged"
    parsed = parse_seen(later[SEEN_LABEL], GITHUB_FP)
    assert parsed is not None and parsed[1] == frozenset() and parsed[2] == 0
    # The marker's window keeps its bound: the search that wrote it covered
    # from the seeded boundary, and no later query moves it.
    if already_seen:
        # The seeded debt was covered by its acceptance, so the marker's bound is
        # this check's clamped window.
        assert parsed[4] == datetime.fromtimestamp(NOW - 300, tz=UTC)
    del state


@pytest.mark.parametrize("feature", [True, False], ids=["feature-on", "feature-off"])
async def test_enablement_is_decided_per_trigger_within_one_pass(
    store, monkeypatch, db_uri: str, feature: bool
) -> None:
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    conversation_store, conversation_id = _real_conversation(db_uri)
    _connect(monkeypatch, _Runner(session_id=conversation_id))
    on = _task(store, seed="enabled-trigger", session_id=conversation_id, last_run_at=None)
    off = _task(store, seed="disabled-trigger", session_id=conversation_id, last_run_at=None)
    clock_now = max(on.next_run_at, off.next_run_at)
    for target in (on, off):
        store.update(target.id, last_run_at=clock_now - 600)
        _seed_accepted_poll(store, target.id, clock_now - 600)
    on, off = store.get(on.id), store.get(off.id)

    def hook(task):
        # The hook asks for checks on the first trigger, and the feature flag decides
        # whether they run: a hook can restrict a check, never enable one the feature
        # has turned off.
        return TriggerPollSettings(check_enabled=task.id == on.id)

    scheduler, clock = _scheduler(
        store,
        trigger_check=anchored_trigger_check(_deps(conversation_store, task_store=store)),
        enabled=feature,
        hook=hook,
    )
    fire = AsyncMock()
    scheduler._on_fire = fire
    clock["now"] = clock_now

    await scheduler.poll_once()
    await _drain(scheduler)
    await _settle_checks(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)

    if feature:
        # The disabled trigger fires; the enabled one's empty answer skips its poll.
        assert fire.await_count == 1
        assert fire.await_args.args[0].id == off.id
        [off_run] = _occurrence_runs(store, off.id)
        assert off_run.scheduled_at == off.next_run_at
        assert _occurrence_runs(store, on.id) == []
        assert store.get(on.id).next_run_at == on.next_run_at + 120
    else:
        # The feature flag is a prerequisite: no trigger is checked, so both fire.
        assert {call.args[0].id for call in fire.await_args_list} == {on.id, off.id}
        for task_id in (on.id, off.id):
            [run] = _occurrence_runs(store, task_id)
            assert run.scheduled_at in (on.next_run_at, off.next_run_at)
    await scheduler.stop()


@pytest.mark.parametrize(
    "hook_behaviour",
    ["raises", "wrong-type-object"],
)
def test_a_raising_or_invalid_hook_uses_the_defaults_and_logs_once_per_pass(
    caplog, hook_behaviour: str
) -> None:
    def hook(task):
        if hook_behaviour == "raises":
            raise RuntimeError("settings unavailable")
        return SimpleNamespace(check_enabled=False, check_seconds=45)

    resolver = _resolver(True, hook=hook, defaults=TriggerPollSettings(check_seconds=45))
    caplog.set_level(logging.WARNING)

    assert resolver.resolve(_ANY_TASK, NOW).check_seconds == 45
    assert resolver.resolve(_ANY_TASK, NOW).check_seconds == 45
    assert _settings_warnings(caplog) == 1
    assert resolver.resolve(_ANY_TASK, NOW + 60).check_seconds == 45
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
    check = anchored_trigger_check(
        _deps(conversations, task_store=store), _resolver(True), identity
    )

    assert await check(_task(store), NOW) is None

    assert _inconclusive_reasons(caplog) == ["timeout"]
    if stall == "slow-call":
        # The timeout fell on the tools/call, after tools/list had succeeded.
        assert runner.entered.is_set()
    if stall != "identity-exit":
        # Nothing was written before the stall: the check never reached a label.
        assert conversations.writes == []


@pytest.mark.parametrize("stall", ["identity-exit"])
async def test_a_stalled_identity_hook_sends_the_poll_on_the_following_pass(
    store, monkeypatch, stall: str
) -> None:
    monkeypatch.setattr(fire_mod, "TRIGGER_CHECK_TIMEOUT_SECONDS", 0.05)
    _connect(monkeypatch, _Runner())
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    identity = _HeldIdentity(stall)
    task = _task(store)
    deps = _deps(_Conversations(), task_store=store)
    scheduler, clock = _scheduler(
        store, trigger_check=anchored_trigger_check(deps, _resolver(True), identity)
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
        [run] = _occurrence_runs(store, task.id)
        assert run.scheduled_at == task.next_run_at
    finally:
        identity.release.set()
        await scheduler.stop()


async def test_a_pending_check_past_its_deadline_is_cancelled_and_the_poll_sent(
    store, monkeypatch, caplog, db_uri: str
) -> None:
    caplog.set_level(logging.INFO)
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    conversation_store, conversation_id = _real_conversation(db_uri)
    gate = asyncio.Event()  # a runner listing that never answers
    runner = _HeldListRunner(gate, asyncio.Event(), session_id=conversation_id)
    _connect(monkeypatch, runner)
    task = _task(store, session_id=conversation_id)
    scheduler, clock = _scheduler(
        store, trigger_check=anchored_trigger_check(_deps(conversation_store, task_store=store))
    )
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
    # The fallback poll is a claimed occurrence in the store.
    [run] = _occurrence_runs(store, task.id)
    assert run.scheduled_at == task.next_run_at
    assert store.get(task.id).next_run_at > task.next_run_at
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
        trigger_check=anchored_trigger_check(_deps(conversation_store, task_store=store)),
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
    # The flag-off poll is the ordinary one: delivered once, with its run recorded
    # for the due occurrence and the schedule moved past it.
    off_scheduler._on_fire.assert_awaited_once()
    assert off_scheduler._on_fire.await_args.args[0].id == task.id
    [run] = _occurrence_runs(store, task.id)
    assert run.scheduled_at == task.next_run_at
    assert store.get(task.id).next_run_at > task.next_run_at


async def test_a_busy_session_keeps_the_item_new_until_a_poll_goes_out(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    conversation_store, conversation_id = _real_conversation(db_uri)
    _connect(monkeypatch, _github_runner(_search(ITEM_A), conversation_id))
    # A delivered poll ten minutes back: the run the window anchors on. Without
    # it there is no trustworthy window and the first pass would poll at once.
    task = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id, last_run_at=None)
    poll_at = task.next_run_at - 600
    store.update(task.id, last_run_at=poll_at)
    _seed_accepted_poll(store, task.id, poll_at)
    task = store.get(task.id)
    conversations = conversation_store
    busy = {"until": None}
    scheduler, clock = _scheduler(
        store,
        trigger_check=anchored_trigger_check(_deps(conversations, task_store=store)),
        busy_until=AsyncMock(side_effect=lambda _task, _now: busy["until"]),
    )

    # Delivery runs the real executor and dispatch against a runner transport that
    # accepts the prompt; the executor's wall clock follows the scheduler's.
    import time as wall_time

    monkeypatch.setattr(
        fire_mod,
        "time",
        SimpleNamespace(time=lambda: float(clock["now"]), monotonic=wall_time.monotonic),
    )
    executor, _requests = _delivering_executor(
        monkeypatch, _deps(conversation_store, task_store=store)
    )
    fire_calls = []

    async def counting_deliver(delivered_task, lease):
        fire_calls.append(delivered_task.id)
        await executor.fire(delivered_task, lease)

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
    return _generated_prompt(config)


class _ScopedAdapter:
    """Plans one call per scope entry; each call's output lists the keys found in its scope."""

    def search_tool_names(self, config):
        return ("list_items",)

    def plan(self, config, tools, since, now):
        name = find_tool_name(tools, "list_items")
        if name is None:
            return None
        scopes = [part.strip() for part in config["scope"].split(",") if part.strip()]
        return tuple(
            PlannedCall(name, {"scope": scope}, reply_fields={"keys": True, "complete": True})
            for scope in scopes
        )

    def items(self, output, since, call):
        if not isinstance(output, dict):
            return None
        return CheckResult(tuple(output["keys"]), bool(output["complete"]))


class _ScriptedRunner(_Runner):
    """Answers each scope's call with its own reply, and runs ``on_call`` after each call."""

    def __init__(self, replies: dict, on_call=None, *, session_id=SESSION_ID) -> None:
        super().__init__(schemas=[{"name": TOOL, "parameters": {}}], session_id=session_id)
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


async def test_two_empty_scopes_are_nothing_new(store, monkeypatch) -> None:
    runner = _ScriptedRunner({"a": _scope_reply(()), "b": _scope_reply(())})
    _connect(monkeypatch, runner)
    register_trigger_check_adapter("fake", _ScopedAdapter())
    conversations = _Conversations()
    task = _task(store, prompt=_scoped_prompt("a, b"))

    assert await anchored_trigger_check(_deps(conversations, task_store=store))(task, NOW) is True

    assert _tool_calls(runner) == ["a", "b"]
    assert SINCE_LABEL in conversations.labels


async def test_an_incomplete_scope_leaves_the_unresolved_marker(store, monkeypatch) -> None:
    runner = _ScriptedRunner({"a": _scope_reply(()), "b": _scope_reply(("b#1",), complete=False)})
    _connect(monkeypatch, runner)
    register_trigger_check_adapter("fake", _ScopedAdapter())
    conversations = _Conversations()
    task = _task(store, prompt=_scoped_prompt("a, b"))

    assert await anchored_trigger_check(_deps(conversations, task_store=store))(task, NOW) is False
    # The stateless incomplete search leaves the unresolved marker: no keys are
    # claimed handled, and the window keeps the bound the search started at.
    fingerprint = trigger_config_fingerprint(parse_trigger_config(task.prompt))
    seen_key = trigger_check_label_keys(task.id)[1]
    marker = conversations.labels.get(seen_key)
    parsed = parse_seen(marker, fingerprint)
    assert parsed is not None and parsed[1] == frozenset()
    # No guessed poll count covers an incomplete page: only complete
    # evidence about the window from the bound resolves it.
    assert parsed[2] == 0
    assert (
        parsed[4]
        == datetime.fromtimestamp(store.get(task.id).last_run_at, tz=UTC) - TRIGGER_CHECK_OVERLAP
    )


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

    assert await anchored_trigger_check(_deps(conversations, task_store=store))(task, NOW) is None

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

    assert await anchored_trigger_check(_deps(conversations, task_store=store))(task, NOW) is None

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
    check = anchored_trigger_check(
        _deps(conversations, task_store=store), _resolver(lambda: enabled["on"])
    )

    assert await check(task, NOW) is None

    assert _tool_calls(runner) == ["a"]
    assert conversations.writes == []
    assert _inconclusive_reasons(caplog) == ["disabled"]


async def test_combined_keys_over_the_label_capacity_send_without_state(
    store, monkeypatch
) -> None:
    # The label cannot hold every key, so a partial record would hide some of them later.
    # A prior poll has handled most of these keys, so only the label's own capacity is
    # the limit the check hits.
    keys_a = tuple(f"a#{n}" for n in range(TRIGGER_CHECK_MAX_RECORDED_KEYS // 2 + 1))
    keys_b = tuple(f"b#{n}" for n in range(TRIGGER_CHECK_MAX_RECORDED_KEYS // 2 + 1))
    prompt = _scoped_prompt("a, b")
    handled = keys_a + keys_b[:2]
    # An accepted run after the seen check, so the handled keys are valid and the case
    # reaches the label-capacity guard rather than the earlier unseen-item limit.
    seed_at = NOW - 1200
    fingerprint = trigger_config_fingerprint(parse_trigger_config(prompt))
    seen = format_seen(seed_at, handled, fingerprint)
    runner = _ScriptedRunner({"a": _scope_reply(keys_a), "b": _scope_reply(keys_b)})
    _connect(monkeypatch, runner)
    register_trigger_check_adapter("fake", _ScopedAdapter())
    # Accepted evidence covers the seeded debt, so the unseen items fit one poll
    # and the label's own capacity is the limit the check hits.
    conversations = _Conversations(
        {
            SEEN_LABEL: seen,
            ACCEPTED_LABEL: format_accepted(fingerprint, "run-seed", seed_at + 60, 1),
        }
    )
    task = _task(store, prompt=prompt, last_run_at=NOW - 600)
    for at in (seed_at, seed_at + 60):
        store.create_run(
            uuid.uuid4().hex,
            task.id,
            "succeeded",
            scheduled_at=at,
            fired_at=at,
            finished_at=at,
        )
    task = store.get(task.id)

    assert await anchored_trigger_check(_deps(conversations, task_store=store))(task, NOW) is False
    # The seeded debt is covered, so the over-capacity answer replaces it with
    # its own marker (known-n debt), and the burst can resolve once the polls
    # are counted instead of defeating the optimization for good.
    assert conversations.writes, "a covered state yields to the new marker"
    marker = parse_seen(conversations.labels[SEEN_LABEL], fingerprint)
    # Nine keys are unseen after the seeded coverage, so the marker owes one poll.
    assert marker is not None and marker[1] == frozenset() and marker[2] == 1

    # The marker's debt (three polls for the 22 stateless keys) is covered, the
    # scope goes quiet, and the check skips again.
    _record_poll(store, task.id, NOW + 60, conversation=conversations)
    runner.replies = {"a": _scope_reply(()), "b": _scope_reply(())}
    quiet = await anchored_trigger_check(_deps(conversations, task_store=store))(
        store.get(task.id), NOW + 120
    )
    assert quiet is True, "the recovery resumes after the covered state yields"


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
        prompt=_generated_prompt(SLACK_CONFIG),
    ).id
    conversations = _Conversations()

    # One channel has a new message: the poll is sent, and that channel's key is recorded.
    assert await _check_stored(store, conversations, task_id, NOW) is False
    _, hashes, _polls, _base, _bound = parse_seen(conversations.labels[SEEN_LABEL], fingerprint)
    assert hashes == {item_key_hash(f"{SLACK_CHANNEL}:1800000100.000100")}
    searched = [
        c["params"]["arguments"]["filters"] for c in runner.calls if c["method"] == "tools/call"
    ]
    assert searched == [f"in:<#{SLACK_CHANNEL}>", f"in:<#{SLACK_OTHER_CHANNEL}>"]

    # Recorded after that check, the same messages are reported: nothing new.
    _record_poll(store, task_id, NOW + 60, conversation=conversations)
    assert await _check_stored(store, conversations, task_id, NOW + 120) is True

    # A message appears in the other channel: sent, and both channels' keys are now recorded.
    runner.pages[SLACK_OTHER_CHANNEL] = _slack_search_page(
        SLACK_OTHER_CHANNEL, "1800000200.000100"
    )
    _record_poll(store, task_id, NOW + 180, conversation=conversations)
    assert await _check_stored(store, conversations, task_id, NOW + 240) is False
    _, hashes, _polls, _base, _bound = parse_seen(conversations.labels[SEEN_LABEL], fingerprint)
    assert hashes == {
        item_key_hash(f"{SLACK_CHANNEL}:1800000100.000100"),
        item_key_hash(f"{SLACK_OTHER_CHANNEL}:1800000200.000100"),
    }

    # Both were reported by a poll sent after their check: skipped.
    _record_poll(store, task_id, NOW + 300, conversation=conversations)
    assert await _check_stored(store, conversations, task_id, NOW + 360) is True


async def _deliver_accepted_prompt(
    store, conversation_store, conversation_id, task_id: str, *, refused: bool = False
) -> int:
    """Run one real claimed fire at ``at`` whose runner takes (or refuses) the prompt."""
    from omnigent.server.routes import sessions as route_sessions

    accepted = route_sessions._SessionEventDispatchResult(
        item_id=None if refused else "item-1", pending_id=None, accepted=not refused
    )
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(
            route_sessions, "_dispatch_session_event_to_runner", AsyncMock(return_value=accepted)
        )
        monkeypatch.setattr(route_sessions, "_ensure_runner_session_initialized", AsyncMock())
        monkeypatch.setattr(fire_mod, "_agent_revision", AsyncMock(return_value=None))
        monkeypatch.setattr(fire_mod, "_check_timer_wake", AsyncMock())
        monkeypatch.setattr(
            route_sessions,
            "ensure_runner_connected",
            AsyncMock(side_effect=lambda **kwargs: (object(), kwargs["conv"])),
        )
        from omnigent.server.scheduled.dispatch_scheduler import StartupLease

        task = store.get(task_id)
        at = task.next_run_at
        run = store.claim_scheduled_run(
            task,
            now=at,
            next_run_at=at + 600,
            host_id=uuid.uuid4().hex,
            lease_seconds=600,
        )
        assert run is not None
        lease = StartupLease(store, run, now=lambda: at, lease_seconds=600)
        fire_deps = _deps(conversation_store, task_store=store)
        fire_deps.trigger_poll_resolver = _resolver(enabled=True)
        await fire_mod.ClaimedRunExecutor(fire_deps).fire(task, lease)
        # The fire stamped the real clock; the synthetic timeline resumes.
        store.update(task_id, last_run_at=at)
        return at
    finally:
        monkeypatch.undo()
    return 0  # unreachable; the finally above always returns or raises


async def test_a_burst_past_one_polls_keys_needs_enough_accepted_polls(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # Fifteen items arrive between checks: one poll handles at most ten, so the
    # state records a two-poll deficit. After the first accepted poll the next
    # check still polls — acceptance proves delivery, not that the manager
    # finished the backlog — and only after the second accepted poll, with
    # nothing new, does a check skip. When the items then change versions, the
    # new keys carry no credit from the covered debt, and a refused third
    # prompt leaves them polling: the 2 → 3 → 2 shrink never happens.
    conversation_store, conversation_id = _real_conversation(db_uri)
    v1 = [(f"https://example.test/owner/repo/issues/{n}", NOW - 60) for n in range(15)]
    runner = _WindowRunner(v1, conversation_id, now=NOW)
    _connect(monkeypatch, runner)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    check = anchored_trigger_check(_deps(conversation_store, task_store=store))
    task = store.get(task_id)

    def seen_state() -> tuple[int, int, int]:
        saved = conversation_store.get_conversation(
            conversation_id, label_keys=(SEEN_LABEL,)
        ).labels
        _, hashes, polls_needed, base, _bound = parse_seen(saved[SEEN_LABEL], GITHUB_FP)
        return len(hashes), polls_needed, base

    # The burst answers "new": the poll is sent, and the state holds every key
    # with a two-poll deficit.
    assert await check(task, NOW) is False
    assert seen_state() == (15, 2, 0)

    # One accepted poll: still one short. The next check answers "new" again and
    # polls, and the uncovered debt is left exactly as it was. Its query still
    # reaches every burst item: the window is clamped to the bound the finding
    # search covered, not to the accepted fire's later time.
    fired = await _deliver_accepted_prompt(store, conversation_store, conversation_id, task_id)
    runner.now = fired + 60
    assert await check(store.get(task_id), fired + 60) is False
    query = runner.calls[-1]["params"]["arguments"]["query"]
    bound = datetime.strptime(query.rsplit("created:>=", 1)[1], "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=UTC
    )
    assert bound <= datetime.fromtimestamp(NOW - 60, tz=UTC)
    assert seen_state() == (15, 2, 0)

    # The second accepted poll covers the deficit: with nothing new, the next
    # check answers "nothing new" and skips its poll.
    fired = await _deliver_accepted_prompt(store, conversation_store, conversation_id, task_id)
    runner.now = fired + 60
    assert await check(store.get(task_id), fired + 60) is True

    # Every item now changes version: the new keys are unseen, and none of the
    # covered debt's credit applies to them. The state is new, with its own
    # two-poll deficit measured from the two acceptances already counted.
    changed_at = fired + 90
    v2 = [(f"https://example.test/owner/repo/issues/{n}?v=2", changed_at) for n in range(15)]
    runner.items = v2
    runner.now = fired + 120
    assert await check(store.get(task_id), fired + 120) is False
    assert seen_state() == (15, 2, 2)

    # The third prompt is refused: no acceptance is counted, the deficit stays
    # uncovered, and the next check still answers "new" and polls — never a skip.
    fired = await _deliver_accepted_prompt(
        store, conversation_store, conversation_id, task_id, refused=True
    )
    runner.now = fired + 60
    assert await check(store.get(task_id), fired + 60) is False
    assert seen_state() == (15, 2, 2)


async def test_a_refused_prompt_keeps_the_origin_run_status_with_checks_off(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # With trigger_mcp_check off, a continued session's refused prompt changes
    # nothing from before the feature: the run records as succeeded, exactly as
    # the origin path did, and no prompt_not_accepted run appears.
    from omnigent.server.routes import sessions as route_sessions

    conversation_store, conversation_id = _real_conversation(db_uri)
    runner = _github_runner(_search(ITEM_A), conversation_id)
    _connect(monkeypatch, runner)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id

    refused = route_sessions._SessionEventDispatchResult(
        item_id=None, pending_id=None, accepted=False
    )
    monkeypatch.setattr(
        route_sessions, "_dispatch_session_event_to_runner", AsyncMock(return_value=refused)
    )
    monkeypatch.setattr(route_sessions, "_ensure_runner_session_initialized", AsyncMock())
    monkeypatch.setattr(fire_mod, "_agent_revision", AsyncMock(return_value=None))
    monkeypatch.setattr(fire_mod, "_check_timer_wake", AsyncMock())
    monkeypatch.setattr(
        route_sessions,
        "ensure_runner_connected",
        AsyncMock(side_effect=lambda **kwargs: (object(), kwargs["conv"])),
    )
    from omnigent.server.scheduled.dispatch_scheduler import StartupLease

    task = store.get(task_id)
    run = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 600,
        host_id=uuid.uuid4().hex,
        lease_seconds=600,
    )
    assert run is not None
    lease = StartupLease(store, run, now=lambda: task.next_run_at, lease_seconds=600)
    fire_deps = _deps(conversation_store, task_store=store)
    fire_deps.trigger_poll_resolver = _resolver(enabled=False)
    executor = fire_mod.ClaimedRunExecutor(fire_deps)
    await executor.fire(task, lease)

    [fire_run] = _occurrence_runs(store, task_id)
    assert fire_run.status == "succeeded"
    assert fire_run.error_code is None


async def test_a_flag_off_refused_prompt_never_validates_seen_keys_after_reenabling(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # The refused-delivery sequence: with checks enabled, a check finds X and stores its
    # prospective key; the flag turns off before the poll; the runner refuses the
    # prompt, which the off path records as a plain succeeded run — no accepted
    # mark, the same bytes a release without the feature writes. Checks re-enable,
    # and that run still proves nothing: X answers "new" and the poll goes out.
    from omnigent.server.routes import sessions as route_sessions

    conversation_store, conversation_id = _real_conversation(db_uri)
    runner = _github_runner(_search(ITEM_A), conversation_id)
    _connect(monkeypatch, runner)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    enabled = {"value": True}
    check = anchored_trigger_check(
        _deps(conversation_store, task_store=store),
        _resolver(enabled=lambda: enabled["value"]),
    )

    # With checks on, the check finds A and stores its prospective key.
    assert await check(store.get(task_id), NOW) is False
    saved = conversation_store.get_conversation(
        conversation_id, label_keys=(SINCE_LABEL, SEEN_LABEL)
    ).labels
    _, hashes, _polls, _base, _bound = parse_seen(saved[SEEN_LABEL], GITHUB_FP)
    assert hashes == {item_key_hash(ITEM_A)}

    # The flag turns off, the runner refuses the prompt, and the off path records
    # the origin outcome: succeeded, no accepted mark.
    enabled["value"] = False
    refused = route_sessions._SessionEventDispatchResult(
        item_id=None, pending_id=None, accepted=False
    )
    monkeypatch.setattr(
        route_sessions, "_dispatch_session_event_to_runner", AsyncMock(return_value=refused)
    )
    monkeypatch.setattr(route_sessions, "_ensure_runner_session_initialized", AsyncMock())
    monkeypatch.setattr(fire_mod, "_agent_revision", AsyncMock(return_value=None))
    monkeypatch.setattr(fire_mod, "_check_timer_wake", AsyncMock())
    monkeypatch.setattr(
        route_sessions,
        "ensure_runner_connected",
        AsyncMock(side_effect=lambda **kwargs: (object(), kwargs["conv"])),
    )
    from omnigent.server.scheduled.dispatch_scheduler import StartupLease

    task = store.get(task_id)
    run = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 600,
        host_id=uuid.uuid4().hex,
        lease_seconds=600,
    )
    assert run is not None
    lease = StartupLease(store, run, now=lambda: task.next_run_at, lease_seconds=600)
    fire_deps = _deps(conversation_store, task_store=store)
    fire_deps.trigger_poll_resolver = _resolver(enabled=False)
    await fire_mod.ClaimedRunExecutor(fire_deps).fire(task, lease)

    [refused_run] = _occurrence_runs(store, task_id)
    assert refused_run.status == "succeeded"
    saved = conversation_store.get_conversation(
        conversation_id, label_keys=(ACCEPTED_LABEL,)
    ).labels
    # The flag-off fire wrote nothing: the accepted label still carries the
    # pre-seeded anchor's run, not the refused run.
    seeded = saved.get(ACCEPTED_LABEL)
    assert seeded is not None and "anchor-seed" in seeded

    # Checks re-enable: the same complete result still answers "new".
    enabled["value"] = True
    assert await check(store.get(task_id), NOW + 180) is False
    saved = conversation_store.get_conversation(
        conversation_id, label_keys=(SINCE_LABEL, SEEN_LABEL)
    ).labels
    _, still, _polls, _base, _bound = parse_seen(saved[SEEN_LABEL], GITHUB_FP)
    assert still == {item_key_hash(ITEM_A)}
    assert SINCE_LABEL not in saved


async def test_an_accepted_prompt_marks_the_run_and_validates_seen_keys(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # The affirmative counterpart: a real fire whose runner accepts the prompt
    # records the accepted mark on its run, and that run validates the keys the
    # check before it stored.
    conversation_store, conversation_id = _real_conversation(db_uri)
    runner = _github_runner(_search(ITEM_A), conversation_id)
    _connect(monkeypatch, runner)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    check = anchored_trigger_check(_deps(conversation_store, task_store=store))

    assert await check(store.get(task_id), NOW) is False

    _run, requests = await _fire_delivered(
        monkeypatch, _deps(conversation_store, task_store=store), store, task_id
    )
    assert f"/v1/sessions/{conversation_id}/events" in [r.url.path for r in requests], (
        "the prompt reached the runner"
    )

    runs, _ = store.list_runs(scheduled_task_id=task_id, limit=10)
    accepted_label = conversation_store.get_conversation(
        conversation_id, label_keys=(ACCEPTED_LABEL,)
    ).labels.get(ACCEPTED_LABEL)
    named = parse_accepted(accepted_label, GITHUB_FP)
    assert named is not None
    delivered = next(r for r in runs if r.id == named[0] and r.fired_at == named[1])
    assert delivered.status == "succeeded"
    assert delivered.fired_at is not None

    # The next check returns the same item: only the counted acceptance makes it
    # handled, so the skip is proven by acceptance, not by an empty answer.
    # The fire stamped the real clock; the synthetic timeline resumes from the
    # accepted run's start, before the next occurrence is due.
    store.update(task_id, last_run_at=delivered.fired_at)
    fresh = store.get(task_id)
    assert await check(fresh, fresh.next_run_at - 60) is True


@pytest.mark.parametrize("state", ["no-anchor", "pending-debt"])
async def test_an_accepted_poll_with_checks_off_touches_no_coverage_state(
    store, monkeypatch, github_builtin, db_uri: str, state: str
) -> None:
    # With the live flag off, an otherwise eligible trigger's accepted poll is
    # delivered as before: no run is read for coverage and no coverage label
    # is written, whether no anchor stands yet or a seen state still owes polls.
    import sqlalchemy as sa

    from omnigent.db.utils import get_or_create_engine

    conversation_store, conversation_id = _real_conversation(db_uri)
    _connect(monkeypatch, _github_runner(_search(ITEM_A), conversation_id))
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    _since_key, seen_key = trigger_check_label_keys(task_id)
    if state == "pending-debt":
        conversation_store.set_labels(
            conversation_id,
            {seen_key: format_seen(NOW - 60, (item_key_hash(ITEM_A),), GITHUB_FP)},
        )
    run_reads: list[str] = []
    real_get_run = store.get_run

    def counting_get_run(run_id, *args, **kwargs):
        run_reads.append(run_id)
        return real_get_run(run_id, *args, **kwargs)

    monkeypatch.setattr(store, "get_run", counting_get_run)
    fire_deps = _deps(conversation_store, task_store=store)
    statements: list[tuple[str, object]] = []

    def record(_conn, _cursor, statement, parameters, *_context):
        statements.append((statement, parameters))

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        _run, requests = await _fire_delivered(
            monkeypatch, fire_deps, store, task_id, enabled=False
        )
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)

    assert f"/v1/sessions/{conversation_id}/events" in [r.url.path for r in requests]
    [delivered] = _occurrence_runs(store, task_id)
    assert delivered.status == "succeeded"
    assert run_reads == [], "no run read for coverage bookkeeping"
    coverage_writes = [
        statement
        for statement, parameters in statements
        if "conversation_labels" in statement
        and statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        and "omnigent.trigger_check." in repr(parameters)
    ]
    assert coverage_writes == [], "no coverage label written with checks off"


async def test_an_accepted_poll_after_enabling_establishes_the_first_anchor(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # The first accepted poll while checks are on and no trustworthy anchor
    # exists — no since label, no seen state, no accepted label — writes the
    # accepted label, so the first check after enabling does not fall back to
    # run-time stamps a refusal also advances. A later accepted poll with an
    # anchor already standing and no debt writes nothing.
    conversation_store, conversation_id = _real_conversation(db_uri)
    _connect(monkeypatch, _github_runner(_search(ITEM_A), conversation_id))
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    # No check runs and no labels exist: no anchor stands yet.

    fire_deps = _deps(conversation_store, task_store=store)
    run, _requests = await _fire_delivered(monkeypatch, fire_deps, store, task_id)

    # The first accepted poll with no anchor standing wrote one: the run it
    # named, with a count of one.
    saved = conversation_store.get_conversation(
        conversation_id, label_keys=(ACCEPTED_LABEL,)
    ).labels
    named = parse_accepted(saved.get(ACCEPTED_LABEL), GITHUB_FP)
    assert named is not None and named[0] == run.id and named[2] == 1

    # A second accepted poll changes nothing: the anchor stands and no debt
    # is outstanding.
    await _fire_delivered(monkeypatch, fire_deps, store, task_id)
    after = conversation_store.get_conversation(
        conversation_id, label_keys=(ACCEPTED_LABEL,)
    ).labels
    assert parse_accepted(after.get(ACCEPTED_LABEL), GITHUB_FP) == named


async def test_a_non_trigger_automation_records_no_acceptance(
    store, monkeypatch, db_uri: str
) -> None:
    # A continued automation without a trigger header never runs a check, so
    # an accepted prompt records no coverage even with the flag on: the run
    # succeeds as before, and no accepted label is written.
    conversation_store, conversation_id = _real_conversation(db_uri)
    _connect(monkeypatch, _Runner(session_id=conversation_id))
    task_id = _task(store, prompt="Send the weekly status digest.", session_id=conversation_id).id

    _run, requests = await _fire_delivered(
        monkeypatch, _deps(conversation_store, task_store=store), store, task_id
    )
    assert f"/v1/sessions/{conversation_id}/events" in [r.url.path for r in requests]

    [fire_run] = _occurrence_runs(store, task_id)
    assert fire_run.status == "succeeded"
    assert fire_run.error_code is None
    accepted_key = trigger_check_accepted_key(task_id)
    saved = conversation_store.get_conversation(conversation_id, label_keys=(accepted_key,)).labels
    assert accepted_key not in saved


async def test_an_oversized_reply_is_never_parsed_and_writes_no_labels(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # The runner's reply is larger than the response bound but otherwise a valid
    # empty answer: parsed, it would answer "nothing new" and skip. The size
    # bound refuses it before any parsing, so the check is inconclusive, its poll
    # is sent, and no label moves — an oversized answer must not certify anything,
    # and the refusal is the size, not an invalid output.
    from omnigent.server.scheduled.trigger_check import TRIGGER_CHECK_RESPONSE_MAX_BYTES

    conversation_store, conversation_id = _real_conversation(db_uri)
    empty = {"result": {"output": '{"total_count": 0, "items": []}'}}
    oversized = (json.dumps(empty) + " " * (3 * TRIGGER_CHECK_RESPONSE_MAX_BYTES)).encode()
    runner = _github_runner("", conversation_id)
    runner.reply = empty  # parsed, this reply would answer "nothing new" and skip
    runner.reply_content = oversized
    _connect(monkeypatch, runner)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    check = anchored_trigger_check(_deps(conversation_store, task_store=store))

    assert await check(store.get(task_id), NOW) is None
    # The reply was abandoned one chunk past the bound, never read to its end —
    # observed outside the check, where the fallback cannot swallow the proof —
    # and no state moved. The small tool listing is read whole before it.
    assert sum(runner.bytes_read) <= TRIGGER_CHECK_RESPONSE_MAX_BYTES + 2 * _StreamedReply.CHUNK
    assert sum(runner.bytes_read) < len(oversized), "the oversized reply was never read whole"
    saved = conversation_store.get_conversation(
        conversation_id, label_keys=(SINCE_LABEL, SEEN_LABEL, ACCEPTED_LABEL)
    ).labels
    written = {
        key: value
        for key, value in saved.items()
        if not ("anchor-seed" in value and key.startswith("omnigent.trigger_check.accepted."))
    }
    assert written == {}


async def test_an_accepted_reply_near_the_cap_is_decoded_once(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # The runner sends a call's projection as one JSON value, so a reply just under the
    # cap is decoded once on the server and the adapter reads the value as it is: no
    # second decode of nested output text. The answer is still definite.
    from omnigent.server.scheduled.trigger_check import TRIGGER_CHECK_RESPONSE_MAX_BYTES

    conversation_store, conversation_id = _real_conversation(db_uri)
    items = [
        {"html_url": f"https://example.test/owner/repo/issues/{n}?{'p' * 500}"}
        for n in range(TRIGGER_CHECK_PAGE_SIZE)
    ]
    reply = {"result": {"output": {"total_count": len(items), "items": items}}}
    size = len(json.dumps(reply))
    assert TRIGGER_CHECK_RESPONSE_MAX_BYTES // 4 < size < TRIGGER_CHECK_RESPONSE_MAX_BYTES
    runner = _Runner(
        session_id=conversation_id,
        schemas=[_github_search_schema("github__search_issues")],
        reply=reply,
    )
    _connect(monkeypatch, runner)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    check = anchored_trigger_check(_deps(conversation_store, task_store=store))
    large_decodes: list[int] = []
    real_loads = json.loads

    def counting_loads(value, *args, **kwargs):
        if len(value) > TRIGGER_CHECK_RESPONSE_MAX_BYTES // 4:
            large_decodes.append(len(value))
        return real_loads(value, *args, **kwargs)

    monkeypatch.setattr(json, "loads", counting_loads)

    assert await check(store.get(task_id), NOW) is False
    assert large_decodes == [size], "the reply is decoded once, its output never again"


async def test_a_runner_without_the_check_projection_is_never_read(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # A runner from before this change ignores the check's request field and sends its
    # whole listing, without the projection header. The check refuses that reply before
    # reading its body, so no large listing or tool output is ever decoded: the check is
    # inconclusive, its poll is sent, and no label moves.
    conversation_store, conversation_id = _real_conversation(db_uri)
    runner = _Runner(
        session_id=conversation_id,
        schemas=[_github_search_schema("github__search_issues")],
        reply={"result": {"output": '{"total_count": 0, "items": []}'}},
        projected=False,
    )
    _connect(monkeypatch, runner)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    check = anchored_trigger_check(_deps(conversation_store, task_store=store))

    assert await check(store.get(task_id), NOW) is None
    assert [call["method"] for call in runner.calls] == ["tools/list"]
    assert runner.bytes_read == [], "the unprojected reply's body was never read"
    saved = conversation_store.get_conversation(
        conversation_id, label_keys=(SINCE_LABEL, SEEN_LABEL)
    ).labels
    assert saved == {}


async def test_a_long_safety_net_never_certifies_an_unsearched_gap(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # A six-hour safety net: the last poll went out two hours ago, checks were
    # enabled after it, and an item was updated ninety minutes ago. With no
    # valid anchor, the window reaches back to that last poll — not to a short
    # default — so the item is found, the check answers "new", and the poll goes
    # out. An empty answer over a shorter window would have skipped it.
    conversation_store, conversation_id = _real_conversation(db_uri)
    updated_at = NOW - 90 * 60
    last_poll = NOW - 2 * 60 * 60
    runner = _WindowRunner(
        [("https://example.test/owner/repo/issues/1", updated_at)], conversation_id, now=NOW
    )
    _connect(monkeypatch, runner)
    task = _task(
        store,
        prompt=GITHUB_PROMPT,
        session_id=conversation_id,
        last_run_at=last_poll,
    )
    store.update(task.id, last_run_at=last_poll)
    check = anchored_trigger_check(
        _deps(conversation_store, task_store=store),
        _resolver(defaults=TriggerPollSettings(check_max_skip_seconds=6 * 60 * 60)),
    )

    task = store.get(task.id)
    assert await check(task, NOW) is False
    query = runner.calls[-1]["params"]["arguments"]["query"]
    window_start = datetime.fromtimestamp(
        last_poll - int(TRIGGER_CHECK_OVERLAP.total_seconds()), tz=UTC
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert query.endswith(f"created:>={window_start}")
    # Nothing was certified: no label moved.
    saved = conversation_store.get_conversation(
        conversation_id, label_keys=(SINCE_LABEL, SEEN_LABEL, ACCEPTED_LABEL)
    ).labels
    assert SINCE_LABEL not in saved


async def test_one_check_reads_the_agent_row_once(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # Admission and runtime-compatibility routing share one agent-row read
    # inside a check's read scope: a check routed through the real runner
    # router, whose runtime check reads the agent row too, hits it once.
    from omnigent.runner.routing import RunnerRouter
    from omnigent.spec.types import AgentSpec, ExecutorSpec

    conversation_store, conversation_id = _real_conversation(db_uri)
    conversation_store.set_runner_id(conversation_id, "runner-a")
    reads: list[str] = []

    class _CountingAgents:
        def get(self, agent_id):
            reads.append(agent_id)
            return SimpleNamespace(id=agent_id, bundle_location=None, operator_authored=False)

    class _Bundles:
        def load(self, *_args, **_kwargs):
            spec = AgentSpec(spec_version=1, name="t", executor=ExecutorSpec())
            return SimpleNamespace(spec=spec)

    runner = _github_runner('{"total_count": 0, "items": []}', conversation_id)
    # The runner advertises no capabilities, so routing must load the agent to admit it.
    registry = SimpleNamespace(
        get=lambda _runner_id: SimpleNamespace(hello=SimpleNamespace(capabilities=()))
    )
    agents = _CountingAgents()

    class _Router(RunnerRouter):
        def _client_for_runner(self, runner_id):
            return runner

    router = _Router(
        registry=registry,
        conversation_store=conversation_store,
        agent_store=agents,
        agent_cache=_Bundles(),
    )
    task = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id)
    conversation_store.set_labels(
        conversation_id,
        {trigger_check_accepted_key(task.id): format_accepted(GITHUB_FP, "run-a", NOW - 180, 1)},
    )
    deps = FireDeps(
        scheduled_task_store=store,
        agent_store=agents,
        conversation_store=conversation_store,
        permission_store=None,
        host_store=None,
        host_registry=None,
        runner_router=router,
    )
    outcome = await _build_trigger_check_real(deps)(task, NOW)
    assert outcome is True, "the check answered nothing new"
    assert runner.calls, "the check reached the routed runner"
    assert reads == [task.agent_id], "one agent-row read for the whole check"


async def test_an_unrecordable_result_keeps_its_search_window(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # Unrecordable results retain their searched bound until coverage debt is satisfied.
    def marker_of(conversation_id, task_id):
        seen_key = trigger_check_label_keys(task_id)[1]
        saved = conversation_store.get_conversation(conversation_id, label_keys=(seen_key,)).labels
        return parse_seen(saved.get(seen_key), GITHUB_FP)

    # Sequence one: eighteen items created after the last poll — more than the
    # label's hash room — then one accepted poll.
    conversation_store, conversation_id = _real_conversation(db_uri)
    burst = tuple((f"https://example.test/owner/repo/issues/{n}", NOW - 480) for n in range(18))
    runner = _WindowRunner(list(burst), conversation_id, now=NOW)
    _connect(monkeypatch, runner)
    task_id = _task(
        store, prompt=GITHUB_PROMPT, session_id=conversation_id, seed="burst-capacity"
    ).id

    assert (
        await anchored_trigger_check(_deps(conversation_store, task_store=store))(
            store.get(task_id), NOW
        )
        is False
    )
    marker = marker_of(conversation_id, task_id)
    assert marker is not None
    assert marker[1] == frozenset(), "no key is claimed handled"
    assert marker[2] == 2, "two accepted polls cover eighteen items"
    assert (
        marker[4]
        == datetime.fromtimestamp(store.get(task_id).last_run_at, tz=UTC) - TRIGGER_CHECK_OVERLAP
    )

    # One accepted poll handles at most ten items and advances the run time.
    await _deliver_accepted_prompt(store, conversation_store, conversation_id, task_id)
    runner.now = NOW + 120
    # The next search still starts at the marker's bound: all eighteen items
    # are inside it, and the check answers "new" — never a skip.
    assert (
        await anchored_trigger_check(_deps(conversation_store, task_store=store))(
            store.get(task_id), NOW + 120
        )
        is False
    )
    query = runner.calls[-1]["params"]["arguments"]["query"]
    bound = datetime.strptime(query.rsplit("created:>=", 1)[1], "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=UTC
    )
    assert bound <= datetime.fromtimestamp(NOW - 480, tz=UTC)

    # Recovery: a second accepted poll covers the two-poll debt, the scope goes
    # quiet, and skipping resumes — the window moves to the marker's check time,
    # no longer reaching the old bound — so one burst does not defeat the
    # feature for good.
    await _deliver_accepted_prompt(store, conversation_store, conversation_id, task_id)
    runner.now = NOW + 240
    assert (
        await anchored_trigger_check(_deps(conversation_store, task_store=store))(
            store.get(task_id), NOW + 240
        )
        is True
    ), "a covered marker skips once its polls are counted"
    last_query = runner.calls[-1]["params"]["arguments"]["query"]
    last_bound = datetime.strptime(
        last_query.rsplit("created:>=", 1)[1], "%Y-%m-%dT%H:%M:%SZ"
    ).replace(tzinfo=UTC)
    assert last_bound > datetime.fromtimestamp(NOW - 480, tz=UTC), "the window moved on"

    # Sequence two: an incomplete first result, then a refused poll. The marker
    # keeps the window, and the refused prompt — no acceptance, but the run time
    # advances — cannot drop the unrecorded items either.
    conversation_store, conversation_id = _real_conversation(db_uri)
    partial = json.dumps({"total_count": 30, "items": [{"html_url": burst[0][0]}]})
    runner = _WindowRunner(list(burst), conversation_id, now=NOW)
    runner.force_reply(partial)
    _connect(monkeypatch, runner)
    task_id = _task(
        store, prompt=GITHUB_PROMPT, session_id=conversation_id, seed="incomplete-first"
    ).id

    assert (
        await anchored_trigger_check(_deps(conversation_store, task_store=store))(
            store.get(task_id), NOW
        )
        is False
    )
    marker = marker_of(conversation_id, task_id)
    # No guessed poll count covers an incomplete page: the marker holds its
    # bound with zero debt, and only evidence about that window resolves it.
    assert marker is not None and marker[1] == frozenset() and marker[2] == 0

    # The refused prompt records a failed run and advances the run time.
    await _deliver_accepted_prompt(
        store, conversation_store, conversation_id, task_id, refused=True
    )
    # The marker stands: inside the safety window no check retries it, and
    # accepted polls do not resolve it either (no poll count covers an
    # incomplete page), so each poll is sent with no source call and the
    # marker keeps its bound until the once-per-window retry.
    for _ in range(3):
        await _deliver_accepted_prompt(store, conversation_store, conversation_id, task_id)
    runner.now = NOW + 120
    searches_before = len(runner.calls)
    assert (
        await anchored_trigger_check(_deps(conversation_store, task_store=store))(
            store.get(task_id), NOW + 120
        )
        is None
    ), "the marker's poll is sent, never a skip"
    assert len(runner.calls) == searches_before, "the window is not retried"
    still = marker_of(conversation_id, task_id)
    assert still is not None and still[2] == 0, "the marker still stands"
    assert still == marker, "the standing marker is left unchanged"


async def test_a_failed_check_and_refused_delivery_keep_the_accepted_window(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # The refused-delivery sequence: the last accepted poll went out at T-10 minutes; the
    # next check's source call fails (HTTP 500, inconclusive); its fallback
    # prompt is refused, which records a failed run and stamps the task's run
    # time at T. The next check anchors on the accepted run's start — never on
    # the failed run's stamp — so an item created at T-8 minutes is inside the
    # window, answers "new", and the poll is sent.

    conversation_store, conversation_id = _real_conversation(db_uri)
    task = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id)
    item_at = NOW - 480  # after the accepted poll, before the failed run

    # The source fails: the check is inconclusive and nothing is recorded.
    failing = _github_runner("", conversation_id)
    failing.status = 500
    _connect(monkeypatch, failing)
    assert (
        await anchored_trigger_check(_deps(conversation_store, task_store=store))(
            store.get(task.id), NOW
        )
        is None
    )
    saved = conversation_store.get_conversation(
        conversation_id, label_keys=trigger_check_label_keys(task.id)
    ).labels
    assert saved == {}

    # The refused prompt records a failed run and advances the task's run time.
    await _deliver_accepted_prompt(
        store, conversation_store, conversation_id, task.id, refused=True
    )
    assert store.get(task.id).last_run_at is not None

    # The next check searches from the accepted run's start, and the item
    # created before the failure is found and answers "new": never a skip.
    runner = _WindowRunner([(ITEM_A, item_at)], conversation_id, now=NOW + 120)
    _connect(monkeypatch, runner)
    assert (
        await anchored_trigger_check(_deps(conversation_store, task_store=store))(
            store.get(task.id), NOW + 120
        )
        is False
    )
    query = runner.calls[-1]["params"]["arguments"]["query"]
    bound = datetime.strptime(query.rsplit("created:>=", 1)[1], "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=UTC
    )
    assert bound <= datetime.fromtimestamp(item_at, tz=UTC), (
        "the window starts at or before the item, anchored on the accepted run"
    )


async def test_enabling_after_a_refused_poll_polls_until_an_accepted_one(
    store, monkeypatch, github_builtin, db_uri: str, caplog
) -> None:
    # A refused prompt while checks are off records an origin `succeeded` run:
    # that run is not acceptance evidence. With checks enabled and no check
    # labels, the first check has no trustworthy window and polls (no skip);
    # after an accepted poll with checks on — the accepted label it writes —
    # the next check anchors on that poll's start.
    import time as wall_time

    from omnigent.server.routes import sessions as route_sessions

    # The executor stamps run times from the wall clock; pin it to the test's
    # clock, so the check below is inside the safety net and meets no window.
    monkeypatch.setattr(
        fire_mod, "time", SimpleNamespace(time=lambda: float(NOW), monotonic=wall_time.monotonic)
    )
    caplog.set_level(logging.INFO, logger="omnigent.server.scheduled.fire")
    conversation_store, conversation_id = _real_conversation(db_uri)
    runner = _WindowRunner([(ITEM_A, NOW - 480)], conversation_id, now=NOW + 120)
    _connect(monkeypatch, runner)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    # The real check without the test suite's anchor seeding: this scenario
    # must observe the absence of acceptance evidence, not paper over it.
    check = _build_trigger_check_real(_deps(conversation_store, task_store=store))

    # A refused prompt while checks are off: an origin-succeeded run and a
    # run-time stamp, but no accepted label.
    refused = route_sessions._SessionEventDispatchResult(
        item_id=None, pending_id=None, accepted=False
    )
    monkeypatch.setattr(
        route_sessions, "_dispatch_session_event_to_runner", AsyncMock(return_value=refused)
    )
    monkeypatch.setattr(route_sessions, "_ensure_runner_session_initialized", AsyncMock())
    monkeypatch.setattr(fire_mod, "_agent_revision", AsyncMock(return_value=None))
    monkeypatch.setattr(fire_mod, "_check_timer_wake", AsyncMock())
    monkeypatch.setattr(
        route_sessions,
        "ensure_runner_connected",
        AsyncMock(side_effect=lambda **kwargs: (object(), kwargs["conv"])),
    )
    from omnigent.server.scheduled.dispatch_scheduler import StartupLease

    task = store.get(task_id)
    run = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 600,
        host_id=uuid.uuid4().hex,
        lease_seconds=600,
    )
    assert run is not None
    lease = StartupLease(store, run, now=lambda: task.next_run_at, lease_seconds=600)
    flag_off = _deps(conversation_store, task_store=store)
    flag_off.trigger_poll_resolver = _resolver(enabled=False)
    await fire_mod.ClaimedRunExecutor(flag_off).fire(task, lease)
    [refused_run] = _occurrence_runs(store, task_id)
    assert refused_run.status == "succeeded"
    assert store.get(task_id).last_run_at is not None
    saved = conversation_store.get_conversation(
        conversation_id,
        label_keys=(*trigger_check_label_keys(task_id), trigger_check_accepted_key(task_id)),
    ).labels
    assert saved == {}, "the refused poll left no acceptance evidence"

    # Checks enabled: the first check has no trustworthy window, so it cannot
    # decide — an item between the refused run's stamp and the last real poll
    # is not skipped by an empty answer.
    assert store.get(task_id).last_run_at == NOW
    assert await check(store.get(task_id), NOW + 120) is None
    reasons = [
        record.attributes["reason"]
        for record in caplog.records
        if getattr(record, "event_name", None) == "scheduled_trigger_check_inconclusive"
    ]
    assert reasons == ["no_window"]
    saved = conversation_store.get_conversation(
        conversation_id, label_keys=(SINCE_LABEL, SEEN_LABEL)
    ).labels
    assert saved == {}

    # An accepted poll with checks on writes the accepted label.
    run, _requests = await _fire_delivered(
        monkeypatch, _deps(conversation_store, task_store=store), store, task_id
    )
    run = store.get_run(run.id)
    named = parse_accepted(
        conversation_store.get_conversation(
            conversation_id, label_keys=(ACCEPTED_LABEL,)
        ).labels.get(ACCEPTED_LABEL),
        GITHUB_FP,
    )
    assert named is not None and named[0] == run.id

    # The next check anchors on that accepted poll — its window starts at the
    # poll's own start less the overlap, never at the refused run's earlier
    # stamp. An item created after the poll answers "new" and sends the poll.
    after = run.fired_at + 60
    assert named[1] == run.fired_at
    runner.items = [(ITEM_B, run.fired_at + 30)]
    # The fire stamped the real clock; the synthetic timeline resumes from the
    # accepted run's own start.
    store.update(task_id, last_run_at=run.fired_at)
    runner.now = after
    assert await check(store.get(task_id), after) is False
    query = runner.calls[-1]["params"]["arguments"]["query"]
    bound = datetime.strptime(query.rsplit("created:>=", 1)[1], "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=UTC
    )
    assert bound == datetime.fromtimestamp(run.fired_at, tz=UTC) - TRIGGER_CHECK_OVERLAP


async def test_a_late_check_write_never_overwrites_its_successor(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # The conditional write is the whole protection: a cancelled check's
    # state write may land whenever it lands — the fence is gone — and it is
    # still a no-op against the successor's newer state, because the labels
    # it expected changed underneath it.
    from omnigent.server.routes import sessions as route_sessions

    conversation_store, conversation_id = _real_conversation(db_uri)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    since_key, seen_key = trigger_check_label_keys(task_id)
    accepted_key = trigger_check_accepted_key(task_id)
    fingerprint = GITHUB_FP

    write_started = threading.Event()
    release = threading.Event()
    late_write_done = threading.Event()
    order: list[str] = []
    real_write = conversation_store.set_labels_if

    def gated_write(conversation_id_, expected, updates, deletes=()):
        # Hold the first state write — check A's — in its thread; every later
        # write, the successor's own, passes through.
        if not ({since_key, seen_key} & set(updates)):
            return real_write(conversation_id_, expected, updates, deletes)
        if write_started.is_set():
            order.append("successor")
            return real_write(conversation_id_, expected, updates, deletes)
        write_started.set()
        release.wait(10)
        order.append("cancelled-check")
        try:
            return real_write(conversation_id_, expected, updates, deletes)
        finally:
            late_write_done.set()

    conversation_store.set_labels(
        conversation_id, {accepted_key: format_accepted(fingerprint, "run-a", NOW - 180, 1)}
    )
    monkeypatch.setattr(conversation_store, "set_labels_if", gated_write)
    _connect(monkeypatch, _github_runner(_search(), conversation_id))
    store.update(task_id, last_run_at=NOW - 120)
    deps = _deps(conversation_store, task_store=store)
    check_a = _build_trigger_check_real(deps)
    pending = asyncio.create_task(check_a(store.get(task_id), NOW))

    # A's quiet answer reaches its conditional since write, which stalls in
    # its thread; A is cancelled at its deadline, with no fence to wait on.
    await asyncio.wait_for(asyncio.to_thread(write_started.wait), timeout=5)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending

    # The successor runs and writes its own state; A's write lands only after.
    monkeypatch.setattr(
        route_sessions, "_dispatch_session_event_to_runner", AsyncMock(return_value=None)
    )
    runner = _github_runner(_search(ITEM_A), conversation_id)
    _connect(monkeypatch, runner)
    store.update(task_id, last_run_at=NOW - 60)
    check_b = _build_trigger_check_real(deps)
    assert await check_b(store.get(task_id), NOW + 60) is False
    state_keys = (since_key, seen_key, accepted_key)
    successor = conversation_store.get_conversation(conversation_id, label_keys=state_keys).labels
    parsed = parse_seen(successor[seen_key], fingerprint)
    assert parsed is not None and parsed[1] == {item_key_hash(ITEM_A)}
    release.set()
    assert await asyncio.to_thread(late_write_done.wait, 10)
    assert order == ["successor", "cancelled-check"]
    saved = conversation_store.get_conversation(conversation_id, label_keys=state_keys).labels
    assert saved == successor, "the late since write changed nothing the successor wrote"


async def test_an_edited_trigger_anchors_only_on_its_own_acceptance(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # Scope A's poll is accepted and its label stands. The trigger is edited to
    # scope B, which has an unhandled item older than A's acceptance: A's
    # acceptance proves nothing about B's scope, so B's first check has no
    # trustworthy window and polls (no skip). After an accepted poll under B
    # the accepted label carries B's fingerprint, and the next check anchors on
    # B's own acceptance.

    other_config = {**GITHUB_CONFIG, "scope": "owner/other"}
    other_prompt = _generated_prompt(other_config)
    other_fp = trigger_config_fingerprint(other_config)
    assert other_fp != GITHUB_FP

    conversation_store, conversation_id = _real_conversation(db_uri)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    since_key, seen_key = trigger_check_label_keys(task_id)
    accepted_key = trigger_check_accepted_key(task_id)
    check = _build_trigger_check_real(_deps(conversation_store, task_store=store))

    # An accepted poll under A while checks are on: the accepted label carries
    # A's fingerprint, anchored ten minutes ago.
    flag_on = _deps(conversation_store, task_store=store)
    await _fire_delivered(monkeypatch, flag_on, store, task_id)
    seeded = parse_accepted(
        conversation_store.get_conversation(
            conversation_id, label_keys=(accepted_key,)
        ).labels.get(accepted_key),
        GITHUB_FP,
    )
    assert seeded is not None, "A's accepted poll wrote its anchor"

    # Edit the trigger to scope B; its item is older than A's acceptance.
    store.update(task_id, prompt=other_prompt)
    item_at = seeded[1] - 1800
    runner = _WindowRunner([(ITEM_B, item_at)], conversation_id, now=NOW + 60)
    _connect(monkeypatch, runner)
    store.update(task_id, last_run_at=NOW - 120)

    # B's first check has no trustworthy window — A's acceptance does not
    # transfer — so it polls without skipping, and B's older item is not
    # silently covered by an empty answer.
    assert await check(store.get(task_id), NOW + 60) is None
    assert runner.calls == [], "no window, no source search to trust"

    # An accepted poll under B replaces the accepted label with B's own.
    b_run, _requests = await _fire_delivered(monkeypatch, flag_on, store, task_id)
    b_run = store.get_run(b_run.id)
    rebased = parse_accepted(
        conversation_store.get_conversation(
            conversation_id, label_keys=(accepted_key,)
        ).labels.get(accepted_key),
        other_fp,
    )
    assert rebased is not None and rebased[0] == b_run.id, "B has its own anchor"

    # The next check anchors on B's acceptance: the item B created after that
    # poll answers "new" and sends the poll, bounded by B's own start.
    after = b_run.fired_at + 60
    runner.items = [(ITEM_B, b_run.fired_at + 30)]
    runner.now = after
    store.update(task_id, last_run_at=b_run.fired_at)
    assert await check(store.get(task_id), after) is False
    query = runner.calls[-1]["params"]["arguments"]["query"]
    bound = datetime.strptime(query.rsplit("created:>=", 1)[1], "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=UTC
    )
    assert bound == datetime.fromtimestamp(b_run.fired_at, tz=UTC) - TRIGGER_CHECK_OVERLAP
    del since_key, seen_key


@pytest.mark.parametrize("retirement", ["sweep", "forget"])
async def test_a_retired_checks_delayed_write_cannot_overwrite_its_successor(
    store, monkeypatch, github_builtin, db_uri: str, retirement
) -> None:
    # A retired check's delayed write must not replace its successor's state.
    conversation_store, conversation_id = _real_conversation(db_uri)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    since_key, seen_key = trigger_check_label_keys(task_id)
    accepted_key = trigger_check_accepted_key(task_id)
    fingerprint = GITHUB_FP

    write_started = threading.Event()
    release = threading.Event()
    write_finished = threading.Event()
    order: list[str] = []
    real_write = conversation_store.set_labels_if

    def gated_write(conversation_id_, expected, updates, deletes=()):
        # Hold the first state write — check A's — in its thread; every later
        # write, the successor's own, passes through.
        if not ({since_key, seen_key} & set(updates)):
            return real_write(conversation_id_, expected, updates, deletes)
        if write_started.is_set():
            return real_write(conversation_id_, expected, updates, deletes)
        write_started.set()
        release.wait(5)
        order.append("retired-check")
        written = real_write(conversation_id_, expected, updates, deletes)
        write_finished.set()
        return written

    conversation_store.set_labels(
        conversation_id, {accepted_key: format_accepted(fingerprint, "run-a", NOW - 180, 1)}
    )
    monkeypatch.setattr(conversation_store, "set_labels_if", gated_write)
    _connect(monkeypatch, _github_runner(_search(), conversation_id))
    store.update(task_id, last_run_at=NOW - 120)
    deps = _deps(conversation_store, task_store=store)

    # Check A runs through the real scheduler entry: its quiet answer reaches
    # the conditional since write, which stalls in its thread.
    checks_on = {"enabled": True}
    scheduler, clock = _scheduler(
        store, trigger_check=_build_trigger_check_real(deps), enabled=lambda: checks_on["enabled"]
    )
    task = store.get(task_id)
    clock["now"] = task.next_run_at
    await scheduler.poll_once()
    await asyncio.wait_for(asyncio.to_thread(write_started.wait), timeout=5)

    # The retirement removes the check's tracking entry — the sweep a disabled
    # trigger gets, or the forget an edit or deletion applies — while the
    # write is still in flight. The sweep is driven by flipping the flag the
    # resolver reads, as production would.
    if retirement == "sweep":
        checks_on["enabled"] = False
        scheduler._sweep_trigger_checks(clock["now"])
    else:
        scheduler._forget_trigger_check(task)
    assert (task.workspace_id, task.id) not in scheduler._trigger_checks

    # The successor starts and writes its own state — its item is new — while
    # A's write is still held in its thread.
    runner = _github_runner(_search(ITEM_A), conversation_id)
    _connect(monkeypatch, runner)
    check_b = _build_trigger_check_real(deps)
    assert await check_b(store.get(task_id), NOW + 60) is False
    successor_state = conversation_store.get_conversation(
        conversation_id, label_keys=(since_key, seen_key)
    ).labels
    parsed = parse_seen(successor_state[seen_key], fingerprint)
    assert parsed is not None and parsed[1] == {item_key_hash(ITEM_A)}, "B wrote its state"

    # A's delayed write finally runs: the seen label it expected absent now
    # holds the successor's record, so the write is a no-op — the successor's
    # state survives, and A's since anchor never lands.
    release.set()
    await asyncio.wait_for(asyncio.to_thread(write_finished.wait), timeout=5)
    after = conversation_store.get_conversation(
        conversation_id, label_keys=(since_key, seen_key)
    ).labels
    assert after == successor_state, "the successor's state survived the delayed write"


async def test_an_incomplete_marker_is_retried_once_per_safety_window(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # The bounded retry: a transient incompleteness — an index-lag blip —
    # writes the marker, and checks inside one safety-net window send their
    # poll with no source call. Once the window has passed, the next check
    # retries the search from the marker's bound: a complete empty answer
    # over it resolves the marker — the since anchor takes over and the poll
    # is skipped — while an incomplete retry refreshes the marker's clock and
    # the window starts again.
    conversation_store, conversation_id = _real_conversation(db_uri)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    since_key, seen_key = trigger_check_label_keys(task_id)
    accepted_key = trigger_check_accepted_key(task_id)
    fingerprint = GITHUB_FP
    settings = _resolver(True).resolve(store.get(task_id), NOW)
    window = settings.check_max_skip_seconds

    conversation_store.set_labels(
        conversation_id, {accepted_key: format_accepted(fingerprint, "run-a", NOW - 180, 1)}
    )
    store.update(task_id, last_run_at=NOW - 60)

    # The first search answers incomplete: the marker stands.
    partial = json.dumps({"total_count": 30, "items": [{"html_url": ITEM_A}]})
    runner = _github_runner(partial, conversation_id)
    _connect(monkeypatch, runner)
    assert (
        await _build_trigger_check_real(_deps(conversation_store, task_store=store))(
            store.get(task_id), NOW
        )
        is False
    )
    marker = parse_seen(
        conversation_store.get_conversation(conversation_id, label_keys=(seen_key,)).labels.get(
            seen_key
        ),
        fingerprint,
    )
    assert marker is not None and marker[2] == 0, "the incomplete marker stands"

    # Inside the safety window the poll is sent with no source call at all.
    def search_calls():
        return [call for call in runner.calls if call["method"] == "tools/call"]

    searches = len(search_calls())
    assert (
        await _build_trigger_check_real(_deps(conversation_store, task_store=store))(
            store.get(task_id), NOW + 60
        )
        is None
    )
    assert len(search_calls()) == searches, "no retry inside the safety window"

    # A still-incomplete retry after the window refreshes the marker's clock:
    # the window restarts, and the search stayed at the marker's bound. The
    # safety-net poll that the window's passing also fired stamped the task's
    # run time, so the check after it is wanted again.
    after_window = NOW + window + 60
    store.update(task_id, last_run_at=after_window - 60)
    assert (
        await _build_trigger_check_real(_deps(conversation_store, task_store=store))(
            store.get(task_id), after_window
        )
        is False
    )
    assert len(search_calls()) == searches + 1, "exactly one retry per window"
    refreshed = parse_seen(
        conversation_store.get_conversation(conversation_id, label_keys=(seen_key,)).labels.get(
            seen_key
        ),
        fingerprint,
    )
    assert refreshed is not None and refreshed[2] == 0
    assert refreshed[0] == datetime.fromtimestamp(after_window, tz=UTC)
    assert (
        await _build_trigger_check_real(_deps(conversation_store, task_store=store))(
            store.get(task_id), after_window + 60
        )
        is None
    )
    assert len(search_calls()) == searches + 1, "the refreshed clock holds the next window"

    # The next window's retry answers complete and empty: the marker resolves,
    # the since anchor takes over, and the poll is skipped.
    quiet = _github_runner('{"total_count": 0, "items": []}', conversation_id)
    _connect(monkeypatch, quiet)
    second_window = after_window + window + 60
    store.update(task_id, last_run_at=second_window - 60)
    assert (
        await _build_trigger_check_real(_deps(conversation_store, task_store=store))(
            store.get(task_id), second_window
        )
        is True
    )
    saved = conversation_store.get_conversation(
        conversation_id, label_keys=(since_key, seen_key)
    ).labels
    assert since_key in saved, "the empty proof wrote the since anchor"
    assert seen_key not in saved, "the marker was resolved"


@pytest.mark.parametrize("missing", ["inherited-default"])
async def test_a_store_without_conditional_writes_never_checks(
    store, monkeypatch, github_builtin, db_uri: str, missing
) -> None:
    # A store without the conditional write primitive cannot record a check's
    # state without racing a successor's, so its checks are inconclusive: the
    # poll is sent, no search runs, and nothing is written. The shape caught
    # before any runner I/O is the base class's raising default — every
    # ConversationStore subclass defines the method, so a missing-attribute
    # check never fires for one.
    from omnigent.stores.conversation_store import ConversationStore

    conversation_store, conversation_id = _real_conversation(db_uri)

    class inherited(conversation_store.__class__):
        # The base default, un-overridden: the gate must catch it.
        set_labels_if = ConversationStore.set_labels_if

    target = inherited.__new__(inherited)
    try:
        task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
        # A valid window — the accepted anchor — so the decline comes from the
        # missing primitive alone, never from an earlier no-window refusal.
        conversation_store.set_labels(
            conversation_id,
            {
                trigger_check_accepted_key(task_id): format_accepted(
                    GITHUB_FP, "run-a", NOW - 180, 1
                )
            },
        )
        runner = _github_runner(_search(ITEM_A), conversation_id)
        lookup = _connect(monkeypatch, runner)
        store.update(task_id, last_run_at=NOW - 120)
        outcome = await _build_trigger_check_real(_deps(target, task_store=store))(
            store.get(task_id), NOW
        )
        assert outcome is None
        lookup.assert_not_awaited()
        assert runner.calls == [], "no runner request was made"
        saved = conversation_store.get_conversation(
            conversation_id,
            label_keys=(*trigger_check_label_keys(task_id), trigger_check_accepted_key(task_id)),
        ).labels
        assert set(saved) == {trigger_check_accepted_key(task_id)}, (
            "nothing was written beyond the seeded anchor"
        )
    finally:
        # The deleted attribute belongs to the class; restore it for the rest
        # of the suite.
        monkeypatch.undo()


async def test_a_raising_feature_provider_means_off_for_that_call(
    store, monkeypatch, caplog
) -> None:
    # The feature provider is read first and guarded: one that raises means
    # the feature is off for that call — a due poll is never stopped and a
    # delivered prompt is never failed by the flag's own provider — and the
    # failure is logged once per pass, not per trigger.
    caplog.set_level(logging.WARNING)
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    first = _task(store, seed="raising-flag-a")
    second = _task(store, seed="raising-flag-b")

    def explode():
        raise RuntimeError("provider exploded")

    resolver = _resolver(enabled=explode)
    assert resolver.resolve(first, NOW).check_enabled is False
    assert resolver.resolve(second, NOW).check_enabled is False

    def raised():
        return [
            record
            for record in caplog.records
            if record.getMessage().startswith("The trigger check feature provider raised")
        ]

    # One log per poll pass, not per trigger: two triggers in the same pass
    # log once, and the next pass logs again.
    assert len(raised()) == 1, "logged once per pass, not per trigger"
    assert resolver.resolve(first, NOW + 60).check_enabled is False
    assert len(raised()) == 2, "the next pass logs again"


async def test_acceptance_bookkeeping_failure_never_fails_the_delivered_prompt(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # Evidence only: an error while recording an accepted poll — at the store
    # boundary the recording writes through — is logged and swallowed, so the
    # delivered prompt's run is never marked failed by its own bookkeeping.
    conversation_store, conversation_id = _real_conversation(db_uri)
    task_id = _task(store, prompt=GITHUB_PROMPT, session_id=conversation_id).id
    accepted_key = trigger_check_accepted_key(task_id)
    real_write = conversation_store.set_labels
    attempted: list[str] = []

    def exploding_write(conversation_id_, labels, *args, **kwargs):
        # The acceptance record is a plain label write of the accepted key.
        if accepted_key in labels:
            attempted.append(accepted_key)
            raise RuntimeError("bookkeeping exploded")
        return real_write(conversation_id_, labels, *args, **kwargs)

    monkeypatch.setattr(conversation_store, "set_labels", exploding_write)
    deps = _deps(conversation_store, task_store=store)
    await _fire_delivered(monkeypatch, deps, store, task_id)
    assert attempted == [accepted_key], "the acceptance write was reached and failed"
    [delivered] = _occurrence_runs(store, task_id)
    assert delivered.status == "succeeded", "the delivered prompt's run stands"


async def test_a_shared_session_with_an_editor_still_checks(
    store, monkeypatch, github_builtin, db_uri: str
) -> None:
    # Server-first rollout owns the label provenance: once every server
    # replica rejects client writes to the three reserved prefixes — which it
    # does from this version — no client can forge coverage labels, so a
    # shared session keeps its checks: the editor's presence costs nothing,
    # and no per-check permission read happens at all. The editor's write
    # itself is refused by the labels route, not by the check.
    conversation_store, conversation_id = _real_conversation(db_uri)
    runner = _github_runner('{"total_count": 0, "items": []}', conversation_id)
    _connect(monkeypatch, runner)
    task = _task(store, prompt=GITHUB_PROMPT, user_id="owner-1", session_id=conversation_id)
    since_key, _seen_key = trigger_check_label_keys(task.id)
    # The owner's since anchor: quiet source, nothing new.
    conversation_store.set_labels(conversation_id, {since_key: format_since(NOW - 180, GITHUB_FP)})
    permissions = _Permissions(
        grants=[
            SimpleNamespace(user_id="editor-1", conversation_id=conversation_id, level=LEVEL_EDIT)
        ]
    )

    outcome = await anchored_trigger_check(
        _deps(conversation_store, task_store=store, permission_store=permissions),
        _resolver(True),
    )(task, NOW)

    assert outcome is True, "the shared session's check skipped on the owner's anchor"
    # The check never consulted the grants: the reserved namespaces, not a
    # permission read, carry the provenance.
    assert permissions.grant_lookups == []


async def test_an_overflow_markers_owed_polls_survive_a_smaller_answer(
    store, monkeypatch, db_uri: str, caplog
) -> None:
    # A smaller answer cannot discharge an overflow marker's remaining poll debt.
    conversation_store, conversation_id = _real_conversation(db_uri)
    prompt = _scoped_prompt("a, b, c, d")
    fingerprint = trigger_config_fingerprint(parse_trigger_config(prompt))
    keys = {scope: tuple(f"{scope}#{n}" for n in range(10)) for scope in ("a", "b", "c", "d")}
    runner = _ScriptedRunner(
        {scope: _scope_reply(skeys) for scope, skeys in keys.items()},
        session_id=conversation_id,
    )
    _connect(monkeypatch, runner)
    register_trigger_check_adapter("fake", _ScopedAdapter())
    task_id = _task(store, prompt=prompt, session_id=conversation_id).id
    # The accepted poll the task's last delivered run implies: the anchor the
    # stateless task needs, seeded explicitly.
    conversation_store.set_labels(
        conversation_id,
        {
            trigger_check_accepted_key(task_id): format_accepted(
                fingerprint, "anchor-seed", store.get(task_id).last_run_at, 0
            )
        },
    )
    check = _build_trigger_check_real(_deps(conversation_store, task_store=store))
    task = store.get(task_id)

    def marker_state():
        saved = conversation_store.get_conversation(
            conversation_id, label_keys=(SEEN_LABEL,)
        ).labels
        return parse_seen(saved[SEEN_LABEL], fingerprint)

    # The forty-key burst answers "new" and records the four-poll marker.
    assert await check(task, NOW) is False
    import logging as _logging

    _logging.getLogger("omnigent.server.scheduled.fire").setLevel(_logging.INFO)
    caplog.set_level(_logging.INFO)
    marker = marker_state()
    assert marker is not None and marker[1] == frozenset() and marker[2] == 4

    # One acceptance, then the answer shrinks to a single key.
    await _deliver_accepted_prompt(store, conversation_store, conversation_id, task_id)
    runner.replies = {scope: _scope_reply((f"{scope}#0",)) for scope in ("a", "b", "c", "d")}
    searches = len([c for c in runner.calls if c["method"] == "tools/call"])
    assert await check(store.get(task_id), NOW + 120) is False
    still = marker_state()
    assert still == marker, "the debt, its base and its bound stay frozen"
    assert len([c for c in runner.calls if c["method"] == "tools/call"]) == searches, (
        "the owed polls freeze before any search"
    )

    # Three more acceptances cover the four owed polls; only then may the
    # answer replace the marker, and its one new key polls again.
    for _ in range(3):
        await _deliver_accepted_prompt(store, conversation_store, conversation_id, task_id)
    assert await check(store.get(task_id), NOW + 240) is False
    replaced = marker_state()
    assert replaced is not None
    assert replaced[1] == {item_key_hash(f"{scope}#0") for scope in ("a", "b", "c", "d")}


@pytest.mark.parametrize("failure", ["http-error", "timeout"])
async def test_a_failing_real_check_never_polls_faster_than_the_base_interval(
    store, monkeypatch, github_builtin, failure: str
) -> None:
    # The real checker answers a runner HTTP failure or a timeout as undecided,
    # not as new items: under a 30-second cadence over the 120-second base, no
    # full poll goes out until the base interval has passed since the last one.
    runner = _github_runner(_search())
    if failure == "http-error":
        runner.status = 500
    else:
        monkeypatch.setattr(fire_mod, "TRIGGER_CHECK_TIMEOUT_SECONDS", 0.2)
        runner.delay = 1.0
    _connect(monkeypatch, runner)
    last_poll = NOW + 520
    task = _task(store, prompt=GITHUB_PROMPT, last_run_at=last_poll)
    scheduler, clock = _scheduler(
        store, trigger_check=None, hook=lambda _task: TriggerPollSettings(check_seconds=30)
    )
    scheduler._trigger_check = anchored_trigger_check(
        _deps(_Conversations(), task_store=store), scheduler._trigger_poll
    )
    fire = AsyncMock()
    scheduler._on_fire = fire

    fired_at = None
    clock["now"] = task.next_run_at
    for _ in range(6):
        await scheduler.poll_once()
        await _drain(scheduler)
        await _settle_checks(scheduler)
        await scheduler.poll_once()
        await _drain(scheduler)
        if fire.await_count:
            fired_at = clock["now"]
            break
        clock["now"] = store.get(task.id).next_run_at
    assert fired_at is not None, "the undecided checks still poll once the interval passes"
    assert fired_at - last_poll >= TRIGGER_POLL_SECONDS, "no full poll before the base interval"
    assert runner.calls, "the real check reached the runner and failed there"


async def test_a_check_cadence_never_speeds_full_polls(store, monkeypatch) -> None:
    # With a 30-second check cadence over a 120-second base: a nothing-new
    # check skips every 30 seconds; a new item is polled at the first check
    # that sees it; repeated undecided checks produce at most one poll per
    # base interval — the undecided ones wait — and the safety net still
    # forces a poll at its window.
    register_trigger_check_adapter("fake", _FakeAdapter(False))
    # The clock is frozen at NOW, so the task's first due time is NOW + 600.
    # A poll at NOW + 520 leaves the base interval unpassed when the
    # undecided check looks at NOW + 630.
    task = _task(store, last_run_at=NOW + 520)
    outcomes: list[bool | BaseException] = []

    async def check(task, now):
        outcome = outcomes.pop(0) if outcomes else True
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    scheduler, clock = _scheduler(
        store, trigger_check=check, hook=lambda _task: TriggerPollSettings(check_seconds=30)
    )
    fire = AsyncMock()
    scheduler._on_fire = fire
    base = task.next_run_at
    assert base == NOW + 600

    # A nothing-new check at the first due time skips.
    clock["now"] = base
    outcomes.append(True)
    await scheduler.poll_once()
    await _drain(scheduler)
    await _settle_checks(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_not_awaited()
    assert store.get(task.id).next_run_at == base + 30, "the cadence moved the due time"

    # An undecided check within the base interval neither polls nor records.
    # The fallback's store write runs off the loop thread, as the scheduler's
    # other store writes do.
    loop_thread = threading.get_ident()
    write_threads: list[int] = []
    real_skip = store.skip_scheduled_occurrence

    def observing_skip(task, *, now, next_run_at):
        write_threads.append(threading.get_ident())
        return real_skip(task, now=now, next_run_at=next_run_at)

    monkeypatch.setattr(store, "skip_scheduled_occurrence", observing_skip)
    clock["now"] = base + 30
    outcomes.append(RuntimeError("source unreachable"))
    await scheduler.poll_once()
    await _drain(scheduler)
    await _settle_checks(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_not_awaited()
    assert write_threads and all(t != loop_thread for t in write_threads), (
        "the fallback's store write ran off the loop"
    )
    assert store.get(task.id).next_run_at == base + 60

    # A new item polls at the first check that sees it.
    clock["now"] = base + 60
    outcomes.append(False)
    await scheduler.poll_once()
    await _drain(scheduler)
    await _settle_checks(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_awaited_once()
    [run] = _occurrence_runs(store, task.id)
    assert run.scheduled_at == base + 60


async def test_the_cadence_lookup_never_certifies_on_the_loop(store, monkeypatch) -> None:
    # The cadence lookup certifies the prompt off the loop — the fingerprint
    # hashes the body — and caches it per trigger until the prompt changes.
    loop_thread = threading.get_ident()
    cert_threads: list[int] = []

    real_certifiable = fire_mod.trigger_prompt_certifiable

    def observing_certifiable(prompt):
        cert_threads.append(threading.get_ident())
        return real_certifiable(prompt)

    monkeypatch.setattr(fire_mod, "trigger_prompt_certifiable", observing_certifiable)
    import omnigent.server.scheduled.dispatch_scheduler as scheduler_mod

    monkeypatch.setattr(scheduler_mod, "trigger_prompt_certifiable", observing_certifiable)
    task = _task(store, prompt=GITHUB_PROMPT)
    scheduler, clock = _scheduler(
        store,
        trigger_check=AsyncMock(return_value=True),
        hook=lambda _task: TriggerPollSettings(check_seconds=30),
    )
    clock["now"] = task.next_run_at

    cadence = await scheduler._check_seconds(task, clock["now"])
    assert cadence == 30
    assert cert_threads and all(t != loop_thread for t in cert_threads), (
        "the certification ran off the loop"
    )
    # The cached read does no certification work at all.
    cert_threads.clear()
    assert await scheduler._check_seconds(task, clock["now"]) == 30
    assert cert_threads == []
    # An edited prompt is certified again, and an edit that breaks the header
    # turns the cadence off.
    edited = store.update(task.id, prompt=GITHUB_PROMPT + "\nAlso label it.")
    assert await scheduler._check_seconds(edited, clock["now"]) == 0
    assert len(cert_threads) == 1 and cert_threads[0] != loop_thread

    # The prompt's identity hash runs off the loop too, and a prompt longer than
    # any certifiable one is ruled out by its length with no hashing at all.
    hash_threads: list[int] = []

    class _Recording(str):
        def __hash__(self) -> int:
            hash_threads.append(threading.get_ident())
            return str.__hash__(self)

    observed = replace(store.get(task.id), prompt=_Recording(GITHUB_PROMPT))
    cert_threads.clear()
    assert await scheduler._check_seconds(observed, clock["now"]) == 30
    assert hash_threads and all(t != loop_thread for t in hash_threads), (
        "the identity hash ran off the loop"
    )
    hash_threads.clear()
    cert_threads.clear()
    oversized = replace(observed, prompt=_Recording(GITHUB_PROMPT + "x" * (200 * 1024)))
    assert await scheduler._check_seconds(oversized, clock["now"]) == 0
    assert hash_threads == [] and cert_threads == [], "an oversized prompt is never hashed"


def test_key_bytes_are_bounded_without_encoding_an_over_long_key() -> None:
    # The byte bound counts UTF-8, stops at the first key past it, and refuses a
    # key with more characters than the bound has bytes before encoding it.
    from omnigent.server.scheduled.trigger_check import (
        TRIGGER_CHECK_MAX_RESULT_BYTES,
        part_within_bounds,
    )

    encoded: list[int] = []

    class _Key(str):
        def encode(self, *args, **kwargs):
            encoded.append(len(self))
            return str.encode(self, *args, **kwargs)

    half = TRIGGER_CHECK_MAX_RESULT_BYTES // 2
    assert part_within_bounds(["é" * half]), "two-byte characters up to the bound fit"
    assert not part_within_bounds(["é" * (half + 1)]), "but one more is over in bytes"
    assert not part_within_bounds([_Key("x" * (TRIGGER_CHECK_MAX_RESULT_BYTES + 1)), _Key("y")])
    assert encoded == [], "the over-long key and the keys after it were never encoded"
