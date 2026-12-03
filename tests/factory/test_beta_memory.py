"""Memory paths, storage, bounded scans and isolation on the real beta store."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from omnigent.factory.beta.memory import (
    MAX_TEXT_BYTES,
    SNIPPET_CHARS,
    MemoryList,
    MemorySearch,
    ProjectMemory,
    memory_key,
    validate_path,
)
from omnigent.factory.beta.store import BetaCapError, BetaStoreError, SqlAlchemyBetaFactoryStore
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import FakeClock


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
    with pytest.raises(BetaStoreError):
        validate_path(path)


def test_round_trip_keeps_shared_roles_and_projects_separate(
    store: SqlAlchemyBetaFactoryStore, project: str
) -> None:
    memory = ProjectMemory(store, project)
    paths = ["/project/notes", "/identities/role-a/notes", "/identities/role-b/notes"]
    for path in paths:
        assert memory.write(path, path) == {"path": path, "text": path}
        doc = store.get_doc(project, "memory", memory_key(path))
        assert doc is not None and doc.payload == {"v": 1, "path": path, "text": path}
        assert len(doc.key) == 32 and path not in doc.key
        assert memory.read(path) == {"path": path, "text": path}
    other = ProjectMemory(store, uuid.uuid4().hex)
    assert other.read(paths[0]) is None
    assert memory.list_entries(MemoryList(path_prefix="/project"))["entries"] == [
        {"path": paths[0], "snippet": paths[0]}
    ]
    assert memory.list_entries(MemoryList(path_prefix="/identities/role-a"))["entries"] == [
        {"path": paths[1], "snippet": paths[1]}
    ]
    assert memory.write(paths[0], "replacement")["text"] == "replacement"
    assert memory.delete(paths[0]) is True
    assert memory.delete(paths[0]) is False
    assert memory.read(paths[0]) is None


def test_utf8_text_limit_and_unreadable_versions(
    store: SqlAlchemyBetaFactoryStore, project: str
) -> None:
    memory = ProjectMemory(store, project)
    text = "é" * (MAX_TEXT_BYTES // 2)
    assert memory.write("/project/limit", text)["text"] == text
    with pytest.raises(BetaCapError) as error:
        memory.write("/project/limit", text + "é")
    assert error.value.cap == MAX_TEXT_BYTES
    assert memory.read("/project/limit")["text"] == text
    for index, payload in enumerate(
        [
            {"v": 2, "path": "/project/future", "text": "skip"},
            {"v": 1, "path": "/project/bad", "text": 42},
            {"v": 1, "path": "/project/wrong-hash", "text": "skip"},
        ]
    ):
        store.put_doc(project, "memory", f"{index:032x}", payload)
    assert len(memory.list_entries(MemoryList())["entries"]) == 1
    assert memory.search(MemorySearch(query="skip")) == []


def test_search_and_list_scan_pages_and_keep_snippets_bounded(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory = ProjectMemory(store, project)
    for index in range(220):
        clock.now += 1
        memory.write(f"/project/area/{index}", "x" * 300 + "Straße NEEDLE " + "y" * 300)
    memory.write("/project/area-other/note", "needle")
    pages: list[dict[str, Any]] = []
    original = store.list_docs

    def record(*args: Any, **kwargs: Any) -> Any:
        pages.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "list_docs", record)
    hits = memory.search(
        MemorySearch(query="STRASSE needle", path_prefix="/project/area", limit=50)
    )
    assert len(hits) == 50
    assert all(len(hit["snippet"]) <= SNIPPET_CHARS and "NEEDLE" in hit["snippet"] for hit in hits)
    pages.clear()
    with recorded_statements(engines=[store._engine]) as statements:
        assert memory.search(MemorySearch(query="no match")) == []
    assert len(pages) == 3
    assert all(page["limit"] <= 99 for page in pages)
    assert pages[0]["after"] is None and all(page["after"] for page in pages[1:])
    assert len([statement for statement in statements if "SELECT" in statement]) == 3
    assert all("LIMIT" in statement for statement in statements if "SELECT" in statement)
    paths, token = [], None
    while True:
        page = memory.list_entries(
            MemoryList(path_prefix="/project/area", page_token=token, page_size=37)
        )
        paths.extend(entry["path"] for entry in page["entries"])
        token = page["next_page_token"]
        if token is None:
            break
    assert len(paths) == len(set(paths)) == 220
    with pytest.raises(BetaStoreError, match="token"):
        memory.list_entries(MemoryList(page_token="not-a-cursor"))


def test_closed_gate_runs_no_beta_statement(
    store: SqlAlchemyBetaFactoryStore, project: str, closed: set[str]
) -> None:
    memory = ProjectMemory(store, project)
    memory.write("/project/note", "saved")
    closed.add(project)
    with recorded_statements(engines=[store._engine]) as statements:
        assert memory.read("/project/note") is None
        assert memory.delete("/project/note") is False
        assert memory.list_entries(MemoryList())["entries"] == []
        assert memory.search(MemorySearch(query="saved")) == []
        with pytest.raises(BetaStoreError, match="unavailable"):
            memory.write("/project/note", "new")
    assert statements == []
