"""Memory byte limits and canonical paths preserve stored content."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from omnigent.db.beta_factory_models import (
    BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES,
    SqlBetaFactoryDoc,
)
from omnigent.db.db_models import workspace_scope
from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.memory import (
    MAX_TEXT_BYTES,
    MemoryMatchError,
    MemoryNotFoundError,
    MemoryReplacement,
    MemorySizeError,
    ProjectMemory,
    memory_key,
    validate_path,
)
from omnigent.factory.beta.store import (
    BetaCapError,
    BetaRateLimitError,
    BetaStoreError,
    SqlAlchemyBetaFactoryStore,
)
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import FakeClock, stored_payload_overflow_text

ORDERED_DOCS_QUERY = (
    "SELECT * FROM beta_factory_docs ORDER BY workspace_id, project_id, kind, doc_key"
)


def test_utf8_text_limit_preserves_existing_memory(
    store: SqlAlchemyBetaFactoryStore, project: str
) -> None:
    """The UTF-8 byte limit accepts its boundary and keeps the old entry on refusal."""
    memory = ProjectMemory(store, project)
    text = "é" * (MAX_TEXT_BYTES // 2)
    assert memory.write("/project/limit", text)["text"] == text
    with pytest.raises(BetaCapError) as error:
        memory.write("/project/limit", text + "é")
    assert error.value.cap == MAX_TEXT_BYTES
    assert memory.read("/project/limit")["text"] == text


@pytest.mark.parametrize(
    "operation,existing",
    [("write", False), ("write", True), ("edit", True)],
    ids=["write-new", "write-existing", "edit-append"],
)
def test_stored_payload_limit_preserves_memory(
    store: SqlAlchemyBetaFactoryStore, project: str, operation: str, existing: bool
) -> None:
    """Envelope overflow below the text cap must report the storage cap and roll back."""
    memory = ProjectMemory(store, project)
    path, original = "/project/limit", "Saved knowledge."
    if existing:
        memory.write(path, original)
    with store._engine.connect() as connection:
        before = connection.execute(sa.text(ORDERED_DOCS_QUERY)).all()
    text = stored_payload_overflow_text()
    result_text = original + text if operation == "edit" else text
    assert len(result_text.encode("utf-8")) < MAX_TEXT_BYTES
    with pytest.raises(
        MemorySizeError, match=r"^Memory stored payload is at most 16,383 bytes$"
    ) as error:
        if operation == "write":
            memory.write(path, text)
        else:
            memory.edit(path, [], text)
    assert error.value.cap == BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES
    assert memory.read(path) == ({"path": path, "text": original} if existing else None)
    with store._engine.connect() as connection:
        assert connection.execute(sa.text(ORDERED_DOCS_QUERY)).all() == before


@pytest.mark.parametrize(
    "path",
    [
        "/project/../secret",
        "/project/./note",
        "/project//note",
        "/project/note/",
        "/project/note\x00",
        "/project/note\n",
        "/project/\x7f",
        "/project/\u0085",
        "/project/\u202e",
        "/project/" + "x" * 504,
        "project/note",
        "//project/note",
        "/identities/../note",
        "/outside/note",
        "/identities/role",
        "/project",
        "/project/cafe\u0301",
        "/project/\\note",
        "/project/\ud800",
    ],
)
def test_paths_refuse_traversal_controls_and_noncanonical_spellings(path: str) -> None:
    """Memory paths reject traversal, controls and alternate spellings before storage."""
    with pytest.raises(BetaStoreError):
        validate_path(path)


def test_memory_edit_sequence_append_and_noop(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    """Ordered edits preserve Unicode, and no-ops preserve both the row and its timestamp."""
    memory = ProjectMemory(store, project)
    path = "/project/progress"
    memory.write(path, "Status: ready\nNext: review")
    for edits, append, expected in (
        ([{"old_text": "ready", "new_text": "déjà"}], None, "Status: déjà\nNext: review"),
        (
            [
                {"old_text": "déjà", "new_text": "done"},
                {"old_text": "done\nNext: review", "new_text": "approved"},
            ],
            "!",
            "Status: approved!",
        ),
        ([], "\nSaved.", "Status: approved!\nSaved."),
        ([{"old_text": " approved!", "new_text": ""}], None, "Status:\nSaved."),
    ):
        assert memory.edit(path, edits, append) == {
            "path": path,
            "bytes": len(expected.encode("utf-8")),
        }
        assert memory.read(path) == {"path": path, "text": expected}
    before = store.get_doc(project, "memory", memory_key(path))
    clock.now += 10
    with recorded_statements(engines=[store._engine]) as statements:
        assert memory.edit(path, [{"old_text": "Saved.", "new_text": "Saved."}]) == {
            "path": path,
            "bytes": len(expected.encode("utf-8")),
        }
    assert not any(sql.lstrip().upper().startswith("UPDATE") for sql in statements)
    assert store.get_doc(project, "memory", memory_key(path)) == before


@pytest.mark.parametrize(
    "old_text,reason",
    [
        ("absent", "matched nothing"),
        ("repeat", "matched more than one place"),
        ("aa", "matched more than one place"),
    ],
)
def test_memory_edit_failed_match_rolls_back(
    store: SqlAlchemyBetaFactoryStore, project: str, old_text: str, reason: str
) -> None:
    """A later missing, repeated or overlapping match cannot leave a partial edit."""
    memory = ProjectMemory(store, project)
    path, text = "/project/progress", "start repeat repeat aaa"
    memory.write(path, text)
    with pytest.raises(MemoryMatchError, match=f"Memory edit 1 {reason}"):
        memory.edit(
            path,
            [
                {"old_text": "start", "new_text": "changed"},
                {"old_text": old_text, "new_text": "replacement"},
            ],
            "must not append",
        )
    assert memory.read(path) == {"path": path, "text": text}


def test_memory_edit_validates_before_spending_write_tokens(
    store: SqlAlchemyBetaFactoryStore, project: str
) -> None:
    """Invalid requests must leave every remaining token available for legitimate saves."""
    memory = ProjectMemory(store, project)
    path = "/project/limit"
    memory.write(path, "a" * MAX_TEXT_BYTES)
    replacement = {"old_text": "a", "new_text": "b"}
    mutated = MemoryReplacement(**replacement)
    mutated.old_text = ""
    invalid: list[tuple[str, Any, Any, type[ValueError], str]] = [
        (
            "/project/../limit",
            [replacement],
            None,
            BetaStoreError,
            "Memory paths must be normalized absolute paths",
        ),
        (path, [replacement] * 21, None, ValidationError, "at most 20 items"),
        (path, [], None, ValidationError, "Supply at least one edit or append_text"),
        (
            path,
            [{"old_text": "", "new_text": "x"}],
            None,
            ValidationError,
            "at least 1 character",
        ),
        (
            path,
            [{"old_text": "é" * 8193, "new_text": "x"}],
            None,
            ValidationError,
            "Memory edit text is at most 16,384 bytes",
        ),
        (
            path,
            [{"old_text": "a", "new_text": "é" * 8193}],
            None,
            ValidationError,
            "Memory edit text is at most 16,384 bytes",
        ),
        (path, [], "é" * 8193, ValidationError, "Memory edit text is at most 16,384 bytes"),
        (path, [{**replacement, "extra": True}], None, ValidationError, "Extra inputs"),
        (
            path,
            [{"old_text": 1, "new_text": "x"}],
            None,
            ValidationError,
            "Input should be a valid string",
        ),
        (
            path,
            [replacement],
            "\ud800",
            ValidationError,
            "unable to parse raw data as a unicode string",
        ),
        (path, [mutated], None, ValidationError, "at least 1 character"),
        (
            path,
            [{"old_text": "a" * MAX_TEXT_BYTES, "new_text": "b" * MAX_TEXT_BYTES}],
            "x",
            ValidationError,
            "Memory edit request is at most 32,768 bytes",
        ),
    ]
    with recorded_statements(engines=[store._engine]) as statements:
        for target, edits, append, exception, message in invalid:
            with pytest.raises(exception, match=message):
                memory.edit(target, edits, append)
    assert statements == []
    # Frozen time prevents a spent token from refilling during the invalid requests.
    assert memory.edit(
        path, [{"old_text": "a" * MAX_TEXT_BYTES, "new_text": "b" * MAX_TEXT_BYTES}]
    ) == {"path": path, "bytes": MAX_TEXT_BYTES}
    assert memory.read(path)["text"] == "b" * MAX_TEXT_BYTES
    for _ in range(DOC_KINDS["memory"].burst - 2):
        memory.write(path, "still writable")
    with pytest.raises(BetaRateLimitError):
        memory.write(path, "no tokens left")
    assert memory.read(path)["text"] == "still writable"


def test_memory_edit_oversize_result_keeps_entry(
    store: SqlAlchemyBetaFactoryStore, project: str
) -> None:
    """Even a small append must roll back when the resulting UTF-8 text exceeds its cap."""
    memory = ProjectMemory(store, project)
    path, text = "/project/limit", "é" * (MAX_TEXT_BYTES // 2)
    memory.write(path, text)
    with pytest.raises(MemorySizeError, match=r"^Memory text is at most 16,384 bytes$"):
        memory.edit(path, [], "x")
    assert memory.read(path) == {"path": path, "text": text}


@pytest.mark.parametrize("damage", ["missing", "bytes", "version", "path", "text"])
def test_memory_edit_missing_or_damaged_entry_is_not_created(
    store: SqlAlchemyBetaFactoryStore, project: str, damage: str
) -> None:
    """Refusing absent or unreadable memory must preserve the stored row exactly."""
    path = "/project/damaged"
    memory = ProjectMemory(store, project)
    key = memory_key(path)
    if damage != "missing":
        payload = {"v": 1, "path": path, "text": "original"}
        if damage == "version":
            payload["v"] = 2
        elif damage == "path":
            payload["path"] = "/project/elsewhere"
        elif damage == "text":
            payload["text"] = 3
        store.put_doc(project, "memory", key, payload)
        if damage == "bytes":
            with store._engine.begin() as connection:
                connection.execute(
                    sa.update(SqlBetaFactoryDoc)
                    .where(SqlBetaFactoryDoc.project_id == project)
                    .values(payload=sa.type_coerce(b"damaged", sa.LargeBinary))
                )
    with store._engine.connect() as connection:
        before = connection.execute(sa.text(ORDERED_DOCS_QUERY)).all()
    with pytest.raises(MemoryNotFoundError, match="Memory entry not found"):
        memory.edit(path, [], "must not create")
    with store._engine.connect() as connection:
        assert connection.execute(sa.text(ORDERED_DOCS_QUERY)).all() == before
    assert memory.read(path) is None


def test_memory_edit_concurrent_changes_are_not_lost(
    store: SqlAlchemyBetaFactoryStore, project: str
) -> None:
    """A second edit attempted while the first holds its write lock must see its commit."""
    memory = ProjectMemory(store, project)
    path = "/project/concurrent"
    memory.write(path, "first: pending\nsecond: pending")
    first_locked, second_started = threading.Event(), threading.Event()
    worker = threading.local()

    def hold_first_update(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if worker.line == "second" and (
            statement.lstrip().upper().startswith("BEGIN IMMEDIATE")
            or "FOR UPDATE" in statement.upper()
        ):
            second_started.set()
        if statement.lstrip().upper().startswith("UPDATE BETA_FACTORY_DOCS"):
            if not first_locked.is_set():
                first_locked.set()
                assert second_started.wait(10)

    def edit_line(line: str) -> dict[str, str | int]:
        with workspace_scope(0):
            worker.line = line
            if line == "second":
                assert first_locked.wait(10)
            return memory.edit(
                path, [{"old_text": f"{line}: pending", "new_text": f"{line}: done"}]
            )

    sa.event.listen(store._engine, "before_cursor_execute", hold_first_update)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(edit_line, "first")
            second = executor.submit(edit_line, "second")
            assert first.result(timeout=20)["bytes"] == len("first: done\nsecond: pending")
            assert second.result(timeout=20)["bytes"] == len("first: done\nsecond: done")
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", hold_first_update)
    assert memory.read(path) == {"path": path, "text": "first: done\nsecond: done"}
