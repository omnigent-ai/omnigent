"""The session backend's host folder browsing over the SDK."""

from __future__ import annotations

from typing import Any

import pytest
from omnigent_client import LaunchHost, OmnigentError
from omnigent_client._sessions import HostDirectoryEntry, HostDirectoryPage

from omnigent.ahp.backend import (
    ClientSessionBackend,
    DirectoryEntry,
    ModelOption,
    PathDeniedError,
    PathNotFoundError,
)


class _Sessions:
    def __init__(self, tree: dict[str, list[HostDirectoryEntry]], page_size: int = 2) -> None:
        self.tree = tree
        self.page_size = page_size
        self.calls: list[tuple[str, str, str | None]] = []
        self.hosts = [LaunchHost("host_busy", "busy", False), LaunchHost("host_1", "laptop")]
        self.model_calls: list[str] = []
        self.read_state: list[tuple[str, int, bool]] = []

    async def list_host_model_options(self, host_id: str, harness: str) -> list[dict[str, Any]]:
        self.model_calls.append(harness)
        if harness == "codex":
            raise OmnigentError("host can't list models", status_code=409)
        return [{"id": "opus", "displayName": "Opus"}, {"id": "haiku"}, {"displayName": "x"}]

    async def set_read_state(self, session_id: str, *, last_seen: int, unread: bool) -> None:
        self.read_state.append((session_id, last_seen, unread))

    async def list_launch_hosts(self) -> list[LaunchHost]:
        return self.hosts

    async def list_host_directory(
        self, host_id: str, path: str = "~", *, limit: int = 200, after: str | None = None
    ) -> HostDirectoryPage:
        self.calls.append((host_id, path, after))
        if path == "/Users/other":
            raise OmnigentError("not your host", status_code=403)
        if path not in self.tree:
            raise OmnigentError("path does not exist", status_code=404)
        entries = self.tree[path]
        start = 0 if after is None else [e.path for e in entries].index(after) + 1
        size = min(limit, self.page_size)
        page = entries[start : start + size]
        return HostDirectoryPage(entries=page, has_more=start + size < len(entries))


class _Client:
    def __init__(self, sessions: _Sessions) -> None:
        self.sessions = sessions


def _entry(path: str, kind: str = "directory", size: int | None = None) -> HostDirectoryEntry:
    return HostDirectoryEntry(name=path.rsplit("/", 1)[-1], path=path, type=kind, bytes=size)


@pytest.fixture
def sessions() -> _Sessions:
    home = [
        _entry("/Users/dev/a"),
        _entry("/Users/dev/b"),
        _entry("/Users/dev/notes.txt", "file", 12),
        _entry("/Users/dev/socket", "other"),
    ]
    return _Sessions({"~": home, "/Users/dev": home, "/Users/dev/a": []})


def _backend(sessions: _Sessions) -> ClientSessionBackend:
    client: Any = _Client(sessions)
    return ClientSessionBackend(client)


async def test_home_folder_comes_from_the_first_launchable_host(sessions: _Sessions) -> None:
    folder = await _backend(sessions).default_directory()

    assert folder == "/Users/dev"
    assert sessions.calls == [("host_1", "~", None)]


async def test_listing_reads_every_page_and_reports_other_kinds_as_files(
    sessions: _Sessions,
) -> None:
    entries = await _backend(sessions).list_directory("/Users/dev")

    assert [(e.name, e.type) for e in entries] == [
        ("a", "directory"),
        ("b", "directory"),
        ("notes.txt", "file"),
        ("socket", "file"),
    ]
    assert [after for _, _, after in sessions.calls] == [None, "/Users/dev/b"]


async def test_stat_and_errors(sessions: _Sessions) -> None:
    backend = _backend(sessions)

    folder = await backend.stat_path("/Users/dev/a")
    file = await backend.stat_path("/Users/dev/notes.txt")
    with pytest.raises(PathNotFoundError):
        await backend.stat_path("/Users/dev/gone")
    with pytest.raises(PathDeniedError):
        await backend.list_directory("/Users/other")

    assert folder == DirectoryEntry(name="a", type="directory")
    assert file == DirectoryEntry(name="notes.txt", type="file", size=12)


async def test_no_host_means_nothing_to_browse(sessions: _Sessions) -> None:
    sessions.hosts = []
    backend = _backend(sessions)

    assert await backend.default_directory() is None
    with pytest.raises(PathNotFoundError):
        await backend.list_directory("/Users/dev")


async def test_model_options_are_cached_per_harness(sessions: _Sessions) -> None:
    backend = _backend(sessions)

    first = await backend.model_options("claude-sdk")
    again = await backend.model_options("claude-sdk")
    unsupported = await backend.model_options("codex")

    assert first == [ModelOption("opus", "Opus"), ModelOption("haiku", "haiku")]
    assert again == first
    assert unsupported == []
    assert sessions.model_calls == ["claude-sdk", "codex"]


async def test_marking_unread_sets_last_seen_before_the_last_change(sessions: _Sessions) -> None:
    backend = _backend(sessions)

    await backend.set_read("conv_1", read=False, updated_at=1767225600)
    await backend.set_read("conv_1", read=True, updated_at=1767225600)

    assert sessions.read_state[0] == ("conv_1", 1767225599, True)
    assert sessions.read_state[1][2] is False
