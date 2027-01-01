"""A caller can list pending prompts across a session tree and answer many at once."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runtime import pending_elicitations
from omnigent.server import session_live_state
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes.sessions import routes_elicitations
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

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


def _park(session_id: str, elicitation_id: str, *ancestors: str) -> None:
    """Park a prompt on *session_id* and mirror it into its ancestors, as live relays do."""
    pending_elicitations.record_publish(session_id, _request(elicitation_id))
    for ancestor_id in ancestors:
        pending_elicitations.record_publish(
            ancestor_id, _request(elicitation_id, target=session_id)
        )


@pytest.fixture(autouse=True)
def _clean_index() -> Iterator[None]:
    yield
    pending_elicitations.reset_for_tests()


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
    _park(grandchild, "elicit_grandchild", child, root)

    everything = await client.get(f"/v1/sessions/{root}/pending-elicitations?descendants=true")
    own = await client.get(f"/v1/sessions/{root}/pending-elicitations")
    middle = await client.get(f"/v1/sessions/{child}/pending-elicitations?descendants=true")

    # The ancestor mirror copies are reported once, against the session to answer on.
    assert _items(everything) == [(root, "elicit_root"), (grandchild, "elicit_grandchild")]
    assert _items(own) == [(root, "elicit_root")]
    assert _items(middle) == [(grandchild, "elicit_grandchild")]
    payload = everything.json()["data"][0]["payload"]
    assert payload["params"]["message"] == "Allow?"


async def test_a_bulk_answer_answers_each_prompt_and_reports_each_result(
    client: httpx.AsyncClient, tree: tuple[str, str, str]
) -> None:
    root, child, grandchild = tree
    _park(child, "elicit_child", root)
    _park(grandchild, "elicit_grandchild", child, root)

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
    _park(child, "elicit_child", root)
    _park(grandchild, "elicit_grandchild", child, root)
    real_resolve = routes_elicitations._resolve_elicitation

    # A runner fault can't be provoked through the test app, so the resolver
    # fails for one prompt to stand in for it.
    async def resolve(session_id: str, data: Mapping[str, Any], *args: Any, **kwargs: Any) -> Any:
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
    _park(child, "elicit_child", root)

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


async def test_the_feed_pages_and_says_when_prompts_were_left_out(
    client: httpx.AsyncClient, tree: tuple[str, str, str]
) -> None:
    root, child, grandchild = tree
    _park(root, "elicit_root")
    _park(child, "elicit_child", root)
    _park(grandchild, "elicit_grandchild", child, root)

    page = await client.get(f"/v1/sessions/{root}/pending-elicitations?descendants=true&limit=2")
    whole = await client.get(f"/v1/sessions/{root}/pending-elicitations?descendants=true")
    too_big = await client.get(f"/v1/sessions/{root}/pending-elicitations?limit=501")

    assert len(_items(page)) == 2
    assert page.json()["has_more"] is True
    assert len(_items(whole)) == 3
    assert whole.json()["has_more"] is False
    assert too_big.status_code == 422


async def test_descendant_prompts_stay_out_of_reach_while_the_tree_feed_is_off(
    app: FastAPI, client: httpx.AsyncClient, tree: tuple[str, str, str]
) -> None:
    root, child, _grandchild = tree
    _park(root, "elicit_root")
    _park(child, "elicit_child", root)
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
