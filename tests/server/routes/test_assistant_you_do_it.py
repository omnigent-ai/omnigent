"""Otto's "you do it" cards: the action the person's own button runs, and Otto never can.

A card names a reply, a sign-off or turning Factory on. The server reads what it touches with
the person's access, so the card shows real names. The action itself only works as the person's
own request: the same request from Otto's session is refused, or recorded as Otto's.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from omnigent.factory.signoffs import GATE_LABELS
from tests.server.routes.test_assistant_write_routes import (
    ALICE,
    BOB,
    Writes,
    _as,
    _factory_project,
    _feature_project,
    _writes,
)

PROPOSE = "/v1/assistant/agent/propose"


@pytest_asyncio.fixture
async def board(db_uri: str, tmp_path: Path) -> AsyncIterator[Writes]:
    """Otto with Factory available, so a project can be on either board."""
    async for writes in _writes(db_uri, tmp_path, features="factory"):
        yield writes


@pytest_asyncio.fixture
async def no_factory(db_uri: str, tmp_path: Path) -> AsyncIterator[Writes]:
    async for writes in _writes(db_uri, tmp_path, features=""):
        yield writes


async def _feature_ticket(writes: Writes, project: str, title: str, **body: Any) -> str:
    filed = await writes.client.post(
        f"/v1/projects/{project}/tickets", json={"title": title, **body}, headers=_as(ALICE)
    )
    assert filed.status_code == 201, filed.text
    return str(filed.json()["id"])


async def _factory_ticket(writes: Writes, project: str, title: str) -> str:
    filed = await writes.client.post(
        f"/v1/projects/{project}/factory/tickets", json={"title": title}, headers=_as(ALICE)
    )
    assert filed.status_code == 200, filed.text
    return str(filed.json()["id"])


async def _propose(writes: Writes, action: dict[str, Any]) -> Any:
    return await writes.client.post(
        PROPOSE,
        json={"kind": "you_do_it", "title": "Only you can do this", "do": action},
        headers=_as(ALICE, writes.otto),
    )


# What the card shows


async def test_a_reply_card_shows_the_feature_board_ticket_as_the_person_reads_it(
    board: Writes,
) -> None:
    project = await _feature_project(board.client, ALICE, "Docs")
    ticket = await _feature_ticket(board, project, "Pick a base branch")

    proposed = await _propose(
        board,
        {"action": "post_comment", "project": "Docs", "ticket": ticket, "text": "Use main."},
    )

    assert proposed.status_code == 200, proposed.text
    action = proposed.json()["do"]
    assert action["action"] == "post_comment"
    assert action["text"] == "Use main."
    assert action["project"] == {"id": project, "name": "Docs", "board": "board"}
    assert action["ticket"]["id"] == ticket
    assert action["ticket"]["title"] == "Pick a base branch"
    assert isinstance(action["ticket"]["number"], int)


async def test_a_sign_off_card_shows_the_factory_ticket_and_its_board(board: Writes) -> None:
    project = await _factory_project(board.client, board.db_uri, "Factory board")
    ticket = await _factory_ticket(board, project, "Ship the export")

    proposed = await _propose(
        board, {"action": "sign_off", "project": project, "ticket": ticket, "label": "risk-ok"}
    )

    assert proposed.status_code == 200, proposed.text
    action = proposed.json()["do"]
    assert action["label"] == "risk-ok"
    assert action["project"]["board"] == "factory"
    assert action["ticket"]["title"] == "Ship the export"
    # Nothing asked and nothing approved yet: the card says so rather than guessing.
    assert action["ticket"]["ask"] is None
    assert action["ticket"]["approved"] is None
    assert action["ticket"]["href"] == f"/projects/{project}?ticket={ticket}"


async def test_a_sign_off_card_shows_the_open_question_and_approved_commit_it_answers(
    board: Writes,
) -> None:
    project = await _feature_project(board.client, ALICE, "Docs")
    ticket = await _feature_ticket(board, project, "Pick a base branch")
    sha = "0123456789abcdef0123456789abcdef01234567"
    asked = await board.client.patch(
        f"/v1/projects/{project}/tickets/{ticket}",
        json={
            "add_labels": [{"key": "needs-human"}, {"key": "approved", "value": sha}],
            "comment": "OK to ship the branch rename?",
        },
        headers=_as(ALICE),
    )
    assert asked.status_code == 200, asked.text

    proposed = await _propose(
        board, {"action": "sign_off", "project": project, "ticket": ticket, "label": "risk-ok"}
    )

    assert proposed.status_code == 200, proposed.text
    shown = proposed.json()["do"]["ticket"]
    assert shown["ask"] == "OK to ship the branch rename?"
    assert shown["approved"] == sha
    assert shown["href"] == f"/projects/{project}?ticket={ticket}"


async def test_a_factory_card_is_only_for_a_project_the_person_owns_without_factory(
    board: Writes,
) -> None:
    own = await _feature_project(board.client, ALICE, "Docs")
    running = await _factory_project(board.client, board.db_uri, "Factory board")
    theirs = await _feature_project(board.client, BOB, "Bob's board")
    shared = await board.client.post(
        f"/v1/projects/{theirs}/shares",
        json={"user_id": ALICE, "role": "manager"},
        headers=_as(BOB),
    )
    assert shared.status_code == 200, shared.text

    offered = await _propose(board, {"action": "factory_on", "project": own})
    already_on = await _propose(board, {"action": "factory_on", "project": running})
    not_hers = await _propose(board, {"action": "factory_on", "project": theirs})

    assert offered.status_code == 200, offered.text
    assert offered.json()["do"]["project"] == {"id": own, "name": "Docs", "board": "board"}
    assert already_on.status_code == 409, already_on.text
    assert not_hers.status_code == 403, not_hers.text


async def test_a_factory_card_needs_a_server_with_factory(no_factory: Writes) -> None:
    project = await _feature_project(no_factory.client, ALICE, "Docs")

    refused = await _propose(no_factory, {"action": "factory_on", "project": project})

    assert refused.status_code == 409, refused.text


async def test_a_card_never_names_what_the_person_cannot_read(board: Writes) -> None:
    hidden = await _feature_project(board.client, BOB, "Bob's private board")
    hidden_ticket = await board.client.post(
        f"/v1/projects/{hidden}/tickets", json={"title": "Private"}, headers=_as(BOB)
    )
    assert hidden_ticket.status_code == 201, hidden_ticket.text
    own = await _feature_project(board.client, ALICE, "Docs")

    other_project = await _propose(
        board,
        {
            "action": "sign_off",
            "project": hidden,
            "ticket": hidden_ticket.json()["id"],
            "label": "risk-ok",
        },
    )
    other_ticket = await _propose(
        board,
        {
            "action": "sign_off",
            "project": own,
            "ticket": hidden_ticket.json()["id"],
            "label": "risk-ok",
        },
    )

    assert other_project.status_code == 404, other_project.text
    assert "Bob's private board" not in other_project.text
    assert other_ticket.status_code == 404, other_ticket.text
    assert "Private" not in other_ticket.text


# Otto can't do it itself


async def _labels(writes: Writes, path: str) -> dict[str, Any]:
    read = await writes.client.get(path, headers=_as(ALICE))
    assert read.status_code == 200, read.text
    return {label["key"]: label.get("value") for label in read.json()["labels"]}


@pytest.mark.parametrize("label", GATE_LABELS)
async def test_otto_cannot_give_a_sign_off_on_a_factory_ticket(board: Writes, label: str) -> None:
    project = await _factory_project(board.client, board.db_uri, "Factory board")
    ticket = await _factory_ticket(board, project, "Ship the export")
    path = f"/v1/projects/{project}/factory/tickets/{ticket}"

    refused = await board.client.patch(
        path,
        json={"add_labels": [{"key": label, "value": ""}]},
        headers=_as(ALICE, board.otto),
    )

    assert refused.status_code == 403, refused.text
    assert label not in await _labels(board, path)


@pytest.mark.parametrize("label", ["risk-ok", "product-ok", "owner-ok"])
async def test_otto_cannot_give_a_sign_off_on_a_feature_board_ticket(
    board: Writes, label: str
) -> None:
    project = await _feature_project(board.client, ALICE, "Docs")
    ticket = await _feature_ticket(board, project, "Pick a base branch")
    path = f"/v1/projects/{project}/tickets/{ticket}"

    refused = await board.client.patch(
        path,
        json={"add_labels": [{"key": label, "value": ""}]},
        headers=_as(ALICE, board.otto),
    )

    assert refused.status_code == 403, refused.text
    assert label not in await _labels(board, path)


async def test_the_persons_own_request_gives_the_sign_off(board: Writes) -> None:
    project = await _feature_project(board.client, ALICE, "Docs")
    ticket = await _feature_ticket(board, project, "Pick a base branch")
    path = f"/v1/projects/{project}/tickets/{ticket}"

    given = await board.client.patch(
        path, json={"add_labels": [{"key": "risk-ok", "value": ""}]}, headers=_as(ALICE)
    )

    assert given.status_code == 200, given.text
    assert "risk-ok" in await _labels(board, path)


async def test_otto_turns_factory_on_for_its_owners_project_but_never_off(board: Writes) -> None:
    project = await _feature_project(board.client, ALICE, "Docs")
    path = f"/v1/projects/{project}/factory"
    offered = await _propose(board, {"action": "factory_on", "project": project})
    assert offered.status_code == 200, offered.text

    turned_on = await board.client.put(
        path, json={"enabled": True}, headers=_as(ALICE, board.otto)
    )
    assert turned_on.status_code == 200, turned_on.text
    assert turned_on.json()["enabled"] is True
    now_on = await _propose(board, {"action": "factory_on", "project": project})
    assert now_on.status_code == 409, now_on.text

    not_off = await board.client.put(path, json={"enabled": False}, headers=_as(ALICE, board.otto))
    assert not_off.status_code == 403, not_off.text
    assert "turn Factory off" in not_off.text
    turned_off = await board.client.put(path, json={"enabled": False}, headers=_as(ALICE))
    assert turned_off.status_code == 200, turned_off.text


async def test_otto_cannot_post_as_the_person_on_either_board(board: Writes) -> None:
    feature = await _feature_project(board.client, ALICE, "Docs")
    feature_ticket = await _feature_ticket(
        board, feature, "Pick a base branch", labels=[{"key": "needs-human", "value": "Which?"}]
    )
    factory = await _factory_project(board.client, board.db_uri, "Factory board")
    factory_ticket = await _factory_ticket(board, factory, "Ship the export")
    factory_path = f"/v1/projects/{factory}/factory/tickets/{factory_ticket}"

    feature_comment = await board.client.post(
        f"/v1/projects/{feature}/tickets/{feature_ticket}/comments",
        json={"text": "Use main."},
        headers=_as(ALICE, board.otto),
    )
    from_otto = await board.client.post(
        f"{factory_path}/comments", json={"text": "Use main."}, headers=_as(ALICE, board.otto)
    )
    from_person = await board.client.post(
        f"{factory_path}/comments", json={"text": "Use main."}, headers=_as(ALICE)
    )

    # Otto's comment is Otto's on the feature board too, so the ask still waits on the person.
    assert feature_comment.status_code == 201, feature_comment.text
    assert "needs-human" in await _labels(
        board, f"/v1/projects/{feature}/tickets/{feature_ticket}"
    )
    # Factory records Otto's comment as Otto's, never as the person's.
    assert from_otto.status_code == 200, from_otto.text
    assert from_otto.json()["comment"]["session_id"] == board.otto
    assert from_person.status_code == 200, from_person.text
    assert from_person.json()["comment"]["session_id"] is None
