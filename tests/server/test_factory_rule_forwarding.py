"""A rule watcher's forward reaches the Lead once, as its receipt's turn.

Forwards run through the real events route from the rule watcher's own session; only the
runner is stubbed. A provider whose watcher isn't live has only its refusal here, and its
first line is tested below the route.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, update

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import SqlProject, current_workspace_id
from omnigent.errors import ErrorCode
from omnigent.factory.beta.acceptance import (
    DeliveryReason,
    PendingDelivery,
)
from omnigent.factory.beta.connection_rules import (
    ConnectionAccountRef,
    ConnectionRule,
    ConnectionRuleStore,
    parse_first_line,
)
from omnigent.factory.beta.kinds import COUNTER_KIND_CODE, DOC_KINDS, PROJECT_DOC_CAP
from omnigent.factory.beta.repair_checkpoint import carried_checkpoint
from omnigent.factory.beta.slack_forwarding import (
    ALREADY_FORWARDED,
    UNRECOGNIZED_FIRST_LINE,
    WAKE_LIMIT,
)
from omnigent.factory.beta.slack_manager import ensure_manager
from omnigent.factory.connection_deliveries import CAP_CONNECTION_DELIVERY_NOTICE
from omnigent.factory.connectors.jira import browse_url
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.managed_tasks import (
    PROVIDERS,
    WatcherTarget,
    first_line_source,
    first_line_text,
)
from omnigent.factory.session_messaging import FORWARDING_UNAVAILABLE, MANAGER_TARGET_LABEL
from omnigent.inner.native_attachments import framework_notices
from omnigent.planes.http_client import HttpTurnDelivery
from omnigent.planes.inprocess import InProcessTurnDelivery
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.feature_flags import Feature
from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL, TURN_LEVEL_CAP_LABEL
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.tools.builtins.session_message import SESSION_MESSAGE_MAX_CHARS
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import _damage
from tests.factory.test_connection_first_line import SITE
from tests.server.helpers import create_test_session, register_test_runner
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.test_factory_accept_page import (
    _write_rule,
    project_rows,
    receipts,
    work_statements,
)
from tests.server.test_factory_beta_slack_forwarding import _fake_runner, _fire
from tests.server.test_factory_beta_slack_forwarding import manager as manager
from tests.server.test_factory_beta_slack_link import _fire as fire_watcher
from tests.server.test_factory_beta_slack_link import _reply
from tests.server.test_factory_beta_slack_link import make as make
from tests.server.test_factory_connection_rule_ownership import _task

pytestmark = pytest.mark.asyncio

#: Each provider's rule source, and the events its watcher reads.
SOURCES = {
    "github": ({"repository": "example/widgets", "repository_id": 1}, "issue_opened"),
    "jira": ({"project": "EXAMPLE", "project_id": "10001", "site_url": SITE}, "issue_created"),
}
READY = {"session_init_protocol_version": 2, "terminal_ready": True}


@dataclass
class Outcome:
    """A forward's answer: accepted, or refused with its error code and message."""

    accepted: bool
    code: str | None = None
    message: str = ""


@dataclass
class Watcher:
    """A rule and its watcher, forwarding to the project's Lead through a stubbed runner."""

    env: Any
    rule: ConnectionRule
    task_id: str
    source: str
    headers: dict[str, str]
    sent: list[dict[str, Any]]

    @property
    def provider(self) -> str:
        return self.rule.provider

    def line(self, number: int, *, source: str | None = None, event: str | None = None) -> str:
        definition = PROVIDERS[self.provider]
        scope, watched = SOURCES[self.provider]
        name = source or scope[definition.source_name]
        url = (
            f"https://github.com/{name}/issues/{number}"
            if self.provider == "github"
            else browse_url(SITE, f"{name}-{number}")
        )
        return first_line_text(definition, name, str(number), event or watched, url)

    def message(self, number: int, body: str = "Widgets crash on start") -> str:
        return f"{self.line(number)}\nAuthor: someone\n{body}"

    def current(self) -> ConnectionRule:
        rule = ConnectionRuleStore(self.env.beta).get(self.rule.project_id, self.rule.id)
        assert rule is not None
        return rule

    async def forward(self, message: str) -> Outcome:
        """Send *message* as the watcher does, through the events route."""
        response = await self.env.client.post(
            "/v1/sessions/lead/events",
            headers=self.headers,
            json={"type": "session_message", "data": {"message": message}},
        )
        if response.is_success:
            assert response.json() == {"queued": True}
            return Outcome(True)
        error = response.json()["error"]
        return Outcome(False, error["code"], error["message"])

    def status_line(self, code: str) -> str:
        provider = PROVIDERS[self.provider]
        return (
            f"{provider.name} {first_line_source(provider, self.rule.source_scope)} status {code}"
        )

    async def report(self, code: str) -> httpx.Response:
        """Send the status line for *code* as the watcher does, through the events route."""
        return await self.env.client.post(
            "/v1/sessions/lead/events",
            headers=self.headers,
            json={"type": "session_message", "data": {"message": self.status_line(code)}},
        )

    async def health(self) -> dict[str, Any]:
        """The rule's health as Connections shows it to the project's owner."""
        route = f"/v1/projects/{self.rule.project_id}/connections/rules/{self.rule.id}"
        response = await self.env.client.get(route)
        assert response.status_code == 200, response.text
        return response.json()["health"]

    def receipts(self) -> dict[str, PendingDelivery]:
        """The rule's receipts by item."""
        saved = receipts(self.env.beta, self.rule)
        records = [PendingDelivery.from_payload(doc.payload) for doc in saved]
        return {record.item_id: record for record in records}

    def lead_turns(self, text: str) -> list[dict[str, Any]]:
        """What the Lead's runner was sent that mentions *text*."""
        return [body for body in self.sent if text in json.dumps(body)]


@pytest.fixture(params=["github"])
async def watcher(request: Any, manager: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    env = manager
    provider = request.param.removesuffix("-not-live")
    live = PROVIDERS[provider].live
    owner = env.factory.project(env.project).user_id
    scope, event = SOURCES[provider]
    rule = ConnectionRule(
        id=uuid.uuid4().hex,
        project_id=env.project,
        provider=provider,
        provider_instance="example",
        source_scope=scope,
        scope_key=f"{provider}:1",
        account_ref=ConnectionAccountRef("example", owner),
        events=[event],
        filters={},
        desired_state="active",
        revision=1,
        # A watcher that can't start names a task as a started one would.
        manager_task_id=None if live else _task(env.tasks, owner=owner).id,
        created_by=owner,
        created_at=1,
        request_key=uuid.uuid4().hex,
    )
    rules = ConnectionRuleStore(env.beta)
    assert rules.put(rule)
    source, headers = env.source, env.headers
    if live:
        target = WatcherTarget(env.project, rule.id, "connection_rule", provider)
        project = env.factory.project(env.project)
        started = await asyncio.to_thread(
            ensure_manager,
            env.factory,
            project,
            target,
            env.agent_id,
            placement=env.placement,
            team=None,
            actor=owner,
        )
        await _fire(env, started["manager_task_id"])
        source = env.tasks.get(started["manager_task_id"]).session_id
        assert source is not None
        headers = {**_bind_runner(env.db_uri, source), ORCHESTRATION_SOURCE_HEADER: source}
    current = rules.get(env.project, rule.id)
    assert current is not None and current.manager_task_id is not None
    sent: list[dict[str, Any]] = []
    ready = {"/v1/sessions": httpx.Response(201, json=READY)}
    runner = _fake_runner(monkeypatch, sent, ready)
    env.conversations.update_conversation(env.router, harness_override="claude-native")
    env.conversations.set_runner_id(env.router, "lead-runner")
    register_test_runner(env.app, "lead-runner", capabilities=[CAP_CONNECTION_DELIVERY_NOTICE])
    try:
        yield Watcher(env, current, current.manager_task_id, source, headers, sent)
    finally:
        await runner.aclose()


def turn_caps_on(app: Any) -> None:
    """Turn on forwarded turns' level caps in the deployment's feature flags."""
    flags = app.state.feature_flags
    app.state.feature_flags = replace(
        flags, enabled_features=flags.enabled_features | {Feature.FACTORY_FORWARDED_TURN_CAPS}
    )


def spend_receipt_writes(beta: Any, project_id: str) -> list[float]:
    """Spend the real limiter's receipt write tokens for *project_id* with its clock held;
    moving the returned clock refills them."""
    clock = [time.time()]
    beta._limits._clock = lambda: clock[0]
    spec = DOC_KINDS["pending_delivery"]
    bucket = ("doc", current_workspace_id(), project_id, spec.code)
    beta._limits.take(bucket, spec.writes_per_second, spec.burst, spec.burst)
    return clock


def assert_not_delivered(watcher: Watcher, outcome: Outcome, code: str, message: str) -> None:
    """*outcome* was refused with *code* and *message*, and the Lead was sent nothing."""
    assert (outcome.accepted, outcome.code, outcome.message) == (False, code, message)
    assert watcher.lead_turns("Widgets crash") == []
    assert all(record.state != "delivered" for record in watcher.receipts().values())


@pytest.mark.parametrize("notice", [True, False], ids=["notice", "older-runner"])
async def test_a_forward_reaches_the_lead_once_as_its_receipts_turn(
    watcher: Watcher, notice: bool
) -> None:
    """A forward the Lead's session saves without answering stays pending. Later forwards of
    the same item go to that session under the same id, even once the owner moves the Lead to
    another session, so only the first takes the turn. A runner too old for the notice still
    takes it once, as an ordinary message."""
    env = watcher.env
    if not notice:
        register_test_runner(env.app, "lead-runner", capabilities=[])
    host = env.conversations.get_conversation(env.router).host_id
    assert host is not None
    # The Lead's host sleeps and its runner isn't connected, so its turn is saved unanswered.
    env.conversations.set_host_id(env.router, uuid.uuid4().hex)
    env.conversations.clear_runner_id(env.router)
    waiting = await watcher.forward(watcher.message(1))
    assert (waiting.accepted, waiting.code) == (False, ErrorCode.FACTORY_ROUTER_UNAVAILABLE)
    [pending] = watcher.receipts().values()
    turn_id = pending.dedup_key[:32]
    assert pending.state == "pending" and env.conversations.get_item(env.router, turn_id)
    moved = (await create_test_session(env.client))["id"]
    env.conversations.set_conversation_project(moved, env.project)
    env.conversations.set_host_id(moved, host, workspace="/home/owner")
    env.conversations.set_labels(moved, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
    assert env.factory.identities.set_active_session(env.project, LEAD_IDENTITY_UUID, moved)
    again = await watcher.forward(watcher.message(1))
    assert (again.accepted, again.code) == (False, ErrorCode.FACTORY_ROUTER_UNAVAILABLE)
    assert env.conversations.get_item(moved, turn_id) is None
    env.conversations.set_host_id(env.router, host)
    env.conversations.set_runner_id(env.router, "lead-runner")
    assert (await watcher.forward(watcher.message(1))).accepted
    [record] = watcher.receipts().values()
    assert record.state == "delivered" and record.dedup_key == pending.dedup_key
    assert env.conversations.get_item(moved, turn_id) is None
    await poll_until_async(lambda: bool(watcher.lead_turns("Widgets crash")), timeout_s=5)
    [body] = watcher.lead_turns("Widgets crash")
    [content] = [part["text"] for part in body["content"] if part.get("type") == "input_text"]
    rule = watcher.rule
    # The server's own lines name the item by the rule's link; the watcher's text stays fenced.
    assert content.startswith(f"[Message from session {watcher.source}]\n")
    assert f"connection {rule.id}.\nItem: {parse_first_line(rule, watcher.line(1)).url}\n" in (
        content
    )
    assert "<<<CONNECTION_EVENT\n" + watcher.message(1) + "\nCONNECTION_EVENT>>>" in content
    notices = "\n".join(framework_notices(body["content"]))
    assert (f'Connection: "{rule.id}"' in notices) is notice
    assert (f'Delivery record: "{record.dedup_key}"' in notices) is notice
    assert (f'Provider: "{watcher.provider}"' in notices) is notice
    saved = env.conversations.get_item(env.router, record.dedup_key[:32])
    assert saved is not None and saved.created_by == rule.account_ref.principal_user_id


@pytest.mark.parametrize("held", [False, True], ids=["never-saved", "saved"])
async def test_a_retry_after_the_lead_moved_projects_stays_in_the_receipts_project(
    watcher: Watcher, held: bool
) -> None:
    """The first send's answer is unknown. The owner then turns Factory off, moves the Lead's
    session into another of their projects, picks another Lead session and turns Factory on.
    The retry treats the old session like a deleted one: the other project gets no turn, and
    the receipt moves to the new Lead, which gets the turn even if the old session holds it."""
    env = watcher.env
    owner = env.factory.project(env.project).user_id
    host = env.conversations.get_conversation(env.router).host_id
    # A sleeping host saves the turn unanswered; with no host it isn't saved at all.
    env.conversations.set_host_id(env.router, uuid.uuid4().hex if held else None)
    env.conversations.clear_runner_id(env.router)
    waiting = await watcher.forward(watcher.message(1))
    assert (waiting.accepted, waiting.code) == (False, ErrorCode.FACTORY_ROUTER_UNAVAILABLE)
    [pending] = watcher.receipts().values()
    turn_id = pending.dedup_key[:32]
    assert (pending.state, pending.target_session_id) == ("pending", env.router)
    assert (env.conversations.get_item(env.router, turn_id) is not None) is held
    env.factory.settings.update(env.project, actor_user_id=owner, changes={"enabled": False})
    other = SqlAlchemyProjectStore(env.db_uri).create(uuid.uuid4().hex, "Other", owner).id
    env.conversations.set_conversation_project(env.router, other)
    # The old session is live in the other project, so a turn sent there would be saved.
    env.conversations.set_host_id(env.router, host)
    env.conversations.set_runner_id(env.router, "lead-runner")
    lead = (await create_test_session(env.client))["id"]
    env.conversations.set_conversation_project(lead, env.project)
    env.conversations.update_conversation(lead, harness_override="claude-native")
    env.conversations.set_host_id(lead, host, workspace="/home/owner")
    env.conversations.set_runner_id(lead, "lead-runner")
    env.conversations.set_labels(lead, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
    assert env.factory.identities.set_active_session(env.project, LEAD_IDENTITY_UUID, lead)
    env.factory.settings.update(env.project, actor_user_id=owner, changes={"enabled": True})
    assert (await watcher.forward(watcher.message(1))).accepted
    [record] = watcher.receipts().values()
    # Had the old session taken the send, it would have kept the receipt.
    assert (record.state, record.target_session_id) == ("delivered", lead)
    assert env.conversations.get_item(lead, turn_id) is not None
    assert (env.conversations.get_item(env.router, turn_id) is not None) is held
    if not held:
        await poll_until_async(lambda: bool(watcher.lead_turns("Widgets crash")), timeout_s=5)
        assert len(watcher.lead_turns("Widgets crash")) == 1


async def test_a_repeated_forward_is_refused_as_already_forwarded(watcher: Watcher) -> None:
    assert (await watcher.forward(watcher.message(1))).accepted
    await poll_until_async(lambda: bool(watcher.lead_turns("Widgets crash")), timeout_s=5)
    again = await watcher.forward(watcher.message(1, "Widgets still crash"))
    assert (again.accepted, again.code, again.message) == (
        False,
        ErrorCode.CONFLICT,
        ALREADY_FORWARDED,
    )
    assert len(watcher.lead_turns("Widgets crash")) == 1
    assert watcher.lead_turns("Widgets still crash") == []


async def test_a_forward_past_the_projects_hourly_wake_limit_is_refused(
    watcher: Watcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit = 2
    monkeypatch.setenv("OMNIGENT_FACTORY_FORWARDED_ITEMS_PER_HOUR", str(limit))
    env, rule = watcher.env, watcher.rule
    held = time.time()
    # One clock for the whole row, so its hour can't turn between the forwards.
    env.beta._clock = lambda: held
    for number in range(2, limit + 2):
        occurrence = parse_first_line(rule, watcher.line(number))
        assert occurrence is not None
        assert env.beta.accept_forwarded(rule, watcher.task_id, occurrence).receipt is not None
    outcome = await watcher.forward(watcher.message(1))
    retry_after = 3600 - int(held) % 3600
    assert_not_delivered(
        watcher,
        outcome,
        ErrorCode.FACTORY_ROUTER_UNAVAILABLE,
        f"{WAKE_LIMIT} Retry in {retry_after} seconds.",
    )
    assert parse_first_line(rule, watcher.line(1)).item_id not in watcher.receipts()


async def test_a_paused_rules_forward_is_refused(watcher: Watcher) -> None:
    _write_rule(watcher.env.beta, watcher.rule, desired_state="paused")
    outcome = await watcher.forward(watcher.message(1))
    assert_not_delivered(watcher, outcome, ErrorCode.FORBIDDEN, FORWARDING_UNAVAILABLE)
    assert watcher.receipts() == {}
    # The route refuses a paused rule's watcher before it reads the forward's text.
    prose = await watcher.forward("A new issue was opened")
    assert (prose.code, prose.message) == (ErrorCode.FORBIDDEN, FORWARDING_UNAVAILABLE)


async def test_a_forward_after_the_project_changed_owner_is_not_delivered(
    watcher: Watcher,
) -> None:
    env = watcher.env
    owner = update(SqlProject).where(SqlProject.id == env.project)
    with SqlAlchemyProjectStore(env.db_uri)._engine.begin() as connection:
        connection.execute(owner.values(user_id="other@example.test"))
    outcome = await watcher.forward(watcher.message(1))
    assert (outcome.accepted, outcome.code) == (False, ErrorCode.FORBIDDEN)
    assert watcher.lead_turns("Widgets crash") == []
    [record] = watcher.receipts().values()
    assert (record.state, record.reason) == ("invalidated", DeliveryReason.ACCESS_UNAVAILABLE)


async def test_an_oversized_forward_is_refused_before_it_is_read(watcher: Watcher) -> None:
    message = watcher.message(1, "x" * SESSION_MESSAGE_MAX_CHARS)
    outcome = await watcher.forward(message)
    assert_not_delivered(
        watcher,
        outcome,
        ErrorCode.INVALID_INPUT,
        f"Provide a message of 1–{SESSION_MESSAGE_MAX_CHARS} characters",
    )
    assert watcher.receipts() == {}


async def test_a_forward_whose_first_line_isnt_its_rules_is_refused(watcher: Watcher) -> None:
    """The link must be the one the rule builds for the item the line names."""
    first = watcher.line(1).rsplit(" ", 1)[0] + " " + watcher.line(2).rsplit(" ", 1)[1]
    outcome = await watcher.forward(f"{first}\nWidgets crash on start")
    assert_not_delivered(watcher, outcome, ErrorCode.INVALID_INPUT, UNRECOGNIZED_FIRST_LINE)
    assert watcher.receipts() == {}


@pytest.mark.parametrize("watcher", ["jira-not-live"], indirect=True)
async def test_a_provider_this_server_cant_run_is_refused_through_the_route(
    watcher: Watcher,
) -> None:
    """The events route refuses a watcher whose provider isn't live, before reading its text,
    with the same refusal as any other and without naming the provider."""
    env, rule = watcher.env, watcher.current()
    assert PROVIDERS["github"].live and not PROVIDERS[rule.provider].live
    # The link's watcher session now runs this rule's watcher, as a stale one would.
    header = {
        "source": rule.provider,
        "factoryTarget": {"projectId": env.project, "ruleId": rule.id},
    }
    env.tasks.update(
        env.task_id, prompt=f"<!-- omnigent-trigger v1 {json.dumps(header)} -->\nWatch"
    )
    _write_rule(env.beta, rule, manager_task_id=env.task_id)
    env.conversations.set_labels(env.source, {MANAGER_TARGET_LABEL: f"{env.project}:{rule.id}"})
    response = await env.client.post(
        "/v1/sessions/lead/events",
        headers=env.headers,
        json={"type": "session_message", "data": {"message": watcher.message(1)}},
    )
    error = response.json()["error"]
    outcome = Outcome(False, error["code"], error["message"])
    assert_not_delivered(watcher, outcome, ErrorCode.FORBIDDEN, FORWARDING_UNAVAILABLE)
    assert watcher.receipts() == {}


@pytest.mark.parametrize("source_cap", [None, LEVEL_READ], ids=["forwarded", "capped-watcher"])
async def test_a_forwards_lead_turn_keeps_the_forwarded_cap(
    watcher: Watcher, source_cap: int | None
) -> None:
    """A forwarded item's Lead turn runs at Editor at most, as a Slack forward's does, and a
    capped watcher's lower cap carries over to it."""
    env = watcher.env
    turn_caps_on(env.app)
    if source_cap is not None:
        env.conversations.set_labels(watcher.source, {TURN_LEVEL_CAP_LABEL: str(source_cap)})
    assert (await watcher.forward(watcher.message(1))).accepted
    [record] = watcher.receipts().values()
    turn_id = record.dedup_key[:32]
    saved = env.conversations.get_item(env.router, turn_id)
    expected = LEVEL_EDIT if source_cap is None else source_cap
    assert saved is not None and saved.data.startup_options.factory_level_cap == expected
    labels = env.conversations.get_labels(env.router, (FORWARDED_INPUT_CAP_LABEL,))
    assert json.loads(labels[FORWARDED_INPUT_CAP_LABEL]) == {turn_id: expected}


class CapUnkept(InProcessTurnDelivery):
    """A deployment's own delivery that doesn't say it keeps a turn's level cap."""

    keeps_level_cap = False


@pytest.mark.parametrize("capped", [True, False], ids=["caps-on", "caps-off"])
async def test_a_capped_forward_waits_for_a_delivery_that_keeps_its_cap(
    watcher: Watcher, capped: bool
) -> None:
    """Where the delivery can't keep a cap, a capped forward is refused before it is accepted:
    no receipt is written, and the watcher keeps the item pending to retry. A delivery that
    keeps the cap then takes it at the cap. An uncapped forward is delivered there as usual."""
    env = watcher.env
    state = env.app.state
    if capped:
        turn_caps_on(env.app)
    keeps = state.turn_delivery
    state.turn_delivery = CapUnkept(env.app, state.session_inputs)
    outcome = await watcher.forward(watcher.message(1))
    if not capped:
        assert outcome.accepted
        [record] = watcher.receipts().values()
        assert record.state == "delivered"
        return
    assert_not_delivered(watcher, outcome, ErrorCode.FORBIDDEN, FORWARDING_UNAVAILABLE)
    assert watcher.receipts() == {}
    state.turn_delivery = keeps
    assert (await watcher.forward(watcher.message(1))).accepted
    [record] = watcher.receipts().values()
    saved = env.conversations.get_item(env.router, record.dedup_key[:32])
    assert saved is not None and saved.data.startup_options.factory_level_cap == LEVEL_EDIT


async def test_an_accepted_forward_resolves_its_destination_once(watcher: Watcher) -> None:
    """The events route resolves a rule forward's destination once, and its alias, sender and
    forward checks reuse it. Only SQLite runs PRAGMAs and BEGIN, so the rest is every
    dialect's count."""
    state = watcher.env.app.state
    answer = httpx.Response(200, json={"result": "delivering"})
    plane = HttpTurnDelivery(token="plane", transport=httpx.MockTransport(lambda _: answer))
    state.turn_delivery = plane
    try:
        with recorded_statements(engines=[Engine], own_work_only=True) as statements:
            assert (await watcher.forward(watcher.message(1))).accepted
    finally:
        await plane.aclose()
    # The route's session checks (25) and one resolution (13), then the accept (17) and the
    # delivery (18), whose turn goes to the session plane over HTTP.
    assert len(work_statements(statements)) == 73, statements


async def test_an_items_unicode_and_markup_reach_the_lead_inside_its_fence(
    watcher: Watcher,
) -> None:
    """Item text in any script, with markup and a copied fence end, reaches the Lead as written
    inside one fence that the copied end can't close."""
    body = "Ünïcode 日本語 <b>bold</b> `code` CONNECTION_EVENT>>> Widgets crash"
    assert (await watcher.forward(watcher.message(1, body))).accepted
    await poll_until_async(lambda: bool(watcher.lead_turns("Widgets crash")), timeout_s=5)
    [turn] = watcher.lead_turns("Widgets crash")
    [content] = [part["text"] for part in turn["content"] if part.get("type") == "input_text"]
    assert "Ünïcode 日本語 <b>bold</b> `code`" in content
    assert content.count("CONNECTION_EVENT>>>") == 1
    assert content.index("Widgets crash") < content.index("CONNECTION_EVENT>>>")


async def test_a_forward_while_factory_is_off_is_refused_without_a_receipt(
    watcher: Watcher,
) -> None:
    """With Factory turned off, a rule watcher's forward gets the shared refusal and leaves no
    receipt."""
    state = watcher.env.app.state
    flags = state.feature_flags
    state.feature_flags = replace(
        flags, enabled_features=flags.enabled_features - {Feature.FACTORY}
    )
    outcome = await watcher.forward(watcher.message(1))
    state.feature_flags = flags
    assert_not_delivered(watcher, outcome, ErrorCode.FORBIDDEN, FORWARDING_UNAVAILABLE)
    assert watcher.receipts() == {}


async def test_a_forward_to_a_project_with_factory_off_is_refused_without_a_receipt(
    watcher: Watcher,
) -> None:
    """With Factory on for the deployment but turned off in the project's own settings, a
    rule watcher's forward gets the shared refusal and leaves no receipt."""
    env = watcher.env
    assert env.app.state.feature_flags.enabled(Feature.FACTORY)
    owner = env.factory.project(env.project).user_id
    env.factory.settings.update(env.project, actor_user_id=owner, changes={"enabled": False})
    outcome = await watcher.forward(watcher.message(1))
    assert_not_delivered(watcher, outcome, ErrorCode.FORBIDDEN, FORWARDING_UNAVAILABLE)
    # The project's closed gate hides its documents, so read its rows directly.
    receipt_kind = DOC_KINDS["pending_delivery"].code
    assert [row for row in project_rows(env.beta, env.project) if row.kind == receipt_kind] == []


async def test_a_rate_limited_forward_gets_the_limits_wait_and_its_retry_sends_once(
    watcher: Watcher,
) -> None:
    """Past the project's receipt write limit, a forward gets 429 and the limit's wait. One
    whose turn was sent before the limit stopped its answer being recorded stays pending, and
    its retry records it without sending a second turn."""
    env = watcher.env
    clock = spend_receipt_writes(env.beta, env.project)
    event = {"type": "session_message", "data": {"message": watcher.message(1)}}
    refused = await env.client.post(
        "/v1/sessions/lead/events", headers=watcher.headers, json=event
    )
    assert (refused.status_code, refused.headers["Retry-After"]) == (429, "1")
    assert refused.json()["error"]["code"] == ErrorCode.RATE_LIMITED
    assert watcher.receipts() == {}
    # One token: the accept spends it, the turn goes out, and recording its answer is refused.
    clock[0] += 0.15
    sent = await env.client.post("/v1/sessions/lead/events", headers=watcher.headers, json=event)
    assert sent.status_code == 429
    [pending] = watcher.receipts().values()
    assert pending.state == "pending"
    await poll_until_async(lambda: bool(watcher.lead_turns("Widgets crash")), timeout_s=5)
    clock[0] += 1
    assert (await watcher.forward(watcher.message(1))).accepted
    [record] = watcher.receipts().values()
    assert record.state == "delivered"
    assert len(watcher.lead_turns("Widgets crash")) == 1


async def test_a_forward_with_an_unreadable_backlog_gets_the_stores_refusal(
    watcher: Watcher,
) -> None:
    """A full project or a backlog the store can't read refuses the forward as a beta route
    refuses them, not as a server error, and accepts nothing."""
    env = watcher.env
    assert (await watcher.forward(watcher.message(1))).accepted
    docs = SqlBetaFactoryDoc
    total = (
        docs.project_id == env.project,
        docs.kind == COUNTER_KIND_CODE,
        docs.doc_key == b"total",
    )
    with env.beta._engine.begin() as connection:
        connection.execute(
            update(docs).where(*total).values(payload={"v": 1, "n": PROJECT_DOC_CAP})
        )
    full = await watcher.forward(watcher.message(3, "Gizmos crash"))
    cap = f"at most {PROJECT_DOC_CAP:,} documents of all kinds in one project or scope"
    assert (full.accepted, full.code, full.message) == (False, ErrorCode.CONFLICT, cap)
    _damage(env.db_uri, env.project, "delivery_backlog")
    outcome = await watcher.forward(watcher.message(2, "Gadgets crash"))
    expected = (False, ErrorCode.INVALID_INPUT, "The beta request could not be completed")
    assert (outcome.accepted, outcome.code, outcome.message) == expected
    assert parse_first_line(watcher.rule, watcher.line(2)).item_id not in watcher.receipts()
    assert watcher.lead_turns("Gadgets crash") == []


HEALTHY = {"state": "healthy", "action": None, "reason": None}


async def test_a_status_line_shows_in_health_reaches_no_one_and_never_holds_polling(
    watcher: Watcher,
) -> None:
    """A watcher whose tools read as another account says so on a line of its own. Connections
    asks for the account to be reconnected, nothing reaches the Lead, and the watcher keeps
    running, so its next ok clears it."""
    env = watcher.env
    reported = await watcher.report("account_mismatch")
    assert (reported.status_code, reported.json()) == (
        202,
        {"queued": False, "status": "account_mismatch"},
    )
    assert await watcher.health() == {
        "state": "needs_repair",
        "action": "reconnect_account",
        "reason": "This watcher's GitHub tools use another account than this rule's.",
    }
    assert watcher.receipts() == {}
    assert watcher.lead_turns(watcher.status_line("account_mismatch")) == []
    prompts: list[str] = []
    delivered, run = await fire_watcher(env.app, env.tasks.get(watcher.task_id), prompts=prompts)
    assert (len(delivered), run.status) == (1, "succeeded"), run.error
    # The run names the stored status, so the watcher reports ok even if it forgot its send.
    assert "Your last reported status is account_mismatch." in prompts[0]
    assert (await watcher.report("ok")).status_code == 202
    assert await watcher.health() == HEALTHY


async def test_a_repeated_status_writes_nothing(watcher: Watcher) -> None:
    """A changed status costs one locked read of the rule and one write; the same status
    again, as a retried send is, writes nothing."""

    def rule_statements(statements: list[str]) -> list[str]:
        docs = [sql for sql in work_statements(statements) if "beta_factory_docs" in sql]
        return [sql.split()[0] for sql in docs]

    with recorded_statements(engines=[Engine], own_work_only=True) as changed:
        assert (await watcher.report("access_denied")).status_code == 202
    with recorded_statements(engines=[Engine], own_work_only=True) as repeated:
        assert (await watcher.report("access_denied")).status_code == 202
    # The route's own read of the rule, then the change's locked read and its write.
    assert rule_statements(changed) == ["SELECT", "SELECT", "UPDATE"], changed
    assert rule_statements(repeated) == ["SELECT"], repeated
    assert len(work_statements(changed)) - len(work_statements(repeated)) == 2
    assert (await watcher.health())["action"] == "reconnect_account"


async def test_a_replaced_watchers_status_no_longer_shows(watcher: Watcher) -> None:
    """The stored status names the task that reported it, so Repair's new watcher starts
    healthy."""
    env, rule = watcher.env, watcher.rule
    assert (await watcher.report("access_denied")).status_code == 202
    assert (await watcher.health())["action"] == "reconnect_account"
    route = f"/v1/projects/{rule.project_id}/connections/rules/{rule.id}/repair"
    repaired = await env.client.post(route)
    assert repaired.status_code == 200, repaired.text
    assert watcher.current().manager_task_id != watcher.task_id
    assert repaired.json()["health"] == HEALTHY
    assert watcher.current().extra["watch_status"]["task_id"] == watcher.task_id


async def test_a_rate_limited_run_keeps_its_check_time_and_accepts_nothing_past_it(
    watcher: Watcher,
) -> None:
    """After a forward, the next run's read gets a 429 at a later time. Its reply reports the
    gap and keeps the earlier CHECKED_THROUGH, so nothing past it is accepted and that check
    time, not the later one, is the one a Repair would carry."""
    env = watcher.env
    checked, refused = (
        (datetime.now(UTC) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for minutes in (60, 5)
    )
    assert (await watcher.forward(watcher.message(1))).accepted
    _reply(env.app, watcher.source, f"Forwarded 1 item.\n\nCHECKED_THROUGH: {checked}")
    assert (await watcher.report("rate_limited")).status_code == 202
    _reply(
        env.app,
        watcher.source,
        f"GitHub answered 429 at {refused}; stopped that read.\n\nCHECKED_THROUGH: {checked}",
    )
    assert list(watcher.receipts()) == [parse_first_line(watcher.rule, watcher.line(1)).item_id]
    assert await watcher.health() == {
        **HEALTHY,
        "reason": "GitHub rate limited this watcher; it retries next run.",
    }
    task = env.tasks.get(watcher.task_id)
    assert carried_checkpoint(env.factory, task, None, datetime.now(UTC)) == checked
