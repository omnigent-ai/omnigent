"""E2E: a session PATCH answers with what a fresh GET then shows, for every caller and kind.

``PATCH /v1/sessions/{id}`` reads the session in its access check and checks its
preconditions against that row, then answers with a snapshot whose level is re-resolved on
the written row. This test pins what callers see. For each PATCH kind the web client and
agents send (rename, pin, label, archive, model, project move, nest move) and each kind of
caller (the owner, editors and viewers granted on the session, an editor granted through a
Factory project, an administrator, who needs no grant, a stranger, and an editor of a
parent session acting on its sub-agent, which has no grants of its own), the PATCH
response must equal a GET issued right after it, ``permission_level`` included. The
response must also show the change, since equal answers alone would pass a PATCH that
changed nothing. Requests the caller may not make keep their 403 or 404. A second test pins
that a PATCH checks the caller's grants live: a grant another replica changes refuses the
very next PATCH, even while this server's cached reads still show the old level.

Everything runs through a real server process in multi-user header-auth mode with the
access cache off, so every request reads its grants. No turn runs, so no LLM credentials
are needed::

    .venv/bin/python -m pytest tests/e2e/test_session_patch_response_matches_get_e2e.py -v
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx

from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.live_server import isolated_local_server
from tests._helpers.native_session import create_native_session

OWNER = "alice@example.test"
EDITOR = "bob@example.test"
VIEWER = "carol@example.test"
STRANGER = "dave@example.test"
ADMIN = "erin@example.test"
PROJECT_EDITOR = "frank@example.test"

# What the web client asks for when it reads a session back after an edit; PATCH never
# returns items.
SNAPSHOT_QUERY = {"include_items": "false", "include_usage": "false"}


def _as(user: str) -> dict[str, str]:
    return {"X-Forwarded-Email": user}


@contextmanager
def _server(tmp_path: Path) -> Iterator[httpx.Client]:
    admins = tmp_path / "admins"
    admins.write_text(f"{ADMIN}\n")
    with (
        isolated_local_server(
            tmp_path / "server",
            env={
                "OMNIGENT_LOCAL_SINGLE_USER": "0",
                "OMNIGENT_ADMIN_LIST_PATH": str(admins),
                # Read grants on every request, so no answer comes from an earlier one.
                "OMNIGENT_ACL_RESOLVE_CACHE_TTL_S": "0",
                "OMNIGENT_FEATURES": "factory",
            },
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=60) as client,
    ):
        yield client


def _new_session(client: httpx.Client, title: str, *, project_id: str | None = None) -> str:
    metadata = {"title": title}
    if project_id is not None:
        metadata["project_id"] = project_id
    created = create_native_session(
        client,
        str(client.base_url),
        harness="claude",
        metadata=metadata,
        headers=_as(OWNER),
    )
    return str(created["session_id"])


def _grant(client: httpx.Client, session_id: str, user: str, level: int) -> None:
    granted = client.put(
        f"/v1/sessions/{session_id}/permissions",
        json={"user_id": user, "level": level},
        headers=_as(OWNER),
    )
    assert granted.status_code == 200, granted.text


def _patch(
    client: httpx.Client, session_id: str, user: str, body: dict[str, Any], *, usage: bool = False
) -> httpx.Response:
    return client.patch(
        f"/v1/sessions/{session_id}",
        json=body,
        params=None if usage else {"include_usage": "false"},
        headers=_as(user),
    )


def _assert_applied(response: dict[str, Any], body: dict[str, Any]) -> None:
    for key, value in body.items():
        if key == "labels":
            shown = {name: response["labels"].get(name) for name in value}
            assert shown == value, (body, response["labels"])
        elif key == "nest_source_id":
            assert response["family"] is not None, (body, response["family"])
        elif key == "project_id":
            assert response["project_id"] == (value or None), (body, response["project_id"])
        else:
            assert response[key] == value, (body, response[key])


def _assert_answers_like_a_fresh_get(
    client: httpx.Client,
    session_id: str,
    user: str,
    body: dict[str, Any],
    *,
    level: int | None,
    usage: bool = False,
) -> dict[str, Any]:
    patched = _patch(client, session_id, user, body, usage=usage)
    assert patched.status_code == 200, f"{user} PATCH {body}: {patched.status_code} {patched.text}"
    query = dict(SNAPSHOT_QUERY, include_usage="true") if usage else SNAPSHOT_QUERY
    fresh = client.get(f"/v1/sessions/{session_id}", params=query, headers=_as(user))
    assert fresh.status_code == 200, fresh.text
    response = patched.json()
    assert response == fresh.json(), f"{user} PATCH {body} answered differently from a fresh GET"
    # Equal answers alone would also pass a PATCH that changed nothing.
    _assert_applied(response, body)
    assert response["permission_level"] == level, (user, body, response["permission_level"])
    return response


def _assert_refused(
    client: httpx.Client, session_id: str, user: str, body: dict[str, Any], status: int
) -> None:
    refused = _patch(client, session_id, user, body)
    assert refused.status_code == status, (
        f"{user} PATCH {body}: {refused.status_code} {refused.text}"
    )


def _project(client: httpx.Client, name: str) -> str:
    created = client.post(
        "/v1/projects", json={"name": name, "config": {"host_type": "managed"}}, headers=_as(OWNER)
    )
    assert created.status_code == 200, created.text
    return str(created.json()["id"])


def test_patch_answers_like_a_fresh_get_for_every_kind_and_caller(tmp_path: Path) -> None:
    with _server(tmp_path) as client:
        # The owner: every kind, the bulk-archive shape and the web client's default one.
        session = _new_session(client, "owner's session")
        sibling = _new_session(client, "nest target")
        own_project = _project(client, "Owner's project")
        for body in (
            {"title": "renamed by the owner"},
            {"labels": {"omnigent.pinned": "1"}},
            {"labels": {"t2055.tag": "v1"}},
            {"model_override": "picked-model"},
            {"project_id": own_project},
            {"project_id": ""},
        ):
            _assert_answers_like_a_fresh_get(client, session, OWNER, body, level=LEVEL_OWNER)
        _assert_answers_like_a_fresh_get(
            client, session, OWNER, {"title": "renamed with usage"}, level=LEVEL_OWNER, usage=True
        )
        _assert_answers_like_a_fresh_get(
            client, session, OWNER, {"nest_source_id": sibling}, level=LEVEL_OWNER
        )
        _assert_answers_like_a_fresh_get(
            client, session, OWNER, {"archived": True}, level=LEVEL_OWNER
        )
        _assert_answers_like_a_fresh_get(
            client, session, OWNER, {"archived": False}, level=LEVEL_OWNER, usage=True
        )

        # Collaborators granted on the session itself.
        shared = _new_session(client, "shared session")
        _grant(client, shared, EDITOR, LEVEL_EDIT)
        _grant(client, shared, VIEWER, LEVEL_READ)
        for body in (
            {"title": "renamed by an editor"},
            {"labels": {"omnigent.pinned": "1"}},
            {"labels": {"t2055.tag": "v2"}},
            {"model_override": "editor-model"},
            # The retired project label is ordinary metadata and grants no access.
            {"labels": {"omni_project": "legacy grouping"}},
        ):
            _assert_answers_like_a_fresh_get(client, shared, EDITOR, body, level=LEVEL_EDIT)
        _assert_refused(client, shared, EDITOR, {"archived": True}, 403)
        _assert_refused(client, shared, EDITOR, {"project_id": own_project}, 403)
        _assert_answers_like_a_fresh_get(
            client, shared, VIEWER, {"labels": {"omnigent.pinned": "1"}}, level=LEVEL_READ
        )
        _assert_refused(client, shared, VIEWER, {"title": "renamed by a viewer"}, 403)
        _assert_refused(client, shared, VIEWER, {"archived": True}, 403)
        for body in ({"title": "renamed by a stranger"}, {"labels": {"omnigent.pinned": "1"}}):
            _assert_refused(client, shared, STRANGER, body, 404)

        # An administrator needs no grant, so nothing about their access comes from the row.
        # Header auth has no login step; the admin list promotes them on /v1/me.
        assert client.get("/v1/me", headers=_as(ADMIN)).json()["is_admin"] is True
        admin_level = client.get(
            f"/v1/sessions/{shared}", params=SNAPSHOT_QUERY, headers=_as(ADMIN)
        ).json()["permission_level"]
        for body in (
            {"title": "renamed by an administrator"},
            {"labels": {"omnigent.pinned": "1"}},
            {"labels": {"t2055.tag": "v3"}},
            {"model_override": "admin-model"},
            {"archived": True},
            {"archived": False},
        ):
            _assert_answers_like_a_fresh_get(client, shared, ADMIN, body, level=admin_level)

        # A Factory project shared for editing confers its sessions' level.
        board = _project(client, "Shared board")
        turned_on = client.put(
            f"/v1/projects/{board}/factory", json={"enabled": True}, headers=_as(OWNER)
        )
        assert turned_on.status_code == 200, turned_on.text
        shared_project = client.put(
            f"/v1/projects/{board}/factory/shares/{PROJECT_EDITOR}",
            json={"level": "editor"},
            headers=_as(OWNER),
        )
        assert shared_project.status_code == 200, shared_project.text
        unfiled = _new_session(client, "unfiled session")
        _assert_refused(client, unfiled, PROJECT_EDITOR, {"title": "before filing"}, 404)
        # Existing sessions cannot join a Factory project; new sessions start there.
        _assert_refused(client, unfiled, OWNER, {"project_id": board}, 403)
        filed = _new_session(client, "filed session", project_id=board)
        for body in (
            {"title": "renamed through the project"},
            {"labels": {"omnigent.pinned": "1"}},
            {"labels": {"omni_project": "legacy grouping"}},
        ):
            _assert_answers_like_a_fresh_get(client, filed, PROJECT_EDITOR, body, level=LEVEL_EDIT)
        _assert_refused(client, filed, PROJECT_EDITOR, {"archived": True}, 403)

        # A sub-agent, reached through its parent's grant.
        root = create_native_session(
            client,
            str(client.base_url),
            harness="claude",
            metadata={"title": "root"},
            headers=_as(OWNER),
        )
        root_id = str(root["session_id"])
        child = client.post(
            "/v1/sessions",
            json={"agent_id": root["agent_id"], "parent_session_id": root_id},
            headers=_as(OWNER),
        )
        assert child.status_code == 201, child.text
        child_id = str(child.json()["id"])
        _grant(client, root_id, EDITOR, LEVEL_EDIT)

        # A sub-agent has no grants of its own: the editor reaches it through its parent, and
        # its snapshot carries no permission level of its own.
        _assert_answers_like_a_fresh_get(
            client, child_id, EDITOR, {"title": "child renamed by the editor"}, level=None
        )
        _assert_refused(client, child_id, STRANGER, {"title": "child renamed by a stranger"}, 404)


def test_patch_checks_grants_live_while_reads_still_show_a_cached_level(tmp_path: Path) -> None:
    with (
        isolated_local_server(
            tmp_path / "server",
            env={
                "OMNIGENT_LOCAL_SINGLE_USER": "0",
                # Reads keep answering from the access cache for the whole test.
                "OMNIGENT_ACL_RESOLVE_CACHE_TTL_S": "300",
            },
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=60) as client,
    ):
        session = _new_session(client, "changed on another replica")
        _grant(client, session, EDITOR, LEVEL_EDIT)
        # The editor's PATCH and GET leave their level in this server's access cache.
        _assert_answers_like_a_fresh_get(
            client, session, EDITOR, {"title": "renamed while an editor"}, level=LEVEL_EDIT
        )
        # Another replica writes the grant straight to the shared database, so this server's
        # cache isn't told.
        other_replica = SqlAlchemyPermissionStore(f"sqlite:///{tmp_path / 'server' / 'chat.db'}")
        other_replica.grant(EDITOR, session, LEVEL_READ)
        cached = client.get(f"/v1/sessions/{session}", params=SNAPSHOT_QUERY, headers=_as(EDITOR))
        assert cached.status_code == 200, cached.text
        assert cached.json()["permission_level"] == LEVEL_EDIT, (
            "premise: this server's reads answer from its access cache"
        )
        _assert_refused(client, session, EDITOR, {"title": "renamed after a downgrade"}, 403)
        other_replica.revoke(EDITOR, session)
        _assert_refused(client, session, EDITOR, {"labels": {"omnigent.pinned": "1"}}, 404)
