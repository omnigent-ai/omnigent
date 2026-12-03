"""Memory paths, storage, bounded scans and isolation on the real beta store."""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from omnigent.factory.beta.memory import (
    MAX_TEXT_BYTES,
    SCAN_FACTOR,
    SCAN_PAGE,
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
    assert memory.search(MemorySearch(query="skip"))["hits"] == []


def test_search_and_list_scan_pages_and_keep_snippets_bounded(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory = ProjectMemory(store, project)
    area, rare = set(), set()
    for index in range(220):
        clock.now += 1
        path = f"/project/area/{index}"
        text = "x" * 300 + "Straße NEEDLE " + "y" * 300
        if index % 11 == 0:
            text += " rare-term"
            rare.add(path)
        memory.write(path, text)
        area.add(path)
    clock.now += 1
    memory.write("/project/area-other/note", "needle rare-term")
    clock.now += 1
    memory.write("/project/sparse/note", "the only sparse note")
    total = len(area) + 2
    reads: list[int] = []
    original = store.list_docs

    def record(*args: Any, **kwargs: Any) -> Any:
        reads.append(kwargs["limit"])
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "list_docs", record)

    def walk(
        request: Callable[[str | None], dict[str, Any]], results: str, size: int
    ) -> tuple[list[dict[str, str]], int, int]:
        """Follow the page tokens to the end, checking that no request reads more
        than its budget. Returns the results, the requests and the empty pages."""
        found: list[dict[str, str]] = []
        token, requests, empty = None, 0, 0
        while True:
            reads.clear()
            with recorded_statements(engines=[store._engine]) as statements:
                page = request(token)
            selects = [statement for statement in statements if "SELECT" in statement]
            assert sum(reads) <= size * SCAN_FACTOR and max(reads) <= SCAN_PAGE
            assert len(selects) == len(reads) <= math.ceil(size * SCAN_FACTOR / SCAN_PAGE)
            assert all("LIMIT" in statement for statement in selects)
            assert len(page[results]) <= size
            found += page[results]
            requests += 1
            token = page["next_page_token"]
            if token is None:
                return found, requests, empty
            empty += not page[results]

    # More matches than fit on one page: every one comes back once, and none from
    # /project/area-other, whose path only shares a prefix with /project/area.
    hits, _, _ = walk(
        lambda token: memory.search(
            MemorySearch(
                query="STRASSE needle", path_prefix="/project/area", limit=50, page_token=token
            )
        ),
        "hits",
        50,
    )
    assert len(hits) == len({hit["path"] for hit in hits}) == len(area)
    assert {hit["path"] for hit in hits} == area
    assert all(len(hit["snippet"]) <= SNIPPET_CHARS and "NEEDLE" in hit["snippet"] for hit in hits)
    # A term in one entry of eleven, on small pages.
    hits, _, _ = walk(
        lambda token: memory.search(
            MemorySearch(query="RARE-TERM", path_prefix="/project/area", limit=3, page_token=token)
        ),
        "hits",
        3,
    )
    assert len(hits) == len(rare) and {hit["path"] for hit in hits} == rare
    # A term that's nowhere: each request reads only its own budget and continues
    # where the previous one stopped, so the walk ends after one pass.
    hits, requests, empty = walk(
        lambda token: memory.search(MemorySearch(query="no match", limit=1, page_token=token)),
        "hits",
        1,
    )
    assert hits == [] and requests == math.ceil(total / SCAN_FACTOR) and empty == requests - 1
    # A sparse prefix: empty pages still return a token, and the one entry is found once.
    entries, requests, empty = walk(
        lambda token: memory.list_entries(
            MemoryList(path_prefix="/project/sparse", page_size=1, page_token=token)
        ),
        "entries",
        1,
    )
    assert [entry["path"] for entry in entries] == ["/project/sparse/note"]
    assert requests >= 2 and empty >= 1
    # A prefix that holds nothing reads one budget, then returns no entries and a token.
    reads.clear()
    absent = memory.list_entries(MemoryList(path_prefix="/project/absent", page_size=1))
    assert absent["entries"] == [] and absent["next_page_token"] is not None
    assert reads == [SCAN_FACTOR]
    entries, _, _ = walk(
        lambda token: memory.list_entries(
            MemoryList(path_prefix="/project/area", page_token=token, page_size=37)
        ),
        "entries",
        37,
    )
    assert len(entries) == len({entry["path"] for entry in entries}) == len(area)
    # A token continues only the list or search it came from.
    list_token = memory.list_entries(MemoryList(path_prefix="/project/area", page_size=1))[
        "next_page_token"
    ]
    search_token = memory.search(MemorySearch(query="needle", limit=1))["next_page_token"]
    assert list_token is not None and search_token is not None
    for refused in [
        lambda: memory.list_entries(MemoryList(path_prefix="/project", page_token=list_token)),
        lambda: memory.search(
            MemorySearch(query="needle", path_prefix="/project/area", page_token=list_token)
        ),
        lambda: memory.search(MemorySearch(query="other", page_token=search_token)),
        lambda: memory.list_entries(MemoryList(page_token=search_token)),
    ]:
        with pytest.raises(BetaStoreError, match="other filters"):
            refused()
    # Case doesn't change what a search matches, so it doesn't change its token either.
    assert memory.search(MemorySearch(query="NEEDLE", limit=1, page_token=search_token))["hits"]
    for malformed in ["not-a-cursor", list_token[:-2], "g" + list_token[1:]]:
        with pytest.raises(BetaStoreError, match="Malformed memory page token"):
            memory.list_entries(MemoryList(path_prefix="/project/area", page_token=malformed))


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
        assert memory.search(MemorySearch(query="saved"))["hits"] == []
        with pytest.raises(BetaStoreError, match="unavailable"):
            memory.write("/project/note", "new")
    assert statements == []
