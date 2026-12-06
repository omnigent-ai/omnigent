"""Tests for :class:`A2uiSurfaceStore` against a migrated database."""

from __future__ import annotations

import json
import random
import string
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import event

from omnigent.db.db_models import SqlA2uiSurface
from omnigent.db.envelope import set_envelope_cipher
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent_a2ui.protocol import MAX_INSTANCE_MUTATIONS
from omnigent_a2ui.service import MAX_OP_ID_LENGTH, fingerprint
from omnigent_a2ui.stores.surface_store import (
    MAX_SURFACE_OPS,
    A2uiSurfaceStore,
    SurfaceConflictError,
    SurfaceOp,
    SurfaceQuotaError,
    SurfaceRateError,
    SurfaceRow,
    SurfaceTooLargeError,
)

SESSION = "4e92b5a0c0ee6db3f874f9c4a3f855a5"
INSTANCE = "0b6c5f0d8a7e4c3b9a1d2e3f4a5b6c7d"
OTHER_INSTANCE = "5d29bee4350489d66feafecfebd94a97"
ANCHOR = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    now = [100]
    monkeypatch.setattr("omnigent_a2ui.stores.surface_store.now_epoch", lambda: now[0])
    return now


@pytest.fixture()
def store(db_uri: str, clock: list[int]) -> A2uiSurfaceStore:
    del clock
    SqlAlchemyConversationStore(db_uri).create_conversation(conversation_id=SESSION)
    return A2uiSurfaceStore(db_uri)


def _op_ids(row: SurfaceRow) -> list[str]:
    return [op.op_id for op in row.ops]


def _state(label: str) -> str:
    return json.dumps({"surface_id": "s1", "components": {}, "data_model": {"v": label}})


def _row(
    revision: int,
    *,
    instance_id: str = INSTANCE,
    surface_id: str = "s1",
    committed_revision: int | None = None,
    committed_state: str | None = None,
    ops: tuple[SurfaceOp, ...] | None = None,
) -> SurfaceRow:
    committed = revision - 1 if committed_revision is None else committed_revision
    return SurfaceRow(
        session_id=SESSION,
        instance_id=instance_id,
        surface_id=surface_id,
        status="live",
        revision=revision,
        committed_revision=committed,
        producer_kind="tool",
        producer_name="agent",
        title="Booking",
        anchor_item_id=None,
        state_json=_state(f"r{revision}"),
        committed_state_json=committed_state,
        ops=ops if ops is not None else (SurfaceOp(op_id=f"op{revision}", revision=revision),),
        pending_since=None,
        created_at=0,
        closed_at=None,
    )


def test_stage_keeps_the_committed_revision(store: A2uiSurfaceStore) -> None:
    store.stage(SESSION, [_row(1)])

    row = store.get(SESSION, INSTANCE)

    assert row is not None
    assert (row.revision, row.committed_revision, row.pending_since) == (1, 0, 100)
    assert json.loads(row.state_json) == json.loads(_state("r1")) and _op_ids(row) == ["op1"]
    assert row.committed_state_json is None and row.created_at == 100


def test_commit_revision_advances_and_anchors_only_the_first(store: A2uiSurfaceStore) -> None:
    store.stage(SESSION, [_row(1)])
    store.commit_revision(SESSION, INSTANCE, 1, ANCHOR)
    first = store.get(SESSION, INSTANCE)
    assert first is not None
    store.stage(
        SESSION,
        [
            replace(
                _row(2, committed_state=first.state_json), ops=(*first.ops, SurfaceOp("op2", 2))
            )
        ],
    )
    store.commit_revision(SESSION, INSTANCE, 2, "f" * 32)

    row = store.get(SESSION, INSTANCE)

    assert row is not None
    assert (row.revision, row.committed_revision, row.pending_since) == (2, 2, None)
    assert row.anchor_item_id == ANCHOR
    assert row.committed_state_json == row.state_json
    assert json.loads(row.state_json) == json.loads(_state("r2"))
    op1 = row.op("op1")
    assert _op_ids(row) == ["op1", "op2"] and op1 is not None and op1.revision == 1


def test_commit_revision_is_idempotent(store: A2uiSurfaceStore) -> None:
    store.stage(SESSION, [_row(1)])
    store.commit_revision(SESSION, INSTANCE, 1, ANCHOR)
    store.commit_revision(SESSION, INSTANCE, 1, ANCHOR)

    row = store.get(SESSION, INSTANCE)
    assert row is not None and row.committed_revision == 1


def test_live_lookups_exclude_closed_rows(store: A2uiSurfaceStore) -> None:
    store.stage(SESSION, [_row(1), _row(1, instance_id=OTHER_INSTANCE, surface_id="s2")])
    store.commit_revision(SESSION, INSTANCE, 1, ANCHOR)
    store.commit_revision(SESSION, OTHER_INSTANCE, 1, ANCHOR, closed=True)

    assert set(store.live_by_surface_id(SESSION)) == {"s1"}
    assert [row.instance_id for row in store.list_live(SESSION)] == [INSTANCE]
    closed = store.get(SESSION, OTHER_INSTANCE)
    assert closed is not None and closed.status == "closed" and closed.closed_at == 100


def test_rollback_stale_pending_restores_the_committed_state(
    store: A2uiSurfaceStore, clock: list[int]
) -> None:
    store.stage(SESSION, [_row(1)])
    store.commit_revision(SESSION, INSTANCE, 1, ANCHOR)
    committed = store.get(SESSION, INSTANCE)
    assert committed is not None
    store.stage(
        SESSION,
        [
            replace(
                _row(2, committed_state=committed.state_json),
                ops=(*committed.ops, SurfaceOp("op2", 2)),
            )
        ],
    )

    clock[0] = 399
    store.rollback_stale_pending(SESSION, INSTANCE)
    still_pending = store.get(SESSION, INSTANCE)
    assert still_pending is not None and still_pending.revision == 2

    clock[0] = 401
    store.rollback_stale_pending(SESSION, INSTANCE)
    row = store.get(SESSION, INSTANCE)
    assert row is not None
    assert (row.revision, row.committed_revision, row.pending_since) == (1, 1, None)
    assert json.loads(row.state_json) == json.loads(_state("r1")) and _op_ids(row) == ["op1"]


def test_rollback_of_an_uncommitted_create_removes_the_row(
    store: A2uiSurfaceStore, clock: list[int]
) -> None:
    store.stage(SESSION, [_row(1)])
    clock[0] = 401

    store.rollback_stale_pending(SESSION, INSTANCE)

    assert store.get(SESSION, INSTANCE) is None


def test_in_transaction_hook_runs_in_the_staging_transaction(store: A2uiSurfaceStore) -> None:
    seen: list[int] = []

    def hook(session) -> None:
        staged = session.get(SqlA2uiSurface, (0, SESSION, INSTANCE))
        seen.append(staged.revision)

    store.stage(SESSION, [_row(1)], in_transaction=hook)

    assert seen == [1]


def test_a_failing_hook_leaves_no_row(store: A2uiSurfaceStore) -> None:
    def hook(session) -> None:
        raise RuntimeError("waiter insert failed")

    with pytest.raises(RuntimeError):
        store.stage(SESSION, [_row(1)], in_transaction=hook)

    assert store.get(SESSION, INSTANCE) is None


def test_stage_refuses_a_stale_revision(store: A2uiSurfaceStore) -> None:
    store.stage(SESSION, [_row(1)])

    with pytest.raises(SurfaceConflictError):
        store.stage(SESSION, [_row(1)])


def test_stage_refuses_a_second_live_surface_id(store: A2uiSurfaceStore) -> None:
    store.stage(SESSION, [_row(1)])

    with pytest.raises(SurfaceConflictError):
        store.stage(SESSION, [_row(1, instance_id=OTHER_INSTANCE)])


def test_the_rate_cap_charges_each_staged_row_in_the_window(
    store: A2uiSurfaceStore, clock: list[int]
) -> None:
    two = [_row(1), _row(1, instance_id=OTHER_INSTANCE, surface_id="s2")]
    store.stage(SESSION, two, max_mutations=2)
    third = _row(1, instance_id="c" * 32, surface_id="s3")

    with pytest.raises(SurfaceRateError):
        store.stage(SESSION, [third], max_mutations=2)
    assert store.get(SESSION, third.instance_id) is None

    clock[0] += 61
    store.stage(SESSION, [third], max_mutations=2)


def test_oversized_state_is_refused(store: A2uiSurfaceStore) -> None:
    noise = "".join(random.Random(7).choices(string.ascii_letters, k=40_000))
    huge = replace(
        _row(1), state_json=json.dumps({"surface_id": "s1", "data_model": {"x": noise}})
    )

    with pytest.raises(SurfaceTooLargeError):
        store.stage(SESSION, [huge])

    assert store.get(SESSION, INSTANCE) is None


def test_creating_past_the_live_cap_is_refused_inside_the_transaction(
    store: A2uiSurfaceStore,
) -> None:
    store.stage(SESSION, [_row(1)], max_live=2)
    store.stage(SESSION, [_row(1, instance_id=OTHER_INSTANCE, surface_id="s2")], max_live=2)
    third = _row(1, instance_id="c" * 32, surface_id="s3")

    with pytest.raises(SurfaceQuotaError):
        store.stage(SESSION, [third], max_live=2)

    assert store.get(SESSION, third.instance_id) is None
    # Changing a surface that is already live still works at the cap.
    store.stage(SESSION, [_row(2)], max_live=2)


def test_recent_rows_are_read_by_bounded_index_ranges(
    store: A2uiSurfaceStore, clock: list[int]
) -> None:
    for index in range(5):  # closed long ago: in the session's history, not the window
        old = _row(1, instance_id=f"{index:032x}", surface_id=f"old{index}")
        store.stage(SESSION, [old])
        store.commit_revision(SESSION, old.instance_id, 1, ANCHOR, closed=True)
    clock[0] += 3600
    store.stage(SESSION, [_row(1)])
    queries: list[tuple[str, Any]] = []

    def capture(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
        if "FROM a2ui_surfaces" in statement:
            queries.append((statement, parameters))

    event.listen(store._engine, "before_cursor_execute", capture)
    try:
        recent = store.list_recent(SESSION)
    finally:
        event.remove(store._engine, "before_cursor_execute", capture)

    assert [row.instance_id for row in recent] == [INSTANCE]
    with store._engine.connect() as connection:
        for statement, parameters in queries:
            plan = str(
                connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
            )
            assert "conversation_id=? AND status=?" in plan and "SCAN" not in plan, plan


class _AeadLikeCipher:
    """A pessimistic stand-in: a long key reference, a 12-byte nonce and a 16-byte tag."""

    def encrypt(self, plaintext: bytes) -> tuple[dict[str, str], bytes]:
        metadata = {"algorithm": "aes-256-gcm", "key_id": "k" * 256}
        return metadata, bytes(12) + bytes(b ^ 0x5A for b in plaintext) + bytes(16)

    def decrypt(self, metadata: dict[str, str], ciphertext: bytes) -> bytes:
        return bytes(b ^ 0x5A for b in ciphertext[12:-16])


def test_a_full_window_of_worst_case_ops_fits_even_encrypted(store: A2uiSurfaceStore) -> None:
    draw = random.Random(0)
    printable = "".join(chr(code) for code in range(0x21, 0x7F))
    ops = tuple(
        SurfaceOp(
            op_id="".join(draw.choices(printable, k=MAX_OP_ID_LENGTH)),
            revision=MAX_INSTANCE_MUTATIONS + 1,
            waiter_id="".join(draw.choices(string.hexdigits.lower(), k=32)),
            fingerprint="".join(draw.choices(string.hexdigits.lower(), k=len(fingerprint([])))),
        )
        for _ in range(MAX_SURFACE_OPS)
    )
    set_envelope_cipher(_AeadLikeCipher())
    try:
        store.stage(SESSION, [_row(1, ops=ops)])
        row = store.get(SESSION, INSTANCE)
    finally:
        set_envelope_cipher(None)

    assert row is not None and row.ops == ops
