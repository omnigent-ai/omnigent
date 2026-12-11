"""The ``/v1/spaces/{id}/frame-errors`` route: enumerated reports only, readable spaces only."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio

import omnigent.server.spaces as spaces_module
from tests.server.routes import test_spaces_routes as spaces_routes
from tests.server.routes.test_spaces_routes import ALICE, BOB, _app, _as, _client, _published

# The space routes' store fixture, shared with those tests.
stores = spaces_routes.stores

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture()
async def client(stores: SimpleNamespace, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    async for value in _client(_app(stores, tmp_path)):
        yield value


@pytest.fixture()
def recorded(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The audit attributes each report sets, in order."""
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(spaces_module, "add_audit_attrs", lambda **attrs: rows.append(attrs))
    return rows


async def test_a_report_answers_204_and_records_only_its_enumerated_values(
    client: httpx.AsyncClient, recorded: list[dict[str, Any]]
) -> None:
    space = await _published(client)

    response = await client.post(
        f"/v1/spaces/{space['id']}/frame-errors",
        json={"category": "script_error", "detail": "TypeError"},
        headers=_as(ALICE),
    )

    assert response.status_code == 204, response.text
    assert recorded == [
        {
            "space_id": space["id"],
            "space_frame_error_category": "script_error",
            "space_frame_error_detail": "TypeError",
        }
    ]


async def test_a_category_with_no_detail_takes_none(
    client: httpx.AsyncClient, recorded: list[dict[str, Any]]
) -> None:
    space = await _published(client)

    response = await client.post(
        f"/v1/spaces/{space['id']}/frame-errors",
        json={"category": "connect_timeout"},
        headers=_as(ALICE),
    )

    assert response.status_code == 204, response.text
    assert recorded[-1]["space_frame_error_category"] == "connect_timeout"
    assert recorded[-1]["space_frame_error_detail"] is None


@pytest.mark.parametrize(
    "body",
    [
        {"category": "free text"},
        {"category": "script_error"},
        {"category": "script_error", "detail": "Something went wrong at https://example.com"},
        {"category": "script_error", "detail": 7},
        {"category": "connect_timeout", "detail": "late"},
        {"category": "consent_declined", "detail": "sessions_read", "message": "a note"},
        {"category": None},
        ["script_error"],
    ],
    ids=[
        "unknown-category",
        "missing-detail",
        "detail-with-content",
        "non-string-detail",
        "detail-on-a-category-without-one",
        "extra-field",
        "null-category",
        "not-an-object",
    ],
)
async def test_anything_but_enumerated_values_is_refused_and_recorded_nowhere(
    client: httpx.AsyncClient, recorded: list[dict[str, Any]], body: Any
) -> None:
    space = await _published(client)

    response = await client.post(
        f"/v1/spaces/{space['id']}/frame-errors", json=body, headers=_as(ALICE)
    )

    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "INVALID_ARGUMENT"
    assert recorded == []


async def test_a_space_the_viewer_cannot_read_answers_404(
    client: httpx.AsyncClient, recorded: list[dict[str, Any]]
) -> None:
    space = await _published(client)

    response = await client.post(
        f"/v1/spaces/{space['id']}/frame-errors",
        json={"category": "revision_changed", "detail": "REVISION_CHANGED"},
        headers=_as(BOB),
    )

    assert response.status_code == 404, response.text
    assert recorded == []


async def test_reports_beyond_the_viewers_limit_answer_429_and_other_viewers_are_unaffected(
    stores: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: list[dict[str, Any]],
) -> None:
    monkeypatch.setattr(spaces_module, "MAX_FRAME_ERROR_REPORTS_PER_MINUTE", 2)
    async for client in _client(_app(stores, tmp_path)):
        space = await _published(client)
        url = f"/v1/spaces/{space['id']}/frame-errors"
        body = {"category": "policy_blocked", "detail": "img-src"}

        statuses = [
            (await client.post(url, json=body, headers=_as(ALICE))).status_code for _ in range(3)
        ]
        limited = await client.post(url, json=body, headers=_as(ALICE))
        other_viewer = await client.post(url, json=body, headers=_as(BOB))

    assert statuses == [204, 204, 429]
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "RESOURCE_EXHAUSTED"
    # Only accepted reports reach the audit row.
    assert len(recorded) == 2
    # The other viewer's key is separate; BOB cannot read the space, so 404, not 429.
    assert other_viewer.status_code == 404


async def test_a_new_viewer_is_refused_while_the_tracked_viewers_fill_the_table(
    stores: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: list[dict[str, Any]],
) -> None:
    monkeypatch.setattr(spaces_module, "MAX_FRAME_ERROR_TRACKED_VIEWERS", 2)
    body = {"category": "connect_timeout"}
    async for client in _client(_app(stores, tmp_path)):
        space = await _published(client)
        url = f"/v1/spaces/{space['id']}/frame-errors"
        alice = await client.post(url, json=body, headers=_as(ALICE))
        # BOB cannot read the space, but his reports still count toward the table.
        await client.post(url, json=body, headers=_as(BOB))
        stranger = await client.post(url, json=body, headers=_as("carol@example.com"))
        alice_again = await client.post(url, json=body, headers=_as(ALICE))

    assert alice.status_code == 204
    assert stranger.status_code == 429
    assert alice_again.status_code == 204
    assert [row["space_frame_error_category"] for row in recorded] == [
        "connect_timeout",
        "connect_timeout",
    ]
