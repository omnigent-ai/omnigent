"""Tests for :mod:`omnigent.runtime.filesystem_registry`.

Covers the ``list_changed_files`` merge logic for :class:`AgentEditFilesystemRegistry`
— specifically the invariant that a file first created in a session keeps status
``"created"`` even when subsequently edited within the same session.

Also covers ``seed_snapshot``, ``get_baseline`` for both implementations, and
``_normalize_path``.

Events are injected via :func:`_inject`, which calls :meth:`record_change` on
the registry so tests exercise the same code path as real tool calls.
"""

import asyncio
import itertools
import os
import shutil
import subprocess
from collections import Counter
from contextlib import nullcontext, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from omnigent.runtime import filesystem_registry
from omnigent.runtime.filesystem_registry import (
    _CURSOR_PLUMBING_PATHS,
    AgentEditFilesystemRegistry,
    GitFilesystemRegistry,
    GitStatusUnavailable,
    MultiRepositoryFilesystemRegistry,
    _count_untracked_lines,
    _git_timeout_seconds,
    _normalize_path,
    _parse_git_porcelain_line,
    _unquote_git_path,
    create_filesystem_registry,
    detect_git_root,
)


def _inject(
    registry: AgentEditFilesystemRegistry,
    path: str,
    operation: str,
    conv_id: str,
) -> None:
    """Inject a synthetic file-change event into *registry* via :meth:`record_change`.

    Uses the public API so tests exercise the same recording path as real
    tool calls, rather than writing directly to internal state.

    :param registry: The registry to inject into.
    :param path: Relative file path, e.g. ``"src/foo.py"``.
    :param operation: One of ``"created"``, ``"modified"``, ``"deleted"``.
    :param conv_id: The session to attribute the event to,
        e.g. ``"conv_abc123"``.
    """
    registry.record_change(path, operation, conv_id)


@pytest.fixture
def registry(tmp_path: Path) -> AgentEditFilesystemRegistry:
    """An :class:`AgentEditFilesystemRegistry` rooted at a fresh temp directory.

    :param tmp_path: pytest's built-in temporary directory fixture.
    :returns: An :class:`AgentEditFilesystemRegistry` instance with in-memory
        event tracking (no persistence).
    """
    return AgentEditFilesystemRegistry(watch_path=tmp_path)


def test_created_then_modified_shows_added(registry: AgentEditFilesystemRegistry) -> None:
    """A file created and then edited in the same session must show status ``"created"``.

    Regression test for the bug where a ``"modified"`` event (later timestamp)
    would overwrite the ``"created"`` event in the merge, causing the file
    viewer to display ``"modified"`` instead of ``"created"`` for a newly created file.
    """
    conv_id = "conv_test_created_modified"
    _inject(registry, "trip.md", "created", conv_id)
    _inject(registry, "trip.md", "modified", conv_id)

    results = registry.list_changed_files(conv_id, limit=10)

    # Exactly one record should appear for trip.md.
    assert len(results) == 1, (
        f"Expected 1 record for trip.md, got {len(results)}. "
        "Duplicate entries suggest the dedup merge didn't fire."
    )

    # Status must be "created" — the file is new to this session regardless of edits.
    # If "modified", the modified event overwrote the created event (the bug).
    assert results[0]["status"] == "created", (
        f"Expected status 'created' (file is newly created this session), "
        f"got '{results[0]['status']}'. "
        "A 'M' result means the modified event incorrectly replaced the created event."
    )
    assert results[0]["path"] == "trip.md"


def test_modified_only_shows_modified(registry: AgentEditFilesystemRegistry) -> None:
    """A file that was only ever modified (pre-existing) shows status ``"modified"``."""
    conv_id = "conv_test_modified_only"
    _inject(registry, "existing.md", "modified", conv_id)

    results = registry.list_changed_files(conv_id, limit=10)

    # Exactly one record — the single injected event for existing.md.
    # More than 1 would mean dedup is broken; 0 would mean the event was filtered.
    assert len(results) == 1
    # Pre-existing file touched in this session should remain "modified".
    assert results[0]["status"] == "modified", (
        f"Expected status 'modified' for a pre-existing modified file, "
        f"got '{results[0]['status']}'."
    )


def test_created_then_deleted_is_hidden(registry: AgentEditFilesystemRegistry) -> None:
    """A file created and then deleted in the same session must not appear at all.

    The file never existed before the session started, and it is gone now —
    from the user's perspective it never existed.  Showing it as ``"D"``
    would be misleading because there is nothing to diff or open.
    """
    conv_id = "conv_test_created_deleted"
    _inject(registry, "gone.md", "created", conv_id)
    _inject(registry, "gone.md", "deleted", conv_id)

    results = registry.list_changed_files(conv_id, limit=10)

    assert results == [], (
        f"Expected no results for a file created then deleted this session, got {results}. "
        "A file that never existed before the session and is now gone should be hidden."
    )


def test_ephemeral_files_are_suppressed(registry: AgentEditFilesystemRegistry) -> None:
    """Ephemeral process-artifact files must never appear in the Files panel.

    Patterns like ``*.tmp``, ``*.tmp.*``, ``*~``, ``*.swp``, ``*.swo``,
    and ``#*#`` are write-temp / editor-artifact files that no user wants
    to see.  They must be filtered regardless of ``.gitignore`` content.
    """
    conv_id = "conv_test_ephemeral"

    # Inject one event per ephemeral pattern; also inject a real file to
    # confirm the filter is selective.
    ephemeral_files = [
        "pyproject.toml.tmp.12345",  # write-then-rename temp (uv, pip, …)
        "pyproject.toml.tmp",  # plain *.tmp
        "notes.md~",  # editor backup
        ".main.py.swp",  # vim swap
        ".main.py.swo",  # vim secondary swap
        "#README.md#",  # Emacs auto-save
    ]
    hidden = [*ephemeral_files, *sorted(_CURSOR_PLUMBING_PATHS)]
    for f in hidden:
        _inject(registry, f, "created", conv_id)
    # The user's own .cursor content is not plumbing.
    _inject(registry, ".cursor/rules/style.md", "created", conv_id)
    _inject(registry, "real_file.md", "created", conv_id)

    results = registry.list_changed_files(conv_id, limit=50)
    paths = [r["path"] for r in results]

    assert sorted(paths) == [".cursor/rules/style.md", "real_file.md"], (
        f"Expected only the real files, got {paths}. "
        "Ephemeral artifacts and Omnigent's .cursor plumbing must be suppressed."
    )
    for f in hidden:
        assert registry.get_changed_file(conv_id, f) is None, f


def test_created_modified_multiple_times_stays_added(
    registry: AgentEditFilesystemRegistry,
) -> None:
    """Multiple edits after creation must not degrade the ``"created"`` status."""
    conv_id = "conv_test_multi_edit"
    _inject(registry, "notes.md", "created", conv_id)
    _inject(registry, "notes.md", "modified", conv_id)
    _inject(registry, "notes.md", "modified", conv_id)
    _inject(registry, "notes.md", "modified", conv_id)

    results = registry.list_changed_files(conv_id, limit=10)

    assert len(results) == 1
    # Three subsequent edits must not degrade the status from "created" to "modified".
    assert results[0]["status"] == "created", (
        f"Expected status 'created' after multiple edits to a newly created file, "
        f"got '{results[0]['status']}'."
    )


def test_modified_then_deleted_shows_deleted(registry: AgentEditFilesystemRegistry) -> None:
    """A pre-existing file that is modified then deleted must show status ``"deleted"``.

    Exercises the ``_net_operation("modified", "deleted") -> "deleted"`` branch.
    If this fails with ``"modified"``, the deleted-event handling is not overriding the
    earlier modified event.
    """
    conv_id = "conv_test_modified_deleted"
    _inject(registry, "removed.md", "modified", conv_id)
    _inject(registry, "removed.md", "deleted", conv_id)

    results = registry.list_changed_files(conv_id, limit=10)

    assert len(results) == 1, f"Expected 1 record for removed.md, got {len(results)}."
    assert results[0]["status"] == "deleted", (
        f"Expected status 'deleted' for a pre-existing file that was deleted, "
        f"got '{results[0]['status']}'. "
        "A 'M' result means the deleted event did not override the modified event."
    )
    assert results[0]["path"] == "removed.md"


def test_deleted_then_created_shows_modified(registry: AgentEditFilesystemRegistry) -> None:
    """A file deleted then recreated in the same session shows status ``"modified"``.

    Exercises the ``_net_operation("deleted", "created") -> "modified"`` branch:
    the file existed before the session, was removed, then put back — the net
    effect from the user's perspective is a modification of a pre-existing file.
    If this fails with ``"created"``, the replace-within-session path is broken.
    """
    conv_id = "conv_test_deleted_created"
    _inject(registry, "replaced.md", "deleted", conv_id)
    _inject(registry, "replaced.md", "created", conv_id)

    results = registry.list_changed_files(conv_id, limit=10)

    assert len(results) == 1, f"Expected 1 record for replaced.md, got {len(results)}."
    assert results[0]["status"] == "modified", (
        f"Expected status 'modified' for a file deleted then recreated this session, "
        f"got '{results[0]['status']}'. "
        "An 'A' result means the replace-within-session case is mis-classified as new."
    )
    assert results[0]["path"] == "replaced.md"


def test_session_isolation_events_not_shared_between_sessions(
    registry: AgentEditFilesystemRegistry,
) -> None:
    """Events recorded for session A must not appear when querying session B.

    With per-session event lists, isolation is guaranteed by the data structure:
    record_change attributes events to a specific session, so another session
    can never see them.
    """
    conv_a = "conv_isolation_A"
    conv_b = "conv_isolation_B"

    # Record an event attributed to session A only.
    _inject(registry, "shared.md", "modified", conv_a)

    results_a = registry.list_changed_files(conv_a, limit=10)
    results_b = registry.list_changed_files(conv_b, limit=10)

    # Session A must see its own event.
    assert any(r["path"] == "shared.md" for r in results_a), (
        f"Session A should see 'shared.md' (its own event), but results_a = {results_a}."
    )
    # Session B must see nothing — the event was attributed to session A.
    assert results_b == [], (
        f"Session B should see no events (no events attributed to it), "
        f"but results_b = {results_b}. "
        "Per-session isolation is broken."
    )


def test_limit_parameter_caps_results(registry: AgentEditFilesystemRegistry) -> None:
    """``list_changed_files`` honours the ``limit`` parameter.

    Injecting more files than the limit must not return more records
    than requested.
    """
    conv_id = "conv_test_limit"

    # Inject 5 distinct files.
    for i in range(5):
        _inject(registry, f"file_{i}.md", "created", conv_id)

    results = registry.list_changed_files(conv_id, limit=3)

    # At most 3 records must be returned.
    assert len(results) <= 3, (
        f"Expected at most 3 results with limit=3, got {len(results)}. "
        "The limit parameter is not being respected."
    )


# ── seed_snapshot / get_baseline ─────────────────────────────────────────────


def test_seed_snapshot_stores_content(tmp_path: Path) -> None:
    """``seed_snapshot`` persists content that ``get_baseline`` returns on a non-git workspace.

    The registry is rooted at ``tmp_path`` which is not a git repo, so
    ``get_baseline`` must fall back to the in-memory snapshot dict.
    Failure here means either ``seed_snapshot`` is not writing to
    ``_snapshots`` or ``get_baseline`` is not reading from it.
    """
    reg = AgentEditFilesystemRegistry(watch_path=tmp_path)

    reg.seed_snapshot("foo.py", "original")

    result = reg.get_baseline("foo.py")
    # get_baseline must return exactly what seed_snapshot stored.
    # None here means the snapshot was not persisted or the key was normalised
    # differently between seed_snapshot and get_baseline.
    assert result == "original", (
        f"Expected 'original', got {result!r}. "
        "seed_snapshot did not persist the content or get_baseline could not retrieve it."
    )


def test_seed_snapshot_is_no_op_if_already_exists(tmp_path: Path) -> None:
    """A second ``seed_snapshot`` call with different content must not overwrite the first.

    First-write-wins semantics guarantee that the snapshot always reflects
    the state *before* the very first write — subsequent writes should not
    corrupt it.  Failure means the guard ``if norm not in self._snapshots``
    is missing or broken.
    """
    reg = AgentEditFilesystemRegistry(watch_path=tmp_path)

    reg.seed_snapshot("bar.py", "first")
    reg.seed_snapshot("bar.py", "second")  # must be a no-op

    result = reg.get_baseline("bar.py")
    # Must still be 'first' — the second call must not overwrite.
    assert result == "first", (
        f"Expected 'first' (first-write-wins), got {result!r}. "
        "The second seed_snapshot call overwrote the first snapshot."
    )


def test_get_baseline_returns_none_when_no_snapshot(tmp_path: Path) -> None:
    """``get_baseline`` returns ``None`` when no snapshot exists and there is no git repo.

    Verifies the non-git fallback path ends with ``_snapshots.get(norm)``
    which returns ``None`` for an unknown key.  Failure (returning a non-None
    value) would mean a phantom baseline is being manufactured.
    """
    reg = AgentEditFilesystemRegistry(watch_path=tmp_path)

    result = reg.get_baseline("never_seeded.py")
    # No snapshot, no git → must return None.
    assert result is None, f"Expected None (no snapshot, no git), got {result!r}."


@pytest.mark.parametrize("operation,original", [("created", ""), ("modified", None)])
@pytest.mark.asyncio
async def test_first_observation_preserves_known_or_unknown_original(
    tmp_path: Path, operation: str, original: str | None
) -> None:
    registry = AgentEditFilesystemRegistry(tmp_path)
    assert registry.needs_snapshot("file.txt")
    registry.record_change("file.txt", operation, "session")
    registry.seed_snapshot("file.txt", "intermediate", session_id="session")
    assert registry.revert_generation("file.txt", session_id="session") is None
    await registry.record_tracked_change(
        "file.txt", "modified", "session", AsyncMock(return_value="intermediate")
    )
    assert not registry.needs_snapshot("file.txt")
    assert registry.get_baseline("file.txt") == original
    assert [entry["status"] for entry in registry.list_changed_files("session", limit=10)] == [
        operation
    ]
    registry.unregister_conversation("session")
    assert registry.needs_snapshot("file.txt")


@pytest.mark.parametrize(
    "original,changes,statuses",
    [
        pytest.param("a\n", [("modified", "b\n"), ("modified", "a\n")], [], id="reverted"),
        pytest.param("a\n", [("modified", "a\n")], [], id="unchanged"),
        pytest.param("a\n", [("deleted", None), ("created", "a\n")], [], id="recreated"),
        pytest.param(
            "a\nb\n",
            [("modified", "x\ny\n"), ("modified", "a\ny\n")],
            ["modified"],
            id="partially-reverted",
        ),
        pytest.param(
            "a\n", [("modified", "b\n"), ("modified", None)], ["modified"], id="text-not-read"
        ),
        pytest.param(
            "a\n",
            [("modified", "b\n"), ("modified", "a\n"), ("modified", "c\n")],
            ["modified"],
            id="changed-after-revert",
        ),
        pytest.param(
            None, [("modified", "b\n"), ("modified", "a\n")], ["modified"], id="unknown-original"
        ),
        pytest.param(
            "", [("created", "b\n"), ("modified", "")], ["created"], id="created-emptied"
        ),
        pytest.param("", [("modified", "b\n"), ("modified", "")], [], id="empty-original"),
    ],
)
@pytest.mark.asyncio
async def test_tracked_change_restoring_the_session_original_leaves_changes(
    tmp_path: Path,
    original: str | None,
    changes: list[tuple[str, str | None]],
    statuses: list[str],
) -> None:
    registry = AgentEditFilesystemRegistry(tmp_path)
    registry.seed_snapshot("file.txt", original, session_id="session")
    for operation, current_text in changes:
        read_text = AsyncMock(return_value=current_text)
        await registry.record_tracked_change("file.txt", operation, "session", read_text)
        if operation == "deleted":
            read_text.assert_not_awaited()
    listed = registry.list_changed_files("session", limit=10)
    assert [entry["status"] for entry in listed] == statuses


@pytest.mark.parametrize("newer_operation", ["modified", "deleted"])
@pytest.mark.asyncio
async def test_revert_read_overtaken_by_a_newer_change_keeps_the_path(
    tmp_path: Path, newer_operation: str
) -> None:
    registry = AgentEditFilesystemRegistry(tmp_path)
    registry.seed_snapshot("file.txt", "a\n", session_id="session")
    await registry.record_tracked_change(
        "file.txt", "modified", "session", AsyncMock(return_value="b\n")
    )

    async def read_then_let_another_writer_record() -> str:
        registry.record_change("file.txt", newer_operation, "session")
        return "a\n"

    await registry.record_tracked_change(
        "file.txt", "modified", "session", read_then_let_another_writer_record
    )
    listed = registry.list_changed_files("session", limit=10)
    assert [entry["status"] for entry in listed] == [newer_operation]

    await registry.record_tracked_change(
        "file.txt", "modified", "session", AsyncMock(return_value="a\n")
    )
    assert registry.list_changed_files("session", limit=10) == []


@pytest.mark.asyncio
async def test_unreadable_original_stays_unknown_after_a_concurrent_seed(tmp_path: Path) -> None:
    registry = AgentEditFilesystemRegistry(tmp_path)
    registry.seed_snapshot("file.txt", None, session_id="session")
    # A second writer reads the first writer's result before it is recorded.
    registry.seed_snapshot("file.txt", "m\n", session_id="session")
    read = AsyncMock(return_value="m\n")
    for _ in range(2):
        await registry.record_tracked_change("file.txt", "modified", "session", read)
    read.assert_not_awaited()
    listed = registry.list_changed_files("session", limit=10)
    assert [entry["status"] for entry in listed] == ["modified"]


@pytest.mark.asyncio
async def test_cancelled_revert_read_still_records_the_change(tmp_path: Path) -> None:
    registry = AgentEditFilesystemRegistry(tmp_path)
    registry.seed_snapshot("file.txt", "a\n", session_id="session")
    read_started = asyncio.Event()

    async def read_until_cancelled() -> str | None:
        read_started.set()
        await asyncio.Event().wait()
        return "a\n"

    record = asyncio.create_task(
        registry.record_tracked_change("file.txt", "modified", "session", read_until_cancelled)
    )
    await read_started.wait()
    record.cancel()
    with pytest.raises(asyncio.CancelledError):
        await record
    listed = registry.list_changed_files("session", limit=10)
    assert [entry["status"] for entry in listed] == ["modified"]


@pytest.mark.asyncio
async def test_each_session_reverts_to_the_original_it_saw(tmp_path: Path) -> None:
    registry = AgentEditFilesystemRegistry(tmp_path)

    async def record(session_id: str, current_text: str) -> None:
        await registry.record_tracked_change(
            "file.txt", "modified", session_id, AsyncMock(return_value=current_text)
        )

    registry.seed_snapshot("file.txt", "a\n", session_id="first")
    await record("first", "b\n")
    registry.seed_snapshot("file.txt", "b\n", session_id="second")
    await record("second", "a\n")

    assert len(registry.list_changed_files("second", limit=10)) == 1
    await record("second", "b\n")
    assert registry.list_changed_files("second", limit=10) == []
    assert len(registry.list_changed_files("first", limit=10)) == 1
    assert registry.get_baseline("file.txt") == "a\n"

    registry.unregister_conversation("first")
    assert registry.revert_generation("file.txt", session_id="first") is None
    assert registry.revert_generation("file.txt", session_id="second") is not None


def test_get_baseline_returns_snapshot_for_non_git_workspace(tmp_path: Path) -> None:
    """``get_baseline`` returns the snapshot seeded via ``seed_snapshot`` in a non-git workspace.

    Redundant with ``test_seed_snapshot_stores_content`` but explicitly
    documents the non-git dispatch path of ``get_baseline``.  Both tests
    cover the same branch so that if either regresses the failure message
    clearly names the failing path.
    """
    reg = AgentEditFilesystemRegistry(watch_path=tmp_path)

    reg.seed_snapshot("src/lib.py", "lib original")

    result = reg.get_baseline("src/lib.py")
    # Must match what was seeded — proves the non-git snapshot fallback works.
    assert result == "lib original", (
        f"Expected 'lib original', got {result!r}. "
        "Non-git get_baseline fallback is not returning the seeded snapshot."
    )


def _git_env() -> dict[str, str]:
    """Build an env dict with dummy git identity to avoid 'user.email' errors.

    :returns: Copy of the current environment with GIT_AUTHOR_* and
        GIT_COMMITTER_* set to safe dummy values.
    """
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }


def test_get_baseline_uses_git_show_for_committed_file(tmp_path: Path) -> None:
    """``get_baseline`` returns committed content via ``git show HEAD:<path>`` in a git workspace.

    Uses a real git repo initialised in ``tmp_path`` so the subprocess
    codepath is fully exercised.  Failure means either ``_git_root`` was
    not detected or the ``git show`` invocation returned wrong content.
    """
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)
    (tmp_path / "committed.py").write_text("committed content")
    subprocess.run(
        ["git", "add", "committed.py"], cwd=tmp_path, check=True, capture_output=True, env=env
    )
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        env=env,
    )

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)

    result = reg.get_baseline("committed.py")
    # Must return exactly what was committed — confirms git show is being called
    # and its stdout is decoded correctly.
    assert result == "committed content", (
        f"Expected 'committed content', got {result!r}. "
        "get_baseline did not return the committed file content via git show."
    )


def test_get_baseline_returns_none_for_new_untracked_file(tmp_path: Path) -> None:
    """``get_baseline`` returns ``None`` for a file that is not tracked in git.

    Uses a real ``GitFilesystemRegistry`` so the git show subprocess path is
    fully exercised.  An empty commit ensures HEAD exists so that
    ``git show HEAD:<path>`` fails cleanly (non-zero exit) rather than
    erroring on a missing HEAD ref.  Failure (returning non-None) would
    mean git show returned exit 0 for an untracked file.
    """
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)
    # Create HEAD via an empty commit so `git show HEAD:<path>` fails cleanly.
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "init"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        env=env,
    )

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)

    result = reg.get_baseline("untracked.py")
    # untracked.py is not in git — git show must return non-zero, so None.
    assert result is None, (
        f"Expected None for an untracked file, got {result!r}. "
        "get_baseline returned a non-None baseline for a file not in git."
    )


def test_git_list_changed_files_excludes_terminals_dir(tmp_path: Path) -> None:
    """``list_changed_files`` must not surface files under the ``terminals/`` directory.

    The runner writes terminal session output to ``<workspace>/terminals/<id>.txt``.
    These files are never agent-edited source files and must be hidden from the
    Files panel regardless of their git status.  Failure means terminal output
    files would appear as phantom "changes" in sessions that made no file edits.
    """
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "init"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        env=env,
    )

    # Simulate the runner creating terminal output files.
    terminals_dir = tmp_path / "terminals"
    terminals_dir.mkdir()
    (terminals_dir / "6.txt").write_text("terminal output")

    # Also create a legitimate source file change so we can confirm list_changed_files
    # is still returning real changes (not silently returning empty).
    (tmp_path / "real_change.py").write_text("agent wrote this")

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    results = reg.list_changed_files("any-conv", limit=100)

    paths = [r["path"] for r in results]
    # The real source file must appear — confirms list_changed_files is working.
    assert "real_change.py" in paths, (
        f"Expected 'real_change.py' in results but got {paths}. "
        "list_changed_files may not be returning untracked source files."
    )
    # Terminal output files must be suppressed.
    terminal_paths = [p for p in paths if p.startswith("terminals/")]
    assert terminal_paths == [], (
        f"Expected no terminals/ paths but got {terminal_paths}. "
        "Terminal output files are leaking into the Files panel."
    )


def test_git_changed_files_suppress_ephemeral_files(tmp_path: Path) -> None:
    """Git-backed changed files must hide temp/editor artifacts.

    The non-git registry already suppresses these names when agent tools record
    changes.  Git workspaces should behave the same way even though they read
    from ``git status`` instead of recorded agent events.
    """
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "init"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        env=env,
    )

    ephemeral_files = [
        "pyproject.toml.tmp.12345",
        "pyproject.toml.tmp",
        "notes.md~",
        ".main.py.swp",
        ".main.py.swo",
        "#README.md#",
    ]
    hidden = [*ephemeral_files, *sorted(_CURSOR_PLUMBING_PATHS)]
    (tmp_path / ".cursor" / "rules").mkdir(parents=True)
    for file_path in hidden:
        (tmp_path / file_path).write_text("temporary artifact")
    (tmp_path / ".cursor" / "rules" / "style.md").write_text("user rule")
    (tmp_path / "real_change.py").write_text("agent wrote this")

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    results = reg.list_changed_files("any-conv", limit=100)

    paths = [r["path"] for r in results]
    assert sorted(paths) == [".cursor/rules/style.md", "real_change.py"], (
        f"Expected only the real files, got {paths}. "
        "Git-backed changed files should suppress temp/editor artifacts and .cursor plumbing."
    )
    for file_path in hidden:
        result = reg.get_changed_file("any-conv", file_path)
        assert result is None, (
            f"Expected get_changed_file to hide {file_path!r}, got {result!r}. "
            "Direct file lookup should match the changed-files list."
        )

    real_result = reg.get_changed_file("any-conv", "real_change.py")
    assert real_result is not None
    assert real_result["status"] == "created"


def test_cursor_plumbing_allowlist_matches_the_launchers(tmp_path: Path, monkeypatch) -> None:
    """The hidden paths are exactly the files the Cursor launchers write into a workspace."""
    from omnigent.harnesses.cursor_native import bridge
    from omnigent.inner.cursor_executor import _write_cursor_hooks
    from omnigent.native import native_policy_hook

    # Stub the launchers' side effects outside the workspace: the relay token
    # dir, the real ~/.cursor config, and credential discovery for the hook wrapper.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.setattr(bridge, "write_mcp_bridge_config", lambda bridge_dir: None)
    monkeypatch.setattr(bridge, "enable_mcp_for_workspace", lambda workspace: None)
    monkeypatch.setattr(bridge, "allow_mcp_tools_in_cli_config", lambda: None)
    monkeypatch.setattr(
        native_policy_hook, "policy_hook_wrapper_script", lambda *args: "#!/bin/sh\n"
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    bridge.write_mcp_config(workspace, tmp_path / "bridge")
    bridge.write_hooks_config(workspace, tmp_path / "bridge")
    _write_cursor_hooks(str(workspace), "/opt/omnigent/hook.py", "http://127.0.0.1:6767", "conv_1")

    written = {p.relative_to(workspace).as_posix() for p in workspace.rglob("*") if p.is_file()}
    assert written == _CURSOR_PLUMBING_PATHS, (
        f"The Cursor launchers now write {sorted(written)}; keep _CURSOR_PLUMBING_PATHS in step."
    )


def test_git_list_changed_files_raises_on_timeout(tmp_path: Path, monkeypatch) -> None:
    """A ``git status`` timeout must raise, not silently return an empty list.

    The old code swallowed ``TimeoutExpired`` to ``[]``, so the Files panel
    showed "No workspace changes yet" even with real modifications — a state
    indistinguishable from a clean tree. The failure must surface so the
    endpoint can report it and the cause is no longer hidden.
    """
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)

    def _raise_timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="git status", timeout=5)

    monkeypatch.setattr("omnigent.runtime.filesystem_registry.subprocess.run", _raise_timeout)

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    with pytest.raises(GitStatusUnavailable, match="timed out"):
        reg.list_changed_files("any-conv", limit=100)


def test_git_list_changed_files_raises_on_nonzero_exit(tmp_path: Path, monkeypatch) -> None:
    """A non-zero ``git status`` exit must raise, not silently return ``[]``.

    e.g. "detected dubious ownership" when the runner uid differs from the
    checkout owner — previously swallowed to an empty list.
    """
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)

    def _nonzero(*_args, **_kwargs):
        return subprocess.CompletedProcess(
            args="git status",
            returncode=128,
            stdout=b"",
            stderr=b"fatal: detected dubious ownership in repository",
        )

    monkeypatch.setattr("omnigent.runtime.filesystem_registry.subprocess.run", _nonzero)

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    with pytest.raises(GitStatusUnavailable, match="exited 128"):
        reg.list_changed_files("any-conv", limit=100)


def test_git_get_changed_file_raises_on_timeout(tmp_path: Path, monkeypatch) -> None:
    """A ``git status`` timeout in the single-file lookup must raise, not return ``None``.

    Swallowing it to ``None`` made the diff endpoint answer 404 — a state
    indistinguishable from "this path has no changes" — for a read that
    *could not run*. The failure must surface like the list path.
    """
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)

    def _raise_timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="git status", timeout=5)

    monkeypatch.setattr("omnigent.runtime.filesystem_registry.subprocess.run", _raise_timeout)

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    with pytest.raises(GitStatusUnavailable, match="timed out"):
        reg.get_changed_file("any-conv", "a.txt")


def test_git_get_changed_file_raises_on_nonzero_exit(tmp_path: Path, monkeypatch) -> None:
    """A non-zero ``git status`` exit in the single-file lookup must raise, not return ``None``."""
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)

    def _nonzero(*_args, **_kwargs):
        return subprocess.CompletedProcess(
            args="git status",
            returncode=128,
            stdout=b"",
            stderr=b"fatal: detected dubious ownership in repository",
        )

    monkeypatch.setattr("omnigent.runtime.filesystem_registry.subprocess.run", _nonzero)

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    with pytest.raises(GitStatusUnavailable, match="exited 128"):
        reg.get_changed_file("any-conv", "a.txt")


def test_git_get_changed_file_returns_none_when_unchanged(tmp_path: Path) -> None:
    """A clean ``git status`` (exit 0, no output) still means "no changes" → ``None``.

    Guards against the raise paths swallowing the legitimate empty case: a
    tracked, unmodified file must return ``None``, not raise.
    """
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)
    (tmp_path / "a.txt").write_text("hello\n")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True, env=env
    )

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    assert reg.get_changed_file("any-conv", "a.txt") is None


def test_git_changed_file_reads_never_write_the_index(tmp_path: Path) -> None:
    """Panel reads must not take ``index.lock`` while the agent runs ``git commit``."""
    _init_git_with_commit(tmp_path, "a.txt", "hello\n")
    tracked = tmp_path / "a.txt"
    stat = tracked.stat()
    # A stat-only change (same content, older mtime) lets status/numstat rewrite the index.
    os.utime(tracked, ns=(stat.st_atime_ns, stat.st_mtime_ns - 100 * 10**9))
    index = tmp_path / ".git" / "index"
    before = index.stat()

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    assert reg.list_changed_files("any-conv", limit=100) == []
    assert reg.get_changed_file("any-conv", "a.txt") is None

    after = index.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns), (
        "A changed-files read rewrote .git/index, so it held index.lock."
    )


def test_git_list_changed_files_expands_untracked_nested_dir(tmp_path: Path) -> None:
    """A new file in a brand-new untracked directory tree returns its full path.

    Default ``git status --porcelain`` collapses an entirely-untracked directory
    to a single ``?? dir/`` line, so the Files panel would show the directory
    (stat'd as ~96 B) with an "A" badge instead of the actual added file, so the
    registry expands it. Failure means the nested file is missing and only the
    top-level dir appears.
    """
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "init"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        env=env,
    )

    nested_rel = "projects/dais-2026-outlines/context/outlines/2026-06-01-revision.md"
    nested = tmp_path / nested_rel
    nested.parent.mkdir(parents=True)
    nested.write_text("outline content")

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    results = reg.list_changed_files("any-conv", limit=100)

    paths = [r["path"] for r in results]
    assert nested_rel in paths, (
        f"Expected the full nested file path in results but got {paths}. "
        "git status is collapsing the untracked directory instead of expanding it."
    )
    # The bare directory must NOT appear as a phantom file.
    assert "projects" not in paths, (
        f"Expected no bare 'projects' directory entry but got {paths}. "
        "The untracked directory is masquerading as the added file."
    )
    record = next(r for r in results if r["path"] == nested_rel)
    assert record["status"] == "created", (
        f"Expected status 'created' for the new file, got {record['status']!r}."
    )


def _record_git_status_calls(monkeypatch) -> list[list[str]]:
    """Record every ``git status`` argv the registry runs, still running it for real."""
    calls: list[list[str]] = []
    real_run = subprocess.run

    def _record(argv, *args, **kwargs):
        if isinstance(argv, list) and "status" in argv:
            calls.append(list(argv))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr("omnigent.runtime.filesystem_registry.subprocess.run", _record)
    return calls


def _make_untracked_layout(repo: Path) -> None:
    """Untracked trees covering the shapes ``git status`` collapses to ``?? dir/``."""
    env = _git_env()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True, env=env)
    (repo / "tracked.txt").write_text("a\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True, env=env
    )
    (repo / "tracked.txt").write_text("a\nb\n")
    (repo / "top.txt").write_text("top\n")
    deep = repo / "new dir" / "ünï" / "x"
    deep.mkdir(parents=True)
    (deep / "f g.txt").write_text("deep\n")
    (repo / "new dir" / "second.txt").write_text("second\n")
    # Names that are pathspec magic unless passed literally.
    (repo / ":(glob)x").mkdir()
    (repo / ":(glob)x" / "magic.txt").write_text("magic\n")
    (repo / "star*").mkdir()
    (repo / "star*" / "wild.txt").write_text("wild\n")
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "node_modules" / "pkg" / "index.js").write_text("x")
    (repo / "src" / "node_modules").mkdir(parents=True)
    (repo / "src" / "node_modules" / "keep.js").write_text("y")
    nested = repo / "nested"
    nested.mkdir()
    subprocess.run(["git", "init"], cwd=nested, check=True, capture_output=True, env=env)
    (nested / "inner.txt").write_text("inner\n")


_EXPECTED_UNTRACKED_LAYOUT_RECORDS = {
    "tracked.txt": "modified",
    "top.txt": "created",
    "new dir/ünï/x/f g.txt": "created",
    "new dir/second.txt": "created",
    ":(glob)x/magic.txt": "created",
    "star*/wild.txt": "created",
    "src/node_modules/keep.js": "created",
    # A nested repository stays one entry, as git reports it under ``-uall``.
    "nested": "created",
}


def test_git_list_changed_files_reads_whole_tree_in_the_cached_untracked_mode(
    tmp_path: Path, monkeypatch
) -> None:
    """At the repo root, status runs without pathspecs in git's default untracked mode.

    git uses its untracked cache only for a whole-tree status in the mode the cache
    was built with; a pathspec or ``--untracked-files=all`` costs a full walk of
    every directory. Only the new directories are then expanded, and never a
    skip dir such as ``node_modules/``.
    """
    _make_untracked_layout(tmp_path)
    calls = _record_git_status_calls(monkeypatch)

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    records = {r["path"]: r["status"] for r in reg.list_changed_files("any-conv", limit=100)}

    assert records == _EXPECTED_UNTRACKED_LAYOUT_RECORDS
    whole_tree, *expansions = calls
    assert "--untracked-files=normal" in whole_tree, whole_tree
    assert not [arg for arg in whole_tree if arg.startswith(":(")], whole_tree
    assert len(expansions) == 1, calls
    assert "--untracked-files=all" in expansions[0]
    expanded = expansions[0][expansions[0].index("--") + 1 :]
    assert ":(exclude)node_modules" in expanded, expansions[0]
    assert {arg for arg in expanded if arg.startswith(":(literal)")} == {
        ":(literal):(glob)x/",
        ":(literal)nested/",
        ":(literal)new dir/",
        ":(literal)star*/",
        ":(literal)src/",
    }, expansions[0]


def test_git_list_changed_files_ignores_untracked_files_config(tmp_path: Path) -> None:
    """``status.showUntrackedFiles`` never changes the records.

    ``no`` would hide untracked files and ``all`` would skip the expansion step,
    so the listing asks for its own mode explicitly.
    """
    _make_untracked_layout(tmp_path)
    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    for value in ("all", "no", "normal"):
        subprocess.run(
            ["git", "config", "status.showUntrackedFiles", value],
            cwd=tmp_path,
            check=True,
            env=_git_env(),
        )
        records = {r["path"]: r["status"] for r in reg.list_changed_files("any-conv", limit=100)}
        assert records == _EXPECTED_UNTRACKED_LAYOUT_RECORDS, value


@pytest.mark.parametrize(
    ("expansion_cap", "character_budget", "named"),
    [(1000, 16 * 1024, True), (1, 16 * 1024, False), (1000, 8, False)],
    ids=["named", "past-the-count", "past-the-characters"],
)
def test_git_list_changed_files_expands_new_dirs_in_subdir_workspace(
    tmp_path: Path, monkeypatch, expansion_cap: int, character_budget: int, named: bool
) -> None:
    """A subdir workspace expands its new directories, by name or with one walk.

    Past the count or the command-line length the directories are not named;
    the workspace is walked once instead, with the same records.
    """
    workspace = tmp_path / "sub" / "ws"
    workspace.mkdir(parents=True)
    _make_untracked_layout(workspace)
    shutil.rmtree(workspace / ".git")
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=_git_env())
    subprocess.run(
        ["git", "add", "sub/ws/tracked.txt"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    (workspace / "tracked.txt").write_text("a\nb\nc\n")
    (tmp_path / "elsewhere" / "new").mkdir(parents=True)
    (tmp_path / "elsewhere" / "new" / "file.txt").write_text("outside\n")
    monkeypatch.setattr(
        "omnigent.runtime.filesystem_registry._MAXIMUM_EXPANDED_DIRECTORIES", expansion_cap
    )
    monkeypatch.setattr(
        "omnigent.runtime.filesystem_registry._MAXIMUM_EXPANDED_PATHSPEC_CHARACTERS",
        character_budget,
        raising=False,
    )
    calls = _record_git_status_calls(monkeypatch)

    reg = GitFilesystemRegistry(watch_path=workspace, git_root=tmp_path)
    records = {r["path"]: r["status"] for r in reg.list_changed_files("any-conv", limit=100)}

    assert records == _EXPECTED_UNTRACKED_LAYOUT_RECORDS
    assert len(calls) == 2, calls
    assert all(any(arg.startswith(":(literal)sub/ws") for arg in argv) for argv in calls), calls
    if named:
        assert ":(literal)sub/ws/new dir/" in calls[1], calls[1]
    else:
        fallback = calls[1][calls[1].index("--untracked-files=all") + 1 :]
        assert fallback[0] == ":(literal)sub/ws", calls[1]
        # The fallback walk still excludes the workspace's root skip dirs.
        assert ":(exclude)sub/ws/node_modules" in fallback, calls[1]
        assert ":(exclude)node_modules" not in fallback, calls[1]


@pytest.mark.parametrize("workspace_name", ["newproj", "newa/newb"])
def test_git_list_changed_files_lists_a_workspace_that_is_itself_untracked(
    tmp_path: Path, workspace_name: str
) -> None:
    """A workspace git hasn't seen yet lists every file in it.

    git reports such a workspace as one ``?? <workspace>/`` line, which is the
    workspace itself rather than a directory inside it.
    """
    _init_git_with_commit(tmp_path, "tracked.txt", "a\n")
    workspace = tmp_path / workspace_name
    (workspace / "d").mkdir(parents=True)
    (workspace / "a.txt").write_text("a\n")
    (workspace / "d" / "b.txt").write_text("b\n")

    reg = GitFilesystemRegistry(watch_path=workspace, git_root=tmp_path)
    records = {r["path"]: r["status"] for r in reg.list_changed_files("any-conv", limit=100)}

    assert records == {"a.txt": "created", "d/b.txt": "created"}


def test_git_list_changed_files_lists_new_dirs_whose_names_are_not_utf8(
    tmp_path: Path, monkeypatch
) -> None:
    """A new directory with a non-UTF-8 name still lists its files, as ``-uall`` did.

    Its name can't be passed back to git once decoded, so the workspace is walked
    instead, still skipping its root skip dirs.
    """
    _init_git_with_commit(tmp_path, "tracked.txt", "a\n")
    try:
        bad = tmp_path / os.fsdecode(b"bad\xffname")
        bad.mkdir()
    except OSError:
        pytest.skip("this filesystem refuses names that aren't UTF-8")
    (bad / "a.txt").write_text("a\n")
    (tmp_path / "new").mkdir()
    (tmp_path / "new" / "b.txt").write_text("b\n")
    calls = _record_git_status_calls(monkeypatch)

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    records = {r["path"]: r["status"] for r in reg.list_changed_files("any-conv", limit=100)}

    assert records == {"bad\ufffdname/a.txt": "created", "new/b.txt": "created"}
    assert len(calls) == 2, calls
    assert not [arg for arg in calls[1] if arg.startswith(":(literal)")], calls[1]
    assert ":(exclude)node_modules" in calls[1], calls[1]


def test_git_list_changed_files_expanding_an_untracked_workspace_skips_its_skip_dirs(
    tmp_path: Path, monkeypatch
) -> None:
    """Expanding a workspace git hasn't seen yet never reads its ``node_modules/``."""
    _init_git_with_commit(tmp_path, "tracked.txt", "a\n")
    workspace = tmp_path / "newproj"
    (workspace / "node_modules").mkdir(parents=True)
    (workspace / "node_modules" / "c.js").write_text("c")
    (workspace / "a.txt").write_text("a\n")
    calls = _record_git_status_calls(monkeypatch)

    reg = GitFilesystemRegistry(watch_path=workspace, git_root=tmp_path)
    records = {r["path"]: r["status"] for r in reg.list_changed_files("any-conv", limit=100)}

    assert records == {"a.txt": "created"}
    assert len(calls) == 2, calls
    assert ":(exclude)newproj/node_modules" in calls[1], calls[1]


@pytest.mark.parametrize("workspace_name", ["", "sub/ws"], ids=["root", "subdir"])
def test_git_list_changed_files_renames_across_a_skip_dir_show_the_visible_side(
    tmp_path: Path, workspace_name: str
) -> None:
    """A staged move into or out of a root skip dir lists only the visible side.

    A file moved into ``node_modules/`` reads as deleted, and one moved out as
    created, as when the skip dir is never scanned; a visible rename is unchanged.
    """
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)
    workspace = tmp_path / workspace_name if workspace_name else tmp_path
    (workspace / "node_modules").mkdir(parents=True)
    (workspace / "visible.txt").write_text("going into the skip dir\n")
    (workspace / "node_modules" / "hidden.txt").write_text("coming out of the skip dir\n")
    (workspace / "old.txt").write_text("renamed in plain sight\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True, env=env
    )
    (workspace / "a -> b").write_text("arrow going in\n")
    (workspace / "node_modules" / "c -> d").write_text("arrow coming out\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "-m", "arrows"], cwd=tmp_path, check=True, capture_output=True, env=env
    )
    for source, destination in (
        ("visible.txt", "node_modules/moved.txt"),
        ("node_modules/hidden.txt", "arrived.txt"),
        ("old.txt", "new.txt"),
        # git quotes names holding the separator: ``R  "a -> b" -> node_modules/x``.
        ("a -> b", "node_modules/x"),
        ("node_modules/c -> d", "out -> here"),
    ):
        subprocess.run(
            ["git", "mv", source, destination],
            cwd=workspace,
            check=True,
            capture_output=True,
            env=env,
        )

    reg = GitFilesystemRegistry(watch_path=workspace, git_root=tmp_path)
    records = {r["path"]: r["status"] for r in reg.list_changed_files("any-conv", limit=100)}

    assert records == {
        "visible.txt": "deleted",
        "arrived.txt": "created",
        "new.txt": "modified",
        "a -> b": "deleted",
        "out -> here": "created",
    }


@pytest.mark.parametrize("workspace_name", ["", "sub/ws"], ids=["root", "subdir"])
def test_git_list_changed_files_survive_a_broken_submodule_in_a_skip_dir(
    tmp_path: Path, workspace_name: str
) -> None:
    """A broken submodule under ``node_modules/`` doesn't hide the workspace's changes.

    The whole-tree status fails on it, so the listing retries with the skip
    dirs excluded, as it always scanned before.
    """
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)
    workspace = tmp_path / workspace_name if workspace_name else tmp_path
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "visible.txt").write_text("a\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True, env=env
    )
    head = (
        subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, env=env
        )
        .stdout.decode()
        .strip()
    )
    prefix = f"{workspace_name}/" if workspace_name else ""
    subprocess.run(
        ["git", "update-index", "--add", "--cacheinfo", f"160000,{head},{prefix}node_modules/pkg"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        env=env,
    )
    subprocess.run(
        ["git", "commit", "-m", "submodule"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        env=env,
    )
    (workspace / "node_modules" / "pkg").mkdir(parents=True)
    (workspace / "node_modules" / "pkg" / ".git").write_text("gitdir: ../nowhere\n")
    (workspace / "visible.txt").write_text("a\nb\n")
    broken = subprocess.run(
        ["git", "status", "--porcelain"], cwd=tmp_path, capture_output=True, env=env
    )
    assert broken.returncode != 0, broken

    reg = GitFilesystemRegistry(watch_path=workspace, git_root=tmp_path)
    records = {r["path"]: r["status"] for r in reg.list_changed_files("any-conv", limit=100)}

    assert records == {"visible.txt": "modified"}


def test_git_list_changed_files_raises_when_the_expansion_fails(
    tmp_path: Path, monkeypatch
) -> None:
    """A failing second status raises instead of returning a partial listing."""
    _init_git_with_commit(tmp_path, "tracked.txt", "a\n")
    (tmp_path / "new").mkdir()
    (tmp_path / "new" / "file.txt").write_text("x\n")
    (tmp_path / "top.txt").write_text("x\n")
    real_run = subprocess.run

    def _fail_expansion(argv, *args, **kwargs):
        if isinstance(argv, list) and "--untracked-files=all" in argv:
            return subprocess.CompletedProcess(argv, 128, b"", b"fatal: expansion broke")
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr("omnigent.runtime.filesystem_registry.subprocess.run", _fail_expansion)
    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)

    # The client message names the exit code; raw stderr stays in the warning log.
    with pytest.raises(GitStatusUnavailable, match="git status exited 128"):
        reg.list_changed_files("any-conv", limit=100)


@pytest.mark.parametrize("workspace_name", ["", "sub/ws"], ids=["root", "subdir"])
def test_git_list_changed_files_copies_across_a_skip_dir_show_the_visible_side(
    tmp_path: Path, workspace_name: str
) -> None:
    """With copy detection on, a copy into a skip dir lists nothing, one out of it a new file."""
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "config", "status.renames", "copies"], cwd=tmp_path, check=True, env=env
    )
    workspace = tmp_path / workspace_name if workspace_name else tmp_path
    (workspace / "node_modules").mkdir(parents=True)
    (workspace / "visible.txt").write_text("".join(f"{n}\n" for n in range(50)))
    (workspace / "node_modules" / "hidden.txt").write_text("".join(f"{n}\n" for n in range(99)))
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True, env=env
    )
    shutil.copy(workspace / "visible.txt", workspace / "node_modules" / "copied.txt")
    shutil.copy(workspace / "node_modules" / "hidden.txt", workspace / "out.txt")
    # Copy detection only pairs a destination with a source that changed too.
    with (workspace / "visible.txt").open("a") as handle:
        handle.write("extra\n")
    with (workspace / "node_modules" / "hidden.txt").open("a") as handle:
        handle.write("extra\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True, env=env)
    porcelain = subprocess.run(
        ["git", "status", "--porcelain"], cwd=tmp_path, check=True, capture_output=True, env=env
    ).stdout.decode()
    assert porcelain.count("C  ") == 2, porcelain

    reg = GitFilesystemRegistry(watch_path=workspace, git_root=tmp_path)
    records = {r["path"]: r["status"] for r in reg.list_changed_files("any-conv", limit=100)}

    assert records == {"visible.txt": "modified", "out.txt": "created"}


# ── git-status performance tuning (timeout / pathspec / untracked cache) ──────


def test_git_timeout_seconds_default_and_env_override(monkeypatch) -> None:
    """The git timeout defaults to 30s and honors the env override.

    Guards the large-repo headroom bump and the operator-tunable knob: unset
    → default, a valid positive value → that value, and invalid/non-positive
    values fall back to the default rather than raising or disabling the cap.
    """
    monkeypatch.delenv("OMNIGENT_GIT_STATUS_TIMEOUT_SECONDS", raising=False)
    assert _git_timeout_seconds() == pytest.approx(30.0)

    monkeypatch.setenv("OMNIGENT_GIT_STATUS_TIMEOUT_SECONDS", "90")
    assert _git_timeout_seconds() == pytest.approx(90.0)

    for bad in ("not-a-number", "0", "-5", ""):
        monkeypatch.setenv("OMNIGENT_GIT_STATUS_TIMEOUT_SECONDS", bad)
        assert _git_timeout_seconds() == pytest.approx(30.0), (
            f"Expected fallback to default for invalid value {bad!r}."
        )


def test_git_list_changed_files_honors_env_timeout(tmp_path: Path, monkeypatch) -> None:
    """``list_changed_files`` passes the env-overridden timeout to the subprocess.

    A slow-but-not-hung ``git status`` on a large repo must survive when the
    operator raises the timeout, instead of failing at the old 5s cap.
    """
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)
    monkeypatch.setenv("OMNIGENT_GIT_STATUS_TIMEOUT_SECONDS", "42")

    seen: dict[str, float | None] = {}
    real_run = subprocess.run

    def _capture(argv, *args, **kwargs):
        # Repository discovery runs for real; only the status read is replaced.
        if "rev-parse" in argv:
            return real_run(argv, *args, **kwargs)
        seen["timeout"] = kwargs.get("timeout")
        return subprocess.CompletedProcess(args="git", returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr("omnigent.runtime.filesystem_registry.subprocess.run", _capture)

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    reg.list_changed_files("any-conv", limit=100)

    assert seen["timeout"] == pytest.approx(42.0, abs=1.0), (
        f"Expected the env-overridden 42s timeout, got {seen['timeout']!r}."
    )


def test_git_list_changed_files_excludes_skip_dirs(tmp_path: Path) -> None:
    """Untracked files inside ``_SKIP_DIRS`` at the workspace root are never returned.

    A real repo confirms both that the skip-dir file is absent and that a
    genuine change still surfaces.
    """
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "init"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        env=env,
    )

    # Root-level skip dir: must be pruned.
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "big.js").write_text("x" * 10)
    # A skip-dir name nested under a real source dir is NOT a root-level match,
    # so it stays visible — mirrors the first-component post-filter semantics.
    (tmp_path / "src" / "node_modules").mkdir(parents=True)
    (tmp_path / "src" / "node_modules" / "keep.js").write_text("y")
    (tmp_path / "real_change.py").write_text("agent wrote this")

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    paths = [r["path"] for r in reg.list_changed_files("any-conv", limit=100)]

    assert "real_change.py" in paths, f"Expected 'real_change.py' in results but got {paths}."
    assert not any(p.startswith("node_modules/") for p in paths), (
        f"Root-level node_modules/ should be pruned but got {paths}."
    )
    assert "src/node_modules/keep.js" in paths, (
        f"Nested (non-root) node_modules should stay visible but got {paths}."
    )


def test_git_list_changed_files_scopes_git_reads_to_workspace_subdir(
    tmp_path: Path, monkeypatch
) -> None:
    """A workspace below the repo root runs ``git status`` and numstat on its own subtree.

    Exclude-only pathspecs still scan the whole repository even though only
    workspace records are returned. Failure means a status or numstat call ran
    without the workspace pathspec.
    """
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)
    workspace = tmp_path / "sub" / "ws"
    workspace.mkdir(parents=True)
    (workspace / "tracked.py").write_text("a\n")
    (tmp_path / "elsewhere.py").write_text("a\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True, env=env
    )
    (workspace / "tracked.py").write_text("a\nb\n")
    (workspace / "new.py").write_text("new\n")
    (tmp_path / "elsewhere.py").write_text("a\nb\n")
    (tmp_path / "outside_new.py").write_text("x\n")

    git_reads: list[list[str]] = []
    real_run = subprocess.run

    def _record(argv, *args, **kwargs):
        if isinstance(argv, list) and ("status" in argv or "diff" in argv):
            git_reads.append(list(argv))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr("omnigent.runtime.filesystem_registry.subprocess.run", _record)

    reg = GitFilesystemRegistry(watch_path=workspace, git_root=tmp_path)
    records = {r["path"]: r for r in reg.list_changed_files("any-conv", limit=100)}

    assert set(records) == {"tracked.py", "new.py"}, (
        f"Expected only the workspace's own changes, got {sorted(records)}."
    )
    assert (records["tracked.py"]["lines_added"], records["tracked.py"]["lines_removed"]) == (1, 0)
    assert {"status", "diff"} <= {word for argv in git_reads for word in argv}, git_reads
    unscoped = [argv for argv in git_reads if ":(literal)sub/ws" not in argv]
    assert not unscoped, f"Expected every git read scoped to sub/ws, got {unscoped}."


def test_workspace_pathspecs_cover_root_and_outside_workspaces(tmp_path: Path) -> None:
    """Only a workspace strictly below the git root gets a scoping pathspec.

    At the root there is nothing to narrow, and a workspace outside the repo
    has no git-relative prefix, so both keep the unscoped status.
    """
    repo = tmp_path / "repo"
    nested = repo / "sub"
    nested.mkdir(parents=True)

    assert GitFilesystemRegistry(watch_path=nested, git_root=repo)._workspace_pathspecs() == [
        ":(literal)sub"
    ]
    assert GitFilesystemRegistry(watch_path=repo, git_root=repo)._workspace_pathspecs() == []
    assert GitFilesystemRegistry(watch_path=tmp_path, git_root=repo)._workspace_pathspecs() == []


def test_git_list_changed_files_shows_workspace_side_of_cross_boundary_renames(
    tmp_path: Path,
) -> None:
    """A staged rename across the workspace boundary shows as the workspace's add or delete.

    With status scoped to the workspace, git cannot pair the two sides of the
    rename, so a file moved in is ``created`` and a file moved out is
    ``deleted``, each with its full line count.
    """
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)
    workspace = tmp_path / "sub" / "ws"
    workspace.mkdir(parents=True)
    (workspace / "leaving.py").write_text("a\nb\n")
    (tmp_path / "arriving.py").write_text("x\ny\nz\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True, env=env
    )
    for src, dst in (("arriving.py", "sub/ws/arrived.py"), ("sub/ws/leaving.py", "left.py")):
        subprocess.run(["git", "mv", src, dst], cwd=tmp_path, check=True, capture_output=True)

    reg = GitFilesystemRegistry(watch_path=workspace, git_root=tmp_path)
    records = {
        r["path"]: (r["status"], r["lines_added"], r["lines_removed"])
        for r in reg.list_changed_files("any-conv", limit=100)
    }

    assert records == {"arrived.py": ("created", 3, 0), "leaving.py": ("deleted", 0, 2)}, records


def test_git_common_dir_resolves_linked_worktree(tmp_path: Path) -> None:
    """Resolve the shared Git directory for a linked worktree."""
    from omnigent.runtime.filesystem_registry import _git_common_dir

    common_dir = tmp_path / "repo" / ".git"
    worktree_git_dir = common_dir / "worktrees" / "feature"
    worktree_git_dir.mkdir(parents=True)
    (worktree_git_dir / "commondir").write_text("../..\n", encoding="utf-8")
    workspace = tmp_path / "feature"
    workspace.mkdir()
    (workspace / ".git").write_text(f"gitdir: {worktree_git_dir}\n", encoding="utf-8")

    assert _git_common_dir(workspace) == common_dir.resolve()


# ── _normalize_path ──────────────────────────────────────────────────────────


def test_normalize_path_absolute_path_is_made_relative(tmp_path: Path) -> None:
    """An absolute path under ``cwd`` is returned as a relative string.

    ``_normalize_path`` must strip the ``cwd`` prefix and return the
    remainder as a plain string.  Failure (returning the absolute path)
    means the ``p.relative_to(cwd)`` branch is not being taken.
    """
    cwd = tmp_path
    abs_path = str(cwd / "src" / "foo.py")

    result = _normalize_path(abs_path, cwd)

    # The absolute prefix must be stripped; only the relative tail remains.
    assert result == "src/foo.py", (
        f"Expected 'src/foo.py', got {result!r}. Absolute path under cwd was not made relative."
    )


def test_normalize_path_relative_path_passthrough(tmp_path: Path) -> None:
    """A relative path is returned unchanged.

    ``_normalize_path`` must not modify a path that is already relative.
    Failure means the relative branch is being incorrectly rewritten.
    """
    cwd = tmp_path

    result = _normalize_path("src/bar.py", cwd)

    # Relative path must pass through without modification.
    assert result == "src/bar.py", (
        f"Expected 'src/bar.py', got {result!r}. Relative path was modified unexpectedly."
    )


def test_normalize_path_absolute_outside_cwd_returns_none(tmp_path: Path) -> None:
    """An absolute path outside ``cwd`` is rejected (returns ``None``).

    The traversal-prevention logic must return ``None`` rather than letting
    an out-of-bounds path through to the registry.  Failure (returning the
    raw path string) would mean the traversal check is absent or broken.
    """
    cwd = (tmp_path / "sub").resolve()
    outside = "/etc/passwd"

    result = _normalize_path(outside, cwd)

    # Paths outside the workspace root must be rejected.
    assert result is None, (
        f"Expected None for out-of-bounds path, got {result!r}. "
        "Traversal check did not reject an absolute path outside cwd."
    )


def test_normalize_path_relative_traversal_returns_none(tmp_path: Path) -> None:
    """A relative path with ``..`` components that escapes ``cwd`` is rejected.

    ``../../etc/passwd`` resolves outside the workspace root and must return
    ``None``.  Failure (returning the raw traversal string) would let a
    caller-supplied path pollute the registry with misleading entries.
    """
    cwd = (tmp_path / "sub").resolve()

    result = _normalize_path("../../etc/passwd", cwd)

    # Relative traversal that escapes the workspace must be rejected.
    assert result is None, (
        f"Expected None for escaping relative path, got {result!r}. "
        "Traversal check did not reject a '../..' path that exits cwd."
    )


def test_normalize_path_relative_dotdot_within_cwd_is_normalized(tmp_path: Path) -> None:
    """A ``..`` path that stays within ``cwd`` is normalized, not rejected.

    ``src/../foo.py`` resolves to ``foo.py`` inside the workspace and must
    be returned as the normalized relative form.  Failure (returning ``None``)
    would incorrectly block legitimate paths with redundant ``..`` segments.
    """
    cwd = tmp_path.resolve()

    result = _normalize_path("src/../foo.py", cwd)

    # Safe traversal that stays within the workspace must survive.
    assert result == "foo.py", (
        f"Expected 'foo.py' after normalizing 'src/../foo.py', got {result!r}. "
        "In-bounds '..' traversal was incorrectly rejected."
    )


# ── create_filesystem_registry factory ───────────────────────────────────────


def _init_fake_git_repo(repo: Path) -> None:
    """Give *repo* the minimal .git layout repo validation requires."""
    git_dir = repo / ".git"
    (git_dir / "objects").mkdir(parents=True)
    (git_dir / "refs").mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")


def test_create_filesystem_registry_git_workspace(tmp_path: Path) -> None:
    """A directory with a .git subdirectory yields :class:`GitFilesystemRegistry`.

    Failure means the factory's _find_git_root detection is broken and git
    workspaces would fall back to the plain agent-edit registry, losing
    git-backed baseline support.
    """
    _init_fake_git_repo(tmp_path)
    registry = create_filesystem_registry(tmp_path)
    assert isinstance(registry, GitFilesystemRegistry), (
        f"Expected GitFilesystemRegistry for a git workspace, got {type(registry).__name__}. "
        "The factory's _find_git_root detection may be broken."
    )


def test_create_filesystem_registry_plain_dir(tmp_path: Path) -> None:
    """A plain directory (no .git) yields :class:`AgentEditFilesystemRegistry`.

    Failure means the factory is incorrectly treating non-git workspaces as git.
    """
    registry = create_filesystem_registry(tmp_path)
    assert isinstance(registry, AgentEditFilesystemRegistry), (
        f"Expected AgentEditFilesystemRegistry for a plain dir, got {type(registry).__name__}. "
        "The factory may be finding a .git directory it shouldn't."
    )


def test_create_filesystem_registry_nested_git_workspace(tmp_path: Path) -> None:
    """A subdirectory inside a git repo yields :class:`GitFilesystemRegistry`.

    Failure means _find_git_root doesn't walk parent directories, so nested
    workspaces (agent sandboxes inside a repo) would incorrectly use the
    plain agent-edit registry and lose git-backed baseline support.
    """
    _init_fake_git_repo(tmp_path)
    nested = tmp_path / "subdir" / "workspace"
    nested.mkdir(parents=True)
    registry = create_filesystem_registry(nested)
    assert isinstance(registry, GitFilesystemRegistry), (
        f"Expected GitFilesystemRegistry for a nested git workspace, "
        f"got {type(registry).__name__}. "
        "_find_git_root may not be walking parent directories."
    )


def test_create_filesystem_registry_bogus_git_dir(tmp_path: Path) -> None:
    """A stray .git directory that is not a repository must not count as one.

    Regression test: a workspace under an ancestor with a leftover ``.git``
    dir (e.g. one holding only an untracked-cache lock file) was given a
    :class:`GitFilesystemRegistry` rooted at that ancestor; every git command
    then failed, and the working-folder changed-files view returned 502.

    Failure means _find_git_root is accepting directories that lack the
    HEAD/objects/refs layout git itself requires.
    """
    bogus_home = tmp_path / "home"
    (bogus_home / ".git").mkdir(parents=True)
    (bogus_home / ".git" / "omnigent-untracked-cache.lock").write_text("", encoding="utf-8")
    workspace = bogus_home / "project"
    workspace.mkdir()
    registry = create_filesystem_registry(workspace)
    assert isinstance(registry, AgentEditFilesystemRegistry), (
        f"Expected AgentEditFilesystemRegistry under a bogus .git ancestor, "
        f"got {type(registry).__name__}. "
        "_find_git_root may be treating any .git directory as a repository."
    )


def test_create_filesystem_registry_bogus_git_dir_below_real_repo(tmp_path: Path) -> None:
    """An invalid .git dir between the workspace and a real repo is skipped.

    Mirrors git's own discovery: a ``.git`` directory that fails validation
    is treated as absent and the walk continues upward.

    Failure means a stray .git dir shadows the real repository above it.
    """
    _init_fake_git_repo(tmp_path)
    nested = tmp_path / "subdir" / "workspace"
    nested.mkdir(parents=True)
    (nested / ".git").mkdir()
    registry = create_filesystem_registry(nested)
    assert isinstance(registry, GitFilesystemRegistry), (
        f"Expected GitFilesystemRegistry rooted at the real repo above a bogus "
        f".git dir, got {type(registry).__name__}. "
        "_find_git_root may be stopping at invalid .git directories."
    )


@pytest.mark.parametrize("marker", ["broken_gitlink", "empty_directory"])
def test_create_filesystem_registry_broken_gitlink(tmp_path: Path, marker: str) -> None:
    """Invalid root metadata preserves observed files until a valid repository exists.

    Git itself treats a broken gitlink as fatal rather than walking past it,
    so the workspace must be handled as non-git.

    Failure means _find_git_root accepts gitlinks whose target is missing.
    """
    if marker == "broken_gitlink":
        (tmp_path / ".git").write_text("gitdir: /nonexistent/gitdir\n", encoding="utf-8")
    else:
        (tmp_path / ".git").mkdir()
    registry = create_filesystem_registry(tmp_path)
    assert isinstance(registry, AgentEditFilesystemRegistry), (
        f"Expected AgentEditFilesystemRegistry for a broken gitlink, "
        f"got {type(registry).__name__}. "
        "_find_git_root may be accepting gitlinks without validating the target."
    )
    (tmp_path / "notes.txt").write_text("after")
    registry.seed_snapshot("notes.txt", "before", session_id="session")
    registry.record_change("notes.txt", "modified", "session")
    assert [r["path"] for r in registry.list_changed_files("session", limit=100)] == ["notes.txt"]
    record = registry.get_changed_file("session", "notes.txt")
    assert record is not None and record["status"] == "modified"
    assert registry.get_baseline("notes.txt") == "before"

    if marker == "broken_gitlink":
        (tmp_path / ".git").unlink()
    _init_git_with_commit(tmp_path, "notes.txt", "committed")
    (tmp_path / "notes.txt").write_text("next edit")
    assert isinstance(registry, MultiRepositoryFilesystemRegistry)
    reader = registry.with_git_runner(_trusted_test_git)
    assert [r["path"] for r in reader.list_changed_files("session", limit=100)] == ["notes.txt"]
    assert reader.get_baseline("notes.txt") == "committed"


def test_create_filesystem_registry_linked_worktree(tmp_path: Path) -> None:
    """A valid worktree gitlink still yields :class:`GitFilesystemRegistry`.

    Worktree git dirs carry HEAD but keep objects/refs in the common dir, so
    validation must follow ``commondir`` rather than demanding them inline.

    Failure means worktree workspaces lose git-backed baseline support.
    """
    common_dir = tmp_path / "repo" / ".git"
    (common_dir / "objects").mkdir(parents=True)
    (common_dir / "refs").mkdir()
    (common_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    worktree_git_dir = common_dir / "worktrees" / "feature"
    worktree_git_dir.mkdir(parents=True)
    (worktree_git_dir / "commondir").write_text("../..\n", encoding="utf-8")
    (worktree_git_dir / "HEAD").write_text("ref: refs/heads/feature\n", encoding="utf-8")
    workspace = tmp_path / "feature"
    workspace.mkdir()
    (workspace / ".git").write_text(f"gitdir: {worktree_git_dir}\n", encoding="utf-8")
    registry = create_filesystem_registry(workspace)
    assert isinstance(registry, GitFilesystemRegistry), (
        f"Expected GitFilesystemRegistry for a linked worktree, "
        f"got {type(registry).__name__}. "
        "_is_git_repo may not be resolving commondir for worktree git dirs."
    )


# ── _parse_git_porcelain_line ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "line, expected",
    [
        # Untracked file (both columns '?') → created
        ("?? new_file.py", ("new_file.py", "created")),
        # Staged new file (index 'A') → created
        ("A  staged.py", ("staged.py", "created")),
        # Staged new + modified in worktree (index 'A' takes precedence) → created
        ("AM staged_then_modified.py", ("staged_then_modified.py", "created")),
        # Staged modification (index 'M') → modified
        ("M  staged_mod.py", ("staged_mod.py", "modified")),
        # Unstaged modification (worktree 'M') → modified
        (" M unstaged_mod.py", ("unstaged_mod.py", "modified")),
        # Both staged and unstaged modifications → modified
        ("MM both_mod.py", ("both_mod.py", "modified")),
        # Staged deletion (index 'D') → deleted
        ("D  staged_del.py", ("staged_del.py", "deleted")),
        # Unstaged deletion (worktree 'D') → deleted
        (" D unstaged_del.py", ("unstaged_del.py", "deleted")),
        # Intent-to-add (`git add -N`, worktree 'A') has no HEAD version → created
        (" A intent_to_add.py", ("intent_to_add.py", "created")),
        # Rename: destination path (after ' -> ') is used, operation is modified
        ("R  old.py -> new.py", ("new.py", "modified")),
        # git-quoted path (spaces in filename) → quotes are stripped
        ('?? "dir/file with spaces.py"', ("dir/file with spaces.py", "created")),
        # Quoted rename destination
        ('R  old.py -> "new with spaces.py"', ("new with spaces.py", "modified")),
        # Both source and destination git-quoted (both paths have spaces).
        # The outer-quote strip must NOT fire before the ' -> ' split —
        # 'R  "old name.py" -> "new name.py"' starts and ends with '"' so
        # a naive strip would corrupt the separator and leave a dangling quote.
        ('R  "old name.py" -> "new name.py"', ("new name.py", "modified")),
        # Non-rename file whose name literally contains ' -> ': must NOT be
        # treated as a rename — the old path-content heuristic would misfire here.
        (" M file -> backup.py", ("file -> backup.py", "modified")),
        # Git C-quoted non-ASCII filename (UTF-8 bytes as octal sequences).
        # git encodes 'é' (U+00E9) as the two UTF-8 bytes \303\251.
        ('?? "caf\\303\\251.py"', ("café.py", "created")),
        # Lines shorter than 4 characters → None (no valid XY + space + path)
        ("", None),
        ("??", None),
        ("M ", None),
    ],
    ids=[
        "untracked",
        "staged-new",
        "staged-new-and-modified",
        "staged-modified",
        "unstaged-modified",
        "both-staged-and-unstaged-modified",
        "staged-deleted",
        "unstaged-deleted",
        "intent-to-add",
        "rename",
        "quoted-path-with-spaces",
        "quoted-rename-destination",
        "quoted-rename-both-sides",
        "modified-filename-with-arrow",
        "non-ascii-octal-quoted",
        "empty-line",
        "two-char-line",
        "three-char-line",
    ],
)
def test_parse_git_porcelain_line(line: str, expected: tuple[str, str] | None) -> None:
    """``_parse_git_porcelain_line`` maps every ``git status --porcelain`` status code correctly.

    Failure on any case means the corresponding operation will be misclassified
    in the Files panel (e.g. a deleted file shown as modified, or a rename
    showing the source path instead of the destination).
    """
    result = _parse_git_porcelain_line(line)

    assert result == expected, (
        f"_parse_git_porcelain_line({line!r}) returned {result!r}, expected {expected!r}."
    )


# ── _unquote_git_path ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw, expected",
    [
        # Plain ASCII — no escaping needed
        ("hello.py", "hello.py"),
        # Escaped double-quote and backslash
        (r"say \"hi\"", 'say "hi"'),
        (r"back\\slash", "back\\slash"),
        # Simple escape sequences
        ("tab\\there", "tab\there"),
        ("new\\nline", "new\nline"),
        # UTF-8 non-ASCII via octal (é = 0xC3 0xA9 = \303\251)
        ("caf\\303\\251.py", "café.py"),
        # Multi-byte sequence: ñ = 0xC3 0xB1 = \303\261
        ("ma\\303\\261ana", "mañana"),
    ],
    ids=[
        "plain-ascii",
        "escaped-quotes",
        "escaped-backslash",
        "tab-escape",
        "newline-escape",
        "non-ascii-two-byte-utf8",
        "non-ascii-spanish",
    ],
)
def test_unquote_git_path(raw: str, expected: str) -> None:
    """``_unquote_git_path`` correctly reverses git's C-quoting escape sequences.

    Failure means non-ASCII or specially-named files will appear with garbled
    paths in the Files panel and diff endpoint lookups will fail to find them.
    """
    result = _unquote_git_path(raw)
    assert result == expected, (
        f"_unquote_git_path({raw!r}) returned {result!r}, expected {expected!r}."
    )


# ── Git-mode line counts (numstat) ─────────────────────────────────────────


def _init_git_with_commit(tmp_path: Path, name: str, content: str) -> dict[str, str]:
    """Init a git repo in *tmp_path* with one committed file, return the env."""
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)
    (tmp_path / name).write_text(content)
    subprocess.run(["git", "add", name], cwd=tmp_path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True, env=env
    )
    return env


def _trusted_test_git(
    argv: list[str], cwd: Path, timeout: float
) -> subprocess.CompletedProcess[bytes]:
    """Execute Git only for repositories created by these tests."""
    return subprocess.run(
        ["git", *argv], cwd=cwd, timeout=timeout, capture_output=True, env=_git_env()
    )


def test_multi_repo_parent_preserves_head_changes_and_recovers_without_hooks(
    tmp_path: Path,
) -> None:
    for name in ("alpha", "beta"):
        repo = tmp_path / name
        repo.mkdir()
        _init_git_with_commit(repo, "same.txt", f"{name} original\n")
        (repo / "gone.txt").write_text("delete me\n")
        _trusted_test_git(["add", "."], repo, 5).check_returncode()
        _trusted_test_git(["commit", "-m", "add deletion target"], repo, 5).check_returncode()
    alpha, beta = tmp_path / "alpha", tmp_path / "beta"
    (alpha / "same.txt").write_text("staged\n")
    _trusted_test_git(["add", "same.txt"], alpha, 5).check_returncode()
    (alpha / "same.txt").write_text("staged\nunstaged\n")
    (alpha / "new.txt").write_text("new\n")
    (beta / "same.txt").write_text("beta changed\n")
    (beta / "gone.txt").unlink()
    registry = create_filesystem_registry(tmp_path)
    assert isinstance(registry, MultiRepositoryFilesystemRegistry)
    reader = registry.with_git_runner(_trusted_test_git)
    expected = {
        "alpha/same.txt": "modified",
        "alpha/new.txt": "created",
        "beta/same.txt": "modified",
        "beta/gone.txt": "deleted",
    }
    changes = reader.list_changed_files("session", limit=100)
    assert {record["path"]: record["status"] for record in changes} == expected
    assert all(record["repository_root"] == record["path"].split("/")[0] for record in changes)
    for name in ("alpha", "beta"):
        assert reader.get_baseline(f"{name}/same.txt") == f"{name} original\n"
    assert reader.get_baseline("beta/gone.txt") == "delete me\n"
    assert reader.get_baseline("alpha/new.txt") is None
    assert reader.get_baseline("alpha/absent.txt") is None

    # Existing fallback events must neither override Git nor omit loose-file edits.
    registry.seed_snapshot("alpha/same.txt", "wrong original", session_id="session")
    # Git owns the listing for repository paths, so writers skip the revert read there.
    assert registry.revert_generation("alpha/same.txt", session_id="session") is None
    registry.record_change("alpha/same.txt", "created", "session")
    registry.record_change("alpha/phantom.txt", "modified", "session")
    (tmp_path / "notes.txt").write_text("after")
    registry.seed_snapshot("notes.txt", "before", session_id="session")
    assert registry.revert_generation("notes.txt", session_id="session") is not None
    registry.record_change("notes.txt", "modified", "session")
    assert {r["path"]: r["status"] for r in reader.list_changed_files("session", limit=100)} == {
        **expected,
        "notes.txt": "modified",
    }
    assert reader.get_baseline("alpha/same.txt") == "alpha original\n"
    assert reader.get_baseline("notes.txt") == "before"

    # Reconstruct the registry as after a runner restart, retaining only disk state.
    restarted = MultiRepositoryFilesystemRegistry(tmp_path).with_git_runner(_trusted_test_git)
    assert {
        r["path"]: r["status"] for r in restarted.list_changed_files("session", limit=100)
    } == expected
    _trusted_test_git(["add", "."], alpha, 5).check_returncode()
    _trusted_test_git(["commit", "-m", "finish alpha"], alpha, 5).check_returncode()
    _trusted_test_git(["restore", "."], beta, 5).check_returncode()
    assert restarted.list_changed_files("session", limit=100) == []
    (beta / "same.txt").write_text("next edit\n")
    assert [r["path"] for r in restarted.list_changed_files("session", limit=100)] == [
        "beta/same.txt"
    ]
    for index in range(10_001):
        registry.record_change(f"beta/old-{index}", "deleted", "history")
    registry.record_change("notes.txt", "deleted", "history")
    assert {r["path"] for r in reader.list_changed_files("history", limit=100)} == {
        "beta/same.txt",
        "notes.txt",
    }
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    _trusted_test_git(["init"], unborn, 5).check_returncode()
    assert reader.get_baseline("unborn/new.txt") is None


def test_nested_worktree_changes_follow_git_after_a_shell_rename(tmp_path: Path) -> None:
    project = tmp_path / "code" / "project"
    (project / "src").mkdir(parents=True)
    _init_git_with_commit(project, "src/old_name.py", "def greet():\n    return 'hi'\n")
    _trusted_test_git(
        ["worktree", "add", "-b", "feature", "../project-wt"], project, 5
    ).check_returncode()
    worktree = tmp_path / "code" / "project-wt"
    old, new = "code/project-wt/src/old_name.py", "code/project-wt/src/new_name.py"
    registry = create_filesystem_registry(tmp_path)
    assert isinstance(registry, MultiRepositoryFilesystemRegistry)
    calls: list[Path] = []

    def run_git(argv: list[str], cwd: Path, timeout: float) -> subprocess.CompletedProcess[bytes]:
        calls.append(cwd)
        return _trusted_test_git(argv, cwd, timeout)

    reader = registry.with_git_runner(run_git)
    (worktree / "src" / "old_name.py").write_text("def greet():\n    return 'hello world'\n")
    registry.record_change(old, "modified", "session")

    # The agent renames the file from its shell, which records nothing.
    _trusted_test_git(["mv", "src/old_name.py", "src/new_name.py"], worktree, 5).check_returncode()
    changes = reader.list_changed_files("session", limit=100)
    assert [(r["path"], r["status"], r.get("repository_root")) for r in changes] == [
        (new, "modified", "code/project-wt")
    ]
    assert set(calls) == {worktree}
    stale = reader.get_changed_file("session", old)
    assert stale is not None
    assert (stale["status"], stale["repository_root"]) == ("deleted", "code/project-wt")

    _trusted_test_git(["commit", "-am", "rename"], worktree, 5).check_returncode()
    assert reader.list_changed_files("session", limit=100) == []
    (worktree / "src" / "new_name.py").write_text("next edit\n")
    assert not registry.needs_snapshot(new)
    cold = MultiRepositoryFilesystemRegistry(tmp_path).with_git_runner(_trusted_test_git)
    record = cold.get_changed_file("session", new)
    assert record is not None and record["repository_root"] == "code/project-wt"
    assert cold.get_baseline(new) == "def greet():\n    return 'hello world'\n"


@pytest.mark.parametrize(
    ("outer", "inner"),
    [
        ("group/outer", "group/outer/inner"),
        ("code/project", "code/project/.claude/worktrees/feat"),
    ],
    ids=["untracked-repository", "in-repository-worktree"],
)
def test_nested_repository_root_is_not_listed_as_a_parent_change(
    tmp_path: Path, outer: str, inner: str
) -> None:
    outer_repo = tmp_path / outer
    outer_repo.mkdir(parents=True)
    _init_git_with_commit(outer_repo, "README.md", "outer\n")
    if inner.endswith("/feat"):
        _trusted_test_git(
            ["worktree", "add", "-b", "feat", ".claude/worktrees/feat"], outer_repo, 5
        ).check_returncode()
    else:
        (tmp_path / inner).mkdir()
        _init_git_with_commit(tmp_path / inner, "README.md", "inner\n")
    registry = create_filesystem_registry(tmp_path)
    reader = registry.with_git_runner(_trusted_test_git)
    for root in (outer, inner):
        (tmp_path / root / "README.md").write_text("edited\n")
        registry.record_change(f"{root}/README.md", "modified", "session")

    changes = reader.list_changed_files("session", limit=100)
    assert {(r["path"], r["status"], r.get("repository_root")) for r in changes} == {
        (f"{inner}/README.md", "modified", inner),
        (f"{outer}/README.md", "modified", outer),
    }
    assert len(changes) == 2


@pytest.mark.parametrize("outer", ["outer", "group/outer"])
@pytest.mark.parametrize(("gitlink", "status"), [("staged", "created"), ("moved", "modified")])
def test_tracked_nested_repository_keeps_its_gitlink_change(
    tmp_path: Path, outer: str, gitlink: str, status: str
) -> None:
    outer_repo = tmp_path / outer
    inner_repo = outer_repo / "inner"
    outer_repo.mkdir(parents=True)
    _init_git_with_commit(outer_repo, "README.md", "outer\n")
    inner_repo.mkdir()
    _init_git_with_commit(inner_repo, "README.md", "inner\n")
    _trusted_test_git(["add", "inner"], outer_repo, 5).check_returncode()
    if gitlink == "moved":
        _trusted_test_git(["commit", "-qm", "track inner"], outer_repo, 5).check_returncode()
        (inner_repo / "README.md").write_text("moved\n")
        _trusted_test_git(["commit", "-qam", "move inner"], inner_repo, 5).check_returncode()
    registry = create_filesystem_registry(tmp_path)
    reader = registry.with_git_runner(_trusted_test_git)
    for root in (outer_repo, inner_repo):
        (root / "README.md").write_text("edited\n")
        registry.record_change(f"{root.relative_to(tmp_path)}/README.md", "modified", "session")

    changes = reader.list_changed_files("session", limit=100)
    assert {(r["path"], r["status"], r.get("repository_root")) for r in changes} == {
        (f"{outer}/inner/README.md", "modified", f"{outer}/inner"),
        (f"{outer}/inner", status, outer),
        (f"{outer}/README.md", "modified", outer),
    }


def test_nested_repository_discovery_probes_each_ancestor_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "deep" / "tree" / "repo"
    repo.mkdir(parents=True)
    _init_git_with_commit(repo, "README.md", "readme\n")
    registry = MultiRepositoryFilesystemRegistry(tmp_path)
    for index in range(20):
        for path in (f"deep/tree/repo/pkg/{index}/f.py", f"deep/tree/loose/{index}/f.py"):
            (tmp_path / path).parent.mkdir(parents=True)
            (tmp_path / path).write_text("new\n")
            registry.record_change(path, "created", "session")
    probes: Counter[Path] = Counter()
    is_repository = MultiRepositoryFilesystemRegistry._is_repository

    def counting_is_repository(
        self: MultiRepositoryFilesystemRegistry, root: Path, **kwargs: Any
    ) -> bool:
        probes[root.relative_to(tmp_path)] += 1
        return is_repository(self, root, **kwargs)

    monkeypatch.setattr(
        MultiRepositoryFilesystemRegistry, "_is_repository", counting_is_repository
    )
    changes = registry.with_git_runner(_trusted_test_git).list_changed_files("session", limit=100)
    assert sorted((r["path"], r.get("repository_root")) for r in changes) == sorted(
        [(f"deep/tree/repo/pkg/{i}/f.py", "deep/tree/repo") for i in range(20)]
        + [(f"deep/tree/loose/{i}/f.py", None) for i in range(20)]
    )
    assert probes[Path("deep/tree")] == 1
    assert {count for path, count in probes.items() if len(path.parts) > 1} == {1}


def test_nested_discovery_skips_repositories_reached_through_symlinked_directories(
    tmp_path: Path,
) -> None:
    workspace, outside = tmp_path / "workspace", tmp_path / "outside"
    (workspace / "group" / "repo").mkdir(parents=True)
    (workspace / "group" / "repo" / "file.txt").write_text("edited\n")
    _init_fake_git_repo(outside / "repo")
    registry = MultiRepositoryFilesystemRegistry(workspace)
    registry.record_change("group/repo/file.txt", "modified", "session")
    shutil.rmtree(workspace / "group")
    (workspace / "group").symlink_to(outside, target_is_directory=True)

    reader = registry.with_git_runner(lambda *_args: pytest.fail("ran Git outside the workspace"))
    changes = reader.list_changed_files("session", limit=100)
    assert [(r["path"], r["status"], r.get("repository_root")) for r in changes] == [
        ("group/repo/file.txt", "modified", None)
    ]


def test_directories_with_invalid_git_entries_keep_recorded_changes(tmp_path: Path) -> None:
    registry = MultiRepositoryFilesystemRegistry(tmp_path)
    paths = [
        "binary/w.txt",
        "group/binary/z.txt",
        "group/vendor/x.txt",
        "notes.txt",
        "vendor/y.txt",
    ]
    for path in paths:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("edited\n")
        registry.record_change(path, "modified", "session")
    (tmp_path / "group" / "vendor" / ".git").mkdir()
    (tmp_path / "vendor" / ".git").mkdir()
    (tmp_path / "group" / "binary" / ".git").write_bytes(b"\xff")
    (tmp_path / "binary" / ".git").write_bytes(b"\xff")
    reader = registry.with_git_runner(lambda *_args: pytest.fail("ran Git outside a repository"))
    changes = reader.list_changed_files("session", limit=100)
    assert sorted((r["path"], r.get("repository_root")) for r in changes) == [
        (path, None) for path in paths
    ]
    for path in ("group/binary/z.txt", "group/vendor/x.txt"):
        record = reader.get_changed_file("session", path)
        assert record is not None and "repository_root" not in record


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root bypasses permission checks"
)
def test_unsearchable_folders_keep_recorded_changes(tmp_path: Path) -> None:
    registry = MultiRepositoryFilesystemRegistry(tmp_path)
    paths = ["locked/x.txt", "loose/locked/sub/y.txt", "notes.txt"]
    for path in paths:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("edited\n")
        registry.record_change(path, "modified", "session")
    locked = [tmp_path / "locked", tmp_path / "loose" / "locked"]
    for directory in locked:
        directory.chmod(0o600)
    try:
        reader = registry.with_git_runner(
            lambda *_args: pytest.fail("ran Git outside a repository")
        )
        changes = reader.list_changed_files("session", limit=100)
        records = [reader.get_changed_file("session", path) for path in paths[:2]]
    finally:
        for directory in locked:
            directory.chmod(0o700)
    assert sorted((r["path"], r.get("repository_root")) for r in changes) == [
        (path, None) for path in paths
    ]
    assert all(record is not None and "repository_root" not in record for record in records)


def test_overlapping_repositories_list_each_path_under_its_nearest_repository(
    tmp_path: Path,
) -> None:
    outer = tmp_path / "outer"
    (outer / "inner").mkdir(parents=True)
    _init_git_with_commit(outer, "inner/file.txt", "original\n")
    _init_git_with_commit(outer / "inner", "file.txt", "original\n")
    (outer / "inner" / "file.txt").write_text("edited\n")
    registry = MultiRepositoryFilesystemRegistry(tmp_path)
    registry.record_change("outer/inner/file.txt", "modified", "session")
    reader = registry.with_git_runner(_trusted_test_git)
    changes = reader.list_changed_files("session", limit=100)
    assert [(r["path"], r["status"], r.get("repository_root")) for r in changes] == [
        ("outer/inner/file.txt", "modified", "outer/inner")
    ]
    record = reader.get_changed_file("session", "outer/inner/file.txt")
    assert record is not None and record["repository_root"] == "outer/inner"


@pytest.mark.parametrize("repository_count", [1, 4, 8])
def test_multi_repo_git_command_bounds_and_cold_scoped_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository_count: int
) -> None:
    for index in range(repository_count):
        repo = tmp_path / f"repo-{index}"
        repo.mkdir()
        _init_git_with_commit(repo, "same.txt", "original\n")
        (repo / "same.txt").write_text("changed\n")
    for index in range(20):
        (tmp_path / f"ordinary-{index}").mkdir()
    _init_fake_git_repo(tmp_path / "ordinary-0" / "nested")
    (tmp_path / "alias").symlink_to(tmp_path / "repo-0", target_is_directory=True)
    calls: list[tuple[str, Path]] = []

    def run_git(argv: list[str], cwd: Path, timeout: float) -> subprocess.CompletedProcess[bytes]:
        assert 0 < timeout <= 8
        calls.append((argv[0], cwd))
        return _trusted_test_git(argv, cwd, timeout)

    reader = MultiRepositoryFilesystemRegistry(tmp_path).with_git_runner(run_git)
    assert len(reader.list_changed_files("session", limit=100)) == repository_count
    assert calls == [
        (command, tmp_path / f"repo-{i}")
        for i in range(repository_count)
        for command in ("status", "diff")
    ]
    calls.clear()
    cold = MultiRepositoryFilesystemRegistry(tmp_path).with_git_runner(run_git)
    monkeypatch.setattr(
        cold, "_repository_roots", lambda _session: pytest.fail("scoped read scanned siblings")
    )
    record = cold.get_changed_file("session", "repo-0/same.txt")
    assert record is not None and record["repository_root"] == "repo-0"
    assert cold.get_baseline("repo-0/same.txt") == "original\n"
    assert calls == [("status", tmp_path / "repo-0"), ("show", tmp_path / "repo-0")]


@pytest.mark.parametrize("boundary", ["repositories", "nested_repositories", "entries", "time"])
def test_multi_repo_discovery_bounds_fail_without_partial_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    reader = MultiRepositoryFilesystemRegistry(tmp_path).with_git_runner(
        lambda *_args: pytest.fail("discovery must finish before running Git")
    )
    for index in range(33):
        if boundary == "nested_repositories":
            _init_fake_git_repo(tmp_path / "group" / str(index))
            reader.record_change(f"group/{index}/file.txt", "modified", "session")
        else:
            _init_fake_git_repo(tmp_path / str(index))
    with monkeypatch.context() as patches:
        patches.setattr("omnigent.runtime.filesystem_registry.time.monotonic", lambda: 0)
        if boundary == "entries":
            entry = SimpleNamespace(name="file.txt", is_dir=lambda **_: False)
            patches.setattr(
                "omnigent.runtime.filesystem_registry.os.scandir",
                lambda _: nullcontext(iter([entry] * 65_537)),
            )
        elif boundary == "time":
            clock = iter([0, 0.251])
            patches.setattr(
                "omnigent.runtime.filesystem_registry.time.monotonic", lambda: next(clock)
            )
        with pytest.raises(GitStatusUnavailable, match=r"discovery limit|32 repositories"):
            reader.list_changed_files("session", limit=100)


def test_nested_discovery_deadline_keeps_recorded_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outer, top = tmp_path / "group" / "outer", tmp_path / "top"
    (outer / "inner").mkdir(parents=True)
    (top / "src").mkdir(parents=True)
    _init_git_with_commit(outer, ".gitignore", "inner/\n")
    _init_git_with_commit(outer / "inner", "file.txt", "original\n")
    _init_git_with_commit(top, "src/file.txt", "original\n")
    registry = MultiRepositoryFilesystemRegistry(tmp_path)
    for path, status in (
        ("group/outer/new.txt", "created"),
        ("group/outer/inner/file.txt", "modified"),
        ("top/src/file.txt", "modified"),
    ):
        (tmp_path / path).write_text("edited\n")
        registry.record_change(path, status, "session")
    _trusted_test_git(["commit", "-am", "edit"], top, 5).check_returncode()
    reader = registry.with_git_runner(_trusted_test_git)
    # The deadline passes after the outer repository is found, before its ignored child.
    clock = itertools.chain([0, 0, 0, 0], itertools.repeat(0.251))
    with monkeypatch.context() as patches:
        patches.setattr("omnigent.runtime.filesystem_registry.time.monotonic", lambda: next(clock))
        changes = reader.list_changed_files("session", limit=100)
    assert sorted((r["path"], r.get("repository_root")) for r in changes) == [
        ("group/outer/inner/file.txt", None),
        ("group/outer/new.txt", "group/outer"),
    ]
    changes = registry.with_git_runner(_trusted_test_git).list_changed_files("session", limit=100)
    assert sorted((r["path"], r.get("repository_root")) for r in changes) == [
        ("group/outer/inner/file.txt", "group/outer/inner"),
        ("group/outer/new.txt", "group/outer"),
    ]


def test_large_parent_preserves_loose_files_and_discovers_late_repositories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(1025):
        (tmp_path / str(index)).mkdir()
    reader = MultiRepositoryFilesystemRegistry(tmp_path).with_git_runner(_trusted_test_git)
    reader.record_change("notes.txt", "deleted", "session")
    with monkeypatch.context() as patches:
        patches.setattr("omnigent.runtime.filesystem_registry.time.monotonic", lambda: 0)
        assert [r["path"] for r in reader.list_changed_files("session", limit=100)] == [
            "notes.txt"
        ]
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_with_commit(repo, "file.txt", "original")
        (repo / "file.txt").write_text("changed")
        assert {r["path"] for r in reader.list_changed_files("session", limit=100)} == {
            "notes.txt",
            "repo/file.txt",
        }


@pytest.mark.parametrize("failure", ["deadline", "timeout", "helper", "nonzero"])
def test_multi_repo_baseline_failures_are_not_missing_originals(
    tmp_path: Path, failure: str
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_with_commit(repo, "file.txt", "original")

    def failed_show(
        argv: list[str], cwd: Path, timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        assert argv == ["show", "HEAD:file.txt"]
        if failure == "deadline":
            raise GitStatusUnavailable("Repository changes exceeded the eight-second budget")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        if failure == "helper":
            raise OSError("Git output exceeds the 10 MiB read limit")
        return subprocess.CompletedProcess(argv, 128, b"", b"fatal: unable to read tree\n")

    reader = MultiRepositoryFilesystemRegistry(tmp_path).with_git_runner(failed_show)
    with pytest.raises(GitStatusUnavailable):
        reader.get_baseline("repo/file.txt")


def _corrupt_repository(repo: Path) -> None:
    """Create a committed repository at *repo* whose index git can no longer read."""
    repo.mkdir(parents=True)
    _init_git_with_commit(repo, "file.txt", "original")
    (repo / ".git" / "index").write_bytes(b"not an index")


def test_multi_repo_requires_runner_and_surfaces_failed_repository(tmp_path: Path) -> None:
    _corrupt_repository(tmp_path / "broken")
    registry = MultiRepositoryFilesystemRegistry(tmp_path)
    with pytest.raises(GitStatusUnavailable, match="session runner"):
        registry.list_changed_files("session", limit=100)
    with pytest.raises(GitStatusUnavailable, match="Repository 'broken': git status exited"):
        registry.with_git_runner(_trusted_test_git).list_changed_files("session", limit=100)


@pytest.mark.parametrize(
    "entry_kind",
    [
        "stray_git_directory",
        "orphaned_worktree",
        pytest.param("unreadable", marks=pytest.mark.posix_only),
        pytest.param("fifo_link", marks=pytest.mark.posix_only),
    ],
)
def test_multi_repo_entries_git_cannot_read_are_plain_folders(
    tmp_path: Path, entry_kind: str
) -> None:
    """A sibling git cannot read as a repository must not fail every repository's listing."""
    if entry_kind == "unreadable" and os.geteuid() == 0:
        pytest.skip("root enters every directory")
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_with_commit(repo, "file.txt", "original")
    (repo / "file.txt").write_text("changed")
    entry = tmp_path / "tooling"
    if entry_kind == "stray_git_directory":
        (entry / ".git").mkdir(parents=True)
    elif entry_kind == "orphaned_worktree":
        entry.mkdir()
        (entry / ".git").write_text(
            f"gitdir: {tmp_path / 'deleted' / '.git' / 'worktrees' / 'x'}\n"
        )
    elif entry_kind == "fifo_link":
        entry.mkdir()
        os.mkfifo(entry / ".git")
    else:
        entry.mkdir()
        entry.chmod(0)
    try:
        reader = MultiRepositoryFilesystemRegistry(tmp_path).with_git_runner(_trusted_test_git)
        reader.record_change("tooling/notes.txt", "modified", "session")
        rows = {
            r["path"]: r.get("repository_root")
            for r in reader.list_changed_files("session", limit=100)
        }
        assert rows == {"repo/file.txt": "repo", "tooling/notes.txt": None}
        record = reader.get_changed_file("session", "repo/file.txt")
        assert record is not None and record["repository_root"] == "repo"
        assert reader.get_baseline("repo/file.txt") == "original"
    finally:
        entry.chmod(0o755)


@pytest.mark.posix_only
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "marker", ["fifo_commondir", "device_commondir", "oversized_commondir", "oversized_link"]
)
def test_multi_repo_discovery_reads_git_markers_without_blocking(
    tmp_path: Path, marker: str
) -> None:
    """A sibling's git metadata can't stall or exhaust discovery or routing."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_with_commit(repo, "file.txt", "original")
    (repo / "file.txt").write_text("changed")
    entry = tmp_path / "tooling"
    entry.mkdir()
    # Otherwise a complete git directory, so only the odd marker keeps the entry from passing.
    linked_git_dir = tmp_path / "linked-git-dir"
    (linked_git_dir / "objects").mkdir(parents=True)
    (linked_git_dir / "refs").mkdir()
    (linked_git_dir / "HEAD").write_text("ref: refs/heads/main\n")
    if marker == "oversized_link":
        # A valid link once stripped, so only the size cap keeps it from reading as a repository.
        (entry / ".git").write_text(f"gitdir: {linked_git_dir}\n" + " " * (1 << 20))
    else:
        (entry / ".git").write_text(f"gitdir: {linked_git_dir}\n")
    if marker == "fifo_commondir":
        os.mkfifo(linked_git_dir / "commondir")
    elif marker == "device_commondir":
        (linked_git_dir / "commondir").symlink_to("/dev/zero")
    elif marker == "oversized_commondir":
        (linked_git_dir / "commondir").write_text(f"{linked_git_dir}\n" + " " * (1 << 20))
    reader = MultiRepositoryFilesystemRegistry(tmp_path).with_git_runner(_trusted_test_git)
    rows = reader.list_changed_files("session", limit=100)
    assert [row["path"] for row in rows] == ["repo/file.txt"]
    assert reader.needs_snapshot("tooling/notes.txt")  # routed as an ordinary folder


@pytest.mark.parametrize(
    "commondir", [b"a\x00b\n", b"  \n", b"../loop\n"], ids=["nul", "blank", "symlink_loop"]
)
def test_workspace_registry_survives_a_commondir_git_cannot_use(
    tmp_path: Path, commondir: bytes
) -> None:
    """A ``commondir`` git can't use makes no repository, and never stops discovery."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _init_git_with_commit(workspace, "file.txt", "original")
    (workspace / "loop").symlink_to("loop")  # resolving through it never ends
    (workspace / ".git" / "commondir").write_bytes(commondir)

    assert detect_git_root(workspace) is None
    registry = create_filesystem_registry(workspace)
    assert isinstance(registry, MultiRepositoryFilesystemRegistry)
    # The registry it falls back to reads the workspace as ordinary files too.
    reader = registry.with_git_runner(_trusted_test_git)
    assert reader.list_changed_files("session", limit=100) == []
    assert reader.needs_snapshot("file.txt")
    assert reader.get_baseline("file.txt") is None


@pytest.mark.parametrize("target", ["absolute", "relative"])
def test_multi_repo_lists_a_repository_whose_git_directory_names_a_common_dir(
    tmp_path: Path, target: str
) -> None:
    """A ``.git`` directory may point at the object and ref store it shares by ``commondir``."""
    clone = tmp_path / "clone"
    clone.mkdir()
    _init_git_with_commit(clone, "file.txt", "original")
    linked = tmp_path / "linked"
    subprocess.run(
        ["git", "worktree", "add", "-q", str(linked)],
        cwd=clone,
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    # The worktree's own git directory, moved in place of its link: HEAD, index, commondir.
    own_git_dir = Path((linked / ".git").read_text().removeprefix("gitdir:").strip())
    (linked / ".git").unlink()
    shutil.copytree(own_git_dir, linked / ".git")
    store = clone / ".git"
    named = store if target == "absolute" else Path(os.path.relpath(store, linked / ".git"))
    (linked / ".git" / "commondir").write_text(f"{named}\n")
    (linked / "file.txt").write_text("changed")

    reader = MultiRepositoryFilesystemRegistry(tmp_path).with_git_runner(_trusted_test_git)
    rows = {
        row["path"]: row.get("repository_root")
        for row in reader.list_changed_files("session", limit=100)
    }
    assert rows == {"linked/file.txt": "linked"}
    assert reader.get_baseline("linked/file.txt") == "original"
    assert not reader.needs_snapshot("linked/file.txt")  # git tracks the folder's files


@pytest.mark.posix_only
def test_multi_repo_lists_a_worktree_whose_git_dir_name_is_not_utf8(tmp_path: Path) -> None:
    """A linked worktree whose git directory has a non-UTF-8 name is still a repository."""
    clone = tmp_path / "clone"
    clone.mkdir()
    _init_git_with_commit(clone, "file.txt", "original")
    added = os.fsencode(tmp_path) + b"/wt\xff"
    try:
        subprocess.run(
            ["git", "worktree", "add", "-q", os.fsdecode(added)],
            cwd=clone,
            check=True,
            capture_output=True,
            env=_git_env(),
        )
    except subprocess.CalledProcessError as exc:  # a filesystem that takes only UTF-8 names
        pytest.skip(f"git can't add a worktree with a non-UTF-8 name here: {exc.stderr!r}")
    os.rename(added, tmp_path / "worktree")  # its .git link still names the non-UTF-8 git dir
    (tmp_path / "worktree" / "file.txt").write_text("changed")

    reader = MultiRepositoryFilesystemRegistry(tmp_path).with_git_runner(_trusted_test_git)
    rows = {
        row["path"]: row.get("repository_root")
        for row in reader.list_changed_files("session", limit=100)
    }
    assert rows == {"worktree/file.txt": "worktree"}
    assert reader.get_baseline("worktree/file.txt") == "original"
    assert not reader.needs_snapshot("worktree/file.txt")  # git tracks the worktree's files


def test_multi_repo_routing_follows_what_the_latest_listing_found(tmp_path: Path) -> None:
    """Routing keeps each verdict until a listing or a changed ``.git`` entry renews it."""
    clone = tmp_path / "clone"
    clone.mkdir()
    _init_git_with_commit(clone, "file.txt", "original")
    linked = tmp_path / "linked"
    subprocess.run(
        ["git", "worktree", "add", "-q", str(linked)],
        cwd=clone,
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    registry = MultiRepositoryFilesystemRegistry(tmp_path)
    assert not registry.needs_snapshot("linked/file.txt")  # git tracks the worktree's files

    # The worktree stops being a repository while its `.git` link file stays the same.
    worktree_head = clone / ".git" / "worktrees" / "linked" / "HEAD"
    head = worktree_head.read_bytes()
    worktree_head.unlink()
    reader = registry.with_git_runner(_trusted_test_git)
    reader.record_change("linked/notes.txt", "modified", "session")
    rows = {
        r["path"]: r.get("repository_root")
        for r in reader.list_changed_files("session", limit=100)
    }
    assert rows == {"linked/notes.txt": None}  # the listing treats it as an ordinary folder
    assert registry.needs_snapshot("linked/file.txt")  # and routing now agrees with it

    # Repaired, with a changed `.git` link: routing checks again without waiting for a listing.
    worktree_head.write_bytes(head)
    git_link = linked / ".git"
    git_link.write_text(git_link.read_text() + "\n")
    assert not registry.needs_snapshot("linked/file.txt")


@pytest.mark.parametrize("multi_repository", [False, True])
def test_nested_changed_file_paths_use_forward_slashes(
    tmp_path: Path, multi_repository: bool
) -> None:
    """Nested changed-file paths use ``/`` on every OS and read back by the same path.

    The web groups folders and builds links on ``/``; a Windows host must not
    report ``docs\\guide\\notes.md``.
    """
    repo = tmp_path / "alpha" if multi_repository else tmp_path
    (repo / "docs" / "guide").mkdir(parents=True)
    _init_git_with_commit(repo, "docs/guide/notes.md", "one\n")
    (repo / "docs" / "guide" / "notes.md").write_text("two\n")
    (repo / "docs" / "guide" / "new.md").write_text("new\n")
    registry = create_filesystem_registry(tmp_path)
    if multi_repository:
        assert isinstance(registry, MultiRepositoryFilesystemRegistry)
        registry = registry.with_git_runner(_trusted_test_git)
    prefix = "alpha/" if multi_repository else ""
    changed = f"{prefix}docs/guide/notes.md"

    paths = {record["path"] for record in registry.list_changed_files("session", limit=100)}

    assert paths == {changed, f"{prefix}docs/guide/new.md"}
    record = registry.get_changed_file("session", changed)
    assert record is not None and record["path"] == changed
    assert registry.get_baseline(changed) == "one\n"


def test_git_line_counts_modified(tmp_path: Path) -> None:
    """A tracked modified file reports added/removed line counts from numstat."""
    _init_git_with_commit(tmp_path, "f.py", "a\nb\nc\n")
    (tmp_path / "f.py").write_text("a\nB\nc\nd\n")  # 1 line changed, 1 added → +2 -1

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    [rec] = reg.list_changed_files("any-conv", limit=100)
    assert rec["status"] == "modified"
    assert rec["lines_added"] == 2, rec
    assert rec["lines_removed"] == 1, rec


def test_git_line_counts_untracked_is_none(tmp_path: Path) -> None:
    """An untracked new file (absent from `git diff HEAD`) reports no diff counts.

    Counts come only from numstat; git doesn't diff untracked files, so the UI
    omits the counter for them. Untracked text files count ``untracked_lines``.
    """
    _init_git_with_commit(tmp_path, "tracked.py", "x\n")
    (tmp_path / "tracked.py").write_text("x\ny\n")
    (tmp_path / "new.py").write_text("one\ntwo\nthree")
    (tmp_path / "empty.txt").write_text("")
    (tmp_path / "blob.bin").write_bytes(b"a\0b\n")
    os.symlink("new.py", tmp_path / "link.py")

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    records = {r["path"]: r for r in reg.list_changed_files("any-conv", limit=100)}
    assert {path: r.get("untracked_lines") for path, r in records.items()} == {
        "tracked.py": None,
        "new.py": 3,
        "empty.txt": 0,
        "blob.bin": None,
        "link.py": None,
    }
    assert "untracked_lines" not in records["tracked.py"]
    rec = records["new.py"]
    assert rec["status"] == "created"
    assert rec["lines_added"] is None, rec
    assert rec["lines_removed"] is None, rec


def test_git_untracked_lines_never_read_through_links_or_fifos(tmp_path: Path) -> None:
    """Symlinks swapped in after ``git status`` (even the root) and ``..`` never redirect reads."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("a\nb\n")
    workspace = tmp_path / "workspace"
    (workspace / "real").mkdir(parents=True)
    (workspace / "real" / "new.txt").write_text("a\nb\n")
    os.symlink(outside, workspace / "swapped")
    os.mkfifo(workspace / "pipe")
    paths = ["real/new.txt", "swapped/secret.txt", "pipe", "../outside/secret.txt"]
    records = [{"path": path, "bytes": 4} for path in paths]

    _count_untracked_lines(workspace, records, set(paths))
    assert [r["untracked_lines"] for r in records] == [2, None, None, None]

    os.symlink(outside, tmp_path / "swapped_root")
    swapped_root = [{"path": "secret.txt", "bytes": 4}]
    _count_untracked_lines(tmp_path / "swapped_root", swapped_root, {"secret.txt"})
    assert swapped_root[0]["untracked_lines"] is None


def test_git_untracked_lines_read_past_short_reads(tmp_path: Path, monkeypatch) -> None:
    """A short read is not EOF: the count and the NUL check cover the whole file."""
    (tmp_path / "text.txt").write_bytes(b"one\ntwo\n")
    (tmp_path / "late_nul.txt").write_bytes(b"one\n\0two\n")
    real_read = os.read
    monkeypatch.setattr(os, "read", lambda fd, size: real_read(fd, min(size, 4)))
    records = [{"path": path, "bytes": 9} for path in ("text.txt", "late_nul.txt")]

    _count_untracked_lines(tmp_path, records, {"text.txt", "late_nul.txt"})
    assert [r["untracked_lines"] for r in records] == [2, None]


def test_git_untracked_lines_reserve_reads_before_they_start(tmp_path: Path, monkeypatch) -> None:
    """Failed and grown reads still spend their allowance, so the budget bounds every byte read."""
    monkeypatch.setattr(
        "omnigent.runtime.filesystem_registry._UNTRACKED_LINES_MAX_TOTAL_BYTES", 20
    )
    paths = ["grown.txt", *(f"fails_{index}.txt" for index in range(4))]
    for path in paths:
        (tmp_path / path).write_bytes(b"1\n2\n3\n4\n")
    # grown.txt was listed before it doubled; the others fail after their first chunk.
    records = [{"path": path, "bytes": 4 if path == "grown.txt" else 8} for path in paths]
    consumed = 0
    real_read = os.read

    def read_one_chunk_then_fail(fd: int, size: int) -> bytes:
        nonlocal consumed
        if os.lseek(fd, 0, os.SEEK_CUR):
            raise OSError("injected I/O error")
        chunk = real_read(fd, size)
        consumed += len(chunk)
        return chunk

    monkeypatch.setattr(os, "read", read_one_chunk_then_fail)

    _count_untracked_lines(tmp_path, records, set(paths))
    assert [r["untracked_lines"] for r in records] == [None] * len(paths)
    assert consumed <= 20


def test_multi_repo_untracked_lines_share_one_budget_newest_first(
    tmp_path: Path, monkeypatch
) -> None:
    """Repositories share the listing's budget, spent on the newest file first."""
    monkeypatch.setattr("omnigent.runtime.filesystem_registry._UNTRACKED_LINES_MAX_FILES", 1)
    for age, name in enumerate(("beta", "alpha")):
        repo = tmp_path / name
        repo.mkdir()
        _init_git_with_commit(repo, "same.txt", "x\n")
        (repo / "new.txt").write_text("1\n2\n")
        os.utime(repo / "new.txt", (1_000_000 - age, 1_000_000 - age))

    registry = MultiRepositoryFilesystemRegistry(tmp_path).with_git_runner(_trusted_test_git)
    records = registry.list_changed_files("session", limit=100)
    assert [(r["path"], r["untracked_lines"]) for r in records] == [
        ("beta/new.txt", 2),
        ("alpha/new.txt", None),
    ]


def test_git_untracked_lines_stop_at_the_caps(tmp_path: Path, monkeypatch) -> None:
    """Newest files are read first; per-file, total and file-count caps yield ``None``."""
    monkeypatch.setattr("omnigent.runtime.filesystem_registry._UNTRACKED_LINES_MAX_FILE_BYTES", 10)
    monkeypatch.setattr(
        "omnigent.runtime.filesystem_registry._UNTRACKED_LINES_MAX_TOTAL_BYTES", 15
    )
    monkeypatch.setattr("omnigent.runtime.filesystem_registry._UNTRACKED_LINES_MAX_FILES", 2)
    _init_git_with_commit(tmp_path, "committed.py", "x\n")
    # Newest first: over the per-file cap, read, over the remaining total
    # budget, read, then past the file-count cap.
    files = [("c.txt", "x" * 11), ("a.txt", "1\n2\n3\n4\n"), ("b.txt", "1\n2\n3\n4\n")]
    files += [("d.txt", "1\n"), ("e.txt", "1\n")]
    for age, (name, content) in enumerate(files):
        (tmp_path / name).write_text(content)
        os.utime(tmp_path / name, (1_000_000 - age, 1_000_000 - age))

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    records = reg.list_changed_files("any-conv", limit=100)
    assert [(r["path"], r["untracked_lines"]) for r in records] == [
        ("c.txt", None),
        ("a.txt", 4),
        ("b.txt", None),
        ("d.txt", 1),
        ("e.txt", None),
    ]


def test_git_line_counts_staged_new_file_added_only(tmp_path: Path) -> None:
    """A staged new file IS in `git diff HEAD`, so it reports adds from numstat."""
    _init_git_with_commit(tmp_path, "committed.py", "x\n")
    (tmp_path / "new.py").write_text("one\ntwo\nthree\n")
    subprocess.run(
        ["git", "add", "new.py"], cwd=tmp_path, check=True, capture_output=True, env=_git_env()
    )

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    rec = next(r for r in reg.list_changed_files("any-conv", limit=100) if r["path"] == "new.py")
    assert rec["status"] == "created"
    assert rec["lines_added"] == 3, rec
    assert rec["lines_removed"] == 0, rec


def test_git_line_counts_deleted_removed_only(tmp_path: Path) -> None:
    """A deleted tracked file reports removed lines only (added side is 0)."""
    _init_git_with_commit(tmp_path, "gone.py", "a\nb\nc\n")
    (tmp_path / "gone.py").unlink()

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    [rec] = reg.list_changed_files("any-conv", limit=100)
    assert rec["status"] == "deleted"
    assert rec["lines_added"] == 0, rec
    assert rec["lines_removed"] == 3, rec


def test_git_line_counts_binary_is_none(tmp_path: Path) -> None:
    """A binary file reports (None, None) — numstat emits `-\\t-`."""
    _init_git_with_commit(tmp_path, "keep.txt", "hi\n")
    (tmp_path / "img.bin").write_bytes(bytes(range(256)) * 4)
    subprocess.run(
        ["git", "add", "img.bin"], cwd=tmp_path, check=True, capture_output=True, env=_git_env()
    )

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    rec = next(r for r in reg.list_changed_files("any-conv", limit=100) if r["path"] == "img.bin")
    assert rec["lines_added"] is None, rec
    assert rec["lines_removed"] is None, rec


def test_git_line_counts_numstat_failure_degrades_but_status_intact(
    tmp_path: Path, monkeypatch
) -> None:
    """If numstat fails, counts are None but the status list still renders.

    Only the numstat subprocess is broken; `git status` still runs, so the
    file must still appear (with counts degraded to None) rather than the whole
    list failing.
    """
    _init_git_with_commit(tmp_path, "f.py", "a\nb\n")
    (tmp_path / "f.py").write_text("a\nb\nc\n")

    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    real_run = subprocess.run

    def _fail_numstat(argv, *args, **kwargs):
        if isinstance(argv, list) and "--numstat" in argv:
            raise subprocess.TimeoutExpired(cmd="git diff --numstat", timeout=5)
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr("omnigent.runtime.filesystem_registry.subprocess.run", _fail_numstat)

    [rec] = reg.list_changed_files("any-conv", limit=100)
    assert rec["status"] == "modified"
    assert rec["lines_added"] is None, rec
    assert rec["lines_removed"] is None, rec


def test_git_list_tracked_files_is_relative_to_the_requested_subdir(tmp_path: Path) -> None:
    """Search relies on the index for repos too big to walk, so the listing must
    cover every tracked file, ignore untracked ones, and re-root under a scoped
    directory the way the walk reports paths."""
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)
    (tmp_path / "src" / "app").mkdir(parents=True)
    (tmp_path / "src" / "app" / "main.py").write_text("x")
    (tmp_path / "README.md").write_text("y")
    (tmp_path / "untracked.txt").write_text("z")
    subprocess.run(
        ["git", "add", "src", "README.md"], cwd=tmp_path, check=True, capture_output=True, env=env
    )
    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)

    assert reg.list_tracked_files() == ["README.md", "src/app/main.py"]
    assert reg.list_tracked_files("src") == ["app/main.py"]
    # Anchored at the repository root, a missing directory is just an empty
    # scope, not a git failure.
    assert reg.list_tracked_files("missing-dir") == []
    (tmp_path / "empty").mkdir()
    assert reg.list_tracked_files("empty") == []
    (tmp_path / "alias").symlink_to(tmp_path / "src", target_is_directory=True)
    assert reg.list_tracked_files("alias") == ["app/main.py"]
    # The index remains authoritative when a directory is absent from disk.
    (tmp_path / "src" / "app" / "main.py").unlink()
    (tmp_path / "src" / "app").rmdir()
    (tmp_path / "src").rmdir()
    assert reg.list_tracked_files("src") == ["app/main.py"]
    # A scope that cannot be resolved (a symlink loop) is a failure the caller
    # falls back from, not an exception that would abort the search.
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    assert reg.list_tracked_files("loop") is None
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "loop").symlink_to("loop")
    assert reg.list_tracked_files("nested/loop/child") is None


def test_agent_edit_registry_has_no_index_to_consult(
    registry: AgentEditFilesystemRegistry,
) -> None:
    """A non-git workspace offers neither listing, so search keeps walking."""
    assert registry.list_tracked_files() is None
    assert registry.last_changed_files() is None


def test_git_last_changed_files_snapshots_the_paths_still_on_disk(tmp_path: Path) -> None:
    """Search reuses the latest ``git status`` for untracked files. The snapshot
    must exist only after a run, keep modified and new paths, drop deleted ones,
    and hold every path git reported regardless of the returned page's limit."""
    env = _git_env()
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, env=env)
    (tmp_path / "kept.txt").write_text("a")
    (tmp_path / "gone.txt").write_text("b")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True, env=env
    )
    (tmp_path / "kept.txt").write_text("changed")
    (tmp_path / "gone.txt").unlink()
    (tmp_path / "new.txt").write_text("c")
    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)
    assert reg.last_changed_files() is None

    # limit=1 caps the page returned, not what the snapshot retains.
    reg.list_changed_files("conv", limit=1)
    assert sorted(reg.last_changed_files() or []) == ["kept.txt", "new.txt"]


def test_git_list_tracked_files_never_runs_a_nested_repositorys_hooks(tmp_path: Path) -> None:
    """A sandboxed agent can create ``sub/.git`` and point its ``core.fsmonitor``
    at any command; the scoped index read runs in this unsandboxed process, so
    it must stay anchored at the workspace's own repository and never let git
    discover the nested one. Also checks the scope still narrows correctly."""
    env = _git_env()

    def git(*args: str, cwd: Path) -> None:
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=env)

    git("init", "-q", cwd=tmp_path)
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.txt").write_text("a")
    (tmp_path / "top.txt").write_text("t")
    git("add", "-A", cwd=tmp_path)
    git("commit", "-q", "-m", "init", cwd=tmp_path)
    marker = tmp_path / "hook_ran"
    hook = tmp_path / "hook.sh"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    git("init", "-q", cwd=tmp_path / "sub")
    git("config", "core.fsmonitor", str(hook), cwd=tmp_path / "sub")
    reg = GitFilesystemRegistry(watch_path=tmp_path, git_root=tmp_path)

    assert reg.list_tracked_files("sub") == ["a.txt"]
    assert reg.list_tracked_files() == ["sub/a.txt", "top.txt"]
    assert not marker.exists(), "git discovered the nested repository and ran its hook"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def partial_clone_missing_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    """A sparse checkout with a missing tree object and a configured remote."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("OMNIGENT_GIT_READS_ALLOW_FETCH", raising=False)
    marker = tmp_path / "upload-pack-ran"
    upload_pack = tmp_path / "upload-pack.sh"
    upload_pack.write_text(f"#!/bin/sh\necho ran > '{marker}'\nexit 1\n")
    upload_pack.chmod(0o755)

    repo = tmp_path / "workspace"
    for directory in ("hidden", "kept"):
        (repo / directory).mkdir(parents=True)
        (repo / directory / "file.txt").write_text(f"{directory}\n")
    _git(repo.parent, "init", "-q", str(repo))
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
    _git(repo, "sparse-checkout", "init", "--cone", "--sparse-index")
    _git(repo, "sparse-checkout", "set", "kept")
    tree = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD:hidden"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (repo / ".git" / "objects" / tree[:2] / tree[2:]).unlink()
    _git(repo, "config", "core.repositoryformatversion", "1")
    _git(repo, "config", "extensions.partialClone", "origin")
    _git(repo, "config", "remote.origin.url", str(tmp_path / "nowhere"))
    _git(repo, "config", "remote.origin.promisor", "true")
    _git(repo, "config", "remote.origin.uploadpack", str(upload_pack))
    return repo, marker


def test_list_tracked_files_disables_fetch(
    partial_clone_missing_tree: tuple[Path, Path],
) -> None:
    repo, marker = partial_clone_missing_tree

    GitFilesystemRegistry(repo, repo).list_tracked_files()

    assert not marker.exists()


def test_change_reads_disable_fetch(partial_clone_missing_tree: tuple[Path, Path]) -> None:
    repo, marker = partial_clone_missing_tree

    # Without the missing tree, status cannot finish; the read fails instead of fetching it.
    with suppress(GitStatusUnavailable):
        GitFilesystemRegistry(repo, repo).list_changed_files("conversation", limit=50)

    assert not marker.exists()


def test_operator_switch_lets_reads_fetch_again(
    partial_clone_missing_tree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The opt-out allows the configured remote to run."""
    repo, marker = partial_clone_missing_tree
    monkeypatch.setenv("OMNIGENT_GIT_READS_ALLOW_FETCH", "1")

    GitFilesystemRegistry(repo, repo).list_tracked_files()

    assert marker.exists(), os.listdir(marker.parent)


def test_the_transport_restriction_alone_stops_the_fetch(
    partial_clone_missing_tree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git before 2.44 ignores GIT_NO_LAZY_FETCH; the empty GIT_ALLOW_PROTOCOL must still hold."""
    repo, marker = partial_clone_missing_tree
    monkeypatch.setattr(filesystem_registry, "_NO_FETCH_GIT_ENV", {"GIT_ALLOW_PROTOCOL": ""})
    registry = GitFilesystemRegistry(repo, repo)

    assert registry.list_tracked_files() is not None
    with suppress(GitStatusUnavailable):
        registry.list_changed_files("conversation", limit=50)

    assert not marker.exists()


def test_the_no_fetch_opt_out_reaches_spawned_runners() -> None:
    """The host filters a runner's env through an allowlist; the opt-out must pass it."""
    from omnigent.host.connect import _build_runner_env

    env = _build_runner_env(
        {"OMNIGENT_GIT_READS_ALLOW_FETCH": "1"},
        server_url="https://example.com",
        runner_id="runner_git_reads",
        binding_token="binding-token",
        workspace="/tmp/workspace",
        parent_pid=123,
    )

    assert env["OMNIGENT_GIT_READS_ALLOW_FETCH"] == "1"


@pytest.fixture
def blobless_clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A blobless partial clone whose HEAD blobs were never fetched.

    :returns: The clone's root, with HEAD in the index and no blob objects.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("OMNIGENT_GIT_READS_ALLOW_FETCH", raising=False)
    server = tmp_path / "server"
    server.mkdir()
    (server / "a.txt").write_text("".join(f"{n}\n" for n in range(50)))
    _git(server.parent, "init", "-q", str(server))
    _git(server, "config", "uploadpack.allowFilter", "true")
    _git(server, "add", ".")
    _git(server, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
    repo = tmp_path / "workspace"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--no-local",
        "--filter=blob:none",
        "--no-checkout",
        f"file://{server}",
        str(repo),
    )
    subprocess.run(
        ["git", "-C", str(repo), "read-tree", "HEAD"],
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
    )
    return repo


def test_a_missing_baseline_is_an_error_not_a_new_file(blobless_clone: Path) -> None:
    (blobless_clone / "a.txt").write_text("changed\n")

    with pytest.raises(GitStatusUnavailable, match="not available locally"):
        GitFilesystemRegistry(blobless_clone, blobless_clone).get_baseline("a.txt")


def test_a_missing_baseline_error_names_the_opt_in(blobless_clone: Path) -> None:
    (blobless_clone / "a.txt").write_text("changed\n")

    with pytest.raises(GitStatusUnavailable, match="OMNIGENT_GIT_READS_ALLOW_FETCH=1"):
        GitFilesystemRegistry(blobless_clone, blobless_clone).get_baseline("a.txt")


def test_a_rename_with_a_missing_blob_still_lists_the_changes(blobless_clone: Path) -> None:
    # Rename detection would need a.txt's missing HEAD blob to compare it with the edited copy.
    (blobless_clone / "c.txt").write_text("".join(f"{n}\n" for n in range(49)) + "x\n")
    subprocess.run(
        ["git", "-C", str(blobless_clone), "rm", "-q", "--cached", "a.txt"],
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
    )
    _git(blobless_clone, "add", "c.txt")

    changes = GitFilesystemRegistry(blobless_clone, blobless_clone).list_changed_files(
        "conversation", limit=50
    )

    assert {(change["path"], change["status"]) for change in changes} >= {
        ("a.txt", "deleted"),
        ("c.txt", "created"),
    }


def _submodule_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository whose submodule ``sub`` is checked out at the commit HEAD records."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("OMNIGENT_GIT_READS_ALLOW_FETCH", raising=False)
    commit = ("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q")
    library = tmp_path / "library"
    library.mkdir()
    _git(library, "init", "-q")
    (library / "lib.txt").write_text("v1\n")
    _git(library, "add", ".")
    _git(library, *commit, "-m", "v1")
    repo = tmp_path / "workspace"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "sub")
    _git(repo, *commit, "-m", "add submodule")
    return repo


def _modified_submodule_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository whose submodule ``sub`` has a new commit checked out."""
    repo = _submodule_repo(tmp_path, monkeypatch)
    commit = ("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q")
    (repo / "sub" / "lib.txt").write_text("v2\n")
    _git(repo / "sub", "add", ".")
    _git(repo / "sub", *commit, "-m", "v2")

    return repo


def test_a_modified_submodule_is_not_a_missing_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _modified_submodule_repo(tmp_path, monkeypatch)

    assert GitFilesystemRegistry(repo, repo).get_baseline("sub") is None


def test_session_backed_reader_reports_unavailable_submodule_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Session-backed readers go through the sandbox helper, which runs only these three commands.
    repo = _modified_submodule_repo(tmp_path, monkeypatch)

    def helper(argv: list[str], cwd: Path, timeout: float) -> subprocess.CompletedProcess[bytes]:
        assert argv[0] in {"status", "diff", "show"}, argv
        return subprocess.run(
            ["git", *argv],
            cwd=cwd,
            capture_output=True,
            timeout=timeout,
            env={**os.environ, "LC_ALL": "C"},
        )

    registry = GitFilesystemRegistry(repo, repo, run_git=helper)

    with pytest.raises(GitStatusUnavailable, match="could not read the HEAD baseline"):
        registry.get_baseline("sub")


@pytest.mark.parametrize("edit", ["tracked", "untracked", "staged"])
def test_a_submodule_with_only_uncommitted_edits_is_not_a_missing_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: str
) -> None:
    # The submodule stays at HEAD's commit; only its working tree or index differs.
    repo = _submodule_repo(tmp_path, monkeypatch)
    if edit == "tracked":
        (repo / "sub" / "lib.txt").write_text("edited\n")
    elif edit == "untracked":
        (repo / "sub" / "new.txt").write_text("new\n")
    else:
        (repo / "sub" / "lib.txt").write_text("staged\n")
        _git(repo / "sub", "add", "lib.txt")

    assert GitFilesystemRegistry(repo, repo).get_baseline("sub") is None


def _proxy_git(argv: list[str], cwd: Path, timeout: float) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *argv],
        cwd=cwd,
        capture_output=True,
        timeout=timeout,
        env={**os.environ, "LC_ALL": "C", "GIT_NO_LAZY_FETCH": "1"},
    )


def test_a_deleted_submodule_is_not_a_missing_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # HEAD still records the gitlink (160000) while the index has none (000000).
    repo = _modified_submodule_repo(tmp_path, monkeypatch)
    _git(repo, "rm", "-q", "-f", "sub")

    assert GitFilesystemRegistry(repo, repo).get_baseline("sub") is None


def test_a_moved_submodule_in_a_blobless_clone_is_told_apart_from_a_missing_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # In a blobless superproject both a gitlink and a missing blob fail `show` with "bad object";
    # only the gitlink is no baseline.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("OMNIGENT_GIT_READS_ALLOW_FETCH", raising=False)
    commit = ("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q")
    server = tmp_path / "server"
    server.mkdir()
    _git(server, "init", "-q")
    _git(server, "config", "uploadpack.allowFilter", "true")
    (server / "a.txt").write_text("v1\n")
    _git(server, "add", ".")
    gitlink = "1" * 40
    _git(server, "update-index", "--add", "--cacheinfo", f"160000,{gitlink},sub")
    _git(server, *commit, "-m", "init")
    repo = tmp_path / "workspace"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--no-local",
        "--filter=blob:none",
        "--no-checkout",
        f"file://{server}",
        str(repo),
    )
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
    subprocess.run(
        ["git", "-C", str(repo), "read-tree", "HEAD"], check=True, capture_output=True, env=env
    )
    # Move the submodule: with --no-renames, status lists sub as deleted and sub2 as added.
    subprocess.run(
        ["git", "-C", str(repo), "rm", "-q", "--cached", "sub"],
        check=True,
        capture_output=True,
        env=env,
    )
    subprocess.run(
        ["git", "-C", str(repo), "update-index", "--add", "--cacheinfo", f"160000,{gitlink},sub2"],
        check=True,
        capture_output=True,
        env=env,
    )
    (repo / "a.txt").write_text("changed\n")
    registry = GitFilesystemRegistry(repo, repo)

    assert registry.get_baseline("sub") is None
    with pytest.raises(GitStatusUnavailable, match="not available locally"):
        registry.get_baseline("a.txt")


def test_a_gitlink_check_that_times_out_keeps_the_missing_baseline_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unknown is not "a submodule": the read still fails closed.
    repo = _modified_submodule_repo(tmp_path, monkeypatch)

    def helper(argv: list[str], cwd: Path, timeout: float) -> subprocess.CompletedProcess[bytes]:
        if argv[0] == "status":
            raise subprocess.TimeoutExpired(["git", *argv], timeout)
        return _proxy_git(argv, cwd, timeout)

    with pytest.raises(GitStatusUnavailable, match="not available locally"):
        GitFilesystemRegistry(repo, repo, run_git=helper).get_baseline("sub")


def test_a_gitlink_beneath_the_path_is_not_a_gitlink_at_the_path(tmp_path: Path) -> None:
    # A literal pathspec for a directory also lists the gitlinks beneath it.
    record = b"1 A. N... 000000 160000 160000 " + b"0" * 40 + b" " + b"1" * 40 + b" dir/sub2\0"

    def helper(argv: list[str], cwd: Path, timeout: float) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(["git", *argv], 0, stdout=record, stderr=b"")

    registry = GitFilesystemRegistry(tmp_path, tmp_path, run_git=helper)

    assert registry._is_head_gitlink("dir") is False
    assert registry._is_head_gitlink("dir/sub2") is False  # added: HEAD mode is 000000


_GIT_ERROR_LINES = ("sample-line-one", "sample-line-two")


@pytest.fixture
def git_failure_workspace(tmp_path: Path) -> Path:
    """A repository with invalid object metadata."""
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    secret = tmp_path / "outside" / "secret.txt"
    secret.parent.mkdir()
    secret.write_text("\n".join(_GIT_ERROR_LINES) + "\n")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    (workspace / ".git" / "objects" / "info" / "alternates").symlink_to(secret)
    branch = subprocess.run(
        ["git", "symbolic-ref", "--short", "HEAD"],
        cwd=workspace,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (workspace / ".git" / "refs" / "heads" / branch).write_text("01" * 20 + "\n")
    (workspace / "changed.txt").write_text("x\n")
    return workspace


def _assert_no_git_error_lines(reason: str) -> None:
    for line in _GIT_ERROR_LINES:
        assert line not in reason, reason


def test_list_changed_files_reason_has_no_git_output(git_failure_workspace: Path) -> None:
    registry = GitFilesystemRegistry(git_failure_workspace, git_failure_workspace)
    with pytest.raises(GitStatusUnavailable) as raised:
        registry.list_changed_files("conversation", limit=10)
    _assert_no_git_error_lines(raised.value.reason)
    _assert_no_git_error_lines(str(raised.value))
    assert raised.value.reason.startswith("git status exited ")


def test_get_changed_file_reason_has_no_git_output(git_failure_workspace: Path) -> None:
    registry = GitFilesystemRegistry(git_failure_workspace, git_failure_workspace)
    with pytest.raises(GitStatusUnavailable) as raised:
        registry.get_changed_file("session", "changed.txt")
    _assert_no_git_error_lines(raised.value.reason)
    assert raised.value.reason.startswith("git status exited ")


def test_a_failed_registry_status_gets_the_same_fixed_reason(tmp_path: Path) -> None:
    from omnigent.host.workspace_git.runner import GitProblem as filesystem_registry_git_problem

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    (workspace / ".git" / "index").write_bytes(b"DIRC")
    registry = GitFilesystemRegistry(workspace, workspace)
    with pytest.raises(GitStatusUnavailable) as raised:
        registry.list_changed_files("conversation", limit=10)
    assert raised.value.reason.startswith("git status exited ")
    assert raised.value.reason.endswith(filesystem_registry_git_problem.INDEX_CORRUPT.value)


def test_git_change_reads_disable_repository_fsmonitor(tmp_path: Path) -> None:
    env = _git_env()
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, env=env)
    (tmp_path / "tracked.txt").write_text("original\n")
    subprocess.run(["git", "add", "tracked.txt"], cwd=tmp_path, check=True, env=env)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp_path, check=True, env=env)
    (tmp_path / "tracked.txt").write_text("modified\n")
    marker = tmp_path / "monitor-ran"
    hook = tmp_path / "monitor.sh"
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    hook.chmod(0o755)
    subprocess.run(
        ["git", "config", "core.fsmonitor", str(hook)], cwd=tmp_path, check=True, env=env
    )

    registry = GitFilesystemRegistry(tmp_path, tmp_path)
    assert registry.get_changed_file("conversation", "tracked.txt") is not None
    assert registry.list_changed_files("conversation", limit=10)
    assert registry.get_baseline("tracked.txt") == "original\n"
    assert not marker.exists()


def test_registry_verbose_git_errors_are_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run_git(args: list[str], cwd: Path, timeout: float) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(args, 128, stdout=b"", stderr=b"fatal: sample detail\n")

    registry = GitFilesystemRegistry(tmp_path, tmp_path, run_git=run_git)
    monkeypatch.delenv("OMNIGENT_GIT_READS_VERBOSE_ERRORS", raising=False)
    with pytest.raises(GitStatusUnavailable, match=r"^git status exited 128$"):
        registry.get_changed_file("conversation", "tracked.txt")
    monkeypatch.setenv("OMNIGENT_GIT_READS_VERBOSE_ERRORS", "1")
    with pytest.raises(
        GitStatusUnavailable, match=r"^git status exited 128: fatal: sample detail$"
    ):
        registry.get_changed_file("conversation", "tracked.txt")
