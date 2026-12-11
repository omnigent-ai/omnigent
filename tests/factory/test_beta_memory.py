"""Memory byte limits and canonical paths preserve stored content."""

from __future__ import annotations

import pytest

from omnigent.factory.beta.memory import (
    MAX_TEXT_BYTES,
    ProjectMemory,
    validate_path,
)
from omnigent.factory.beta.store import BetaCapError, BetaStoreError, SqlAlchemyBetaFactoryStore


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
