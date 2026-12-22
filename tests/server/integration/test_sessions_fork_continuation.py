"""``POST /v1/sessions/{id}/fork`` with ``continuation``: sharing and the history cap.

A terminal rewind forks the session with ``continuation`` set, so the fork is
shared as the source is and a history too long to copy is refused outright.
"""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from omnigent.server.auth import LEVEL_READ, RESERVED_USER_PUBLIC
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.server.routes.sessions import routes_core
from omnigent.server.sharing_settings import DefaultPublicSessions, SharingMode
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.helpers import all_session_ids
from tests.server.integration._session_continuation import (
    _OWNER,
    _READER,
    _STRANGER,
    bind_to_host,
    create_placed_session,
)

pytestmark = pytest.mark.asyncio

_OWNER_HEADERS = {"X-Forwarded-Email": _OWNER}
_READER_HEADERS = {"X-Forwarded-Email": _READER}
_STRANGER_HEADERS = {"X-Forwarded-Email": _STRANGER}


@pytest.fixture(autouse=True)
def _continuation_feature_on(auth_app: FastAPI) -> None:
    """Every test but the gate's own runs with the feature on, as a deployment enables it."""
    auth_app.state.feature_flags = resolve_feature_flags(
        {FEATURES_ENV_VAR: "terminal_rewind_continuation"}
    )


async def _source(
    auth_client: httpx.AsyncClient, db_uri: str, *, turns: int = 2
) -> tuple[str, SqlAlchemyConversationStore]:
    store = SqlAlchemyConversationStore(db_uri)
    session_id = await create_placed_session(
        auth_client, store, host=False, runner_id=None, user=_OWNER, turns=turns
    )
    return session_id, store


@pytest.mark.parametrize("public", ["revoked", "kept"])
async def test_continuation_fork_is_shared_as_the_source_is(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    public: str,
) -> None:
    """
    The fork keeps the source's viewers and its public access, even when every
    new session would start public.

    A source whose public link was revoked stays private, and an explicit reader
    still opens the fork, read-only as on the source.
    """
    monkeypatch.setattr(
        auth_app.state, "default_public_sessions", lambda: DefaultPublicSessions.ALL
    )
    source_id, _ = await _source(auth_client, db_uri)
    shared = await auth_client.put(
        f"/v1/sessions/{source_id}/permissions",
        json={"user_id": _READER, "level": LEVEL_READ},
        headers=_OWNER_HEADERS,
    )
    assert shared.status_code < 300, shared.text
    if public == "revoked":
        revoked = await auth_client.delete(
            f"/v1/sessions/{source_id}/permissions/{RESERVED_USER_PUBLIC}",
            headers=_OWNER_HEADERS,
        )
        assert revoked.status_code < 300, revoked.text

    forked = await auth_client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"up_to_response_id": "resp_1", "continuation": True},
        headers=_OWNER_HEADERS,
    )

    assert forked.status_code == 201, forked.text
    fork_id = forked.json()["id"]
    opened = await auth_client.get(f"/v1/sessions/{fork_id}", headers=_READER_HEADERS)
    assert opened.status_code == 200, opened.text
    renamed = await auth_client.patch(
        f"/v1/sessions/{fork_id}", json={"title": "mine"}, headers=_READER_HEADERS
    )
    assert renamed.status_code == 403, renamed.text
    stranger = await auth_client.get(f"/v1/sessions/{fork_id}", headers=_STRANGER_HEADERS)
    assert stranger.status_code == (200 if public == "kept" else 404)
    # The caller still owns it.
    assert (
        await auth_client.patch(
            f"/v1/sessions/{fork_id}", json={"title": "mine"}, headers=_OWNER_HEADERS
        )
    ).status_code < 300


async def test_continuation_fork_is_only_for_the_owner(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A reader may fork for themselves, but not hand the source's sharing to a copy."""
    source_id, _ = await _source(auth_client, db_uri)
    await auth_client.put(
        f"/v1/sessions/{source_id}/permissions",
        json={"user_id": _READER, "level": LEVEL_READ},
        headers=_OWNER_HEADERS,
    )
    before = all_session_ids(db_uri)

    refused = await auth_client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"up_to_response_id": "resp_1", "continuation": True},
        headers=_READER_HEADERS,
    )

    assert refused.status_code == 403, refused.text
    assert all_session_ids(db_uri) == before


async def test_continuation_fork_refuses_a_history_over_the_cap(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More items than the cap to copy is a 400 and leaves no fork, not a partial copy."""
    monkeypatch.setattr(routes_core, "FORK_CONTINUATION_MAX_ITEMS", 3)
    source_id, store = await _source(auth_client, db_uri, turns=3)
    before = all_session_ids(db_uri)

    refused = await auth_client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"up_to_response_id": "resp_3", "continuation": True},
        headers=_OWNER_HEADERS,
    )

    assert refused.status_code == 400, refused.text
    assert "history too large" in refused.text
    assert all_session_ids(db_uri) == before
    # A cut that leaves no more than the cap is copied whole.
    fits = await auth_client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"up_to_response_id": "resp_1", "continuation": True},
        headers=_OWNER_HEADERS,
    )
    assert fits.status_code == 201, fits.text
    assert len(store.list_items(fits.json()["id"]).data) == 2


async def test_ordinary_fork_ignores_the_cap(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cap belongs to continuations; a plain fork of a long history still copies it."""
    monkeypatch.setattr(routes_core, "FORK_CONTINUATION_MAX_ITEMS", 1)
    source_id, store = await _source(auth_client, db_uri, turns=3)

    forked = await auth_client.post(
        f"/v1/sessions/{source_id}/fork", json={}, headers=_OWNER_HEADERS
    )

    assert forked.status_code == 201, forked.text
    assert len(store.list_items(forked.json()["id"]).data) == 6


async def test_store_counts_the_history_with_one_bounded_read(db_uri: str) -> None:
    """The cap is checked in the store before any item is loaded."""
    store = SqlAlchemyConversationStore(db_uri)
    source = store.create_conversation()
    from omnigent.entities import MessageData, NewConversationItem

    store.append(
        source.id,
        [
            NewConversationItem(
                type="message",
                response_id=f"resp_{n}",
                data=MessageData(role="user", content=[{"type": "input_text", "text": str(n)}]),
            )
            for n in range(5)
        ],
    )

    with pytest.raises(ValueError, match="history too large"):
        store.fork_conversation(source.id, max_copied_items=4)
    assert (
        len(store.list_items(store.fork_conversation(source.id, max_copied_items=5).id).data) == 5
    )
    cut = store.fork_conversation(source.id, up_to_response_id="resp_2", max_copied_items=3)
    assert len(store.list_items(cut.id).data) == 3


async def test_continuation_fork_is_refused_while_the_feature_is_off(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Off, the field is refused before any grant or history is read, and nothing is created."""
    auth_app.state.feature_flags = resolve_feature_flags({})
    source_id, _ = await _source(auth_client, db_uri)
    before = all_session_ids(db_uri)

    refused = await auth_client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"up_to_response_id": "resp_1", "continuation": True},
        headers=_OWNER_HEADERS,
    )

    assert refused.status_code == 400, refused.text
    assert "not enabled" in refused.text
    assert all_session_ids(db_uri) == before
    info = await auth_client.get("/v1/info")
    assert info.json()["session_fork_continuation"] is False


async def test_info_reports_the_feature_when_it_is_on(auth_client: httpx.AsyncClient) -> None:
    """A runner learns from ``/v1/info`` whether to send ``continuation`` at all."""
    assert (await auth_client.get("/v1/info")).json()["session_fork_continuation"] is True


async def test_continuation_fork_refuses_too_many_grants(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More grants than the cap is a 400 before the fork exists; none is dropped to fit."""
    monkeypatch.setattr(routes_core, "CONTINUATION_MAX_GRANTS", 1)
    source_id, _ = await _source(auth_client, db_uri)
    await auth_client.put(
        f"/v1/sessions/{source_id}/permissions",
        json={"user_id": _READER, "level": LEVEL_READ},
        headers=_OWNER_HEADERS,
    )
    before = all_session_ids(db_uri)

    refused = await auth_client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"up_to_response_id": "resp_1", "continuation": True},
        headers=_OWNER_HEADERS,
    )

    assert refused.status_code == 400, refused.text
    assert "too many to copy" in refused.text
    assert all_session_ids(db_uri) == before


@pytest.mark.parametrize("placement", ["home-root", "unknown"])
async def test_continuation_grants_follow_the_restricted_policy_for_the_source_placement(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    placement: str,
) -> None:
    """
    A source in a root directory, or one whose directory is unknown, is not shared on.

    The fork has no working directory until its terminal moves onto it, so the
    grants are checked against the source's. Under the restricted policy neither a
    public grant nor a reader's carries over, before or after the terminal is placed.
    """
    monkeypatch.setattr(
        auth_app.state, "default_public_sessions", lambda: DefaultPublicSessions.ALL
    )
    source_id, store = await _source(auth_client, db_uri)
    await auth_client.put(
        f"/v1/sessions/{source_id}/permissions",
        json={"user_id": _READER, "level": LEVEL_READ},
        headers=_OWNER_HEADERS,
    )
    if placement == "home-root":
        bind_to_host(store, source_id, "/")
    monkeypatch.setattr(auth_app.state, "sharing_mode", lambda: SharingMode.RESTRICTED_READ_ONLY)

    forked = await auth_client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"up_to_response_id": "resp_1", "continuation": True},
        headers=_OWNER_HEADERS,
    )

    assert forked.status_code == 201, forked.text
    fork_id = forked.json()["id"]

    async def opens(headers: dict[str, str]) -> int:
        return (await auth_client.get(f"/v1/sessions/{fork_id}", headers=headers)).status_code

    assert await opens(_STRANGER_HEADERS) == 404
    assert await opens(_READER_HEADERS) == 404
    assert await opens(_OWNER_HEADERS) == 200
    # The terminal's move puts the source's directory on the fork; its sharing is unchanged.
    bind_to_host(store, fork_id, "/")
    assert await opens(_STRANGER_HEADERS) == 404
    assert await opens(_READER_HEADERS) == 404
