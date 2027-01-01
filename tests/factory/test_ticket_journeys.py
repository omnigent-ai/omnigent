"""Guards ticket journeys, structured asks and atomic validation through HTTP and real stores."""

import hashlib
import json
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import combinations
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from omnigent.db.db_models import SqlProjectTicket, SqlProjectTicketSession
from omnigent.debug_logging import current_request_audit_attrs
from omnigent.errors import OmnigentError
from omnigent.factory import ticket_store, tickets
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server import github_pr_status
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.stores.project_store.access import Grant, Page

# Reuse the existing ASGI server fixtures.
from tests._helpers.statements import is_write_statement, recorded_statements
from tests._helpers.websocket import receive_json_before
from tests.server.conftest import _first_party_origin_on_asgi as _first_party_origin_on_asgi
from tests.server.conftest import mock_llm as mock_llm
from tests.server.conftest import runtime_init as runtime_init
from tests.server.routes.test_factory_routes import (
    AS_ALICE,
    AS_BOB,
    _from_agent,
    _project,
    _share,
    _token_only,
)
from tests.server.routes.test_factory_routes import server as server
from tests.server.test_project_access_provider import ALICE, BOB

FINAL = (
    "The login page now works for people on slow connections. The fix preserves their "
    "work when a request fails and lets them continue without starting again. The linked "
    "pull request contains the evidence, and no further action is needed from the user."
)
SECRET = "gh" + "p_" + "Example0123456789abcdef"
pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def board(server: Any, db_uri: str) -> Any:
    client, _, app = await server("factory")
    project = await _project(client, db_uri)
    path = f"/v1/projects/{project}/tickets"

    async def request(
        method: str, suffix: str = "", *, user: Any = AS_ALICE, status: int = 200, **body: Any
    ) -> Any:
        response = await client.request(
            method,
            path + suffix,
            headers=user,
            json=body if method in ("POST", "PATCH", "PUT") else None,
        )
        assert response.status_code == status, response.text
        return response.json() if response.content else None

    return SimpleNamespace(
        request=request,
        client=client,
        app=app,
        factory=app.state.factory,
        project=project,
        path=path,
    )


async def test_create_can_attach_an_external_link_without_changing_ordinary_tickets(
    board: Any, db_uri: str
) -> None:
    """Guards link creation and pre-write refusal across HTTP, agent scanning and real stores."""
    call = board.request
    url = "https://tracker.example.test/issues/7?view=full#discussion"
    agent = _from_agent(db_uri, ALICE)
    created = await call("POST", title="Linked work", external_ref=url, user=agent)
    events = (await call("GET", f"/{created['id']}/events"))["data"]
    assert [event["kind"] for event in events] == ["created", "output"]
    assert events[1]["payload"] == {"type": "link", "url": url, "ticket_owner_id": ALICE}
    assert (await call("GET", f"/{created['id']}/pull-requests"))["data"] == []
    repeated = await call("POST", title="Linked work", external_ref=url)
    assert repeated["id"] != created["id"]
    # A pull request keeps its link and also lists as one, on a known or an enterprise host.
    for pull_request, canonical in (
        ("https://github.com/Example/Repo/pull/7/files", "https://github.com/example/repo/pull/7"),
        ("https://ghe.example.com/org/repo/pull/123", "https://ghe.example.com/org/repo/pull/123"),
    ):
        linked = await call("POST", title="Linked fix", external_ref=pull_request, user=agent)
        outputs = (await call("GET", f"/{linked['id']}/events"))["data"][1:]
        assert [(output["payload"]["type"], output["payload"]["url"]) for output in outputs] == [
            ("link", pull_request),
            ("pull_request", canonical),
        ]
        listed = await call("GET", f"/{linked['id']}/pull-requests")
        assert listed["data"] == [{"url": canonical}]

    ordinary = await call("POST", title="Ordinary work")
    plain = (await call("GET", f"/{ordinary['id']}/events"))["data"]
    assert [event["kind"] for event in plain] == ["created"]
    assert "external_ref" not in ordinary and "external_ref" not in plain[0]["payload"]

    before = board.factory.tickets.count_project_tickets(board.project)
    for rejected, status in (
        ("javascript:alert(1)", 400),
        ("https://example.test/" + "a" * 2048, 422),
    ):
        await call("POST", title="Invalid link", external_ref=rejected, status=status)
    for secret_url in (
        f"https://tracker.example.test/{SECRET}",
        "https://tracker.example.test/doc?%74oken%3Dexample",
    ):
        refused = await call(
            "POST", title="Secret link", external_ref=secret_url, user=agent, status=400
        )
        assert refused["error"]["code"] == "invalid_input"
    assert board.factory.tickets.count_project_tickets(board.project) == before


async def test_shared_roles_hold_their_levels_and_owner_gates(board: Any, db_uri: str) -> None:
    """Guards critical access grids across HTTP, source identity, sharing and disabled flags."""
    call = board.request
    ticket = "/" + (await call("POST", title="Shared work"))["id"]
    await call("POST", title="Missing source", user=_token_only(ALICE), status=403)
    done = "/" + (await call("POST", title="Finished", stage_id="done"))["id"]
    session_path = ticket + "/sessions/" + uuid.uuid4().hex
    output = {"type": "pull_request", "url": "https://github.com/example/repo/pull/1"}
    for method, suffix, body in (
        ("POST", "", {"title": "Refused", "unknown": True}),
        ("PATCH", ticket, {"final": "false"}),
        ("POST", ticket + "/comments", {"text": ""}),
        ("PATCH", ticket, {"outputs": [{**output, "type": "link"}]}),
        ("PATCH", ticket, {"outputs": [output] * 11}),
    ):
        await call(method, suffix, status=422, **body)
    for suffix in (
        "?limit=101",
        ticket + "/events?since_position=-1",
        "/lanes?group=other",
        "/counts?group=owner&" + "&".join(f"value=lane{number}" for number in range(9)),
    ):
        await call("GET", suffix, status=422)
    missing = "/" + uuid.uuid4().hex
    for method, suffix, body in (
        ("GET", missing, {}),
        ("PATCH", missing, {"title": "Missing"}),
        ("POST", missing + "/comments", {"text": "Missing"}),
        ("GET", missing + "/events", {}),
        ("GET", missing + "/sessions", {}),
        ("GET", missing + "/related", {}),
        ("GET", missing + "/pull-requests", {}),
    ):
        await call(method, suffix, status=404, **body)
    await call("GET", ticket, user=AS_BOB, status=404)
    for level in (LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE):
        _share(db_uri, board.project, level)
        await call("GET", ticket, user=AS_BOB)
        expected = 403 if level == LEVEL_READ else 200
        for method, suffix, body in (
            ("POST", "", {"title": "Filed by a collaborator"}),
            ("POST", ticket + "/comments", {"text": "Ready"}),
            ("PATCH", ticket, {"title": "Updated"}),
            ("PATCH", ticket, {}),
            ("PUT", session_path, {}),
            ("POST", done + "/comments", {"text": FINAL, "final": True}),
        ):
            await call(method, suffix, user=AS_BOB, status=expected, **body)
        response = await board.client.put(
            f"/v1/projects/{board.project}/factory", headers=AS_BOB, json={"enabled": False}
        )
        assert response.status_code == 404
    for key in ("product-ok", "risk-ok", "push-ok", "owner-ok", "approved"):
        value = "a" * 40 if key in ("owner-ok", "approved") else ""
        label = {"key": key, "value": value}
        await call("PATCH", ticket, add_labels=[label], user=_token_only(ALICE), status=403)
        assert label in (await call("PATCH", ticket, add_labels=[label]))["labels"]
    await call("POST", ticket + "/seen", position=0)
    await call("POST", ticket + "/seen", user=_from_agent(db_uri, ALICE), position=0, status=403)
    board.factory.settings.update(board.project, actor_user_id=ALICE, changes={"enabled": False})
    await call("GET", ticket, status=404)
    _share(db_uri, board.project, LEVEL_READ)
    await call("POST", ":delete-all?dry_run=true", user=AS_BOB, status=403)
    _share(db_uri, board.project, LEVEL_MANAGE)
    before = board.factory.tickets.count_project_tickets(board.project)
    preview = await call("POST", ":delete-all?dry_run=true", user=AS_BOB)
    assert preview == {"deleted": 0, "removed_rows": 0, "remaining": before}
    assert board.factory.tickets.count_project_tickets(board.project) == before
    await call("POST", ":delete-all", user=_from_agent(db_uri, ALICE), status=403)
    assert (await call("POST", ":delete-all", user=AS_BOB))["remaining"] == 0


async def test_follow_up_uses_source_owner_with_fresh_approvals(board: Any, db_uri: str) -> None:
    from omnigent.factory.work_rules import software_template, work_rules_fingerprint

    board.factory.settings.update(
        board.project,
        actor_user_id=ALICE,
        changes={"work_rules": software_template().document()},
        expected_config='"' + work_rules_fingerprint({}) + '"',
    )
    call = board.request
    source = await call(
        "POST",
        title="Original request",
        labels=[
            {"key": "kind", "value": "feature"},
            {"key": "product-ok"},
            {"key": "risk-ok"},
            {"key": "push-ok"},
            {"key": "owner-ok", "value": "a" * 40},
            {"key": "approved", "value": "a" * 40},
        ],
    )
    before = board.factory.tickets.count_project_tickets(board.project)
    for level, status in ((None, 404), (LEVEL_READ, 403)):
        if level is not None:
            _share(db_uri, board.project, level)
        await call(
            "POST", title="Refused", source_ticket_id=source["id"], user=AS_BOB, status=status
        )
    other_project = await _project(board.client, db_uri)
    foreign = await board.client.post(
        f"/v1/projects/{other_project}/tickets", headers=AS_ALICE, json={"title": "Private"}
    )
    assert foreign.status_code == 200
    for source_id in (foreign.json()["id"], uuid.uuid4().hex, "not-an-id"):
        refused = await call("POST", title="Refused", source_ticket_id=source_id, status=404)
        assert refused["error"]["message"] == "Ticket not found"
    for override in ("requested_by", "owner_id"):
        await call(
            "POST", title="Refused", source_ticket_id=source["id"], status=422, **{override: BOB}
        )
    assert board.factory.tickets.count_project_tickets(board.project) == before

    board.app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,factory_owner_handoffs"}
    )
    await call("POST", f"/{source['id']}/owner", owner_id=BOB, expected_owner_id=ALICE)
    board.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    agent = _from_agent(db_uri, ALICE)
    follow_up = await call(
        "POST",
        title="Follow-up",
        source_ticket_id=source["id"],
        related_ids=[source["id"]],
        user=agent,
    )
    assert follow_up["requested_by"] == follow_up["owner_id"] == BOB
    assert follow_up["labels"] == [] and follow_up["ask"] is None
    assert follow_up["related_ids"] == [source["id"]]
    events = (await call("GET", f"/{follow_up['id']}/events"))["data"]
    assert len(events) == 1 and events[0]["kind"] == "created"
    assert events[0]["user_id"] == ALICE and events[0]["session_id"] is not None
    assert events[0]["payload"]["source_ticket_id"] == source["id"]
    await call("PATCH", f"/{follow_up['id']}", add_labels=[{"key": "kind", "value": "feature"}])
    gates = await call("GET", f"/{follow_up['id']}/sign-offs")
    assert "product-ok" in {gate["id"] for gate in gates["pending"]}
    original = await call("GET", f"/{source['id']}")
    assert original["requested_by"] == ALICE and original["owner_id"] == BOB
    assert original["labels"] == source["labels"]
    asked = await call(
        "POST",
        title="Question about the source",
        follow_up_for="source_owner",
        user=agent,
        source_ticket_id=source["id"],
        labels=[{"key": "needs-human", "value": "What should we do next?"}],
        external_ref="https://example.test/context",
    )
    assert asked["ask"]["responders"] == [BOB]
    activity = (await call("GET", f"/{asked['id']}/events"))["data"]
    assert [event["kind"] for event in activity] == ["created", "ask", "output"]

    ordinary = await call("POST", title="Ordinary", user=agent)
    assert ordinary["requested_by"] == ordinary["owner_id"] == ALICE
    plain = (await call("GET", f"/{ordinary['id']}/events"))["data"]
    assert "source_ticket_id" not in plain[0]["payload"]
    _share(db_uri, board.project, LEVEL_MANAGE)
    owner_follow_up = await call(
        "POST",
        title="Owner's follow-up",
        source_ticket_id=ordinary["id"],
        labels=[
            {"key": "kind", "value": "feature"},
            {"key": "risk", "value": "Review the rollout"},
            {"key": "needs-human", "value": "product-ok please"},
        ],
        user=AS_BOB,
    )
    assert owner_follow_up["requested_by"] == owner_follow_up["owner_id"] == BOB
    gates = await call("GET", f"/{owner_follow_up['id']}/sign-offs")
    assert "product-ok" in {gate["id"] for gate in gates["pending"]}
    assert owner_follow_up["ask"]["reason"] == "product-ok"
    # A risk approval cannot settle the distinct product requirement.
    partial = await call(
        "POST", f"/{owner_follow_up['id']}/sign-offs", id="risk-ok", snapshot=gates["snapshot"]
    )
    assert {gate["id"] for gate in partial["pending"]} == {"product-ok"}
    assert (await call("GET", f"/{owner_follow_up['id']}"))["ask"] is not None
    # Related links are editable; persisted requester attribution remains unchanged.
    await call("PATCH", f"/{owner_follow_up['id']}", related_ids=[])
    gates = await call("GET", f"/{owner_follow_up['id']}/sign-offs")
    assert "product-ok" in {gate["id"] for gate in gates["pending"]}
    approved = await call(
        "POST", f"/{owner_follow_up['id']}/sign-offs", id="product-ok", snapshot=gates["snapshot"]
    )
    assert approved["pending"] == []
    assert (await call("GET", f"/{owner_follow_up['id']}"))["ask"] is None

    # Automatic work on an owner-owned source follows that owner, irrespective of audit actor.
    automatic_agent = _from_agent(db_uri, BOB)
    automatic = await call(
        "POST",
        title="Automatic owner follow-up",
        source_ticket_id=ordinary["id"],
        user=automatic_agent,
    )
    assert automatic["requested_by"] == automatic["owner_id"] == ALICE
    await call(
        "PATCH",
        f"/{automatic['id']}",
        add_labels=[
            {"key": "kind", "value": "feature"},
            {"key": "risk", "value": "Review"},
            {"key": "needs-human", "value": "risk-ok please"},
        ],
    )
    automatic_gates = await call("GET", f"/{automatic['id']}/sign-offs")
    assert {gate["id"] for gate in automatic_gates["pending"]} == {"risk-ok"}
    audit = (await call("GET", f"/{automatic['id']}/events"))["data"][0]
    assert audit["user_id"] == BOB and audit["session_id"] is not None
    # The same agent explicitly filing for its human caller preserves that caller.
    deliberate = await call(
        "POST",
        title="Human-directed follow-up",
        source_ticket_id=ordinary["id"],
        follow_up_for="caller",
        user=_from_agent(db_uri, BOB),
    )
    assert deliberate["requested_by"] == deliberate["owner_id"] == BOB
    await call("PATCH", f"/{deliberate['id']}", add_labels=[{"key": "kind", "value": "feature"}])
    deliberate_gates = await call("GET", f"/{deliberate['id']}/sign-offs")
    assert {gate["id"] for gate in deliberate_gates["pending"]} == {"product-ok"}
    # Approval rules need only the persisted requester and labels, not provenance.
    from omnigent.factory.signoffs import pending_sign_offs

    for item, expected in ((automatic, {"risk-ok"}), (deliberate, {"product-ok"})):
        stored = board.factory.tickets.get_ticket(board.project, item["id"])
        assert stored is not None
        assert (
            set(
                pending_sign_offs(
                    stored.labels,
                    requested_by=stored.requested_by,
                    owner=ALICE,
                    stage_id=stored.stage_id,
                    settings={"work_rules": software_template().document()},
                )
            )
            == expected
        )
    await call(
        "POST",
        title="Invalid selection",
        source_ticket_id=ordinary["id"],
        follow_up_for=BOB,
        status=422,
    )
    await call("POST", title="Missing source", follow_up_for="caller", status=400)
    await call(
        "POST",
        title="Direct human source-owner selection",
        source_ticket_id=ordinary["id"],
        follow_up_for="source_owner",
        user=AS_BOB,
        status=400,
    )


async def test_ticket_owner_handoff_preserves_requester_and_rejects_stale_or_revoked_targets(
    board: Any, db_uri: str
) -> None:
    """Handoffs preserve exact identities even with case-insensitive share lookups."""
    call = board.request
    created = await call("POST", title="Owned work")
    path = "/" + created["id"]
    assert created["owner_id"] == created["requested_by"] == ALICE
    _share(db_uri, board.project, LEVEL_READ)
    settings_path = f"/v1/projects/{board.project}/factory"

    async def handoffs_available() -> bool:
        response = await board.client.get(settings_path, headers=AS_ALICE)
        assert response.status_code == 200
        return response.json()["ticket_owner_handoffs"]

    @contextmanager
    def single_connection() -> Iterator[None]:
        engine = board.factory.tickets._engine
        active = 0

        def checkout(connection: Any, record: Any, proxy: Any) -> None:
            nonlocal active
            active += 1
            assert active == 1, "Handoff must not need a second pooled connection"

        def checkin(connection: Any, record: Any) -> None:
            nonlocal active
            active -= 1

        sa.event.listen(engine, "checkout", checkout)
        sa.event.listen(engine, "checkin", checkin)
        try:
            yield
        finally:
            sa.event.remove(engine, "checkout", checkout)
            sa.event.remove(engine, "checkin", checkin)
        assert active == 0

    change = {"owner_id": BOB, "expected_owner_id": ALICE}
    before = (await call("GET", path + "/events"))["data"]
    assert not await handoffs_available()
    await call("GET", "/owner-candidates", status=404)
    await call("POST", path + "/owner", status=404, **change)
    assert (await call("GET", path))["owner_id"] == ALICE
    assert (await call("GET", path + "/events"))["data"] == before
    board.app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,factory_owner_handoffs"}
    )
    assert await handoffs_available()
    candidates = await call("GET", "/owner-candidates?limit=1")
    assert {p["user_id"] for p in candidates["data"]} == {ALICE, BOB}
    for level in (LEVEL_READ, LEVEL_EDIT):
        _share(db_uri, board.project, level)
        await call("POST", path + "/owner", user=AS_BOB, status=403, **change)
        await call("GET", "/owner-candidates", user=AS_BOB, status=403)
    await call("POST", path + "/owner", user=_from_agent(db_uri, ALICE), status=403, **change)
    before = (await call("GET", path + "/events"))["data"]
    for invalid_owner in ("outsider@example.test", BOB.upper(), BOB.replace("o", "ó", 1)):
        await call(
            "POST", path + "/owner", owner_id=invalid_owner, expected_owner_id=ALICE, status=400
        )
        assert (await call("GET", path))["owner_id"] == ALICE
        assert (await call("GET", path + "/events"))["data"] == before
    with single_connection():
        assigned = await call("POST", path + "/owner", **change)
    assert assigned["owner_id"] == BOB and assigned["requested_by"] == ALICE
    assert [item["id"] for item in (await call("GET", "?owner=" + BOB))["data"]] == [created["id"]]
    events = (await call("GET", path + "/events"))["data"]
    handoff = next(e for e in events if "owner" in e["payload"])
    assert handoff["user_id"] == ALICE
    assert handoff["payload"]["owner"] == {"before": ALICE, "after": BOB}
    await call("POST", path + "/owner", status=409, **change)
    _share(db_uri, board.project, LEVEL_MANAGE)
    with single_connection():
        await call("POST", path + "/owner", user=AS_BOB, owner_id=BOB, expected_owner_id=BOB)
    assert (await call("GET", path + "/events"))["data"] == events
    with single_connection():
        handed_back = await call(
            "POST", path + "/owner", user=AS_BOB, owner_id=ALICE, expected_owner_id=BOB
        )
    assert handed_back["owner_id"] == ALICE
    await call("POST", path + "/owner", **change)
    board.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    assert not await handoffs_available()
    await call("POST", path + "/owner", owner_id=ALICE, expected_owner_id=BOB, status=404)
    await call("PATCH", path, title="Edited by requester", stage_id="in_progress")
    await call("POST", path + "/comments", text="Ordinary comment")
    reread = await call("GET", path)
    assert reread["owner_id"] == BOB and reread["requested_by"] == ALICE
    board.app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,factory_owner_handoffs"}
    )
    project = board.factory.project(board.project)
    assert project is not None
    board.factory.revoke_project(project, BOB, actor=ALICE)
    await call("POST", path + "/owner", owner_id=BOB, expected_owner_id=BOB, status=400)


async def test_ticket_moves_labels_assignees_and_final_updates(board: Any) -> None:
    """Guards the role and ticket lifecycle across routes, settings and stored activity."""
    call = board.request
    identity_path = f"/v1/projects/{board.project}/identities"
    created = await board.client.post(identity_path, headers=AS_ALICE, json={"name": "Builder"})
    assert created.status_code == 200
    role = created.json()["id"]
    labels = [{"key": "assignee", "value": "  bUiLdEr "}, {"key": "area", "value": "UI"}]
    filed = await call("POST", title="  Ship the fix  ", stage_id="review", labels=labels)
    ticket = "/" + filed["id"]
    assert filed["title"] == "Ship the fix"
    assert filed["stage_id"] == "review" and filed["labels"][0]["identity_id"] == role
    await call("POST", title="Invalid stage", stage_id="missing", status=400)
    await call("PATCH", ticket, stage_id="missing", status=400)
    session = uuid.uuid4().hex
    await call("PUT", ticket + "/sessions/" + session, involvement="Implemented")
    for removed in (True, False):
        assert await call("DELETE", ticket + "/sessions/" + session) == {"removed": removed}
    await call("PATCH", ticket, final=True, status=400)
    await call("PATCH", ticket, comment=FINAL, final=True, status=400)
    await call("PATCH", ticket, add_labels=[{"key": "size", "value": "small"}])
    edited = await call(
        "PATCH", ticket, add_labels=[{"key": "kind", "value": "fix"}], remove_labels=["area"]
    )
    assert [label["key"] for label in edited["labels"]] == ["assignee", "size", "kind"]
    assert edited["latest_update"] == "Updated the ticket"
    replaced = await call("PATCH", ticket, add_labels=[{"key": "size", "value": "large"}])
    assert [label for label in replaced["labels"] if label["key"] == "size"] == [
        {"key": "size", "value": "large"}
    ]
    renamed = await board.client.patch(
        identity_path + "/" + role, headers=AS_ALICE, json={"name": "Maintainer"}
    )
    assert renamed.status_code == 200
    assert (await call("GET", ticket))["labels"][0]["value"] == "Maintainer"
    for changes in (
        {"add_labels": [{"key": f"key{number}"} for number in range(19)]},
        {"add_labels": [{"key": "kind"}], "remove_labels": ["kind"]},
        {"add_labels": [{"key": "duplicate"}, {"key": "duplicate"}]},
    ):
        await call("PATCH", ticket, status=400, **changes)
    await call("POST", ticket + "/comments", text=FINAL, final=True, status=400)
    done = await call("PATCH", ticket, stage_id="done", comment=FINAL, final=True)
    assert done["stage_id"] == "done"

    summary = await call("GET", "/summary")
    assert {stage["id"]: stage["count"] for stage in summary["stages"]} == {
        "open": 0,
        "in_progress": 0,
        "review": 0,
        "done": 1,
    }
    await call("POST", ticket + "/comments", text="Too short", final=True, status=400)
    await call("POST", ticket + "/comments", text=FINAL, final=True)
    events = (await call("GET", ticket + "/events"))["data"]
    assert events[-1]["payload"]["final"] is True
    assert events[-1]["payload"]["audience"] == "human"
    moves = [
        event
        for event in events
        if event["kind"] == "updated" and "stage_id" in event["payload"]["changes"]
    ]
    assert moves[-1]["payload"]["changes"] == {"stage_id": "done"}
    reopened = await call("PATCH", ticket, stage_id="open")
    assert reopened["stage_id"] == "open" and reopened["latest_update"] == "Moved to Open"
    retired = await board.client.post(
        identity_path + "/" + role + "/retire", headers=AS_ALICE, json={"reason": "Finished"}
    )
    assert retired.status_code == 200
    assert (await call("GET", ticket))["labels"][0]["retired"] is True
    await call(
        "POST",
        title="Cannot assign retired work",
        labels=[{"key": "assignee", "value": "Maintainer"}],
        status=400,
    )
    await call(
        "POST",
        title="Retired ID",
        labels=[{"key": "assignee", "value": "identity:" + role}],
        status=400,
    )
    restored = await board.client.post(identity_path + "/" + role + "/restore", headers=AS_ALICE)
    assert restored.status_code == 200
    assigned = await call(
        "POST", title="Restored role", labels=[{"key": "assignee", "value": "identity:" + role}]
    )
    assert assigned["labels"][0]["identity_id"] == role
    assert (
        await board.client.delete(identity_path + "/" + role, headers=AS_ALICE)
    ).status_code == 200
    assert (await call("GET", ticket))["labels"][0]["removed"] is True


async def test_agent_text_is_redacted_and_audited_but_human_text_is_preserved(
    board: Any, db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Guards the critical actor-by-surface privacy grid through HTTP and real storage."""
    caplog.set_level("INFO", logger=tickets.__name__)
    call = board.request
    agent = _from_agent(db_uri, ALICE)
    filed = await call(
        "POST",
        user=agent,
        title="Rotate " + SECRET,
        description=SECRET,
        labels=[{"key": "source", "value": SECRET}, {"key": "needs-human", "value": SECRET}],
    )
    ticket = "/" + filed["id"]
    assert SECRET not in repr(filed) and "[REDACTED]" in filed["title"]
    posted = await call(
        "POST", ticket + "/comments", user=agent, text="Replaced " + SECRET, audience="human"
    )
    assert SECRET not in repr(posted) and posted["comment"]["payload"]["redacted"]
    assert any(label["key"] == "needs-human" for label in posted["ticket"]["labels"])
    for key in ("product-ok", "risk-ok", "push-ok", "owner-ok", "approved"):
        value = "a" * 40 if key in ("owner-ok", "approved") else ""
        await call(
            "PATCH", ticket, user=agent, add_labels=[{"key": key, "value": value}], status=403
        )
    edited = await call(
        "PATCH",
        ticket,
        user=agent,
        add_labels=[{"key": "clean", "value": "ok"}, {"key": "note", "value": SECRET}],
    )
    audit = (await call("GET", ticket + "/events"))["data"][-1]["payload"]["redacted"]
    assert audit == [{"field": "label:1", "rules": ["github_token"]}]
    assert SECRET not in repr(edited)
    changed = await call("PATCH", ticket, user=agent, title=SECRET, description=SECRET)
    assert SECRET not in repr(changed)
    _share(db_uri, board.project, LEVEL_EDIT)
    refreshed = await call(
        "PATCH",
        ticket,
        user=agent,
        add_labels=[{"key": "needs-human", "value": SECRET + "?"}],
        comment=f"@{BOB} please review.",
    )
    assert refreshed["ask"]["responders"] == [BOB]
    assert refreshed["ask"] == (await call("GET", ticket))["ask"]
    events = (await call("GET", ticket + "/events"))["data"]
    assert SECRET not in repr(events) and events[0]["payload"]["redacted"]
    updates = [event for event in events if event["kind"] == "updated"]
    assert updates and all(event["payload"].get("redacted") for event in updates)
    session = uuid.uuid4().hex
    await call("PUT", ticket + "/sessions/" + session, involvement="x" * 501, status=422)
    await call("PUT", ticket + "/sessions/" + session, user=agent, involvement="Used " + SECRET)
    links = (await call("GET", ticket + "/sessions"))["data"]
    assert links[0]["involvement"] == "Used [REDACTED]"
    assert "Stored redacted ticket involvement" in caplog.text and SECRET not in caplog.text
    assert all(
        "github_token" in record.getMessage()
        for record in caplog.records
        if "Stored redacted ticket involvement" in record.getMessage()
    )
    committed = caplog.text.count("Stored redacted ticket involvement")
    await call(
        "PUT",
        "/" + uuid.uuid4().hex + "/sessions/" + session,
        user=agent,
        involvement=SECRET,
        status=404,
    )
    assert caplog.text.count("Stored redacted ticket involvement") == committed
    mixed = "Ab" * 12 + "0123456789"
    for secret in (SECRET, mixed):
        output = [
            {"type": "pull_request", "url": f"https://git.example.com/group/{secret}/pull/7"}
        ]
        for method, suffix, body in (
            ("PATCH", ticket, {"outputs": output}),
            ("POST", ticket + "/comments", {"text": "Opened", "outputs": output}),
        ):
            await call(method, suffix, user=agent, status=400, **body)
    assert mixed.lower() not in repr((await call("GET", ticket + "/events"))["data"])
    human = await call("POST", ticket + "/comments", text=SECRET)
    assert human["comment"]["payload"]["text"] == SECRET
    patched = await call(
        "PATCH", ticket, user=agent, comment="Changed " + SECRET, audience="human"
    )
    event = (await call("GET", ticket + "/events"))["data"][-1]
    assert event["payload"]["redacted"] and SECRET not in repr(patched)
    await call(
        "PATCH", ticket, user=agent, stage_id="done", comment=FINAL + " " + SECRET, final=True
    )
    final = (await call("GET", ticket + "/events"))["data"][-1]["payload"]
    assert final["final"] is True and final["audience"] == "human" and final["redacted"]
    human_ticket = await call(
        "POST", title=SECRET, description=SECRET, labels=[{"key": "source", "value": SECRET}]
    )
    assert (
        human_ticket["title"]
        == human_ticket["description"]
        == human_ticket["labels"][0]["value"]
        == SECRET
    )
    human_path = "/" + human_ticket["id"]
    url = f"https://github.com/example/{SECRET}/pull/1"
    await call("PATCH", human_path, outputs=[{"type": "pull_request", "url": url}])
    assert (await call("GET", human_path + "/pull-requests"))["data"] == [{"url": url.lower()}]


async def test_activity_resolves_visible_person_mentions_without_changing_stored_comments(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = board.request
    _share(db_uri, board.project, LEVEL_EDIT)
    ticket = await call("POST", title="Mention presentation")
    text = f"Thanks @Bob. Keep `@Alice`, @{BOB}, and @unknown as written."

    posted = await call("POST", f"/{ticket['id']}/comments", text=text)
    expected = [
        {"form": "bob", "label": "Bob"},
        {"form": BOB, "label": "Bob"},
    ]
    assert posted["comment"]["payload"]["person_mentions"] == expected

    stored = board.factory.tickets.list_events(board.project, ticket["id"]).items[-1]
    assert stored.payload == {"text": text, "audience": "human", "ticket_owner_id": ALICE}
    activity = (await call("GET", f"/{ticket['id']}/events"))["data"][-1]
    assert activity["payload"]["person_mentions"] == expected

    project = board.factory.project(board.project)
    assert project is not None
    hidden = "charlie@example.test"
    board.factory.grant_project(project, hidden, LEVEL_READ, actor=ALICE)
    hidden_comment = await call("POST", f"/{ticket['id']}/comments", text="Ask @Charlie.")
    assert hidden_comment["comment"]["payload"]["person_mentions"] == [
        {"form": "charlie", "label": "Charlie"}
    ]
    reader_activity = await call("GET", f"/{ticket['id']}/events", user=AS_BOB)
    assert "person_mentions" not in reader_activity["data"][-1]["payload"]

    reader_ticket = await call("POST", user=AS_BOB, title="Reader-owned ticket")
    reader_comment = await call(
        "POST", f"/{reader_ticket['id']}/comments", user=AS_BOB, text="Ask @Alice."
    )
    assert "person_mentions" not in reader_comment["comment"]["payload"]

    control_ticket = await call("POST", title="No mention")
    control_path = f"/{control_ticket['id']}"
    with recorded_statements(db_uri) as baseline:
        await call("POST", control_path + "/comments", text="No person mentioned")
        await call("GET", control_path + "/events")

    code_ticket = await call("POST", title="Code mention")
    code_path = f"/{code_ticket['id']}"
    with recorded_statements(db_uri) as code_statements:
        await call("POST", code_path + "/comments", text="~~~\n@Bob\n~~~ and ``@Bob``")
        await call("GET", code_path + "/events")
    assert sum("project_shares" in statement for statement in code_statements) == sum(
        "project_shares" in statement for statement in baseline
    )

    provider = board.factory._access_provider

    def incomplete_grants(_project: Any, *, after: str | None, limit: int) -> Page[Grant]:
        start = int(after or 0)
        return Page(
            [
                Grant(user_id=f"member{index:03d}@example.test", level=LEVEL_READ)
                for index in range(start, start + limit)
            ],
            str(start + limit),
        )

    truncated_ticket = await call("POST", title="Large membership")
    truncated_path = f"/{truncated_ticket['id']}"
    with monkeypatch.context() as patched:
        patched.setattr(provider, "grants", incomplete_grants)
        truncated_comment = await call(
            "POST", truncated_path + "/comments", text="Ask @member000."
        )
        assert "person_mentions" not in truncated_comment["comment"]["payload"]
        truncated_activity = (await call("GET", truncated_path + "/events"))["data"][-1]
        assert truncated_activity["payload"] == {
            "text": "Ask @member000.",
            "audience": "human",
            "ticket_owner_id": ALICE,
        }

    def fail_grants(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("lookup unavailable")

    with monkeypatch.context() as patched:
        patched.setattr(provider, "grants", fail_grants)
        fallback = await call("GET", f"/{ticket['id']}/events")
        assert fallback["data"][-1]["payload"] == {
            "text": "Ask @Charlie.",
            "audience": "human",
            "ticket_owner_id": ALICE,
        }


async def test_search_and_owner_filters_page_at_the_public_maximum(board: Any) -> None:
    """Guards public search and paging; request parsing and database continuation interact."""
    call = board.request
    for index in range(101):
        await call("POST", title=f"Login fix {index}", description="Slow connections")
    one = await call("GET", "?limit=1")
    assert len(one["data"]) == 1 and one["next_cursor"]
    page = await call("GET", "?limit=100")
    assert len(page["data"]) == 100 and page["next_cursor"]
    last = await call("GET", "?limit=100&after=" + page["next_cursor"])
    assert len(last["data"]) == 1 and last["next_cursor"] is None
    assert page["data"][0]["id"] != last["data"][0]["id"]
    assert len((await call("GET", "/search?q=login+connections&limit=100"))["data"]) == 100
    assert (await call("GET", "/search?q=login+missing"))["data"] == []
    described = "/" + (await call("POST", title="Different", description="UPPERCASE clue"))["id"]
    distractor = (
        "/"
        + (await call("POST", title="Label only", labels=[{"key": "note", "value": "UPPERCASE"}]))[
            "id"
        ]
    )
    await call("POST", distractor + "/comments", text="UPPERCASE")
    matches = (await call("GET", "/search?q=UPPERCASE"))["data"]
    assert [item["id"] for item in matches] == [described[1:]]
    assert matches[0]["match"] == {"field": "description", "snippet": "UPPERCASE clue"}
    await call("GET", "/search?q=%20%20", status=400)
    narrow = await call("GET", "/search?q=login&limit=1")
    assert len(narrow["data"]) == 1 and narrow["next_cursor"]
    owner = await call("GET", "?owner=" + ALICE + "&limit=100")
    assert len(owner["data"]) == 100 and owner["next_cursor"]
    assert (await call("GET", "?owner=missing"))["data"] == []
    await call("GET", "?owner=missing&after=" + owner["next_cursor"], status=400)
    await call("GET", "/search?q=login&after=x:y", status=400)
    await call("GET", "/lanes?group=owner&after=" + "x" * 1401, status=422)


async def test_number_search_puts_the_named_ticket_first_without_longer_numbers(
    board: Any, server: Any, db_uri: str
) -> None:
    """Guards number search: direct read, exact-number mentions, access and word search."""
    call = board.request
    made = [await call("POST", title=f"Filler {index}") for index in range(12)]
    target = made[1]
    number = target["number"]
    assert number is not None
    longer = await call(
        "POST", title="Release notes", description=f"Production T-{number}65 rolled out"
    )
    mention = await call(
        "POST",
        title="Follow-up",
        description=f"Supersedes T-{number}3. " + "Notes. " * 60 + f"Blocked on #{number} today",
    )
    newest = await call("POST", title=f"Retry T{number}")
    await call("PATCH", "/" + target["id"], stage_id="done", comment=FINAL, final=True)
    for form in (f"T-{number}", f"t-{number}", f"T{number}", f"#{number}", f" T-{number} "):
        found = (await call("GET", "/search?q=" + form.replace("#", "%23")))["data"]
        assert found[0]["id"] == target["id"], form
        assert sorted(item["id"] for item in found[1:]) == sorted([newest["id"], mention["id"]])
        assert found[0]["match"] == {"field": "number", "snippet": ""}
        quoted = next(item for item in found if item["id"] == mention["id"])
        assert quoted["match"]["snippet"].endswith(f"Blocked on #{number} today")
    counts = (await call("GET", f"/summary?q=T-{number}"))["stages"]
    assert {stage["id"]: stage["count"] for stage in counts if stage["count"]} == {
        "open": 2,
        "done": 1,
    }
    expected = [item["id"] for item in found]
    owned = (await call("GET", f"/search?q=T-{number}&owner={ALICE}"))["data"]
    assert [item["id"] for item in owned] == expected
    assert (await call("GET", f"/search?q=T-{number}&owner=missing"))["data"] == []
    assert (await call("GET", "/search?q=T-999"))["data"] == []
    words = (await call("GET", f"/search?q=production+T-{number}65"))["data"]
    assert [item["id"] for item in words] == [longer["id"]]
    fillers = (await call("GET", "/search?q=filler&limit=50"))["data"]
    assert sorted(item["id"] for item in fillers) == sorted(item["id"] for item in made)
    assert all(item["match"]["field"] == "title" for item in fillers)
    for filtered in ("", f"&owner={ALICE}"):
        cursor, pages = None, []
        while True:
            suffix = f"&after={cursor}" if cursor else ""
            page = await call("GET", f"/search?q=T-{number}&limit=1{filtered}{suffix}")
            assert len(page["data"]) <= 1
            pages += [item["id"] for item in page["data"]]
            if not (cursor := page["next_cursor"]):
                break
        assert pages == expected, filtered
    # Servers that predate number search refuse its cursors with their usual 400.
    first = await call("GET", f"/search?q=T-{number}&limit=1&owner={ALICE}")
    plain = await call("GET", f"/search?q=T-{number}&limit=1")
    old_mark = _main_search_mark(board.project, f"t-{number}", ALICE)
    for refused, fingerprint in ((first, old_mark), (plain, None)):
        with pytest.raises(OmnigentError):
            tickets._store_cursor(refused["next_cursor"], fingerprint)
    await call("GET", f"/search?q=T-{number}", user=AS_BOB, status=404)


def _main_search_mark(project: str, term: str, owner: str | None) -> str:
    """The filtered-search cursor fingerprint servers without number search compute."""
    scope = [0, project, ALICE, "search", None, [term], None, owner]
    return hashlib.sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()[:16]


async def test_number_search_continues_an_older_servers_cursor_without_skipping(
    board: Any, db_uri: str
) -> None:
    """Guards rolling deploys: an older server's search cursor loses no ticket here."""
    call = board.request
    order = (15, 14, 12)
    ids = {}
    for number in range(1, 16):
        title = "Work T-12" if number in order else f"Filler {number}"
        ids[number] = (await call("POST", title=title))["id"]
    # Each match gets its own creation second, the highest number newest, as on a real board.
    stamps = {number: 1_700_000_000 + number for number in order}
    with sa.create_engine(db_uri).begin() as connection:
        for number, stamp in stamps.items():
            connection.execute(
                sa.update(SqlProjectTicket)
                .where(SqlProjectTicket.id == ids[number])
                .values(created_at=stamp)
            )
    matches = [ids[number] for number in order]
    resume = f"{stamps[order[0]]}:{matches[0]}"
    mark = _main_search_mark(board.project, "t-12", ALICE)
    for filtered, cursor, old_mark in (
        ("", resume, None),
        (f"&owner={ALICE}", f"f1.{mark}.{resume}", mark),
    ):
        delivered = [matches[0]]
        while cursor:
            page = await call("GET", f"/search?q=T-12&limit=1{filtered}&after={cursor}")
            delivered += [item["id"] for item in page["data"]]
            if cursor := page["next_cursor"]:
                # Every cursor this server hands out is one an older server refuses.
                with pytest.raises(OmnigentError):
                    tickets._store_cursor(cursor, old_mark)
        assert delivered == matches, filtered


async def test_activity_capacity_preserves_stage_moves_and_final_updates(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guards cap exceptions; final updates and stage reserves cross transaction paths."""
    call = board.request
    monkeypatch.setattr(ticket_store, "TICKET_EVENT_CAP", 8)
    monkeypatch.setattr(ticket_store, "STAGE_MOVE_RESERVE", 3)
    ticket = "/" + (await call("POST", title="Busy ticket"))["id"]
    for index in range(4):
        await call("POST", ticket + "/comments", text=f"Progress {index}")
    await call("POST", ticket + "/comments", text="Too much", status=409)
    await call("PATCH", ticket, stage_id="review", title="Mixed edit", status=409)
    await call("PATCH", ticket, stage_id="done", comment="An ordinary note", status=409)
    done = await call("PATCH", ticket, stage_id="done", comment=FINAL, final=True)
    assert done["stage_id"] == "done" and done["latest_update"] == FINAL
    assert (await call("PATCH", ticket, stage_id="review"))["stage_id"] == "review"
    await call("PATCH", ticket, stage_id="done", status=409)
    assert (await call("GET", ticket))["stage_id"] == "review"


async def test_outputs_are_distinct_and_activity_cursors_resume_in_both_directions(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guards viewer access and credentials as a critical security grid through GitHub."""
    call = board.request
    ticket = "/" + (await call("POST", title="Link the work"))["id"]
    pr = "https://github.com/example/repo/pull/1"
    other = pr + "1"
    outputs = [{"type": "pull_request", "url": url} for url in (pr, pr + "/files", other)]
    await call("POST", ticket + "/comments", text="Opened the fix", outputs=outputs)

    viewer = ALICE

    async def credential(_state: Any, user_id: str | None) -> tuple[str, str]:
        assert user_id == viewer, "GitHub credentials must belong to the viewer"
        return f"user:{user_id}", f"token:{user_id}"

    async def statuses(urls: list[str], *, scope: str, token: str | None) -> list[Any]:
        for user, url, state in ((ALICE, pr, "MERGED"), (BOB, other, "OPEN")):
            if scope == f"user:{user}" and token == f"token:{user}" and urls == [other, pr]:
                return [{"url": url, "state": state}]
        return []

    monkeypatch.setattr(github_pr_status, "viewer_credential", credential)
    monkeypatch.setattr(github_pr_status, "pull_request_statuses", statuses)
    await call(
        "GET", ticket + "/pull-requests/status", user=_from_agent(db_uri, ALICE), status=403
    )
    assert (await call("GET", ticket + "/pull-requests/status"))["data"] == [
        {"url": pr, "state": "MERGED"}
    ]
    viewer = BOB
    await call("GET", ticket + "/pull-requests/status", user=AS_BOB, status=404)
    _share(db_uri, board.project, LEVEL_READ)
    assert (await call("GET", ticket + "/pull-requests/status", user=AS_BOB))["data"] == [
        {"url": other, "state": "OPEN"}
    ]
    events = (await call("GET", ticket + "/events"))["data"]
    assert [event["kind"] for event in events] == ["created", "comment", "output", "output"]
    assert (await call("GET", ticket + "/pull-requests"))["data"] == [{"url": other}, {"url": pr}]
    forward = await call("GET", ticket + "/events?limit=1")
    assert forward["next_cursor"] and forward["data"][0]["position"] == 0
    after = await call("GET", ticket + "/events?since_position=0&limit=1")
    assert after["data"][0]["position"] == 1 and after["next_cursor"]
    resumed = await call("GET", ticket + "/events?after=" + after["next_cursor"])
    assert [event["position"] for event in resumed["data"]] == [2, 3]
    reverse = await call("GET", ticket + "/events?newest_first=true&limit=1")
    assert reverse["data"][0]["position"] == 3 and reverse["next_cursor"]
    resumed = await call(
        "GET",
        ticket
        + "/events?newest_first=true&since_position=0&limit=1&after="
        + reverse["next_cursor"],
    )
    assert [event["position"] for event in resumed["data"]] == [2]
    monkeypatch.setattr(tickets, "PULL_REQUESTS_MAX", 1)
    linked = await call("PATCH", ticket, outputs=[{"type": "pull_request", "url": pr + "2"}])
    assert linked["latest_update"] == "Linked a pull request"
    links = await call("GET", ticket + "/pull-requests")
    assert links["next_cursor"]
    assert (await call("GET", ticket + "/pull-requests?after=" + links["next_cursor"]))["data"]
    children = [(await call("POST", title=f"Related {index}"))["id"] for index in range(2)]
    await call("PATCH", ticket, related_ids=[*children, uuid.uuid4().hex])
    await call("GET", ticket + "/related?after=bad", status=400)
    cursor, found = None, []
    for _ in range(3):
        suffix = ticket + "/related?limit=1" + ("&after=" + cursor if cursor else "")
        page = await call("GET", suffix)
        assert len(page["data"]) <= 1
        found += [item["id"] for item in page["data"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert sorted(found) == sorted(children) and cursor is None
    await call("PATCH", ticket, related_ids=[])
    assert (await call("GET", ticket + "/related"))["data"] == []


async def test_activity_position_window_pages_backwards(board: Any, db_uri: str) -> None:
    # Guards exclusive position bounds and reverse cursors with one bounded listing query.
    call = board.request
    ticket = "/" + (await call("POST", title="Long discussion"))["id"]
    for index in range(12):
        await call("POST", ticket + "/comments", text=f"Update {index}")

    window = ticket + "/events?newest_first=true&before_position=10&limit=3"
    with recorded_statements(db_uri) as statements:
        page = await call("GET", window)
    assert sum("FROM project_ticket_events" in sql for sql in statements) == 1
    assert [event["position"] for event in page["data"]] == [9, 8, 7]
    assert page["next_cursor"]
    resumed = await call("GET", window + "&after=" + page["next_cursor"])
    assert [event["position"] for event in resumed["data"]] == [6, 5, 4]

    page = await call("GET", ticket + "/events?since_position=3&before_position=8")
    assert [event["position"] for event in page["data"]] == [4, 5, 6, 7]
    assert page["next_cursor"] is None


async def test_cleanup_keeps_committed_batches(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guards cleanup recovery; HTTP must preserve independently committed database batches."""
    ticket = (await board.request("POST", title="Interrupted cleanup"))["id"]
    for _ in range(3):
        await board.request("POST", "/" + ticket + "/comments", text="History")
    store = board.factory.tickets
    batches = 0
    hints: list[Any] = []
    stop = board.factory.on_ticket_activity(hints.append)

    def interrupted(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        nonlocal batches
        if (
            sql.lstrip().upper().startswith("SELECT")
            and "FROM project_tickets" in sql
            and "ORDER BY project_tickets.id" in sql
        ):
            batches += 1
            if batches == 2:
                raise RuntimeError("Interrupted cleanup")

    with monkeypatch.context() as limits:
        limits.setattr(ticket_store, "DELETE_BATCH", 2)
        sa.event.listen(store._engine, "before_cursor_execute", interrupted)
        try:
            with pytest.raises(RuntimeError, match="Interrupted cleanup"):
                await board.request("POST", ":delete-all")
        finally:
            sa.event.remove(store._engine, "before_cursor_execute", interrupted)
            stop()
    assert len(store.list_events(board.project, ticket).items) == 2
    # The committed batch still reaches open panels: one whole-project hint.
    assert [(hint.project_id, hint.ticket_ids) for hint in hints] == [(board.project, None)]
    assert (await board.request("POST", ":delete-all")) == {
        "deleted": 1,
        "removed_rows": 3,
        "remaining": 0,
    }
    assert store.get_ticket(board.project, ticket) is None


@pytest.mark.parametrize("unavailable", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
async def test_storage_errors_keep_status_retry_advice_and_private_text_separate(
    board: Any, caplog: Any, unavailable: bool, wrapped: bool
) -> None:
    """Guards HTTP storage-failure privacy; driver errors cross several translation layers."""
    from omnigent.db.envelope import EnvelopeCipherUnavailableError, EnvelopeDecodeError

    def fail(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        if sql.lstrip().upper().startswith("SELECT") and "FROM project_tickets" in sql:
            error = (EnvelopeCipherUnavailableError if unavailable else EnvelopeDecodeError)(
                "private stored content and key-service details"
            )
            if wrapped:
                raise sa.exc.StatementError(
                    "private parameters", sql, {"secret": "private"}, error
                )
            raise error

    engine = board.factory.tickets._engine
    sa.event.listen(engine, "before_cursor_execute", fail)
    try:
        response = await board.client.get(board.path, headers=AS_ALICE)
    finally:
        sa.event.remove(engine, "before_cursor_execute", fail)
    assert response.status_code == (503 if unavailable else 500)
    assert response.json()["error"]["code"] == (
        "storage_unavailable" if unavailable else "stored_content_unreadable"
    )
    assert response.headers.get("retry-after") == ("1" if unavailable else None)
    assert "private" not in response.text and "private" not in caplog.text


async def test_filter_routes_bind_capabilities_lanes_and_counts(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guards the filter journey; HTTP value parsing must preserve stored owner distinctions."""
    call = board.request
    settings_path = f"/v1/projects/{board.project}/factory"
    settings = (await board.client.get(settings_path, headers=AS_ALICE)).json()
    assert settings["ticket_filters"] and settings["ticket_filter_groups"] == ["owner", "kind"]
    # Capability values must match the filters clients can safely offer.
    assert settings["ticket_action_filters"] == {
        "needs": ["you", "input"],
        "unknown_counts": True,
    }
    _share(db_uri, board.project, LEVEL_EDIT)
    for user in (AS_ALICE, AS_ALICE, AS_BOB):
        await call("POST", title="Owned", user=user)
    unowned = board.factory.tickets.create_ticket(
        board.project,
        title="Unowned",
        description="",
        stage_id="open",
        actor=ticket_store.EventActor(user_id=ALICE),
    )
    assert [item["id"] for item in (await call("GET", "?owner="))["data"]] == [unowned.id]
    _share(db_uri, board.project, LEVEL_READ)
    monkeypatch.setattr(ticket_store, "FILTER_LANES_MAX", 1)
    first = await call("GET", "/lanes?group=owner", user=AS_BOB)
    assert first["lanes"] == [{"value": ALICE}] and first["has_more"]
    last = await call("GET", "/lanes?group=owner&after=" + first["next_cursor"], user=AS_BOB)
    assert (
        last["lanes"] == [{"value": BOB}, {"value": "", "no_value": True}]
        and last["next_cursor"] is None
    )
    counts = await call("GET", "/counts?group=owner&value=" + ALICE + "&value=", user=AS_BOB)
    assert [lane["value"] for lane in counts["lanes"]] == [ALICE, ""]
    assert [lane["stages"][0] for lane in counts["lanes"]] == [
        {"id": "open", "count": 2, "more": False},
        {"id": "open", "count": 1, "more": False},
    ]


@pytest.mark.parametrize(
    "scenario",
    [
        "plain",
        "malformed",
        "custom",
        "yours",
        "needs",
        "needs_input",
        "legacy",
        "reader",
        "tenant",
        "denied",
        "factory_off",
        "flag_off",
    ],
)
async def test_kind_grouping_pages_counts_and_gates(
    board: Any, db_uri: str, scenario: str
) -> None:
    """Guards paging, action intersections, legacy NULLs and critical grouping security gates."""
    from urllib.parse import urlencode

    from omnigent.db.db_models import SqlProject, SqlProjectTicket, workspace_scope
    from omnigent.stores.project_store.sqlalchemy_store import decode_config, encode_config

    call = board.request
    needs = {"needs": "you", "needs_input": "input"}.get(scenario)
    endpoints = (
        "/lanes?group=kind",
        "/counts?group=kind&value=bug&value=",
        "?stage_id=open&kind=bug",
        "?stage_id=open&kind=",
    )
    if scenario in ("denied", "factory_off", "flag_off"):
        if scenario == "factory_off":
            board.factory.settings.update(
                board.project, actor_user_id=ALICE, changes={"enabled": False}
            )
        elif scenario == "flag_off":
            board.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
        for endpoint in endpoints:
            with recorded_statements(db_uri) as statements:
                await call(
                    "GET", endpoint, user=AS_BOB if scenario == "denied" else AS_ALICE, status=404
                )
            assert not any("project_tickets" in sql for sql in statements)
        return

    _share(
        db_uri,
        board.project,
        LEVEL_READ if scenario == "reader" else LEVEL_MANAGE if needs == "input" else LEVEL_EDIT,
    )
    store = board.factory.tickets
    settings_path = f"/v1/projects/{board.project}/factory"
    opened = await board.client.get(settings_path, headers=AS_ALICE)
    rules = opened.json()["software_template"]
    for entry in rules["kinds"]:
        if entry["id"] == "bug":
            entry["name"] = "Defect"
        if entry["id"] == "feature":
            entry["name"] = "Enhancement"
    configured = await board.client.patch(
        settings_path + "/settings",
        headers={**AS_ALICE, "If-Match": opened.headers["ETag"]},
        json={"work_rules": rules},
    )
    assert configured.status_code == 200, configured.text
    seeds = []
    for i in range(9):
        labels = [{"key": "kind", "value": "bug"}]
        stage = "review" if i % 3 == 2 else "open"
        owner = BOB if needs is None and i % 2 else ALICE
        asked = needs is not None and i % 2 == 0
        if asked:
            responder = ALICE if needs == "input" else BOB
            labels.append({"key": "needs-human", "value": f"@{responder} please answer"})
            data = await call(
                "POST",
                title=f"Grouped {i}",
                labels=labels,
                stage_id=stage,
                user=AS_BOB if needs == "input" else AS_ALICE,
            )
            ticket = store.get_ticket(board.project, data["id"])
        else:
            ticket = store.create_ticket(
                board.project,
                title=f"Grouped {i}",
                description="",
                stage_id=stage,
                labels=labels,
                requested_by=owner,
                actor=ticket_store.EventActor(user_id=owner),
            )
        seeds.append((ticket, "bug", asked))
    for kind in ("feature", None, "private prose"):
        ticket = store.create_ticket(
            board.project,
            title=kind or "No kind",
            description="",
            stage_id="open",
            labels=[{"key": "kind", "value": kind}] if kind else [],
            requested_by=ALICE,
            actor=ticket_store.EventActor(user_id=ALICE),
        )
        seeds.append((ticket, "feature" if kind == "feature" else None, False))
    incident = ""
    if scenario == "custom":
        fingerprint = configured.json()["work_rules_fingerprint"]
        configured = await board.client.patch(
            settings_path + "/settings",
            headers={**AS_ALICE, "If-Match": f'"{fingerprint}"'},
            json={"work_rules": {"action": "add", "value": "Incident"}},
        )
        assert configured.status_code == 200, configured.text
        incident = configured.json()["work_rules"]["kinds"][-1]["id"]
        unclassified = seeds[-2][0]
        await call("PATCH", "/" + unclassified.id, add_labels=[{"key": "kind", "value": incident}])
        seeds[-2] = (store.get_ticket(board.project, unclassified.id), incident, False)
    if scenario == "malformed":
        with store._session_immediate("seed_legacy_kind_metadata") as session:
            row = session.get(SqlProject, (0, board.project))
            config = decode_config(row.config)
            config["factory"]["kinds"] = [{"id": [], "name": "Malformed legacy name"}]
            row.config = encode_config(config)
    if scenario == "legacy":
        legacy = seeds[0][0]
        with store._engine.begin() as connection:
            connection.execute(
                sa.update(SqlProjectTicket)
                .where(
                    SqlProjectTicket.workspace_id == 0,
                    SqlProjectTicket.project_id == board.project,
                    SqlProjectTicket.id == legacy.id,
                )
                .values(kind=None)
            )
        seeds[0] = (legacy, None, False)
    if scenario == "tenant":
        for workspace, project in ((17, board.project), (0, uuid.uuid4().hex)):
            with workspace_scope(workspace):
                with store._engine.begin() as connection:
                    connection.execute(
                        sa.insert(SqlProject).values(
                            workspace_id=workspace,
                            id=project,
                            name=f"Tenant project {workspace}",
                            user_id=ALICE,
                            created_at=0,
                            updated_at=None,
                            config=None,
                        )
                    )
                store.create_ticket(
                    project,
                    title="Other tenant or project",
                    description="",
                    stage_id="open",
                    labels=[{"key": "kind", "value": "bug"}],
                    actor=ticket_store.EventActor(user_id=ALICE),
                )

    user = AS_BOB if scenario in ("yours", "needs", "needs_input", "reader") else AS_ALICE
    if scenario == "plain":
        for invalid in ("Bug", " bug ", "private prose"):
            await call("GET", "?" + urlencode({"kind": invalid}), user=user, status=400)
    settings = (
        await board.client.get(f"/v1/projects/{board.project}/factory", headers=user)
    ).json()
    assert "kind" in settings["ticket_filter_groups"]
    lanes = await call("GET", "/lanes?group=kind", user=user)
    expected_lanes = [
        {"value": "bug", "label": "Defect"},
        {"value": "feature", "label": "Enhancement"},
        {"value": "", "no_value": True},
    ]
    if scenario == "custom":
        expected_lanes.insert(-1, {"value": incident, "label": "Incident"})
    assert lanes["lanes"] == expected_lanes
    action = {"owner": BOB} if scenario == "yours" else {"needs": needs} if needs else {}
    eligible = [
        (t, kind)
        for t, kind, asked in seeds
        if (scenario != "yours" or t.owner_id == BOB) and (needs is None or asked)
    ]
    if scenario == "plain":
        for endpoint in ("?kind=bug&owner=a%00b", "/counts?group=kind&value=bug&owner=a%00b"):
            await call("GET", endpoint, user=user, status=400)
    counted = await call(
        "GET",
        "/counts?"
        + urlencode(
            [
                ("group", "kind"),
                *(("value", lane["value"]) for lane in expected_lanes),
                *action.items(),
            ]
        ),
        user=user,
    )
    for lane in counted["lanes"]:
        for stage in lane["stages"]:
            expected = sum(
                kind == (lane["value"] or None) and t.stage_id == stage["id"]
                for t, kind in eligible
            )
            assert (stage["count"], stage["more"]) == (expected, False)
    params = {"stage_id": "open", "kind": "bug", "limit": 2, **action}
    first = await call("GET", "?" + urlencode(params), user=user)
    assert (first["group"], first["value"]) == ("kind", "bug")
    assert first["next_cursor"] is not None
    await call(
        "GET",
        "?" + urlencode({**params, "kind": "feature", "after": first["next_cursor"]}),
        user=user,
        status=400,
    )
    ids, page = [], first
    while True:
        ids.extend(row["id"] for row in page["data"])
        if page["next_cursor"] is None:
            break
        page = await call(
            "GET", "?" + urlencode({**params, "after": page["next_cursor"]}), user=user
        )
        assert (page["group"], page["value"]) == ("kind", "bug")
    expected = sorted(
        (t for t, kind in eligible if kind == "bug" and t.stage_id == "open"),
        key=lambda t: (t.created_at, t.id),
        reverse=True,
    )
    assert ids == [t.id for t in expected] and len(set(ids)) == len(ids)
    no_kind = await call("GET", "?" + urlencode({**params, "kind": "", "limit": 100}), user=user)
    assert (no_kind["group"], no_kind["value"]) == ("kind", "")
    assert {r["id"] for r in no_kind["data"]} == {
        t.id for t, kind in eligible if kind is None and t.stage_id == "open"
    }
    if scenario == "needs_input":
        # Asks addressed to Alice need input, but are not Bob's Needs you work.
        not_yours = await call("GET", "?stage_id=open&kind=bug&needs=you", user=user)
        assert not_yours["data"] == []
        not_your_counts = await call("GET", "/counts?group=kind&value=bug&needs=you", user=user)
        assert {
            stage["id"]: stage["count"] for stage in not_your_counts["lanes"][0]["stages"]
        } == {stage["id"]: 0 for stage in settings["stages"]["stages"]}
    if scenario == "legacy":
        # NULL is No kind until an ordinary edit refreshes the existing projection.
        assert next(r for r in no_kind["data"] if r["id"] == legacy.id)["labels"] == legacy.labels
        await call("PATCH", "/" + legacy.id, title="Touched legacy ticket")
        refreshed = await call("GET", "?stage_id=open&kind=", user=user)
        assert legacy.id not in {r["id"] for r in refreshed["data"]}
    if scenario == "reader":
        await call("PATCH", "/" + seeds[0][0].id, user=user, status=403, title="Forbidden")


@pytest.mark.parametrize("header", [ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER, None])
async def test_ticket_watch_gates(server: Any, db_uri: str, header: str | None) -> None:
    """Guards ticket watches against agent requests, a critical security grid."""
    client, _shares, app = await server("factory")
    project = await _project(client, db_uri, opted_in=False)
    runtime = app.state.factory
    runtime.settings.update(project, actor_user_id=ALICE, changes={"enabled": True})
    ticket = runtime.tickets.create_ticket(
        project,
        title="Watch",
        description="",
        stage_id="open",
        actor=ticket_store.EventActor(user_id=ALICE),
    )
    headers = {**AS_ALICE, **({header: "present"} if header else {})}

    def watched() -> bool:
        return any(
            key_project == project for _workspace, key_project in runtime._activity_by_project
        )

    allowed = header is None
    assert not watched()
    watch = {
        "type": "watch",
        "session_ids": [],
        "tickets": [{"project_id": project, "ticket_id": ticket.id}],
    }
    with recorded_statements(db_uri) as statements:
        if allowed:
            with TestClient(app).websocket_connect(
                "/v1/factory/updates", headers=headers
            ) as socket:
                socket.send_json(watch)
                socket.send_json({"type": "watch", "session_ids": []})
                snapshots, deadline = 0, time.monotonic() + 5
                while snapshots < 2:
                    snapshots += receive_json_before(socket, deadline)["type"] == "snapshot"
                assert watched()
        else:
            with pytest.raises(WebSocketDisconnect) as rejected:
                with TestClient(app).websocket_connect("/v1/factory/updates", headers=headers):
                    pytest.fail("Agent requests must be rejected before accepting the socket")
            assert rejected.value.code == 1008
        assert any("FROM project_tickets" in sql for sql in statements) is allowed
    assert not watched()
    # Old ticket watch fields must not disrupt ordinary session snapshots or read Factory data.
    with TestClient(app).websocket_connect("/v1/sessions/updates", headers=headers) as socket:
        with recorded_statements(db_uri) as statements:
            socket.send_json(watch)
            assert receive_json_before(socket, time.monotonic() + 5) == {
                "type": "snapshot",
                "items": [],
            }
            assert not watched()
        assert not any("FROM project_tickets" in sql for sql in statements)


async def test_cleanup_request_stops_at_its_batch_cap(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cleanup stops at its batch cap and reports more work for oversized ticket histories."""
    from omnigent.db.db_models import SqlProjectTicketEvent
    from omnigent.factory import ticket_routes

    # Isolate the batch cap from the independent deadline on slower databases.
    monkeypatch.setattr(ticket_routes, "DELETE_REQUEST_SECONDS", 3600.0)
    store = board.factory.tickets
    filed = await board.request("POST", title="Large history")
    count = ticket_store.DELETE_BATCH * ticket_routes.DELETE_BATCHES_PER_REQUEST
    with store._engine.begin() as connection:
        template = dict(
            connection.execute(
                sa.select(SqlProjectTicketEvent.__table__).where(
                    SqlProjectTicketEvent.ticket_id == filed["id"]
                )
            )
            .mappings()
            .one()
        )
        connection.execute(
            sa.insert(SqlProjectTicketEvent.__table__),
            [
                {**template, "id": uuid.uuid4().hex, "position": position}
                for position in range(1, count + 1)
            ],
        )
    progress = await board.request("POST", ":delete-all")
    assert progress == {"deleted": 0, "removed_rows": count, "remaining": 1}
    assert store.get_ticket(board.project, filed["id"]) is not None
    assert (await board.request("POST", ":delete-all"))["remaining"] == 0


@pytest.mark.parametrize(
    ("ask_reason", "archived", "expect_raised", "expect_respond"),
    [
        ("question", False, True, True),
        ("product-ok", False, False, False),
        ("question", True, True, False),
    ],
    ids=["question", "signoff", "archived_question"],
)
async def test_list_card_status_preserves_session_privacy(
    board: Any,
    db_uri: str,
    ask_reason: str,
    archived: bool,
    expect_raised: bool,
    expect_respond: bool,
) -> None:
    """Guards four-session truncation, independent access and Respond against the panel rules."""
    from omnigent.db.db_models import SqlConversation, SqlProjectTicketSession
    from omnigent.db.utils import get_or_create_engine, now_epoch
    from omnigent.factory.ticket_store import EventActor
    from omnigent.server.auth import SharingMode
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from tests.server.test_project_access_provider import _seed_session

    sessions = SqlAlchemyConversationStore(db_uri)
    now = now_epoch()
    ticket = await board.request("POST", title="Four agents on one ticket")
    linked = []
    for index, owner in enumerate((ALICE, ALICE, BOB, ALICE)):
        session_id = _seed_session(db_uri, owner)
        linked.append(session_id)
        sessions.set_conversation_project(session_id, board.project)
        sessions.set_runner_id(session_id, "roster-runner")
        sessions.set_session_live_status(session_id, "running")
        await board.request("PUT", f"/{ticket['id']}/sessions/{session_id}")
        with board.factory.tickets._engine.begin() as connection:
            connection.execute(
                sa.update(SqlProjectTicketSession)
                .where(
                    SqlProjectTicketSession.workspace_id == 0,
                    SqlProjectTicketSession.project_id == board.project,
                    SqlProjectTicketSession.ticket_id == ticket["id"],
                    SqlProjectTicketSession.session_id == session_id,
                )
                .values(created_at=now + index)
            )
    sessions.touch_runner_liveness(["roster-runner"], now)
    # A session the caller can read but that has no title, agent or role name isn't redacted.
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlConversation)
            .where(SqlConversation.workspace_id == 0, SqlConversation.id == linked[1])
            .values(title="", agent_id=None)
        )
    role = board.factory.identities.create_identity(
        board.project, actor_user_id=ALICE, name="Builder"
    )
    board.factory.identities.set_active_session(board.project, role.id, linked[3])
    # The role's earlier session keeps its label but no longer carries the role's name.
    for session_id in (linked[1], linked[3]):
        sessions.set_labels(session_id, {PROJECT_IDENTITY_LABEL_KEY: role.id})
    await board.request("PATCH", f"/{ticket['id']}", add_labels=[{"key": "needs-human"}])
    # Keep the existing routed ask's origin on the linked session.
    board.factory.tickets.append_event(
        board.project,
        ticket["id"],
        kind="ask",
        actor=EventActor(user_id=ALICE, session_id=linked[3]),
        payload={"reason": ask_reason, "responders": [ALICE], "question": "Please answer"},
    )
    if archived:
        sessions.update_conversation(linked[3], archived=True)
    board.app.state.factory_sharing_mode = lambda: SharingMode.OFF
    listed = (await board.request("GET"))["data"][0]["card_status"]
    assert listed["agents_total"] == 4 and listed["agents_total_capped"] is False
    agents = listed["agents"]
    assert [agent["session_id"] for agent in agents] == linked[:0:-1]
    assert [agent["state"] for agent in agents] == [
        "archived" if archived else "running",
        "unknown",
        "running",
    ]
    assert agents[0]["name"] == "Builder" and agents[0]["raised_ask"] is expect_raised
    assert agents[0]["identity_id"] == role.id and agents[0]["redacted"] is False
    assert agents[0]["can_respond"] is expect_respond and agents[0]["last_update"] is not None
    assert agents[1] == {
        "session_id": linked[2],
        "name": None,
        "identity_id": None,
        "redacted": True,
        "state": "unknown",
        "last_update": None,
        "raised_ask": False,
        "can_respond": False,
    }
    assert agents[2]["name"] is None and agents[2]["redacted"] is False
    assert agents[2]["identity_id"] is None and agents[2]["raised_ask"] is False
    # The card's tooltip reads every link's name later, under the same session access.
    named = (await board.request("GET", f"/{ticket['id']}/sessions?names=true"))["data"]
    assert {
        row["session_id"]: (row["name"], row["identity_id"], row["redacted"]) for row in named
    } == {
        linked[3]: ("Builder", role.id, False),
        linked[2]: (None, None, True),
        linked[1]: (None, None, False),
        linked[0]: ("test-agent", None, False),
    }
    plain = (await board.request("GET", f"/{ticket['id']}/sessions"))["data"]
    assert all("name" not in row for row in plain)
    assert agents[2]["can_respond"] is False
    await board.request("PATCH", f"/{ticket['id']}", remove_labels=["needs-human"])
    answered = (await board.request("GET"))["data"][0]["card_status"]["agents"]
    assert not any(agent["raised_ask"] or agent["can_respond"] for agent in answered)

    if ask_reason == "question" and not archived:
        for count in (500, 501):
            with board.factory.tickets._engine.begin() as connection:
                connection.execute(
                    sa.insert(SqlProjectTicketSession),
                    [
                        {
                            "workspace_id": 0,
                            "project_id": board.project,
                            "ticket_id": ticket["id"],
                            "session_id": uuid.uuid4().hex,
                            "created_at": 0,
                        }
                        for _ in range(count - (4 if count == 500 else 500))
                    ],
                )
            capped = (await board.request("GET"))["data"][0]["card_status"]
            assert capped["agents_total"] == 500
            assert capped["agents_total_capped"] is (count > 500)
            assert capped["agents"] == answered


@pytest.mark.parametrize(
    ("reason", "waiting", "kind"),
    [
        (None, None, None),
        ("question", "2030-01-01T10:00Z Later", "person"),
        ("product-ok", None, "sign_off"),
        (None, "2030-01-01T10:00Z Later", "until"),
    ],
)
async def test_list_card_wait_contract(board: Any, reason: Any, waiting: Any, kind: Any) -> None:
    """Guards persisted ask routing and precedence across the public list/detail boundary."""
    from omnigent.factory.ticket_store import EventActor

    labels = [{"key": "needs-human"}] if reason else []
    if waiting is not None:
        labels.append({"key": "waiting", "value": waiting})
    events = [("ask", {"reason": reason, "responders": [BOB], "question": "Please answer"})]
    ticket = board.factory.tickets.create_ticket(
        board.project,
        title="Waiting work",
        description="",
        stage_id="in_progress",
        actor=EventActor(user_id=ALICE),
        labels=labels,
        events=events if reason else (),
    )
    listed = (await board.request("GET"))["data"][0]
    detail = await board.request("GET", f"/{ticket.id}")
    assert listed["ask"] == detail["ask"]
    status = listed["card_status"]
    assert status["agents"] == [] and status["agents_total"] == 0
    assert status["agents_total_capped"] is False
    until = {
        "2030-01-01T10:00Z Later": 1893492000,
    }.get(waiting)
    if kind == "until":
        assert status["wait"]["until"] == until
    if kind is None:
        assert status["wait"] is None
    else:
        assert status["wait"]["kind"] == kind
        assert status["wait"]["raised_at"] == (listed["ask"]["raised_at"] if reason else None)
        assert status["wait"]["responders"] == ([BOB] if reason else [])
    if reason:
        await board.request("PATCH", f"/{ticket.id}", remove_labels=["needs-human"])
        answered = (await board.request("GET"))["data"][0]
        assert answered["ask"] is None
        if waiting is None:
            assert answered["card_status"]["wait"] is None
        else:
            assert answered["card_status"]["wait"] == {
                "kind": "until",
                "reason": None,
                "responders": [],
                "raised_at": None,
                "until": until,
            }


@pytest.mark.parametrize(
    "scenario",
    [
        "quiet",
        "moving",
        "reminded",
        "waiting",
        "untimed-wait",
        "subagents",
        "failed-background",
        "overflow",
    ],
)
async def test_list_card_stall_clock_follows_the_scanner(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    """Guards the card's stall clock: the scanner's activity signal, skipping its own reminders."""
    from omnigent.factory.assignees import identity_assignee
    from omnigent.factory.board_scan import SYSTEM_ACTOR, SYSTEM_MESSAGE_PREFIX
    from omnigent.factory.ticket_store import EventActor

    real_now = ticket_store.now_epoch
    long_ago = real_now() - 3 * 3600
    monkeypatch.setattr(ticket_store, "now_epoch", lambda: long_ago)
    role = board.factory.identities.create_identity(
        board.project, actor_user_id=ALICE, name="Builder"
    )
    labels = [{"key": "assignee", "value": identity_assignee(role.id)}]
    if scenario == "waiting":
        labels.append({"key": "waiting", "value": "2030-01-01T10:00Z Later"})
    if scenario == "untimed-wait":
        labels.append({"key": "waiting", "value": "tomorrow Check the schema"})
    ticket = board.factory.tickets.create_ticket(
        board.project,
        title="Stuck work",
        description="",
        stage_id="in_progress",
        actor=EventActor(user_id=ALICE),
        labels=labels,
    )
    monkeypatch.setattr(ticket_store, "now_epoch", real_now)
    if scenario == "moving":
        await board.request("POST", f"/{ticket.id}/comments", text="Still on it")
    if scenario in ("subagents", "failed-background", "overflow"):
        from omnigent.db.utils import now_epoch
        from omnigent.stores.conversation_store.sqlalchemy_store import (
            SqlAlchemyConversationStore,
        )
        from tests.server.test_project_access_provider import _seed_session

        # The one linked session is waiting on its sub-agents, or its turn failed while its
        # background work still runs: either way, work is still going on.
        # For overflow, three readable idle sessions fill the card's sample while the oldest
        # link, outside it, still runs.
        sessions = SqlAlchemyConversationStore(db_uri)
        states = {
            "subagents": ["waiting"],
            "failed-background": ["failed"],
            "overflow": ["running", "idle", "idle", "idle"],
        }[scenario]
        linked = []
        for state in states:
            session_id = _seed_session(db_uri, ALICE)
            linked.append(session_id)
            sessions.set_conversation_project(session_id, board.project)
            sessions.set_runner_id(session_id, "busy-runner")
            sessions.set_session_live_status(session_id, state)
            if scenario == "failed-background":
                sessions.set_background_work_running(session_id, True, runner_id="busy-runner")
            await board.request("PUT", f"/{ticket.id}/sessions/{session_id}")
            # Links are sampled newest first, so each one is made a second after the last.
            with board.factory.tickets._engine.begin() as connection:
                connection.execute(
                    sa.update(SqlProjectTicketSession)
                    .where(SqlProjectTicketSession.session_id == session_id)
                    .values(created_at=now_epoch() + len(linked))
                )
        sessions.touch_runner_liveness(["busy-runner"], now_epoch())
    if scenario == "reminded":
        board.factory.tickets.append_scan_reminder(
            ticket,
            event_id=uuid.uuid4().hex,
            actor=EventActor(user_id=ALICE, agent_id=SYSTEM_ACTOR),
            text=SYSTEM_MESSAGE_PREFIX + "The ticket has stalled.",
        )
    listed = (await board.request("GET"))["data"][0]
    stall = listed["card_status"]["stall"]
    stalled = (await board.request("GET", "/stalled"))["data"]
    assert [row["id"] for row in stalled] == (
        [ticket.id] if scenario in ("quiet", "reminded") else []
    )
    if scenario == "overflow":
        assert listed["card_status"]["agents_total"] == 4 and stall is None
        # With the running session unlinked, every link is in view and idle.
        await board.request("DELETE", f"/{ticket.id}/sessions/{linked[0]}")
        assert (await board.request("GET"))["data"][0]["card_status"]["stall"] is not None
    elif scenario in ("waiting", "subagents", "failed-background"):
        assert stall is None
    elif scenario == "untimed-wait":
        # An untimed wait's clock runs from the last activity, and shows the day it waits.
        assert stall == {"idle_since": long_ago, "after_s": 24 * 3600}
    elif scenario == "quiet" or scenario == "reminded":
        assert stall == {"idle_since": long_ago, "after_s": 1800}
    else:
        assert stall["after_s"] == 1800 and stall["idle_since"] > long_ago


async def test_stalled_tickets_continue_after_empty_pages(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new or held ticket must not hide older stalled work on a later page."""
    import httpx
    from omnigent_client import OmnigentClient

    from omnigent.factory import ticket_card_status
    from omnigent.factory.assignees import identity_assignee
    from omnigent.factory.ticket_store import EventActor

    role = board.factory.identities.create_identity(
        board.project, actor_user_id=ALICE, name="Builder"
    )
    now = ticket_store.now_epoch()
    monkeypatch.setattr(ticket_card_status, "now_epoch", lambda: now)

    def file(age: int, *, waiting: bool = False) -> str:
        labels = [{"key": "assignee", "value": identity_assignee(role.id)}]
        if waiting:
            labels.append({"key": "waiting", "value": "Upstream release"})
        with monkeypatch.context() as clock:
            clock.setattr(ticket_store, "now_epoch", lambda: now - age)
            return board.factory.tickets.create_ticket(
                board.project,
                title="Check build",
                description="",
                stage_id="in_progress",
                actor=EventActor(user_id=ALICE),
                labels=labels,
            ).id

    file(2 * 86400, waiting=True)
    due = file(1800)
    file(1799)
    first = await board.request("GET", "/stalled?limit=1")
    assert first["data"] == [] and first["next_cursor"]
    await board.request("GET", "/stalled", user=AS_BOB, status=404)
    async with OmnigentClient(
        "http://test", headers=AS_ALICE, transport=httpx.ASGITransport(app=board.app)
    ) as client:
        roles = [r async for r in client.factory.iter_roles(board.project, page_size=1)]
        assert any(r["id"] == role.id and "active_session" in r for r in roles)
        tickets = [
            row
            async for row in client.factory.iter_stalled_tickets(
                board.project, stage_id="in_progress", page_size=1
            )
        ]
        assert [row["id"] for row in tickets] == [due]
        assert tickets[0]["last_position"] == 0
        assert tickets[0]["card_status"]["stall"] == {"idle_since": now - 1800, "after_s": 1800}
        other_stage = client.factory.iter_stalled_tickets(board.project, stage_id="open")
        assert not [row async for row in other_stage]


@pytest.mark.parametrize(
    ("text", "kind", "expected"),
    [
        ("/side explain this", "side", "explain this"),
        ("!pwd", "shell", "pwd"),
        ("/goal finish the task", "goal", "finish the task"),
    ],
    ids=["side", "shell", "goal"],
)
async def test_role_backlog_preserves_codex_control_commands(
    text: str, kind: str, expected: str
) -> None:
    """Guard command classification and cooldown when an assigned role is stalled."""
    from omnigent.entities import Conversation
    from omnigent.factory.backlog import RoleBacklog
    from omnigent.harnesses.codex_native.shell_input import (
        shell_command_from_content,
    )
    from omnigent.harnesses.codex_native.side_chat import side_chat_question_from_content
    from omnigent.inner.codex_goal_command import goal_objective_from_content
    from omnigent.inner.native_attachments import framework_notices
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    now = int(time.time())
    conversation = Conversation(
        id="session_example",
        root_conversation_id="session_example",
        created_at=now,
        updated_at=now,
        project_id="project_example",
        harness_override="codex-native",
        labels={PROJECT_IDENTITY_LABEL_KEY: "role_example"},
    )
    backlog = RoleBacklog()
    backlog.enabled = lambda: True
    backlog.observe(
        conversation.project_id, "stalled_work", conversation.id, "generation", True, now
    )
    original = [{"type": "input_text", "text": text}]
    forwarded = await backlog.content(conversation, original, (), "codex-native")
    parsers = {
        "side": side_chat_question_from_content,
        "shell": shell_command_from_content,
        "goal": goal_objective_from_content,
    }
    assert not framework_notices(forwarded)
    assert forwarded == original
    parsed = parsers[kind](forwarded)
    assert parsed == expected
    backlog.delivered(conversation, forwarded, context_injected=False)
    assert not backlog.notes
    assert not backlog.attempts
    plain = [{"type": "input_text", "text": "Read the waiting messages"}]
    assert framework_notices(await backlog.content(conversation, plain, (), "codex-native"))


@pytest.mark.parametrize(
    "scenario",
    [
        "behind-session",
        "delayed-receipt",
        "sdk-blocked",
        "native-turn-failed",
        "healthy-session",
        "completed-before-forward",
        "factory-off",
        "native-injected",
        "native-dropped",
        "native-unsupported",
        "native-unconfirmed",
        "native-buffered",
        "native-no-receipt",
        "native-live",
    ],
)
async def test_role_backlog_note_and_router_grace(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    """Guard delivery-only notes, cooldown and scanner grace across the real event route."""
    import asyncio

    import httpx
    from fastapi import HTTPException
    from starlette.datastructures import Headers

    from omnigent.db.db_models import current_workspace_id
    from omnigent.factory.assignees import identity_assignee
    from omnigent.factory.board_scan import BoardScan, reminder_id
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.inner.native_attachments import framework_context_ids, framework_notices
    from omnigent.runner.transports.ws_tunnel.frames import CAP_NATIVE_STREAM_RECOVERY
    from omnigent.server.routes._sessions.common import _runner_relay_tasks
    from omnigent.server.routes._sessions.orchestration import _forward_native_terminal_message
    from omnigent.server.schemas import SessionEventInput
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from tests._helpers.polling import poll_until_async
    from tests.server.helpers import (
        create_test_agent,
        register_test_runner,
    )

    clock = [int(time.time())]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    factory, app = board.factory, board.app
    role = factory.identities.create_identity(board.project, actor_user_id=ALICE, name="Builder")
    agent = await create_test_agent(board.client, user=ALICE)
    store, inputs = factory.conversation_store, app.state.session_inputs
    for identity in (LEAD_IDENTITY_UUID, role.id):
        created = await board.client.post(
            "/v1/sessions",
            headers=AS_ALICE,
            json={"agent_id": agent["id"], "project_id": board.project},
        )
        assert created.status_code == 201, created.text
        session = created.json()["id"]
        store.update_conversation(
            session,
            harness_override="claude-sdk"
            if scenario in ("behind-session", "sdk-blocked")
            else "openai-agents",
        )
        store.set_conversation_project(session, board.project)
        store.set_labels(session, {PROJECT_IDENTITY_LABEL_KEY: identity})
        factory.identities.set_active_session(board.project, identity, session)
    clock[0] -= 3600 if scenario != "healthy-session" else 0
    ticket = await board.request(
        "POST",
        title="Stuck work",
        stage_id="in_progress",
        labels=[{"key": "assignee", "value": identity_assignee(role.id)}],
    )
    deleted_ticket = None
    if scenario == "completed-before-forward":
        deleted_ticket = await board.request(
            "POST",
            title="Removed work",
            stage_id="in_progress",
            labels=[{"key": "assignee", "value": identity_assignee(role.id)}],
        )
    for index in range(
        0 if scenario == "completed-before-forward" else 5 if scenario != "healthy-session" else 1
    ):
        await inputs.enqueue(
            session,
            SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"Waiting message {index}"}],
                },
            ),
            user_id=ALICE,
            headers=Headers(),
            first=False,
        )
    clock[0] += 3600 if scenario != "healthy-session" else 0
    existing = app.state.factory_push._board_scan
    scanner = BoardScan(
        factory,
        existing._owner_scope,
        existing._digest_writes,
        existing._router,
        clock=lambda: clock[0],
        monotonic=lambda: clock[0],
    )
    if scenario == "factory-off":
        await scanner.maybe_scan(leased=False)
        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "-factory"})
    with recorded_statements(db_uri) as scan_sql:
        await scanner.maybe_scan(leased=False)
    if scenario == "factory-off":
        assert scan_sql == []
    clock[0] += 1200  # The note lands well after the scanner's first role reminder.
    if scenario == "completed-before-forward":
        assert deleted_ticket is not None
        assert (current_workspace_id(), board.project, ticket["id"]) in factory.backlog.stalls
        assert (
            current_workspace_id(),
            board.project,
            deleted_ticket["id"],
        ) in factory.backlog.stalls
        await board.request(
            "PATCH", f"/{ticket['id']}", stage_id="done", comment=FINAL, final=True
        )
        assert await asyncio.to_thread(factory.delete_ticket, board.project, deleted_ticket["id"])
        clock[0] += 61
        await scanner.maybe_scan(leased=False)
        await inputs.enqueue(
            session,
            SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Fresh message"}],
                },
            ),
            user_id=ALICE,
            headers=Headers(),
            first=False,
        )
    store.set_runner_id(session, "backlog-runner")
    # The delayed receipt row drives acceptance explicitly, with no live runner.
    if scenario != "delayed-receipt":
        register_test_runner(
            app,
            "backlog-runner",
            owner=ALICE,
            harnesses=["openai-agents", "claude-sdk"],
            capabilities=[CAP_NATIVE_STREAM_RECOVERY],
        )
    received = []
    conversation = store.get_conversation(session)
    waiting = store.list_pending_inputs(session)
    original = [{"type": "input_text", "text": "Read the waiting ticket"}]
    if scenario not in ("healthy-session", "factory-off", "completed-before-forward"):
        preview = await factory.backlog.content(conversation, original, waiting, "openai-agents")
        assert framework_notices(preview)
        clock[0] += 60
        assert not framework_notices(
            await factory.backlog.content(conversation, original, waiting, "openai-agents")
        )
        assert all(not stall.noted_at for stall in factory.backlog.stalls.values())
        if scenario != "delayed-receipt":
            factory.backlog.release(conversation, preview)
    collision = ticket["id"][:-1]

    release, report_turn, turn_reported = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class RunnerStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type": "session.heartbeat"}\n\n'
            await report_turn.wait()
            blocked = scenario == "sdk-blocked"
            event = {
                "type": "response.failed" if blocked else "response.completed",
                "response": {"id": "resp_backlog", "status": "failed" if blocked else "completed"},
            }
            if blocked:
                event["error"] = {
                    "code": "setup_failed",
                    "message": "Turn blocked before model delivery",
                }
            else:
                event.update(
                    framework_context_injected=True,
                    framework_context_ids=list(framework_context_ids(received[0]["content"])),
                )
            yield ("data: " + json.dumps(event) + "\n\n").encode()
            turn_reported.set()
            await release.wait()
            yield b"data: [DONE]\n\n"

    async def answer(request: Any) -> Any:
        if request.url.path.endswith("/stream"):
            return httpx.Response(200, stream=RunnerStream())

        if request.url.path.endswith("/events"):
            event = json.loads(request.content)
            received.append(event)
            if len(received) == 1 and framework_notices(event.get("content")):
                factory.backlog.observe(
                    board.project, collision, session, "generation", True, clock[0]
                )
            if scenario in ("native-injected", "native-dropped", "native-unsupported"):
                if len(received) == 1:
                    assert request.url.params.get("stream") == "true"
                return httpx.Response(
                    200,
                    text="data: "
                    + json.dumps(
                        {
                            "type": "response.completed",
                            "framework_context_injected": None
                            if scenario == "native-unsupported"
                            else scenario == "native-injected",
                        }
                    )
                    + "\n\n",
                    headers={"content-type": "text/event-stream"},
                )
            if scenario == "native-turn-failed" and len(received) == 1:
                return httpx.Response(
                    200,
                    text=(
                        'data: {"type":"response.failed",'
                        '"error":{"message":"Context insert unacknowledged",'
                        '"undelivered":true}}\n\n'
                    ),
                    headers={"content-type": "text/event-stream"},
                )
            if scenario in ("native-unconfirmed", "native-buffered"):
                if len(received) == 1:
                    assert request.url.params.get("stream") == "true"
                if scenario == "native-buffered":
                    return httpx.Response(
                        202,
                        json={
                            "status": "buffered",
                            "detail": "Message buffered; active turn will process it.",
                        },
                    )
                return httpx.Response(204)
            if scenario == "native-no-receipt":
                return httpx.Response(202, json={"status": "accepted"})
            if scenario == "native-live":
                assert not request.url.params

        return httpx.Response(202, json={"queued": True})

    transport = httpx.MockTransport(answer)
    original_send = httpx.AsyncClient.send

    async def send(client, request, **kwargs):
        if request.url.host != "runner":
            return await original_send(client, request, **kwargs)
        response = await transport.handle_async_request(request)
        response.request = request
        if not kwargs.get("stream"):
            await response.aread()
        return response

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    async with httpx.AsyncClient(base_url="http://runner") as runner_client:
        try:
            if scenario == "delayed-receipt":
                backlog = factory.backlog
                stall_key = (current_workspace_id(), board.project, ticket["id"])
                generation_a = backlog.stalls[stall_key].generation
                attempt_a = framework_context_ids(preview)[0]
                backlog.delivered(conversation, preview, context_injected=False)
                clock[0] += 60
                await board.request("POST", f"/{ticket['id']}/comments", text="Work resumed")
                clock[0] += 1801
                await scanner.maybe_scan(leased=False)
                generation_b = backlog.stalls[stall_key].generation
                assert generation_b != generation_a
                content_b = await backlog.content(conversation, original, waiting, "openai-agents")
                assert framework_context_ids(content_b)
                attempt_b = framework_context_ids(content_b)[0]
                clock[0] += 28 * 60
                backlog.confirmed(session, attempt_a)
                assert backlog.stalls[stall_key].noted_at == 0
                clock[0] += 121
                await scanner.maybe_scan(leased=False)
                follow_up = reminder_id(
                    current_workspace_id(),
                    board.project,
                    ticket["id"],
                    generation_b,
                    kind="stall-follow-up",
                )
                assert any(
                    event.id == follow_up
                    for event in factory.tickets.list_events(board.project, ticket["id"]).items
                )
                backlog.confirmed(session, attempt_b)
                assert backlog.stalls[stall_key].noted_at == clock[0]
                return
            if scenario.startswith("native-"):
                conversation.harness_override = (
                    "claude-native" if scenario == "native-live" else "codex-native"
                )
                conversation.live_status = "running" if scenario == "native-live" else "idle"
                if scenario == "native-turn-failed":
                    with pytest.raises(HTTPException, match="Context insert unacknowledged"):
                        await _forward_native_terminal_message(
                            runner_client,
                            session,
                            conversation,
                            SessionEventInput(
                                type="message", data={"role": "user", "content": original}
                            ),
                            factory=factory,
                            waiting_inputs=waiting,
                            native_stream_recovery_supported=True,
                        )
                    assert not factory.backlog.notes[(current_workspace_id(), session)].accepted_at
                else:
                    await _forward_native_terminal_message(
                        runner_client,
                        session,
                        conversation,
                        SessionEventInput(
                            type="message", data={"role": "user", "content": original}
                        ),
                        factory=factory,
                        waiting_inputs=waiting,
                        native_stream_recovery_supported=True,
                    )
                assert bool(framework_notices(received[0]["content"])) is (
                    scenario != "native-live"
                )
                if scenario != "native-live":
                    clock[0] += 60
                    await _forward_native_terminal_message(
                        runner_client,
                        session,
                        conversation,
                        SessionEventInput(
                            type="message",
                            data={
                                "role": "user",
                                "content": [
                                    {"type": "input_text", "text": "Read the next waiting ticket"}
                                ],
                            },
                        ),
                        factory=factory,
                        waiting_inputs=waiting,
                        native_stream_recovery_supported=True,
                    )
                    assert bool(framework_notices(received[1]["content"])) is (
                        scenario in ("native-turn-failed", "native-unconfirmed")
                    )
                note = factory.backlog.notes[(current_workspace_id(), session)]
                assert bool(note.accepted_at) is (
                    scenario not in ("native-live", "native-unconfirmed")
                )
                assert bool(
                    factory.backlog.stalls[
                        (current_workspace_id(), board.project, ticket["id"])
                    ].noted_at
                ) is (scenario == "native-injected")
                assert all(
                    "Factory catch-up:" not in str(item.data)
                    for item in store.list_items(session).data
                )
                return
            assert await inputs.deliver_pending(app, session)
            await poll_until_async(
                lambda: (
                    len(received)
                    == (1 if scenario in ("healthy-session", "completed-before-forward") else 5)
                ),
                timeout_s=15,
            )
            if scenario in ("behind-session", "sdk-blocked"):
                report_turn.set()
                await asyncio.wait_for(turn_reported.wait(), timeout=15)
                note = factory.backlog.notes[(current_workspace_id(), session)]
                assert note.accepted_at > 0
                if scenario == "sdk-blocked":
                    assert not factory.backlog.stalls[
                        (current_workspace_id(), board.project, ticket["id"])
                    ].noted_at
            notes = [
                note
                for event in received
                for note in framework_notices(event.get("content"))
                if note.startswith("Factory catch-up:")
            ]
            assert len(notes) == (1 if scenario in ("behind-session", "sdk-blocked") else 0)
            if scenario == "completed-before-forward":
                assert not factory.backlog.notes
                assert not factory.backlog.reservations
            if notes:
                assert "5 waiting messages" in notes[0] and ticket["id"] in notes[0]
                assert all(
                    "Factory catch-up:" not in str(item.data)
                    for item in store.list_items(session).data
                )
                assert not factory.backlog.stalls[
                    (current_workspace_id(), board.project, collision)
                ].noted_at
                for elapsed, expected in ((601, 2 if scenario == "sdk-blocked" else 1), (1200, 2)):
                    clock[0] += elapsed
                    await scanner.maybe_scan(leased=False)
                    events = factory.tickets.list_events(board.project, ticket["id"]).items
                    reminders = [
                        event
                        for event in events
                        if event.payload.get("system_actor") == "board-stall-scanner"
                    ]
                    assert len(reminders) == expected
        finally:
            await inputs.shutdown()
            release.set()
            if handle := _runner_relay_tasks.pop(session, None):
                handle.task.cancel()
                await asyncio.gather(handle.task, return_exceptions=True)


async def test_list_card_stall_reads_stay_flat_as_the_page_grows(board: Any, db_uri: str) -> None:
    """Guards the stall clock's read budget: a page costs the same reads at one card or many."""
    from omnigent.factory.assignees import identity_assignee
    from omnigent.factory.ticket_store import EventActor

    role = board.factory.identities.create_identity(
        board.project, actor_user_id=ALICE, name="Builder"
    )

    def file_stalled_cards(count: int) -> None:
        for _ in range(count):
            board.factory.tickets.create_ticket(
                board.project,
                title="Stalled card",
                description="",
                stage_id="in_progress",
                actor=EventActor(user_id=ALICE),
                labels=[{"key": "assignee", "value": identity_assignee(role.id)}],
            )

    async def selects(stalled: bool = True) -> list[str]:
        with recorded_statements(db_uri) as observed:
            listed = await board.request("GET", "?limit=100")
        assert all(bool(row["card_status"]["stall"]) is stalled for row in listed["data"])
        return [sql for sql in observed if sql.lstrip().upper().startswith("SELECT")]

    file_stalled_cards(1)
    await selects()
    one_card = await selects()
    file_stalled_cards(99)
    hundred_cards = await selects()
    assert len(hundred_cards) == len(one_card), hundred_cards
    with recorded_statements(db_uri) as filtered:
        await board.request("GET", "/stalled?limit=100")
    assert len([sql for sql in filtered if sql.lstrip().upper().startswith("SELECT")]) == len(
        hundred_cards
    )
    # One Lead check and one role lookup. The stall check reuses the roles.
    assert sum("project_identities" in sql for sql in one_card) == 2, one_card
    # The stall clock's whole cost is its one batched activity read, as the PR promises.
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    SqlAlchemyProjectStore(db_uri).update(
        board.project, user_id=ALICE, config={"reliability": {"enabled": False}}
    )
    without_stalls = await selects(stalled=False)
    assert len(hundred_cards) - len(without_stalls) == 1, without_stalls


@pytest.mark.parametrize("count", [1, 100])
@pytest.mark.parametrize("access_mode", ["direct", "project", "restricted"])
async def test_list_card_query_budget_is_constant(
    board: Any, db_uri: str, count: int, access_mode: str
) -> None:
    """Guards cold permission and page-size budgets after one-time schema discovery."""
    from omnigent.db.utils import now_epoch
    from omnigent.factory.ticket_store import EventActor
    from omnigent.server.auth import LEVEL_OWNER, SharingMode
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from tests._helpers.statements import recorded_statements
    from tests.server.test_project_access_provider import AGENT_ID, _seed_session

    _seed_session(db_uri, ALICE)
    _share(db_uri, board.project, LEVEL_READ)
    user = AS_ALICE if access_mode == "direct" else AS_BOB
    if access_mode == "restricted":
        board.app.state.factory_sharing_mode = lambda: SharingMode.RESTRICTED_READ_ONLY
    await board.request("GET", "?limit=100", user=user)
    with recorded_statements(db_uri) as baseline:
        await board.request("GET", "?limit=100", user=user)
    sessions = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    for _ in range(count):
        ticket = board.factory.tickets.create_ticket(
            board.project,
            title="Budgeted card",
            description="",
            stage_id="in_progress",
            actor=EventActor(user_id=ALICE),
            labels=[{"key": "needs-human"}],
            events=[("ask", {"reason": "question", "responders": [BOB]})],
        )
        for _ in range(4):
            session = sessions.create_conversation(
                agent_id=AGENT_ID,
                project_id=board.project,
                runner_id="budget-runner",
                workspace="/workspace/project",
            )
            permissions.grant(ALICE, session.id, LEVEL_OWNER)
            sessions.set_session_live_status(session.id, "idle")
            board.factory.tickets.link_session(board.project, ticket.id, session.id)
    sessions.touch_runner_liveness(["budget-runner"], now_epoch())
    candidate_reads = []

    def record_candidates(_conn: Any, _cursor: Any, sql: str, params: Any, *_args: Any) -> None:
        if "FROM conversations" in sql and " IN (" in sql:
            # One additional binding scopes the batch to its workspace.
            candidate_reads.append(len(params) - 1)

    engine = board.factory.tickets._engine
    sa.event.listen(engine, "before_cursor_execute", record_candidates)
    try:
        with recorded_statements(db_uri) as observed:
            listed = await board.request("GET", "?limit=100", user=user)
    finally:
        sa.event.remove(engine, "before_cursor_execute", record_candidates)
    assert candidate_reads and max(candidate_reads) == min(3 * count, 200)

    def selects(statements: list[str]) -> list[str]:
        return [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]

    extra = len(selects(observed)) - len(selects(baseline))
    # The restricted directory check reuses loaded session rows, so it costs no extra reads.
    assert extra == {"direct": 11, "project": 15, "restricted": 15}[access_mode], selects(observed)
    assert len(selects(observed)) == {"direct": 14, "project": 19, "restricted": 19}[access_mode]
    assert len(listed["data"]) == count
    assert all(row["card_status"]["agents_total"] == 4 for row in listed["data"])
    assert all(len(row["card_status"]["agents"]) == 3 for row in listed["data"])
    known = [
        agent
        for row in listed["data"]
        for agent in row["card_status"]["agents"]
        if agent["state"] != "unknown"
    ]
    assert len(known) == min(3 * count, 200)
    assert all(agent["state"] == "idle" for agent in known)
    if count == 100:
        assert all(
            [agent["state"] for agent in row["card_status"]["agents"]]
            == ["idle", "idle", "unknown"]
            for row in listed["data"]
        )
    assert all(row["ask"]["responders"] == [BOB] for row in listed["data"])


async def test_list_card_session_facts_follow_live_read_access(
    board: Any, db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Guards activity disclosure as grants, sharing restrictions and session scope change."""
    from omnigent.db.db_models import SqlConversation
    from omnigent.db.utils import get_or_create_engine, now_epoch
    from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_PUBLIC, SharingMode
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from tests.server.test_project_access_provider import AGENT_ID, _seed_session

    _seed_session(db_uri, ALICE)
    _share(db_uri, board.project, LEVEL_READ)
    sessions = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    ticket = await board.request("POST", title="Recorded session activity")
    session = sessions.create_conversation(
        agent_id=AGENT_ID,
        project_id=board.project,
        runner_id="facts-runner",
        workspace="/",
    )
    permissions.grant(ALICE, session.id, LEVEL_OWNER)
    await board.request("PUT", f"/{ticket['id']}/sessions/{session.id}")
    now = now_epoch()
    # Old updates can coexist with running; heartbeat and turn status are separate facts.
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlConversation)
            .where(SqlConversation.workspace_id == 0, SqlConversation.id == session.id)
            .values(updated_at=now - 3600)
        )
    # Keep hydration checks here; pure state rows cannot catch an omitted label projection.
    for pending, error, expected in ((0, "error", "error"), (1, "", "waiting for approval")):
        sessions.set_pending_elicitation_count(session.id, pending)
        sessions.set_labels(
            session.id, {"omnigent.latest_activity_error": error}, updated_at=now - 3600
        )
        sessions.set_session_live_status(session.id, "idle")
        sessions.touch_runner_liveness(["facts-runner"], now)
        listed = (await board.request("GET", user=AS_BOB))["data"][0]
        # Browser freshness calculations need the server's observation time, not the session's age.
        assert listed["card_status"]["observed_at"] >= now
        assert listed["card_status"]["agents"][0]["state"] == expected
    sessions.set_pending_elicitation_count(session.id, 0)
    sessions.set_session_live_status(session.id, "running")
    sessions.set_labels(session.id, {"omnigent.latest_activity_error": ""}, updated_at=now - 3600)
    sessions.touch_runner_liveness(["facts-runner"], now_epoch())
    unknown = {
        "session_id": session.id,
        "name": None,
        "identity_id": None,
        "redacted": True,
        "state": "unknown",
        "last_update": None,
        "raised_ask": False,
        "can_respond": False,
    }

    # A shared board can remain readable while restricted project sharing hides a session.
    board.app.state.factory_sharing_mode = lambda: SharingMode.RESTRICTED_READ_ONLY
    assert (await board.request("GET", user=AS_BOB))["data"][0]["card_status"]["agents"][
        0
    ] == unknown
    cannot_open = await board.client.get(f"/v1/sessions/{session.id}", headers=AS_BOB)
    assert cannot_open.status_code in (403, 404)
    permissions.grant(BOB, session.id, LEVEL_READ)
    assert (await board.request("GET", user=AS_BOB))["data"][0]["card_status"]["agents"][0][
        "state"
    ] == "running"
    permissions.revoke(BOB, session.id)
    assert (await board.request("GET", user=AS_BOB))["data"][0]["card_status"]["agents"][
        0
    ] == unknown
    permissions.grant(RESERVED_USER_PUBLIC, session.id, LEVEL_READ)
    assert (await board.request("GET", user=AS_BOB))["data"][0]["card_status"]["agents"][0][
        "state"
    ] == "running"
    permissions.revoke(RESERVED_USER_PUBLIC, session.id)
    board.app.state.factory_sharing_mode = lambda: SharingMode.ON

    sessions.update_conversation(session.id, archived=True)
    archived = (await board.request("GET"))["data"][0]["card_status"]["agents"][0]
    assert archived["state"] == "archived" and archived["can_respond"] is False
    sessions.update_conversation(session.id, archived=False)

    # A failed hydration must neither drop the list nor log private cipher diagnostics.
    from omnigent.db.envelope import EnvelopeCipherUnavailableError, EnvelopeDecodeError

    diagnostic = "private-cipher-diagnostic-example"
    for failure, expected_class in (
        ("statement", "StatementError"),
        ("decode", "EnvelopeDecodeError"),
        ("cipher", "EnvelopeCipherUnavailableError"),
        ("chain", "RuntimeError"),
        ("driver", "OperationalError"),
        ("total", "RuntimeError"),
    ):

        def fail_session_read(
            _conn: Any, _cursor: Any, sql: str, params: Any, *_args: Any, failure: str = failure
        ) -> None:
            target = "project_ticket_sessions" if failure == "total" else "FROM conversations"
            if target not in sql:
                return
            try:
                raise RuntimeError(diagnostic)
            except RuntimeError as cause:
                if failure == "driver":
                    raise sa.exc.OperationalError(sql, params, cause) from cause
                if failure == "decode":
                    raise EnvelopeDecodeError("Unreadable stored content") from cause
                try:
                    raise EnvelopeCipherUnavailableError("Storage unavailable") from cause
                except EnvelopeCipherUnavailableError as unavailable:
                    if failure == "cipher":
                        raise
                    if failure == "statement":
                        raise sa.exc.StatementError(
                            "Storage unavailable", sql, params, unavailable
                        ) from unavailable
                    raise RuntimeError("Hydration failed") from unavailable

        engine = board.factory.tickets._engine
        caplog.clear()
        sa.event.listen(engine, "before_cursor_execute", fail_session_read)
        try:
            failed_read = (await board.request("GET"))["data"][0]
            error = await board.request("GET", "/stalled", status=503)
            assert diagnostic not in str(error)
        finally:
            sa.event.remove(engine, "before_cursor_execute", fail_session_read)
        status = failed_read["card_status"]
        if failure == "total":
            assert status["agents"] is None
            assert status["agents_total"] is None and status["agents_total_capped"] is None
        else:
            assert status["agents"][0] == unknown
            assert status["agents_total"] == 1 and status["agents_total_capped"] is False
        assert diagnostic not in str(failed_read) and diagnostic not in caplog.text
        records = [
            record
            for record in caplog.records
            if record.name == "omnigent.factory.ticket_card_status"
        ]
        assert records and all(record.exc_info is None for record in records)
        # Keep the safe diagnostic useful without exposing the nested exception or its message.
        assert all(f"({expected_class})" in record.getMessage() for record in records)

    # Ask decryption remains a route error, distinct from best-effort agent hydration.
    from omnigent.factory.ticket_store import EventActor

    asked = board.factory.tickets.create_ticket(
        board.project,
        title="Ask boundary",
        description="",
        stage_id="open",
        actor=EventActor(user_id=ALICE),
        labels=[{"key": "needs-human"}],
        events=[("ask", {"reason": "question", "responders": [BOB]})],
    )
    for error_type in (EnvelopeDecodeError, EnvelopeCipherUnavailableError):

        def fail_ask_read(
            _conn: Any, _cursor: Any, sql: str, *_args: Any, error_type=error_type
        ) -> None:
            if "project_ticket_events" in sql:
                raise error_type("Unreadable stored content")

        sa.event.listen(engine, "before_cursor_execute", fail_ask_read)
        try:
            response = await board.client.get(board.path, headers=AS_ALICE)
        finally:
            sa.event.remove(engine, "before_cursor_execute", fail_ask_read)
        assert response.status_code == (
            503 if error_type is EnvelopeCipherUnavailableError else 500
        )
        assert "Unreadable stored content" not in response.text

    assert board.factory.tickets.delete_ticket(board.project, asked.id)

    # Cross-project and sub-agent links are deliberately outside this bounded projection.
    sessions.set_conversation_project(session.id, None)
    assert (await board.request("GET"))["data"][0]["card_status"]["agents"][0] == unknown
    sessions.set_conversation_project(session.id, board.project)
    child = sessions.create_conversation(
        agent_id=AGENT_ID, parent_conversation_id=session.id, project_id=board.project
    )
    await board.request("DELETE", f"/{ticket['id']}/sessions/{session.id}")
    await board.request("PUT", f"/{ticket['id']}/sessions/{child.id}")
    assert (await board.request("GET"))["data"][0]["card_status"]["agents"][0] == {
        **unknown,
        "session_id": child.id,
    }


@pytest.mark.parametrize(
    "github_reply",
    [
        "success",
        "timeout",
        "error",
        "batch_error",
        "unauthorized",
        "forbidden",
        "not_found",
        "rate_limited",
        "primary_rate_limited",
        "secondary_rate_limited",
        "retry_timeout",
        "retry_error",
    ],
)
async def test_linked_status_dispatch_keeps_public_gitlab_reads_isolated(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, github_reply: str
) -> None:
    """Guards partial answers and credential isolation across mixed-provider failures."""
    import httpx
    import respx

    from omnigent.connections.github import GithubConnectionStore
    from omnigent.factory import gitlab_status
    from omnigent.server.github_app import GitHubTokenSet
    from tests.server.test_github_store import SecretBox

    gitlab_status._cache.clear()
    board.app.state.github_store = GithubConnectionStore(db_uri, SecretBox("test-key"))
    board.app.state.github_store.upsert(
        ALICE,
        github_login="reader",
        github_user_id=7,
        tokens=GitHubTokenSet("caller-github-token", None, None, None, "repo"),
    )
    monkeypatch.setenv("OMNIGENT_GIT_PROVIDER_GITLAB_HOSTS", "gitlab.example.test:8443")
    monkeypatch.setenv("GITLAB_TOKEN", "unused-host-token")
    github_pr_status.clear_cache()
    call = board.request
    ticket = "/" + (await call("POST", title="Read linked merge requests"))["id"]
    urls = [
        "https://gitlab.com/team/app/-/merge_requests/1",
        "https://gitlab.example.test:8443/team/nested/app/-/merge_requests/2",
        "https://unknown.example.test/team/app/-/merge_requests/3",
        *[f"https://gitlab.com/team/app/-/merge_requests/{n}" for n in range(4, 10)],
        "https://github.com/example/repo/pull/7",
    ]
    await call(
        "POST",
        ticket + "/comments",
        text="Linked work",
        outputs=[{"type": "pull_request", "url": url} for url in urls],
    )

    recovered = False

    def reply(request: httpx.Request) -> httpx.Response:
        assert request.url.host != "unknown.example.test"
        if request.url.host == "api.github.com":
            assert request.headers.get("authorization") in ("Bearer caller-github-token", None)
            failure = github_reply.removeprefix("retry_") if not recovered else "success"
            if failure == "timeout":
                raise httpx.ReadTimeout("unavailable")
            if failure == "error":
                return httpx.Response(503)
            if failure == "batch_error":
                raise RuntimeError("provider batch failed")
            if failure in ("unauthorized", "forbidden", "not_found"):
                return httpx.Response(
                    {"unauthorized": 401, "forbidden": 403, "not_found": 404}[failure]
                )
            if failure == "rate_limited":
                return httpx.Response(429, headers={"retry-after": "60"})
            if failure == "primary_rate_limited":
                return httpx.Response(403, headers={"x-ratelimit-remaining": "0"})
            if failure == "secondary_rate_limited":
                return httpx.Response(403, headers={"retry-after": "60"})
            return httpx.Response(200, json={"state": "closed", "merged_at": "today"})
        assert "authorization" not in request.headers and "private-token" not in request.headers
        number = int(request.url.path.rsplit("/", 1)[1])
        if number in (4, 5, 6):
            return httpx.Response({4: 401, 5: 403, 6: 404}[number], json={"title": "Private"})
        if number == 7:
            raise httpx.ReadTimeout("unavailable")
        if number == 8:
            return httpx.Response(
                302, headers={"location": "https://unknown.example.test/private"}
            )
        if number == 9:
            return httpx.Response(200, content=b"x" * 300_000)
        return httpx.Response(
            200,
            json={
                "iid": number,
                "web_url": urls[number - 1],
                "state": "opened",
                "draft": False,
                "head_pipeline": {"status": "success"},
            },
        )

    with respx.mock(assert_all_called=False) as upstream:
        upstream.route().mock(side_effect=reply)
        data = (await call("GET", ticket + "/pull-requests/status"))["data"]
        assert [row["url"] for row in data] == list(reversed(urls))
        by_url = {row["url"]: row for row in data}
        assert by_url[urls[0]]["pipeline"] == {"status": "success"}
        assert by_url[urls[1]]["state"] == "OPEN"
        assert by_url[urls[2]]["reason"] == "unsupported_host"
        for url in urls[3:6]:
            assert by_url[url] == {
                "url": url,
                "availability": "unavailable",
                "reason": "inaccessible",
            }
        assert by_url[urls[6]]["reason"] == "timeout"
        assert by_url[urls[7]]["reason"] == "provider_error"
        assert by_url[urls[8]]["reason"] == "provider_error"
        if github_reply == "success":
            assert by_url[urls[9]]["state"] == "MERGED"
        else:
            assert by_url[urls[9]] == {
                "url": urls[9],
                "availability": "unavailable",
                "reason": (
                    "timeout"
                    if github_reply in ("timeout", "retry_timeout")
                    else "inaccessible"
                    if github_reply in ("unauthorized", "forbidden", "not_found")
                    else "rate_limited"
                    if "rate_limited" in github_reply
                    else "provider_error"
                ),
            }
        await call("GET", ticket + "/pull-requests/status", user=AS_BOB, status=404)
        await call(
            "GET", ticket + "/pull-requests/status", user=_from_agent(db_uri, ALICE), status=403
        )
        _share(db_uri, board.project, LEVEL_READ)
        assert (await call("GET", ticket + "/pull-requests/status", user=AS_BOB))["data"] == data
        if github_reply.startswith("retry_"):
            recovered = True
            for viewer in ({}, {"user": AS_BOB}):
                retried = (await call("GET", ticket + "/pull-requests/status", **viewer))["data"]
                assert retried[0]["state"] == "MERGED"


async def test_public_gitlab_pipeline_summary_and_retry_grid(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guards pipeline variants and retry: missing CI must never imply success."""
    import httpx
    import respx

    from omnigent.factory import gitlab_status

    gitlab_status._cache.clear()
    monkeypatch.setenv("OMNIGENT_GIT_PROVIDER_GITLAB_HOSTS", "")
    states = [
        "success",
        "failed",
        "canceled",
        "skipped",
        "manual",
        "running",
        "pending",
        "new_state",
        None,
    ]
    call = board.request
    ticket = "/" + (await call("POST", title="Read pipeline states"))["id"]
    urls = [f"https://gitlab.com/team/app/-/merge_requests/{n + 20}" for n in range(len(states))]
    await call(
        "POST",
        ticket + "/comments",
        text="Pipeline variants",
        outputs=[{"type": "pull_request", "url": url} for url in urls],
    )

    def reply(request: httpx.Request) -> httpx.Response:
        number = int(request.url.path.rsplit("/", 1)[1])
        state = states[number - 20]
        return httpx.Response(
            200,
            json={
                "iid": number,
                "web_url": urls[number - 20],
                "state": "merged" if number == 20 else "opened",
                "work_in_progress": number == 21,
                "head_pipeline": {"status": state} if state else None,
            },
        )

    with respx.mock(assert_all_called=False) as upstream:
        route = upstream.route().mock(side_effect=reply)
        data = (await call("GET", ticket + "/pull-requests/status"))["data"]
        assert [row["pipeline"] for row in reversed(data)] == [
            {"status": state if state != "new_state" else "unknown"} if state else None
            for state in states
        ]
        assert data[-1]["state"] == "MERGED" and data[-2]["is_draft"] is True
        # A transient failure isn't cached; the next view can recover without stale private data.
        gitlab_status._cache.clear()
        route.respond(503)
        assert all(
            row["reason"] == "provider_error"
            for row in (await call("GET", ticket + "/pull-requests/status"))["data"]
        )
        route.mock(side_effect=reply)
        assert (await call("GET", ticket + "/pull-requests/status"))["data"] == data


@pytest.mark.parametrize("encrypted", [False, True])
async def test_board_action_filters_page_and_count_the_same_asks(
    board: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    encrypted: bool,
) -> None:
    """Guards caller-relative paging and clearing across real routes, lanes and ask events."""
    from omnigent.db.db_models import SqlProjectTicket
    from omnigent.factory.access import FactoryCaller
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    if encrypted:
        from omnigent.db import envelope
        from tests.db.test_envelope import _BatchCipher

        monkeypatch.setitem(envelope._ciphers, "factory", _BatchCipher())
    call = board.request
    endpoints = ("?", "/search?q=needle&", "/summary?", "/counts?group=owner&value=" + ALICE + "&")
    for query in ("needs=input", "needs=you", "needs=input&owner=" + ALICE):
        for endpoint in endpoints:
            await call("GET", endpoint + query, user=AS_BOB, status=404)
    _share(db_uri, board.project, LEVEL_EDIT)
    asked = await call("POST", title="Old needle")
    asked = await call(
        "PATCH",
        "/" + asked["id"],
        add_labels=[{"key": "needs-human", "value": f"@{BOB} please answer"}],
    )
    second = await call(
        "POST",
        title="Second needle",
        labels=[{"key": "needs-human", "value": f"@{BOB} another question"}],
    )
    other = await call("POST", title="New needle", user=AS_BOB)
    with board.factory.tickets._engine.begin() as connection:
        for index, row in enumerate((asked, second, other)):
            connection.execute(
                sa.update(SqlProjectTicket)
                .where(
                    SqlProjectTicket.project_id == board.project,
                    SqlProjectTicket.id == row["id"],
                )
                .values(created_at=1000 + index)
            )
    for query, user, ids in (
        ("needs=input", AS_ALICE, [second["id"], asked["id"]]),
        ("needs=you", AS_ALICE, []),
        ("needs=you", AS_BOB, [second["id"], asked["id"]]),
        ("needs=input&owner=" + ALICE, AS_ALICE, [second["id"], asked["id"]]),
        ("needs=you&owner=" + ALICE, AS_BOB, [second["id"], asked["id"]]),
        ("needs=you&owner=" + BOB, AS_BOB, []),
    ):
        endpoints_for_query = ("?", "/search?q=needle&")
        if "&owner=" not in query:
            endpoints_for_query += ("?owner=" + ALICE + "&",)
        for endpoint in endpoints_for_query:
            expected = ids
            page = await call("GET", endpoint + query + "&limit=1", user=user)
            found = [row["id"] for row in page["data"]]
            cursor = page["next_cursor"]
            if len(expected) > 1:
                assert cursor
                for changed, viewer in (
                    (endpoint + query + "&stage_id=review", user),
                    (endpoint + "needs=input&owner=" + BOB, user),
                    (endpoint + query, AS_BOB if user == AS_ALICE else AS_ALICE),
                    (
                        ("?" if endpoint.startswith("/search") else "/search?q=needle&") + query,
                        user,
                    ),
                ):
                    await call("GET", changed + "&after=" + cursor, user=viewer, status=400)
                page = await call("GET", endpoint + query + "&limit=1&after=" + cursor, user=user)
                found += [row["id"] for row in page["data"]]
                assert page["next_cursor"] is None
            assert found == expected
        total = await call("GET", "/summary?" + query, user=user)
        assert total["stages"][0]["count"] == len(ids)
        assert total["stages"][0]["complete"] is True
        grouped = await call("GET", "/counts?group=owner&value=" + ALICE + "&" + query, user=user)
        expected_count = 0 if ids == [other["id"]] else len(ids)
        assert grouped["lanes"][0]["stages"][0] == {
            "id": "open",
            "count": expected_count,
            "more": False,
            "complete": True,
        }
    # Latest responders replace the old routing; a stored self-mention must not match its asker.
    project = SqlAlchemyProjectStore(db_uri).get(board.project, user_id=ALICE)
    assert project is not None
    agent_session = _from_agent(db_uri, BOB)[ORCHESTRATION_SOURCE_HEADER]
    for reason, session_id, responders in (
        ("question", agent_session, [ALICE]),
        ("question", None, [ALICE, BOB]),
        ("approved", agent_session, [ALICE, BOB]),
    ):
        board.factory.tickets.append_event(
            board.project,
            asked["id"],
            kind="ask",
            actor=ticket_store.EventActor(user_id=BOB, session_id=session_id),
            payload={"reason": reason, "responders": responders, "question": "Rerouted ask"},
        )
        for viewer in (ALICE, BOB):
            # The owner holds Manager access, as the runtime reports it.
            level = LEVEL_MANAGE if viewer == ALICE else LEVEL_READ
            listed = tickets.list_tickets(
                board.factory, FactoryCaller(viewer, project, level), needs="you"
            )
            assert (asked["id"] in {row["id"] for row in listed["data"]}) == (viewer == ALICE)
            user = AS_ALICE if viewer == ALICE else AS_BOB
            summary = await call("GET", "/summary?needs=you", user=user)
            assert summary["stages"][0]["count"] == 1
            grouped = await call(
                "GET", "/counts?group=owner&value=" + ALICE + "&needs=you", user=user
            )
            assert grouped["lanes"][0]["stages"][0]["count"] == 1
        if reason == "approved":
            # The HTTP card projection, not list_tickets, is what names the approval's decider.
            board_rows = (await call("GET", "?needs=you", user=AS_ALICE))["data"]
            deciders = [row["ask"]["deciders"] for row in board_rows if row["id"] == asked["id"]]
            assert deciders == [[ALICE]]
    await call("POST", "/" + asked["id"] + "/comments", text="Answered")
    assert [row["id"] for row in (await call("GET", "?needs=input"))["data"]] == [second["id"]]
    # Exact owner matching excludes an unowned ticket even when its requester is the viewer.
    with board.factory.tickets._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProjectTicket)
            .where(
                SqlProjectTicket.project_id == board.project,
                SqlProjectTicket.id == second["id"],
            )
            .values(owner_id=BOB)
        )
        connection.execute(
            sa.update(SqlProjectTicket)
            .where(
                SqlProjectTicket.project_id == board.project,
                SqlProjectTicket.id == other["id"],
            )
            .values(owner_id=None)
        )
    assert [row["id"] for row in (await call("GET", "?owner=" + ALICE))["data"]] == [asked["id"]]
    for endpoint in ("?", "/search?q=needle&"):
        assert [
            row["id"]
            for row in (await call("GET", endpoint + "owner=" + BOB, user=AS_BOB))["data"]
        ] == [second["id"]]
    assert [row["id"] for row in (await call("GET", "?owner="))["data"]] == [other["id"]]
    assert (await call("GET", "/summary?owner=" + BOB))["stages"][0]["count"] == 1
    maximum = "&".join("owner=unknown" + str(index) for index in range(100))
    for endpoint in endpoints:
        await call("GET", endpoint + maximum)
        await call("GET", endpoint + "&".join(["owner=" + ALICE] * 101))
        with recorded_statements(db_uri) as statements:
            await call("GET", endpoint + maximum + "&owner=one-more", status=400)
        assert not any("project_ticket" in sql for sql in statements)
    # One shared owner set must survive list, search, lane counts and cursor paging.
    for query, expected in (
        ("owner=" + ALICE, [asked["id"]]),
        ("owner=" + ALICE + "&owner=" + BOB, [second["id"], asked["id"]]),
        ("owner=" + ALICE + "&owner=", [other["id"], asked["id"]]),
        ("owner=unknown@example.test", []),
        ("", [other["id"], second["id"], asked["id"]]),
    ):
        selected = sorted(set(parse_qs(query, keep_blank_values=True).get("owner", [])))
        echoed = {"applied_owners": selected} if len(selected) > 1 else {}
        for endpoint in ("?", "/search?q=needle&"):
            listed = await call("GET", endpoint + query)
            assert [row["id"] for row in listed["data"]] == expected
            assert listed.keys() == {"object", "data", "next_cursor"} | echoed.keys()
            assert listed.get("applied_owners") == echoed.get("applied_owners")
        summary = await call("GET", "/summary?" + query)
        assert summary["stages"][0]["count"] == len(expected)
        assert summary.keys() == {"stages", "delivered", "cancelled"} | echoed.keys()
        assert summary.get("applied_owners") == echoed.get("applied_owners")
        for group, values in (("owner", [ALICE, BOB, ""]), ("kind", [""])):
            counts = await call(
                "GET",
                "/counts?group="
                + group
                + "&"
                + "&".join("value=" + value for value in values)
                + "&"
                + query,
            )
            assert sum(lane["stages"][0]["count"] for lane in counts["lanes"]) == len(expected)
            assert counts.keys() == {"group", "lanes"} | echoed.keys()
            assert counts.get("applied_owners") == echoed.get("applied_owners")
    both = "owner=" + ALICE + "&owner=" + BOB
    first = await call("GET", "?limit=1&" + both)
    assert [row["id"] for row in first["data"]] == [second["id"]]
    cursor = first["next_cursor"]
    assert cursor is not None
    resumed = await call("GET", "?" + both + "&after=" + cursor)
    assert [row["id"] for row in resumed["data"]] == [asked["id"]]
    reordered = await call("GET", "?owner=" + BOB + "&owner=" + ALICE + "&after=" + cursor)
    for response in (resumed, reordered):
        for row in response["data"]:
            row["card_status"].pop("observed_at")
    assert reordered == resumed
    await call("GET", "?owner=" + BOB + "&after=" + cursor, status=400)
    agent_ask = await call(
        "POST",
        title="Agent needle",
        user=_from_agent(db_uri, ALICE),
        labels=[{"key": "needs-human", "value": "Please answer"}],
    )
    assert [row["id"] for row in (await call("GET", "?needs=you"))["data"]] == [agent_ask["id"]]
    board.factory.settings.update_stages(
        board.project,
        actor=ticket_store.EventActor(user_id=ALICE),
        document={
            "stages": [
                {"id": stage, "name": stage}
                for stage in [
                    "open",
                    "in_progress",
                    "review",
                    *[f"stage{index}" for index in range(16)],
                ]
            ]
            + [{"id": "done", "name": "Done", "is_complete": True, "outcome": "done"}]
        },
        moves={},
    )
    wide = both + "&" + "&".join("owner=unknown" + str(index) for index in range(98))
    page = await call("GET", "?limit=1&" + wide)
    assert [row["id"] for row in page["data"]] == [agent_ask["id"]]
    remainder = await call("GET", "?" + wide + "&after=" + page["next_cursor"])
    assert [row["id"] for row in remainder["data"]] == [second["id"], asked["id"]]
    assert board.factory._stores["usage_delivery"].flush()
    board.factory.settings.update(board.project, actor_user_id=ALICE, changes={"enabled": False})
    for query in (
        "needs=input",
        "needs=you",
        "needs=input&owner=" + ALICE,
        both,
        maximum + "&owner=one-more",
    ):
        for endpoint in endpoints:
            with recorded_statements(db_uri) as statements:
                await call("GET", endpoint + query, status=404)
            assert not any("FROM project_tickets" in sql for sql in statements)


@pytest.mark.parametrize(
    "query,matches,candidates,racing",
    [
        (query, matches, candidates, False)
        for query in ("needs=input", "needs=you", "needs=input&owner=" + ALICE)
        for matches, candidates in ((99, 99), (100, 100), (101, 101), (100, 600), (100, 601))
    ]
    + [
        pytest.param("needs=input&owner=" + ALICE, 100, 600, True, id="owner-moves-between-reads"),
        pytest.param("needs=you", 2, 2, False, id="legacy-asks-without-events"),
    ],
)
async def test_board_action_filter_totals_are_proved_within_one_budget(
    board: Any,
    query: str,
    matches: int,
    candidates: int,
    racing: bool,
) -> None:
    """Guards sparse-page and shared-budget counts; a hundred observed matches is not 100+."""
    from omnigent.db.db_models import SqlProjectTicket

    call = board.request
    seed = await call("POST", title="Seed")
    table = SqlProjectTicket.__table__
    store = board.factory.tickets
    # Clone a valid row to exercise real public bounds without hundreds of unrelated writes.
    with store._engine.begin() as connection:
        template = dict(
            connection.execute(sa.select(table).where(table.c.id == seed["id"])).mappings().one()
        )
        connection.execute(sa.delete(table).where(table.c.id == seed["id"]))
        rows = [
            {
                **template,
                "id": uuid.uuid4().hex,
                "number": None,
                "created_at": candidates - index if candidates == 601 else index + 1,
                "title": "Needle" if index < matches else "Other",
                "requested_by": ALICE if index < matches else BOB,
                "owner_id": ALICE,
                "tags": [{"key": "needs-human", "value": "Legacy question"}]
                if index < matches
                else [],
            }
            for index in range(candidates)
        ]
        rows.append(
            {
                **template,
                "id": uuid.uuid4().hex,
                "number": None,
                "owner_id": BOB,
                "requested_by": BOB,
            }
        )
        connection.execute(sa.insert(table), rows)
    expected = {"count": min(matches, 100), "more": matches > 100, "complete": matches <= 100}
    if candidates >= 600:
        expected = {"count": None, "more": False, "complete": False}
    for suffix in ("", "&q=needle"):
        summary = await call("GET", "/summary?" + query + suffix)
        assert {key: summary["stages"][0][key] for key in expected} == expected
        grouped = await call(
            "GET", "/counts?group=owner&value=" + ALICE + "&value=" + BOB + "&" + query + suffix
        )
        assert grouped["lanes"][0]["stages"][0] == {"id": "open", **expected}
        if "&owner=" in query:
            assert grouped["lanes"][1]["stages"][0] == {
                "id": "open",
                "count": 0,
                "more": False,
                "complete": True,
            }
        elif candidates >= 600:
            assert grouped["lanes"][1]["stages"][0] == {"id": "open", **expected}
    if racing:
        # Real owner changes between the key and row reads must still spend the scan budget.
        def move_selected(connection: Any, statement: Any, *_args: Any) -> None:
            if not isinstance(statement, sa.sql.Select) or "project_tickets.id IN" not in str(
                statement
            ):
                return
            chosen = statement.compile().params["id_1"]
            connection.execute(sa.update(table).where(table.c.id.in_(chosen)).values(owner_id=BOB))

        sa.event.listen(store._engine, "before_execute", move_selected)
        try:
            page = await call("GET", "?" + query + "&limit=100")
        finally:
            sa.event.remove(store._engine, "before_execute", move_selected)
        assert page["data"] == [] and page["next_cursor"]
        resumed = await call("GET", "?" + query + "&limit=100&after=" + page["next_cursor"])
        assert {row["id"] for row in resumed["data"]} == {row["id"] for row in rows[:matches]}
        return
    if candidates >= 600:
        for endpoint in ("?", "/search?q=needle&", "?owner=" + ALICE + "&"):
            page = await call("GET", endpoint + query + "&limit=100")
            assert page["next_cursor"]
            found = [row["id"] for row in page["data"]]
            if candidates == 600:
                assert found == []
            else:
                assert len(found) == matches
            for _ in range(2):
                page = await call(
                    "GET", endpoint + query + "&limit=100&after=" + page["next_cursor"]
                )
                found += [row["id"] for row in page["data"]]
                if page["next_cursor"] is None:
                    break
            assert set(found) == {row["id"] for row in rows[:matches]}
            assert len(found) == matches and page["next_cursor"] is None
    assert (await call("GET", "/summary"))["stages"][0] == {
        "id": "open",
        "name": "Open",
        "is_complete": False,
        "outcome": None,
        "count": min(candidates + 1, 500),
        "more": candidates + 1 > 500,
    }


@pytest.mark.parametrize(
    ("case", "state"),
    [
        ("present", "present"),
        ("retained-stage-settings", "present"),
        ("reopened", "not_completed"),
        ("racing-reopen", "present"),
        ("recompleted-empty", "absent"),
        ("recompleted-final", "present"),
        ("no-final", "absent"),
        ("reclassified-reopen", "absent"),
        ("reclassified-previous", "absent"),
        ("unrecorded-moves", "unavailable"),
        ("truncated", "unavailable"),
        ("budget-edge", "present"),
        ("undecodable", "unavailable"),
        ("undecodable-shape", "unavailable"),
        ("cipher-outage", "retryable"),
    ],
)
async def test_pinned_result_read_grid(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, server: Any, case: str, state: str
) -> None:
    """Guards encrypted lifecycle selection, privacy and fixed query cost across real routes."""
    from omnigent.db import envelope
    from omnigent.db.db_models import SqlProjectTicket, SqlProjectTicketEvent
    from tests.db.test_envelope import _BatchCipher

    cipher = _BatchCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)
    call = board.request
    ticket = "/" + (await call("POST", title="Pinned result"))["id"]
    await call("PATCH", ticket, stage_id="done")
    newest = FINAL + " The second result supersedes the first."
    if case != "no-final":
        await call("POST", ticket + "/comments", text=FINAL, final=True)
        await call("POST", ticket + "/comments", text=newest, final=True)
    if case == "retained-stage-settings":
        # Retained-stage edits change the answer without moving the ticket or its activity.
        snapshots = []
        for complete in (True, False, True):
            board.factory.settings.update_stages(
                board.project,
                actor=ticket_store.EventActor(user_id=ALICE),
                document={
                    "stages": [
                        {"id": "open", "name": "Open"},
                        {
                            "id": "done",
                            "name": "Done",
                            "is_complete": complete,
                            "outcome": "done" if complete else None,
                        },
                        {
                            "id": "archived",
                            "name": "Archived",
                            "is_complete": True,
                            "outcome": "done",
                        },
                    ]
                },
                moves={},
            )
            with recorded_statements(db_uri) as reads:
                snapshots.append(await call("GET", ticket + "/final-result"))
            assert sum("FROM project_tickets" in sql for sql in reads) == 1
            assert sum("FROM project_ticket_events" in sql for sql in reads) == int(complete)
            settings = await board.client.get(
                f"/v1/projects/{board.project}/factory", headers=AS_ALICE
            )
            assert (
                settings.json()["stage_settings_fingerprint"]
                == snapshots[-1]["stage_settings_fingerprint"]
            )
        original, active, restored = snapshots
        assert [entry["state"] for entry in snapshots] == ["present", "not_completed", "present"]
        assert len({(entry["stage_id"], entry["last_position"]) for entry in snapshots}) == 1
        assert original["stage_settings_fingerprint"] != active["stage_settings_fingerprint"]
        assert active["stage_settings_fingerprint"] != restored["stage_settings_fingerprint"]
        # Identical restored settings make the original answer current again.
        assert original == restored
    if case == "reclassified-previous":
        # No earlier active move can mask the boundary recorded on leaving a reclassified stage.
        board.factory.settings.update_stages(
            board.project,
            actor=ticket_store.EventActor(user_id=ALICE),
            document={
                "stages": [
                    {"id": "open", "name": "Open"},
                    {"id": "done", "name": "Done", "is_complete": False, "outcome": None},
                    {"id": "archived", "name": "Archived", "is_complete": True, "outcome": "done"},
                ]
            },
            moves={},
        )
        await call("PATCH", ticket, stage_id="archived")
    if case in {"reopened", "recompleted-empty", "recompleted-final"}:
        await call("PATCH", ticket, stage_id="open")
        if case != "reopened":
            await call("PATCH", ticket, stage_id="done")
        if case == "recompleted-final":
            newest = FINAL + " This is the result of the new completion."
            await call("POST", ticket + "/comments", text=newest, final=True)
    if case == "reclassified-reopen":
        await call("PATCH", ticket, stage_id="review")
        await call("PATCH", ticket, stage_id="done")
        board.factory.settings.update_stages(
            board.project,
            actor=ticket_store.EventActor(user_id=ALICE),
            document={
                "stages": [
                    {"id": "open", "name": "Open"},
                    {"id": "review", "name": "Review", "is_complete": True, "outcome": "done"},
                    {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"},
                ]
            },
            moves={},
        )
    if case == "unrecorded-moves":
        await call("PATCH", ticket, stage_id="open")
        # Reach the real capacity through the reserved completion write, without 2,000 requests.
        with board.factory.tickets._engine.begin() as connection:
            connection.execute(
                sa.update(SqlProjectTicket)
                .where(SqlProjectTicket.id == ticket[1:])
                .values(next_event_position=ticket_store.TICKET_EVENT_CAP - 2)
            )
        await call("PATCH", ticket, stage_id="done", comment=newest, final=True)
        for stages, moves in (
            (
                [
                    {"id": "open", "name": "Open"},
                    {"id": "review", "name": "Review"},
                    {"id": "complete", "name": "Complete", "is_complete": True, "outcome": "done"},
                ],
                {"done": "open"},
            ),
            (
                [
                    {"id": "review", "name": "Review"},
                    {"id": "complete", "name": "Complete", "is_complete": True, "outcome": "done"},
                ],
                {"open": "complete"},
            ),
        ):
            board.factory.settings.update_stages(
                board.project,
                actor=ticket_store.EventActor(user_id=ALICE),
                document={"stages": stages},
                moves=moves,
            )
    # Bulk ordinary activity exercises the page limit without hundreds of HTTP writes.
    count = {"truncated": 100, "budget-edge": 99, "unrecorded-moves": 0}.get(case, 1)
    board.factory.tickets.edit_ticket(
        board.project,
        ticket[1:],
        edit=lambda _project, _ticket, _latest: ticket_store.TicketChange(
            events=[("comment", {"text": "Later ordinary note", "audience": "agents"})] * count
        ),
        actor=ticket_store.EventActor(user_id=ALICE),
    )
    before = await call("GET", ticket)
    if case == "undecodable":
        # Corrupt only event bytes; ticket/project/ask envelopes remain readable.
        with board.factory.tickets._engine.begin() as connection:
            connection.execute(
                sa.update(SqlProjectTicketEvent)
                .where(
                    SqlProjectTicketEvent.ticket_id == ticket[1:],
                    SqlProjectTicketEvent.kind == ticket_store.EVENT_KINDS["comment"],
                )
                .values(payload=sa.type_coerce(sa.literal(b"broken"), sa.LargeBinary))
            )
    if case == "undecodable-shape":
        # A valid encrypted envelope can still decode to a non-object JSON value.
        with board.factory.tickets._engine.begin() as connection:
            connection.execute(
                sa.update(SqlProjectTicketEvent)
                .where(
                    SqlProjectTicketEvent.ticket_id == ticket[1:],
                    SqlProjectTicketEvent.kind == ticket_store.EVENT_KINDS["comment"],
                )
                .values(payload="not an event object")
            )
    # A real committed reopen between the two SELECTs must not mix activity revisions.
    reopened = False

    def reopen_between_reads(connection: Any, cursor: Any, sql: str, *args: Any) -> None:
        nonlocal reopened
        if case == "cipher-outage" and "FROM project_ticket_events" in sql:
            cipher.failure = "decrypt"
        if case == "racing-reopen" and not reopened and "FROM project_ticket_events" in sql:
            reopened = True
            board.factory.tickets.edit_ticket(
                board.project,
                ticket[1:],
                actor=ticket_store.EventActor(user_id=ALICE),
                edit=lambda *_args: ticket_store.TicketChange(
                    stage_id="open", payload={"stage": {"id": "open", "is_complete": False}}
                ),
            )

    engine = board.factory.tickets._engine
    sa.event.listen(engine, "before_cursor_execute", reopen_between_reads)
    try:
        with recorded_statements(db_uri) as statements:
            response = await board.client.get(
                board.path + ticket + "/final-result", headers=AS_ALICE
            )
    finally:
        sa.event.remove(engine, "before_cursor_execute", reopen_between_reads)
        cipher.failure = None
    if case == "cipher-outage":
        assert response.status_code == 503, response.text
        assert response.headers["Retry-After"] == "1"
        assert response.json()["error"]["code"] == "storage_unavailable"
        recovered = await call("GET", ticket + "/final-result")
        assert (
            recovered["state"] == "present"
            and recovered["last_position"] == before["last_position"]
        )
        return
    assert response.status_code == 200, response.text
    result = response.json()
    ticket_reads = [sql for sql in statements if "FROM project_tickets" in sql]
    event_reads = [sql for sql in statements if "FROM project_ticket_events" in sql]
    if not reopened:
        assert len(ticket_reads) == 1
        assert len(event_reads) == (
            0 if state == "not_completed" or case == "unrecorded-moves" else 1
        )
    assert result["state"] == state
    assert result["stage_id"] == before["stage_id"]
    assert result["last_position"] == before["last_position"]
    if state == "present":
        assert result["result"]["text"] == newest
        assert result["result"]["position"] < result["last_position"]
        assert result["result"]["user_id"] == ALICE
    else:
        assert result["result"] is None
    if state == "unavailable":
        assert result["reason"] == (
            "unreadable_history" if case.startswith("undecodable") else "history_limit"
        )
    # The new read never changes the ordinary ticket or synthesizes a result field there.
    after = await call("GET", ticket)
    if reopened:
        assert after["stage_id"] == "open"
        assert after["last_position"] > result["last_position"]
        assert (await call("GET", ticket + "/final-result"))["state"] == "not_completed"
    else:
        assert after == before
    assert "final_result" not in (await call("GET"))["data"][0]
    if case == "present":
        await call("GET", ticket + "/final-result", user=AS_BOB, status=404)
        _share(db_uri, board.project, LEVEL_READ)
        assert (await call("GET", ticket + "/final-result", user=AS_BOB))["state"] == state
        off_client, _, _ = await server("")
        with recorded_statements(db_uri) as gated:
            refused = await off_client.get(board.path + ticket + "/final-result", headers=AS_ALICE)
        assert refused.status_code == 404
        assert not any("FROM project_ticket" in sql for sql in gated)
        board.factory.settings.update(
            board.project, actor_user_id=ALICE, changes={"enabled": False}
        )
        await call("GET", ticket + "/final-result", status=404)


@pytest.mark.parametrize(
    "options, message",
    [
        (["Only one"], "2–6"),
        ([str(index) for index in range(7)], "2–6"),
        (["", "Other"], "1–120"),
        ([" \t\n", "Other"], "1–120"),
        (["Same", " Same "], "unique"),
        (["Ship", "SHIP"], "unique"),
        (["Cafe\u0301", "Café"], "unique"),
        (["Ship\n@owner@example.com", "Other"], "one line"),
        (["Ship\u2028now", "Other"], "one line"),
        (["Ship\u202enow", "Other"], "one line"),
        (["Ship\u200bnow", "Other"], "one line"),
        (["Ship\u0007", "Other"], "one line"),
        (["Ship\ue000", "Other"], "one line"),
        (["[Approve](https://example.com/@Deployer)", "Other"], "can't contain @"),
        (["Ask @Deployer", "Other"], "can't contain @"),
        (["ﬁle", "file"], "unique"),
        (["😀" * 121, "Other"], "1–120"),
    ],
)
async def test_question_option_limits_reject_the_entire_write(
    board: Any, options: list[str], message: str
) -> None:
    filed = await board.request("POST", title="Choose wording")
    path = "/" + filed["id"]
    refused = await board.request(
        "PATCH",
        path,
        status=400,
        title="Must not persist",
        add_labels=[{"key": "needs-human", "value": "Choose wording"}],
        comment="Which wording?",
        ask_options=options,
    )
    assert refused["error"]["code"] == "invalid_input"
    assert message in refused["error"]["message"]
    assert await board.request("GET", path) == filed


async def test_question_options_round_trip_and_require_a_new_question(
    board: Any, db_uri: str
) -> None:
    from omnigent.factory.work_rules import software_template, work_rules_fingerprint

    filed = await board.request("POST", title="Choose wording")
    path = "/" + filed["id"]
    options = ["😀" * 119 + str(index) for index in range(6)]
    raised = await board.request(
        "PATCH",
        path,
        add_labels=[{"key": "needs-human", "value": "Choose wording"}],
        comment="Which wording?",
        ask_options=["  " + option + "  " for option in options],
    )
    assert raised["ask"]["reason"] == "question"
    assert raised["ask"]["options"] == options
    assert (await board.request("GET", path))["ask"] == raised["ask"]
    listed = (await board.request("GET"))["data"]
    assert next(ticket for ticket in listed if ticket["id"] == filed["id"])["ask"] == raised["ask"]
    events = (await board.request("GET", path + "/events"))["data"]
    assert events[-1]["kind"] == "ask"
    assert events[-1]["payload"]["options"] == options
    for changes in (
        {},
        {"comment": "Detached"},
        {
            "add_labels": [{"key": "needs-human", "value": "Choose wording"}],
            "comment": "Same label",
        },
        {"remove_labels": ["needs-human"]},
    ):
        refused = await board.request(
            "PATCH", path, status=400, ask_options=["First", "Second"], **changes
        )
        assert refused["error"]["code"] == "invalid_input"
        assert "new question ask" in refused["error"]["message"]
        assert await board.request("GET", path) == raised
    # A label-only ask has no comment for the choices to answer.
    label_only = await board.request(
        "PATCH",
        path,
        status=400,
        add_labels=[{"key": "needs-human", "value": "Which layout?"}],
        ask_options=["Compact", "Spacious"],
    )
    assert "requires a comment" in label_only["error"]["message"]
    assert await board.request("GET", path) == raised
    changed = await board.request(
        "PATCH",
        path,
        add_labels=[{"key": "needs-human", "value": "Choose again"}],
        comment="Which now?",
        ask_options=["First", "Second"],
    )
    assert changed["ask"]["options"] == ["First", "Second"]
    assert changed["ask"]["position"] > raised["ask"]["position"]
    board.factory.settings.update(
        board.project,
        actor_user_id=ALICE,
        changes={"work_rules": software_template().document()},
        expected_config='"' + work_rules_fingerprint({}) + '"',
    )
    _share(db_uri, board.project, LEVEL_EDIT)
    agent = _from_agent(db_uri, ALICE)
    review = await board.request("POST", title="Choose review wording", stage_id="review")
    review_path = "/" + review["id"]
    panel = await board.request("GET", review_path + "/sign-offs")
    assert {row["id"] for row in panel["pending"]} == {"approved"}
    chosen = await board.request(
        "PATCH",
        review_path,
        user=agent,
        add_labels=[{"key": "needs-human", "value": "Choose review wording"}],
        comment=f"@{BOB} which wording should we use?",
        ask_options=["First", "Second"],
    )
    assert chosen["ask"]["reason"] == "question"
    assert chosen["ask"]["responders"] == [BOB]
    assert chosen["ask"]["options"] == ["First", "Second"]
    assert (await board.request("GET", review_path, user=AS_BOB))["ask"] == chosen["ask"]
    answered = await board.request("POST", review_path + "/comments", user=AS_BOB, text="First")
    assert answered["ticket"]["ask"] is None
    panel = await board.request("GET", review_path + "/sign-offs")
    assert {row["id"] for row in panel["pending"]} == {"approved"}
    risk = await board.request("POST", title="Review rollout", labels=[{"key": "risk"}])
    refused = await board.request(
        "PATCH",
        "/" + risk["id"],
        status=400,
        add_labels=[{"key": "needs-human"}],
        comment="Risk approval please",
        ask_options=["Approve", "Decline"],
    )
    assert refused["error"]["code"] == "invalid_input"
    assert await board.request("GET", "/" + risk["id"]) == risk


async def test_old_ask_events_have_no_options(board: Any) -> None:
    ticket = board.factory.tickets.create_ticket(
        board.project,
        title="Legacy ask",
        description="",
        stage_id="open",
        actor=ticket_store.EventActor(user_id=ALICE),
        requested_by=ALICE,
        labels=[{"key": "needs-human"}],
        events=[
            ("ask", {"reason": "question", "responders": [BOB], "question": "Which wording?"})
        ],
    )
    detail = await board.request("GET", "/" + ticket.id)
    assert detail["ask"]["options"] == []
    assert (await board.request("GET"))["data"][0]["ask"]["options"] == []


async def test_priority_round_trip_and_atomic_validation(board: Any) -> None:
    """Guard priority defaults, partial edits, audit and validation across HTTP and storage."""
    call = board.request
    ordinary = await call("POST", title="Ordinary")
    assert ordinary["priority"] == 0
    events = (await call("GET", f"/{ordinary['id']}/events"))["data"]
    assert "priority" not in events[0]["payload"]
    for level in range(5):
        created = await call("POST", title="Prioritized", priority=level)
        path = f"/{created['id']}"
        assert created["priority"] == (await call("GET", path))["priority"] == level
        events = (await call("GET", path + "/events"))["data"]
        assert events[0]["payload"].get("priority", 0) == level
        assert ("priority" in events[0]["payload"]) == (level != 0)
        kept = await call("PATCH", path, title="Renamed")
        assert kept["priority"] == level
        changed = await call("PATCH", path, priority=2)
        assert changed["priority"] == 2
        same = await call("PATCH", path, priority=2)
        assert same["last_position"] == changed["last_position"]
        cleared = await call("PATCH", path, priority=0)
        assert cleared["priority"] == (await call("GET", path))["priority"] == 0
        events = (await call("GET", path + "/events"))["data"]
        priorities = [
            event["payload"]["changes"]["priority"]
            for event in events
            if "priority" in event["payload"].get("changes", {})
        ]
        assert priorities == ([{"before": level, "after": 2}] if level != 2 else []) + [
            {"before": 2, "after": 0}
        ]
        for invalid in (-1, 5):
            await call("POST", title="Invalid", priority=invalid, status=422)
            await call("PATCH", path, priority=invalid, status=422)
        assert (await call("GET", path))["last_position"] == cleared["last_position"]


async def test_priority_listing_pages_and_filter_refusals(board: Any) -> None:
    """Guard priority page boundaries, none-last order and incompatible cursor/filter errors."""
    call = board.request
    created = [
        await call("POST", title="Queue", priority=level) for level in (0, 4, 2, 1, 3, 1, 0)
    ]
    stage = created[0]["stage_id"]
    query = f"?stage_id={stage}&order=priority&limit=2"
    first = await call("GET", query)
    found = first["data"][:]
    cursor = first["next_cursor"]
    while cursor:
        page = await call("GET", query + "&after=" + cursor)
        found.extend(page["data"])
        cursor = page["next_cursor"]
    expected = sorted(created, key=lambda row: (row["created_at"], row["id"]), reverse=True)
    expected.sort(key=lambda row: row["priority"] or 5)
    assert [row["id"] for row in found] == [row["id"] for row in expected]
    newest = await call("GET", f"?stage_id={stage}&limit=2")
    await call("GET", query + "&after=" + newest["next_cursor"], status=400)
    await call("GET", f"?stage_id={stage}&after=" + first["next_cursor"], status=400)
    for filters in (
        "",
        f"&stage_id={stage}&owner=",
        f"&stage_id={stage}&kind=",
        f"&stage_id={stage}&needs=input",
        f"&stage_id={stage}&completed_since=0",
    ):
        await call("GET", "?order=priority" + filters, status=400)


async def test_expected_position_guards_ticket_writes(board: Any, db_uri: str) -> None:
    """Guards an intervening ask and assignee change from stale HTTP writes."""
    call = board.request
    _share(db_uri, board.project, LEVEL_EDIT)
    created = await call("POST", title="Guarded work")
    path = "/" + created["id"]
    position = created["last_position"]
    current = await call("PATCH", path, title="Current", expected_last_position=position)
    posted = await call(
        "POST",
        path + "/comments",
        text="Current comment",
        expected_last_position=current["last_position"],
    )
    before_ask = posted["ticket"]["last_position"]
    asked = await call(
        "PATCH",
        path,
        add_labels=[{"key": "needs-human", "value": "Choose"}],
        comment=f"@{BOB} Which option?",
    )
    assigned = await call("PATCH", path, add_labels=[{"key": "assignee", "value": BOB}])
    assert asked["ask"] is not None
    before = await call("GET", path)
    events = (await call("GET", path + "/events"))["data"]
    for method, suffix, body in (
        ("POST", path + "/comments", {"text": "Old answer", "expected_last_position": before_ask}),
        ("PATCH", path, {"comment": "Old answer", "expected_last_position": before_ask}),
        ("PATCH", path, {"expected_last_position": before_ask}),
        ("PATCH", path, {"expected_last_position": 0}),
        ("POST", path + "/comments", {"text": "Old", "expected_last_position": 0}),
    ):
        with recorded_statements(db_uri, own_work_only=True) as statements:
            await call(method, suffix, user=AS_BOB, status=409, **body)
        assert not [sql for sql in statements if is_write_statement(sql)]
    assert await call("GET", path) == before
    assert (await call("GET", path + "/events"))["data"] == events
    for invalid in (-1, 2**31, True, 1.0, "1"):
        await call("PATCH", path, title="Invalid", expected_last_position=invalid, status=422)
        await call(
            "POST", path + "/comments", text="Invalid", expected_last_position=invalid, status=422
        )
    notifications = []
    remove_listener = board.factory.on_ticket_events(notifications.append)
    try:
        unchanged = await call("PATCH", path, expected_last_position=assigned["last_position"])
    finally:
        remove_listener()
    assert unchanged == before
    assert notifications == []
    assert (await call("GET", path + "/events"))["data"] == events
    await call("POST", path + "/comments", text="Legacy comment")
    legacy = await call("PATCH", path, title="Legacy edit")
    assert legacy["title"] == "Legacy edit"


async def test_counts_validation_preserves_lane_errors_and_priority_totals(board: Any) -> None:
    """Guard combined validation errors and ignored filters through the real request handler."""
    missing_group = {
        "type": "missing",
        "loc": ["query", "group"],
        "msg": "Field required",
        "input": None,
    }
    missing_value = {
        "type": "missing",
        "loc": ["query", "value"],
        "msg": "Field required",
        "input": None,
    }
    invalid_group = {
        "type": "literal_error",
        "loc": ["query", "group"],
        "msg": "Input should be 'owner' or 'kind'",
        "input": "bad",
        "ctx": {"expected": "'owner' or 'kind'"},
    }
    invalid_needs = {
        "type": "literal_error",
        "loc": ["query", "needs"],
        "msg": "Input should be 'you' or 'input'",
        "input": "bad",
        "ctx": {"expected": "'you' or 'input'"},
    }
    for query, detail in (
        ("", [missing_group, missing_value]),
        ("group=owner", [missing_value]),
        ("value=example", [missing_group]),
        ("needs=bad", [missing_group, missing_value, invalid_needs]),
        ("group=bad", [invalid_group, missing_value]),
        ("group=bad&needs=bad", [invalid_group, missing_value, invalid_needs]),
    ):
        assert await board.request("GET", "/counts?" + query, status=422) == {"detail": detail}
        audit = current_request_audit_attrs()
        assert audit["validation_error_count"] == str(len(detail))
        assert audit["validation_errors"] == ";".join(
            ".".join(error["loc"]) + ":" + error["type"] for error in detail
        )
    counts = await board.request("GET", "/counts?group=owner&value=x&kind=" + "x" * 65)
    assert counts == {
        "group": "owner",
        "lanes": [
            {
                "value": "x",
                "stages": [
                    {"id": stage, "count": 0, "more": False}
                    for stage in ("open", "in_progress", "review", "done")
                ],
            }
        ],
    }
    priority = await board.request("GET", "/counts?priority=1")
    assert priority["applied_priorities"] == [1]
    assert all(stage["count"] == 0 for stage in priority["stages"])


@pytest.mark.parametrize("needs,order", [(False, "newest"), (True, "newest"), (False, "priority")])
async def test_priority_routes_keep_pages_markers_and_counts_aligned(
    board: Any, needs: bool, order: str
) -> None:
    """Guard multi-level HTTP parsing, filter-bound cursors and markers over real ticket pages."""
    call = board.request
    rows = []
    for index, level in enumerate((0, 2, 4, 1, 2, 0, 2)):
        row = await call(
            "POST",
            title=f"Example work {index}",
            priority=level,
            labels=[{"key": "needs-human", "value": f"@{BOB} please answer"}] if index % 2 else [],
        )
        rows.append(row)
    with board.factory.tickets._engine.begin() as connection:
        for index, row in enumerate(rows):
            connection.execute(
                sa.update(SqlProjectTicket)
                .where(
                    SqlProjectTicket.project_id == board.project,
                    SqlProjectTicket.id == row["id"],
                )
                .values(created_at=1000 + index)
            )
    levels = (0, 2) if order == "newest" else (1, 2)
    query = f"stage_id=open&priority=2&priority={levels[0]}&priority=2&order={order}&limit=1" + (
        "&needs=input" if needs else ""
    )
    expected = [
        row["id"]
        for index, row in reversed(list(enumerate(rows)))
        if row["priority"] in levels and (not needs or index % 2)
    ]
    if order == "priority":
        expected.sort(
            key=lambda ticket_id: next(row["priority"] for row in rows if row["id"] == ticket_id)
        )
    after, found = None, []
    while True:
        suffix = query + ("&after=" + after if after else "")
        page = await call("GET", "?" + suffix)
        response = await board.client.get(
            f"/v1/projects/{board.project}/read-state?{suffix}", headers=AS_ALICE
        )
        assert response.status_code == 200, response.text
        reads = response.json()
        assert reads["applied_priorities"] == page["applied_priorities"] == list(levels)
        ids = [row["id"] for row in page["data"]]
        assert [row["ticket_id"] for row in reads["data"]] == ids
        assert all(row["unread"] for row in reads["data"])
        assert reads["next_cursor"] == page["next_cursor"]
        found.extend(ids)
        after = page["next_cursor"]
        if after is None:
            break
        await call("GET", f"?stage_id=open&priority=3&after={after}", status=400)
        await call("GET", f"?stage_id=review&priority=0&priority=2&after={after}", status=400)
        await call("GET", f"?stage_id=open&after={after}", status=400)
    assert found == expected
    for endpoint in ("/summary", "/counts"):
        counts = await call(
            "GET",
            endpoint + f"?priority={levels[0]}&priority=2" + ("&needs=input" if needs else ""),
        )
        assert counts["applied_priorities"] == list(levels)
        assert next(row for row in counts["stages"] if row["id"] == "open")["count"] == len(
            expected
        )


async def test_priority_routes_refuse_unsupported_combinations(board: Any) -> None:
    """Guard priority refusals once across listing, summary, counts and search routes."""
    call = board.request
    for endpoint, base in (
        ("", "stage_id=open&"),
        ("/summary", ""),
        ("/counts", ""),
        ("/search", "q=work&"),
    ):
        for extra, status in (
            ("priority=bad", 422),
            ("priority=5", 400),
            ("priority=1&q=work", 400),
            ("priority=1&owner=", 400),
            ("priority=1&kind=bug", 400),
        ):
            # Summary/counts use group to express Kind; listing uses kind.
            if endpoint in ("/summary", "/counts") and "kind=" in extra:
                extra = "priority=1&group=kind&value=bug"
            await call("GET", f"{endpoint}?{base}{extra}", status=status)
    await call("GET", "?priority=1", status=400)


async def test_priority_order_without_filter_keeps_read_state_pages_aligned(board: Any) -> None:
    """Guard shared listing and marker cursors when only priority ordering is requested."""
    rows = [
        await board.request("POST", title="Older urgent work", priority=1),
        await board.request("POST", title="Newer high work", priority=2),
    ]
    with board.factory.tickets._engine.begin() as connection:
        for index, row in enumerate(rows):
            connection.execute(
                sa.update(SqlProjectTicket)
                .where(
                    SqlProjectTicket.project_id == board.project,
                    SqlProjectTicket.id == row["id"],
                )
                .values(created_at=1000 + index)
            )
    after = None
    for index, expected in enumerate(rows):
        query = "?stage_id=open&order=priority&limit=1" + ("&after=" + after if after else "")
        page = await board.request("GET", query)
        response = await board.client.get(
            f"/v1/projects/{board.project}/read-state{query}", headers=AS_ALICE
        )
        assert response.status_code == 200, response.text
        reads = response.json()
        assert (
            [row["ticket_id"] for row in reads["data"]]
            == [row["id"] for row in page["data"]]
            == [expected["id"]]
        )
        assert reads["next_cursor"] == page["next_cursor"]
        after = page["next_cursor"]
        assert (after is not None) == (index == 0)


async def test_read_state_without_priority_preserves_unfiltered_pages(board: Any) -> None:
    """Guard legacy marker pages and cursor continuation when unrelated filters are present."""
    for title in ("Older work", "Newer work"):
        await board.request("POST", title=title)
    path = f"/v1/projects/{board.project}/read-state?stage_id=open&limit=1"
    ignored = (
        "needs=input",
        "needs=bad",
        "needs=",
        "needs=" + "x" * 65,
        "owner=nobody@example.com",
        "owner=nobody@example.com&owner=other@example.com",
        "owner=" + "x" * 257,
        "&".join(f"owner=person{index}@example.com" for index in range(101)),
        "kind=unmatched",
        "kind=" + "x" * 65,
        "q=" + "x" * 501,
    )
    after = None
    found = []
    while True:
        suffix = "&after=" + after if after else ""
        baseline = await board.client.get(path + suffix, headers=AS_ALICE)
        assert baseline.status_code == 200, baseline.text
        for order in ("", "&order=newest"):
            for filters in (*ignored, "&".join(ignored)):
                filtered = await board.client.get(
                    path + suffix + order + "&" + filters, headers=AS_ALICE
                )
                assert filtered.status_code == 200, filtered.text
                assert filtered.json() == baseline.json()
        found.extend(row["ticket_id"] for row in baseline.json()["data"])
        after = baseline.json()["next_cursor"]
        if after is None:
            break
    assert len(found) == 2


async def test_unfiltered_listing_and_summary_ignore_unused_parameters(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard successful legacy responses when unused filters exceed the new mode's limits."""
    observed_at = time.time()
    monkeypatch.setattr(time, "time", lambda: observed_at)
    await board.request("POST", title="Example work")
    for suffix, ignored in (
        (
            "",
            ("q=ignored", "q=" + "x" * 501, "&".join(["q=ignored"] * 101)),
        ),
        (
            "/summary",
            (
                "group=other",
                "group=" + "x" * 65,
                "kind=" + "x" * 65,
                "&".join(["group=other&kind=" + "x" * 65] * 101),
            ),
        ),
    ):
        baseline = await board.request("GET", suffix)
        for size in (1, 2):
            for filters in combinations(ignored, size):
                actual = await board.request("GET", suffix + "?" + "&".join(filters))
                assert actual == baseline


@pytest.mark.parametrize("count", [5, 6])
async def test_priority_routes_bound_raw_values(board: Any, count: int) -> None:
    """Guard the raw priority budget across routes, including duplicate-only requests."""
    query = "&".join(["priority=1"] * count)
    for path in (
        f"/v1/projects/{board.project}/tickets?stage_id=open&",
        f"/v1/projects/{board.project}/tickets/summary?",
        f"/v1/projects/{board.project}/tickets/counts?",
        f"/v1/projects/{board.project}/read-state?stage_id=open&",
    ):
        response = await board.client.get(path + query, headers=AS_ALICE)
        assert response.status_code == (200 if count == 5 else 400), response.text
        if count == 5:
            assert response.json()["applied_priorities"] == [1]
        else:
            assert response.json()["detail"] == "Select at most 5 priority values"
