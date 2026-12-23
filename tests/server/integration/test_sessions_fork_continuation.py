"""``POST /v1/sessions/{id}/fork`` with ``continuation``: sharing and the history cap.

A terminal rewind forks the session with ``continuation`` set, so the fork is
shared as the source is and a history too long to copy is refused outright.
"""

from __future__ import annotations

from typing import Any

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


def _message(response_id: str, text: str) -> Any:
    from omnigent.entities import MessageData, NewConversationItem

    return NewConversationItem(
        type="message",
        response_id=response_id,
        data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
    )


async def test_store_caps_the_copy_from_one_read_of_the_candidates(db_uri: str) -> None:
    """
    The cap is judged on the very rows that are copied, from a single item read.

    A pending input is not copied while it is pending. Once it is delivered in place
    it counts, so a copy that now exceeds the cap is refused and never loses its last
    retained reply; the response cutoff is read bounded and refuses an oversized
    response before any item is loaded.
    """
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
    from tests._helpers.statements import recorded_statements

    store = SqlAlchemyConversationStore(db_uri)
    source = store.create_conversation()
    store.append(
        source.id,
        [
            _message(PENDING_INPUT_RESPONSE_ID, "queued"),
            *[_message("resp_a", str(n)) for n in range(3)],
        ],
    )

    with recorded_statements(db_uri) as statements:
        copied = store.fork_conversation(source.id, up_to_response_id="resp_a", max_copied_items=3)
    reads = [
        s for s in statements if "FROM conversation_items" in s and s.lstrip().startswith("SELECT")
    ]
    # The cutoff's bounded positions, the last position, and one candidate read: no count.
    assert not any("count(" in s.lower() for s in reads)
    assert len(store.list_items(copied.id).data) == 3

    # The pending input is delivered in place, so the same cut now has one more item.
    with store._session("test_deliver_pending_input") as session:
        from sqlalchemy import update

        from omnigent.db.db_models import SqlConversationItem

        session.execute(
            update(SqlConversationItem)
            .where(
                SqlConversationItem.conversation_id == source.id,
                SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
            )
            .values(response_id="resp_a")
        )
        session.commit()
    with pytest.raises(ValueError, match="history too large"):
        store.fork_conversation(source.id, up_to_response_id="resp_a", max_copied_items=3)
    assert (
        len(store.list_items(store.fork_conversation(source.id, max_copied_items=4).id).data) == 4
    )
    with pytest.raises(ValueError, match="history too large"):
        store.fork_conversation(source.id, up_to_response_id="resp_a", max_copied_items=3)
    with pytest.raises(ValueError, match="response not found"):
        store.fork_conversation(source.id, up_to_response_id="resp_none", max_copied_items=5)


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


async def test_empty_continuation_is_shared_as_the_source_is(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A rewind to before the first prompt keeps the source's sharing, not the defaults.

    The source's public access was revoked while every new session would start public.
    The empty fork copies no items, an explicit reader still opens it, and a stranger
    is denied before and after the restored prompt is stored on it.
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
    revoked = await auth_client.delete(
        f"/v1/sessions/{source_id}/permissions/{RESERVED_USER_PUBLIC}", headers=_OWNER_HEADERS
    )
    assert revoked.status_code < 300, revoked.text

    forked = await auth_client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"continuation": True, "empty": True},
        headers=_OWNER_HEADERS,
    )

    assert forked.status_code == 201, forked.text
    fork_id = forked.json()["id"]
    assert store.list_items(fork_id).data == []

    async def opens(headers: dict[str, str]) -> int:
        return (await auth_client.get(f"/v1/sessions/{fork_id}", headers=headers)).status_code

    assert await opens(_STRANGER_HEADERS) == 404
    assert await opens(_READER_HEADERS) == 200
    from omnigent.entities import MessageData, NewConversationItem

    store.append(
        fork_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_restored",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "the restored prompt"}]
                ),
            )
        ],
    )
    assert await opens(_STRANGER_HEADERS) == 404
    assert await opens(_READER_HEADERS) == 200
    assert await opens(_OWNER_HEADERS) == 200


async def test_empty_continuation_is_refused_while_the_feature_is_off(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Off, the empty form is refused before anything is read or created."""
    auth_app.state.feature_flags = resolve_feature_flags({})
    source_id, _ = await _source(auth_client, db_uri)
    before = all_session_ids(db_uri)

    refused = await auth_client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"continuation": True, "empty": True},
        headers=_OWNER_HEADERS,
    )

    assert refused.status_code == 400, refused.text
    assert all_session_ids(db_uri) == before


@pytest.mark.parametrize(
    "body",
    [{"empty": True}, {"continuation": True, "empty": True, "up_to_response_id": "resp_1"}],
    ids=["without-continuation", "with-a-cutoff"],
)
async def test_empty_needs_a_continuation_and_no_cutoff(
    auth_client: httpx.AsyncClient, db_uri: str, body: dict[str, object]
) -> None:
    """The field is only the empty form of a continuation, never a way to drop history."""
    source_id, _ = await _source(auth_client, db_uri)

    refused = await auth_client.post(
        f"/v1/sessions/{source_id}/fork", json=body, headers=_OWNER_HEADERS
    )

    assert refused.status_code == 422, refused.text
