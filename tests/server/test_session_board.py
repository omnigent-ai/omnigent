"""Unit tests for the Board's server-owned acceptance."""

from __future__ import annotations

import pytest

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.session_board import (
    BoardAcceptance,
    drop_board_acceptance_seed,
    write_board_acceptance,
)
from omnigent.stores.conversation_store import (
    board_acceptance_value,
    board_revision,
    is_board_acceptance_value,
)


def _conversation(**overrides: object) -> Conversation:
    fields: dict[str, object] = {
        "id": "conv_a",
        "created_at": 1_700_000_000,
        "updated_at": 1_700_000_100,
        "root_conversation_id": "conv_a",
        "item_revision": 4,
    }
    fields.update(overrides)
    return Conversation(**fields)  # type: ignore[arg-type]


class _Store:
    def __init__(self, stamp: str | None = "1") -> None:
        self.stamp = stamp
        self.accepted: list[tuple[str, str]] = []
        self.labels: list[dict[str, str]] = []

    def accept_board_review(self, conversation_id: str, reviewed: str) -> str | None:
        self.accepted.append((conversation_id, reviewed))
        return self.stamp

    def set_labels(self, conversation_id: str, updates: dict[str, str]) -> None:
        self.labels.append(updates)


def test_revision_tells_apart_writes_that_share_a_second() -> None:
    reviewed = board_revision(_conversation())
    assert board_revision(_conversation(labels={"any": "x"})) == reviewed
    for changed in (
        {"item_revision": 5},
        {"updated_at": 1_700_000_101},
        {"title": "Renamed"},
        {"archived": True},
        {"model_override": "other"},
    ):
        assert board_revision(_conversation(**changed)) != reviewed, changed


async def test_write_refuses_when_the_session_changed_after_review() -> None:
    store = _Store(stamp=None)
    with pytest.raises(OmnigentError) as raised:
        await write_board_acceptance(store, "conv_a", BoardAcceptance("rev"))  # type: ignore[arg-type]
    assert raised.value.code == ErrorCode.CONFLICT


async def test_reopen_stores_a_fresh_stampless_value() -> None:
    store = _Store()
    for _ in range(2):
        await write_board_acceptance(store, "conv_a", BoardAcceptance(None))  # type: ignore[arg-type]
    values = [labels["omnigent.board.accepted"] for labels in store.labels]
    assert all(value.startswith(":") and not is_board_acceptance_value(value) for value in values)
    assert values[0] != values[1]
    assert store.accepted == []


def test_acceptance_values_carry_a_stamp_and_never_repeat() -> None:
    accepted = board_acceptance_value(1_700_000_101)
    assert accepted.startswith("1700000101:")
    assert accepted != board_acceptance_value(1_700_000_101)
    assert is_board_acceptance_value(accepted)
    # Values from before write ids: a bare stamp, or empty for reopened work.
    assert is_board_acceptance_value("1700000101")
    for reopened in (None, "", board_acceptance_value(None)):
        assert not is_board_acceptance_value(reopened)


def test_new_session_labels_drop_an_inherited_acceptance() -> None:
    drop_board_acceptance_seed(None)
    for value in ("9999999999", ""):
        labels = {"omnigent.board.accepted": value, "kept": "yes"}
        drop_board_acceptance_seed(labels)
        assert labels == {"kept": "yes"}
