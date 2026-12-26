"""Lead work rules edits preserve revisions and require owner acceptance for loosenings."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import pytest

from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.work_rules import work_rules_fingerprint
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE
from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from tests.server.test_factory_beta import ALICE, BOB
from tests.server.test_factory_beta import make as beta_make
from tests.server.test_factory_tools_and_hooks import TOKEN, _rpc

make = beta_make


def _lead(app: Any, project: str, session: str) -> None:
    runtime = app.state.factory
    runtime.conversation_store.set_labels(
        session, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
    )
    assert runtime.identities.set_active_session(project, LEAD_IDENTITY_UUID, session)


async def _tool(
    client: Any, session: str, name: str, arguments: dict[str, Any] | None = None
) -> tuple[bool, str]:
    result = (
        await _rpc(client, session, "tools/call", {"name": name, "arguments": arguments or {}})
    ).json()["result"]
    return bool(result.get("isError")), result["content"][0]["text"]


async def _revision(app: Any, project: str) -> str:
    return await asyncio.to_thread(
        lambda: work_rules_fingerprint(factory_settings(app.state.factory.project(project).config))
    )


@pytest.mark.asyncio
async def test_lead_edits_rules_and_stale_revision_preserves_settings(make: Any) -> None:
    app, client, project, session = await make("factory", opted_in=True)
    await asyncio.to_thread(_lead, app, project, session)
    error, read = await _tool(client, session, "work_rules_get")
    assert not error
    before = json.loads(read)
    assert before["kind_slots_available"] == 32
    rules = {
        "format": 3,
        "kinds": [{"name": "Task", "start": {"instructions": "Read the plan."}}],
        "approvals": [{"name": "Risk approval", "when": [{"risk": True}]}],
    }
    arguments = {"base_revision": before["revision"], "work_rules": rules}
    error, output = await _tool(client, session, "work_rules_set", arguments)
    assert not error, output
    saved = json.loads(output)
    assert saved["applied"]
    assert saved["work_rules"]["kinds"][0]["id"].startswith("kind-")
    assert len(saved["work_rules"]["approvals"][0]["id"]) == 32
    assert saved["revision"] == await _revision(app, project)
    error, output = await _tool(client, session, "work_rules_set", arguments)
    assert error and "Work rules changed elsewhere" in output
    assert await _revision(app, project) == saved["revision"]
    rules = saved["work_rules"]
    rules["approvals"][0]["when"].append({"requester": "external"})
    error, output = await _tool(
        client,
        session,
        "work_rules_set",
        {"base_revision": saved["revision"], "work_rules": rules},
    )
    assert not error and json.loads(output)["applied"], output


@pytest.mark.asyncio
@pytest.mark.parametrize("narrow", [False, True], ids=["remove", "narrow"])
async def test_loosening_proposes_without_applying_and_owner_can_accept(
    make: Any, narrow: bool
) -> None:
    app, client, project, session = await make("factory", opted_in=True)
    runtime = app.state.factory
    await asyncio.to_thread(_lead, app, project, session)
    rules = {
        "format": 3,
        "kinds": [],
        "approvals": [{"id": "risk-ok", "name": "Risk approval", "when": [{"risk": True}]}],
    }
    await asyncio.to_thread(
        runtime.settings.update,
        project,
        actor_user_id=None,
        changes={"work_rules": rules},
        expected_config=f'"{await _revision(app, project)}"',
    )
    before = await _revision(app, project)
    if narrow:
        rules["approvals"][0]["when"][0]["requester"] = "owner"
    else:
        rules["approvals"] = []
    error, output = await _tool(
        client, session, "work_rules_set", {"base_revision": before, "work_rules": rules}
    )
    assert not error and "Nothing was applied" in output
    proposal_id = re.search(r'```factory-work-rules-proposal\n\{"id": "([a-f0-9]{32})"\}', output)[
        1
    ]
    assert await _revision(app, project) == before
    path = f"/v1/projects/{project}/factory/work-rules-proposals"
    pending = (await client.get(f"{path}/{proposal_id}")).json()
    assert pending["state"] == "pending" and pending["stale"] is False
    assert pending["reasons"] == [
        "Changes the approval “Risk approval”: removes or edits a condition."
        if narrow
        else "Removes the approval “Risk approval”."
    ]
    assert (await client.get(path, params={"limit": 1})).json()["items"][0]["id"] == proposal_id
    doc = runtime.beta.get_doc(project, "work_rules_proposal", proposal_id)
    assert doc.payload["base_revision"] == before and doc.payload["source_session_id"] == session
    response = await client.post(f"{path}/{proposal_id}/accept")
    assert response.status_code == 200, response.text
    assert await _revision(app, project) != before
    assert (await client.get(f"{path}/{proposal_id}")).json()["state"] == "accepted"
    assert (await client.get(path)).json()["items"] == []


@pytest.mark.asyncio
async def test_stale_proposal_stays_pending_and_can_be_dismissed(make: Any) -> None:
    app, client, project, session = await make("factory", opted_in=True)
    runtime = app.state.factory
    await asyncio.to_thread(_lead, app, project, session)
    rules = {
        "format": 3,
        "kinds": [],
        "approvals": [{"id": "risk-ok", "name": "Risk approval", "when": [{}]}],
    }
    await asyncio.to_thread(
        runtime.settings.update,
        project,
        actor_user_id=None,
        changes={"work_rules": rules},
        expected_config=f'"{await _revision(app, project)}"',
    )
    error, output = await _tool(
        client,
        session,
        "work_rules_set",
        {"base_revision": await _revision(app, project), "work_rules": {**rules, "approvals": []}},
    )
    assert not error, output
    proposal_id = runtime.beta.list_docs(project, "work_rules_proposal").items[0].key
    await asyncio.to_thread(
        runtime.settings.update,
        project,
        actor_user_id=None,
        changes={"work_rules": {**rules, "kinds": [{"id": "feature", "name": "Feature"}]}},
        expected_config=f'"{await _revision(app, project)}"',
    )
    before = await _revision(app, project)
    path = f"/v1/projects/{project}/factory/work-rules-proposals/{proposal_id}"
    assert (await client.get(path)).json()["stale"] is True
    response = await client.post(path + "/accept")
    assert response.status_code == 409 and "Ask the Lead to propose it again" in response.text
    assert await _revision(app, project) == before
    assert runtime.beta.get_doc(project, "work_rules_proposal", proposal_id) is not None
    assert (await client.post(path + "/dismiss")).status_code == 200
    assert (await client.get(path)).json()["state"] == "dismissed"


@pytest.mark.asyncio
async def test_non_lead_and_editor_are_refused(make: Any) -> None:
    app, client, project, session = await make("factory", opted_in=True)
    before = await _revision(app, project)
    args = {"base_revision": before, "work_rules": {"format": 3, "kinds": [], "approvals": []}}
    error, output = await _tool(client, session, "work_rules_set", args)
    assert error and "Only the project's current Lead" in output
    await asyncio.to_thread(_lead, app, project, session)
    app.state.factory.conversation_store.set_labels(
        session, {_TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)}
    )
    error, output = await _tool(client, session, "work_rules_set", args)
    assert error and "more access" in output
    assert await _revision(app, project) == before


@pytest.mark.asyncio
async def test_manager_can_dismiss_but_cannot_accept_or_act_as_an_agent(
    make: Any, db_uri: str
) -> None:
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    runtime = app.state.factory
    shares = SqlProjectShareProvider(db_uri)
    await asyncio.to_thread(
        lambda: shares.grant(runtime.project(project), BOB, LEVEL_MANAGE, actor=ALICE)
    )
    proposal_id = "a" * 32
    assert runtime.beta.put_doc(
        project,
        "work_rules_proposal",
        proposal_id,
        {
            "v": 1,
            "rules": {"format": 3, "kinds": [], "approvals": []},
            "base_revision": await _revision(app, project),
            "reasons": [],
            "source_session_id": None,
            "proposed_by_user_id": ALICE,
            "proposed_at": 1,
        },
    )
    path = f"/v1/projects/{project}/factory/work-rules-proposals/{proposal_id}"
    manager = {"X-Forwarded-Email": BOB}
    assert (await client.post(path + "/accept", headers=manager)).status_code == 404
    assert runtime.beta.get_doc(project, "work_rules_proposal", proposal_id) is not None
    agent = {RUNNER_TUNNEL_TOKEN_HEADER: TOKEN}
    assert (await client.post(path + "/accept", headers=agent)).status_code == 403
    assert (await client.post(path + "/dismiss", headers=manager)).status_code == 200


@pytest.mark.asyncio
async def test_new_proposal_replaces_only_its_sessions_waiting_proposals(make: Any) -> None:
    app, client, project, session = await make("factory", opted_in=True)
    runtime = app.state.factory
    await asyncio.to_thread(_lead, app, project, session)
    rules = {
        "format": 3,
        "kinds": [],
        "approvals": [{"id": "risk-ok", "name": "Risk approval", "when": [{}]}],
    }
    await asyncio.to_thread(
        runtime.settings.update,
        project,
        actor_user_id=None,
        changes={"work_rules": rules},
        expected_config=f'"{await _revision(app, project)}"',
    )
    revision = await _revision(app, project)
    args = {"base_revision": revision, "work_rules": {**rules, "approvals": []}}
    error, output = await _tool(client, session, "work_rules_set", args)
    assert not error, output
    first = runtime.beta.list_docs(project, "work_rules_proposal").items[0]
    other_id = "b" * 32
    assert runtime.beta.put_doc(
        project,
        "work_rules_proposal",
        other_id,
        {**first.payload, "source_session_id": "another-session"},
    )
    error, output = await _tool(client, session, "work_rules_set", args)
    assert not error, output
    waiting = runtime.beta.list_docs(project, "work_rules_proposal").items
    same_session = [doc for doc in waiting if doc.payload["source_session_id"] == session]
    assert len(same_session) == 1 and same_session[0].key != first.key
    path = f"/v1/projects/{project}/factory/work-rules-proposals"
    assert (await client.get(f"{path}/{first.key}")).json()["state"] == "replaced"
    assert (await client.get(f"{path}/{other_id}")).json()["state"] == "pending"
    assert (await client.post(f"{path}/{first.key}/accept")).status_code == 404
    assert await _revision(app, project) == revision


@pytest.mark.asyncio
async def test_malformed_proposals_are_skipped(make: Any) -> None:
    app, client, project, _ = await make("factory", opted_in=True)
    path = f"/v1/projects/{project}/factory/work-rules-proposals"
    payload = {
        "v": 1,
        "rules": {"format": 3, "kinds": [], "approvals": []},
        "reasons": [],
        "base_revision": await _revision(app, project),
    }
    broken = [
        {key: value for key, value in payload.items() if key != missing}
        for missing in ("rules", "reasons", "base_revision")
    ] + [
        {**payload, "rules": []},
        {**payload, "reasons": "Changes an approval"},
        {**payload, "reasons": [1]},
        {**payload, "base_revision": 42},
        {**payload, "v": 2},
    ]
    for index, malformed in enumerate(broken):
        proposal_id = f"{index:032x}"
        assert app.state.factory.beta.put_doc(
            project, "work_rules_proposal", proposal_id, malformed
        )
        assert (await client.get(f"{path}/{proposal_id}")).status_code == 404
        assert (await client.post(f"{path}/{proposal_id}/accept")).status_code == 404
    assert (await client.get(path)).json()["items"] == []


@pytest.mark.asyncio
async def test_accept_preserves_other_conflict_messages(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError

    app, client, project, _ = await make("factory", opted_in=True)
    runtime = app.state.factory
    proposal_id = "a" * 32
    revision = await _revision(app, project)
    assert runtime.beta.put_doc(
        project,
        "work_rules_proposal",
        proposal_id,
        {
            "v": 1,
            "rules": {"format": 3, "kinds": [], "approvals": []},
            "reasons": [],
            "base_revision": revision,
        },
    )

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise OmnigentError("Approval delegation is unavailable", code=ErrorCode.CONFLICT)

    monkeypatch.setattr(runtime.settings, "update", refuse)
    path = f"/v1/projects/{project}/factory/work-rules-proposals/{proposal_id}"
    response = await client.post(path + "/accept")
    assert response.status_code == 409
    assert "Approval delegation is unavailable" in response.text
    assert "changed after this was proposed" not in response.text
    assert (await client.get(path)).json()["state"] == "pending"


@pytest.mark.asyncio
async def test_new_signoff_authority_waits_for_owner_acceptance(make: Any) -> None:
    app, client, project, session = await make("factory", opted_in=True)
    runtime = app.state.factory
    await asyncio.to_thread(_lead, app, project, session)
    revision = await _revision(app, project)
    rules = {
        "format": 3,
        "kinds": [],
        "approvals": [
            {
                "id": "owner-ok",
                "name": "Owner approval",
                "when": [{}],
                "approvers": {"roles": ["editor"]},
            }
        ],
    }
    error, output = await _tool(
        client, session, "work_rules_set", {"base_revision": revision, "work_rules": rules}
    )
    assert not error and "Nothing was applied" in output
    assert await _revision(app, project) == revision
    proposal_id = runtime.beta.list_docs(project, "work_rules_proposal").items[0].key
    path = f"/v1/projects/{project}/factory/work-rules-proposals/{proposal_id}"
    proposal = (await client.get(path)).json()
    assert proposal["reasons"] == [
        "Adds the built-in approval “Owner approval”.",
        "Adds the approval “Owner approval” with chosen approvers.",
    ]
    assert proposal["changes"] == ["Adds the approval “Owner approval”."]
    assert (await client.post(path + "/accept")).status_code == 200
    settings = await asyncio.to_thread(lambda: factory_settings(runtime.project(project).config))
    assert settings["work_rules"]["approvals"][0]["approvers"]["roles"] == ["editor"]


@pytest.mark.asyncio
async def test_viewer_can_read_sanitized_proposal_but_cannot_list_proposers(
    make: Any, db_uri: str
) -> None:
    from omnigent.server.auth import LEVEL_READ

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    runtime = app.state.factory
    await asyncio.to_thread(
        lambda: SqlProjectShareProvider(db_uri).grant(
            runtime.project(project), BOB, LEVEL_READ, actor=ALICE
        )
    )
    proposal_id = "a" * 32
    assert runtime.beta.put_doc(
        project,
        "work_rules_proposal",
        proposal_id,
        {
            "v": 1,
            "rules": {"format": 3, "kinds": [], "approvals": []},
            "reasons": [],
            "base_revision": await _revision(app, project),
            "proposed_by_user_id": ALICE,
            "source_session_id": "lead-session",
        },
    )
    path = f"/v1/projects/{project}/factory/work-rules-proposals"
    viewer = {"X-Forwarded-Email": BOB}
    assert (await client.get(path, headers=viewer)).status_code == 403
    response = await client.get(f"{path}/{proposal_id}", headers=viewer)
    assert response.status_code == 200, response.text
    assert response.json()["changes"] == []
    assert "proposed_by_user_id" not in response.json()
    assert "source_session_id" not in response.json()
