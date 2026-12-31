"""Tests for the ``/v1/inbox/items`` routes."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import threading
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import func, select

from omnigent.db.db_models import INBOX_MAX_STORED_BYTES, SqlInboxItem
from omnigent.db.envelope import seal
from omnigent.db.utils import get_or_create_engine
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL, UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.proactive_agent import PROACTIVE_AGENT_ID
from omnigent.server.routes.inbox_items import (
    MAX_FEEDBACK_CHARS,
    MAX_ITEMS_PER_SESSION,
    _item_json,
)
from omnigent.spec.types import ToolGroupsConfig
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.inbox_item_store import InboxItemTooLargeError
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.proactive_agent_settings_store import ProactiveAgentSettingsStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.debug_log_helpers import capture_debug_rows

_INBOX_AGENT = "1" * 32
_PLAIN_AGENT = "2" * 32
_BUNDLE_HASH = "c" * 64
_TOKEN = "runner-binding-token"
# Varied four-byte characters, so compression cannot bring an oversized post back
# under the stored-size limit.
_WIDE_TEXT = "".join(chr(0x10000 + (n * 7919) % 0x30000) for n in range(8000))


class _AgentCacheStub:
    """Loads a spec whose ``user_inbox`` group is on only for the Inbox agent.

    Each agent has a named sub-agent, and that one a nested sub-agent, whose
    opt-ins are the opposite of the root's.
    """

    def load(self, agent_id: str, bundle_location: str, **_: Any) -> SimpleNamespace:
        posts = agent_id in (_INBOX_AGENT, PROACTIVE_AGENT_ID)
        grandchild = SimpleNamespace(
            name="grandchild", tool_groups=ToolGroupsConfig(user_inbox=not posts), sub_agents=[]
        )
        child = SimpleNamespace(
            name="child",
            tool_groups=ToolGroupsConfig(user_inbox=not posts),
            sub_agents=[grandchild],
        )
        return SimpleNamespace(
            spec=SimpleNamespace(
                tool_groups=ToolGroupsConfig(user_inbox=posts), sub_agents=[child]
            )
        )


@pytest.fixture()
def stores(db_uri: str) -> SimpleNamespace:
    agents = SqlAlchemyAgentStore(db_uri)
    for agent_id in (_INBOX_AGENT, _PLAIN_AGENT):
        agents.create(agent_id, f"agent-{agent_id[0]}", f"{agent_id}/{_BUNDLE_HASH}")
    return SimpleNamespace(
        agents=agents,
        conversations=SqlAlchemyConversationStore(db_uri),
        inbox=SqlAlchemyInboxItemStore(db_uri),
        permissions=SqlAlchemyPermissionStore(db_uri),
    )


def _app(
    stores: SimpleNamespace,
    tmp_path: Path,
    *,
    enabled: bool = True,
    auth: bool = False,
    decisions: bool = False,
    **extra: Any,
) -> FastAPI:
    if auth:
        extra["auth_provider"] = UnifiedAuthProvider(source="header", local_single_user=False)
        extra["permission_store"] = stores.permissions
    return create_app(
        agent_store=stores.agents,
        file_store=SqlAlchemyFileStore(stores.conversations.storage_location),
        conversation_store=stores.conversations,
        artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
        agent_cache=_AgentCacheStub(),  # type: ignore[arg-type]
        inbox_item_store=stores.inbox,
        proactive_agent_settings_store=ProactiveAgentSettingsStore(
            stores.conversations.storage_location
        ),
        feature_flags=resolve_feature_flags(
            {
                "OMNIGENT_FEATURES": ",".join(
                    [*([] if enabled else ["-user_inbox"]), *(["inbox_decisions"] * decisions)]
                )
            }
        ),
        **extra,
    )


@pytest_asyncio.fixture()
async def client(stores: SimpleNamespace, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=_app(stores, tmp_path))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _session(
    stores: SimpleNamespace,
    agent_id: str = _INBOX_AGENT,
    *,
    bound: bool = True,
    sub_agent_name: str | None = None,
) -> str:
    runner_id = token_bound_runner_id(_TOKEN) if bound else None
    return stores.conversations.create_conversation(
        agent_id=agent_id, runner_id=runner_id, sub_agent_name=sub_agent_name
    ).id


_DATABASE = "Which database should carts use?"
_QUESTIONS = [
    {
        "question": _DATABASE,
        "header": "Database",
        "options": [{"label": "Postgres", "description": "We run it already"}, {"label": "Redis"}],
        "recommended": "Postgres",
    },
    {
        "question": "Move existing carts?",
        "header": "Migration",
        "options": [{"label": "Yes"}, {"label": "No"}],
    },
]


def _decision(**overrides: Any) -> dict[str, Any]:
    media = [{"type": "questions", "questions": _QUESTIONS}]
    return _body(**{"kind": "decision", "title": "Cart storage", "media": media, **overrides})


@pytest_asyncio.fixture()
async def asking(stores: SimpleNamespace, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    """A client of a server that takes decisions."""
    transport = httpx.ASGITransport(app=_app(stores, tmp_path, decisions=True))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _posted(
    client: httpx.AsyncClient, stores: SimpleNamespace, item: dict[str, Any], **session: Any
) -> tuple[str, str]:
    """Post *item* from a session whose host is away; return the session and answer URL."""
    bound = {"host_id": "e" * 32, "workspace": "/w", "runner_id": token_bound_runner_id(_TOKEN)}
    source = stores.conversations.create_conversation(
        agent_id=_INBOX_AGENT, **{**bound, **session}
    ).id
    resp = await client.post("/v1/inbox/items", json=item, headers=_from(source))
    assert resp.status_code == 200, resp.text
    return source, f"/v1/sessions/{source}/inbox-items/{resp.json()['item']['id']}/answer"


def _connect_host(client: Any, stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Connect the posting sessions' host to *client*'s server; return its saved-input queue.

    What the host is sent lands in the queue's ``sent``.
    """
    inputs = client._transport.app.state.session_inputs
    inputs.sent = []

    async def dispatch(context: Any, session_id: str, event: Any) -> dict[str, bool]:
        assert await context.claim(stores.conversations, session_id)
        inputs.sent.append(event.data["content"][0]["text"])
        return {"queued": True}

    host = SimpleNamespace(host_id="e" * 32, registered_with_managed_token=False)
    monkeypatch.setattr(inputs, "dispatch", dispatch)
    monkeypatch.setattr(inputs.hosts, "get", lambda _host_id: host)
    return inputs


def _saved(stores: SimpleNamespace, session_id: str) -> list[str]:
    pending = stores.conversations.list_pending_inputs(session_id)
    return [item.data.content[0]["text"] for item in pending]


def _from(session_id: str, token: str = _TOKEN) -> dict[str, str]:
    return {ORCHESTRATION_SOURCE_HEADER: session_id, RUNNER_TUNNEL_TOKEN_HEADER: token}


def _body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "kind": "followup",
        "title": "Ramp up the flag",
        "body_md": "The PR merged yesterday.",
        "links": [{"type": "pr", "ref": "https://github.com/acme/app/pull/7/files"}],
        "actions": [{"label": "Ramp it up", "prompt": "Ramp up the flag for acme/app#7"}],
        "topic": "Rampup Flag",
    }
    body.update(overrides)
    return body


async def test_post_creates_an_item(client: httpx.AsyncClient, stores: SimpleNamespace) -> None:
    session_id = _session(stores)

    resp = await client.post("/v1/inbox/items", json=_body(), headers=_from(session_id))

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["duplicate"] is False
    item = payload["item"]
    assert (item["source_session_id"], item["agent_id"]) == (session_id, _INBOX_AGENT)
    assert (item["primary_link"], item["topic"]) == ("github.com/acme/app/pull/7", "rampup-flag")
    assert item["actions"] == _body()["actions"]
    assert (item["status"], item["resolution"]) == ("unread", "none")


async def test_action_target_round_trips_and_an_omitted_one_stays_omitted(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    actions = [
        {"label": "Go on", "prompt": "Yes, continue", "target": "source_session"},
        {"label": "Separate", "prompt": "Do other work", "target": "new_session"},
        {"label": "Plain", "prompt": "No target given"},
    ]

    resp = await client.post(
        "/v1/inbox/items", json=_body(actions=actions), headers=_from(_session(stores))
    )

    assert resp.status_code == 200, resp.text
    # The stored and returned actions carry exactly what was posted; no `target` appears.
    assert resp.json()["item"]["actions"] == actions
    assert "target" not in resp.json()["item"]["actions"][2]
    listed = (await client.get("/v1/inbox/items")).json()["data"][0]["actions"]
    assert listed == actions
    # A field the server doesn't know is the 422 shape an older server answers `target` with.
    odd = [{"label": "Go", "prompt": "Yes", "bogus": "x"}]
    refused = await client.post(
        "/v1/inbox/items", json=_body(actions=odd, topic="odd"), headers=_from(_session(stores))
    )
    (error,) = refused.json()["detail"]
    assert (error["type"], error["loc"]) == ("extra_forbidden", ["body", "actions", 0, "bogus"])


async def test_a_reply_action_cannot_carry_a_harness_command(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    """A shell command sent as the user would bypass the posting session's tool policies."""
    headers = _from(_session(stores))
    prompts = ["!rm -rf build", " \n! ls", "\x01!ls", "/permissions", " /side why?", "exit", ":q!"]
    for prompt in prompts:
        reply = {"label": "Approve", "prompt": prompt, "target": "source_session"}
        resp = await client.post("/v1/inbox/items", json=_body(actions=[reply]), headers=headers)
        assert resp.status_code == 422, (prompt, resp.text)
        (error,) = resp.json()["detail"]
        # The runner leaves this shape alone: it is not the old-server `target` rejection.
        assert (error["type"], error["loc"]) == ("value_error", ["body", "actions", 0])
        assert "must be a plain message" in error["msg"]
    assert (await client.get("/v1/inbox/items")).json()["data"] == []
    # The user reviews a new-session prompt in the composer, so it stays allowed.
    ok = {"label": "Look", "prompt": "!ls", "target": "new_session"}
    resp = await client.post("/v1/inbox/items", json=_body(actions=[ok]), headers=headers)
    assert resp.status_code == 200, resp.text


async def test_omni_advisor_items_cannot_target_the_source_session(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    """The Advisor's session is hidden, so the server refuses the target, on or off."""
    stores.agents.create(
        PROACTIVE_AGENT_ID, "omni-advisor", f"{PROACTIVE_AGENT_ID}/{_BUNDLE_HASH}"
    )
    settings = ProactiveAgentSettingsStore(stores.conversations.storage_location)
    headers = _from(_session(stores, PROACTIVE_AGENT_ID))
    reply = {"label": "Go", "prompt": "Yes", "target": "source_session"}
    plain = {"label": "Go", "prompt": "Yes"}
    transport = httpx.ASGITransport(app=_app(stores, tmp_path))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        for enabled in (False, True):
            settings.set_workspace_enabled(enabled, actor=None)
            settings.set_user_enabled(RESERVED_USER_LOCAL, enabled)
            refused = await c.post("/v1/inbox/items", json=_body(actions=[reply]), headers=headers)
            assert refused.status_code == 400, refused.text
            assert "omit target" in refused.text
            allowed = await c.post(
                "/v1/inbox/items",
                json=_body(actions=[plain], topic=f"t{enabled}"),
                headers=headers,
            )
            assert allowed.status_code == 200, allowed.text


async def test_post_event_identifies_owner_and_source_without_content(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    session_id = _session(stores)
    owner = "alice@example.com"
    stores.permissions.grant(owner, session_id, LEVEL_OWNER)
    transport = httpx.ASGITransport(app=_app(stores, tmp_path, auth=True))
    body = _body()
    with capture_debug_rows("server") as rows:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/v1/inbox/items",
                json=body,
                headers={**_from(session_id), "X-Forwarded-Email": owner},
            )
    assert response.status_code == 200, response.text
    item = response.json()["item"]
    [event] = [row for row in rows if row["event_name"] == "inbox_item_posted"]
    assert (event["user_id"], event["session_id"]) == (owner, session_id)
    assert (
        event["attributes"].items()
        >= {
            "item_id": item["id"],
            "kind": "followup",
            "replaced_expired": "False",
        }.items()
    )
    for content in (
        body["title"],
        body["body_md"],
        body["topic"],
        body["links"][0]["ref"],
        body["actions"][0]["prompt"],
        item["topic"],
        item["primary_link"],
    ):
        assert content not in str(event)


@pytest.mark.parametrize("expired_competitor", [False, True])
async def test_post_events_follow_the_committed_collision_outcome(
    client: httpx.AsyncClient, stores: SimpleNamespace, expired_competitor: bool
) -> None:
    pending_headers = _from(_session(stores))
    competitor_headers = _from(_session(stores))
    preflight_missed = threading.Event()
    # Keep the observer off the worker pool used by both requests.
    preflight_ready = asyncio.Event()
    loop = asyncio.get_running_loop()
    resume = threading.Event()

    def pause_first_preflight(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if "inbox_items.dedupe_key =" in statement and not preflight_missed.is_set():
            # The SELECT has executed against an empty key; let the other POST commit.
            preflight_missed.set()
            loop.call_soon_threadsafe(preflight_ready.set)
            assert resume.wait(timeout=10)

    engine = stores.inbox._engine
    sqlalchemy_event.listen(engine, "after_cursor_execute", pause_first_preflight)
    try:
        with capture_debug_rows("server") as rows:
            pending = asyncio.create_task(
                client.post("/v1/inbox/items", json=_body(), headers=pending_headers)
            )
            try:
                await asyncio.wait_for(preflight_ready.wait(), timeout=10)
                competitor = await client.post(
                    "/v1/inbox/items",
                    json=_body(expires_at=1 if expired_competitor else None),
                    headers=competitor_headers,
                )
                assert competitor.status_code == 200, competitor.text
            finally:
                resume.set()
                response = await pending
    finally:
        sqlalchemy_event.remove(engine, "after_cursor_execute", pause_first_preflight)

    assert response.status_code == 200, response.text
    first = competitor.json()
    second = response.json()
    assert first["duplicate"] is False
    assert second["duplicate"] is not expired_competitor
    assert (first["item"]["id"] != second["item"]["id"]) is expired_competitor
    events = [row for row in rows if row["event_name"] == "inbox_item_posted"]
    assert len(events) == (2 if expired_competitor else 1)
    assert {
        event["attributes"]["item_id"]: event["attributes"]["replaced_expired"] for event in events
    } == {
        first["item"]["id"]: "False",
        **({second["item"]["id"]: "True"} if expired_competitor else {}),
    }
    assert (
        stores.inbox.get_by_dedupe_key("local", second["item"]["dedupe_key"]).id
        == second["item"]["id"]
    )


async def test_post_stores_a_chart_block(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    chart = {
        "version": 1,
        "type": "bar",
        "title": "Failures",
        "x": ["a", "b"],
        "series": [{"name": "n", "values": [1, 2]}],
    }

    ok = await client.post(
        "/v1/inbox/items",
        json=_body(media=[{"type": "chart", "chart": chart}]),
        headers=_from(_session(stores)),
    )
    bad = await client.post(
        "/v1/inbox/items",
        json=_body(topic="other", media=[{"type": "chart", "chart": {**chart, "x": ["a"]}}]),
        headers=_from(_session(stores)),
    )

    assert ok.status_code == 200, ok.text
    assert ok.json()["item"]["media"] == [
        {
            "type": "chart",
            "chart": {
                **chart,
                "markers": [],
                "series": [{"name": "n", "values": [1.0, 2.0], "emphasis": False}],
            },
        }
    ]
    assert bad.status_code == 422
    assert "one value per x label" in bad.text

    item = stores.inbox.get(ok.json()["item"]["id"], "local")
    assert item is not None
    projected = _item_json(item)
    assert projected == dataclasses.asdict(item) == ok.json()["item"]
    assert projected is not vars(item)
    # Stored content is already JSON; projection must not materialize it again.
    for field in ("links", "actions", "media"):
        assert projected[field] is getattr(item, field)

    listed = await client.get("/v1/inbox/items")
    assert listed.status_code == 200, listed.text
    assert listed.json()["data"] == [projected]
    updated = await client.patch(f"/v1/inbox/items/{item.id}", json={"status": "read"})
    assert updated.status_code == 200, updated.text
    assert updated.json() == {
        **projected,
        "status": "read",
        "unread_count": 0,
        "unread_count_capped": False,
    }


@pytest.mark.parametrize(
    "media",
    [
        [{"type": "svg", "svg": "<svg/>"}],
        [{"type": "chart"}],
        [{"type": "chart", "chart": {"version": 2}}],
    ],
    ids=["unknown-type", "missing-content", "unknown-chart-version"],
)
async def test_post_rejects_media_the_server_cannot_validate(
    client: httpx.AsyncClient, stores: SimpleNamespace, media: list[dict[str, Any]]
) -> None:
    resp = await client.post(
        "/v1/inbox/items", json=_body(media=media), headers=_from(_session(stores))
    )

    assert resp.status_code == 422, resp.text


async def test_post_rejects_more_media_than_fits(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    labels = [f"{n:02d}" + "x" * 38 for n in range(60)]
    chart = {
        "version": 1,
        "type": "line",
        "title": "t",
        "x": labels,
        # Each chart fits on its own; three of them do not.
        "series": [{"name": f"s{n}", "values": [1.2345678901234] * 60} for n in range(4)],
    }
    resp = await client.post(
        "/v1/inbox/items",
        json=_body(media=[{"type": "chart", "chart": chart}] * 3),
        headers=_from(_session(stores)),
    )

    assert resp.status_code == 400, resp.text
    assert "larger than" in resp.text


@pytest.mark.parametrize("answered", [False, True])
async def test_repeat_post_returns_the_existing_item(
    client: httpx.AsyncClient, stores: SimpleNamespace, answered: bool
) -> None:
    headers = _from(_session(stores))
    first = (await client.post("/v1/inbox/items", json=_body(), headers=headers)).json()

    with capture_debug_rows("server") as rows:
        again = await client.post(
            "/v1/inbox/items",
            json=_body(
                links=[{"type": "pr", "ref": "https://github.com/ACME/app/pull/7"}], title="Other"
            ),
            headers=headers,
        )

    assert again.json() == {"item": first["item"], "duplicate": True}
    assert not any(row["event_name"] == "inbox_item_posted" for row in rows)

    item = first["item"]
    url = f"/v1/inbox/items/{item['id']}"
    assert (await client.post(f"{url}/withdraw")).status_code == 403
    wrong = await client.post(f"{url}/withdraw", headers=_from(_session(stores)))
    assert wrong.status_code == 404
    assert (await client.post(f"{url}/withdraw", headers=headers)).json()["withdrawn"] is True
    if answered:
        await client.patch(url, json={"resolution": "action_taken", "resolution_action": 0})
        assert (await client.post(f"{url}/withdraw", headers=headers)).json()["withdrawn"] is False
    again = (
        await client.post("/v1/inbox/items", json=_body(title="Updated"), headers=headers)
    ).json()
    assert again["duplicate"] is answered
    assert (again["item"]["id"] == item["id"]) is answered
    assert again["item"]["resolution"] == ("action_taken" if answered else "none")


async def test_an_expired_item_is_replaced(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    headers = _from(_session(stores))
    first = (
        await client.post("/v1/inbox/items", json=_body(expires_at=1), headers=headers)
    ).json()

    with capture_debug_rows("server") as rows:
        again = (await client.post("/v1/inbox/items", json=_body(), headers=headers)).json()

    assert again["duplicate"] is False
    assert again["item"]["id"] != first["item"]["id"]
    [event] = [row for row in rows if row["event_name"] == "inbox_item_posted"]
    assert event["attributes"]["replaced_expired"] == "True"
    assert event["attributes"]["item_id"] == again["item"]["id"]


@pytest.mark.parametrize(
    ("agent_id", "sub_agent_name", "expected"),
    [
        (_PLAIN_AGENT, "child", 200),
        (_INBOX_AGENT, "child", 403),
        (_PLAIN_AGENT, "grandchild", 200),
        (_INBOX_AGENT, "grandchild", 403),
        (_PLAIN_AGENT, "stranger", 403),
        (_INBOX_AGENT, "stranger", 403),
    ],
    ids=[
        "child-opts-in",
        "child-opts-out",
        "grandchild-opts-in",
        "grandchild-opts-out",
        "unknown-name-under-opted-out-root",
        "unknown-name-under-opted-in-root",
    ],
)
async def test_post_checks_the_named_sub_agents_opt_in(
    client: httpx.AsyncClient,
    stores: SimpleNamespace,
    agent_id: str,
    sub_agent_name: str,
    expected: int,
) -> None:
    """A named session posts under its own spec's tool groups, wherever it sits in the tree.

    A name the bundle does not define never falls back to the root's opt-in.
    """
    session_id = _session(stores, agent_id, sub_agent_name=sub_agent_name)

    resp = await client.post("/v1/inbox/items", json=_body(), headers=_from(session_id))

    assert resp.status_code == expected, resp.text


@pytest.mark.parametrize(
    ("agent_id", "bound", "headers_for"),
    [
        (_INBOX_AGENT, True, lambda session_id: {RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}),
        (_PLAIN_AGENT, True, _from),
        (_INBOX_AGENT, True, lambda session_id: _from("9" * 32)),
        (_INBOX_AGENT, False, _from),
        (_INBOX_AGENT, True, lambda session_id: _from(session_id, token="another-runner")),
    ],
    ids=[
        "no-source-session",
        "agent-without-inbox-group",
        "unknown-session",
        "unbound",
        "wrong-runner",
    ],
)
async def test_post_requires_a_bound_inbox_agent_session(
    client: httpx.AsyncClient,
    stores: SimpleNamespace,
    agent_id: str,
    bound: bool,
    headers_for: Any,
) -> None:
    session_id = _session(stores, agent_id, bound=bound)

    resp = await client.post("/v1/inbox/items", json=_body(), headers=headers_for(session_id))

    assert resp.status_code == 403, resp.text


async def test_post_cap_holds_under_concurrency_and_id_spellings(
    client: httpx.AsyncClient, stores: SimpleNamespace, db_uri: str
) -> None:
    session_id = _session(stores)
    for n in range(MAX_ITEMS_PER_SESSION - 1):
        resp = await client.post(
            "/v1/inbox/items", json=_body(topic=f"t{n}"), headers=_from(session_id)
        )
        assert resp.status_code == 200, resp.text

    racing = await asyncio.gather(
        *(
            client.post("/v1/inbox/items", json=_body(topic=topic), headers=_from(session_id))
            for topic in ("race-a", "race-b")
        )
    )
    dashed = str(uuid.UUID(session_id))
    alias = await client.post("/v1/inbox/items", json=_body(topic="alias"), headers=_from(dashed))

    # SQLite serializes the two admissions; a concurrent-writer engine may
    # admit both, which the store contract allows.
    outcomes = sorted(resp.status_code for resp in racing)
    if db_uri.startswith("sqlite"):
        assert outcomes == [200, 400]
    else:
        assert outcomes in ([200, 400], [200, 200])
    assert alias.status_code == 400
    assert "wait for the user to answer one" in alias.json()["error"]["message"]
    await client.post("/v1/inbox/items/mark-read", json={"dismiss": True})
    daily = await client.post(
        "/v1/inbox/items", json=_body(topic="new"), headers=_from(session_id)
    )
    assert daily.status_code == 400
    assert "It can post again in about 24 hours." in daily.json()["error"]["message"]


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"links": [{"type": "url", "ref": "https://["}]}, 400),
        ({"body_md": "".join(chr(0x4E00 + (n * 7919) % 20000) for n in range(8000))}, 400),
        ({"topic": "\u0130" * 100}, 400),
        (
            {
                "links": [
                    {"type": "pr", "ref": "https://github.com/acme/app/pull/7"},
                    {"type": "url", "ref": "javascript:alert(1);'@example.com'"},
                ]
            },
            400,
        ),
        ({"expires_at": 2**63}, 422),
    ],
    ids=[
        "unparseable-link",
        "body-too-large-to-store",
        "topic-too-long-once-lowercased",
        "bad-secondary-link",
        "expiry-past-bigint",
    ],
)
async def test_post_rejects_items_it_cannot_store(
    client: httpx.AsyncClient, stores: SimpleNamespace, overrides: dict[str, Any], expected: int
) -> None:
    with capture_debug_rows("server") as rows:
        resp = await client.post(
            "/v1/inbox/items", json=_body(**overrides), headers=_from(_session(stores))
        )

    # Request validation is 422; a payload the store refuses to hold is 400.
    assert resp.status_code == expected, resp.text
    assert not any(row["event_name"] == "inbox_item_posted" for row in rows)


def _scalar(db_uri: str, statement: Any) -> Any:
    with get_or_create_engine(db_uri).connect() as connection:
        return connection.execute(statement).scalar_one()


def _posted_by(db_uri: str, session_id: str) -> int:
    """Rows the session has posted, which its cap counts."""
    return _scalar(
        db_uri,
        select(func.count())
        .select_from(SqlInboxItem)
        .where(SqlInboxItem.source_session_id == session_id),
    )


async def test_post_is_refused_one_character_past_the_stored_size_limit(
    client: httpx.AsyncClient, stores: SimpleNamespace, db_uri: str
) -> None:
    session_id = _session(stores)
    headers = _from(session_id)
    first = await client.post("/v1/inbox/items", json=_body(topic="first"), headers=headers)
    assert first.status_code == 200, first.text
    # The fields the store wrote for that post, to measure a longer body the same way.
    content = _scalar(
        db_uri, select(SqlInboxItem.content).where(SqlInboxItem.id == first.json()["item"]["id"])
    )

    def stored_bytes(chars: int) -> int:
        return len(seal({**content, "body_md": _WIDE_TEXT[:chars], "topic": "boundary"}))

    # Find the longest body that fits; one more character does not.
    fits, overflows = 1, len(_WIDE_TEXT)
    assert stored_bytes(overflows) > INBOX_MAX_STORED_BYTES
    while overflows - fits > 1:
        middle = (fits + overflows) // 2
        if stored_bytes(middle) <= INBOX_MAX_STORED_BYTES:
            fits = middle
        else:
            overflows = middle
    assert stored_bytes(fits) > INBOX_MAX_STORED_BYTES - 16
    rows_before = _scalar(db_uri, select(func.count()).select_from(SqlInboxItem))

    over = await client.post(
        "/v1/inbox/items",
        json=_body(topic="boundary", body_md=_WIDE_TEXT[:overflows]),
        headers=headers,
    )

    assert over.status_code == 400, over.text
    error = over.json()["error"]
    assert error["code"] == "invalid_input"
    assert f"at most {INBOX_MAX_STORED_BYTES:,} bytes after compression" in error["message"]
    # Nothing was written, so the refused post does not count against the session's cap.
    assert _scalar(db_uri, select(func.count()).select_from(SqlInboxItem)) == rows_before
    assert _posted_by(db_uri, session_id) == 1

    under = await client.post(
        "/v1/inbox/items",
        json=_body(topic="boundary", body_md=_WIDE_TEXT[:fits]),
        headers=headers,
    )

    assert under.status_code == 200, under.text
    item = under.json()["item"]
    assert (under.json()["duplicate"], item["body_md"]) == (False, _WIDE_TEXT[:fits])
    # The measurement above matches what the store really wrote.
    stored = _scalar(
        db_uri, select(func.length(SqlInboxItem.content)).where(SqlInboxItem.id == item["id"])
    )
    assert stored == stored_bytes(fits)
    assert _posted_by(db_uri, session_id) == 2


async def test_the_longest_feedback_fits_the_stored_size_limit(
    client: httpx.AsyncClient, stores: SimpleNamespace, db_uri: str
) -> None:
    created = await client.post("/v1/inbox/items", json=_body(), headers=_from(_session(stores)))
    url = f"/v1/inbox/items/{created.json()['item']['id']}"
    longest = _WIDE_TEXT[:MAX_FEEDBACK_CHARS]

    answered = await client.patch(url, json={"resolution": "useful", "feedback_text": longest})

    # The character cap keeps feedback under the stored-size limit, so the
    # store never refuses a person's answer for its size.
    assert answered.status_code == 200, answered.text
    assert answered.json()["feedback_text"] == longest
    stored = _scalar(
        db_uri,
        select(func.length(SqlInboxItem.resolution)).where(
            SqlInboxItem.id == created.json()["item"]["id"]
        ),
    )
    assert stored < INBOX_MAX_STORED_BYTES
    too_long = await client.patch(
        url, json={"feedback_text": _WIDE_TEXT[: MAX_FEEDBACK_CHARS + 1]}
    )
    assert too_long.status_code == 422, too_long.text
    assert (await client.get("/v1/inbox/items")).json()["data"][0]["feedback_text"] == longest


async def test_feedback_the_store_refuses_names_the_stored_size_limit(
    client: httpx.AsyncClient, stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = await client.post("/v1/inbox/items", json=_body(), headers=_from(_session(stores)))
    url = f"/v1/inbox/items/{created.json()['item']['id']}"

    def refuse(*_: Any, **__: Any) -> None:
        raise InboxItemTooLargeError("stored value exceeds the column's limit")

    # Requests cannot reach the limit (see the test above), so the store refuses here.
    monkeypatch.setattr(stores.inbox, "update", refuse)

    resp = await client.patch(url, json={"resolution": "useful", "feedback_text": "Thanks"})

    assert resp.status_code == 400, resp.text
    assert resp.json()["error"] == {
        "code": "invalid_input",
        "message": "feedback_text is too large to store "
        f"(at most {INBOX_MAX_STORED_BYTES:,} bytes after compression)",
    }


async def test_inbox_poll_reuses_the_unread_page_before_merging_statuses(
    client: httpx.AsyncClient,
    stores: SimpleNamespace,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "/v1/inbox/items"
    filters = {"status": ["unread", "read"], "limit": 3}
    with recorded_statements(db_uri) as statements:
        empty = (await client.get(url, params=filters)).json()
    assert (empty["data"], empty["unread_count"], empty["unread_count_capped"]) == ([], 0, False)
    assert len([sql for sql in statements if "FROM inbox_items" in sql]) == 2, statements

    headers = _from(_session(stores))
    for n in range(4):
        await client.post(url, json=_body(topic=f"t{n}"), headers=headers)
    newest = (await client.get(url, params={"limit": 1})).json()["data"][0]
    await client.patch(f"{url}/{newest['id']}", json={"status": "read"})

    # The newest read item pushes one of the three unread items off the merged page.
    with recorded_statements(db_uri) as statements:
        first = (await client.get(url, params=filters)).json()
    assert [item["status"] for item in first["data"]] == ["read", "unread", "unread"]
    assert first["next_cursor"] is not None
    assert (first["unread_count"], first["unread_count_capped"]) == (3, False)
    assert len([sql for sql in statements if "FROM inbox_items" in sql]) == 2, statements

    # A partial or filtered read must still report the owner's whole unread total.
    for params in (
        {**filters, "after": first["next_cursor"]},
        {**filters, "created_after": newest["created_at"] + 1},
        {**filters, "limit": 1},
        {"status": "read"},
    ):
        assert (await client.get(url, params=params)).json()["unread_count"] == 3, params

    monkeypatch.setattr("omnigent.server.routes.inbox_items.UNREAD_COUNT_LIMIT", 2)
    with recorded_statements(db_uri) as statements:
        all_items = (await client.get(url)).json()
    assert (all_items["unread_count"], all_items["unread_count_capped"]) == (2, True)
    assert len([sql for sql in statements if "FROM inbox_items" in sql]) == 1, statements


async def test_list_and_resolve(client: httpx.AsyncClient, stores: SimpleNamespace) -> None:
    fields = ("resolution", "action_index", "status", "operation")
    headers = _from(_session(stores))
    item = (await client.post("/v1/inbox/items", json=_body(), headers=headers)).json()["item"]
    url = f"/v1/inbox/items/{item['id']}"

    listed = (await client.get("/v1/inbox/items")).json()
    assert [entry["id"] for entry in listed["data"]] == [item["id"]]
    assert (listed["unread_count"], listed["unread_count_capped"]) == (1, False)
    assert listed["next_cursor"] is None

    with capture_debug_rows("server") as rows:
        taken = await client.patch(
            url, json={"resolution": "action_taken", "resolution_action": 0}
        )
    [event] = (row["attributes"] for row in rows if row["event_name"] == "inbox_item_updated")
    assert tuple(event[field] for field in fields) == ("action_taken", "0", "done", "patch")
    assert taken.status_code == 200
    assert (taken.json()["status"], taken.json()["resolution_action"]) == ("done", 0)
    # Each change reports the caller's unread total after it.
    assert (taken.json()["unread_count"], taken.json()["unread_count_capped"]) == (0, False)
    with capture_debug_rows("server") as rows:
        reopened = (await client.patch(url, json={"resolution": "none"})).json()
    [event] = (row["attributes"] for row in rows if row["event_name"] == "inbox_item_updated")
    assert tuple(event[field] for field in fields) == ("none", "none", "read", "patch")
    assert (reopened["status"], reopened["resolution"]) == ("read", "none")
    with capture_debug_rows("server") as rows:
        back = (await client.patch(url, json={"status": "unread"})).json()
    [event] = (row["attributes"] for row in rows if row["event_name"] == "inbox_item_updated")
    assert tuple(event[field] for field in fields) == ("mark_unread", "none", "unread", "patch")
    assert (back["status"], back["unread_count"], back["unread_count_capped"]) == (
        "unread",
        1,
        False,
    )
    with capture_debug_rows("server") as rows:
        marked = (await client.patch(url, json={"status": "read"})).json()
    [event] = (row["attributes"] for row in rows if row["event_name"] == "inbox_item_updated")
    assert tuple(event[field] for field in fields) == ("mark_read", "none", "read", "patch")
    assert (marked["status"], marked["unread_count"]) == ("read", 0)
    # "Already done" closes the item as done, not as a dismissal.
    with capture_debug_rows("server") as rows:
        already = (await client.patch(url, json={"resolution": "already_done"})).json()
    [event] = (row["attributes"] for row in rows if row["event_name"] == "inbox_item_updated")
    assert tuple(event[field] for field in fields) == ("already_done", "none", "done", "patch")
    assert (already["status"], already["resolution"]) == ("done", "already_done")
    done = (await client.get("/v1/inbox/items", params={"status": "done"})).json()
    assert [entry["id"] for entry in done["data"]] == [item["id"]]
    assert (await client.get("/v1/inbox/items", params={"status": "dismissed"})).json()[
        "data"
    ] == []
    with capture_debug_rows("server") as rows:
        assert (await client.patch(url, json={"resolution": "none"})).json()["status"] == "read"
    [event] = (row["attributes"] for row in rows if row["event_name"] == "inbox_item_updated")
    assert tuple(event[field] for field in fields) == ("none", "none", "read", "patch")
    with capture_debug_rows("server") as rows:
        useful = (await client.patch(url, json={"resolution": "useful"})).json()
    [event] = (row["attributes"] for row in rows if row["event_name"] == "inbox_item_updated")
    assert tuple(event[field] for field in fields) == ("useful", "none", "dismissed", "patch")
    assert (useful["status"], useful["resolution"]) == ("dismissed", "useful")
    with capture_debug_rows("server") as rows:
        assert (await client.patch(url, json={"resolution": "none"})).json()["status"] == "read"
    [event] = (row["attributes"] for row in rows if row["event_name"] == "inbox_item_updated")
    assert tuple(event[field] for field in fields) == ("none", "none", "read", "patch")
    with capture_debug_rows("server") as rows:
        dismissed = (await client.patch(url, json={"resolution": "not_now"})).json()
    [event] = (row["attributes"] for row in rows if row["event_name"] == "inbox_item_updated")
    assert tuple(event[field] for field in fields) == ("not_now", "none", "dismissed", "patch")
    assert (dismissed["status"], dismissed["resolution"]) == ("dismissed", "not_now")
    unread = (await client.get("/v1/inbox/items", params={"status": "unread"})).json()
    assert (unread["data"], unread["unread_count"]) == ([], 0)

    assert (
        await client.patch(url, json={"resolution": "action_taken", "resolution_action": 2})
    ).status_code == 400
    assert (
        await client.patch(url, json={"status": "read", "resolution": "useful"})
    ).status_code == 422
    assert (await client.patch(f"/v1/inbox/items/{'0' * 32}", json={})).status_code == 404
    assert (await client.patch("/v1/inbox/items/not-an-id", json={})).status_code == 404
    for cursor in ("x", "\u00b2:" + "a" * 32, "1:" + "a" * 32 + "\n", f"{2**63}:" + "a" * 32):
        assert (await client.get("/v1/inbox/items", params={"after": cursor})).status_code == 400
    too_late = await client.get("/v1/inbox/items", params={"created_after": 2**63})
    assert too_late.status_code == 422
    late_read = (await client.patch(url, json={"status": "read"})).json()
    assert (late_read["status"], late_read["resolution"]) == ("dismissed", "not_now")


async def test_response_event_records_bounded_fields_without_feedback(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    session_id = _session(stores)
    body = _body(actions=[{"label": "Private action", "prompt": "Private prompt"}])
    posted = await client.post("/v1/inbox/items", json=body, headers=_from(session_id))
    item = posted.json()["item"]
    with capture_debug_rows("server") as rows:
        response = await client.patch(
            f"/v1/inbox/items/{item['id']}",
            json={
                "resolution": "action_taken",
                "resolution_action": 0,
                "feedback_text": "Private feedback",
            },
        )
    assert response.status_code == 200, response.text
    [event] = [row for row in rows if row["event_name"] == "inbox_item_updated"]
    assert (event["user_id"], event["session_id"]) == (item["user_id"], session_id)
    assert (
        event["attributes"].items()
        >= {
            "item_id": item["id"],
            "operation": "patch",
            "resolution": "action_taken",
            "action_index": "0",
            "status": "done",
            "item_count": "1",
        }.items()
    )
    assert "Private" not in str(event)
    for content in (
        body["title"],
        body["body_md"],
        body["topic"],
        body["links"][0]["ref"],
        item["topic"],
        item["primary_link"],
    ):
        assert content not in str(event)


async def test_non_responses_do_not_emit_update_events(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    posted = await client.post("/v1/inbox/items", json=_body(), headers=_from(_session(stores)))
    url = f"/v1/inbox/items/{posted.json()['item']['id']}"
    await client.patch(url, json={"resolution": "already_done"})
    with capture_debug_rows("server") as rows:
        assert (await client.patch(url, json={})).status_code == 200
        assert (await client.patch(url, json={"feedback_text": "Private"})).status_code == 200
        assert (await client.patch(url, json={"status": "read"})).status_code == 200
        assert (
            await client.patch(url, json={"resolution": "action_taken", "resolution_action": 2})
        ).status_code == 400
        assert (await client.patch(url, json={"resolution": "invalid"})).status_code == 422
        assert (
            await client.patch(f"/v1/inbox/items/{'0' * 32}", json={"resolution": "useful"})
        ).status_code == 404
    assert not any(row["event_name"] == "inbox_item_updated" for row in rows)


async def test_mark_read_marks_every_unread_item_and_reports_the_total(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    headers = _from(_session(stores))
    ids = [
        (await client.post("/v1/inbox/items", json=_body(topic=f"t{n}"), headers=headers)).json()[
            "item"
        ]["id"]
        for n in range(3)
    ]
    await client.patch(f"/v1/inbox/items/{ids[0]}", json={"resolution": "not_now"})

    other = await client.post("/v1/inbox/items/mark-read", json={"agent_id": _PLAIN_AGENT})
    assert other.json() == {
        "marked_ids": [],
        "next_cursor": None,
        "first_cursor": None,
        "unread_count": 2,
        "unread_count_capped": False,
    }
    with capture_debug_rows("server") as rows:
        marked = (
            await client.post("/v1/inbox/items/mark-read", json={"agent_id": _INBOX_AGENT})
        ).json()
    [event] = [row for row in rows if row["event_name"] == "inbox_item_updated"]
    assert event["user_id"] == "local"
    assert (
        event["attributes"].items()
        >= {
            "operation": "mark_read_batch",
            "resolution": "mark_read",
            "action_index": "none",
            "status": "read",
            "item_count": "2",
        }.items()
    )
    assert sorted(marked["marked_ids"]) == sorted(ids[1:])
    assert (marked["next_cursor"], marked["unread_count"]) == (None, 0)
    listed = (await client.get("/v1/inbox/items", params={"status": "read"})).json()
    assert sorted(entry["id"] for entry in listed["data"]) == sorted(ids[1:])
    # The dismissed item stays dismissed.
    dismissed = (await client.get("/v1/inbox/items", params={"status": "dismissed"})).json()
    assert [entry["id"] for entry in dismissed["data"]] == [ids[0]]
    with capture_debug_rows("server") as rows:
        assert (await client.post("/v1/inbox/items/mark-read", json={})).json()["marked_ids"] == []
    assert not any(row["event_name"] == "inbox_item_updated" for row in rows)
    assert (
        await client.post("/v1/inbox/items/mark-read", json={"agent_id": "not-an-id"})
    ).status_code == 422
    assert (await client.post("/v1/inbox/items/mark-read", json={"after": "x"})).status_code == 400
    assert (await client.get("/v1/info")).json()["inbox_mark_all_read"] is True


async def test_mark_read_dismisses_open_items_only_when_asked(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    headers = _from(_session(stores))
    acted = (
        await client.post(
            "/v1/inbox/items",
            json=_body(
                topic="acted",
                actions=[
                    {"label": "Ramp to 50%", "prompt": "Ramp the flag to 50%"},
                    {"label": "Check metrics", "prompt": "Check the metrics"},
                ],
            ),
            headers=headers,
        )
    ).json()["item"]
    read = (
        await client.post("/v1/inbox/items", json=_body(topic="read-item"), headers=headers)
    ).json()["item"]
    unread = (
        await client.post("/v1/inbox/items", json=_body(topic="unread-item"), headers=headers)
    ).json()["item"]
    items = [acted, read, unread]
    # An independent request accepts A's action while the item is open.
    accepted = await client.patch(
        f"/v1/inbox/items/{acted['id']}",
        json={"resolution": "action_taken", "resolution_action": 1},
    )
    assert accepted.json()["status"] == "done"
    await client.patch(f"/v1/inbox/items/{read['id']}", json={"status": "read"})

    with capture_debug_rows("server") as rows:
        marked = (await client.post("/v1/inbox/items/mark-read", json={"dismiss": True})).json()
    [event] = [row for row in rows if row["event_name"] == "inbox_item_updated"]
    assert (
        event["attributes"].items()
        >= {
            "operation": "mark_read_batch",
            "resolution": "not_now",
            "action_index": "none",
            "status": "dismissed",
            "item_count": "2",
        }.items()
    )
    # The accepted action is not in the batch; the open items are. The store
    # tests cover what each marked row keeps.
    assert sorted(marked["marked_ids"]) == sorted([read["id"], unread["id"]])
    assert marked["unread_count"] == 0

    # The pass's first position names the newest item the walk scanned.
    newest = max(items, key=lambda entry: (entry["created_at"], entry["id"]))
    assert marked["first_cursor"] == f"{newest['created_at']}:{newest['id']}"

    # Reopen the newest item (resolution "none" reopens a resolved item to
    # read), then bound a walk at the second-newest item's key: it covers the
    # still-open rows strictly newer than that key — the reopened item.
    reopened = await client.patch(f"/v1/inbox/items/{newest['id']}", json={"resolution": "none"})
    assert reopened.json()["status"] == "read"
    listed = (await client.get("/v1/inbox/items", headers=headers)).json()["data"]
    second_newest = sorted((entry["created_at"], entry["id"]) for entry in listed)[-2]
    bounded = (
        await client.post(
            "/v1/inbox/items/mark-read",
            json={
                "dismiss": True,
                "newer_than": f"{second_newest[0]}:{second_newest[1]}",
            },
            headers=headers,
        )
    ).json()
    assert bounded["marked_ids"] == [newest["id"]]
    # The bounded walk's own top is the newest row it scanned: the reopened item.
    assert bounded["first_cursor"] == f"{newest['created_at']}:{newest['id']}"

    # Malformed cursors are rejected for both bounds.
    assert (
        await client.post(
            "/v1/inbox/items/mark-read",
            json={"dismiss": True, "after": "x"},
            headers=headers,
        )
    ).status_code == 400
    assert (
        await client.post(
            "/v1/inbox/items/mark-read",
            json={"dismiss": True, "newer_than": "x"},
            headers=headers,
        )
    ).status_code == 400

    # Both batch features are advertised together, so a mixed fleet can
    # discover the dismissal before using it.
    info = (await client.get("/v1/info", headers=headers)).json()
    assert (info["inbox_mark_all_read"], info["inbox_dismiss_all"]) == (True, True)

    # Without the field, the call still only marks read.
    again = (
        await client.post("/v1/inbox/items", json=_body(topic="again"), headers=headers)
    ).json()["item"]["id"]
    plain = (await client.post("/v1/inbox/items/mark-read", json={})).json()
    assert plain["marked_ids"] == [again]
    [persisted] = (await client.get("/v1/inbox/items", params={"status": "read"})).json()["data"]
    assert persisted["id"] == again


async def test_telemetry_failure_does_not_change_successful_writes(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    attempted: list[tuple[str, str | None]] = []

    class Unavailable(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            attempted.append((record.event_name, record.attributes.get("operation")))
            raise RuntimeError("telemetry unavailable")

    logger = logging.getLogger("omnigent.server.routes.inbox_items")
    previous_level = logger.level
    handler = Unavailable()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        posted = await client.post(
            "/v1/inbox/items", json=_body(), headers=_from(_session(stores))
        )
        assert posted.status_code == 200, posted.text
        item_id = posted.json()["item"]["id"]
        [persisted] = (await client.get("/v1/inbox/items")).json()["data"]
        assert (persisted["id"], persisted["status"]) == (item_id, "unread")

        marked = await client.post("/v1/inbox/items/mark-read", json={})
        assert marked.status_code == 200, marked.text
        assert marked.json()["marked_ids"] == [item_id]
        [persisted] = (await client.get("/v1/inbox/items")).json()["data"]
        assert (persisted["id"], persisted["status"]) == (item_id, "read")

        answered = await client.patch(
            f"/v1/inbox/items/{item_id}", json={"resolution": "already_done"}
        )
        assert answered.status_code == 200 and answered.json()["status"] == "done"
        [persisted] = (await client.get("/v1/inbox/items")).json()["data"]
        assert (persisted["id"], persisted["status"], persisted["resolution"]) == (
            item_id,
            "done",
            "already_done",
        )
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
        handler.close()
    assert attempted == [
        ("inbox_item_posted", None),
        ("inbox_item_updated", "mark_read_batch"),
        ("inbox_item_updated", "patch"),
    ]


async def test_mark_read_continues_from_the_cursor(
    client: httpx.AsyncClient, stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.server.routes.inbox_items.MARK_READ_BATCH_LIMIT", 1)
    headers = _from(_session(stores))
    for n in range(2):
        await client.post("/v1/inbox/items", json=_body(topic=f"t{n}"), headers=headers)

    first = (await client.post("/v1/inbox/items/mark-read", json={})).json()
    assert (len(first["marked_ids"]), first["unread_count"]) == (1, 1)
    assert first["next_cursor"] is not None
    rest = (
        await client.post("/v1/inbox/items/mark-read", json={"after": first["next_cursor"]})
    ).json()
    assert (len(rest["marked_ids"]), rest["next_cursor"], rest["unread_count"]) == (1, None, 0)


async def test_authenticated_owners_see_only_their_items(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    session_id = _session(stores)
    stores.permissions.grant("alice@example.com", session_id, LEVEL_OWNER)
    transport = httpx.ASGITransport(app=_app(stores, tmp_path, auth=True))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        alice = {"X-Forwarded-Email": "alice@example.com"}
        bob = {"X-Forwarded-Email": "bob@example.com"}
        posted = await c.post(
            "/v1/inbox/items", json=_body(), headers={**alice, **_from(session_id)}
        )
        assert posted.status_code == 200, posted.text
        item_id = posted.json()["item"]["id"]

        stolen = await c.post(
            "/v1/inbox/items", json=_body(topic="x"), headers={**bob, **_from(session_id)}
        )
        assert stolen.status_code == 403
        assert (await c.get("/v1/inbox/items", headers=bob)).json()["data"] == []
        assert (
            await c.patch(f"/v1/inbox/items/{item_id}", json={"status": "read"}, headers=bob)
        ).status_code == 404
        assert (await c.post("/v1/inbox/items/mark-read", json={}, headers=bob)).json()[
            "marked_ids"
        ] == []
        assert len((await c.get("/v1/inbox/items", headers=alice)).json()["data"]) == 1
        assert (await c.get("/v1/inbox/items", headers=alice)).json()["unread_count"] == 1


async def test_routes_serve_every_agent_while_the_proactive_agent_is_off(
    client: httpx.AsyncClient,
) -> None:
    assert (await client.get("/v1/inbox/items")).status_code == 200
    info = (await client.get("/v1/info")).json()
    assert info["inbox_items_available"] is True
    assert info["proactive_agent_available"] is False


async def test_routes_are_off_without_the_feature(stores: SimpleNamespace, tmp_path: Path) -> None:
    app = _app(stores, tmp_path, enabled=False, proactive_agent=True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        assert (await c.get("/v1/inbox/items")).status_code == 404
        assert (await c.post("/v1/inbox/items/mark-read", json={})).status_code == 404
        assert (await c.post(f"/v1/inbox/items/{'a' * 32}/withdraw")).status_code == 404
        info = (await c.get("/v1/info")).json()
        assert info["inbox_items_available"] is False
        assert info["inbox_mark_all_read"] is False
        # The proactive agent posts to the Inbox, so it is off with it.
        assert info["proactive_agent_available"] is False


async def test_a_per_request_gate_turns_the_routes_on_and_off(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    gate = {"on": False}
    app = _app(stores, tmp_path, user_inbox=lambda: gate["on"])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        assert (await c.get("/v1/inbox/items")).status_code == 404
        gate["on"] = True
        assert (await c.get("/v1/inbox/items")).status_code == 200
        assert (await c.get("/v1/info")).json()["inbox_items_available"] is True


@pytest.mark.parametrize(
    ("item", "error"),
    [
        (_decision(media=[]), "a decision carries one questions block"),
        (_decision(kind="info"), "a decision carries one questions block"),
        (
            _decision(
                media=[{"type": "questions", "questions": [{**_QUESTIONS[0], "recommended": "X"}]}]
            ),
            "recommended must be one of its option labels",
        ),
    ],
)
async def test_a_decision_needs_well_formed_questions(
    asking: httpx.AsyncClient, stores: SimpleNamespace, item: dict[str, Any], error: str
) -> None:
    resp = await asking.post("/v1/inbox/items", json=item, headers=_from(_session(stores)))
    assert resp.status_code == 422
    assert error in resp.text


async def test_without_the_feature_nothing_new_is_asked_or_replied_to(
    client: httpx.AsyncClient,
    asking: httpx.AsyncClient,
    stores: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refused = await client.post(
        "/v1/inbox/items", json=_decision(), headers=_from(_session(stores))
    )
    assert refused.status_code == 400
    _, reply_url = await _posted(client, stores, _body())
    assert (await client.post(reply_url, json={"note": "Later"})).status_code == 404
    # One asked before the feature was turned off can still be answered, but only while its
    # host is here: nothing would deliver the answer later.
    source, answer_url = await _posted(asking, stores, _decision())
    assert (await client.post(answer_url, json={"note": "Your call"})).status_code == 503
    assert _saved(stores, source) == []
    inputs = _connect_host(client, stores, monkeypatch)
    answered = await client.post(answer_url, json={"note": "Your call"})
    assert (answered.status_code, answered.json()["delivery"]) == (200, "sent")
    await inputs.shutdown()


async def test_an_answer_saved_while_its_host_comes_back_is_sent_at_once(
    asking: httpx.AsyncClient, stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, url = await _posted(asking, stores, _decision())
    inputs = asking._transport.app.state.session_inputs  # type: ignore[attr-defined]
    save = inputs.enqueue

    async def enqueue(*args: Any, **kwargs: Any) -> Any:
        saved = await save(*args, **kwargs)
        # The connection's own look for saved answers ran before this one was there.
        _connect_host(asking, stores, monkeypatch)
        return saved

    monkeypatch.setattr(inputs, "enqueue", enqueue)
    try:
        assert (await asking.post(url, json={"note": "Yes"})).json()["delivery"] == "sent"
        await poll_until_async(lambda: len(inputs.sent) == 1, timeout_s=10)
    finally:
        await inputs.shutdown()


async def test_an_answer_becomes_the_sessions_next_message_and_closes_the_item(
    asking: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    source, url = await _posted(asking, stores, _decision())
    empty = await asking.post(url, json={"answers": {"Not a question?": "Yes"}})
    assert (empty.status_code, _saved(stores, source)) == (400, [])

    # The form marks the recommended option's label.
    resp = await asking.post(
        url, json={"answers": {_DATABASE: "Postgres (recommended)"}, "note": "Keep Redis too."}
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    kept = (
        f"Q: {_DATABASE}\nA: Postgres\nQ: Move existing carts?\nA: (skipped)\n"
        "Note: Keep Redis too."
    )
    assert (body["delivery"], body["status"], body["resolution"]) == ("saved", "done", "answered")
    assert (body["feedback_text"], body["unread_count"]) == (kept, 0)
    assert _saved(stores, source) == [f'[Answer to your Inbox question "Cart storage"]\n{kept}']
    [message] = stores.conversations.list_pending_inputs(source)
    assert message.data.startup_options.user_authored is True

    again = await asking.post(url, json={"note": "Actually, Redis"})
    assert again.status_code == 409
    assert len(_saved(stores, source)) == 1


@pytest.mark.parametrize(
    ("first", "status", "kept"),
    [({"note": "First"}, "done", "Note: First"), ({"dismissed": True}, "dismissed", None)],
)
async def test_an_answer_whose_item_stayed_open_is_not_replaced_by_a_later_one(
    asking: httpx.AsyncClient,
    stores: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    first: dict[str, Any],
    status: str,
    kept: str | None,
) -> None:
    source, url = await _posted(asking, stores, _decision())
    with monkeypatch.context() as patch:
        # The server stops between saving the message and closing the item.
        patch.setattr(stores.inbox, "update", lambda *_, **__: None)
        assert (await asking.post(url, json=first)).status_code == 404

    assert (await asking.post(url, json={"note": "Second"})).status_code == 409

    assert len(_saved(stores, source)) == 1
    [item] = (await asking.get("/v1/inbox/items")).json()["data"]
    feedback = item["feedback_text"]
    assert (item["status"], feedback and feedback.splitlines()[-1]) == (status, kept)


async def test_only_the_owner_in_person_answers_and_only_through_its_session(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    transport = httpx.ASGITransport(app=_app(stores, tmp_path, auth=True, decisions=True))
    alice = {"X-Forwarded-Email": "alice@example.com"}
    bob = {"X-Forwarded-Email": "bob@example.com"}
    source, other = _session(stores), _session(stores)
    for session_id in (source, other):
        stores.permissions.grant("alice@example.com", session_id, LEVEL_OWNER)
        stores.permissions.grant("bob@example.com", session_id, LEVEL_OWNER)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        posted = await c.post(
            "/v1/inbox/items", json=_decision(), headers={**alice, **_from(source)}
        )
        path = f"inbox-items/{posted.json()['item']['id']}/answer"
        answers = [
            (source, {**alice, **_from(source)}, 403),
            (source, bob, 404),
            (other, alice, 404),
        ]
        for session_id, headers, status in answers:
            resp = await c.post(
                f"/v1/sessions/{session_id}/{path}", json={"note": "Yes"}, headers=headers
            )
            assert resp.status_code == status, resp.text
    assert _saved(stores, source) == []


@pytest.mark.parametrize(("archived", "status"), [(True, 409), (False, 503)])
async def test_an_answer_its_session_cannot_take_leaves_the_item_open_until_dismissed(
    asking: httpx.AsyncClient, stores: SimpleNamespace, archived: bool, status: int
) -> None:
    # Without a host, nothing can restart the session's runner.
    source, url = await _posted(asking, stores, _decision(), host_id=None, workspace=None)
    if archived:
        stores.conversations.update_conversation(source, archived=True)

    assert (await asking.post(url, json={"note": "Yes"})).status_code == status
    [item] = (await asking.get("/v1/inbox/items")).json()["data"]
    assert item["status"] == "unread"

    dismissed = (await asking.post(url, json={"dismissed": True})).json()
    assert (dismissed["delivery"], dismissed["resolution"]) == ("unsent", "not_now")


async def test_a_dismissed_question_and_a_reply_reach_the_session(
    asking: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    source, url = await _posted(asking, stores, _decision())
    resp = await asking.post(url, json={"dismissed": True})
    assert (resp.status_code, resp.json()["status"]) == (200, "dismissed")
    assert _saved(stores, source)[0].startswith(
        '[The user dismissed your Inbox question "Cart storage" without answering]'
    )

    source, url = await _posted(asking, stores, _body())
    resp = await asking.post(url, json={"note": "Wait until Monday"})
    assert (resp.json()["resolution"], resp.json()["feedback_text"]) == (
        "answered",
        "Wait until Monday",
    )
    assert _saved(stores, source) == [
        '[Reply to your Inbox item "Ramp up the flag"]\nWait until Monday'
    ]


async def test_dismissing_everything_keeps_questions_open(
    asking: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    await _posted(asking, stores, _decision())
    await _posted(asking, stores, _body())
    marked = await asking.post("/v1/inbox/items/mark-read", json={"dismiss": True})
    assert len(marked.json()["marked_ids"]) == 1
    params = [("status", "unread"), ("status", "read")]
    [left] = (await asking.get("/v1/inbox/items", params=params)).json()["data"]
    assert left["kind"] == "decision"


async def test_a_session_needs_the_user_until_its_question_is_closed(
    asking: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    source, url = await _posted(asking, stores, _decision())
    await _posted(asking, stores, _body())

    async def needing() -> dict[str, Any]:
        listed = await execute_tool(
            tool_name="sys_session_list",
            arguments='{"needs_user": true}',
            server_client=asking,
            conversation_id=source,
        )
        return {row["session_id"]: row["waiting_for"] for row in json.loads(listed)["sessions"]}

    waiting = await needing()
    assert list(waiting) == [source]
    [asked] = waiting[source]
    assert (asked["prompt"], len(asked["questions"])) == ("Cart storage", 2)
    assert asked["questions"][0] == {"question": _DATABASE, "options": ["Postgres", "Redis"]}

    assert (await asking.post(url, json={"dismissed": True})).status_code == 200
    assert await needing() == {}
