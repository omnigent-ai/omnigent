"""A caller can list pending prompts across a session tree and answer many at once."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runtime import pending_elicitations
from omnigent.server import session_live_state
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes._sessions.helpers import _publish_elicitation_request_to_ancestors
from omnigent.server.routes.sessions import routes_elicitations
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.scheduled.test_fire import FakeHostRegistry

ALICE = "alice@example.com"
BOB = "bob@example.com"


def _request(elicitation_id: str, *, target: str | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {"message": "Allow?", "mode": "form", "requestedSchema": {}}
    if target is not None:
        params["target_session_id"] = target
    return {
        "type": "response.elicitation_request",
        "elicitation_id": elicitation_id,
        "params": params,
    }


def _park(session_id: str, elicitation_id: str) -> None:
    """Park a prompt on *session_id* only."""
    pending_elicitations.record_publish(session_id, _request(elicitation_id))


def _park_in_tree(session_id: str, elicitation_id: str) -> None:
    """Park a prompt and run the live ancestor mirror, which also records the tree's root."""
    _park(session_id, elicitation_id)
    store = session_live_state.conversation_store()
    assert store is not None, "the app fixture configures the live-state store"
    _publish_elicitation_request_to_ancestors(store, session_id, _request(elicitation_id))


def _pages(response: httpx.Response) -> tuple[list[tuple[str, str]], str | None]:
    body = response.json()
    assert body["has_more"] is (body["next_cursor"] is not None)
    return _items(response), body["next_cursor"]


def _set_tree_feed(app: FastAPI, on: bool) -> None:
    enabled = app.state.feature_flags.enabled_features - {Feature.PENDING_PROMPT_TREE_FEED}
    if on:
        enabled |= {Feature.PENDING_PROMPT_TREE_FEED}
    app.state.feature_flags = FeatureFlags(enabled_features=enabled)


@pytest.fixture()
def tree(app: FastAPI) -> tuple[str, str, str]:
    """A root session with a sub-agent child and grandchild, with the tree feed on."""
    _set_tree_feed(app, on=True)
    store = session_live_state.conversation_store()
    assert store is not None, "the app fixture configures the live-state store"
    root = store.create_conversation().id
    child = store.create_conversation(parent_conversation_id=root, kind="sub_agent").id
    grandchild = store.create_conversation(parent_conversation_id=child, kind="sub_agent").id
    return root, child, grandchild


def _items(response: httpx.Response) -> list[tuple[str, str]]:
    assert response.status_code == 200, response.text
    return [(item["session_id"], item["elicitation_id"]) for item in response.json()["data"]]


async def test_the_feed_reports_each_descendant_prompt_against_its_owner(
    client: httpx.AsyncClient, tree: tuple[str, str, str]
) -> None:
    root, child, grandchild = tree
    _park(root, "elicit_root")
    _park_in_tree(grandchild, "elicit_grandchild")

    everything = await client.get(f"/v1/sessions/{root}/pending-elicitations?descendants=true")
    own = await client.get(f"/v1/sessions/{root}/pending-elicitations")
    middle = await client.get(f"/v1/sessions/{child}/pending-elicitations?descendants=true")

    # The ancestor mirror copies are reported once, against the session to answer on.
    assert _items(everything) == [(root, "elicit_root"), (grandchild, "elicit_grandchild")]
    assert _items(own) == [(root, "elicit_root")]
    assert _items(middle) == [(grandchild, "elicit_grandchild")]
    summary = everything.json()["data"][0]["summary"]
    assert (summary["type"], summary["prompt"]) == ("pending_elicitation", "Allow?")


async def test_a_bulk_answer_answers_each_prompt_and_reports_each_result(
    client: httpx.AsyncClient, tree: tuple[str, str, str]
) -> None:
    root, child, grandchild = tree
    _park_in_tree(child, "elicit_child")
    _park_in_tree(grandchild, "elicit_grandchild")

    response = await client.post(
        f"/v1/sessions/{root}/pending-elicitations/answers",
        json={
            "answers": [
                {"session_id": child, "elicitation_id": "elicit_child", "action": "accept"},
                {
                    "session_id": grandchild,
                    "elicitation_id": "elicit_grandchild",
                    "action": "decline",
                },
                {"session_id": child, "elicitation_id": "elicit_gone", "action": "accept"},
            ]
        },
    )

    assert response.status_code == 200, response.text
    assert [result["status"] for result in response.json()["results"]] == [
        "answered",
        "answered",
        "not_pending",
    ]
    session_live_state.submit("test barrier", lambda: None).result(timeout=10)
    left = await client.get(f"/v1/sessions/{root}/pending-elicitations?descendants=true")
    assert _items(left) == []


async def test_an_unexpected_failure_is_reported_on_its_own_verdict(
    client: httpx.AsyncClient,
    tree: tuple[str, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, child, grandchild = tree
    _park_in_tree(child, "elicit_child")
    _park_in_tree(grandchild, "elicit_grandchild")
    real_resolve = routes_elicitations._resolve_elicitation

    # A runner fault can't be provoked through the test app, so the resolver
    # fails for one prompt to stand in for it.
    async def resolve(session_id: str, data: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        if data["elicitation_id"] == "elicit_child":
            raise RuntimeError("runner went away")
        return await real_resolve(session_id, data, *args, **kwargs)

    monkeypatch.setattr(routes_elicitations, "_resolve_elicitation", resolve)
    response = await client.post(
        f"/v1/sessions/{root}/pending-elicitations/answers",
        json={
            "answers": [
                {"session_id": child, "elicitation_id": "elicit_child", "action": "accept"},
                {
                    "session_id": grandchild,
                    "elicitation_id": "elicit_grandchild",
                    "action": "accept",
                },
            ]
        },
    )

    assert response.status_code == 200, response.text
    results = response.json()["results"]
    assert [(r["status"], r["error_code"]) for r in results] == [
        ("error", "internal_error"),
        ("answered", None),
    ]
    assert "runner" not in results[0]["message"]


@contextmanager
def _conversation_reads(store: Any) -> Iterator[Counter[tuple[str, bool]]]:
    """Count each conversation row the store reads, by id and whether labels were projected."""
    reads: Counter[tuple[str, bool]] = Counter()
    get_one, get_many = store.get_conversation, store.get_conversations

    def get_conversation(conversation_id: str, *args: Any, **kwargs: Any) -> Any:
        reads[(conversation_id, "label_keys" in kwargs)] += 1
        return get_one(conversation_id, *args, **kwargs)

    def get_conversations(conversation_ids: Any, *args: Any, **kwargs: Any) -> Any:
        for conversation_id in conversation_ids:
            reads[(conversation_id, "label_keys" in kwargs)] += 1
        return get_many(conversation_ids, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "get_conversation", get_conversation)
        patch.setattr(store, "get_conversations", get_conversations)
        yield reads


async def test_a_members_requests_read_each_conversation_once(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _set_tree_feed(auth_app, on=True)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(ALICE)
    store = session_live_state.conversation_store()
    assert store is not None, "the app fixture configures the live-state store"
    root = store.create_conversation().id
    child = store.create_conversation(parent_conversation_id=root, kind="sub_agent").id
    grandchild = store.create_conversation(parent_conversation_id=child, kind="sub_agent").id
    permissions.grant(ALICE, root, LEVEL_OWNER)
    # A live routing check walks the same ancestors the access check walks.
    auth_app.state.host_store = HostStore(db_uri)
    auth_app.state.host_registry = FakeHostRegistry(set())
    for eid in ("elicit_alone", "elicit_one", "elicit_two", "elicit_three"):
        _park_in_tree(grandchild, eid)
    as_alice = {"X-Forwarded-Email": ALICE}

    async def answer(*eids: str) -> Counter[tuple[str, bool]]:
        with _conversation_reads(store) as reads:
            response = await auth_client.post(
                f"/v1/sessions/{root}/pending-elicitations/answers",
                json={
                    "answers": [
                        {"session_id": grandchild, "elicitation_id": eid, "action": "accept"}
                        for eid in eids
                    ]
                },
                headers=as_alice,
            )
        assert response.status_code == 200, response.text
        assert [r["status"] for r in response.json()["results"]] == ["answered"] * len(eids)
        return reads

    with _conversation_reads(store) as feed_reads:
        listed = await auth_client.get(
            f"/v1/sessions/{grandchild}/pending-elicitations", headers=as_alice
        )
    with _conversation_reads(store) as alone:
        single = await auth_client.post(
            f"/v1/sessions/{grandchild}/elicitations/elicit_alone/resolve",
            json={"action": "accept"},
            headers=as_alice,
        )
    one = await answer("elicit_one")
    two = await answer("elicit_two", "elicit_three")

    assert single.status_code in (200, 202), single.text
    assert len(_items(listed)) == 4
    # Authorization and routing share the ancestors they walk.
    assert all(count == 1 for count in feed_reads.values()), feed_reads
    assert {conversation_id for conversation_id, _ in feed_reads} == {grandchild, child, root}
    # Addressing the verdict through the root reads no row that answering it alone
    # doesn't: the access, routing and descent rows serve the verdict too.
    assert one[(child, True)] == 0, one
    for ancestor in (child, root):
        full = (ancestor, False)
        assert one[full] == alone[full], (alone, one)
        # A second verdict reuses the ancestors the first one read; only the
        # resolver's own per-verdict reads repeat.
        assert two[full] - one[full] == one[full] - 1, (one, two)


async def test_a_bulk_answer_never_reaches_a_prompt_the_caller_could_not_answer(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    for user in (ALICE, BOB):
        permissions.ensure_user(user)
    alices = conversations.create_conversation().id
    bobs = conversations.create_conversation().id
    permissions.grant(ALICE, alices, LEVEL_OWNER)
    permissions.grant(BOB, bobs, LEVEL_OWNER)
    _park(alices, "elicit_alice")
    _park(bobs, "elicit_bob")
    as_bob = {"X-Forwarded-Email": BOB}

    listed = await auth_client.get(f"/v1/sessions/{alices}/pending-elicitations", headers=as_bob)
    addressed_to_alice = await auth_client.post(
        f"/v1/sessions/{alices}/pending-elicitations/answers",
        json={
            "answers": [
                {"session_id": alices, "elicitation_id": "elicit_alice", "action": "accept"}
            ]
        },
        headers=as_bob,
    )
    response = await auth_client.post(
        f"/v1/sessions/{bobs}/pending-elicitations/answers",
        json={
            "answers": [
                {"session_id": alices, "elicitation_id": "elicit_alice", "action": "accept"},
                {"session_id": bobs, "elicitation_id": "elicit_bob", "action": "accept"},
            ]
        },
        headers=as_bob,
    )

    assert listed.status_code in (403, 404)
    assert addressed_to_alice.status_code in (403, 404)
    assert response.status_code == 200, response.text
    results = response.json()["results"]
    assert (results[0]["status"], results[0]["error_code"]) == ("error", "not_found")
    assert results[1]["status"] == "answered"
    assert pending_elicitations.lookup("elicit_alice", conversation_id=alices) is not None
    assert pending_elicitations.lookup("elicit_bob", conversation_id=bobs) is None


async def test_the_change_hook_reports_each_prompt_once_on_its_owner(
    client: httpx.AsyncClient, tree: tuple[str, str, str]
) -> None:
    root, child, _grandchild = tree
    calls: list[tuple[str, str, bool, Mapping[str, Any] | None]] = []
    pending_elicitations.set_prompt_change_hook(
        lambda session_id, prompt_id, pending, payload: calls.append(
            (session_id, prompt_id, pending, payload)
        )
    )
    _park_in_tree(child, "elicit_child")

    response = await client.post(
        f"/v1/sessions/{root}/pending-elicitations/answers",
        json={
            "answers": [
                {"session_id": child, "elicitation_id": "elicit_child", "action": "accept"}
            ]
        },
    )

    assert response.json()["results"][0]["status"] == "answered"
    assert [(s, p, pending) for s, p, pending, _ in calls] == [
        (child, "elicit_child", True),
        (child, "elicit_child", False),
    ]
    opened, resolved = calls[0][3], calls[1][3]
    assert opened is not None and opened["params"]["message"] == "Allow?"
    assert resolved is None


async def test_the_feed_pages_through_every_prompt_by_cursor(
    client: httpx.AsyncClient, tree: tuple[str, str, str]
) -> None:
    root, child, grandchild = tree
    _park(root, "elicit_root_a")
    _park(root, "elicit_root_b")
    _park_in_tree(child, "elicit_child")
    _park_in_tree(grandchild, "elicit_grandchild")
    seen: list[tuple[str, str]] = []
    cursor: str | None = None

    for _ in range(10):
        query = "descendants=true&limit=1" + (f"&cursor={cursor}" if cursor else "")
        page, cursor = _pages(
            await client.get(f"/v1/sessions/{root}/pending-elicitations?{query}")
        )
        assert len(page) <= 1
        seen.extend(page)
        if cursor is None:
            break
    too_big = await client.get(f"/v1/sessions/{root}/pending-elicitations?limit=501")
    forged = await client.get(f"/v1/sessions/{root}/pending-elicitations?cursor=not-a-cursor")

    assert cursor is None
    assert seen[:2] == [(root, "elicit_root_a"), (root, "elicit_root_b")]
    assert sorted(seen[2:]) == sorted([(child, "elicit_child"), (grandchild, "elicit_grandchild")])
    assert too_big.status_code == 422
    assert forged.status_code == 400


async def test_a_page_of_long_prompts_stops_at_its_size_budget_and_continues(
    client: httpx.AsyncClient, tree: tuple[str, str, str]
) -> None:
    root, _child, _grandchild = tree
    long_prompt = "x" * 5000
    for index in range(300):
        event = _request(f"elicit_{index:03d}")
        event["params"]["message"] = long_prompt
        pending_elicitations.record_publish(root, event)
    pages: list[httpx.Response] = []
    cursor: str | None = None

    while len(pages) < 10:
        query = "limit=500" + (f"&cursor={cursor}" if cursor else "")
        pages.append(await client.get(f"/v1/sessions/{root}/pending-elicitations?{query}"))
        _page, cursor = _pages(pages[-1])
        if cursor is None:
            break

    seen = [item for page in pages for item in _items(page)]
    assert cursor is None
    assert len(pages) > 1
    assert seen == [(root, f"elicit_{index:03d}") for index in range(300)]
    assert all(len(page.content) < 300 * 1024 for page in pages)
    first = pages[0].json()["data"][0]["summary"]
    assert first["prompt"] == "x" * routes_elicitations.PENDING_FEED_PROMPT_MAX_CHARS


async def test_a_prompt_with_an_oversized_id_never_breaks_the_cursor(
    client: httpx.AsyncClient, tree: tuple[str, str, str]
) -> None:
    root, child, _grandchild = tree
    long_id = "x" * (pending_elicitations.FEED_PROMPT_ID_MAX_CHARS + 1)
    # The long ids sort first, so a page may otherwise examine nothing it can list.
    _park(root, "a" + long_id)
    _park(root, "elicit_a")
    _park(root, "elicit_c")
    _park_in_tree(child, "a" + long_id)
    _park_in_tree(child, "elicit_child")
    # Escaped in JSON, each of these characters takes 12: the first id is listed,
    # the second's encoding would outgrow the cursor.
    listed_unicode = "\U0001f600" * 40
    unlisted_unicode = "\U0001f600" * 100
    _park(root, unlisted_unicode)
    _park(root, listed_unicode)

    seen: list[tuple[str, str]] = []
    cursor: str | None = None
    for _ in range(10):
        assert cursor is None or len(cursor) <= 1024
        query = "limit=1&descendants=true" + (f"&cursor={cursor}" if cursor else "")
        page, cursor = _pages(
            await client.get(f"/v1/sessions/{root}/pending-elicitations?{query}")
        )
        seen += page
        if cursor is None:
            break

    # The oversized ones are left out and the feed continues past them.
    assert seen == [
        (root, "elicit_a"),
        (root, "elicit_c"),
        (root, listed_unicode),
        (child, "elicit_child"),
    ]
    assert pending_elicitations.identity_for(root, "a" + long_id) is not None


async def test_a_malformed_session_id_fails_only_its_own_verdict(
    client: httpx.AsyncClient, tree: tuple[str, str, str]
) -> None:
    root, child, _grandchild = tree
    _park_in_tree(child, "elicit_child")

    response = await client.post(
        f"/v1/sessions/{root}/pending-elicitations/answers",
        json={
            "answers": [
                {"session_id": "not-a-session", "elicitation_id": "elicit_x", "action": "accept"},
                {"session_id": child, "elicitation_id": "elicit_child", "action": "accept"},
            ]
        },
    )

    assert response.status_code == 200, response.text
    statuses = [(r["session_id"], r["status"]) for r in response.json()["results"]]
    assert statuses == [("not-a-session", "error"), (child, "answered")]


async def test_an_oversized_bulk_answer_is_refused_before_any_verdict_is_delivered(
    client: httpx.AsyncClient, tree: tuple[str, str, str]
) -> None:
    root, _child, _grandchild = tree
    _park(root, "elicit_root")
    answer = {
        "session_id": root,
        "elicitation_id": "elicit_root",
        "action": "accept",
        "content": {"note": "x" * (routes_elicitations.BULK_ANSWER_MAX_BYTES + 1)},
    }
    body = json.dumps({"answers": [answer]}).encode()

    async def chunks() -> AsyncIterator[bytes]:
        for offset in range(0, len(body), 16 * 1024):
            yield body[offset : offset + 16 * 1024]

    url = f"/v1/sessions/{root}/pending-elicitations/answers"
    whole = await client.post(url, content=body, headers={"content-type": "application/json"})
    chunked = await client.post(
        url, content=chunks(), headers={"content-type": "application/json"}
    )

    assert (whole.status_code, chunked.status_code) == (413, 413)
    assert pending_elicitations.identity_for(root, "elicit_root") is not None


ELSEWHERE_HOST_ID = "e1" * 16


async def test_a_tree_served_by_another_replica_sends_the_caller_there(
    app: FastAPI, client: httpx.AsyncClient, tree: tuple[str, str, str], db_uri: str
) -> None:
    root, _child, grandchild = tree
    store = session_live_state.conversation_store()
    assert store is not None
    # The root is bound to a host that is live but tunnels into another replica;
    # the grandchild inherits that host.
    app.state.host_store = HostStore(db_uri)
    app.state.host_store.upsert_on_connect(ELSEWHERE_HOST_ID, "elsewhere-laptop", "local")
    app.state.host_registry = FakeHostRegistry(set())
    store.set_host_id(root, ELSEWHERE_HOST_ID, workspace="/work")
    _park_in_tree(grandchild, "elicit_grandchild")

    feed = await client.get(f"/v1/sessions/{grandchild}/pending-elicitations")
    answered = await client.post(
        f"/v1/sessions/{grandchild}/pending-elicitations/answers",
        json={
            "answers": [
                {
                    "session_id": grandchild,
                    "elicitation_id": "elicit_grandchild",
                    "action": "accept",
                }
            ]
        },
    )

    for response in (feed, answered):
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "wrong_replica"
    assert pending_elicitations.identity_for(grandchild, "elicit_grandchild") is not None


async def test_sessions_outside_the_view_never_stall_the_feed(
    client: httpx.AsyncClient,
    tree: tuple[str, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, child, grandchild = tree
    store = session_live_state.conversation_store()
    assert store is not None
    for index in range(3):
        sibling = store.create_conversation(parent_conversation_id=root, kind="sub_agent").id
        _park_in_tree(sibling, f"elicit_sibling_{index}")
    _park_in_tree(grandchild, "elicit_grandchild")
    # Each request tests one session, so the siblings fill whole windows.
    monkeypatch.setattr(routes_elicitations, "PENDING_FEED_MAX_CANDIDATES", 1)
    seen: list[tuple[str, str]] = []
    cursor: str | None = None
    requests = 0

    while requests < 10:
        requests += 1
        query = "descendants=true" + (f"&cursor={cursor}" if cursor else "")
        page, cursor = _pages(
            await client.get(f"/v1/sessions/{child}/pending-elicitations?{query}")
        )
        seen.extend(page)
        if cursor is None:
            break

    assert seen == [(grandchild, "elicit_grandchild")]
    assert cursor is None
    assert requests > 1


async def test_descendant_prompts_stay_out_of_reach_while_the_tree_feed_is_off(
    app: FastAPI, client: httpx.AsyncClient, tree: tuple[str, str, str]
) -> None:
    root, child, _grandchild = tree
    _park(root, "elicit_root")
    _park_in_tree(child, "elicit_child")
    _set_tree_feed(app, on=False)

    descendants = await client.get(f"/v1/sessions/{root}/pending-elicitations?descendants=true")
    own = await client.get(f"/v1/sessions/{root}/pending-elicitations")
    response = await client.post(
        f"/v1/sessions/{root}/pending-elicitations/answers",
        json={
            "answers": [
                {"session_id": child, "elicitation_id": "elicit_child", "action": "accept"},
                {"session_id": root, "elicitation_id": "elicit_root", "action": "accept"},
            ]
        },
    )

    assert descendants.status_code == 404
    assert _items(own) == [(root, "elicit_root")]
    assert [(r["status"], r["error_code"]) for r in response.json()["results"]] == [
        ("error", "not_found"),
        ("answered", None),
    ]
    assert pending_elicitations.identity_for(child, "elicit_child") is not None


async def test_a_bulk_answer_only_reaches_prompts_in_the_addressed_tree(
    client: httpx.AsyncClient, tree: tuple[str, str, str]
) -> None:
    root, child, _grandchild = tree
    store = session_live_state.conversation_store()
    assert store is not None
    elsewhere = store.create_conversation().id
    _park(elsewhere, "elicit_elsewhere")

    response = await client.post(
        f"/v1/sessions/{child}/pending-elicitations/answers",
        json={
            "answers": [
                {
                    "session_id": elsewhere,
                    "elicitation_id": "elicit_elsewhere",
                    "action": "accept",
                },
                {"session_id": root, "elicitation_id": "elicit_root", "action": "accept"},
            ]
        },
    )

    assert [(r["status"], r["error_code"]) for r in response.json()["results"]] == [
        ("error", "not_found"),
        ("error", "not_found"),
    ]
    assert pending_elicitations.identity_for(elsewhere, "elicit_elsewhere") is not None
