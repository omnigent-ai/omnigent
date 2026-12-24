"""Factory routes guard rollout, settings permissions and owner-scoped reader validation."""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import string
import threading
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import yaml
from fastapi import FastAPI
from fastapi.routing import APIRoute
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlProject
from omnigent.db.envelope import FACTORY_ENVELOPE_DOMAIN, set_envelope_cipher
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import project_settings
from omnigent.factory import runtime as runtime_module
from omnigent.factory.helper_limit import MAX_CONCURRENT_HELPERS_CEILING
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.ticket_store import SqlAlchemyProjectTicketStore
from omnigent.factory.work_rules import (
    default_work_rules,
    software_template,
    work_rules_fingerprint,
)
from omnigent.planes.routes import iter_effective_routes, original_route
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ
from omnigent.server.feature_flags import FeatureFlags
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.factory_seal import (
    SEALED_SETTINGS_KEY,
    clear_opened_settings_cache,
)
from omnigent.stores.project_store.sqlalchemy_store import (
    _CONFIG_MAX_SERIALIZED_LEN,
    SqlAlchemyProjectStore,
    decode_config,
)
from tests._helpers.factory_key import factory_row_open_audit  # noqa: F401
from tests._helpers.statements import recorded_statements
from tests.server.test_factory_access import _app, _RecordingShares
from tests.server.test_factory_lifecycle import FACTORY_TABLES, _PilotOnlyFlags
from tests.server.test_project_access_provider import ALICE, BOB, _seed_session

AS_ALICE = {"X-Forwarded-Email": ALICE}
AS_BOB = {"X-Forwarded-Email": BOB}
OPT_IN = ("PUT", "/v1/projects/{project_id}/factory")
# Cleanup stays available with flags off; lifecycle tests cover its separate gate.
CLEANUP = ("POST", "/v1/projects/{project_id}/tickets:delete-all")
# Every other table a Factory route could touch while gated off.
GATED_TABLES = (*FACTORY_TABLES, "beta_factory_", "factory_seen", "files")


@pytest_asyncio.fixture
async def server(runtime_init: None, db_uri: str, tmp_path: Path) -> AsyncIterator[Any]:
    opened: list[tuple[FastAPI, httpx.AsyncClient]] = []

    async def make(
        features: str | FeatureFlags,
    ) -> tuple[httpx.AsyncClient, _RecordingShares, FastAPI]:
        app, provider = _app(db_uri, tmp_path, features)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        opened.append((app, client))
        return client, provider, app

    yield make
    for app, client in opened:
        await client.aclose()
        app.state.factory.close()


async def _project(client: httpx.AsyncClient, db_uri: str, *, opted_in: bool = True) -> str:
    name = f"Board {uuid.uuid4().hex[:8]}"
    created = await client.post(
        "/v1/projects",
        json={"name": name, "config": {"host_type": "managed"}},
        headers=AS_ALICE,
    )
    assert created.status_code == 200, created.text
    project_id = created.json()["id"]
    if opted_in:
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=ALICE, changes={"enabled": True}
        )
    return project_id


def _rules_input(document: dict[str, Any]) -> dict[str, Any]:
    """Remove response-only approval aliases before submitting an editor document."""
    if "approvals" not in document:
        return document
    return {
        **document,
        "approvals": [
            {
                key: value
                for key, value in rule.items()
                if key not in ("key", "enabled", "required")
            }
            for rule in document["approvals"]
        ],
    }


@pytest.mark.asyncio
async def test_explicit_ticket_sign_off_routes(server: Any, db_uri: str) -> None:
    """HTTP sign-offs enforce project isolation, human authority and stale-view refusal."""
    client, _provider, _app = await server("factory")
    project = await _project(client, db_uri)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project,
        actor_user_id=ALICE,
        changes={"work_rules": software_template().document()},
        expected_config='"' + work_rules_fingerprint({}) + '"',
    )
    _share(db_uri, project, LEVEL_MANAGE)
    path = f"/v1/projects/{project}/tickets"
    created = await client.post(
        path, json={"title": "Rollout", "labels": [{"key": "risk"}]}, headers=AS_ALICE
    )
    assert created.status_code == 200, created.text
    ticket = created.json()["id"]
    action = path + f"/{ticket}/sign-offs"
    read = await client.get(action, headers=AS_BOB)
    assert read.status_code == 200, read.text
    submission = {"key": "risk-ok", "snapshot": read.json()["snapshot"]}
    assert (
        await client.post(action, json=submission, headers=_from_agent(db_uri, BOB))
    ).status_code == 403
    other = await _project(client, db_uri)
    foreign = f"/v1/projects/{other}/tickets/{ticket}/sign-offs"
    assert (await client.get(foreign, headers=AS_ALICE)).status_code == 404
    assert (await client.post(foreign, json=submission, headers=AS_ALICE)).status_code == 404
    for invalid in (
        {**submission, "id": "product-ok"},
        {"snapshot": submission["snapshot"]},
    ):
        assert (await client.post(action, json=invalid, headers=AS_BOB)).status_code == 422
    for row in read.json()["approvals"]:
        assert row["key"] == row["id"] and row["enabled"] and row["required"]

    accepted = await client.post(action, json={**submission, "id": "risk-ok"}, headers=AS_BOB)
    assert accepted.status_code == 200 and accepted.json()["pending"] == []
    assert (await client.post(action, json=submission, headers=AS_BOB)).status_code == 409
    events = (await client.get(path + f"/{ticket}/events", headers=AS_ALICE)).json()["data"]
    assert events[-1]["user_id"] == BOB and events[-1]["session_id"] is None
    assert (
        events[-1]["payload"]["sign_off"]["id"]
        == events[-1]["payload"]["sign_off"]["key"]
        == "risk-ok"
    )
    assert (
        await client.post(
            action, json={"id": "owner-ok", "snapshot": submission["snapshot"]}, headers=AS_ALICE
        )
    ).status_code == 422
    owner_view = await client.get(action, headers=AS_ALICE)
    withdrawn = await client.post(
        action,
        headers=AS_ALICE,
        json={
            "key": "risk-ok",
            "withdraw": True,
            "snapshot": owner_view.json()["snapshot"],
        },
    )
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["pending"][0]["key"] == "risk-ok"
    # A downgraded reader can inspect requirements, but cannot replay an old Manager action.
    _share(db_uri, project, LEVEL_READ)
    assert (await client.post(action, json=submission, headers=AS_BOB)).status_code == 403


@pytest.mark.asyncio
async def test_owner_ticket_approvals_survive_edits_without_blocking_done(
    server: Any, db_uri: str
) -> None:
    client, _, _ = await server("factory")
    project = await _project(client, db_uri)
    _share(db_uri, project, LEVEL_MANAGE)
    root = f"/v1/projects/{project}"
    settings = root + "/factory/settings"
    opened = await _view(client, project)
    assert opened["approval_delegation"]
    assert opened["approval_label_filters"]
    rules = opened["work_rules"]
    assert not rules["kinds"] and not rules["approvals"]
    rules = opened["software_template"]
    rules["approvals"] = [
        {"name": "Legal", "when": [{"risk": True, "kinds": ["feature"], "requester": "owner"}]},
        {"name": "Editorial", "when": [{}], "ask_at": "start"},
    ]
    agent = _from_agent(db_uri, ALICE)

    async def save(headers: dict[str, str] = AS_ALICE) -> httpx.Response:
        return await client.patch(
            settings,
            headers={**headers, "If-Match": f'"{opened["work_rules_fingerprint"]}"'},
            json={"work_rules": _rules_input(rules)},
        )

    for headers in (AS_BOB, agent):
        assert (await save(headers)).status_code == 403
    saved = await save()
    assert saved.status_code == 200, saved.text
    assert (await save()).status_code == 409
    opened = saved.json()
    rules = opened["work_rules"]
    created = await client.post(
        root + "/tickets",
        headers=AS_ALICE,
        json={"title": "Launch", "labels": [{"key": "kind", "value": "feature"}, {"key": "risk"}]},
    )
    ticket = root + "/tickets/" + created.json()["id"]
    url = ticket + "/sign-offs"

    async def view() -> dict[str, Any]:
        response = await client.get(url, headers=AS_ALICE)
        assert response.status_code == 200, response.text
        return response.json()

    state = await view()
    assert [r["name"] for r in state["approvals"]] == ["Legal", "Editorial"]
    assert [r["name"] for r in state["pending"]] == ["Legal", "Editorial"]
    assert state["pending"][1]["ask_at"] == "start"
    legal = rules["approvals"][0]
    decision = {"id": legal["id"], "snapshot": state["snapshot"]}
    for headers in (AS_BOB, agent):
        assert (await client.post(url, json=decision, headers=headers)).status_code == 403
    assert (await client.post(url, json=decision, headers=AS_ALICE)).status_code == 200
    assert (await client.post(url, json=decision, headers=AS_ALICE)).status_code == 409
    manager_rules = opened["work_rules"]
    manager_rules["kinds"][0]["start"]["instructions"] = "Read the brief"
    assert (await save(AS_BOB)).status_code == 200
    assert (await save()).status_code == 409
    opened = await _view(client, project)
    assert opened["work_rules"]["approvals"] == rules["approvals"]
    rules = opened["work_rules"]
    assert rules["kinds"][0]["start"]["instructions"] == "Read the brief"
    assert (await view())["approvals"][0]["recorded"]
    legal = rules["approvals"][0]
    moved = await client.patch(
        ticket,
        headers=AS_ALICE,
        json={"title": "New launch", "remove_labels": ["risk"], "stage_id": "done"},
    )
    assert moved.status_code == 200, moved.text
    state = await view()
    assert state["approvals"][0]["recorded"] and not state["approvals"][0]["applies"]
    legal["name"] = "Counsel"
    renamed = await save()
    assert renamed.status_code == 200, renamed.text
    opened = renamed.json()
    decision.update(withdraw=True, snapshot=state["snapshot"])
    assert (await client.post(url, json=decision, headers=AS_ALICE)).status_code == 409
    state = await view()
    assert state["approvals"][0]["name"] == "Counsel"
    decision.update(snapshot=state["snapshot"])
    assert (await client.post(url, json=decision, headers=AS_BOB)).status_code == 403
    assert (await client.post(url, json=decision, headers=AS_ALICE)).status_code == 200
    assert [row["name"] for row in (await view())["approvals"]] == ["Editorial"]
    restored = await client.patch(ticket, headers=AS_ALICE, json={"add_labels": [{"key": "risk"}]})
    assert restored.status_code == 200
    assert not (await view())["approvals"][0]["recorded"]
    rules["approvals"] = []
    cleared = await save()
    assert cleared.status_code == 200
    assert (await view())["approvals"] == []
    opened = cleared.json()
    rules["approvals"] = [legal]
    assert (await save()).status_code == 400
    # Restored built-ins use their existing signer policy and audit label changes.
    risk = next(
        item for item in opened["software_template"]["approvals"] if item["id"] == "risk-ok"
    )
    rules["approvals"] = [risk]
    assert (await save()).status_code == 200
    for withdraw in (False, True):
        state = await view()
        assert bool(state["pending"]) != withdraw
        action = {"id": "risk-ok", "withdraw": withdraw, "snapshot": state["snapshot"]}
        response = await client.post(url, json=action, headers=AS_ALICE)
        assert response.status_code == 200, response.text
        events = (await client.get(ticket + "/events", headers=AS_ALICE)).json()["data"]
        payload = events[-1]["payload"]
        assert payload["sign_off"]["id"] == "risk-ok"
        assert ("risk-ok" in {label["key"] for label in payload["changes"]["labels"]}) != withdraw

    opened = await _view(client, project)
    rules = {"action": "add", "value": "Incident"}
    added = await save(AS_BOB)
    assert added.status_code == 200, added.text
    assert (await save()).status_code == 409
    opened = added.json()
    kind_id = opened["work_rules"]["kinds"][-1]["id"]
    assert kind_id.startswith("kind-") and "incident" not in kind_id
    rules = opened["work_rules"]
    assert rules["kinds"][-1]["id"] == kind_id
    rules["kinds"][-1]["name"] = "Outage"
    rules["approvals"][0]["when"] = [{"kinds": [kind_id]}]
    opened = (await save()).json()
    # An Editor can select an existing kind at filing, without reclassification rights.
    _share(db_uri, project, LEVEL_EDIT)
    filing = {"title": "Investigate outage", "labels": [{"key": "kind", "value": kind_id}]}
    filed = await client.post(root + "/tickets", headers=AS_BOB, json=filing)
    assert filed.is_success, filed.text
    path = root + "/tickets/" + filed.json()["id"]
    matched = (await client.get(path + "/sign-offs", headers=AS_BOB)).json()
    assert [rule["id"] for rule in matched["approvals"]] == ["risk-ok"]
    assert (
        await client.patch(path, headers=AS_BOB, json={"remove_labels": ["kind"]})
    ).status_code == 403
    _share(db_uri, project, LEVEL_MANAGE)
    rules = {"action": "remove", "value": kind_id}
    refused = await save()
    assert refused.status_code == 409 and risk["name"] in refused.text
    assert (await _view(client, project))["work_rules"] == opened["work_rules"]
    rules = opened["work_rules"]
    rules["approvals"][0]["when"] = [{}]
    opened = (await save()).json()
    for value in ("feature", kind_id):
        rules = {"action": "remove", "value": value}
        removed = await save(AS_BOB)
        assert removed.status_code == 200, removed.text
        opened = removed.json()
        assert all(kind["id"] != value for kind in opened["work_rules"]["kinds"])
        assert opened["work_rules"]["approvals"][0]["id"] == "risk-ok"
    _share(db_uri, project, LEVEL_EDIT)
    stale = await client.post(root + "/tickets", headers=AS_BOB, json=filing)
    assert stale.status_code == 400 and "ticket kind" in stale.text

    # A named Editor signs via the action, never through a Manager label or an agent.
    rules = opened["work_rules"]
    filters = [{"key": "draft", "exclude": True}]
    rules["approvals"][0]["when"][0]["labels"] = filters
    rules["approvals"][0]["approvers"] = {"members": [BOB]}
    assert (await save(AS_BOB)).status_code == 403
    rules["approvals"][0]["when"][0]["labels"] = [{"key": "waiting"}]
    invalid = await save()
    assert invalid.status_code == 422, invalid.text
    rules["approvals"][0]["when"][0]["labels"] = filters
    configured = await save()
    assert configured.status_code == 200, configured.text
    opened = configured.json()
    rules = opened["work_rules"]
    del rules["approvals"][0]["when"][0]["labels"]
    assert (await save()).status_code == 409
    rules["approvals"][0]["when"][0]["labels"] = []
    cleared = await save()
    assert cleared.status_code == 200, cleared.text
    opened = cleared.json()
    assert "labels" not in opened["work_rules"]["approvals"][0]["when"][0]
    state = (await client.get(url, headers=AS_BOB)).json()
    delegated = {"id": "risk-ok", "snapshot": state["snapshot"]}
    assert (
        await client.post(url, json=delegated, headers=_from_agent(db_uri, BOB))
    ).status_code == 403
    recorded = await client.post(url, json=delegated, headers=AS_BOB)
    assert recorded.status_code == 200, recorded.text
    assert recorded.json()["approvals"][0]["approved_by"] == BOB
    assert (await view())["approvals"][0]["recorded"]

    # Simulate a pre-delegation writer removing the share without rotating the revision.
    from omnigent.db.db_models import SqlProjectShare, current_workspace_id

    with Session(get_or_create_engine(db_uri)) as session, session.begin():
        share = session.get(SqlProjectShare, (current_workspace_id(), project, BOB))
        assert share
        session.delete(share)
    refreshed = await view()
    assert refreshed["membership"] == recorded.json()["membership"]
    assert not refreshed["approvals"][0]["recorded"]


def _share(db_uri: str, project_id: str, level: int) -> None:
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, BOB, level, actor=ALICE)


def _from_agent(db_uri: str, owner: str) -> dict[str, str]:
    """Headers of a verified request from an agent session *owner* owns."""
    session_id = _seed_session(db_uri, owner)
    token = f"runner-{uuid.uuid4().hex}"
    SqlAlchemyConversationStore(db_uri).set_runner_id(session_id, token_bound_runner_id(token))
    return {
        "X-Forwarded-Email": owner,
        ORCHESTRATION_SOURCE_HEADER: session_id,
        RUNNER_TUNNEL_TOKEN_HEADER: token,
    }


def _token_only(owner: str) -> dict[str, str]:
    """Headers of a runner request with no source session, as extension posts send."""
    return {"X-Forwarded-Email": owner, RUNNER_TUNNEL_TOKEN_HEADER: f"runner-{uuid.uuid4().hex}"}


def _factory_routes(app: FastAPI) -> list[tuple[str, str]]:
    """Every route Factory mounts, as ``(method, path)``."""
    return sorted(
        (method, route.path)
        for route in iter_effective_routes(app.routes)
        if isinstance(original_route(route), APIRoute)
        and original_route(route).endpoint.__module__.startswith("omnigent.factory")
        for method in route.methods
    )


def _url(path: str, project_id: str) -> str:
    path = path.replace("{project_id}", project_id)
    return re.sub(r"\{[^}]+\}", uuid.uuid4().hex, path)


def _counted(statements: list[str]) -> list[str]:
    return [statement for statement in statements if not statement.startswith("PRAGMA")]


@pytest.mark.asyncio
async def test_every_factory_route_is_dark_while_the_flag_is_off(server: Any, db_uri: str) -> None:
    """Every factory route is dark while the flag is off."""
    client, provider, app = await server("")
    assert (await client.get("/v1/info", headers=AS_ALICE)).json()["factory_available"] is False
    project_id = await _project(client, db_uri)
    routes = _factory_routes(app)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id,
        actor_user_id=ALICE,
        changes={"work_rules": default_work_rules().document()},
        expected_config='"' + work_rules_fingerprint({}) + '"',
    )
    assert OPT_IN in routes and len(routes) >= 5
    for method, path in routes:
        if (method, path) == CLEANUP:
            continue
        # Action-filter parameters must remain dark before validation or any store read.
        filters = (
            ("", "needs=you", "needs=input", "needs=input&owner=owner@example.com")
            if (
                method == "GET"
                and path.rsplit("/", 1)[-1] in ("tickets", "search", "summary", "counts")
            )
            else ("",)
        )
        for query in filters:
            with recorded_statements(db_uri) as statements:
                response = await client.request(
                    method, _url(path, project_id), params=query, json={}, headers=AS_ALICE
                )
            assert response.status_code == 404, (method, path, response.text)
            assert _counted(statements) == [], (method, path)
    assert provider.calls == []


@pytest.mark.asyncio
async def test_a_project_that_has_not_turned_factory_on_reads_only_its_own_row(
    server: Any, db_uri: str
) -> None:
    """A project that has not turned factory on reads only its own row."""
    client, provider, app = await server("factory,factory_config_templates")
    project_id = await _project(client, db_uri, opted_in=False)
    _share(db_uri, project_id, LEVEL_EDIT)
    provider.calls.clear()
    for method, path in _factory_routes(app):
        if "{project_id}" not in path or (method, path) in (OPT_IN, CLEANUP):
            continue
        for headers in (AS_ALICE, AS_BOB):
            with recorded_statements(db_uri) as statements:
                response = await client.request(
                    method, _url(path, project_id), json={}, headers=headers
                )
            assert response.status_code == 404, (method, path, response.text)
            [read] = _counted(statements)
            assert "FROM projects" in read, (method, path)
            assert not any(table in read for table in GATED_TABLES)
    assert provider.calls == []


def _actor() -> Any:
    from omnigent.factory.ticket_store import EventActor

    return EventActor(user_id=ALICE)


@pytest.mark.asyncio
async def test_shared_projects_past_the_first_page_are_reachable(
    server: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shared projects past the first page are reachable."""
    monkeypatch.setattr(runtime_module, "MAX_LEVELS_BATCH", 2)
    client, _provider, _ = await server("factory")
    shared = []
    for _ in range(3):
        project_id = await _project(client, db_uri)
        _share(db_uri, project_id, LEVEL_READ)
        shared.append(project_id)
    listing = (await client.get("/v1/projects", headers=AS_BOB)).json()
    first = [entry["id"] for entry in listing["shared_projects"]]
    assert len(first) == 2 and all(entry["shared"] for entry in listing["shared_projects"])
    cursor = listing["shared_next_cursor"]
    rest = (
        await client.get("/v1/factory/shared-projects", params={"after": cursor}, headers=AS_BOB)
    ).json()
    assert rest["next_cursor"] is None
    assert sorted(first + [entry["id"] for entry in rest["data"]]) == sorted(shared)
    # Shared listings preserve owner identity and access levels.
    assert {
        (entry["permission_level"], entry.get("owner_id"))
        for entry in listing["shared_projects"] + rest["data"]
    } == {(LEVEL_READ, ALICE)}
    # Alice owns them all, so she sees none as shared and gets no cursor.
    own = (await client.get("/v1/projects", headers=AS_ALICE)).json()
    assert "shared_next_cursor" not in own and len(own["data"]) == 3
    assert {entry.get("permission_level") for entry in listing["shared_projects"]} == {LEVEL_READ}

    # An owned project can share a name with a project shared to its owner.
    name = listing["shared_projects"][0]["name"]
    assert not any(entry["name"] == name for entry in listing["data"])
    promoted = await client.post("/v1/projects", json={"name": name}, headers=AS_BOB)
    assert promoted.status_code == 200, promoted.text
    owned_id = promoted.json()["id"]
    assert owned_id not in shared
    ordered = await client.put(
        "/v1/projects/order", json={"ordered_project_ids": [owned_id]}, headers=AS_BOB
    )
    assert ordered.status_code == 200, ordered.text
    assert ordered.json()["ordered_project_ids"] == [owned_id]

    # Server truth for Me, Others and both, including recipient isolation and revocation.
    outsider = {"X-Forwarded-Email": "other@example.test"}
    private = await client.post("/v1/projects", json={"name": "Private roadmap"}, headers=outsider)
    assert private.status_code == 200, private.text
    for revoked in (False, True):
        if revoked:
            removed = await client.delete(
                f"/v1/projects/{shared[0]}/factory/shares/{BOB}", headers=AS_ALICE
            )
            assert removed.status_code == 204, removed.text
        for headers, own_ids, shared_ids in (
            (AS_BOB, {owned_id}, set(shared[1:] if revoked else shared)),
            (outsider, {private.json()["id"]}, set()),
        ):
            projects = (await client.get("/v1/projects", headers=headers)).json()
            own_rows = projects["data"]
            shared_rows = projects["shared_projects"]
            cursor = projects.get("shared_next_cursor")
            while cursor is not None:
                page = (
                    await client.get(
                        "/v1/factory/shared-projects", params={"after": cursor}, headers=headers
                    )
                ).json()
                shared_rows += page["data"]
                cursor = page["next_cursor"]
            for rows, expected_ids in (
                (own_rows, own_ids),
                (shared_rows, shared_ids),
                (own_rows + shared_rows, own_ids | shared_ids),
            ):
                assert {row["id"] for row in rows} == expected_ids
                for row in rows:
                    assert (
                        await client.get(f"/v1/projects/{row['id']}", headers=headers)
                    ).status_code == 200
            for project in set(shared) - shared_ids:
                assert (
                    await client.get(f"/v1/projects/{project}", headers=headers)
                ).status_code == 404


@pytest.mark.asyncio
async def test_shared_project_pages_are_bounded_and_refuse_a_bad_cursor(
    server: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shared project pages are bounded and refuse a bad cursor."""
    monkeypatch.setattr(runtime_module, "SHARED_PROJECT_PAGE", 2)
    client, provider, _ = await server("factory")
    for _ in range(10):
        project_id = await _project(client, db_uri)
        _share(db_uri, project_id, LEVEL_READ)
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=ALICE, changes={"enabled": False}
        )
    provider.calls.clear()
    # Shares on projects that turned Factory off fill no page, yet each page stays bounded.
    page = (await client.get("/v1/factory/shared-projects", headers=AS_BOB)).json()
    assert page["data"] == [] and page["next_cursor"] is not None
    assert [name for name, _ in provider.calls].count("shared_with_me") == 3
    listing = (await client.get("/v1/projects", headers=AS_BOB)).json()
    assert listing["data"] == [] and listing["shared_projects"] == []
    assert "shared_next_cursor" in listing
    bad = await client.get(
        "/v1/factory/shared-projects", params={"after": "not-a-cursor"}, headers=AS_BOB
    )
    assert bad.status_code == 400, bad.text


@pytest.mark.asyncio
async def test_shares_flag_a_grantee_without_factory_and_they_still_use_it(
    server: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shares flag a grantee without factory and they still use it."""
    client, _, app = await server(_PilotOnlyFlags())
    project_id = await _project(client, db_uri)
    checked = []

    def enabled_for(user_id: str | None) -> bool:
        checked.append(user_id)
        return user_id != BOB

    monkeypatch.setattr(app.state.factory, "_enabled_for", enabled_for)
    info = (await client.get("/v1/info", headers=AS_BOB)).json()
    assert info["factory_available"] is True
    assert info["features"]["factory"] is False
    url = f"/v1/projects/{project_id}/factory/shares"
    response = await client.put(f"{url}/{BOB}", json={"level": "editor"}, headers=AS_ALICE)
    assert response.status_code == 200, response.text
    assert response.json()["factory_enabled"] is False
    assert (await client.get(url, headers=AS_ALICE)).json()["data"][0]["factory_enabled"] is False
    invalid = await client.get(url, params={"limit": 0}, headers=AS_ALICE)
    assert invalid.status_code == 422, invalid.text
    assert BOB in checked
    # The allowlist limits only who creates factories: a grantee whose own flag is off
    # still uses a shared one at their level, and the flag above only tells the owner.
    assert (
        await client.get(f"/v1/projects/{project_id}/factory", headers=AS_BOB)
    ).status_code == 200
    project_url = f"/v1/projects/{project_id}"
    ticket_url = f"{project_url}/tickets"
    created = await client.post(ticket_url, json={"title": "Shared work"}, headers=AS_BOB)
    assert created.status_code == 200, created.text
    ticket_id = created.json()["id"]
    asked = await client.patch(
        f"{ticket_url}/{ticket_id}",
        json={
            "add_labels": [{"key": "needs-human", "value": "Please confirm the expected result."}]
        },
        headers=AS_ALICE,
    )
    assert asked.status_code == 200, asked.text
    assert asked.json()["ask"]["reason"] == "question"
    assert asked.json()["ask"]["responders"] == [BOB]
    assert asked.json()["ask"]["question"] == "Please confirm the expected result."
    assert any(label["key"] == "needs-human" for label in asked.json()["labels"])
    answered = await client.post(
        f"{ticket_url}/{ticket_id}/comments",
        json={"text": "The expected result is confirmed."},
        headers=AS_BOB,
    )
    assert answered.status_code == 200, answered.text
    assert not any(label["key"] == "needs-human" for label in answered.json()["ticket"]["labels"])
    for path in (
        ticket_url,
        f"{ticket_url}/{ticket_id}",
        f"{project_url}/read-state",
        f"{project_url}/agents",
    ):
        assert (await client.get(path, headers=AS_BOB)).status_code == 200
    marked = await client.post(
        f"{ticket_url}/{ticket_id}/seen", json={"position": 0}, headers=AS_BOB
    )
    assert marked.status_code == 200, marked.text
    promoted = await client.put(f"{url}/{BOB}", json={"level": "manager"}, headers=AS_ALICE)
    assert promoted.status_code == 200
    assert (await client.get(url, headers=AS_BOB)).status_code == 200
    granted = await client.put(
        f"{url}/carol@example.com", json={"level": "viewer"}, headers=AS_BOB
    )
    assert granted.status_code == 200, granted.text
    assert (await client.delete(f"{url}/carol@example.com", headers=AS_BOB)).status_code == 204
    # Taking the owner off the allowlist hides the factory from the grantee too.
    monkeypatch.setattr(app.state.factory, "_enabled_for", lambda user_id: user_id == BOB)
    assert (
        await client.get(f"/v1/projects/{project_id}/factory", headers=AS_BOB)
    ).status_code == 404
    assert (await client.get(ticket_url, headers=AS_BOB)).status_code == 404
    monkeypatch.setattr(app.state.factory, "_enabled_for", enabled_for)
    assert (await client.delete(f"{url}/{BOB}", headers=AS_ALICE)).status_code == 204
    assert (await client.get(ticket_url, headers=AS_BOB)).status_code == 404


@pytest.mark.asyncio
async def test_ticket_number_lookup_is_project_scoped_and_permission_safe(
    server: Any, db_uri: str
) -> None:
    """Guards equal per-project numbers without turning them into a discovery path."""
    client, _, _ = await server("factory")
    first_project = await _project(client, db_uri)
    second_project = await _project(client, db_uri)
    first_url = f"/v1/projects/{first_project}/tickets"
    second_url = f"/v1/projects/{second_project}/tickets"
    first = (await client.post(first_url, json={"title": "First"}, headers=AS_ALICE)).json()
    second = (await client.post(second_url, json={"title": "Second"}, headers=AS_ALICE)).json()
    assert first["number"] == second["number"] == 1

    resolved = await client.get(f"{first_url}/numbers/T-1", headers=AS_ALICE)
    assert resolved.status_code == 200
    assert resolved.json() == {
        "id": first["id"],
        "project_id": first_project,
        "number": 1,
    }
    hidden = await client.get(f"{first_url}/numbers/T-1", headers=AS_BOB)
    assert hidden.status_code == 404

    _share(db_uri, second_project, LEVEL_READ)
    visible = await client.get(f"{second_url}/numbers/t-1", headers=AS_BOB)
    assert visible.status_code == 200 and visible.json()["id"] == second["id"]
    missing = await client.get(f"{second_url}/numbers/T-99", headers=AS_BOB)
    invalid = await client.get(f"{second_url}/numbers/T-0", headers=AS_BOB)
    oversized = await client.get(f"{second_url}/numbers/T-1000000000000000", headers=AS_BOB)
    assert missing.status_code == invalid.status_code == oversized.status_code == 404
    assert missing.json() == invalid.json() == oversized.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["complete", "overflow", "writer", "stalled"])
async def test_agent_write_guard_bounds_grant_pages_and_fails_closed(
    server: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    from omnigent.stores.project_store.access import MAX_LEVELS_BATCH, Grant, Page

    client, provider, app = await server("factory")
    project_id = await _project(client, db_uri)
    session_id = _seed_session(db_uri, ALICE)
    response = await client.patch(
        f"/v1/sessions/{session_id}", json={"project_id": project_id}, headers=AS_ALICE
    )
    assert response.status_code == 200, response.text
    session = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert session is not None
    calls = []

    def grants(project: Any, *, after: str | None, limit: int) -> Page[Grant]:
        assert project.id == project_id and limit <= MAX_LEVELS_BATCH
        calls.append(after)
        if ending == "writer" and after is not None:
            return Page([Grant(BOB, LEVEL_EDIT)])
        cursor = str(len(calls))
        if ending == "complete" and len(calls) == 2:
            return Page([Grant(BOB, LEVEL_READ)])
        if ending == "stalled" and after is not None:
            cursor = after
        # Empty pages with cursors still count toward the scan bound.
        return Page([], cursor)

    monkeypatch.setattr(runtime_module, "SHARES_INPUT_MAX_PAGES", 3 if ending == "stalled" else 2)
    monkeypatch.setattr(provider, "grants", grants)
    assert app.state.factory.shares_input(ALICE, session) is (ending != "complete")
    assert calls == [None, "1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("features,supported", [("", False), ("factory", True)])
async def test_event_paging_capability_requires_no_factory_queries(
    server: Any, db_uri: str, features: str, supported: bool
) -> None:
    client, _provider, _app = await server(features)
    with recorded_statements(db_uri) as statements:
        response = await client.get("/v1/info", headers=AS_BOB)
    assert response.status_code == 200
    assert response.json()["factory_ticket_events_newest_first"] is supported
    assert _counted(statements) == []


@pytest.mark.asyncio
async def test_end_stages_and_outcomes_round_trip_and_an_edit_leaving_them_out_keeps_them(
    server: Any, db_uri: str
) -> None:
    client, _provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    url = f"/v1/projects/{project_id}/factory/stages"
    names = [("open", "Open"), ("review", "Review"), ("merged", "Merged"), ("dropped", "Dropped")]
    plain = [{"id": stage_id, "name": name} for stage_id, name in names]
    ended = [
        *plain[:2],
        {**plain[2], "is_complete": True, "outcome": "done"},
        {**plain[3], "is_complete": True, "outcome": "cancelled"},
    ]
    moves = {"in_progress": "open", "done": "merged"}
    edited = await client.put(url, json={"stages": ended, "moves": moves}, headers=AS_ALICE)
    assert edited.status_code == 200, edited.text
    outcomes = [(stage["id"], stage["outcome"]) for stage in edited.json()["stages"]]
    assert outcomes == [
        ("open", None),
        ("review", None),
        ("merged", "done"),
        ("dropped", "cancelled"),
    ]
    # Fields left out, an older server's positional flags, or null outcomes keep them all.
    positional = [{**stage, "is_complete": stage["id"] == "dropped"} for stage in plain]
    nulls = [{**stage, "outcome": None} for stage in ended]
    for stages in (plain, positional, nulls):
        kept = await client.put(url, json={"stages": stages}, headers=AS_ALICE)
        assert kept.status_code == 200, kept.text
        assert kept.json() == edited.json()
    view = (await client.get(f"/v1/projects/{project_id}/factory", headers=AS_ALICE)).json()
    assert view["stages"] == edited.json()
    misplaced = {"stages": [*plain, {"id": "qa", "name": "QA"}]}
    refused = await client.put(url, json=misplaced, headers=AS_ALICE)
    assert refused.status_code == 400
    assert "end stages must come after every active stage" in refused.text
    # A ticket moved into an end stage reads with when it finished, and lists by it.
    tickets_url = f"/v1/projects/{project_id}/tickets"
    filed = await client.post(tickets_url, json={"title": "Ship it"}, headers=AS_ALICE)
    ticket_id = filed.json()["id"]
    assert filed.json()["completed_at"] is None
    await client.patch(
        f"{tickets_url}/{ticket_id}", json={"stage_id": "dropped"}, headers=AS_ALICE
    )
    read = (await client.get(f"{tickets_url}/{ticket_id}", headers=AS_ALICE)).json()
    assert isinstance(read["completed_at"], int)
    since = read["completed_at"]
    listed = await client.get(tickets_url, params={"completed_since": since}, headers=AS_ALICE)
    assert [(row["id"], row["completed_at"]) for row in listed.json()["data"]] == [
        (ticket_id, since)
    ]
    later = await client.get(tickets_url, params={"completed_since": since + 1}, headers=AS_ALICE)
    assert later.json()["data"] == []


@pytest.mark.asyncio
async def test_manager_shares_but_cannot_grant_to_or_revoke_the_owner(
    server: Any, db_uri: str
) -> None:
    client, _, _ = await server("factory")
    project_id = await _project(client, db_uri)
    _share(db_uri, project_id, LEVEL_MANAGE)
    url = f"/v1/projects/{project_id}/factory/shares"
    for name in ("viewer", "editor"):
        response = await client.put(
            f"{url}/carol@example.com", json={"level": name}, headers=AS_BOB
        )
        assert response.status_code == 200, response.text
    assert (await client.get(url, headers=AS_BOB)).status_code == 200
    for headers in (AS_ALICE, AS_BOB):
        for name in ("viewer", "manager"):
            response = await client.put(f"{url}/{ALICE}", json={"level": name}, headers=headers)
            assert response.status_code == 400, response.text
        assert (await client.delete(f"{url}/{ALICE}", headers=headers)).status_code == 400
    assert (await client.delete(f"{url}/carol@example.com", headers=AS_BOB)).status_code == 204


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [LEVEL_READ, LEVEL_EDIT])
async def test_viewers_and_editors_cannot_manage_shares(
    server: Any, db_uri: str, level: int
) -> None:
    client, provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    _share(db_uri, project_id, level)
    url = f"/v1/projects/{project_id}/factory/shares"
    provider.calls.clear()
    for method, path in (("GET", url), ("PUT", f"{url}/carol"), ("DELETE", f"{url}/{BOB}")):
        response = await client.request(method, path, json={"level": "viewer"}, headers=AS_BOB)
        assert response.status_code == 403, response.text
    assert all(name == "level" for name, _ in provider.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", [ALICE, BOB])
async def test_agents_cannot_manage_shares_even_for_the_owner(
    server: Any, db_uri: str, actor: str
) -> None:
    client, provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    _share(db_uri, project_id, LEVEL_MANAGE)
    url = f"/v1/projects/{project_id}/factory/shares"
    for headers in (
        _from_agent(db_uri, actor),
        _token_only(actor),
        {"X-Forwarded-Email": actor, ORCHESTRATION_SOURCE_HEADER: uuid.uuid4().hex},
    ):
        provider.calls.clear()
        for method, path in (("GET", url), ("PUT", f"{url}/carol"), ("DELETE", f"{url}/{BOB}")):
            response = await client.request(
                method, path, json={"level": "viewer"}, headers=headers
            )
            assert response.status_code == 403, response.text
        assert all(name == "level" for name, _ in provider.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["commenter", "owner", "unknown", "Viewer", ""])
async def test_unknown_share_names_are_bad_input(server: Any, db_uri: str, name: str) -> None:
    client, provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    provider.calls.clear()
    response = await client.put(
        f"/v1/projects/{project_id}/factory/shares/{BOB}", json={"level": name}, headers=AS_ALICE
    )
    assert response.status_code == 400, response.text
    assert provider.calls == []


@pytest.mark.asyncio
async def test_only_the_owner_turns_factory_on_in_person(server: Any, db_uri: str) -> None:
    client, _provider, _ = await server("factory")
    project_id = await _project(client, db_uri, opted_in=False)
    url = f"/v1/projects/{project_id}/factory"
    _share(db_uri, project_id, LEVEL_MANAGE)
    assert (await client.put(url, json={"enabled": True}, headers=AS_BOB)).status_code == 404
    for from_agent in (_from_agent(db_uri, ALICE), _token_only(ALICE)):
        refused = await client.put(url, json={"enabled": True}, headers=from_agent)
        assert refused.status_code == 403, refused.text
    assert (await client.get(url, headers=AS_ALICE)).status_code == 404

    turned_on = await client.put(url, json={"enabled": True}, headers=AS_ALICE)
    assert turned_on.status_code == 200, turned_on.text
    # The owner holds MANAGE, like a Manager, and is told apart by projects.user_id.
    assert turned_on.json()["enabled"] is True
    assert turned_on.json()["permission_level"] == LEVEL_MANAGE
    assert "board_readers" in turned_on.json()
    assert turned_on.json()["home_space_id"] is None
    lead = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, LEAD_IDENTITY_UUID)
    assert lead is not None
    managed = (await client.get(url, headers=AS_BOB)).json()
    assert managed["permission_level"] == LEVEL_MANAGE and "board_readers" not in managed
    assert "home_space_id" not in managed
    # A Manager still can't turn it off; the owner can.
    assert (await client.put(url, json={"enabled": False}, headers=AS_BOB)).status_code == 404

    turned_off = await client.put(url, json={"enabled": False}, headers=AS_ALICE)
    assert turned_off.status_code == 200 and turned_off.json()["enabled"] is False
    assert (await client.get(url, headers=AS_ALICE)).status_code == 404
    assert (await client.put(url, json={"enabled": "yes"}, headers=AS_ALICE)).status_code == 422


@pytest.mark.asyncio
async def test_factory_enable_requires_runtime_defaults_but_disable_recovers(
    server: Any,
    db_uri: str,
) -> None:
    """Enable rejects an incomplete runtime while disable remains a recovery path."""
    client, _provider, app = await server("factory")
    created = await client.post(
        "/v1/projects",
        json={"name": "Incomplete runtime", "config": {"host_id": "host_abc"}},
        headers=AS_ALICE,
    )
    assert created.status_code == 200, created.text
    project_id = created.json()["id"]
    url = f"/v1/projects/{project_id}/factory"

    refused = await client.put(url, json={"enabled": True}, headers=AS_ALICE)
    assert refused.status_code == 400, refused.text
    assert "working directory" in refused.json()["error"]["message"]

    app.state.factory.settings.update(project_id, actor_user_id=ALICE, changes={"enabled": True})
    disabled = await client.put(url, json={"enabled": False}, headers=AS_ALICE)
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["enabled"] is False
    # With Factory off, the view carries no helper limit.
    assert "max_concurrent_helpers" not in disabled.json()


@pytest.mark.asyncio
async def test_board_readers_refuse_plain_additions_but_keep_saved_readers(
    server: Any, db_uri: str
) -> None:
    """Reader saves need current access, while saved owned plain readers stay removable."""
    client, _, app = await server("factory")
    project = await _project(client, db_uri)
    reader = await _project(client, db_uri, opted_in=False)
    url = f"/v1/projects/{project}/factory/settings"
    reader_name = (await client.get(f"/v1/projects/{reader}", headers=AS_ALICE)).json()["name"]
    refused = await client.patch(url, json={"board_readers": [reader]}, headers=AS_ALICE)
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["code"] == "invalid_input"
    assert refused.json()["error"]["message"] == (
        f"{reader_name} isn't a Factory project, so it has no Lead to read this board"
    )
    settings = app.state.factory.settings
    settings.update(reader, actor_user_id=ALICE, changes={"enabled": True})
    missing = uuid.uuid4().hex
    refused = await client.patch(url, json={"board_readers": [missing]}, headers=AS_ALICE)
    assert refused.status_code == 404, refused.text
    saved = await client.patch(url, json={"board_readers": [reader]}, headers=AS_ALICE)
    assert saved.status_code == 200, saved.text
    settings.update(reader, actor_user_id=ALICE, changes={"enabled": False})
    retained = await client.patch(url, json={"board_readers": [reader]}, headers=AS_ALICE)
    assert retained.status_code == 200, retained.text
    assert retained.json()["board_readers"] == [reader]
    summaries = (await client.get("/v1/sessions/projects", headers=AS_ALICE)).json()
    markers = {item["id"]: item["factory_enabled"] for item in summaries}
    assert markers[project] is True and markers[reader] is False
    other = await client.post("/v1/projects", json={"name": "Other reader"}, headers=AS_BOB)
    assert other.status_code == 200, other.text
    shared_reader = other.json()["id"]
    settings.update(shared_reader, actor_user_id=BOB, changes={"enabled": True})
    readers = [reader, shared_reader]
    refused = await client.patch(url, json={"board_readers": readers}, headers=AS_ALICE)
    assert refused.status_code == 404, refused.text
    assert (await client.get(f"/v1/projects/{project}/factory", headers=AS_ALICE)).json()[
        "board_readers"
    ] == [reader]
    share_url = f"/v1/projects/{shared_reader}/factory/shares/{ALICE}"
    granted = await client.put(share_url, json={"level": "viewer"}, headers=AS_BOB)
    assert granted.status_code == 200, granted.text
    accepted = await client.patch(url, json={"board_readers": readers}, headers=AS_ALICE)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["board_readers"] == readers
    revoked = await client.delete(share_url, headers=AS_BOB)
    assert revoked.status_code == 204, revoked.text
    refused = await client.patch(url, json={"board_readers": readers}, headers=AS_ALICE)
    assert refused.status_code == 404, refused.text
    cleared = await client.patch(url, json={"board_readers": [reader]}, headers=AS_ALICE)
    assert cleared.status_code == 200, cleared.text
    refused = await client.patch(url, json={"board_readers": readers}, headers=AS_ALICE)
    assert refused.status_code == 404, refused.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("level", "status"),
    [(LEVEL_READ, 403), (LEVEL_EDIT, 403), (LEVEL_MANAGE, 200)],
)
async def test_the_mandate_takes_a_manager_in_person_and_board_readers_the_owner(
    server: Any, db_uri: str, level: int, status: int
) -> None:
    client, _provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    _share(db_uri, project_id, level)
    url = f"/v1/projects/{project_id}/factory/settings"
    changed = await client.patch(url, json={"mandate": "Ship weekly."}, headers=AS_BOB)
    assert changed.status_code == status, changed.text
    # The helper limit takes the same level as the mandate: a Manager, not a viewer or editor.
    limited_by_bob = await client.patch(url, json={"max_concurrent_helpers": 4}, headers=AS_BOB)
    assert limited_by_bob.status_code == status, limited_by_bob.text
    view = (await client.get(f"/v1/projects/{project_id}/factory", headers=AS_BOB)).json()
    assert view["mandate"] == ("Ship weekly." if status == 200 else "")
    assert view["permission_level"] == level and "board_readers" not in view
    assert "home_space_id" not in view
    other = await _project(client, db_uri)
    # The default stages' review stage, until the owner names another.
    assert view["review_stage"] == "review"
    # The helper limit defaults to ten until someone with the level sets it.
    assert view["max_concurrent_helpers"] == (4 if status == 200 else 10)
    for owner_only in (
        {"board_readers": [other]},
        {"review_stage": "review"},
        {"home_space_id": "overview_1"},
        {"home_space_id": None, "expected_home_space_id": "overview_1"},
    ):
        refused = await client.patch(url, json=owner_only, headers=AS_BOB)
        assert refused.status_code == 403

    for from_agent in (_from_agent(db_uri, ALICE), _token_only(ALICE)):
        refused = await client.patch(url, json={"mandate": "x"}, headers=from_agent)
        assert refused.status_code == 403, refused.text
    owned = await client.patch(url, json={"board_readers": [other]}, headers=AS_ALICE)
    assert owned.status_code == 200 and owned.json()["board_readers"] == [other]
    reviewed = await client.patch(url, json={"review_stage": "in_progress"}, headers=AS_ALICE)
    assert reviewed.status_code == 200 and reviewed.json()["review_stage"] == "in_progress"
    linked = await client.patch(url, json={"home_space_id": "overview_1"}, headers=AS_ALICE)
    assert linked.status_code == 200 and linked.json()["home_space_id"] == "overview_1"
    unlinked = await client.patch(url, json={"home_space_id": None}, headers=AS_ALICE)
    assert unlinked.status_code == 200 and unlinked.json()["home_space_id"] is None
    limited = await client.patch(url, json={"max_concurrent_helpers": 4}, headers=AS_ALICE)
    assert limited.status_code == 200 and limited.json()["max_concurrent_helpers"] == 4
    for refused_limit in (0, MAX_CONCURRENT_HELPERS_CEILING + 1):
        out_of_range = await client.patch(
            url, json={"max_concurrent_helpers": refused_limit}, headers=AS_ALICE
        )
        assert out_of_range.status_code == 400, out_of_range.text
    assert (
        await client.patch(url, json={"max_concurrent_helpers": "4"}, headers=AS_ALICE)
    ).status_code == 422
    invalid = await client.patch(url, json={"board_readers": [project_id]}, headers=AS_ALICE)
    assert invalid.status_code == 400
    invalid_space = await client.patch(url, json={"home_space_id": "Bad Space"}, headers=AS_ALICE)
    assert invalid_space.status_code == 400
    removed = await client.patch(url, json={"mandate": None}, headers=AS_ALICE)
    assert removed.status_code == 200 and removed.json()["mandate"] == ""
    assert (await client.patch(url, json={"landing": {}}, headers=AS_ALICE)).status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current_id", "target_id", "expectation", "status", "remaining_id"),
    [
        ("overview_1", None, {"expected_home_space_id": "overview_1"}, 200, None),
        ("ops_2", None, {"expected_home_space_id": "overview_1"}, 409, "ops_2"),
        (None, None, {"expected_home_space_id": "overview_1"}, 409, None),
        ("overview_1", None, {}, 200, None),
        ("ops_2", "overview_1", {"require_no_home_space": True}, 409, "ops_2"),
    ],
)
async def test_home_space_write_compares_the_expected_id(
    server: Any,
    db_uri: str,
    current_id: str | None,
    target_id: str | None,
    expectation: dict[str, str | bool | None],
    status: int,
    remaining_id: str | None,
) -> None:
    client, _provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    url = f"/v1/projects/{project_id}/factory/settings"
    linked = await client.patch(url, json={"home_space_id": current_id}, headers=AS_ALICE)
    assert linked.status_code == 200, linked.text

    unlinked = await client.patch(
        url, json={"home_space_id": target_id, **expectation}, headers=AS_ALICE
    )
    assert unlinked.status_code == status, unlinked.text
    if status == 409:
        error = unlinked.json()["error"]
        assert error["code"] == "conflict"
        assert error["message"] == "The Home space changed."
        assert error["details"] == {"home_space_id": current_id}
    else:
        assert unlinked.json()["home_space_id"] == target_id
    settings = (await client.get(f"/v1/projects/{project_id}/factory", headers=AS_ALICE)).json()
    assert settings["home_space_id"] == remaining_id


@pytest.mark.asyncio
async def test_an_editor_edits_stages_and_their_tickets_move_with_them(
    server: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    tickets = SqlAlchemyProjectTicketStore(db_uri)
    ticket = tickets.create_ticket(
        project_id, title="Review me", description="", stage_id="review", actor=_actor()
    )
    url = f"/v1/projects/{project_id}/factory/stages"
    edit = {
        "stages": [{"id": "open", "name": "Open"}, {"id": "done", "name": "Done"}],
        "moves": {"in_progress": "done", "review": "done"},
    }
    _share(db_uri, project_id, LEVEL_READ)
    assert (await client.put(url, json=edit, headers=AS_BOB)).status_code == 403
    monkeypatch.setattr(project_settings, "STAGE_EDIT_TICKET_MAX", 0)
    assert (await client.put(url, json=edit, headers=AS_ALICE)).status_code == 400
    monkeypatch.undo()
    # An agent's request must name a session it owns, bound to the runner sending it.
    spoofed = {**AS_BOB, ORCHESTRATION_SOURCE_HEADER: uuid.uuid4().hex}
    _share(db_uri, project_id, LEVEL_EDIT)
    for unverified in (spoofed, _token_only(BOB)):
        assert (await client.put(url, json=edit, headers=unverified)).status_code == 403

    from omnigent.stores.conversation_store import (
        PROJECT_IDENTITY_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
    )

    sessions = SqlAlchemyConversationStore(db_uri)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identity = identities.create_identity(project_id, actor_user_id=ALICE, name="Reviewer")
    role_id = _seed_session(db_uri, ALICE)
    sessions.set_conversation_project(role_id, project_id)
    sessions.set_labels(role_id, {PROJECT_IDENTITY_LABEL_KEY: identity.id})
    identities.set_active_session(project_id, identity.id, role_id)
    ancestor = role_id
    side_chats = []
    before = (await client.get(f"/v1/projects/{project_id}/factory", headers=AS_BOB)).json()
    for _ in range(2):
        side_chat = _from_agent(db_uri, BOB)
        side_chats.append(side_chat)
        source_id = side_chat[ORCHESTRATION_SOURCE_HEADER]
        sessions.set_labels(source_id, {SIDE_CHAT_SOURCE_LABEL_KEY: ancestor})
        refused = await client.put(url, json=edit, headers=side_chat)
        assert refused.status_code == 403, refused.text
        assert tickets.get_ticket(project_id, ticket.id) == ticket
        assert tickets.latest_event(project_id, ticket.id, "updated") is None
        assert (
            await client.get(f"/v1/projects/{project_id}/factory", headers=AS_BOB)
        ).json() == before
        ancestor = source_id

    successor_id = _seed_session(db_uri, ALICE)
    sessions.set_conversation_project(successor_id, project_id)
    sessions.set_labels(successor_id, {PROJECT_IDENTITY_LABEL_KEY: identity.id})
    assert identities.set_active_session(project_id, identity.id, successor_id)
    for side_chat in side_chats:
        refused = await client.put(url, json=edit, headers=side_chat)
        assert refused.status_code == 403, refused.text
        assert tickets.get_ticket(project_id, ticket.id) == ticket
        assert tickets.latest_event(project_id, ticket.id, "updated") is None
        assert (
            await client.get(f"/v1/projects/{project_id}/factory", headers=AS_BOB)
        ).json() == before

    # A verified agent of an Editor may edit stages, and is recorded as the actor.
    from_agent = _from_agent(db_uri, BOB)
    edited = await client.put(url, json=edit, headers=from_agent)
    assert edited.status_code == 200, edited.text
    assert [stage["id"] for stage in edited.json()["stages"]] == ["open", "done"]
    moved = tickets.get_ticket(project_id, ticket.id)
    assert moved is not None and moved.stage_id == "done"
    event = tickets.latest_event(project_id, ticket.id, "updated")
    assert event is not None and event.actor.user_id == BOB
    assert event.actor.session_id == from_agent[ORCHESTRATION_SOURCE_HEADER]
    view = (await client.get(f"/v1/projects/{project_id}/factory", headers=AS_BOB)).json()
    assert view["stages"] == edited.json()
    stranded = {"stages": [{"id": "open", "name": "Open"}], "moves": {}}
    assert (await client.put(url, json=stranded, headers=AS_ALICE)).status_code == 400
    duplicate = {"stages": [{"id": "a", "name": "A"}, {"id": "a", "name": "B"}]}
    assert (await client.put(url, json=duplicate, headers=AS_ALICE)).status_code == 400


@pytest.mark.asyncio
async def test_share_routes_apply_live_sharing_policy(server: Any, db_uri: str) -> None:
    from omnigent.server.auth import SharingMode

    client, provider, app = await server("factory")
    project_id = await _project(client, db_uri)
    url = f"/v1/projects/{project_id}/factory/shares"
    app.state.factory_sharing_mode = lambda: SharingMode.READ_ONLY
    for name, status in (("viewer", 200), ("editor", 403), ("manager", 403)):
        response = await client.put(f"{url}/{BOB}", json={"level": name}, headers=AS_ALICE)
        assert response.status_code == status, response.text
    # Managers' effective access is capped too, so they cannot write new grants.
    _share(db_uri, project_id, LEVEL_MANAGE)
    response = await client.put(f"{url}/carol", json={"level": "viewer"}, headers=AS_BOB)
    assert response.status_code == 403, response.text
    app.state.factory_sharing_mode = lambda: SharingMode.OFF
    provider.calls.clear()
    response = await client.put(f"{url}/carol", json={"level": "viewer"}, headers=AS_ALICE)
    assert response.status_code == 403, response.text
    assert provider.calls == []
    assert (await client.get("/v1/factory/shared-with-me", headers=AS_BOB)).json()["data"] == []
    # The provider deliberately keeps listing and revocation available to the owner.
    assert (await client.get(url, headers=AS_ALICE)).json()["data"][0]["user_id"] == BOB
    assert (await client.delete(f"{url}/{BOB}", headers=AS_ALICE)).status_code == 204


@pytest.mark.asyncio
async def test_work_rules_settings_keep_approval_authority(server: Any, db_uri: str) -> None:
    client, _provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    _share(db_uri, project_id, LEVEL_MANAGE)
    url = f"/v1/projects/{project_id}/factory/settings"
    project_url = f"/v1/projects/{project_id}"
    opened = await client.get(f"{project_url}/factory", headers=AS_ALICE)
    assert opened.headers["ETag"] == f'"{opened.json()["work_rules_fingerprint"]}"'
    defaults = opened.json()["work_rules"]
    assert defaults == default_work_rules().api_document()
    config = (await client.get(project_url, headers=AS_ALICE)).json()["config"]
    assert "work_rules" not in config["factory"]
    limits = opened.json()["approval_limits"]
    assert limits["ordinary"] == 20 and limits["confirmation_id"] == limits["confirmation_key"]
    rules = opened.json()["software_template"]
    for row in rules["approvals"]:
        assert row["key"] == row["id"] and row["enabled"] and row["required"]
    legacy = await client.patch(
        url, headers=AS_ALICE, json={"work_rules": {"format": 2, "kinds": [], "approvals": []}}
    )
    assert legacy.status_code == 409, legacy.text
    assert "Reload the approvals editor" in legacy.text

    headers = {"If-Match": opened.headers["ETag"]}
    compatible = {
        "id": "product-ok",
        "key": "product-ok",
        "name": "Product",
        "when": [{}],
        "enabled": True,
        "required": True,
    }
    refused = await client.patch(
        url,
        headers={**AS_ALICE, **headers},
        json={
            "work_rules": {
                "format": 3,
                "kinds": [],
                "approvals": [{**compatible, "key": "risk-ok"}],
            },
        },
    )
    assert refused.status_code == 422, refused.text
    for level in (LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE):
        _share(db_uri, project_id, level)
        refused = await client.patch(
            url, json={"work_rules": _rules_input(rules)}, headers={**AS_BOB, **headers}
        )
        assert refused.status_code == 403
    repaired = await client.patch(
        url, json={"work_rules": _rules_input(rules)}, headers={**AS_ALICE, **headers}
    )
    assert repaired.status_code == 200
    assert repaired.json()["work_rules"] == rules
    stored_config = (
        await asyncio.to_thread(
            project_settings.factory_settings, _stored_config(db_uri, project_id)
        )
    )["work_rules"]
    assert stored_config["format"] == 3
    assert all(
        not {"key", "enabled", "required"}.intersection(rule)
        for rule in stored_config["approvals"]
    )

    assert (
        await client.patch(url, json={"work_rules": defaults}, headers={**AS_ALICE, **headers})
    ).status_code == 409
    add = {"work_rules": {"action": "add", "value": "Brief"}}
    assert (await client.patch(url, json=add, headers=AS_ALICE)).status_code == 409
    added = await client.patch(
        url,
        json=add,
        headers={**AS_ALICE, "If-Match": f'"{repaired.json()["work_rules_fingerprint"]}"'},
    )
    assert added.status_code == 200, added.text
    assert added.json()["work_rules"]["kinds"][:-1] == rules["kinds"]
    add["work_rules"]["value"] = " brief "
    duplicate = await client.patch(
        url,
        json=add,
        headers={**AS_ALICE, "If-Match": f'"{added.json()["work_rules_fingerprint"]}"'},
    )
    assert duplicate.status_code == 400, duplicate.text
    kind_id = added.json()["work_rules"]["kinds"][-1]["id"]
    removed = await client.patch(
        url,
        json={"work_rules": {"action": "remove", "value": kind_id}},
        headers={**AS_ALICE, "If-Match": f'"{added.json()["work_rules_fingerprint"]}"'},
    )
    assert removed.status_code == 200, removed.text
    reused = await client.patch(
        url,
        json={"work_rules": _rules_input(added.json()["work_rules"])},
        headers={**AS_ALICE, "If-Match": f'"{removed.json()["work_rules_fingerprint"]}"'},
    )
    assert reused.status_code == 400 and "Add a ticket kind by name" in reused.text

    # A manager can import kinds in one revision without editing the owner's approvals.
    manager = {**AS_BOB, "If-Match": f'"{removed.json()["work_rules_fingerprint"]}"'}
    first = {"name": "Incident", "start": {"instructions": "Check impact first."}}
    batch = {"action": "add_kinds", "kinds": [first, {"name": " incident "}]}
    refused = await client.patch(url, json={"work_rules": batch}, headers=manager)
    assert refused.status_code == 400, refused.text
    batch["kinds"] = [first, {"name": "Report"}]
    imported = await client.patch(url, json={"work_rules": batch}, headers=manager)
    assert imported.status_code == 200, imported.text
    saved = imported.json()["work_rules"]
    assert saved["approvals"] == rules["approvals"]
    assert saved["kinds"][:-2] == rules["kinds"]
    incident, report = saved["kinds"][-2:]
    assert incident == {**first, "id": incident["id"]}
    assert report["name"] == "Report" and report["id"] != incident["id"]
    assert imported.json()["kind_slots_available"] == 32 - len(saved["kinds"])
    assert (
        await client.patch(url, json={"work_rules": batch}, headers=manager)
    ).status_code == 409


class _CountingKeyService:
    """An outside key service stand-in: counts its calls and gives each ciphertext a new nonce."""

    def __init__(self) -> None:
        self.fail_decrypt = False
        self.threads: list[int] = []
        self.reset()

    def reset(self) -> None:
        self.encrypts = 0
        self.decrypts = 0
        self.batch_sizes: list[int] = []

    def encrypt(self, plaintext: bytes) -> tuple[dict[str, str], bytes]:
        self.encrypts += 1
        nonce = os.urandom(16)
        return {"algorithm": "test-xor", "nonce": nonce.hex()}, _xor(plaintext, nonce)

    def decrypt(self, metadata: dict[str, str], ciphertext: bytes) -> bytes:
        self.decrypts += 1
        self.threads.append(threading.get_ident())
        if self.fail_decrypt:
            raise RuntimeError("key service offline")
        return _xor(ciphertext, bytes.fromhex(metadata["nonce"]))

    def decrypt_many(
        self, workspace_id: int, items: list[tuple[dict[str, str], bytes]]
    ) -> list[bytes]:
        self.batch_sizes.append(len(items))
        return [self.decrypt(metadata, ciphertext) for metadata, ciphertext in items]


def _xor(data: bytes, key: bytes) -> bytes:
    return bytes(byte ^ key[index % len(key)] for index, byte in enumerate(data))


@pytest.fixture
def key_service() -> Iterator[_CountingKeyService]:
    service = _CountingKeyService()
    set_envelope_cipher(service, domain=FACTORY_ENVELOPE_DOMAIN)
    clear_opened_settings_cache()
    yield service
    set_envelope_cipher(None, domain=FACTORY_ENVELOPE_DOMAIN)
    clear_opened_settings_cache()


async def _set_mandate(client: httpx.AsyncClient, project_id: str, mandate: str) -> None:
    saved = await client.patch(
        f"/v1/projects/{project_id}/factory/settings", json={"mandate": mandate}, headers=AS_ALICE
    )
    assert saved.status_code == 200, saved.text


async def _view(client: httpx.AsyncClient, project_id: str) -> dict[str, Any]:
    response = await client.get(f"/v1/projects/{project_id}/factory", headers=AS_ALICE)
    assert response.status_code == 200, response.text
    return response.json()


def _stored_text(db_uri: str, project_id: str) -> str | None:
    with Session(get_or_create_engine(db_uri)) as session:
        row = session.get(SqlProject, (0, project_id))
        assert row is not None
        return row.config


def _stored_config(db_uri: str, project_id: str) -> dict[str, Any]:
    """The project's config as the row holds it, before any cipher opens its Factory part."""
    with Session(get_or_create_engine(db_uri)) as session:
        row = session.get(SqlProject, (0, project_id))
        assert row is not None
        return decode_config(row.config)


@pytest.mark.asyncio
async def test_saved_factory_settings_are_sealed_with_enabled_in_plain_text(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """The row holds no plain mandate, and enabled stays readable for gates that need no key."""
    client, _provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    await _set_mandate(client, project_id, "The launch plan stays private.")
    stored = _stored_config(db_uri, project_id)["factory"]
    assert stored["enabled"] is True
    assert set(stored) == {"enabled", SEALED_SETTINGS_KEY, "sealed_length"}
    assert "launch plan" not in json.dumps(stored)
    assert (await _view(client, project_id))["mandate"] == "The launch plan stays private."


@pytest.mark.asyncio
async def test_a_warm_factory_read_makes_no_key_call(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """A cold cache opens the settings once; the next read of the same ciphertext makes no call."""
    client, _provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    await _set_mandate(client, project_id, "Ship weekly.")
    clear_opened_settings_cache()
    key_service.reset()
    cold = await _view(client, project_id)
    assert key_service.decrypts == 1
    key_service.reset()
    warm = await _view(client, project_id)
    assert warm == cold
    assert key_service.decrypts == 0 and key_service.encrypts == 0


@pytest.mark.asyncio
async def test_an_edit_on_one_replica_is_read_by_another(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """A second replica that read the old settings sees the edit, with one key call."""
    first, _provider, _ = await server("factory")
    second, _other_provider, _ = await server("factory")
    project_id = await _project(first, db_uri)
    await _set_mandate(first, project_id, "First version.")
    assert (await _view(second, project_id))["mandate"] == "First version."
    await _set_mandate(first, project_id, "Second version.")
    # Both apps share this process's cache. Clearing it leaves the second app with no
    # entry for the new ciphertext, as a separate replica would have.
    clear_opened_settings_cache()
    key_service.reset()
    assert (await _view(second, project_id))["mandate"] == "Second version."
    assert key_service.decrypts == 1


@pytest.mark.asyncio
async def test_without_a_cipher_factory_settings_are_stored_in_plain_text(
    server: Any, db_uri: str
) -> None:
    """With no cipher, the stored Factory settings are exactly the plain settings, as before."""
    client, _provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    await _set_mandate(client, project_id, "Plain mandate.")
    assert _stored_config(db_uri, project_id)["factory"] == {
        "enabled": True,
        "mandate": "Plain mandate.",
        "reviewer_choice_open": True,
    }


@pytest.mark.asyncio
async def test_plain_settings_written_before_encryption_read_back_and_seal_on_the_next_write(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """Rows written before a cipher existed still read, and the next write seals them."""
    set_envelope_cipher(None, domain=FACTORY_ENVELOPE_DOMAIN)
    client, _provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    await _set_mandate(client, project_id, "Written before encryption.")
    set_envelope_cipher(key_service, domain=FACTORY_ENVELOPE_DOMAIN)
    clear_opened_settings_cache()
    assert (await _view(client, project_id))["mandate"] == "Written before encryption."
    assert SEALED_SETTINGS_KEY not in _stored_config(db_uri, project_id)["factory"]
    await _set_mandate(client, project_id, "Sealed on the next write.")
    stored = _stored_config(db_uri, project_id)["factory"]
    assert set(stored) == {"enabled", SEALED_SETTINGS_KEY, "sealed_length"}
    assert (await _view(client, project_id))["mandate"] == "Sealed on the next write."


@pytest.mark.asyncio
async def test_a_mandate_over_the_sealed_limit_is_refused_with_its_plain_bytes(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """A mandate whose plain text fits but whose seal is over the limit says its plain size."""
    client, _provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    # Plain settings the seal does not cover, so only the mandate's seal pushes the total over.
    plain_settings = {"host_type": "managed", "model": "m" * 33_000}
    await client.patch(
        f"/v1/projects/{project_id}", json={"config": plain_settings}, headers=AS_ALICE
    )
    rng = random.Random(3)
    alphabet = string.ascii_letters + string.digits + string.punctuation
    # Random text does not compress, so its seal is larger than the plain text.
    mandate = "".join(rng.choice(alphabet) for _ in range(31_000))
    refused = await client.patch(
        f"/v1/projects/{project_id}/factory/settings", json={"mandate": mandate}, headers=AS_ALICE
    )
    assert refused.status_code == 400, refused.text
    named = re.search(r"the settings are ([\d,]+) bytes as plain text", refused.text)
    assert named is not None, refused.text
    assert len(mandate) + 33_000 <= int(named.group(1).replace(",", "")) < 65_536
    assert "over the 65,536-byte limit once encrypted. Shorten it or the stages" in refused.text
    assert (await _view(client, project_id)).get("mandate") != mandate


@pytest.mark.asyncio
async def test_a_project_config_write_is_measured_as_plain_text_beside_a_sealed_mandate(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """A default-settings write is refused when its plain config is over the limit."""
    client, _provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    # Compressible, so the sealed form stays small while the plain form is large.
    await _set_mandate(client, project_id, "a" * 30_000)
    refused = await client.patch(
        f"/v1/projects/{project_id}",
        json={"config": {"host_type": "managed", "model": "x" * 40_000}},
        headers=AS_ALICE,
    )
    assert refused.status_code == 400, refused.text
    assert "project config too large" in refused.text


@pytest.mark.asyncio
async def test_reopening_factory_settings_with_no_change_writes_nothing(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """A repeated opt-in leaves the stored config, its ciphertext and its timestamp alone."""
    client, _provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    await _set_mandate(client, project_id, "Steady.")
    before = _stored_text(db_uri, project_id)
    key_service.reset()
    again = await client.put(
        f"/v1/projects/{project_id}/factory", json={"enabled": True}, headers=AS_ALICE
    )
    assert again.status_code == 200, again.text
    assert _stored_text(db_uri, project_id) == before
    assert key_service.encrypts == 0


@pytest.mark.asyncio
async def test_an_access_check_on_a_cold_cache_needs_no_key_call(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """Sharing is decided from the plain flag and the Lead, so a key outage does not affect it."""
    client, _provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    await _set_mandate(client, project_id, "Gate check.")
    _share(db_uri, project_id, LEVEL_READ)
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    clear_opened_settings_cache()
    key_service.fail_decrypt = True
    try:
        assert SqlProjectShareProvider(db_uri).level(project, BOB) == LEVEL_READ
    finally:
        key_service.fail_decrypt = False


@pytest.mark.asyncio
async def test_a_shared_project_in_the_list_opens_no_factory_settings(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """A shared project is listed without its config, so the listing needs no key call."""
    client, _provider, _ = await server("factory")
    project_id = await _project(client, db_uri)
    await _set_mandate(client, project_id, "Listed without config.")
    _share(db_uri, project_id, LEVEL_READ)
    clear_opened_settings_cache()
    key_service.fail_decrypt = True
    try:
        listed = await client.get("/v1/projects", headers=AS_BOB)
    finally:
        key_service.fail_decrypt = False
    assert listed.status_code == 200, listed.text
    shared = [item for item in listed.json()["shared_projects"] if item["id"] == project_id]
    assert shared and shared[0]["config"] == {}


@pytest.mark.asyncio
async def test_turn_end_gate_and_usage_record_need_no_key_call(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """Turn-end and usage work runs with no principal, so it reads only plain flags."""
    client, _provider, app = await server("factory")
    project_id = await _project(client, db_uri)
    await _set_mandate(client, project_id, "Background gate check.")
    runtime = app.state.factory
    clear_opened_settings_cache()
    key_service.fail_decrypt = True
    key_service.reset()
    try:
        assert runtime.beta_open(project_id) is True
        runtime.record_usage(
            "turn.ended", project_id=project_id, user_id=ALICE, props={"status": "completed"}
        )
    finally:
        key_service.fail_decrypt = False
    assert key_service.decrypts == 0


def _write_stored_config(db_uri: str, project_id: str, config: dict[str, Any]) -> None:
    with Session(get_or_create_engine(db_uri)) as session:
        row = session.get(SqlProject, (0, project_id))
        assert row is not None
        row.config = json.dumps(config, separators=(",", ":"))
        session.commit()


@pytest.mark.asyncio
async def test_an_owner_with_factory_off_lists_without_opening_sealed_settings(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """With Factory off for the owner, the list makes no key call and still answers."""
    client, _provider, app = await server("factory")
    project_id = await _project(client, db_uri)
    await _set_mandate(client, project_id, "Retained while off.")
    app.state.factory_enabled_for = lambda _user_id: False
    clear_opened_settings_cache()
    key_service.reset()
    key_service.fail_decrypt = True
    try:
        listed = await client.get("/v1/projects", headers=AS_ALICE)
    finally:
        key_service.fail_decrypt = False
    assert listed.status_code == 200, listed.text
    item = next(entry for entry in listed.json()["data"] if entry["id"] == project_id)
    assert "mandate" not in item["config"]["factory"]
    assert key_service.decrypts == 0


@pytest.mark.asyncio
async def test_a_list_survives_one_sealed_projects_key_failure(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """A key failure on one sealed project lists that project without its Factory settings;
    a plain project and a healthy Factory project still list in full."""
    client, _provider, _app = await server("factory")
    plain = await client.post("/v1/projects", json={"name": "Plain list"}, headers=AS_ALICE)
    assert plain.status_code == 200, plain.text
    broken_id = await _project(client, db_uri)
    await _set_mandate(client, broken_id, "Broken.")
    healthy_id = await _project(client, db_uri)
    await _set_mandate(client, healthy_id, "Healthy.")
    clear_opened_settings_cache()
    # Warm only the healthy project, so the broken one misses when the key service fails.
    await _view(client, healthy_id)
    key_service.reset()
    key_service.fail_decrypt = True
    try:
        listed = await client.get("/v1/projects", headers=AS_ALICE)
    finally:
        key_service.fail_decrypt = False
    assert listed.status_code == 200, listed.text
    entries = {entry["id"]: entry for entry in listed.json()["data"]}
    assert "factory" not in entries[plain.json()["id"]]["config"]
    assert entries[broken_id]["config"]["factory"] == {"enabled": True}
    assert entries[healthy_id]["config"]["factory"]["mandate"] == "Healthy."
    assert key_service.decrypts == 1


@pytest.mark.asyncio
async def test_a_rename_of_a_sealed_project_survives_a_key_outage(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """A rename, and then opening the project, return 200 even when the sealed Factory settings
    cannot be opened, since the responses then show only the plain Factory flags."""
    client, _provider, _app = await server("factory")
    project_id = await _project(client, db_uri)
    await _set_mandate(client, project_id, "Kept through rename.")
    clear_opened_settings_cache()
    key_service.reset()
    key_service.fail_decrypt = True
    try:
        renamed = await client.patch(
            f"/v1/projects/{project_id}", json={"name": "Renamed project"}, headers=AS_ALICE
        )
        clear_opened_settings_cache()
        opened = await client.get(f"/v1/projects/{project_id}", headers=AS_ALICE)
    finally:
        key_service.fail_decrypt = False
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "Renamed project"
    assert renamed.json()["config"]["factory"] == {"enabled": True}
    assert opened.status_code == 200, opened.text
    assert opened.json()["name"] == "Renamed project"
    assert opened.json()["config"]["factory"] == {"enabled": True}
    with Session(get_or_create_engine(db_uri)) as session:
        row = session.get(SqlProject, (0, project_id))
        assert row is not None
        assert row.name == "Renamed project"


@pytest.mark.asyncio
async def test_a_factory_settings_edit_still_fails_closed_during_a_key_outage(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """A Factory settings edit cannot open the sealed settings, so it is refused and the stored
    settings stay as they were."""
    client, _provider, _app = await server("factory")
    project_id = await _project(client, db_uri)
    await _set_mandate(client, project_id, "Before outage.")
    before = _stored_text(db_uri, project_id)
    clear_opened_settings_cache()
    key_service.reset()
    key_service.fail_decrypt = True
    try:
        edited = await client.patch(
            f"/v1/projects/{project_id}/factory/settings",
            json={"mandate": "During outage."},
            headers=AS_ALICE,
        )
    finally:
        key_service.fail_decrypt = False
    assert edited.status_code == 503, edited.text
    assert _stored_text(db_uri, project_id) == before


@pytest.mark.asyncio
async def test_a_config_write_with_factory_off_keeps_sealed_settings_without_a_key_call(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """With Factory off, a defaults write keeps the sealed settings and calls no cipher."""
    client, _provider, app = await server("factory")
    project_id = await _project(client, db_uri)
    await _set_mandate(client, project_id, "Kept while off.")
    before = _stored_text(db_uri, project_id)
    app.state.factory_enabled_for = lambda _user_id: False
    clear_opened_settings_cache()
    key_service.reset()
    key_service.fail_decrypt = True
    try:
        updated = await client.patch(
            f"/v1/projects/{project_id}",
            json={"config": {"host_type": "managed", "model": "example-model"}},
            headers=AS_ALICE,
        )
    finally:
        key_service.fail_decrypt = False
    assert updated.status_code == 200, updated.text
    assert key_service.encrypts == 0 and key_service.decrypts == 0
    stored = _stored_config(db_uri, project_id)
    assert stored["model"] == "example-model"
    assert stored["factory"] == json.loads(before)["factory"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("projects", "disabled", "query", "outage", "batch_sizes"),
    # A cold page is one key call; the unpaged list opens in page-sized chunks; an outage
    # stops after its first failed call; a project with its own Factory off is not opened.
    [
        (3, 0, "?limit=50", False, [3]),
        (201, 0, "", False, [200, 1]),
        (201, 0, "", True, [200]),
        (3, 2, "?limit=50", False, [3]),
    ],
)
async def test_a_cold_project_list_opens_sealed_settings_in_page_sized_key_calls(
    server: Any,
    db_uri: str,
    key_service: _CountingKeyService,
    projects: int,
    disabled: int,
    query: str,
    outage: bool,
    batch_sizes: list[int],
) -> None:
    client, _provider, _app = await server("factory")
    mandates = {await _project(client, db_uri): f"Mandate {number}." for number in range(projects)}
    for project_id, mandate in mandates.items():
        await _set_mandate(client, project_id, mandate)
    turned_off = [await _project(client, db_uri) for _ in range(disabled)]
    for project_id in turned_off:
        await _set_mandate(client, project_id, "Kept while off.")
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=ALICE, changes={"enabled": False}
        )
    clear_opened_settings_cache()
    key_service.reset()
    key_service.fail_decrypt = outage
    listed = await client.get(f"/v1/projects{query}", headers=AS_ALICE)
    assert listed.status_code == 200, listed.text
    assert key_service.batch_sizes == batch_sizes
    factory = {item["id"]: item["config"]["factory"] for item in listed.json()["data"]}
    expected = {
        project_id: {"enabled": True}
        if outage
        else {"enabled": True, "mandate": mandate, "reviewer_choice_open": True}
        for project_id, mandate in mandates.items()
    }
    assert {project_id: factory[project_id] for project_id in mandates} == expected
    assert [factory[project_id] for project_id in turned_off] == [{"enabled": False}] * disabled
    if not outage:
        # The opened page is cached, so listing it again makes no key call.
        assert (await client.get(f"/v1/projects{query}", headers=AS_ALICE)).json() == listed.json()
        assert key_service.batch_sizes == batch_sizes


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["get", "empty_patch"])
async def test_a_cold_factory_settings_read_opens_the_seal_off_the_event_loop(
    server: Any, db_uri: str, key_service: _CountingKeyService, read: str
) -> None:
    """A cold settings read, from GET or an empty PATCH, decrypts in a worker thread, not on
    the request's event loop."""
    client, _provider, _app = await server("factory")
    project_id = await _project(client, db_uri)
    await _set_mandate(client, project_id, "Cold read.")
    clear_opened_settings_cache()
    key_service.reset()
    key_service.threads.clear()
    loop_thread = threading.get_ident()
    url = f"/v1/projects/{project_id}/factory"
    if read == "get":
        response = await client.get(url, headers=AS_ALICE)
    else:
        response = await client.patch(f"{url}/settings", json={}, headers=AS_ALICE)
    assert response.status_code == 200, response.text
    assert key_service.threads and loop_thread not in key_service.threads


@pytest.mark.asyncio
@pytest.mark.usefixtures("factory_row_open_audit")
async def test_factory_row_decrypts_run_off_the_event_loop(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    client, _provider, _app = await server("factory")
    project_id = await _project(client, db_uri, opted_in=False)
    enabled = await client.put(
        f"/v1/projects/{project_id}/factory", json={"enabled": True}, headers=AS_ALICE
    )
    assert enabled.status_code == 200, enabled.text
    loop_thread = threading.get_ident()
    key_service.threads.clear()
    identities = f"/v1/projects/{project_id}/identities"
    created_identity = await client.post(
        identities, json={"name": "Reviewer", "instructions": "Review changes."}, headers=AS_ALICE
    )
    assert created_identity.status_code == 200, created_identity.text
    assert key_service.threads and loop_thread not in key_service.threads
    identity_id = created_identity.json()["id"]
    key_service.threads.clear()
    tickets = f"/v1/projects/{project_id}/tickets"
    created_ticket = await client.post(
        tickets,
        json={"title": "Review change", "labels": [{"key": "assignee", "value": "Reviewer"}]},
        headers=AS_ALICE,
    )
    assert created_ticket.status_code == 200, created_ticket.text
    assert key_service.threads and loop_thread not in key_service.threads
    ticket = f"{tickets}/{created_ticket.json()['id']}"
    for method, url, body in (
        ("GET", ticket, None),
        ("POST", f"{ticket}/comments", {"text": "Ready for review."}),
        ("GET", identities, None),
        ("GET", f"{identities}/{identity_id}", None),
    ):
        key_service.threads.clear()
        response = await client.request(method, url, json=body, headers=AS_ALICE)
        assert response.status_code == 200, response.text
        assert key_service.threads and loop_thread not in key_service.threads, url


@pytest.mark.asyncio
async def test_a_plain_edit_beside_a_seal_is_refused_not_dropped(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """An older server's plain edit beside a seal fails the read, rather than being dropped."""
    client, _provider, _app = await server("factory")
    project_id = await _project(client, db_uri)
    await _set_mandate(client, project_id, "Sealed mandate.")
    stored = _stored_config(db_uri, project_id)
    stored["factory"]["mandate"] = "Older server edit."
    _write_stored_config(db_uri, project_id, stored)
    clear_opened_settings_cache()
    response = await client.get(f"/v1/projects/{project_id}/factory", headers=AS_ALICE)
    assert response.status_code != 200
    assert "Older server edit." not in response.text
    assert "Sealed mandate." not in response.text


@pytest.mark.asyncio
async def test_a_project_at_the_plain_cap_still_cleans_up(
    server: Any, db_uri: str, key_service: _CountingKeyService
) -> None:
    """Ticket cleanup works at the plain limit, since it only flips the Factory flag."""
    client, _provider, app = await server("factory")
    project_id = await _project(client, db_uri)
    url = f"/v1/projects/{project_id}"
    await _set_mandate(client, project_id, "a" * 30_000)

    async def opened_length() -> int:
        config = (await client.get(url, headers=AS_ALICE)).json()["config"]
        return len(json.dumps(config, separators=(",", ":")))

    await client.patch(
        url, json={"config": {"host_type": "managed", "model": "m"}}, headers=AS_ALICE
    )
    base = await opened_length()
    model = "m" * (_CONFIG_MAX_SERIALIZED_LEN - base + 1)
    filled = await client.patch(
        url, json={"config": {"host_type": "managed", "model": model}}, headers=AS_ALICE
    )
    assert filled.status_code == 200, filled.text
    assert await opened_length() == _CONFIG_MAX_SERIALIZED_LEN
    assert app.state.factory.settings.disable_for_cleanup(project_id, actor_user_id=ALICE)
    assert await opened_length() == _CONFIG_MAX_SERIALIZED_LEN + 1


@pytest.mark.asyncio
async def test_stage_condition_routes_panel_asks_and_stage_removal(
    server: Any, db_uri: str
) -> None:
    """Current stages scope the panel and routed asks, and named stages cannot be removed."""
    client, _, _ = await server("factory")
    project = await _project(client, db_uri)
    _share(db_uri, project, LEVEL_MANAGE)
    root = f"/v1/projects/{project}"
    opened = await _view(client, project)
    rules = opened["software_template"]
    rules["approvals"] = [
        rule for rule in rules["approvals"] if rule["id"] in ("approved", "product-ok", "risk-ok")
    ]
    rules["approvals"][1]["when"] = [{"stages": ["review"]}]
    saved = await client.patch(
        root + "/factory/settings",
        headers={**AS_ALICE, "If-Match": f'"{opened["work_rules_fingerprint"]}"'},
        json={"work_rules": _rules_input(rules)},
    )
    assert saved.status_code == 200, saved.text
    created = await client.post(
        root + "/tickets", headers=AS_BOB, json={"title": "Review release"}
    )
    assert created.status_code == 200, created.text
    ticket = root + "/tickets/" + created.json()["id"]
    agent = _from_agent(db_uri, ALICE)
    for stage in ("open", "review", "in_progress"):
        moved = await client.patch(
            ticket,
            headers=agent,
            json={
                "stage_id": stage,
                "add_labels": [
                    {
                        "key": "needs-human",
                        "value": f"@{BOB} please check the release"
                        if stage == "in_progress"
                        else f"Product approval {stage}",
                    }
                ],
            },
        )
        assert moved.status_code == 200, moved.text
        ask = moved.json()["ask"]
        if stage == "in_progress":
            # Source-stage Technical review stays owed in the recorded ask after the move.
            assert ask["reason"] == "approved" and set(ask["responders"]) == {ALICE, BOB}
            assert ask["deciders"] == [ALICE]
            replied = await client.post(
                ticket + "/comments",
                headers=AS_BOB,
                json={"text": "The release looks good to me."},
            )
            assert replied.status_code == 200, replied.text
            assert replied.json()["ticket"]["ask"]["reason"] == "approved"
            assert any(
                label["key"] == "needs-human" for label in replied.json()["ticket"]["labels"]
            )
            persisted = await client.get(ticket, headers=AS_ALICE)
            assert persisted.status_code == 200, persisted.text
            assert persisted.json()["ask"]["reason"] == "approved"
            assert persisted.json()["ask"]["deciders"] == [ALICE]
            unrelated = await client.patch(
                ticket,
                headers=AS_ALICE,
                json={
                    "add_labels": [{"key": "product-ok", "value": "Reconfirmed"}],
                },
            )
            assert unrelated.status_code == 200, unrelated.text
            assert unrelated.json()["ask"]["reason"] == "approved"
            risk = await client.patch(
                ticket, headers=AS_ALICE, json={"add_labels": [{"key": "risk"}]}
            )
            assert risk.status_code == 200, risk.text
            pending = await client.get(ticket + "/sign-offs", headers=AS_ALICE)
            assert pending.status_code == 200, pending.text
            given = await client.post(
                ticket + "/sign-offs",
                headers=AS_ALICE,
                json={
                    "id": "risk-ok",
                    "snapshot": pending.json()["snapshot"],
                },
            )
            assert given.status_code == 200, given.text
            retained = await client.get(ticket, headers=AS_ALICE)
            assert retained.status_code == 200, retained.text
            assert retained.json()["ask"]["reason"] == "approved"
            reviewed = await client.patch(
                ticket,
                headers=AS_ALICE,
                json={
                    "add_labels": [{"key": "approved", "value": "a" * 40}],
                },
            )
            assert reviewed.status_code == 200, reviewed.text
            assert reviewed.json()["ask"] is None

        elif stage == "review":
            assert ask["reason"] == "product-ok"
            assert set(ask["responders"]) == {ALICE, BOB}
        else:
            assert ask["reason"] == "question"
            assert ask["responders"] == [BOB]
        panel = await client.get(ticket + "/sign-offs", headers=AS_ALICE)
        assert panel.status_code == 200, panel.text
        assert {row["id"] for row in panel.json()["pending"]} == (
            {"approved", "product-ok"} if stage == "review" else set()
        )
        if stage == "review":
            signed = await client.patch(
                ticket, headers=AS_ALICE, json={"add_labels": [{"key": "product-ok"}]}
            )
            assert signed.status_code == 200, signed.text
            _share(db_uri, project, LEVEL_EDIT)
            question = await client.patch(
                ticket,
                headers=AS_ALICE,
                json={
                    "add_labels": [{"key": "needs-human", "value": "Check release wording"}],
                    "comment": f"@{BOB} is the release wording clear?",
                },
            )
            assert question.status_code == 200, question.text
            assert question.json()["ask"]["reason"] == "question"
            assert question.json()["ask"]["responders"] == [BOB]
            answered = await client.post(
                ticket + "/comments", headers=AS_BOB, json={"text": "The wording is clear."}
            )
            assert answered.status_code == 200, answered.text
            assert answered.json()["ticket"]["ask"] is None
            pending = await client.get(ticket + "/sign-offs", headers=AS_ALICE)
            assert pending.status_code == 200, pending.text
            assert {row["id"] for row in pending.json()["pending"]} == {"approved"}
            _share(db_uri, project, LEVEL_MANAGE)

    ended = [dict(stage) for stage in saved.json()["stages"]["stages"]]
    for stage in ended:
        if stage["id"] == "review":
            stage.update(is_complete=True, outcome="done")
    refused = await client.put(
        root + "/factory/stages", headers=AS_ALICE, json={"stages": ended, "moves": {}}
    )
    assert refused.status_code == 400, refused.text
    assert (
        "Remove this stage from these approvals first: Technical review, Product approval"
        in refused.text
    )
    assert (await _view(client, project))["stages"] == saved.json()["stages"]
    stages = saved.json()["stages"]
    stages["stages"] = [stage for stage in stages["stages"] if stage["id"] != "review"]
    refused = await client.put(
        root + "/factory/stages", headers=AS_ALICE, json={"stages": stages["stages"], "moves": {}}
    )
    assert refused.status_code == 400, refused.text
    assert (
        "Remove this stage from these approvals first: Technical review, Product approval"
        in refused.text
    )

    current = await _view(client, project)
    assert current["stages"] == saved.json()["stages"]
    repaired_rules = _rules_input(current["work_rules"])
    for approval in repaired_rules["approvals"]:
        for condition in approval["when"]:
            condition["stages"] = [stage for stage in condition["stages"] if stage != "review"]
    repaired = await client.patch(
        root + "/factory/settings",
        headers={**AS_ALICE, "If-Match": f'"{current["work_rules_fingerprint"]}"'},
        json={"work_rules": repaired_rules},
    )
    assert repaired.status_code == 200, repaired.text
    retried = await client.put(
        root + "/factory/stages", headers=AS_ALICE, json={"stages": stages["stages"], "moves": {}}
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["stages"] == stages["stages"]
    assert (await _view(client, project))["stages"] == retried.json()

    config = _stored_config(db_uri, project)
    current_settings = await asyncio.to_thread(project_settings.factory_settings, config)
    _write_stored_config(
        db_uri,
        project,
        {
            **config,
            "factory": {**current_settings, "work_rules": {"format": 99}},
        },
    )
    blocked = await client.get(ticket + "/sign-offs", headers=AS_ALICE)
    assert blocked.status_code == 409, blocked.text
    raised = await client.patch(
        ticket,
        headers=agent,
        json={
            "add_labels": [
                {"key": "needs-human", "value": "Approve completion with unreadable rules"}
            ]
        },
    )
    assert raised.status_code == 200, raised.text
    assert raised.json()["ask"]["reason"] == "owner-ok"
    assert raised.json()["ask"]["responders"] == [ALICE]


@pytest.mark.asyncio
async def test_config_template_round_trip(server: Any, db_uri: str) -> None:
    client, _, _ = await server("factory,factory_config_templates")
    source = await _project(client, db_uri)
    target = await _project(client, db_uri)
    mandate = "Write docs.\nCheck: café #1\n\nKeep newlines.\n"
    await _set_mandate(client, source, mandate)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    role = identities.create_identity(
        source,
        actor_user_id=ALICE,
        name="yes",
        instructions="00123",
        session_overrides={"effort": "high"},
    )
    identities.update_identity(
        source, LEAD_IDENTITY_UUID, actor_user_id=ALICE, instructions="null"
    )
    settings = await _view(client, source)
    stages = settings["stages"]["stages"]
    stages[0]["instructions"] = "false"
    edited = await client.put(
        f"/v1/projects/{source}/factory/stages",
        headers=AS_ALICE,
        json={"stages": stages, "moves": {}},
    )
    assert edited.status_code == 200, edited.text
    added = await client.patch(
        f"/v1/projects/{source}/factory/settings",
        headers={**AS_ALICE, "If-Match": f'"{settings["work_rules_fingerprint"]}"'},
        json={
            "work_rules": {
                "action": "add",
                "value": "Docs",
                "start": {"instructions": "2026-12-24"},
            }
        },
    )
    assert added.status_code == 200, added.text
    _share(db_uri, source, LEVEL_MANAGE)
    source_url = f"/v1/projects/{source}/factory/template"
    target_url = f"/v1/projects/{target}/factory/template"
    accept = {**AS_ALICE, "Accept": "application/yaml"}
    response = await client.get(source_url, headers=accept)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/yaml"
    assert 'filename="factory-template.yaml"' in response.headers["content-disposition"]
    assert "mandate: |" in response.text
    payload = response.content
    template = yaml.safe_load(payload)
    assert template["mandate"] == mandate
    assert template == (await client.get(source_url, headers=AS_ALICE)).json()
    upload = {**AS_ALICE, "Content-Type": "application/yaml"}
    assert set(template) == {"version", "mandate", "lead_charter", "roles", "kinds", "stages"}
    assert template["roles"] == [{"name": "yes", "instructions": "00123"}]
    assert all(value not in response.text for value in (source, role.id, BOB, "effort"))
    assert template["lead_charter"] == "null"
    assert template["kinds"] == [{"name": "Docs", "start": {"instructions": "2026-12-24"}}]
    assert template["stages"][0]["instructions"] == "false"
    before = _stored_text(db_uri, target)
    preview = await client.post(target_url + "/preview", headers=upload, content=payload)
    assert preview.status_code == 200, preview.text
    assert len(preview.json()["changes"]) == 5
    assert not preview.json()["conflicts"]
    assert _stored_text(db_uri, target) == before
    headers = {**upload, "If-Match": preview.json()["revision"]}
    applied = await client.put(target_url, headers=headers, content=payload)
    assert applied.status_code == 200, applied.text
    assert yaml.safe_load((await client.get(target_url, headers=accept)).content) == template
    repeat = await client.post(target_url + "/preview", headers=upload, content=payload)
    assert repeat.json()["changes"] == repeat.json()["conflicts"] == []
    saved = _stored_text(db_uri, target)
    response = await client.put(
        target_url, headers={**upload, "If-Match": repeat.json()["revision"]}, content=payload
    )
    assert response.status_code == 200
    assert _stored_text(db_uri, target) == saved


@pytest.mark.asyncio
async def test_config_template_refusals(server: Any, db_uri: str) -> None:
    client, _, _ = await server("factory,factory_config_templates")
    project = await _project(client, db_uri)
    _share(db_uri, project, LEVEL_MANAGE)
    url = f"/v1/projects/{project}/factory/template"
    template = (await client.get(url, headers=AS_ALICE)).json()
    template["mandate"] = "Proposed"
    before = _stored_text(db_uri, project)
    preview = await client.post(url + "/preview", headers=AS_ALICE, json=template)
    revision = {"If-Match": preview.json()["revision"]}
    for actor in (AS_BOB, _from_agent(db_uri, ALICE)):
        assert (await client.get(url, headers=actor)).status_code in (403, 404)
        assert (await client.post(url + "/preview", headers=actor, json=template)).status_code in (
            403,
            404,
        )
        assert (
            await client.put(url, headers={**actor, **revision}, json=template)
        ).status_code in (403, 404)
    for change in (
        {"version": 2},
        {"mandate": "Authorization: Bearer " + "x" * 40},
        {"roles": [{"name": "Lead", "instructions": ""}]},
        {"board_readers": [project]},
        {"stages": []},
        {"review_stage": "missing"},
    ):
        response = await client.post(
            url + "/preview", headers=AS_ALICE, json={**template, **change}
        )
        assert response.status_code in (400, 422), response.text
    assert (await client.put(url, headers=AS_ALICE, json=template)).status_code in (400, 422)
    assert _stored_text(db_uri, project) == before
    valid = yaml.safe_dump(template).encode()
    for malformed in (
        b"mandate: [",
        valid + b"version: 1\n",
        valid + b"---\nversion: 1\n",
        valid.replace(b"Proposed", b"!!python/object:builtins.object {}"),
        valid.replace(b"Proposed", b"&shared [*shared]"),
        valid.replace(b"Proposed", b"[" * 30 + b"]" * 30),
        valid.replace(b"Proposed", b"[a," + b"a," * 2100 + b"]"),
        valid.replace(b"roles: []", b"roles: [{name: X, name: Y, instructions: ok}]"),
        b"x" * (512 * 1024 + 1),
    ):
        refused = await client.post(url + "/preview", headers=AS_ALICE, content=malformed)
        assert refused.status_code in (400, 422), refused.text
        refused = await client.put(url, headers={**AS_ALICE, **revision}, content=malformed)
        assert refused.status_code in (400, 422), refused.text
    assert _stored_text(db_uri, project) == before
    changed = await client.put(
        url, headers={**AS_ALICE, **revision}, json={**template, "mandate": "Changed"}
    )
    assert changed.status_code == 409
    assert _stored_text(db_uri, project) == before
    await _set_mandate(client, project, "Keep me")
    conflict = await client.post(url + "/preview", headers=AS_ALICE, json=template)
    assert conflict.json()["conflicts"]
    for token in (revision["If-Match"], conflict.json()["revision"]):
        response = await client.put(url, headers={**AS_ALICE, "If-Match": token}, json=template)
        assert response.status_code == 409, response.text
    assert (await _view(client, project))["mandate"] == "Keep me"


@pytest.mark.asyncio
async def test_config_template_preserves_destination_policy(server: Any, db_uri: str) -> None:
    client, _, _ = await server("factory,factory_config_templates")
    project = await _project(client, db_uri)
    url = f"/v1/projects/{project}/factory/template"
    rules = software_template().document()
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project,
        actor_user_id=ALICE,
        changes={"work_rules": rules},
        expected_config='"' + work_rules_fingerprint({}) + '"',
    )
    _share(db_uri, project, LEVEL_MANAGE)
    before = await _view(client, project)
    template = (await client.get(url, headers=AS_ALICE)).json()
    assert "approvals" not in template
    template["kinds"].append({"name": "Support"})
    preview = await client.post(url + "/preview", headers=AS_ALICE, json=template)
    assert not preview.json()["conflicts"]
    applied = await client.put(
        url, json=template, headers={**AS_ALICE, "If-Match": preview.json()["revision"]}
    )
    assert applied.status_code == 200, applied.text
    after = await _view(client, project)
    assert after["work_rules"]["approvals"] == before["work_rules"]["approvals"]
    assert after["work_rules"]["kinds"][:-1] == before["work_rules"]["kinds"]
    assert (await client.get(url.removesuffix("/template"), headers=AS_BOB)).json()[
        "permission_level"
    ] == LEVEL_MANAGE
    template["stages"][0]["name"] = "Start"
    template["kinds"][0]["start"]["instructions"] = "Different"
    conflict = await client.post(url + "/preview", headers=AS_ALICE, json=template)
    assert len(conflict.json()["conflicts"]) == 2


@pytest.mark.asyncio
async def test_config_template_flag_blocks_all_reads(server: Any, db_uri: str) -> None:
    client, provider, _ = await server("factory")
    project = await _project(client, db_uri)
    provider.calls.clear()
    url = f"/v1/projects/{project}/factory/template"
    for method, endpoint in (("GET", url), ("POST", url + "/preview"), ("PUT", url)):
        with recorded_statements(db_uri) as statements:
            response = await client.request(method, endpoint, headers=AS_ALICE)
        assert response.status_code == 404
        assert not _counted(statements)
    assert not provider.calls


@pytest.mark.asyncio
async def test_config_template_cannot_replace_a_live_workflow(server: Any, db_uri: str) -> None:
    client, _, _ = await server("factory,factory_config_templates")
    project = await _project(client, db_uri)
    root = f"/v1/projects/{project}"
    url = root + "/factory/template"
    incoming = (await client.get(url, headers=AS_ALICE)).json()
    incoming["stages"][0]["name"] = "New"
    incoming["roles"] = [{"name": "Writer", "instructions": "Check links."}]
    preview = await client.post(url + "/preview", headers=AS_ALICE, json=incoming)
    assert preview.json()["conflicts"] == []
    created = await client.post(root + "/tickets", json={"title": "Keep me"}, headers=AS_ALICE)
    assert created.status_code == 200
    refused = await client.put(
        url, json=incoming, headers={**AS_ALICE, "If-Match": preview.json()["revision"]}
    )
    assert refused.status_code == 409
    unchanged = (await client.get(url, headers=AS_ALICE)).json()
    assert unchanged["roles"] == []
    assert unchanged["stages"][0]["name"] == "Open"


@pytest.mark.asyncio
async def test_new_factory_config_template(
    server: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _, _ = await server("factory,factory_config_templates")
    source = await _project(client, db_uri)
    await _set_mandate(client, source, "Review documentation.")
    SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        source, actor_user_id=ALICE, name="Writer", instructions="Write guides."
    )
    _share(db_uri, source, LEVEL_MANAGE)
    exported = await client.get(
        f"/v1/projects/{source}/factory/template",
        headers={**AS_ALICE, "Accept": "application/yaml"},
    )
    before = _stored_text(db_uri, source)
    path = "/v1/projects/from-template"
    preview = await client.post(path + "/preview", content=exported.content, headers=AS_BOB)
    assert preview.status_code == 200, preview.text
    assert "Add role: Writer" in preview.json()["changes"]
    data = {"name": "Imported", "template": exported.text, "config": {"host_type": "managed"}}
    headers = {**AS_BOB, "If-Match": preview.json()["revision"]}
    agent = _from_agent(db_uri, BOB)
    assert (
        await client.post(path + "/preview", content=exported.content, headers=agent)
    ).status_code == 403
    assert (await client.post(path, json=data, headers={**headers, **agent})).status_code == 403
    assert (await client.post(path, json=data, headers=AS_BOB)).status_code == 400
    assert (
        await client.post(path, json={**data, "config": {}}, headers=headers)
    ).status_code == 400
    assert (
        await client.post(
            path, json={**data, "template": exported.text + "\naccess: owner\n"}, headers=headers
        )
    ).status_code == 400
    assert (
        await client.post(path, json=data, headers={**headers, "If-Match": "stale"})
    ).status_code == 409

    # Fail after the project and Lead inserts, then reuse the name after rollback.
    def no_room(*args: Any) -> None:
        raise OmnigentError("No space", code=ErrorCode.INVALID_INPUT)

    with monkeypatch.context() as patch:
        patch.setattr("omnigent.factory.project_settings._encode_within_room", no_room)
        assert (await client.post(path, json=data, headers=headers)).status_code == 400
    created = await client.post(path, json=data, headers=headers)
    assert created.status_code == 200, created.text
    target = created.json()["id"]
    assert target != source
    assert (await client.post(path, json=data, headers=headers)).status_code == 409
    assert (
        await client.get(
            f"/v1/projects/{target}/factory/template",
            headers={**AS_BOB, "Accept": "application/yaml"},
        )
    ).text == exported.text
    assert (await client.get(f"/v1/projects/{target}/factory", headers=AS_BOB)).json()[
        "work_rules"
    ]["approvals"] == []
    assert (
        await client.get(f"/v1/projects/{target}/factory", headers=AS_ALICE)
    ).status_code == 404
    assert _stored_text(db_uri, source) == before


@pytest.mark.asyncio
async def test_new_factory_config_template_off(server: Any, db_uri: str) -> None:
    client, _, _ = await server("factory")
    for suffix in ("", "/preview"):
        with recorded_statements(db_uri) as statements:
            response = await client.post(
                "/v1/projects/from-template" + suffix, headers=AS_ALICE, content=b"bad"
            )
        assert response.status_code == 404
        assert not _counted(statements)
