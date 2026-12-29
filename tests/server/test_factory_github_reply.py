"""The Lead replies once on a forwarded GitHub issue, through the reply slot and record tools."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest
import pytest_asyncio

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.connection_forwarding import GITHUB_REPLY_AI_LINE, reply_target
from omnigent.factory.beta.connection_rules import ConnectionAccountRef, ConnectionRuleStore
from omnigent.factory.beta.reply_settings import REPLIES_OFF
from omnigent.factory.beta.slack_threads import slot_tool
from omnigent.factory.beta.tools import BetaToolCall
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.auth import RESERVED_USER_LOCAL
from tests.server.helpers import create_test_session
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner
from tests.server.test_factory_beta import ALICE, BOB
from tests.server.test_factory_beta_slack_link import make as make
from tests.server.test_factory_github_forwarding import (
    FORWARD,
    REPOSITORY,
    RULE,
    _destination,
    _doc_reads,
    _event,
    _key,
    _send,
)
from tests.server.test_factory_github_forwarding import github as github
from tests.server.test_factory_github_forwarding import manager as manager
from tests.server.test_factory_tools import _call, _rpc, _with_tools

pytestmark = pytest.mark.asyncio

ISSUES = (12, 13, 14)
URL = f"https://github.example.com/{REPOSITORY}/issues/12"
# The body is the AI line, a blank line and the text, so this much text fills a comment.
ROOM = 65_536 - len(GITHUB_REPLY_AI_LINE) - 2


@pytest_asyncio.fixture
async def lead(github: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Issues 12 to 14 forwarded to the Lead, whose session then calls the reply tools."""
    env = github
    env.app.state.factory_forwarded_caps_enabled = lambda: True
    runner = _stub_runner(monkeypatch)
    try:
        for number in ISSUES:
            sent = await _send(env, _event(number=number))
            assert sent.is_success, sent.text
    finally:
        await runner.aclose()
    _with_tools(env.client, env.db_uri)
    # A session pinned to this test runner takes no more forwarded input.
    env.lead = {**_bind_runner(env.db_uri, env.router), ORCHESTRATION_SOURCE_HEADER: env.router}
    return env


async def _slot(env: Any, text: str = "Thanks, tracked.", **arguments: Any) -> tuple[bool, Any]:
    arguments.setdefault("record_id", _key(env))
    return await _call(env.client, env.lead, "slack_thread_reply_slot", text=text, **arguments)


async def _record(env: Any, reservation: str, **arguments: Any) -> tuple[bool, Any]:
    return await _call(
        env.client, env.lead, "slack_thread_reply_record", reservation=reservation, **arguments
    )


def _booked(env: Any, reservation: str) -> dict[str, Any] | None:
    doc = env.beta.get_doc(env.project, "slack_msg", f"r:{reservation}")
    return doc.payload if doc is not None else None


def _change_rule(env: Any, **changes: Any) -> None:
    rules = ConnectionRuleStore(env.beta)
    revision = env.rule.revision
    env.rule = replace(env.rule, revision=revision + 1, **changes)
    assert rules.put(env.rule, expected_revision=revision)


async def test_the_forward_offers_the_slot_only_while_replies_are_allowed(lead: Any) -> None:
    env = lead
    pending = env.conversations.list_pending_inputs(env.router)
    for saved, number in zip(pending, ISSUES, strict=True):
        text = saved.data.content[0]["text"]
        # The offer sits with the server's context, before the fenced issue text.
        offer = f"slack_thread_reply_slot with record_id {_key(env, number)} "
        assert text.index(offer) < text.index("CONNECTION_EVENT>>>")
    _change_rule(env, extra={"allow_lead_reply": False})
    context = _destination(env, _event(number=15)).context
    assert context.endswith("\n" + REPLIES_OFF) and "record_id" not in context


async def test_a_reply_is_booked_for_the_forwards_issue_with_the_ai_line_first(
    lead: Any,
) -> None:
    env = lead
    # Unicode and markup are posted as written, after the AI line and a blank line.
    text = "# Fixed ✅\n<!-- hidden --> **see** #13 and café 👋"
    failed, slot = await _slot(env, text)
    assert not failed, slot
    assert slot["target"] == f"{REPOSITORY}#12" and slot["url"] == URL
    assert slot["body"] == f"{GITHUB_REPLY_AI_LINE}\n\n{text}"
    assert slot["body"].splitlines()[0] == "🤖 An AI agent wrote this reply with Omnigent."
    assert slot["reservation"].startswith("gh-") and len(slot["reservation"]) == 64
    assert _booked(env, slot["reservation"])["status"] == "pending"
    failed, again = await _slot(env, text)
    assert failed and "Duplicate GitHub reply" in again, again
    comment = "https://GitHub.Example.com/example-org/WIDGETS/issues/12#issuecomment-901"
    failed, recorded = await _record(env, slot["reservation"], ok=True, comment_url=comment)
    assert not failed and recorded == {"recorded": True}, recorded
    booked = _booked(env, slot["reservation"])
    assert (booked["status"], booked["comment_url"]) == ("posted", comment)
    failed, recorded = await _record(env, slot["reservation"], ok=False)
    assert not failed and recorded == {"recorded": False}, recorded


async def test_a_reply_fills_a_comment_counted_in_characters(lead: Any) -> None:
    env = lead
    # Two bytes each in UTF-8, so the body is longer in bytes than a comment's limit.
    failed, slot = await _slot(env, "é" * ROOM)
    assert not failed and len(slot["body"]) == 65_536, slot
    failed, refused = await _slot(env, "é" * (ROOM + 1))
    assert failed and "at most 65,536 characters" in refused and "has 65,537" in refused


#: Each refusal and the text it names, in the order the slot checks them.
REFUSALS = {
    "not-lead": "current router",
    "unknown": "No GitHub forward has this record_id",
    "gone": "connection is gone",
    "paused": "connection is paused",
    "owner": "has another owner now",
    "changed": "changed after it forwarded this issue",
    "replies-off": REPLIES_OFF,
    "too-long": "at most 65,536 characters",
}


async def _break(env: Any, problem: str) -> dict[str, Any]:
    """Make *problem* true and return the slot arguments it needs."""
    arguments: dict[str, Any] = {}
    if problem == "not-lead":
        # Another session in the project, which isn't its Lead.
        other = (await create_test_session(env.client))["id"]
        env.conversations.set_conversation_project(other, env.project)
        env.lead = {**_bind_runner(env.db_uri, other), ORCHESTRATION_SOURCE_HEADER: other}
    elif problem == "unknown":
        arguments["record_id"] = "0" * 64
    elif problem == "gone":
        assert env.beta.delete_doc(env.project, "connection_rule", env.rule.id)
    elif problem == "paused":
        _change_rule(env, desired_state="paused")
    elif problem == "owner":
        _change_rule(env, account_ref=ConnectionAccountRef("example", BOB))
    elif problem == "changed":
        _change_rule(env, events=["issue_opened", "issue_commented"])
    elif problem == "replies-off":
        _change_rule(env, extra={"allow_lead_reply": False})
    else:
        arguments["text"] = "x" * (ROOM + 1)
    return arguments


@pytest.mark.parametrize("problem", list(REFUSALS))
async def test_each_problem_refuses_the_reply_before_it_is_booked(lead: Any, problem: str) -> None:
    env = lead
    arguments = await _break(env, problem)
    reads, recording = _doc_reads(env)
    with recording:
        failed, refused = await _slot(env, **arguments)
    assert failed and REFUSALS[problem] in refused, refused
    assert problem == "not-lead" or "do not post" in refused.lower()
    # The record, then its rule, by primary key; nothing is booked.
    expected = {"not-lead": [], "unknown": [FORWARD]}.get(problem, [FORWARD, RULE])
    assert reads == expected


async def test_a_reply_that_isnt_valid_unicode_is_refused_unread(lead: Any) -> None:
    env = lead
    arguments = {"record_id": _key(env), "text": "Fixed \ud800"}
    call = {"name": "slack_thread_reply_slot", "arguments": arguments}
    # Escaped JSON carries a lone surrogate, which the test client's UTF-8 JSON can't.
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call})
    headers = {
        "Content-Type": "application/json",
        "X-Forwarded-Email": ALICE,
        "X-Omnigent-Session-Id": env.router,
        RUNNER_TUNNEL_TOKEN_HEADER: env.lead[RUNNER_TUNNEL_TOKEN_HEADER],
    }
    reads, recording = _doc_reads(env)
    with recording:
        response = await env.client.post("/v1/factory/mcp", headers=headers, content=body)
    result = response.json()["result"]
    assert result.get("isError") and "valid Unicode" in result["content"][0]["text"], result
    assert reads == []


async def test_a_rule_owner_who_no_longer_owns_the_project_refuses_the_reply(lead: Any) -> None:
    env = lead
    # The caller loses the project with its ownership, so the slot's own check runs directly.
    transferred = replace(env.factory.project(env.project), user_id=BOB)
    with pytest.raises(OmnigentError) as refused:
        reply_target(env.factory, transferred, _key(env), "Thanks")
    assert refused.value.code == ErrorCode.FORBIDDEN
    assert "has another owner now; do not post" in refused.value.message


@pytest.mark.parametrize("single_user", [True, False])
async def test_an_ownerless_project_books_the_local_owners_reply_only_on_one_users_server(
    github: Any, monkeypatch: pytest.MonkeyPatch, single_user: bool
) -> None:
    env = github
    # Without auth the rule is saved, and so forwards, as the local user's.
    _change_rule(env, account_ref=ConnectionAccountRef("example", RESERVED_USER_LOCAL))
    env.app.state.factory_forwarded_caps_enabled = lambda: True
    runner = _stub_runner(monkeypatch)
    try:
        sent = await _send(env, _event())
        assert sent.is_success, sent.text
    finally:
        await runner.aclose()
    if single_user:
        monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    else:
        monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)
    # Such a project has no owner id. This server's has one, so the slot runs directly.
    project = replace(env.factory.project(env.project), user_id=None)
    lead = env.conversations.get_conversation(env.router)
    call = BetaToolCall(
        env.factory, lead, project, {"record_id": _key(env), "text": "Thanks, tracked."}, None
    )
    if single_user:
        slot = json.loads(slot_tool(call))
        assert (slot["target"], slot["url"]) == (f"{REPOSITORY}#12", URL)
        assert _booked(env, slot["reservation"])["status"] == "pending"
        return
    # On a server for many people, an ownerless project's rule belongs to no one.
    reads, recording = _doc_reads(env)
    with recording, pytest.raises(OmnigentError) as refused:
        slot_tool(call)
    assert "has another owner now; do not post" in refused.value.message
    assert reads == [FORWARD, RULE]


@pytest.mark.parametrize("first", list(REFUSALS)[:-1])
async def test_the_first_problem_names_the_refusal(lead: Any, first: str) -> None:
    env = lead
    problems = list(REFUSALS)
    later = problems[problems.index(first) + 1 :]
    arguments: dict[str, Any] = {}
    # Later problems first, so the rule still exists to change until it is deleted.
    for problem in reversed(later):
        arguments.update(await _break(env, problem))
    arguments.update(await _break(env, first))
    failed, refused = await _slot(env, **arguments)
    assert failed and REFUSALS[first] in refused, refused
    for problem in later:
        assert REFUSALS[problem] not in refused


@pytest.mark.parametrize("full", ["issue", "project"])
async def test_each_hourly_limit_refuses_past_its_bookings(lead: Any, full: str) -> None:
    env = lead
    # Ten bookings fill an issue's hour; two issues' fill the project's, so a third is refused.
    filled = ISSUES[:1] if full == "issue" else ISSUES[:2]
    for number in filled:
        for count in range(10):
            failed, slot = await _slot(env, f"Update {count}", record_id=_key(env, number))
            assert not failed, slot
    record_id = _key(env, filled[-1] if full == "issue" else ISSUES[2])
    failed, refused = await _slot(env, "One more", record_id=record_id)
    wait = 3600 - int(env.clock[0]) % 3600
    assert failed and "10 per issue and 20 per project each hour" in refused, refused
    assert f"try again after {wait}s" in refused
    if full == "issue":
        # The kind's per-pod write rate allows a burst of 20, so only this case books again.
        env.clock[0] += wait
        failed, slot = await _slot(env, "One more", record_id=record_id)
        assert not failed, slot


@pytest.mark.parametrize(
    "comment",
    [
        "https://github.com/Example-Org/Widgets/issues/12#issuecomment-1",
        "https://github.example.com/Example-Org/Other/issues/12#issuecomment-1",
        "https://github.example.com/Example-Org/Widgets/issues/13#issuecomment-1",
        "https://github.example.com/Example-Org/Widgets/pull/12#issuecomment-1",
        "https://github.example.com/Example-Org/Widgets/issues/12",
        "https://github.example.com/Example-Org/Widgets/issues/12#issuecomment-",
        "https://github.example.com/Example-Org/Widgets/issues/12#issuecomment-1x",
        "https://github.example.com/Example-Org/Widgets/issues/12?a=1#issuecomment-1",
        "http://github.example.com/Example-Org/Widgets/issues/12#issuecomment-1",
    ],
    ids=["host", "repo", "number", "pull", "none", "empty", "suffix", "query", "http"],
)
async def test_a_comment_url_off_the_target_is_refused(lead: Any, comment: str) -> None:
    env = lead
    failed, slot = await _slot(env)
    assert not failed, slot
    failed, refused = await _record(env, slot["reservation"], ok=True, comment_url=comment)
    assert failed and f"must be a comment on {URL}" in refused, refused
    assert _booked(env, slot["reservation"])["status"] == "pending"


@pytest.mark.parametrize(
    "outcome",
    [
        {"ok": False, "refused_before_send": True, "retry_after": 60},
        {"ok": True, "slack_ts": "1700000001.000100"},
        {"ok": True},
        {"ok": False, "comment_url": f"{URL}#issuecomment-1"},
    ],
    ids=["retry", "slack-ts", "no-url", "failed-url"],
)
async def test_a_github_reply_has_one_outcome_and_no_retry(
    lead: Any, outcome: dict[str, Any]
) -> None:
    env = lead
    failed, slot = await _slot(env)
    assert not failed, slot
    failed, refused = await _record(env, slot["reservation"], **outcome)
    assert failed and "one outcome and no retry" in refused, refused
    failed, recorded = await _record(env, slot["reservation"], ok=False)
    assert not failed and recorded == {"recorded": True}, recorded
    assert _booked(env, slot["reservation"])["status"] == "failed"
    failed, again = await _slot(env)
    assert failed and "Duplicate GitHub reply" in again, again


async def test_with_factory_off_the_slot_reads_nothing(lead: Any) -> None:
    env = lead
    SqlAlchemyFactorySettingsStore(env.db_uri).update(
        env.project, actor_user_id=ALICE, changes={"enabled": False}
    )
    reads, recording = _doc_reads(env)
    call = {"name": "slack_thread_reply_slot", "arguments": {"record_id": _key(env), "text": "Hi"}}
    with recording:
        refused = await _rpc(env.client, env.lead, "tools/call", call)
    assert refused.status_code == 403 and "Factory isn't on" in refused.text, refused.text
    assert reads == []
