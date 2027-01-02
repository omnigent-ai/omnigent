"""Lead work rules edits preserve revisions and require owner acceptance for loosenings."""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.factory.beta import work_rules_tools
from omnigent.factory.beta.store import Doc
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
from tests.server.test_factory_beta_mandates import _use_fake_clock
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


def _added_approval(base_revision: str, name: str) -> dict[str, Any]:
    """A work rules edit that adds a built-in approval, so it waits for the owner."""
    return {
        "base_revision": base_revision,
        "work_rules": {
            "format": 3,
            "kinds": [],
            "approvals": [{"id": "owner-ok", "name": name, "when": [{}]}],
        },
    }


def _publish(app: Any, project: str, proposal_id: str, payload: dict[str, Any]) -> None:
    """Save a proposal and name it its session's current one, as the Lead's tool does."""
    doc = Doc(project, "work_rules_proposal", proposal_id, payload, 0, None)
    assert work_rules_tools._publish(app.state.factory, project, doc)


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
    doc = runtime.beta.get_doc(project, "work_rules_proposal", proposal_id)
    assert doc.payload["base_revision"] == before and doc.payload["source_session_id"] == session
    response = await client.post(f"{path}/{proposal_id}/accept")
    assert response.status_code == 200, response.text
    assert await _revision(app, project) != before
    assert (await client.get(f"{path}/{proposal_id}")).json()["state"] == "accepted"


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
    restored = (await client.get(path)).json()
    assert restored["state"] == "pending" and restored["stale"] is True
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
    _publish(
        app,
        project,
        proposal_id,
        {
            "v": 1,
            "rules": {"format": 3, "kinds": [], "approvals": []},
            "base_revision": await _revision(app, project),
            "reasons": [],
            "source_session_id": "lead-session",
            "proposed_by_user_id": ALICE,
            "proposed_ns": 1,
        },
    )
    path = f"/v1/projects/{project}/factory/work-rules-proposals/{proposal_id}"
    manager = {"X-Forwarded-Email": BOB}
    assert (await client.post(path + "/accept", headers=manager)).status_code == 404
    assert runtime.beta.get_doc(project, "work_rules_proposal", proposal_id) is not None
    agent = {RUNNER_TUNNEL_TOKEN_HEADER: TOKEN}
    assert (await client.post(path + "/accept", headers=agent)).status_code == 403
    assert (await client.post(path + "/dismiss", headers=manager)).status_code == 200


@pytest.mark.parametrize("same_moment", [False, True])
@pytest.mark.parametrize("newer_first", [False, True])
@pytest.mark.asyncio
async def test_new_proposal_replaces_only_its_sessions_waiting_proposals(
    make: Any, monkeypatch: pytest.MonkeyPatch, same_moment: bool, newer_first: bool
) -> None:
    from omnigent.factory.beta.proposal_order import proposal_order

    app, client, project, session = await make("factory", opted_in=True)
    runtime = app.state.factory
    await asyncio.to_thread(_lead, app, project, session)
    cleanup = work_rules_tools._replace_proposals
    monkeypatch.setattr(work_rules_tools, "_replace_proposals", lambda *_args: None)
    if same_moment:
        # At one moment the id breaks the tie, so the later proposal gets the higher id.
        ids = iter(("1" * 32, "2" * 32))
        monkeypatch.setattr(work_rules_tools, "uuid4", lambda: SimpleNamespace(hex=next(ids)))
        monkeypatch.setattr(work_rules_tools.time, "time_ns", lambda: 1_800_000_000_000_000_000)
    revision = await _revision(app, project)
    for _ in range(2):
        error, output = await _tool(
            client, session, "work_rules_set", _added_approval(revision, "Owner approval")
        )
        assert not error, output
    # After the clock moves back, a proposal that sorts first replaces nothing and isn't kept.
    monkeypatch.setattr(work_rules_tools, "uuid4", lambda: SimpleNamespace(hex="0" * 32))
    monkeypatch.setattr(work_rules_tools.time, "time_ns", lambda: 1)
    error, output = await _tool(
        client, session, "work_rules_set", _added_approval(revision, "Owner approval")
    )
    assert error and "A later proposal from this session already exists" in output
    both = runtime.beta.list_docs(project, "work_rules_proposal").items
    assert "0" * 32 not in {doc.key for doc in both}
    newer, older = sorted(both, key=proposal_order, reverse=True)
    other_id = "b" * 32
    _publish(app, project, other_id, {**older.payload, "source_session_id": "another-session"})
    snapshot = work_rules_tools._readable_proposals(runtime, project)
    monkeypatch.setattr(work_rules_tools, "_readable_proposals", lambda *_args: list(snapshot))
    recorded = []
    real_outcome = work_rules_tools._outcome
    monkeypatch.setattr(
        work_rules_tools,
        "_outcome",
        lambda *args: (recorded.append(args[2]), real_outcome(*args))[1],
    )
    for doc in (newer, older) if newer_first else (older, newer):
        cleanup(runtime, project, doc)
    waiting = runtime.beta.list_docs(project, "work_rules_proposal").items
    assert {doc.key for doc in waiting} == {newer.key, other_id}
    assert recorded == [older.key]
    path = f"/v1/projects/{project}/factory/work-rules-proposals"
    assert (await client.get(f"{path}/{older.key}")).json()["state"] == "replaced"
    assert (await client.get(f"{path}/{newer.key}")).json()["state"] == "pending"
    assert (await client.get(f"{path}/{other_id}")).json()["state"] == "pending"
    assert await _revision(app, project) == revision


@pytest.mark.asyncio
async def test_malformed_or_unnamed_proposals_are_refused(make: Any) -> None:
    app, client, project, _ = await make("factory", opted_in=True)
    path = f"/v1/projects/{project}/factory/work-rules-proposals"
    payload = {
        "v": 1,
        "rules": {"format": 3, "kinds": [], "approvals": []},
        "reasons": [],
        "base_revision": await _revision(app, project),
        "proposed_ns": 1,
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
        _publish(app, project, proposal_id, {**malformed, "source_session_id": f"lead-{index}"})
        assert (await client.get(f"{path}/{proposal_id}")).status_code == 404
        assert (await client.post(f"{path}/{proposal_id}/accept")).status_code == 404
    # A well-formed proposal no session names, as once that record expires, stays inert.
    unnamed = "f" * 32
    assert app.state.factory.beta.put_doc(
        project, "work_rules_proposal", unnamed, {**payload, "source_session_id": "lead-session"}
    )
    assert (await client.get(f"{path}/{unnamed}")).status_code == 404
    for action in ("accept", "dismiss"):
        assert (await client.post(f"{path}/{unnamed}/{action}")).status_code == 404


@pytest.mark.asyncio
async def test_accept_preserves_other_conflict_messages(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError

    app, client, project, _ = await make("factory", opted_in=True)
    runtime = app.state.factory
    proposal_id = "a" * 32
    revision = await _revision(app, project)
    _publish(
        app,
        project,
        proposal_id,
        {
            "v": 1,
            "rules": {"format": 3, "kinds": [], "approvals": []},
            "reasons": [],
            "base_revision": revision,
            "source_session_id": "lead-session",
            "proposed_ns": 1,
        },
    )

    def refuse(*args: Any, **kwargs: Any) -> None:
        claimed = runtime.beta.get_doc(project, "work_rules_current", "lead-session")
        assert claimed.payload["waiting"] is False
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
        "Adds the approval “Owner approval” with chosen approvers: editor.",
    ]
    assert proposal["changes"] == ["Adds the approval “Owner approval”, approved by editor."]
    assert (await client.post(path + "/accept")).status_code == 200
    settings = await asyncio.to_thread(lambda: factory_settings(runtime.project(project).config))
    assert settings["work_rules"]["approvals"][0]["approvers"]["roles"] == ["editor"]


@pytest.mark.asyncio
async def test_viewer_can_read_sanitized_proposal(make: Any, db_uri: str) -> None:
    from omnigent.server.auth import LEVEL_READ

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    runtime = app.state.factory
    await asyncio.to_thread(
        lambda: SqlProjectShareProvider(db_uri).grant(
            runtime.project(project), BOB, LEVEL_READ, actor=ALICE
        )
    )
    proposal_id = "a" * 32
    _publish(
        app,
        project,
        proposal_id,
        {
            "v": 1,
            "rules": {"format": 3, "kinds": [], "approvals": []},
            "reasons": [],
            "base_revision": await _revision(app, project),
            "proposed_by_user_id": ALICE,
            "source_session_id": "lead-session",
            "proposed_ns": 1,
        },
    )
    path = f"/v1/projects/{project}/factory/work-rules-proposals"
    viewer = {"X-Forwarded-Email": BOB}
    response = await client.get(f"{path}/{proposal_id}", headers=viewer)
    assert response.status_code == 200, response.text
    assert response.json()["changes"] == []
    assert "proposed_by_user_id" not in response.json()
    assert "source_session_id" not in response.json()


async def _pending_proposal(make: Any) -> tuple[Any, Any, str, str, Any]:
    app, client, project, session = await make("factory", opted_in=True)
    runtime = app.state.factory
    await asyncio.to_thread(_lead, app, project, session)
    args = _added_approval(await _revision(app, project), "Owner approval")
    error, output = await _tool(client, session, "work_rules_set", args)
    assert not error, output
    doc = runtime.beta.list_docs(project, "work_rules_proposal").items[0]
    return app, client, project, session, doc


def _database_unavailable() -> Exception:
    from sqlalchemy.exc import OperationalError

    return OperationalError("DELETE", {}, Exception("database unavailable"))


@pytest.mark.asyncio
@pytest.mark.parametrize("resolution", ["dismiss", "replace"])
async def test_accept_loses_to_resolution_between_its_read_and_claim(
    make: Any, monkeypatch: pytest.MonkeyPatch, resolution: str
) -> None:
    app, client, project, session, doc = await _pending_proposal(make)
    runtime = app.state.factory
    before = await _revision(app, project)
    path = f"/v1/projects/{project}/factory/work-rules-proposals"
    loop = asyncio.get_running_loop()
    barrier = {"armed": True, "cleanup_fails": False}

    async def resolve_first() -> None:
        if resolution == "dismiss":
            response = await client.post(f"{path}/{doc.key}/dismiss")
            assert response.status_code == 200, response.text
            return
        # The newer proposal commits, but its cleanup of this one fails.
        barrier["cleanup_fails"] = True
        error, output = await _tool(
            client, session, "work_rules_set", _added_approval(before, "Owner check")
        )
        barrier["cleanup_fails"] = False
        assert not error, output

    def hold_first_write(name: str) -> None:
        real = getattr(runtime.beta, name)

        def write(project_id: str, kind: str, key: str, *args: Any, **kwargs: Any) -> Any:
            # Accept has read the proposal; its first write is its claim.
            if barrier["armed"] and kind.startswith("work_rules_"):
                barrier["armed"] = False
                asyncio.run_coroutine_threadsafe(resolve_first(), loop).result(timeout=10)
            elif barrier["cleanup_fails"] and name == "delete_doc" and key == doc.key:
                raise _database_unavailable()
            return real(project_id, kind, key, *args, **kwargs)

        monkeypatch.setattr(runtime.beta, name, write)

    for name in ("put_doc", "update_doc", "delete_doc"):
        hold_first_write(name)
    response = await client.post(f"{path}/{doc.key}/accept")
    assert not barrier["armed"]
    if resolution == "dismiss":
        assert response.status_code == 404, response.text
    else:
        assert response.status_code == 409, response.text
        assert "A newer proposal from the same session replaced this one" in response.text
    assert await _revision(app, project) == before
    assert (await client.get(f"{path}/{doc.key}")).json()["state"] == (
        "dismissed" if resolution == "dismiss" else "replaced"
    )
    if resolution == "replace":
        newer = runtime.beta.list_docs(project, "work_rules_proposal").items
        assert len(newer) == 1 and newer[0].key != doc.key
        assert (await client.get(f"{path}/{newer[0].key}")).json()["state"] == "pending"


@pytest.mark.asyncio
async def test_replaced_proposal_stays_unacceptable_after_failed_cleanup_and_expiry(
    make: Any, monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    app, client, project, session = await make("factory", opted_in=True)
    beta, clock = _use_fake_clock(app, db_uri)
    await asyncio.to_thread(_lead, app, project, session)
    before = await _revision(app, project)
    error, output = await _tool(
        client, session, "work_rules_set", _added_approval(before, "Owner approval")
    )
    assert not error, output
    (older,) = beta.list_docs(project, "work_rules_proposal").items
    real_delete = beta.delete_doc

    def fail_cleanup(project_id: str, kind: str, key: str) -> bool:
        if key == older.key:
            raise _database_unavailable()
        return real_delete(project_id, kind, key)

    monkeypatch.setattr(beta, "delete_doc", fail_cleanup)
    clock.now += 1
    error, output = await _tool(
        client, session, "work_rules_set", _added_approval(before, "Owner check")
    )
    assert not error, output
    monkeypatch.setattr(beta, "delete_doc", real_delete)
    stored = {doc.key for doc in beta.list_docs(project, "work_rules_proposal").items}
    assert older.key in stored and len(stored) == 2
    (newer_key,) = stored - {older.key}
    path = f"/v1/projects/{project}/factory/work-rules-proposals"
    assert (await client.get(f"{path}/{older.key}")).json()["state"] == "replaced"
    assert (await client.get(f"{path}/{newer_key}")).json()["state"] == "pending"
    assert (await client.post(f"{path}/{newer_key}/dismiss")).status_code == 200
    assert (await client.get(f"{path}/{older.key}")).json()["state"] == "replaced"
    # Past every record's time to live, nothing makes the older proposal acceptable again.
    clock.now += 401 * 86_400
    await asyncio.to_thread(beta.purge_steps()[0])
    assert (await client.get(f"{path}/{older.key}")).status_code == 404
    assert (await client.post(f"{path}/{older.key}/accept")).status_code == 404
    assert await _revision(app, project) == before


@pytest.mark.asyncio
async def test_later_proposal_stays_current_when_the_purge_and_it_overtake_a_publication(
    make: Any, monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    app, client, project, session = await make("factory", opted_in=True)
    beta, clock = _use_fake_clock(app, db_uri)
    runtime = app.state.factory
    await asyncio.to_thread(_lead, app, project, session)
    before = await _revision(app, project)
    error, output = await _tool(
        client, session, "work_rules_set", _added_approval(before, "Owner approval")
    )
    assert not error, output
    (expired,) = beta.list_docs(project, "work_rules_proposal").items
    clock.now += 91 * 86_400  # The session's row is past its time to live, not yet purged.
    shape = expired.payload
    earlier, later = (
        Doc(project, "work_rules_proposal", key * 32, {**shape, "proposed_ns": ns}, 0, None)
        for key, ns in (("a", shape["proposed_ns"] + 1), ("b", shape["proposed_ns"] + 2))
    )
    script = {"armed": True, "calls": 0, "later_published": False}

    def overtake(name: str) -> None:
        real = getattr(beta, name)

        def call(project_id: str, kind: str, key: str, *args: Any, **kwargs: Any) -> Any:
            result = real(project_id, kind, key, *args, **kwargs)
            if not script["armed"] or kind != "work_rules_current":
                return result
            script["armed"] = False
            script["calls"] += 1
            if script["calls"] == 1:
                # The purge deletes the expired row once the earlier publication has looked.
                beta.purge_steps()[0]()
            elif name == "get_doc" and result is None:
                work_rules_tools._publish(runtime, project, later)
                script["later_published"] = True
            script["armed"] = True
            return result

        monkeypatch.setattr(beta, name, call)

    for name in ("put_doc", "update_doc", "get_doc"):
        overtake(name)
    assert await asyncio.to_thread(work_rules_tools._publish, runtime, project, earlier)
    script["armed"] = False
    assert beta.get_doc(project, "work_rules_proposal", expired.key) is None
    if not script["later_published"]:
        _publish(app, project, later.key, later.payload)
    named = beta.get_doc(project, "work_rules_current", session)
    assert named is not None and named.payload["id"] == later.key
    path = f"/v1/projects/{project}/factory/work-rules-proposals"
    assert (await client.get(f"{path}/{earlier.key}")).json()["state"] == "replaced"
    assert (await client.post(f"{path}/{earlier.key}/accept")).status_code == 409
    assert await _revision(app, project) == before
    assert (await client.get(f"{path}/{later.key}")).json()["state"] == "pending"


@pytest.mark.asyncio
async def test_oversized_loosening_does_not_save_a_proposal(make: Any) -> None:
    app, client, project, session = await make("factory", opted_in=True)
    runtime = app.state.factory
    await asyncio.to_thread(_lead, app, project, session)
    before = await _revision(app, project)
    rules = {
        "format": 3,
        "kinds": [
            {"name": f"Kind {index}", "start": {"instructions": "x" * 512}} for index in range(32)
        ],
        "approvals": [{"id": "owner-ok", "name": "Owner approval", "when": [{}]}],
    }
    error, output = await _tool(
        client, session, "work_rules_set", {"base_revision": before, "work_rules": rules}
    )
    assert error and "shorten the registry or approval list" in output
    assert runtime.beta.list_docs(project, "work_rules_proposal").items == []
    assert await _revision(app, project) == before


@pytest.mark.asyncio
async def test_real_requesters_need_manager_access_to_apply_a_tightening(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runner.identity import token_bound_runner_id
    from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
    from tests.server.helpers import create_test_session
    from tests.server.test_factory_access import _shares

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    runtime = app.state.factory
    session = (await create_test_session(client))["id"]

    def bind() -> None:
        runtime.conversation_store.set_conversation_project(session, project)
        runtime.conversation_store.set_runner_id(session, token_bound_runner_id(TOKEN))
        runtime.conversation_store.set_labels(session, {_TURN_ACTOR_LABEL: BOB})
        _lead(app, project, session)

    await asyncio.to_thread(bind)
    before = await _revision(app, project)
    args = {
        "base_revision": before,
        "work_rules": {
            "format": 3,
            "kinds": [],
            "approvals": [{"name": "Extra approval", "when": [{}]}],
        },
    }
    await asyncio.to_thread(_shares, db_uri, project, LEVEL_EDIT)
    error, output = await _tool(client, session, "work_rules_set", args)
    assert error, output
    assert await _revision(app, project) == before
    await asyncio.to_thread(_shares, db_uri, project, LEVEL_MANAGE)
    update = runtime.settings.update
    revoked: list[bool] = []

    def revoke_then_update(*call_args: Any, **kwargs: Any) -> Any:
        # The grant goes after the call resolved its caller, before the locked check.
        _shares(db_uri, project, None)
        revoked.append(True)
        return update(*call_args, **kwargs)

    monkeypatch.setattr(runtime.settings, "update", revoke_then_update)
    error, output = await _tool(client, session, "work_rules_set", args)
    assert revoked and error, output
    assert await _revision(app, project) == before
    monkeypatch.setattr(runtime.settings, "update", update)
    await asyncio.to_thread(_shares, db_uri, project, LEVEL_MANAGE)
    error, output = await _tool(client, session, "work_rules_set", args)
    assert not error and json.loads(output)["applied"], output
    assert await _revision(app, project) != before
