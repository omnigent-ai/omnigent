"""Per-conversation filesystem-change registry.

Two concrete implementations are provided:

- :class:`GitFilesystemRegistry` — used when the workspace lives inside a git
  repository.  Baseline content is read via ``git show HEAD:<path>``.  Changed
  files are reported via ``git status --porcelain``, which reflects all
  working-tree changes (from any process, not just agent tool calls).  Results
  are not scoped to a session.

- :class:`AgentEditFilesystemRegistry` — used for workspaces that are **not**
  inside a git repository.  Changed files are tracked only when the agent calls
  :meth:`record_change` through a file-write or file-edit tool call.  No
  filesystem-watcher thread is started.  Events are not persisted and are lost
  on server restart.

Use :func:`create_filesystem_registry` to obtain the correct implementation
for a given workspace path.

Both classes share the :class:`FilesystemRegistry` abstract base class, which
defines the full public interface.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import fnmatch
import logging
import os
import stat
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Collection, Iterator
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no flock.
    fcntl = None  # type: ignore[assignment]

_logger = logging.getLogger(__name__)

# Wall-clock cap for git subprocesses backing the changed-files view. Large
# repos (many untracked files, slow disk) can make `git status` slow, so this
# is generous by default and overridable via OMNIGENT_GIT_STATUS_TIMEOUT_SECONDS
# for repos that need more (or less) headroom. It still bounds a genuinely hung
# git so the panel surfaces a failure rather than blocking forever.
_DEFAULT_GIT_TIMEOUT_SECONDS = 30.0
# New directories expanded by name in one ``git status``; beyond this, one walk.
_MAXIMUM_EXPANDED_DIRECTORIES = 1000
# Their pathspecs' total length, well under Windows' 32,767-character command line.
_MAXIMUM_EXPANDED_PATHSPEC_CHARACTERS = 16 * 1024

GitCommandRunner = Callable[[list[str], Path, float], subprocess.CompletedProcess[bytes]]


# GIT_* variables that would redirect repository discovery or inject config
# into a git subprocess. Dropped from anchored invocations so an inherited
# environment cannot point them at another repository.
_GIT_DISCOVERY_ENV = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_CONFIG_PARAMETERS",
    }
)


# Global options that keep read-only status/diff from refreshing and writing
# the index. ``--no-optional-locks`` alone does not stop ``git diff`` doing so.
_LOCK_FREE_GIT_READ_OPTIONS = (
    "--no-optional-locks",
    "-c",
    "diff.autoRefreshIndex=false",
    "-c",
    "core.fsmonitor=false",
)


def _anchored_git_env() -> dict[str, str]:
    """Return this process's environment minus repository-redirecting ``GIT_*``.

    :returns: A copy of ``os.environ`` without :data:`_GIT_DISCOVERY_ENV`
        and without ``GIT_CONFIG_COUNT`` / ``GIT_CONFIG_KEY_n`` /
        ``GIT_CONFIG_VALUE_n``.
    """
    return {
        k: v
        for k, v in os.environ.items()
        if k not in _GIT_DISCOVERY_ENV and not k.startswith("GIT_CONFIG_")
    }


# Disable fetches for background reads, including on Git versions that ignore
# GIT_NO_LAZY_FETCH.
_NO_FETCH_GIT_ENV = {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}

# Operators can set this to "1" to let these reads fetch again (e.g. diffs in a blobless clone).
_ALLOW_FETCH_ENV_VAR = "OMNIGENT_GIT_READS_ALLOW_FETCH"


# Git's messages (under LC_ALL=C) for a read that needs an object a partial clone doesn't hold
# locally, which these reads may not fetch.
_MISSING_OBJECT_MARKERS = (
    b"lazy fetching disabled",
    b"from promisor remote",
    b"fatal: bad object ",
)


def _is_missing_object_error(stderr: bytes) -> bool:
    """Return whether a failed git read's *stderr* says a needed object isn't available locally."""
    return any(marker in stderr for marker in _MISSING_OBJECT_MARKERS)


def _no_fetch_git_env() -> dict[str, str]:
    """Return the variables that stop a background git read from fetching.

    The operator setting is read on each call.

    :returns: :data:`_NO_FETCH_GIT_ENV`, or ``{}`` when the operator allowed fetches.
    """
    if os.environ.get(_ALLOW_FETCH_ENV_VAR) == "1":
        return {}
    return dict(_NO_FETCH_GIT_ENV)


def _git_timeout_seconds() -> float:
    """Return the git-subprocess timeout, honoring the env override.

    Reads ``OMNIGENT_GIT_STATUS_TIMEOUT_SECONDS`` on each call so operators can
    tune it without a restart. Falls back to the default on unset/invalid/
    non-positive values.
    """
    raw = os.environ.get("OMNIGENT_GIT_STATUS_TIMEOUT_SECONDS")
    if raw is not None:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        if value > 0:
            return value
    return _DEFAULT_GIT_TIMEOUT_SECONDS


def _verbose_status_reason(returncode: int, stderr: str) -> str:
    """Return a status failure reason; the caller logs Git's stderr."""
    from omnigent.host.workspace_git.runner import (
        GitOutput,
        GitProblem,
        _with_verbose_stderr,
        describe_failure,
    )

    problem = describe_failure(
        GitOutput(stdout=b"", returncode=returncode, stderr=stderr), "status"
    ).problem
    reason = f"git status exited {returncode}"
    if problem is not GitProblem.FAILED:
        reason = f"{reason}: {problem.value}"
    return _with_verbose_stderr(reason, stderr)


# Git roots whose ``core.untrackedCache`` we've already enabled this process, so
# the one-shot config write doesn't repeat.  The host fallback path builds a
# fresh registry per fs request (unlike the runner, which caches per session),
# so without this guard every request would re-spawn the ``git config``.
# custom-lint: disable-next=workspace-scoped-cache -- keyed by git-root filesystem path
_untracked_cache_enabled: set[str] = set()
_untracked_cache_lock = threading.Lock()


class GitStatusUnavailable(RuntimeError):
    """A ``git`` invocation backing the changed-files view could not complete.

    Raised on timeout, non-zero exit, or spawn error.  This deliberately
    distinguishes "could not read the working-tree state" from "there are no
    changes": the former must surface as an error so the UI shows a failure
    state, instead of being swallowed to an empty list that looks identical to
    a clean tree.  When raised, the failure is also logged at WARNING with the
    git argv, the directory it ran in, the exit code, stderr, and the
    wall-clock duration so the next occurrence diagnoses itself.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _GitStatusFailed(GitStatusUnavailable):
    """``git status`` ran and exited non-zero, as opposed to timing out or not starting."""


# Filename patterns for ephemeral process artifacts that should never appear in
# the Files panel regardless of .gitignore rules.  These are write-temp files
# produced by editors, package managers, and system tools (not real source
# changes).  Matched against the *filename only* (last path component), not the
# full path.
_EPHEMERAL_PATTERNS: tuple[str, ...] = (
    "*.tmp",  # generic temp files (e.g. pyproject.toml.tmp.12345)
    "*.tmp.*",  # write-then-rename variants with extra suffix
    "*~",  # editor backup files (vim, nano, gedit …)
    "*.swp",  # vim swap files
    "*.swo",  # vim secondary swap files
    "#*#",  # Emacs auto-save files
)

# Directory names to prune when walking the working tree for git-status
# results.  These are build/cache/VCS directories whose contents change
# frequently but are never relevant to the Files panel.
_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".eggs",
        # Runner-internal directory for terminal session output files.
        # These are never agent-edited source files and must not appear
        # in the Files panel.
        "terminals",
    }
)

# Caps on reading untracked files to count their lines, per changes listing.
# Each read reserves the listed size plus one byte, which detects a grown file.
_UNTRACKED_LINES_MAX_FILES = 1_000
_UNTRACKED_LINES_MAX_FILE_BYTES = 1024 * 1024
_UNTRACKED_LINES_MAX_TOTAL_BYTES = 8 * 1024 * 1024
# Git's content heuristic for binary files: a NUL within the first 8000 bytes.
_BINARY_SNIFF_BYTES = 8000

# Cursor plumbing Omnigent writes into ``<workspace>/.cursor`` at session launch
# (cursor-agent reads project config only there). Session infrastructure, not
# user edits; only these exact paths are hidden, other ``.cursor`` content shows.
_CURSOR_PLUMBING_PATHS: frozenset[str] = frozenset(
    {
        ".cursor/hooks.json",
        ".cursor/mcp.json",
        ".cursor/omnigent-hook.sh",
    }
)


def _count_untracked_lines(root: Path, records: list[dict[str, Any]], untracked: set[str]) -> None:
    """Set ``untracked_lines`` on each untracked record, newest first.

    Counts newline-terminated lines (plus an unterminated last line) in files
    that pass Git's NUL-byte content check; ``.gitattributes`` overrides are
    not applied. Binary, oversized, grown, unsafe, unreadable and over-budget
    files get ``None``; one budget bounds the reads of a whole listing. Tracked
    records are left alone, so ``lines_added`` keeps meaning "tracked lines".

    :param root: Directory the record paths are relative to.
    :param records: Records to annotate in place, newest first.
    :param untracked: Record paths ``git status`` reported as ``??``.
    """
    from omnigent.runner.environment_filesystem import read_regular_file_beneath

    budget = _UNTRACKED_LINES_MAX_TOTAL_BYTES
    files_left = _UNTRACKED_LINES_MAX_FILES
    for record in records:
        if record["path"] not in untracked:
            continue
        size = record["bytes"]
        data = None
        if (
            files_left > 0
            and size is not None
            and size <= _UNTRACKED_LINES_MAX_FILE_BYTES
            and size < budget
        ):
            # Spend the allowance before reading, so a read that fails midway still counts.
            files_left -= 1
            budget -= size + 1
            data = read_regular_file_beneath(root, record["path"], size)
        if data is None or len(data) > size or b"\0" in data[:_BINARY_SNIFF_BYTES]:
            record["untracked_lines"] = None
        else:
            trailing = 1 if data and not data.endswith(b"\n") else 0
            record["untracked_lines"] = data.count(b"\n") + trailing


def _is_ephemeral(path: str) -> bool:
    """Return ``True`` if the filename matches a known ephemeral artifact pattern.

    Checked against the *filename only* (last path component) so that a temp
    file nested in any subdirectory is still caught.

    :param path: Normalized path (relative or absolute).
    :returns: ``True`` when the filename matches :data:`_EPHEMERAL_PATTERNS`.
    """
    filename = Path(path).name
    return any(fnmatch.fnmatch(filename, pat) for pat in _EPHEMERAL_PATTERNS)


def _is_harness_plumbing(path: str) -> bool:
    """Return ``True`` when *path* is Omnigent-written harness plumbing.

    :param path: Workspace-relative path, e.g. ``".cursor/mcp.json"``.
    :returns: ``True`` when the path is in :data:`_CURSOR_PLUMBING_PATHS`.
    """
    return Path(path).as_posix() in _CURSOR_PLUMBING_PATHS


def _net_operation(first: str, last: str) -> str | None:
    """Compute the net filesystem operation from the first and last events seen.

    Uses a two-point state machine rather than a static priority map so that
    sequences like ``deleted → created`` (file replaced within a session) are
    handled correctly.

    Representative sequences:

    ============  ===========  ============  ======================================
    first         last         result        reason
    ============  ===========  ============  ======================================
    ``created``   ``modified`` ``created``   new file, still present
    ``created``   ``deleted``  ``None``      new this session, then removed → hide
    ``modified``  ``deleted``  ``deleted``   pre-existing, now gone
    ``modified``  ``created``  ``modified``  deleted then recreated
    ``deleted``   ``created``  ``modified``  pre-existing file replaced
    ``deleted``   ``modified`` ``modified``  pre-existing file replaced
    ============  ===========  ============  ======================================

    :param first: The operation from the earliest event for a path this session.
    :param last: The operation from the most recent event for the same path.
    :returns: One of ``"created"``, ``"modified"``, ``"deleted"``, or ``None``
        when the file should be hidden entirely (created and deleted this session).
    """
    if first == "created" and last == "deleted":
        return None
    if last == "deleted":
        return "deleted"
    if first == "created":
        return "created"
    return "modified"


# ── Helpers ───────────────────────────────────────────────────────────────────


def _find_git_root(path: Path) -> Path | None:
    """Walk up the directory tree to find the nearest valid git repository.

    Handles both normal clones (``.git/`` directory) and git worktrees
    (``.git`` file, a gitlink pointing at the real git dir). Directories
    named ``.git`` that are not repositories (a stray leftover holding
    unrelated files) are skipped, mirroring git's own discovery; a broken
    gitlink file stops the search, as it does for git.

    :param path: Starting directory (will be resolved to an absolute path).
    :returns: The directory that contains a valid ``.git``, or ``None`` if
        *path* is not inside a git repository.
    """
    current = path.resolve()
    while True:
        git_entry = current / ".git"
        if git_entry.is_dir():
            if _is_git_repo(current):
                return current
        elif git_entry.is_file():
            # A broken gitlink is fatal to git, not skipped — stop here.
            return current if _is_git_repo(current) else None
        parent = current.parent
        if parent == current:
            return None
        current = parent


# A ``.git`` link or ``commondir`` file is one short line; a larger one isn't either.
_GIT_MARKER_MAX_BYTES = 4096


def _read_git_marker(path: Path) -> str | None:
    """Read a ``.git`` link or ``commondir`` file, or ``None`` when it can't be one.

    Only a regular file of at most :data:`_GIT_MARKER_MAX_BYTES` is read, and it is opened
    without blocking, so a FIFO, a device or an oversized file in a workspace can't stall
    or exhaust the reader.

    :param path: The marker file, e.g. ``repo/.git``.
    :returns: Its text, stripped; ``None`` when it is missing, not a small regular file,
        can't be decoded as a filesystem path, is empty or holds a NUL.
    """
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _GIT_MARKER_MAX_BYTES:
            return None
        data = os.read(fd, _GIT_MARKER_MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(data) > _GIT_MARKER_MAX_BYTES:
        return None
    try:
        # Decoded as the filesystem encodes names, so a link to a non-UTF-8 path still resolves.
        text = os.fsdecode(data).strip()
    except UnicodeDecodeError:
        return None
    # Neither names a path git can use, and a NUL makes path resolution raise.
    return text if text and "\x00" not in text else None


def _git_common_dir(git_root: Path) -> Path:
    """Return the Git directory shared by a repository and its worktrees."""
    git_entry = git_root / ".git"
    if git_entry.is_dir():
        git_dir = git_entry.resolve()
    else:
        marker = _read_git_marker(git_entry)
        if marker is None or not marker.startswith("gitdir:"):
            return git_entry
        git_dir = Path(marker.removeprefix("gitdir:").strip())
        if not git_dir.is_absolute():
            git_dir = git_root / git_dir
        git_dir = git_dir.resolve()
    # Either form of git directory may name the store it shares in ``commondir``.
    common_marker = _read_git_marker(git_dir / "commondir")
    if common_marker is None:
        return git_dir
    common_dir = Path(common_marker)
    if not common_dir.is_absolute():
        common_dir = git_dir / common_dir
    return common_dir.resolve()


def _resolve_gitfile(git_entry: Path) -> Path | None:
    """Resolve a ``.git`` gitlink file to the git directory it points at.

    :returns: The resolved git directory, or ``None`` when the file is not
        a readable ``gitdir:`` link or its target is not a directory.
    """
    marker = _read_git_marker(git_entry)
    if marker is None or not marker.startswith("gitdir:"):
        return None
    git_dir = Path(marker.removeprefix("gitdir:").strip())
    if not git_dir.is_absolute():
        git_dir = git_entry.parent / git_dir
    git_dir = git_dir.resolve()
    return git_dir if git_dir.is_dir() else None


def detect_git_root(path: Path) -> Path | None:
    """Return the root of the repository containing *path*, if any.

    Callers that cache a registry compare this against the registry's
    ``git_root`` to notice a repository created or removed since.

    :param path: Directory to start discovery from.
    :returns: The repository root, or ``None`` when there is none or its
        metadata cannot be read.
    """
    try:
        return _find_git_root(path)
    except (OSError, ValueError, RuntimeError):
        # ValueError: a NUL in a path; RuntimeError: a symlink loop, on Python before 3.13.
        return None


def _is_git_repo(git_root: Path) -> bool:
    """Return True when *git_root*'s ``.git`` entry forms a working repository.

    A directory named ``.git`` alone is not proof of a repository — it may
    be a stray leftover holding unrelated files — so require what git's own
    discovery checks: a HEAD plus object and ref stores. Linked worktrees
    keep objects and refs in the common dir, so those are looked up there.

    :param git_root: Directory containing the ``.git`` entry to validate.
    """
    git_entry = git_root / ".git"
    if git_entry.is_dir():
        git_dir = git_entry
    elif git_entry.is_file():
        resolved = _resolve_gitfile(git_entry)
        if resolved is None:
            return False
        git_dir = resolved
    else:
        return False
    if not (git_dir / "HEAD").exists():
        return False
    # Git reads a present ``commondir`` first, so one this can't read makes no repository.
    commondir = git_dir / "commondir"
    if os.path.lexists(commondir) and _read_git_marker(commondir) is None:
        return False
    common_dir = _git_common_dir(git_root)
    return (common_dir / "objects").is_dir() and (common_dir / "refs").is_dir()


def _is_readable_git_repo(git_root: Path) -> bool:
    """Return whether git can read *git_root* as a repository, without raising.

    A stray ``.git`` folder, an orphaned or unreadable worktree link, or a
    directory this user may not enter is an ordinary folder here, as it is to git.

    :param git_root: Directory whose ``.git`` entry to validate.
    """
    try:
        return _is_git_repo(git_root)
    except (OSError, ValueError, RuntimeError):
        # ValueError: an undecodable link or a NUL in its path; RuntimeError: a
        # symlink loop while resolving it, on Python before 3.13.
        return False


@contextlib.contextmanager
def _untracked_cache_repo_lock(git_root: Path) -> Iterator[None]:
    """Serialize the optional untracked-cache setup across runner processes."""
    if fcntl is None:
        yield
        return
    fd: int | None = None
    lock_path = _git_common_dir(git_root) / "omnigent-untracked-cache.lock"
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        _logger.debug("could not lock untracked-cache setup for %s", git_root, exc_info=True)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
            fd = None
    try:
        yield
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


def _normalize_path(path: str, cwd: Path) -> str | None:
    """Return *path* as a workspace-relative string, or ``None`` if it escapes the workspace.

    Resolves both absolute and relative paths against *cwd* (using
    ``Path.resolve(strict=False)`` to handle ``..`` components and symlinks
    without requiring the file to exist).  Paths that resolve outside *cwd*
    are rejected to prevent misleading entries in the Files panel.

    :param path: File path, either absolute or relative to the workspace root.
    :param cwd: Workspace root.  Must already be a fully resolved path (as
        returned by :meth:`pathlib.Path.resolve`).
    :returns: Path relative to the workspace root as a plain string, or
        ``None`` when the path escapes the workspace root.
    """
    p = Path(path)
    resolved = p.resolve(strict=False) if p.is_absolute() else (cwd / p).resolve(strict=False)
    try:
        return str(resolved.relative_to(cwd))
    except ValueError:
        return None


def _unquote_git_path(path: str) -> str:
    """Unescape a git C-quoted path (surrounding double-quotes already stripped).

    Git wraps paths in double-quotes and applies C-style escaping when they
    contain non-printable characters or non-ASCII bytes.  Non-ASCII characters
    appear as UTF-8 octal sequences (e.g. ``é`` → ``\\303\\251``).

    :param path: Raw content between the outer ``"..."`` git-quotes.
    :returns: The decoded path string.
    """
    buf: list[int] = []
    i = 0
    _SIMPLE: dict[str, int] = {
        "\\": ord("\\"),
        '"': ord('"'),
        "n": 0x0A,
        "t": 0x09,
        "r": 0x0D,
        "a": 0x07,
        "b": 0x08,
        "f": 0x0C,
        "v": 0x0B,
    }
    while i < len(path):
        ch = path[i]
        if ch != "\\" or i + 1 >= len(path):
            buf.extend(ch.encode("utf-8"))
            i += 1
            continue
        esc = path[i + 1]
        if esc in _SIMPLE:
            buf.append(_SIMPLE[esc])
            i += 2
        elif (
            esc in "01234567"
            and i + 3 < len(path)
            and path[i + 2] in "01234567"
            and path[i + 3] in "01234567"
        ):
            # Three-digit octal sequence → one raw byte (UTF-8 encoded non-ASCII).
            buf.append(int(path[i + 1 : i + 4], 8))
            i += 4
        else:
            buf.extend(ch.encode("utf-8"))
            i += 1
    return bytes(buf).decode("utf-8", errors="replace")


def _strip_git_quotes(path_part: str) -> str:
    """Strip outer git-quotes and unescape C-escape sequences if present.

    :param path_part: Raw path field from a porcelain line.
    :returns: Unquoted, unescaped path string.
    """
    if path_part.startswith('"') and path_part.endswith('"'):
        return _unquote_git_path(path_part[1:-1])
    return path_part


def _split_rename(path_part: str) -> tuple[str, str] | None:
    """Split a porcelain ``old -> new`` field into both unquoted paths.

    git quotes any path holding `` -> ``, so the separator only sits outside a
    quoted source, e.g. ``"a -> b" -> node_modules/x``.

    :param path_part: The path field of an ``R`` or ``C`` line.
    :returns: ``(source, destination)``, or ``None`` when there is no separator.
    """
    if path_part.startswith('"'):
        index = 1
        while index < len(path_part) and path_part[index] != '"':
            index += 2 if path_part[index] == "\\" else 1
        source, rest = path_part[: index + 1], path_part[index + 1 :]
        if not rest.startswith(" -> "):
            return None
        return _strip_git_quotes(source), _strip_git_quotes(rest[4:])
    if " -> " not in path_part:
        return None
    source, destination = path_part.split(" -> ", 1)
    return _strip_git_quotes(source), _strip_git_quotes(destination)


def _parse_git_porcelain_line(line: str) -> tuple[str, str] | None:
    """Parse one line of ``git status --porcelain`` output.

    Returns ``(git_relative_path, operation)`` where *operation* is one of
    ``"created"``, ``"modified"``, or ``"deleted"``, or ``None`` when the
    line is too short or otherwise malformed.

    Status mapping:

    - ``??`` (untracked), ``A`` (staged new file) and `` A`` (``git add -N``,
      no HEAD version) → ``"created"``
    - ``D`` in either column → ``"deleted"``
    - Everything else (``M``, ``R``, ``C``, ``U``, …) → ``"modified"``

    Renames appear as ``R  old -> new``; only the destination path is
    returned.  Git-quoted paths (wrapping double-quotes for names with
    spaces or special characters, including non-ASCII octal sequences) are
    fully unquoted and unescaped via :func:`_unquote_git_path`.

    :param line: A single line from ``git status --porcelain`` output.
    :returns: ``(path, operation)`` tuple or ``None``.
    """
    if len(line) < 4:
        return None
    xy = line[:2]
    path_part = line[3:]

    # Renames/copies: take only the destination path.  Gate on status code so
    # filenames containing literal " -> " are handled correctly.
    renamed = _split_rename(path_part) if xy[0] in ("R", "C") else None
    path_part = renamed[1] if renamed is not None else _strip_git_quotes(path_part)

    x, y = xy[0], xy[1]
    if xy in ("??", " A") or x == "A":
        operation = "created"
    elif x == "D" or y == "D":
        operation = "deleted"
    else:
        operation = "modified"

    return path_part, operation


# ── Data model ────────────────────────────────────────────────────────────────


@dataclasses.dataclass
class _FileEvent:
    """A single filesystem event recorded by the agent via a tool call.

    :param path: Normalized file path (relative to cwd when possible).
    :param operation: One of ``"created"``, ``"modified"``, or ``"deleted"``.
    :param timestamp: Unix timestamp (float) when the event was recorded.
    :param bytes: File size in bytes at event time, or ``None`` if stat failed
        or the file was deleted.
    :param modified_at: File modification time as Unix timestamp (int),
        or ``None`` if stat failed or the file was deleted.
    """

    path: str
    operation: str  # "created" | "modified" | "deleted"
    timestamp: float
    bytes: int | None
    modified_at: int | None


# ── Abstract base ─────────────────────────────────────────────────────────────


class FilesystemRegistry(ABC):
    """Abstract base for per-conversation file-change registries.

    Concrete implementations:

    - :class:`GitFilesystemRegistry` — git-backed baseline; reports all working-tree
      changes via ``git status``, regardless of which process wrote them.
    - :class:`AgentEditFilesystemRegistry` — snapshot-backed baseline; tracks only
      files the agent explicitly writes or edits via tool calls; for non-git workspaces.

    Use :func:`create_filesystem_registry` to obtain the correct implementation.
    """

    def __init__(self, watch_path: Path) -> None:
        """Initialize the registry rooted at *watch_path*.

        :param watch_path: The workspace directory to use as root.
        """
        self._cwd = watch_path.resolve()

    # ── Concrete: workspace root ───────────────────────────────────

    @property
    def cwd(self) -> Path:
        """The workspace root directory being watched."""
        return self._cwd

    @property
    def git_root(self) -> Path | None:
        """Root of the repository this registry reads, or ``None`` without one."""
        return None

    # ── Concrete: record_change (no-op default) ────────────────────

    def record_change(
        self,
        path: str,
        operation: str,
        session_id: str,
    ) -> None:
        """Record a file change made by the agent via a tool call.

        Called by PUT/PATCH file handlers after a successful write or edit.
        The default implementation is a no-op; subclasses override to persist
        the event.

        :param path: Path relative to the workspace root,
            e.g. ``"src/foo.py"``.
        :param operation: One of ``"created"``, ``"modified"``, or
            ``"deleted"``.
        :param session_id: The session that made the change,
            e.g. ``"conv_abc123"``.
        """
        return

    def revert_generation(self, path: str, *, session_id: str) -> int | None:
        """Return *path*'s change count for a revert check, or ``None`` without one.

        ``None`` means a change that restores *session_id*'s original would
        still leave *path* in Changes, so callers need not read its text.

        :param path: Path relative to the workspace root, e.g. ``"src/foo.py"``.
        :param session_id: The session making the change, e.g. ``"conv_abc123"``.
        """
        return None

    async def record_tracked_change(
        self,
        path: str,
        operation: str,
        session_id: str,
        read_text: Callable[[], Awaitable[str | None]],
    ) -> None:
        """Record a tracked write, then drop *path* if it restored the session's original.

        :param path: Path relative to the workspace root, e.g. ``"src/foo.py"``.
        :param operation: One of ``"created"``, ``"modified"``, or ``"deleted"``.
        :param session_id: The session that made the change, e.g. ``"conv_abc123"``.
        :param read_text: Returns the file's complete text through the
            environment that made the change, or ``None``. Called only when
            :meth:`revert_generation` allows a revert check.
        """
        self.record_change(path, operation, session_id)
        generation = (
            None if operation == "deleted" else self.revert_generation(path, session_id=session_id)
        )
        if generation is not None:
            self._drop_if_reverted(path, session_id, await read_text(), generation)

    def _drop_if_reverted(
        self, path: str, session_id: str, current_text: str | None, generation: int
    ) -> None:
        """Drop *session_id*'s events for *path* when *current_text* is its original.

        :param current_text: The file's complete text, read after the change was recorded.
        :param generation: What :meth:`revert_generation` returned before the
            read. A change of *path* recorded since then makes *current_text* stale.
        """
        return

    def forget_original(self, path: str, *, session_id: str) -> None:
        """Make *session_id*'s original for *path* unknown, so no write drops *path*.

        :param path: Path relative to the workspace root, e.g. ``"src/foo.py"``.
        :param session_id: The session whose original is dropped, e.g. ``"conv_abc123"``.
        """
        return

    # ── Concrete: snapshot (no-op default) ────────────────────────

    def needs_snapshot(self, path: str) -> bool:
        """Whether an observed edit still needs an original outside Git."""
        return False

    def seed_snapshot(
        self, path: str, content: str | None, *, session_id: str | None = None
    ) -> None:
        """Seed a pre-write snapshot for *path*.

        Part of the base interface so callers can call it unconditionally on any
        registry.  No-op by default (e.g. :class:`GitFilesystemRegistry` uses
        ``git show HEAD`` instead of in-memory snapshots).
        :class:`AgentEditFilesystemRegistry` overrides this to store the content
        in memory for use by the diff endpoint.

        :param path: Path relative to the workspace root.
        :param content: File content before the write/edit, or ``None`` when
            the writer could not read its complete text.
        :param session_id: Optional session scope for the snapshot.
        """
        return

    def unregister_conversation(self, conversation_id: str) -> None:
        """Drop per-session state when a session is deleted.

        Called on session teardown so implementations can evict in-memory
        events and snapshots.  No-op by default (e.g.
        :class:`GitFilesystemRegistry` holds no per-session state).

        :param conversation_id: The conversation to remove,
            e.g. ``"conv_abc123"``.
        """
        return

    def start(self) -> None:
        """Start any background observers.  Idempotent."""
        return

    def stop(self) -> None:
        """Stop any background observers.  Idempotent."""
        return

    # ── Concrete: index-backed enumeration (no-op default) ─────────

    def list_tracked_files(self, subdir: str = "") -> list[str] | None:
        """Return every path the workspace's index knows about under *subdir*.

        ``None`` means there is no index to consult, so callers must walk the
        filesystem instead. Only :class:`GitFilesystemRegistry` has one.

        :param subdir: Directory relative to the workspace root, e.g.
            ``"src/app"``; ``""`` for the whole workspace.
        :returns: Paths relative to *subdir*, or ``None``.
        """
        return None

    def last_changed_files(self) -> list[str] | None:
        """Return the on-disk paths the latest :meth:`list_changed_files` found.

        Every created or modified path git reported, regardless of the
        ``limit`` applied to the page that call returned. ``None`` until that
        method has run in this process. Lets search reuse an answer the
        Changed tab already paid for.
        """
        return None

    # ── Abstract: must be implemented by subclasses ───────────────

    @abstractmethod
    def list_changed_files(self, conversation_id: str, *, limit: int) -> list[dict[str, Any]]:
        """Return changed files visible to *conversation_id*, newest first.

        :param conversation_id: The session to query, e.g. ``"conv_abc123"``.
        :param limit: Maximum number of records to return.
        :returns: List of file-record dicts with ``path``, ``status``,
            ``bytes``, and ``modified_at`` fields, newest first.
        """

    @abstractmethod
    def get_changed_file(self, session_id: str, path: str) -> dict[str, Any] | None:
        """Return the change record for a single *path*, or ``None``.

        :param session_id: The session to query, e.g. ``"conv_abc123"``.
        :param path: Path relative to the workspace root, e.g. ``"src/foo.py"``.
        :returns: A file-record dict with ``path``, ``status``, ``bytes``, and
            ``modified_at`` fields, or ``None`` when the file has no changes.
        """

    @abstractmethod
    def get_baseline(self, path: str) -> str | None:
        """Return the pre-modification baseline content of *path*, or ``None``.

        :param path: Path relative to the workspace root, e.g. ``"src/foo.py"``.
        :returns: File content before modification, or ``None`` when no
            baseline is available (new/untracked file, or no snapshot seeded).
        """


# ── Agent-edit-tracking implementation ───────────────────────────────────────


class AgentEditFilesystemRegistry(FilesystemRegistry):
    """Filesystem registry that tracks only files the agent explicitly modified.

    Changes are recorded via :meth:`record_change`, which is called by the
    file-write (PUT) and file-edit (PATCH) handlers after a successful
    operation.  No filesystem-watcher thread is started — only tool-call
    operations appear in the Files panel.  A tracked write that restores the
    content the session saw before its first change to a path drops that
    path from the session's changes; edits and deletes from a shell are not
    tracked.

    Each session maintains its own event list so changes are naturally isolated
    between sessions.  Events are not persisted; they are lost on server restart
    and the Files panel will appear empty after a restart.

    :param watch_path: The directory to track, e.g. ``Path("/home/user/project")``.
    """

    def __init__(self, watch_path: Path) -> None:
        """Initialize the registry rooted at *watch_path*.

        :param watch_path: The workspace directory to use as root.
        """
        super().__init__(watch_path)
        # Per-session ordered event lists: session_id → [_FileEvent, ...]
        self._session_events: dict[str, list[_FileEvent]] = {}
        self._lock = threading.Lock()
        # Per-path snapshots: normalized path → file content captured just
        # before the first write/edit operation on that path this session.
        # Seeded by ``seed_snapshot`` (called from the PUT/PATCH handlers)
        # so the diff endpoint can return the true pre-modification state.
        self._snapshots: dict[str, str | None] = {}
        self._snapshots_lock = threading.Lock()
        # Per-session snapshot ownership: session_id → set of normalized paths
        # registered by that session.  Used by ``unregister_conversation`` to
        # evict snapshot entries when a session ends, preventing unbounded growth.
        self._snapshot_sessions: dict[str, set[str]] = {}
        # Per-session originals: session_id → {normalized path → complete text
        # before the session's first change there, or ``None`` when unknown}.
        self._session_originals: dict[str, dict[str, str | None]] = {}
        # Per-session change counts: session_id → {normalized path → changes
        # recorded there}, which tells a revert check that its read is stale.
        self._change_generations: dict[str, dict[str, int]] = {}

    def record_change(
        self,
        path: str,
        operation: str,
        session_id: str,
    ) -> None:
        """Record a file change made by the agent via a tool call.

        Appends a :class:`_FileEvent` to the session's event list.  The file
        is stat-ed at record time to capture size and mtime; stat errors are
        silently suppressed (e.g. for deleted files).

        Ephemeral process artifacts (see :data:`_EPHEMERAL_PATTERNS`) are
        silently ignored.

        :param path: Path relative to the workspace root,
            e.g. ``"src/foo.py"``.
        :param operation: One of ``"created"``, ``"modified"``, or
            ``"deleted"``.
        :param session_id: The session that made the change,
            e.g. ``"conv_abc123"``.
        """
        norm = _normalize_path(path, self._cwd)
        if norm is None:
            return
        if _is_ephemeral(norm):
            return
        with self._snapshots_lock:
            self._snapshots.setdefault(norm, "" if operation == "created" else None)
            self._snapshot_sessions.setdefault(session_id, set()).add(norm)
            # A snapshot seeded after the session's first change is not its original.
            self._session_originals.setdefault(session_id, {}).setdefault(norm, None)
        bytes_: int | None = None
        modified_at: int | None = None
        if operation != "deleted":
            norm_path = Path(norm)
            abs_path = norm_path if norm_path.is_absolute() else (self._cwd / norm_path).resolve()
            try:
                st = abs_path.stat()
                bytes_ = st.st_size
                modified_at = int(st.st_mtime)
            except OSError:
                pass
        fe = _FileEvent(
            path=norm,
            operation=operation,
            timestamp=time.time(),
            bytes=bytes_,
            modified_at=modified_at,
        )
        with self._lock:
            generations = self._change_generations.setdefault(session_id, {})
            generations[norm] = generations.get(norm, 0) + 1
            self._session_events.setdefault(session_id, []).append(fe)

    def revert_generation(self, path: str, *, session_id: str) -> int | None:
        norm = _normalize_path(path, self._cwd)
        if norm is None or self._revertible_original(session_id, norm) is None:
            return None
        with self._lock:
            return self._change_generations.get(session_id, {}).get(norm, 0)

    def _drop_if_reverted(
        self, path: str, session_id: str, current_text: str | None, generation: int
    ) -> None:
        norm = _normalize_path(path, self._cwd)
        if norm is None or current_text is None:
            return
        if current_text != self._revertible_original(session_id, norm):
            return
        with self._lock:
            if self._change_generations.get(session_id, {}).get(norm, 0) != generation:
                return
            events = self._session_events.get(session_id, [])
            events[:] = [event for event in events if event.path != norm]

    def forget_original(self, path: str, *, session_id: str) -> None:
        norm = _normalize_path(path, self._cwd)
        if norm is None:
            return
        with self._snapshots_lock:
            self._session_originals.setdefault(session_id, {})[norm] = None

    def _revertible_original(self, session_id: str, norm: str) -> str | None:
        """Return *session_id*'s original for *norm*, unless its first change created the file."""
        with self._snapshots_lock:
            original = self._session_originals.get(session_id, {}).get(norm)
        if original is None:
            return None
        with self._lock:
            first = next(
                (e.operation for e in self._session_events.get(session_id, []) if e.path == norm),
                None,
            )
        return None if first == "created" else original

    def unregister_conversation(self, conversation_id: str) -> None:
        """Drop the event list and evict any snapshot entries for *conversation_id*.

        :param conversation_id: The conversation to remove,
            e.g. ``"conv_abc123"``.
        """
        with self._lock:
            self._session_events.pop(conversation_id, None)
            self._change_generations.pop(conversation_id, None)
        with self._snapshots_lock:
            self._session_originals.pop(conversation_id, None)
            paths = self._snapshot_sessions.pop(conversation_id, set())
            for p in paths:
                self._snapshots.pop(p, None)

    def list_changed_files(self, conversation_id: str, *, limit: int) -> list[dict[str, Any]]:
        """Return files changed by the agent in *conversation_id*'s session.

        :param conversation_id: The session to query, e.g.
            ``"conv_abc123"``.
        :param limit: Maximum number of records to return.
        :returns: List of file-record dicts suitable for the
            ``workspace.changed_files`` API response, newest first.
        """
        return self._list_observed_files(conversation_id, limit=limit)

    def _list_observed_files(
        self, conversation_id: str, *, limit: int, excluded_roots: Collection[str] = ()
    ) -> list[dict[str, Any]]:
        with self._lock:
            events = list(self._session_events.get(conversation_id, []))
        # Track the first and last operation seen per path so that
        # sequences like deleted→created are resolved correctly.
        first_op: dict[str, str] = {}
        last_op: dict[str, str] = {}
        by_path: dict[str, _FileEvent] = {}
        for e in events:
            if "" in excluded_roots or e.path.split("/", 1)[0] in excluded_roots:
                continue
            # Ephemeral artifacts are filtered here as a second line of defence
            # (events injected without record_change, e.g. in tests). Harness
            # plumbing is hidden only at read time so the raw event is kept.
            if _is_ephemeral(e.path) or _is_harness_plumbing(e.path):
                continue
            # Events are appended chronologically, so the last write wins for
            # metadata (bytes, modified_at) without any timestamp comparison.
            if e.path not in first_op:
                first_op[e.path] = e.operation
            last_op[e.path] = e.operation
            by_path[e.path] = e
        # Stamp each retained event with the correct net operation.
        # _net_operation returns None for files created and deleted within the
        # same session; they never existed before and are gone now, so hide them.
        by_path = {
            path: dataclasses.replace(event, operation=op)
            for path, event in by_path.items()
            if (op := _net_operation(first_op[path], last_op[path])) is not None
        }
        records = sorted(
            by_path.values(),
            key=lambda e: (e.modified_at or 0, e.path),
            reverse=True,
        )
        return [
            {
                "path": r.path,
                "status": r.operation,
                "bytes": r.bytes,
                "modified_at": r.modified_at,
            }
            for r in records[:limit]
        ]

    def get_changed_file(self, session_id: str, path: str) -> dict[str, Any] | None:
        """Return the change record for a single *path*, or ``None``.

        Equivalent to scanning :meth:`list_changed_files` for a specific path
        but avoids the 10 000-record cap and the O(N-files) linear scan in the
        caller.  The inner loop is O(E) where E is the total number of events
        for this session — typically much smaller than all changed files.

        :param session_id: The conversation to query, e.g. ``"conv_abc123"``.
        :param path: Path relative to the workspace root, e.g.
            ``"src/foo.py"``.
        :returns: A file-record dict (``path``, ``status``, ``bytes``,
            ``modified_at``) when the file was changed this session, or
            ``None`` when it was not touched.
        """
        norm = _normalize_path(path, self._cwd)
        if norm is None:
            return None
        if _is_ephemeral(norm) or _is_harness_plumbing(norm):
            return None
        with self._lock:
            events = [e for e in self._session_events.get(session_id, []) if e.path == norm]
        if not events:
            return None
        first_op = events[0].operation
        last_op = events[-1].operation
        last_event = events[-1]
        op = _net_operation(first_op, last_op)
        if op is None:
            return None
        return {
            "path": norm,
            "status": op,
            "bytes": last_event.bytes,
            "modified_at": last_event.modified_at,
        }

    def get_baseline(self, path: str) -> str | None:
        """Return the pre-modification baseline content of *path*, or ``None``.

        Falls back to the in-memory snapshot captured by :meth:`seed_snapshot`
        before the first write/edit API call.  Returns ``None`` if no snapshot
        was captured (e.g. the file was created new this session).

        :param path: Path relative to the workspace root,
            e.g. ``"src/foo.py"``.
        :returns: File content before it was first modified this session, or
            ``None`` when no baseline is available.
        """
        norm = _normalize_path(path, self._cwd)
        if norm is None:
            return None
        with self._snapshots_lock:
            return self._snapshots.get(norm)

    def needs_snapshot(self, path: str) -> bool:
        norm = _normalize_path(path, self._cwd)
        if norm is None or Path(norm).is_absolute() or _is_ephemeral(norm):
            return False
        with self._snapshots_lock:
            return norm not in self._snapshots

    def seed_snapshot(
        self, path: str, content: str | None, *, session_id: str | None = None
    ) -> None:
        """Seed a pre-write snapshot for *path* if one does not already exist.

        Must be called **before** writing new content to the file so the
        snapshot captures the original (pre-modification) state.  If a
        snapshot for *path* already exists this is a no-op.

        :param path: Normalized path relative to the workspace root,
            e.g. ``"src/foo.py"``.
        :param content: Current file content before the upcoming write, or
            ``None`` when it could not be read whole, which seeds no snapshot.
        :param session_id: Optional session identifier.  When provided,
            the path is registered under this session so that
            :meth:`unregister_conversation` can evict it later, and
            *content* becomes the session's original unless it has one.
        """
        norm = _normalize_path(path, self._cwd)
        if norm is None:
            return
        with self._snapshots_lock:
            if norm not in self._snapshots and content is not None:
                self._snapshots[norm] = content
            if session_id:
                self._snapshot_sessions.setdefault(session_id, set()).add(norm)
                self._session_originals.setdefault(session_id, {}).setdefault(norm, content)


# ── Git-backed implementation ─────────────────────────────────────────────────


class GitFilesystemRegistry(FilesystemRegistry):
    """Filesystem registry backed by ``git status`` and ``git show``.

    Used when the workspace is inside a git repository. :meth:`start` launches
    optional untracked-cache setup in a daemon thread; change queries remain
    correct before it completes. :meth:`list_changed_files` and
    :meth:`get_changed_file` always reflect the current working-tree state.

    :param watch_path: The workspace directory, e.g.
        ``Path("/home/user/project")``.
    :param git_root: The repository root (directory containing ``.git/``),
        as returned by :func:`_find_git_root`.
    """

    def __init__(
        self, watch_path: Path, git_root: Path, *, run_git: GitCommandRunner | None = None
    ) -> None:
        """Initialize the registry with a git root.

        :param watch_path: The workspace directory.
        :param git_root: The repository root containing ``.git/``.
        """
        super().__init__(watch_path)
        self._git_root = git_root
        self._run_git_command = run_git
        self._optimization_start_lock = threading.Lock()
        self._optimization_started = False
        self._last_changes: list[str] | None = None

    @property
    def git_root(self) -> Path:
        return self._git_root

    def start(self) -> None:
        """Start optional Git performance setup without blocking the caller."""
        with self._optimization_start_lock:
            if self._optimization_started:
                return
            self._optimization_started = True
        threading.Thread(
            target=self._enable_untracked_cache,
            name="omnigent-git-untracked-cache",
            daemon=True,
        ).start()

    def _enable_untracked_cache(self) -> None:
        """Best-effort ``core.untrackedCache=true`` on this repo.

        The untracked cache (upstream git ≥ 2.8) records untracked file/dir
        mtimes in the index so ``git status --untracked-files=all`` skips
        re-stat'ing every untracked path — the dominant cost on large repos.
        Runs at most once per git-root per process (guarded by
        :data:`_untracked_cache_enabled`) so the host fallback path — which
        builds a fresh registry per fs request — doesn't re-spawn the config
        write each time.

        Gated on ``git update-index --test-untracked-cache`` (git's own
        recommended probe): on filesystems with unreliable directory mtimes the
        cache can return stale results — a newly-untracked file could then be
        missing from the changed-files panel.  We only enable when the probe
        passes.  The probe can also fail on a filesystem that works, because
        git compares directory times in whole seconds; the cache then stays off
        until the next process probes again.  Failures anywhere (old git,
        read-only .git, unsupported filesystem) are ignored since the setting
        is a pure speedup with no behavioral effect.
        """
        root_key = str(self._git_root.resolve())
        with _untracked_cache_lock:
            if root_key in _untracked_cache_enabled:
                return
            _untracked_cache_enabled.add(root_key)
        with _untracked_cache_repo_lock(self._git_root):
            if self._untracked_cache_is_enabled():
                return
            self._probe_and_enable_untracked_cache()

    def _untracked_cache_is_enabled(self) -> bool:
        """Return whether the shared repository config already enables the cache."""
        started_at = time.perf_counter()
        try:
            result = subprocess.run(
                ["git", "config", "--bool", "--get", "core.untrackedCache"],
                cwd=str(self._git_root),
                capture_output=True,
                timeout=_git_timeout_seconds(),
            )
        except (subprocess.TimeoutExpired, OSError):
            _logger.info(
                "git untracked-cache config check failed: git_root=%s elapsed_ms=%.1f",
                self._git_root,
                (time.perf_counter() - started_at) * 1000,
            )
            return False
        enabled = result.returncode == 0 and result.stdout.strip().lower() == b"true"
        _logger.info(
            "git untracked-cache config checked: git_root=%s elapsed_ms=%.1f enabled=%s",
            self._git_root,
            (time.perf_counter() - started_at) * 1000,
            enabled,
        )
        return enabled

    def _probe_and_enable_untracked_cache(self) -> None:
        """Probe filesystem support and enable the optional Git index extension."""
        probe_started_at = time.perf_counter()
        try:
            probe = subprocess.run(
                # A hook-based fsmonitor would run here with this process's
                # privileges; the probe does not need it.
                ["git", "-c", "core.fsmonitor=false", "update-index", "--test-untracked-cache"],
                cwd=str(self._git_root),
                env=_anchored_git_env(),
                capture_output=True,
                timeout=_git_timeout_seconds(),
            )
        except (subprocess.TimeoutExpired, OSError):
            _logger.info(
                "git untracked-cache probe failed: git_root=%s elapsed_ms=%.1f",
                self._git_root,
                (time.perf_counter() - probe_started_at) * 1000,
            )
            return
        _logger.info(
            "git untracked-cache probe completed: git_root=%s elapsed_ms=%.1f returncode=%d",
            self._git_root,
            (time.perf_counter() - probe_started_at) * 1000,
            probe.returncode,
        )
        if probe.returncode != 0:
            # The last line of git's output says which check failed.
            reason = (probe.stderr or b"").decode(errors="replace").strip().rpartition("\n")[2]
            _logger.info(
                "git untracked-cache probe reported no support: git_root=%s reason=%s",
                self._git_root,
                reason,
            )
            return

        config_started_at = time.perf_counter()
        try:
            config = subprocess.run(
                ["git", "config", "core.untrackedCache", "true"],
                cwd=str(self._git_root),
                capture_output=True,
                timeout=_git_timeout_seconds(),
            )
        except (subprocess.TimeoutExpired, OSError):
            _logger.info(
                "git untracked-cache config failed: git_root=%s elapsed_ms=%.1f",
                self._git_root,
                (time.perf_counter() - config_started_at) * 1000,
            )
            return
        _logger.info(
            "git untracked-cache config completed: git_root=%s elapsed_ms=%.1f returncode=%d",
            self._git_root,
            (time.perf_counter() - config_started_at) * 1000,
            config.returncode,
        )

    def list_tracked_files(self, subdir: str = "") -> list[str] | None:
        """Return every path in git's index under *subdir*, relative to it.

        One index read covers a repo of any size, where a filesystem walk has
        to be budgeted. Failures return ``None`` so callers fall back to the
        walk.

        Git runs anchored at this registry's repository root, with the scope
        passed as a pathspec rather than as the working directory: a
        repository nested under the workspace (``sub/.git``, which a sandboxed
        agent can create) is then never discovered, so its config cannot name
        commands for this unsandboxed process to run. The fsmonitor hook is
        disabled, repository-redirecting ``GIT_*`` variables are dropped, and
        nothing is fetched (:func:`_no_fetch_git_env`) for the same reason.

        :param subdir: Directory relative to the workspace root, e.g.
            ``"src/app"``; ``""`` for the whole workspace.
        :returns: Paths relative to *subdir*, or ``None`` when git could not
            answer.
        """
        scope = self._cwd / subdir if subdir else self._cwd
        try:
            pathspec = scope.resolve().relative_to(self._git_root).as_posix()
        except (ValueError, OSError, RuntimeError):
            # Outside the repository, or unresolvable (a symlink loop raises
            # RuntimeError on Python 3.12 and OSError on later versions).
            return None
        argv = ["git", "-C", str(self._git_root), "-c", "core.fsmonitor=false", "ls-files", "-z"]
        if pathspec != ".":
            argv += ["--", f":(literal){pathspec}"]
        try:
            result = subprocess.run(
                argv,
                capture_output=True,
                timeout=_git_timeout_seconds(),
                env={**_anchored_git_env(), **_no_fetch_git_env()},
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            _logger.warning("GitFilesystemRegistry.list_tracked_files: %r failed: %s", argv, exc)
            return None
        if result.returncode != 0:
            _logger.warning(
                "GitFilesystemRegistry.list_tracked_files: %r exited %d: %s",
                argv,
                result.returncode,
                result.stderr.decode("utf-8", errors="replace").strip(),
            )
            return None
        prefix = "" if pathspec == "." else pathspec + "/"
        return [
            p[len(prefix) :]
            for p in result.stdout.decode("utf-8", errors="replace").split("\0")
            if len(p) > len(prefix) and p.startswith(prefix)
        ]

    def last_changed_files(self) -> list[str] | None:
        return self._last_changes

    def list_changed_files(self, conversation_id: str, *, limit: int) -> list[dict[str, Any]]:
        """Return all uncommitted changes in the working tree, newest first.

        *conversation_id* is accepted for API compatibility but is not used
        to filter results — git status always reflects the current state
        relative to HEAD.

        :param conversation_id: Ignored for git-backed registries.
        :param limit: Maximum number of records to return.
        :returns: List of file-record dicts, newest first.
        """
        records, untracked = self._list_git_changes()
        records = records[:limit]
        _count_untracked_lines(self._cwd, records, untracked)
        return records

    def _list_git_changes(self) -> tuple[list[dict[str, Any]], set[str]]:
        """Return every change record, newest first, and the untracked paths.

        :returns: ``(records, untracked)``; *untracked* holds the paths
            ``git status`` reported as ``??``.
        :raises GitStatusUnavailable: When ``git status`` cannot answer.
        """
        # A whole-tree status in normal mode can use git's untracked cache (~3x faster on
        # big repos) and overrides status.showUntrackedFiles=no; ``?? dir/`` lines are
        # then expanded by :meth:`_expand_untracked_directories`.
        argv = ["git", "status", "--porcelain", "--untracked-files=normal"]
        # A workspace below the root keeps its scoped walk, cheaper than the whole repo.
        argv.extend(self._workspace_pathspecs())
        try:
            lines = self._status_lines(argv, "list_changed_files")
        except _GitStatusFailed:
            # Something git can't read under a skip dir (a broken submodule, say); skip them.
            lines = self._status_lines(argv + self._skip_dir_pathspecs(), "list_changed_files")
        lines = self._expand_untracked_directories(lines)

        numstat = self._run_git_numstat()
        records: list[dict[str, Any]] = []
        untracked: set[str] = set()
        for line in lines:
            parsed = self._visible_side(line)
            if parsed is None:
                continue
            git_path, operation = parsed
            rel_path = self._git_to_rel(git_path)
            if rel_path is None:
                continue
            if line.startswith("??"):
                untracked.add(rel_path)
            if _is_ephemeral(rel_path) or _is_harness_plumbing(rel_path):
                continue
            # Skip runner-internal and build directories (e.g. terminals/,
            # node_modules/).  These are never agent-edited source files.
            first_component = Path(rel_path).parts[0] if Path(rel_path).parts else ""
            if first_component in _SKIP_DIRS:
                continue
            # Counts come only from `git diff HEAD` (via numstat). Files git
            # doesn't diff — untracked new files, binaries — get no counter.
            counts = numstat.get(rel_path, (None, None))
            records.append(self._make_record(rel_path, operation, counts))

        # Search reuses this answer for untracked files instead of paying for
        # its own ``git status``, which can take tens of seconds on a big repo.
        self._last_changes = [r["path"] for r in records if r["status"] != "deleted"]
        records.sort(key=lambda r: (r["modified_at"] or 0, r["path"]), reverse=True)
        return records, untracked

    def get_changed_file(self, session_id: str, path: str) -> dict[str, Any] | None:
        """Return the change record for a single *path*, or ``None``.

        Queries ``git status --porcelain -- <path>`` for the specific file
        rather than scanning the full working-tree diff.

        :param session_id: Ignored for git-backed registries.
        :param path: Path relative to the workspace root.
        :returns: A file-record dict or ``None`` when the file has no
            uncommitted changes.
        """
        norm = _normalize_path(path, self._cwd)
        if norm is None:
            return None
        if _is_ephemeral(norm) or _is_harness_plumbing(norm):
            return None
        try:
            cwd_prefix = self._cwd.relative_to(self._git_root)
            git_path = (cwd_prefix / norm).as_posix()
        except ValueError:
            return None

        # Mirror list_changed_files: a read that *could not run* (timeout /
        # spawn error / non-zero exit) raises so the diff endpoint surfaces it,
        # instead of being swallowed to ``None`` — which the endpoint turns
        # into a 404 indistinguishable from "this path has no changes".
        argv = ["git", "status", "--porcelain", "--", f":(literal){git_path}"]
        for line in self._status_lines(argv, "get_changed_file"):
            parsed = _parse_git_porcelain_line(line)
            if parsed is None:
                continue
            _, operation = parsed
            return self._make_record(norm, operation)

        return None

    def get_baseline(self, path: str) -> str | None:
        """Return committed content via ``git show HEAD:<path>``.

        :param path: Path relative to the workspace root.
        :returns: Content of the file at HEAD, or ``None`` for new/untracked
            files. Session-backed readers raise on Git failures.
        """
        norm = _normalize_path(path, self._cwd)
        if norm is None:
            return None
        try:
            cwd_prefix = self._cwd.relative_to(self._git_root)
            git_path = (cwd_prefix / norm).as_posix()
        except ValueError:
            return None

        try:
            result = self._run_git(["git", "show", f"HEAD:{git_path}"])
            if result.returncode == 0:
                return result.stdout.decode("utf-8", errors="replace")
            missing = (
                f"fatal: path '{git_path}' does not exist in 'HEAD'\n".encode(),
                f"fatal: path '{git_path}' exists on disk, but not in 'HEAD'\n".encode(),
                b"fatal: invalid object name 'HEAD'.\n",
            )
            # A submodule gitlink can report a missing object without a missing baseline.
            if _is_missing_object_error(result.stderr) and not self._is_head_gitlink(git_path):
                # Reporting the file as new would show its whole content as added.
                raise GitStatusUnavailable("the HEAD baseline is not available locally")
            if self._run_git_command is not None and result.stderr not in missing:
                raise GitStatusUnavailable("git show could not read the HEAD baseline")
        except GitStatusUnavailable:
            raise
        except Exception as exc:
            _logger.debug(
                "GitFilesystemRegistry.get_baseline: git show failed for %r",
                norm,
                exc_info=True,
            )
            if self._run_git_command is not None:
                raise GitStatusUnavailable("git show could not read the HEAD baseline") from exc
        return None

    # ── Internals ─────────────────────────────────────────────────

    def _run_git_status(self, argv: list[str]) -> subprocess.CompletedProcess[bytes]:
        """Run a ``git status`` *argv*, without rename detection if it needs a missing object.

        Rename detection reads the HEAD blob of a changed file; when a partial clone doesn't hold
        it, the retry lists the rename as a delete and an add instead of failing every change.

        :param argv: ``["git", "status", ...]``.
        :returns: The completed process of the last run.
        """
        result = self._run_git(argv)
        if result.returncode != 0 and _is_missing_object_error(result.stderr):
            result = self._run_git([*argv[:2], "--no-renames", *argv[2:]])
        return result

    def _is_head_gitlink(self, git_path: str) -> bool:
        """Return whether HEAD records *git_path* as a submodule (a gitlink, mode 160000).

        Uses ``git status`` rather than ``ls-tree`` because the sandbox helper behind
        session-backed readers runs only ``status``, ``diff`` and ``show``. A diff is only asked
        for a path status lists as changed, so a clean submodule needs no answer here.
        """
        argv = [
            "git",
            "status",
            "--porcelain=v2",
            "-z",
            "--no-renames",
            "--",
            f":(literal){git_path}",
        ]
        try:
            result = self._run_git(argv)
        except (subprocess.TimeoutExpired, OSError):
            # Unknown: keep reporting the missing baseline rather than an empty one.
            _logger.warning(
                "GitFilesystemRegistry._is_head_gitlink: %r in %s failed",
                argv,
                self._git_root,
                exc_info=True,
            )
            return False
        if result.returncode != 0:
            _logger.warning(
                "GitFilesystemRegistry._is_head_gitlink: %r in %s exited %d: %s",
                argv,
                self._git_root,
                result.returncode,
                result.stderr.decode("utf-8", errors="replace").strip(),
            )
            return False
        # Changed entries are "1 <XY> <sub> <mH> <mI> <mW> <hH> <hI> <path>"; mH is the HEAD mode.
        # A literal pathspec also lists entries beneath a directory, so the path must be git_path.
        path = os.fsencode(git_path)
        for record in result.stdout.split(b"\0"):
            fields = record.split(b" ", 8)
            if (
                len(fields) == 9
                and fields[0] == b"1"
                and fields[3] == b"160000"
                and fields[8] == path
            ):
                return True
        return False

    def _run_git(self, argv: list[str]) -> subprocess.CompletedProcess[bytes]:
        if self._run_git_command is not None:
            return self._run_git_command(argv[1:], self._git_root, _git_timeout_seconds())
        # These background reads must not take index.lock, or the agent's own
        # `git add`/`git commit` fails while a slow status is running.
        argv = [argv[0], *_LOCK_FREE_GIT_READ_OPTIONS, *argv[1:]]
        return subprocess.run(
            argv,
            cwd=str(self._git_root),
            capture_output=True,
            timeout=_git_timeout_seconds(),
            # The C locale keeps the stderr _is_missing_object_error matches in English.
            env={**os.environ, "LC_ALL": "C", **_no_fetch_git_env()},
        )

    def _in_root_skip_dir(self, git_path: str) -> bool:
        """Whether *git_path* lies under a :data:`_SKIP_DIRS` entry at the workspace root."""
        rel_path = self._git_to_rel(git_path)
        parts = Path(rel_path).parts if rel_path is not None else ()
        return bool(parts) and parts[0] in _SKIP_DIRS

    def _visible_side(self, line: str) -> tuple[str, str] | None:
        """Parse a porcelain line, keeping a rename or copy's side outside a skip dir.

        Status scans skip dirs, so git can pair a move into or out of one. As
        if the skip dir were never scanned, a rename into it reads as the source
        deleted, a copy into it as nothing, and a move out as the destination created.

        :param line: One ``git status --porcelain`` line.
        :returns: ``(git_path, operation)`` as :func:`_parse_git_porcelain_line`,
            or ``None`` for nothing to list.
        """
        parsed = _parse_git_porcelain_line(line)
        renamed = _split_rename(line[3:]) if parsed is not None and line[0] in ("R", "C") else None
        if parsed is None or renamed is None:
            return parsed
        source = renamed[0]
        source_skipped = self._in_root_skip_dir(source)
        destination_skipped = self._in_root_skip_dir(parsed[0])
        if destination_skipped and not source_skipped:
            return (source, "deleted") if line[0] == "R" else None
        if source_skipped and not destination_skipped:
            return parsed[0], "created"
        return parsed

    def _status_lines(self, argv: list[str], caller: str) -> list[str]:
        """Run one ``git status`` read and return its output lines.

        :param argv: The command, e.g. ``["git", "status", "--porcelain"]``.
        :param caller: The public method name, for the warning logs.
        :raises GitStatusUnavailable: On timeout, spawn error or non-zero exit.
        """
        started = time.monotonic()
        try:
            result = self._run_git_status(argv)
        except subprocess.TimeoutExpired as exc:
            elapsed = time.monotonic() - started
            _logger.warning(
                "GitFilesystemRegistry.%s: %r in %s timed out after %.2fs",
                caller,
                argv,
                self._git_root,
                elapsed,
            )
            raise GitStatusUnavailable(f"git status timed out after {elapsed:.1f}s") from exc
        except OSError as exc:
            elapsed = time.monotonic() - started
            _logger.warning(
                "GitFilesystemRegistry.%s: %r in %s could not run after %.2fs: %s",
                caller,
                argv,
                self._git_root,
                elapsed,
                exc,
            )
            raise GitStatusUnavailable(f"git status could not run: {exc}") from exc

        elapsed = time.monotonic() - started
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace").strip()
            _logger.warning(
                "GitFilesystemRegistry.%s: %r in %s exited %d after %.2fs: %s",
                caller,
                argv,
                self._git_root,
                result.returncode,
                elapsed,
                stderr,
            )
            raise _GitStatusFailed(_verbose_status_reason(result.returncode, stderr))
        return result.stdout.decode("utf-8", errors="replace").splitlines()

    def _expand_untracked_directories(self, lines: list[str]) -> list[str]:
        """Replace each collapsed ``?? dir/`` line with the files beneath it.

        Directories under :data:`_SKIP_DIRS` at the workspace root are dropped
        unread, since the listing filters them anyway. A workspace git hasn't
        seen yet is itself one such line, and is expanded too. A name that isn't
        UTF-8 can't be passed back, so the workspace is walked instead. A nested
        repository stays a single ``?? dir/`` line, as under ``--untracked-files=all``.

        :param lines: ``git status --porcelain`` lines in the normal untracked mode.
        :returns: The lines with every new directory expanded to its files.
        :raises GitStatusUnavailable: When the expanding ``git status`` fails.
        """
        kept: list[str] = []
        directories: list[str] = []
        for line in lines:
            parsed = _parse_git_porcelain_line(line) if line.startswith("?? ") else None
            if parsed is None or not parsed[0].endswith("/"):
                kept.append(line)
                continue
            rel_path = self._git_to_rel(parsed[0])
            if rel_path is None:
                continue
            # An empty ``parts`` is the workspace itself.
            parts = Path(rel_path).parts
            if not parts or parts[0] not in _SKIP_DIRS:
                directories.append(parsed[0])
        if not directories:
            return kept
        argv = ["git", "status", "--porcelain", "--untracked-files=all"]
        pathspecs = [f":(literal){directory}" for directory in directories]
        # Past the count or command-line length, or for a name decoding lost, walk instead.
        if (
            len(directories) > _MAXIMUM_EXPANDED_DIRECTORIES
            or sum(len(pathspec) + 1 for pathspec in pathspecs)
            > _MAXIMUM_EXPANDED_PATHSPEC_CHARACTERS
            or any("\ufffd" in directory for directory in directories)
        ):
            argv += self._workspace_pathspecs() + self._skip_dir_pathspecs()
            return self._status_lines(argv, "list_changed_files")
        argv.append("--")
        argv.extend(pathspecs)
        # Keeps skip dirs unread when the workspace itself is the new directory.
        argv.extend(self._skip_dir_pathspecs())
        return kept + self._status_lines(argv, "list_changed_files")

    def _skip_dir_pathspecs(self) -> list[str]:
        """Return ``:(exclude)`` pathspecs pruning :data:`_SKIP_DIRS` from a walk.

        Anchored to the workspace's location within the git root, to match the
        first-component filter in :meth:`list_changed_files`: a workspace at
        ``repo/sub`` yields ``:(exclude)sub/node_modules``, leaving a
        ``node_modules/`` elsewhere untouched. ``[]`` when the workspace
        escapes the git root.
        """
        try:
            prefix = self._cwd.relative_to(self._git_root).as_posix()
        except ValueError:
            return []
        base = "" if prefix == "." else f"{prefix}/"
        return [f":(exclude){base}{name}" for name in sorted(_SKIP_DIRS)]

    def _workspace_pathspecs(self) -> list[str]:
        """Return a pathspec limiting a git read to the workspace's subtree.

        ``:(literal)`` keeps glob characters in a directory name from
        widening the match, as in :meth:`list_tracked_files`.

        :returns: ``[":(literal)<prefix>"]`` for a workspace below the git
            root, e.g. ``[":(literal)sub/ws"]``; ``[]`` when the workspace is
            the git root or escapes it.
        """
        try:
            prefix = self._cwd.relative_to(self._git_root).as_posix()
        except ValueError:
            return []
        return [] if prefix == "." else [f":(literal){prefix}"]

    def _git_to_rel(self, git_path: str) -> str | None:
        """Convert a git-root-relative path to a cwd-relative path.

        :param git_path: Path relative to ``self._git_root``.
        :returns: Path relative to ``self._cwd``, or ``None`` if the path
            is not under ``self._cwd``.
        """
        abs_path = self._git_root / git_path
        try:
            return str(abs_path.relative_to(self._cwd))
        except ValueError:
            return None

    def _make_record(
        self,
        rel_path: str,
        operation: str,
        line_counts: tuple[int | None, int | None] = (None, None),
    ) -> dict[str, Any]:
        """Build a file-record dict for *rel_path*.

        :param rel_path: Path relative to ``self._cwd``.
        :param operation: One of ``"created"``, ``"modified"``, ``"deleted"``.
        :param line_counts: ``(lines_added, lines_removed)`` for this file, each
            ``None`` when unknown (binary file, path missing from numstat, or
            numstat unavailable). Defaults to ``(None, None)`` so callers that
            don't need counts (e.g. the diff endpoint) can omit them.
        :returns: File-record dict with ``path``, ``status``, ``bytes``,
            ``modified_at``, ``lines_added``, and ``lines_removed`` fields.
        """
        bytes_: int | None = None
        modified_at: int | None = None
        if operation != "deleted":
            try:
                st = (self._cwd / rel_path).stat()
                bytes_ = st.st_size
                modified_at = int(st.st_mtime)
            except OSError:
                pass
        added, removed = line_counts
        return {
            "path": rel_path,
            "status": operation,
            "bytes": bytes_,
            "modified_at": modified_at,
            "lines_added": added,
            "lines_removed": removed,
        }

    def _run_git_numstat(self) -> dict[str, tuple[int | None, int | None]]:
        """Return per-file line counts from ``git diff --numstat HEAD``.

        ``--no-renames`` splits a rename into two independent entries — a full
        add on the destination path and a full delete on the old path — so the
        paths line up with ``git status``'s destination-only entries rather than
        an ``old -> new`` pair. (A pure rename therefore shows ``+N`` on the
        moved file, not ``(None, None)``.) Binary files report ``-\\t-`` →
        ``(None, None)``. Paths are keyed cwd-relative via :meth:`_git_to_rel`.

        Never raises: a numstat failure (timeout, spawn error, non-zero exit)
        returns ``{}`` so the changed-files list still renders with counts
        degraded to ``None``. This is the sole guard for numstat failures.

        :returns: Map of cwd-relative path → ``(lines_added, lines_removed)``.
        """
        argv = ["git", "diff", "--numstat", "--no-renames", "HEAD"]
        workspace = self._workspace_pathspecs()
        if workspace:
            argv += ["--", *workspace]
        try:
            result = self._run_git(argv)
        except (subprocess.TimeoutExpired, OSError):
            _logger.warning(
                "GitFilesystemRegistry._run_git_numstat: %r in %s failed",
                argv,
                self._git_root,
                exc_info=True,
            )
            return {}
        if result.returncode != 0:
            return {}
        counts: dict[str, tuple[int | None, int | None]] = {}
        for line in result.stdout.decode("utf-8", errors="replace").splitlines():
            fields = line.split("\t")
            if len(fields) != 3:
                continue
            added_s, removed_s, git_path = fields
            rel_path = self._git_to_rel(_strip_git_quotes(git_path))
            if rel_path is None:
                continue
            try:
                added = None if added_s == "-" else int(added_s)
                removed = None if removed_s == "-" else int(removed_s)
            except ValueError:
                continue
            counts[rel_path] = (added, removed)
        return counts


class MultiRepositoryFilesystemRegistry(AgentEditFilesystemRegistry):
    """Compose sibling Git readers with observations outside those repositories.

    Discovered repositories run Git through the session's OS environment, never
    directly in the host process. Results are read afresh, including after restart.
    """

    _run_repository_git: GitCommandRunner | None = None

    def __init__(self, watch_path: Path) -> None:
        super().__init__(watch_path)
        # Each child's repository verdict under its ``.git`` entry's stat, so
        # routing a path costs one stat. Request copies share it with this one.
        self._repository_verdicts: dict[Path, tuple[tuple[int, int, int], bool]] = {}

    def needs_snapshot(self, path: str) -> bool:
        return self._owner(path) is None and super().needs_snapshot(path)

    def revert_generation(self, path: str, *, session_id: str) -> int | None:
        if self._owner(path) is not None:
            return None
        return super().revert_generation(path, session_id=session_id)

    def with_git_runner(self, run_git: GitCommandRunner) -> MultiRepositoryFilesystemRegistry:
        """Bind one request's executor while sharing the existing fallback history."""
        reader = copy.copy(self)
        deadline = time.monotonic() + 8

        def bounded_run(
            argv: list[str], cwd: Path, timeout: float
        ) -> subprocess.CompletedProcess[bytes]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GitStatusUnavailable("Repository changes exceeded the eight-second budget")
            return run_git(argv, cwd, min(timeout, remaining))

        reader._run_repository_git = bounded_run
        return reader

    def _repository_roots(self) -> dict[str, Path]:
        if (self._cwd / ".git").exists() and _is_readable_git_repo(self._cwd):
            return {"": self._cwd}
        roots = {}
        checked: set[Path] = set()
        deadline = time.monotonic() + 0.25
        try:
            with os.scandir(self._cwd) as entries:
                for count, entry in enumerate(entries, 1):
                    if count > 65_536 or time.monotonic() > deadline:
                        raise GitStatusUnavailable("Repository discovery limit exceeded")
                    if entry.name in _SKIP_DIRS or not entry.is_dir(follow_symlinks=False):
                        continue
                    root = Path(entry.path)
                    checked.add(root)
                    if self._is_repository(root, revalidate=True):
                        roots[entry.name] = root
                        if len(roots) > 32:
                            raise GitStatusUnavailable("Workspace exceeds 32 repositories")
        except OSError as exc:
            raise GitStatusUnavailable("Repository discovery could not complete") from exc
        # A completed scan saw every child, so verdicts for children since removed are dropped.
        for root in list(self._repository_verdicts):
            if root not in checked:
                self._repository_verdicts.pop(root, None)
        return roots

    def _owner(self, path: str) -> tuple[str, Path] | None:
        norm = _normalize_path(path, self._cwd)
        if norm is None or Path(norm).is_absolute():
            return None
        if (self._cwd / ".git").exists() and _is_readable_git_repo(self._cwd):
            return "", self._cwd
        parts = Path(norm).parts
        if len(parts) < 2 or parts[0] in _SKIP_DIRS:
            return None
        root = self._cwd / parts[0]
        return (parts[0], root) if not root.is_symlink() and self._is_repository(root) else None

    def _is_repository(self, root: Path, *, revalidate: bool = False) -> bool:
        """Return whether *root* is a repository git can read.

        The verdict is kept until *root*'s ``.git`` entry changes; *revalidate*
        checks again regardless, as discovery does for every listing.

        :param root: A direct child of the workspace.
        :param revalidate: Ignore a kept verdict.
        """
        try:
            git_entry = (root / ".git").stat()
        except OSError:
            return False
        signature = (git_entry.st_ino, git_entry.st_mtime_ns, git_entry.st_size)
        kept = self._repository_verdicts.get(root)
        if not revalidate and kept is not None and kept[0] == signature:
            return kept[1]
        verdict = _is_readable_git_repo(root)
        self._repository_verdicts[root] = (signature, verdict)
        return verdict

    def _reader(self, root: Path) -> GitFilesystemRegistry:
        if self._run_repository_git is None:
            raise GitStatusUnavailable(
                "Multi-repository changes require the session runner; reconnect to refresh"
            )
        # Child readers do not start optional Git configuration writes.
        return GitFilesystemRegistry(root, root, run_git=self._run_repository_git)

    @staticmethod
    def _prefix(record: dict[str, Any], root: str) -> dict[str, Any]:
        return (
            {**record, "path": f"{root}/{record['path']}", "repository_root": root}
            if root
            else record
        )

    def list_changed_files(self, conversation_id: str, *, limit: int) -> list[dict[str, Any]]:
        try:
            roots = self._repository_roots()
        except GitStatusUnavailable as exc:
            _logger.warning(
                "MultiRepositoryFilesystemRegistry.list_changed_files: %s in %s",
                exc.reason,
                self._cwd,
            )
            raise
        records = self._list_observed_files(conversation_id, limit=10_001, excluded_roots=roots)
        untracked: set[str] = set()
        for prefix, root in sorted(roots.items()):
            try:
                repository_records, repository_untracked = self._reader(root)._list_git_changes()
            except GitStatusUnavailable as exc:
                raise GitStatusUnavailable(
                    f"Repository {prefix or root.name!r}: {exc.reason}"
                ) from exc
            records.extend(self._prefix(record, prefix) for record in repository_records)
            untracked.update(
                f"{prefix}/{path}" if prefix else path for path in repository_untracked
            )
            if len(records) > 10_000:
                raise GitStatusUnavailable("Workspace exceeds 10000 changed files")
        records.sort(key=lambda record: (record["modified_at"] or 0, record["path"]), reverse=True)
        records = records[:limit]
        _count_untracked_lines(self._cwd, records, untracked)
        return records

    def get_changed_file(self, session_id: str, path: str) -> dict[str, Any] | None:
        owner = self._owner(path)
        if owner is None:
            return super().get_changed_file(session_id, path)
        prefix, root = owner
        norm = _normalize_path(path, self._cwd)
        assert norm is not None
        relative = norm[len(prefix) + 1 :] if prefix else norm
        record = self._reader(root).get_changed_file(session_id, relative)
        return self._prefix(record, prefix) if record else None

    def get_baseline(self, path: str) -> str | None:
        owner = self._owner(path)
        if owner is None:
            return super().get_baseline(path)
        prefix, root = owner
        norm = _normalize_path(path, self._cwd)
        assert norm is not None
        relative = norm[len(prefix) + 1 :] if prefix else norm
        return self._reader(root).get_baseline(relative)


# ── Factory ───────────────────────────────────────────────────────────────────


def create_filesystem_registry(watch_path: Path) -> FilesystemRegistry:
    """Return the appropriate :class:`FilesystemRegistry` for *watch_path*.

    Detects whether *watch_path* is inside a git repository and returns:

    - :class:`GitFilesystemRegistry` when a ``.git`` entry is found at or
      above *watch_path*.
    - :class:`AgentEditFilesystemRegistry` otherwise.

    :param watch_path: The workspace root to track.
    :returns: A :class:`FilesystemRegistry` instance ready to be used.
    """
    try:
        git_root = _find_git_root(watch_path.resolve())
    except (OSError, ValueError, RuntimeError) as exc:
        # ValueError: a NUL in a path; RuntimeError: a symlink loop, on Python before 3.13.
        _logger.warning(
            "Git metadata is unavailable; using ordinary file-change tracking",
            extra={
                "event_name": "filesystem_git_discovery_failed",
                "attributes": {
                    "exception_type": type(exc).__name__,
                    "errno": getattr(exc, "errno", None),
                },
            },
        )
        git_root = None
    if git_root is not None:
        return GitFilesystemRegistry(watch_path, git_root)
    return MultiRepositoryFilesystemRegistry(watch_path)
