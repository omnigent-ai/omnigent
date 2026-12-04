"""Small helpers shared by the beta store and worker tests."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.compression import decode
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def record_doc_reads(
    store: SqlAlchemyBetaFactoryStore, monkeypatch: pytest.MonkeyPatch
) -> list[int]:
    """Record how many rows each ``list_docs`` call on *store* fetches from the database.

    The store reads one row past the requested limit to see whether another page
    follows, so a call that returns a next cursor has fetched its limit and one row more.
    Terminal pages also count rows whose envelopes could not be read.
    """
    reads: list[int] = []
    original = store.list_docs

    def record(*args: Any, **kwargs: Any) -> Any:
        page = original(*args, **kwargs)
        reads.append(
            kwargs["limit"] + 1
            if page.next_cursor is not None
            else len(page.items) + page.unreadable
        )
        return page

    monkeypatch.setattr(store, "list_docs", record)
    return reads


def _docs(db_uri: str, project: str, kind: int, workspace: int = 0) -> dict[bytes, Any]:
    """A project's stored documents of one kind code, by key: ``(payload, expires_day)``."""
    docs = SqlBetaFactoryDoc
    with get_or_create_engine(db_uri).connect() as connection:
        rows = connection.execute(
            sa.select(docs.doc_key, docs.payload, docs.expires_day).where(
                docs.workspace_id == workspace, docs.project_id == project, docs.kind == kind
            )
        )
        return {row.doc_key: (row.payload, row.expires_day) for row in rows}


@contextmanager
def _statements(engines: list[sa.Engine]) -> Iterator[list[str]]:
    """Record the SQL each engine runs inside the ``with`` block."""
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(statement)

    for engine in engines:
        sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        for engine in engines:
            sa.event.remove(engine, "before_cursor_execute", record)


def _cipher_down(patch: pytest.MonkeyPatch, cipher: Any, what: str) -> None:
    """Make *cipher* unreachable for every ``"decrypt"``, for a ``"counter"``'s decrypt
    only, or for every ``"encrypt"``."""
    decrypt = cipher.decrypt

    def refuse(*_args: Any) -> Any:
        raise RuntimeError("the key service is down")

    def refuse_counters(metadata: dict[str, str], ciphertext: bytes) -> bytes:
        framed = decrypt(metadata, ciphertext)
        try:
            payload = json.loads(decode(framed) or "")
        except ValueError:
            # Text, not a JSON payload.
            return framed
        # The store's counters are the only payloads of this shape.
        if isinstance(payload, dict) and payload.keys() == {"v", "n"}:
            refuse()
        return framed

    if what == "encrypt":
        patch.setattr(cipher, "encrypt", refuse)
    else:
        patch.setattr(cipher, "decrypt", refuse if what == "decrypt" else refuse_counters)
