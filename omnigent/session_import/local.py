"""Read and normalize local coding-harness transcripts."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import re
import tempfile
from collections.abc import (
    AsyncIterator,
    Callable,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from hashlib import sha256
from itertools import chain
from pathlib import Path
from typing import Any, BinaryIO, TypeVar, get_args

import httpx

from omnigent.entities import ErrorData, MessageData, NewConversationItem, parse_item_data
from omnigent.entities.conversation import synthesize_conversation_title
from omnigent.harnesses.claude_native.bridge import (
    RESUME_COPY_MARKER_SUFFIX,
    ClaudeTranscriptItem,
    _dedupe_compact_noop_echo,
    _transcript_items_from_entry,
    read_transcript_items_from_offset,
)
from omnigent.harnesses.claude_native.compaction_snapshot import (
    PreservedCompactionSnapshot,
    compaction_snapshot_message,
    compaction_summary_boundary,
    preserved_compaction_snapshot,
    read_transcript_records,
)
from omnigent.harnesses.codex_native.bridge import bridge_root, read_bridge_state
from omnigent.harnesses.codex_native.main import _CODEX_THREAD_ID_RE
from omnigent.harnesses.kimi_native.credentials import resolve_user_kimi_home
from omnigent.harnesses.kimi_native.forwarder import (
    KimiWireItem,
    _row_to_item,
    read_kimi_wire_items,
    workdirs_for_kimi_sessions,
)
from omnigent.harnesses.kiro_native.session_forwarder import (
    kiro_cli_sessions_dir,
    parse_kiro_jsonl_line,
)
from omnigent.harnesses.opencode_native.app_server import (
    OpenCodeCliNotFoundError,
    OpenCodeNativeServer,
    client_for_state,
    find_opencode_cli,
)
from omnigent.harnesses.opencode_native.bridge import snapshot_opencode_database
from omnigent.harnesses.opencode_native.client import (
    OpenCodeClient,
    OpenCodeClientError,
    OpenCodeSession,
)
from omnigent.host.frames import IMPORT_SESSION_MAX_REASSEMBLED_CHARS
from omnigent.onboarding.opencode_auth import opencode_db_path
from omnigent.session_import.models import (
    MAX_IMPORT_ITEMS,
    ImportSource,
    LocalSessionImport,
    SessionImportEmptyError,
    SessionImportNotFoundError,
    from_last_compaction,
    import_item_payload,
)

_logger = logging.getLogger(__name__)

_PI_IMPORT_SESSION_ID_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
_OPENCODE_IMPORT_SESSION_ID_RE = re.compile(r"ses_[A-Za-z0-9_-]+")
_MAX_EXTERNAL_SESSION_ID_LENGTH = 128
_MAX_RESPONSE_ID_LENGTH = 64
_OPENCODE_IMPORT_START_TIMEOUT_SECONDS = 120.0
_T = TypeVar("_T")

# Transcript size past which an import is trimmed to its last compaction, since
# the live agent no longer sees the earlier records. Shared by the Claude and
# Codex paths; see docs/session-compaction.md.
_IMPORT_COMPACT_TRIM_BYTES = 2 * 1024 * 1024

# an imported Codex compaction's
# last_item_id until the import route points it at the item stored before it.
_CODEX_COMPACTION_PLACEHOLDER_ITEM_ID = "codex:compaction"
_CODEX_COMPACTION_FALLBACK_SUMMARY = "[Codex compaction — context was compacted in Codex]"

# Most items one imported session keeps, counting the notice that says the rest
# was left out: the server's own ``session_import.models.MAX_IMPORT_ITEMS``. A
# longer history keeps its first items instead of failing.
IMPORT_MAX_ITEMS = 100_000
IMPORT_TRIMMED_NOTICE_CODE = "import_history_trimmed"
_IMPORT_TRIMMED_NOTICE_RESPONSE_ID = "import:trimmed"

# Read budget for a Claude or Codex transcript: parsing stops once the kept records
# reach this many bytes; ``None`` reads every transcript whole. A Codex fork without a
# compaction baseline, and a Claude full-history import, read whole.
IMPORT_READ_BUDGET_BYTES: int | None = None


def _trimmed_history_notice(dropped: int | None, kept: int) -> NewConversationItem:
    """The visible last item of a trimmed import, saying what was left out.

    ``dropped`` is ``None`` when reading stopped early, so the rest was never
    counted and the notice doesn't claim a number.
    """
    imported = "item was" if kept == 1 else "items were"
    if dropped is None:
        left_out = "later history was left out"
    else:
        left_out = f"the {dropped:,} later {'item was' if dropped == 1 else 'items were'} left out"
    return NewConversationItem(
        type="error",
        response_id=_IMPORT_TRIMMED_NOTICE_RESPONSE_ID,
        data=ErrorData(
            source="execution",
            code=IMPORT_TRIMMED_NOTICE_CODE,
            level="info",
            title="Later history not imported",
            message=(
                f"This session was too long to import in full, so only its first "
                f"{kept:,} {imported} imported; {left_out}."
            ),
        ),
    )


def cap_import_items(
    items: Sequence[NewConversationItem],
    *,
    max_items: int = IMPORT_MAX_ITEMS,
) -> tuple[tuple[NewConversationItem, ...], int]:
    """Keep the first history that fits in ``max_items``.

    Returns ``(items, dropped)``. Under the cap the items are returned unchanged
    with ``dropped == 0``. Over it, the first ``max_items - 1`` items are kept
    and a notice item naming the number of dropped items is appended.
    """
    if len(items) <= max_items:
        return tuple(items), 0
    kept = tuple(items[: max_items - 1])
    dropped = len(items) - len(kept)
    return (*kept, _trimmed_history_notice(dropped, len(kept))), dropped


def _cap_session_items(session: LocalSessionImport) -> LocalSessionImport:
    """Apply :func:`cap_import_items`.

    A session from a budgeted read (:func:`_read_claude_head`,
    :func:`_read_codex_head`) is already within the cap and passes through.
    """
    items, dropped = cap_import_items(session.items, max_items=IMPORT_MAX_ITEMS)
    if dropped == 0:
        return session
    return dataclasses.replace(session, items=items, trimmed_item_count=dropped)


def _budgeted_session(session: LocalSessionImport, *, stopped_early: bool) -> LocalSessionImport:
    """Close a budgeted read: the notice goes last when reading stopped early."""
    if not stopped_early:
        return session
    # Loaders without their own item stop (Qwen, Pi, Kiro, Kimi) can read more
    # than the cap within the byte budget; keep the first ones, as Claude/Codex do.
    kept = session.items[: IMPORT_MAX_ITEMS - 1]
    notice = _trimmed_history_notice(None, len(kept))
    return dataclasses.replace(session, items=(*kept, notice), later_history_omitted=True)


def _size_over_read_budget(path: Path) -> int | None:
    """A transcript's size when it is read under the byte budget, else ``None``.

    An unreadable size reads whole, which reports the fault as it always has.
    """
    if IMPORT_READ_BUDGET_BYTES is None:
        return None
    try:
        size = path.stat().st_size
    except OSError:
        return None
    return size if size > IMPORT_READ_BUDGET_BYTES else None


def _next_budgeted_line(handle: BinaryIO, *, used: int, have_items: bool) -> bytes | None:
    """The next raw JSONL line of a budgeted read, or ``None`` to stop before it.

    Until the first importable record, a line is read whole however long (so a
    giant first record still imports). After that, a line that would take the
    read past :data:`IMPORT_READ_BUDGET_BYTES` ends it, read only far enough to
    know.
    """
    budget = IMPORT_READ_BUDGET_BYTES
    if not have_items or budget is None:
        return handle.readline()
    remaining = max(0, budget - used)
    raw = handle.readline(remaining + 1)
    return None if len(raw) > remaining else raw


def _nonblank_line(raw: bytes) -> bool:
    """Whether a raw transcript line holds a record, as opposed to a blank line."""
    return bool(raw.strip())


def _read_transcript_lines(
    path: Path,
    *,
    first_record: Callable[[bytes], bool] = _nonblank_line,
    budgeted: bool = True,
) -> tuple[list[str], bool]:
    """A JSONL transcript's lines, read no further than the byte budget.

    Returns ``(lines, stopped_early)``. A file within
    :data:`IMPORT_READ_BUDGET_BYTES` is read whole, as is any file with
    ``budgeted=False``; a larger one stops before the line that would pass the
    budget. Lines are read whole until the first one ``first_record`` accepts,
    so a giant first record still imports, and time and memory don't grow with
    the file. Invalid UTF-8 is replaced rather than failing the session.
    """
    if not budgeted or _size_over_read_budget(path) is None:
        with path.open(encoding="utf-8", errors="replace") as handle:
            return list(handle), False
    lines: list[str] = []
    used = 0
    have_record = False
    with path.open("rb") as handle:
        while True:
            raw = _next_budgeted_line(handle, used=used, have_items=have_record)
            if raw is None:
                return lines, True
            if not raw:
                return lines, False
            used += len(raw)
            have_record = have_record or first_record(raw)
            lines.append(raw.decode("utf-8", errors="replace"))


def _exceeds_compaction_trim_size(path: Path) -> bool:
    """Whether a transcript is large enough to trim to its last compaction.

    An unreadable size falls back to ``False`` — import the whole transcript
    rather than drop history on a failed ``stat``.
    """
    try:
        return path.stat().st_size > _IMPORT_COMPACT_TRIM_BYTES
    except OSError:
        return False


def _str_in(value: object, choices: frozenset[str] | set[str]) -> bool:
    """``value in choices`` for a JSON field that may hold a list or dict.

    A malformed record's list/dict field would raise ``unhashable type`` and
    fail the whole session; it only skips that record instead.
    """
    return isinstance(value, str) and value in choices


def _bounded_response_id(response_id: str) -> str:
    """Keep short native ids readable and hash long ids without collisions."""
    if len(response_id) <= _MAX_RESPONSE_ID_LENGTH:
        return response_id
    harness, separator, _ = response_id.partition(":")
    prefix = f"{harness}:sha256:" if separator else "sha256:"
    digest_length = _MAX_RESPONSE_ID_LENGTH - len(prefix)
    return prefix + sha256(response_id.encode()).hexdigest()[:digest_length]


def _find_transcript(root: Path, session_id: str) -> Path | None:
    """Return the newest parent JSONL transcript whose stem matches the id."""
    matches = [
        path
        for path in root.rglob("*.jsonl")
        if path.stem == session_id and "subagents" not in path.parts and path.is_file()
    ]
    return max(matches, key=lambda path: path.stat().st_mtime) if matches else None


def _recent_unique_sessions_with_recency(
    candidates: list[tuple[Path, str]],
    *,
    limit: int,
) -> list[tuple[str, float]]:
    """Return ``(session_id, recency)`` pairs, newest transcript first.

    ``recency`` is the newest mtime seen for that id, kept so callers can merge
    sessions across harnesses by a single global recency order.
    """
    newest_by_id: dict[str, float] = {}
    for path, session_id in candidates:
        try:
            modified_at = path.stat().st_mtime
        except OSError:
            continue
        newest_by_id[session_id] = max(newest_by_id.get(session_id, 0), modified_at)
    ordered = sorted(
        newest_by_id,
        key=lambda session_id: (newest_by_id[session_id], session_id),
        reverse=True,
    )
    return [(session_id, newest_by_id[session_id]) for session_id in ordered[:limit]]


def _recent_unique_session_ids(
    candidates: list[tuple[Path, str]],
    *,
    limit: int,
) -> tuple[str, ...]:
    """Return unique session ids ordered from newest transcript to oldest."""
    return tuple(sid for sid, _ in _recent_unique_sessions_with_recency(candidates, limit=limit))


def _pi_session_id_from_path(path: Path) -> str | None:
    """Read a safe native session id from a Pi transcript header."""
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            header = json.loads(handle.readline())
    except (OSError, ValueError):
        return None
    session_id = header.get("id") if isinstance(header, dict) else None
    if not isinstance(session_id, str) or not _is_safe_pi_import_session_id(session_id):
        return None
    return session_id


def _is_safe_pi_import_session_id(session_id: str) -> bool:
    """Match Pi's safe syntax within the import API's identity limit."""
    return (
        len(session_id) <= _MAX_EXTERNAL_SESSION_ID_LENGTH
        and _PI_IMPORT_SESSION_ID_RE.fullmatch(session_id) is not None
    )


def _is_safe_opencode_import_session_id(session_id: str) -> bool:
    """Accept native OpenCode ids without permitting CLI option injection."""
    return (
        len(session_id) <= _MAX_EXTERNAL_SESSION_ID_LENGTH
        and _OPENCODE_IMPORT_SESSION_ID_RE.fullmatch(session_id) is not None
    )


def _opencode_user_store_exists() -> bool:
    """Whether the OpenCode database the import would snapshot exists."""
    db = opencode_db_path()
    return db is not None and db.is_file()


def _opencode_store_is_v1(db: Path) -> bool:
    """Whether *db* has OpenCode 1.x's schema (``session`` but no ``session_v2``).

    Read-only and best effort: an unreadable store reports ``False``.
    """
    try:
        # Lazy import: some Python builds lack ``_sqlite3``.
        import sqlite3
    except ImportError:
        return False
    try:
        with contextlib.closing(
            sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
        ) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    except sqlite3.Error:
        return False
    return "session" in tables and "session_v2" not in tables


@contextlib.asynccontextmanager
async def _opencode_import_client() -> AsyncIterator[OpenCodeClient]:
    """Start a short-lived ``opencode serve`` on a snapshot of the user's DB.

    The server runs fully isolated on a read-only copy, so it never writes to
    or resumes turns in the user's live store; it is stopped on exit.
    """
    try:
        opencode_path = find_opencode_cli(None)
    except OpenCodeCliNotFoundError as exc:
        raise SessionImportNotFoundError(str(exc)) from exc
    with tempfile.TemporaryDirectory(prefix="omnigent-opencode-import-") as scratch:
        bridge_dir = Path(scratch)
        user_db = opencode_db_path()
        if user_db is None or not snapshot_opencode_database(user_db, bridge_dir):
            if user_db is not None and _opencode_store_is_v1(user_db):
                raise SessionImportNotFoundError(
                    f"OpenCode database {user_db} was written by OpenCode 1.x; open it once "
                    "with OpenCode 2.0 to upgrade it, then import again"
                )
            raise SessionImportNotFoundError("OpenCode database could not be copied")
        try:
            server = OpenCodeNativeServer(
                bridge_dir=bridge_dir,
                workspace=Path.home(),
                opencode_path=opencode_path,
            )
            await asyncio.wait_for(server.start(), timeout=_OPENCODE_IMPORT_START_TIMEOUT_SECONDS)
        except (OSError, RuntimeError, TimeoutError) as exc:
            raise SessionImportNotFoundError(f"OpenCode server could not start: {exc}") from exc
        client = client_for_state(base_url=server.base_url, auth_secret=server.auth_secret)
        try:
            yield client
        finally:
            try:
                await client.aclose()
            finally:
                await server.close()


def _run_opencode_import(coro: Coroutine[Any, Any, _T]) -> _T:
    """Run one import coroutine from synchronous import code (CLI or worker thread)."""
    return asyncio.run(coro)


async def _list_opencode_root_sessions(limit: int) -> list[tuple[str, float]]:
    """Return ``(session_id, updated_ms)`` for the user's newest top-level sessions."""
    async with _opencode_import_client() as client:
        try:
            sessions = await client.list_root_sessions(limit=limit)
        except (OpenCodeClientError, httpx.HTTPError) as exc:
            raise SessionImportNotFoundError(f"OpenCode session list failed: {exc}") from exc
    recent: list[tuple[str, float]] = []
    for session in sessions:
        if session.parent_id or not _is_safe_opencode_import_session_id(session.id):
            continue
        time_info = session.raw.get("time")
        updated = time_info.get("updated") if isinstance(time_info, dict) else None
        recent.append((session.id, float(updated) if isinstance(updated, (int, float)) else 0.0))
    recent.sort(key=lambda entry: (entry[1], entry[0]), reverse=True)
    return recent[:limit]


def _qwen_session_locator(path: Path) -> str:
    """Qualify a Qwen id by project while staying within API limits."""
    project = path.parent.parent.name
    session_id = path.stem
    locator = f"{project}:{session_id}"
    if len(locator) <= _MAX_EXTERNAL_SESSION_ID_LENGTH:
        return locator
    project_digest = sha256(project.encode()).hexdigest()[:16]
    locator = f"{project_digest}:{session_id}"
    if len(locator) <= _MAX_EXTERNAL_SESSION_ID_LENGTH:
        return locator
    return f"{project_digest}:{sha256(session_id.encode()).hexdigest()}"


# Codex records the session's origin in ``session_meta.source``. Its own resume
# picker lists only interactive sources (Cli, VSCode); ``exec`` runs, ``mcp``
# sessions, and sub-agent / internal threads are automation the user never
# opened interactively. Match that so recent-import doesn't flood the sidebar
# with headless ``codex exec`` runs, whose first message is an injected
# instruction, which is what produced the "many instruction-like titles" report.
_CODEX_INTERACTIVE_SOURCES = frozenset({"cli", "vscode"})


def _codex_rollout_source(path: Path) -> object | None:
    """Return a Codex rollout's recorded ``session_meta.source``, if present.

    ``session_meta`` is the first record in a rollout, so only the first line is
    read. Returns the raw value (a string like ``"cli"`` / ``"exec"`` for
    top-level sources, or a dict for sub-agent / internal ones), or ``None`` when
    the file is unreadable or predates the ``source`` field.
    """
    try:
        with path.open("rb") as handle:
            # Bytes, not text: decoding only this line keeps a bad byte later in
            # the file from failing the whole Codex listing.
            first = handle.readline().decode("utf-8", errors="replace")
    except OSError:
        return None
    try:
        record = json.loads(first)
    except ValueError:
        return None
    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return None
    payload = record.get("payload")
    return payload.get("source") if isinstance(payload, dict) else None


def _codex_source_is_interactive(source: object) -> bool:
    """Whether a Codex session source is one the interactive picker shows.

    Mirrors Codex's resume picker (interactive = ``Cli`` / ``VSCode``). A missing
    source (very old rollouts predating the field) defaults to interactive so
    genuine history isn't dropped; any recorded non-interactive value (``exec``,
    ``mcp``, or a sub-agent / internal object) is excluded.
    """
    if source is None:
        return True
    return isinstance(source, str) and source.lower() in _CODEX_INTERACTIVE_SOURCES


def _unique_paths(paths: Sequence[Path]) -> tuple[Path, ...]:
    """Keep the first occurrence of each configured storage path."""
    unique: list[Path] = []
    for path in paths:
        if path not in unique:
            unique.append(path)
    return tuple(unique)


def _codex_native_storage_homes() -> tuple[Path, ...]:
    """Return private Codex homes under the producer's bridge root."""
    root = bridge_root()
    try:
        bridge_dirs = tuple(root.iterdir())
    except OSError:
        return ()
    homes: list[Path] = []
    for bridge_dir in bridge_dirs:
        try:
            if not bridge_dir.is_dir() or bridge_dir.is_symlink():
                continue
            codex_home = bridge_dir / "codex-home"
            if codex_home.is_dir() and not codex_home.is_symlink():
                homes.append(codex_home)
        except OSError:
            continue
    return tuple(homes)


def _codex_storage_homes(codex_home: Path | None = None) -> tuple[Path, ...]:
    """Return configured, normal, and native private Codex homes."""
    if codex_home is not None:
        return (codex_home,)
    configured = os.environ.get("CODEX_HOME")
    normal = Path.home() / ".codex"
    configured_home = Path(configured).expanduser() if configured else normal
    return _unique_paths((configured_home, normal, *_codex_native_storage_homes()))


def _codex_rollout_paths(home: Path) -> list[Path]:
    """Return active and archived Codex rollout files in one home."""
    rollouts: list[Path] = []
    sessions = home / "sessions"
    archived_sessions = home / "archived_sessions"
    if sessions.is_dir():
        rollouts.extend(path for path in sessions.glob("**/rollout-*.jsonl") if path.is_file())
    if archived_sessions.is_dir():
        rollouts.extend(
            path for path in archived_sessions.glob("rollout-*.jsonl") if path.is_file()
        )
    return rollouts


def _codex_rollout_ids(path: Path) -> tuple[str, str] | None:
    """``(thread id, rollout id)`` from a rollout filename.

    a reverted thread's new rollout is
    ``rollout-<ts>-<thread>_<rollout>.jsonl``; elsewhere the two ids are equal.
    """
    stem = path.stem
    rollout_id = stem[-36:]
    if not _CODEX_THREAD_ID_RE.fullmatch(rollout_id):
        return None
    thread_id = stem[-73:-37]
    if stem[-37:-36] == "_" and _CODEX_THREAD_ID_RE.fullmatch(thread_id):
        return thread_id, rollout_id
    return rollout_id, rollout_id


def _codex_rollout_session_id(path: Path) -> str | None:
    """Return the safe thread id encoded in a rollout filename."""
    ids = _codex_rollout_ids(path)
    return ids[0] if ids is not None else None


def _codex_rollout_candidates(
    homes: Sequence[Path],
) -> list[tuple[Path, Path, str]]:
    """Return ``(rollout, home, thread_id)`` candidates across Codex homes."""
    candidates: list[tuple[Path, Path, str]] = []
    for home in homes:
        for path in _codex_rollout_paths(home):
            session_id = _codex_rollout_session_id(path)
            if session_id is not None:
                candidates.append((path, home, session_id))
    return candidates


def _recent_local_sessions_with_recency(
    source: ImportSource,
    *,
    limit: int,
) -> list[tuple[str, float]]:
    """List recent ``(session_id, recency)`` pairs for one local harness, newest first."""
    if source == "claude":
        configured_home = os.environ.get("CLAUDE_CONFIG_DIR")
        home = Path(configured_home).expanduser() if configured_home else Path.home() / ".claude"
        root = home / "projects"
        candidates = [
            (path, path.stem)
            for path in root.rglob("*.jsonl")
            if "subagents" not in path.parts
            and path.is_file()
            and not path.with_suffix(RESUME_COPY_MARKER_SUFFIX).exists()
        ]
        return _recent_unique_sessions_with_recency(candidates, limit=limit)

    if source == "qwen":
        configured_home = os.environ.get("QWEN_HOME")
        home = Path(configured_home).expanduser() if configured_home else Path.home() / ".qwen"
        paths = [path for path in (home / "projects").glob("*/chats/*.jsonl") if path.is_file()]
        candidates = [(path, _qwen_session_locator(path)) for path in paths]
        return _recent_unique_sessions_with_recency(candidates, limit=limit)

    if source == "kiro":
        root = kiro_cli_sessions_dir()
        candidates = [
            (path, path.stem)
            for path in root.glob("*.jsonl")
            if path.is_file() and path.with_suffix(".json").is_file()
        ]
        return _recent_unique_sessions_with_recency(candidates, limit=limit)

    if source == "opencode":
        if not _opencode_user_store_exists():
            return []
        return _run_opencode_import(_list_opencode_root_sessions(limit))

    if source == "pi":
        configured_home = os.environ.get("PI_CODING_AGENT_DIR")
        home = (
            Path(configured_home).expanduser()
            if configured_home
            else Path.home() / ".pi" / "agent"
        )
        # Pi stores ids in the header, so discovery intentionally reads one line per file.
        candidates = [
            (path, session_id)
            for path in (home / "sessions").rglob("*.jsonl")
            if path.is_file() and (session_id := _pi_session_id_from_path(path)) is not None
        ]
        return _recent_unique_sessions_with_recency(candidates, limit=limit)

    if source == "kimi":
        home = resolve_user_kimi_home()
        candidates = [
            (path, path.parent.parent.parent.name)
            for path in (home / "sessions").glob("*/session_*/agents/main/wire.jsonl")
            if path.is_file()
        ]
        return _recent_unique_sessions_with_recency(candidates, limit=limit)

    if source == "codex":
        candidates = []
        for path, _, session_id in _codex_rollout_candidates(_codex_storage_homes()):
            # Read the rollout's source (one line) and skip non-interactive
            # runs (exec / mcp / sub-agent / internal) that Codex itself hides.
            if not _codex_source_is_interactive(_codex_rollout_source(path)):
                continue
            candidates.append((path, session_id))
        return _recent_unique_sessions_with_recency(candidates, limit=limit)

    raise ValueError(f"Unsupported import source: {source}")


def list_recent_local_session_ids(
    source: ImportSource,
    *,
    limit: int,
) -> tuple[str, ...]:
    """List recent parent session ids for one local harness, newest first."""
    return tuple(sid for sid, _ in _recent_local_sessions_with_recency(source, limit=limit))


def _normalize_recency(recency: float) -> float:
    """Fold millisecond timestamps to seconds so harnesses compare on one scale.

    File-based harnesses use mtime (Unix seconds ~1.7e9); OpenCode reports
    ``updated`` in epoch millis (~1.7e12). Without this a millis timestamp would
    always outrank a seconds one in a cross-harness merge.
    """
    return recency / 1000.0 if recency > 1e12 else recency


class RecentLocalSessions(list[tuple[ImportSource, str]]):
    """``(source, session_id)`` pairs, plus the harnesses whose listing failed.

    A list subclass so callers (and test doubles returning a plain list) keep
    working; read the extra field with ``getattr(result, "skipped_harnesses", ())``.
    """

    skipped_harnesses: tuple[tuple[ImportSource, str], ...] = ()


def list_recent_sessions_across_harnesses(*, limit: int) -> RecentLocalSessions:
    """Return the ``limit`` most recent sessions across every harness, newest first.

    Unlike calling :func:`list_recent_local_session_ids` per harness (which would
    yield ``limit`` *each*), this merges all harnesses into one global recency
    order and keeps the top ``limit`` — so "last N" means N total. A harness with
    no history or an unavailable CLI is skipped quietly; one whose listing
    fails is skipped too and named in ``skipped_harnesses`` as ``(source,
    exception class name)`` so the caller can say so.
    """
    scored: list[tuple[float, ImportSource, str]] = []
    skipped_harnesses: list[tuple[ImportSource, str]] = []
    for source in get_args(ImportSource):
        try:
            recent = _recent_local_sessions_with_recency(source, limit=limit)
        except SessionImportNotFoundError:
            continue
        except Exception as exc:  # one harness must not hide the rest
            # One harness's broken reader (a missing optional module, a corrupt
            # index) must not hide every other harness's sessions.
            _logger.warning("Skipping %s sessions: listing them failed", source, exc_info=True)
            skipped_harnesses.append((source, type(exc).__name__))
            continue
        scored.extend((_normalize_recency(recency), source, sid) for sid, recency in recent)
    scored.sort(key=lambda entry: (entry[0], entry[2]), reverse=True)
    result = RecentLocalSessions((source, sid) for _, source, sid in scored[:limit])
    result.skipped_harnesses = tuple(skipped_harnesses)
    return result


def _claude_workspace(transcript_path: Path) -> str | None:
    """Read the first usable cwd recorded in a Claude transcript."""
    with transcript_path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            cwd_value = record.get("cwd") if isinstance(record, dict) else None
            if isinstance(cwd_value, str):
                cwd = cwd_value.strip()
                if cwd:
                    return cwd
    return None


def _claude_native_title(transcript_path: Path) -> str | None:
    """Return Claude Code's own session title, custom name over AI-generated.

    Claude appends ``custom-title`` (user rename) and ``ai-title`` (generated)
    lines to the JSONL as they change; the last of each wins. A user's rename
    beats the AI title.
    """
    custom: str | None = None
    ai: str | None = None
    try:
        with transcript_path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if "-title" not in line:  # cheap prefilter; the type is custom-title / ai-title
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                if record.get("type") == "custom-title":
                    value = record.get("customTitle")
                    if isinstance(value, str) and value.strip():
                        custom = value.strip()
                elif record.get("type") == "ai-title":
                    value = record.get("aiTitle")
                    if isinstance(value, str) and value.strip():
                        ai = value.strip()
    except OSError:
        return None
    return custom or ai


def _items_from_last_compaction(
    items: Sequence[ClaudeTranscriptItem], transcript_path: Path
) -> Sequence[ClaudeTranscriptItem]:
    """Slice ``items`` to what the agent still sees after its last compaction.

    Claude flags the continuation summary it writes after compacting its own
    context with ``is_compact_summary`` — the durable compaction boundary (see
    :mod:`omnigent.harnesses.claude_native.bridge`). The live agent resumes from
    that summary, then the recent turns the compaction kept outside it, not from
    the full transcript. Keeping those, in that order, and everything after them
    mirrors the agent's working context. Returns ``items`` unchanged when the
    transcript was never compacted.
    """
    last = None
    for index, item in enumerate(items):
        if item.is_compact_summary:
            last = index
    if last is None:
        return items
    kept = _claude_kept_record_uuids(transcript_path, _claude_record_uuid(items[last]))
    if not kept:
        return items[last:]
    by_record: dict[str, list[ClaudeTranscriptItem]] = {uid: [] for uid in kept}
    for item in items[:last]:
        group = by_record.get(_claude_record_uuid(item))
        if group is not None:
            group.append(item)
    retained = [item for uid in kept for item in by_record[uid]]
    return [items[last], *retained, *items[last + 1 :]]


def _claude_record_uuid(item: ClaudeTranscriptItem) -> str:
    """Return the uuid of the transcript record ``item`` was parsed from."""
    return item.source_id.partition(":")[0]


def _claude_kept_record_uuids(transcript_path: Path, summary_uuid: str) -> list[str]:
    """Return the records the compaction of ``summary_uuid`` kept, in its snapshot's order."""
    try:
        snapshot = _claude_preserved_snapshot(
            _claude_compaction_records(transcript_path), summary_uuid
        )
    except ValueError as exc:
        _logger.warning(
            "Claude compaction metadata is incomplete (%s); importing from its summary on", exc
        )
        return []
    if snapshot is None:
        return []
    return [uid for uid, _ in snapshot.entries if uid != summary_uuid]


def _claude_read_start(transcript_path: Path, summary_offset: int) -> int:
    """Where a budgeted read of a compacted transcript starts: its first retained turn.

    The turns a compaction kept precede its summary, and the agent resumes with them,
    so the read begins at the earliest of them; with none, at the summary.
    """
    if summary_offset == 0:
        return 0
    with transcript_path.open("rb") as handle:
        handle.seek(summary_offset)
        summary = json.loads(handle.readline())
    summary_uuid = summary.get("uuid")
    kept = (
        _claude_kept_record_uuids(transcript_path, summary_uuid)
        if isinstance(summary_uuid, str)
        else []
    )
    if not kept:
        return summary_offset
    return _first_record_offset(transcript_path, set(kept), before=summary_offset)


def _first_record_offset(transcript_path: Path, uuids: set[str], *, before: int) -> int:
    """Byte offset of the first record whose uuid is in ``uuids``, found ahead of ``before``."""
    needles = [f'"{uuid}"'.encode() for uuid in uuids]
    offset = 0
    with transcript_path.open("rb") as handle:
        for raw in handle:
            if offset >= before:
                break
            if any(needle in raw for needle in needles):
                try:
                    entry = json.loads(raw)
                except ValueError:
                    entry = None
                uuid = entry.get("uuid") if isinstance(entry, dict) else None
                if isinstance(uuid, str) and uuid in uuids:
                    return offset
            offset += len(raw)
    return before


def _claude_compaction_records(transcript_path: Path) -> dict[str, dict[str, object]]:
    """Read the transcript records a compaction snapshot can draw on.

    Most compactions name no kept turns, so unless a line mentions the metadata that
    names them, only summaries, boundaries and attachments are read. Large transcripts
    reach this path, so their turns aren't held a second time.
    """
    with transcript_path.open("rb") as transcript:
        names_kept_turns = any(
            b'"preservedMessages"' in line or b'"preservedSegment"' in line for line in transcript
        )
    if names_kept_turns:
        # ponytail: holds every record when a compaction names kept turns; read only the
        # named ones if peak memory on huge transcripts becomes a problem.
        return read_transcript_records(transcript_path, skip_undecodable=True)
    return read_transcript_records(
        transcript_path,
        skip_undecodable=True,
        keep=lambda record: (
            record.get("isCompactSummary") is True
            or record.get("type") in ("system", "attachment")
        ),
    )


def _claude_preserved_snapshot(
    records: Mapping[str, dict[str, object]], summary_uuid: str
) -> PreservedCompactionSnapshot | None:
    """Return the summary and the turns its compaction kept, or ``None`` if it names none.

    :raises ValueError: When the compaction names kept turns the transcript can't supply.
    """
    summary = records.get(summary_uuid)
    boundary = None if summary is None else compaction_summary_boundary(records, summary)
    metadata = None if boundary is None else boundary.get("compactMetadata")
    if not isinstance(metadata, dict) or not metadata.keys() & {
        "preservedMessages",
        "preservedSegment",
    }:
        return None
    return preserved_compaction_snapshot(records, summary_uuid)


def _claude_import_item_data(item: ClaudeTranscriptItem) -> dict[str, object]:
    """Return an item's data, flagging a compaction summary as meta.

    Claude writes a continuation summary after compacting its own context; a
    large transcript is trimmed to start there, so the summary would otherwise
    become the sidebar title ("This session is being continued…"). It is durable
    context replayed to the agent, not a user turn; flag it ``is_meta`` so the
    title falls through to a real user message (matching Pi's branch summaries).
    """
    data = item.data
    if item.is_compact_summary and isinstance(data, dict) and not data.get("is_meta"):
        return {**data, "is_meta": True}
    if item.agent_message_candidate and not data.get("user_authored"):
        return {**data, "is_meta": True}
    return data


def _claude_import_item(item: ClaudeTranscriptItem) -> NewConversationItem:
    """Convert one parsed transcript item to the import's item shape."""
    return NewConversationItem(
        type=item.item_type,
        response_id=item.response_id,
        data=parse_item_data(item.item_type, _claude_import_item_data(item)),
    )


_CLAUDE_COMPACTION_FALLBACK_SUMMARY = (
    "[Claude Code compaction — context was compacted in the terminal]"
)


def _claude_compaction_item(
    summary: ClaudeTranscriptItem, records: Mapping[str, dict[str, object]]
) -> NewConversationItem:
    """Carry a compaction summary as a compaction item, as a live claude-native session does.

    Its compacted context is the summary, then the turns the compaction kept outside
    it, built with the live forwarder's snapshot code, so a resumed import starts where
    the agent did. A summary with no text resumes from a fallback line instead of an
    empty turn. When the metadata names a kept turn the transcript lacks, the summary
    stays a message, so a resume replays the history instead of losing part of it.
    """
    summary_uuid = _claude_record_uuid(summary)
    try:
        snapshot = _claude_preserved_snapshot(records, summary_uuid)
    except ValueError as exc:
        _logger.warning(
            "Claude compaction metadata is incomplete (%s); importing its summary as a message",
            exc,
        )
        return _claude_import_item(summary)
    if snapshot is not None:
        entries = snapshot.entries
    else:
        message = records.get(summary_uuid, {}).get("message")
        entries = (
            [(summary_uuid, compaction_snapshot_message("user", message, message.get("content")))]
            if isinstance(message, dict)
            else []
        )
    content = summary.data.get("content")
    text = "\n".join(
        block["text"]
        for block in (content if isinstance(content, list) else [])
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    ).strip()
    head = next((entry for uid, entry in entries if uid == summary_uuid), None) if text else None
    fallback = {"type": "message", "role": "user", "content": _CLAUDE_COMPACTION_FALLBACK_SUMMARY}
    return NewConversationItem(
        type="compaction",
        response_id=summary.response_id,
        data=parse_item_data(
            "compaction",
            {
                "summary": text or _CLAUDE_COMPACTION_FALLBACK_SUMMARY,
                # Placeholder; the import route anchors it to the item stored before it.
                "last_item_id": "claude:compaction",
                "token_count": 0,
                "compacted_messages": [
                    head or fallback,
                    *(entry for uid, entry in entries if uid != summary_uuid),
                ],
            },
        ),
    )


_CLAUDE_COMPACT_SUMMARY_MARKERS = (b'"isCompactSummary":true', b'"isCompactSummary": true')


def _last_claude_compaction_offset(transcript_path: Path) -> int:
    """Byte offset of the last compaction summary record, ``0`` when none.

    The same boundary :func:`_items_from_last_compaction` finds, without a full
    parse: only lines carrying the flag are decoded.
    """
    last = 0
    offset = 0
    with transcript_path.open("rb") as handle:
        for raw in handle:
            if raw.endswith(b"\n") and any(m in raw for m in _CLAUDE_COMPACT_SUMMARY_MARKERS):
                try:
                    entry = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    entry = None
                if (
                    isinstance(entry, dict)
                    and entry.get("type") == "user"
                    and entry.get("isCompactSummary") is True
                    and entry.get("isSidechain") is not True
                    and entry.get("isMeta") is not True
                ):
                    last = offset
            offset += len(raw)
    return last


def _read_claude_head(
    transcript_path: Path, start: int
) -> tuple[list[ClaudeTranscriptItem], bool]:
    """Parse a transcript from byte ``start`` until the cap or the byte budget.

    Returns ``(items, stopped_early)``: at most ``IMPORT_MAX_ITEMS - 1`` items
    (room for the notice), and whether reading stopped with importable history
    (or unread bytes) still ahead. Parses like
    :func:`read_transcript_items_from_offset` (complete records only), but
    never past the stop.
    """
    limit = IMPORT_MAX_ITEMS - 1
    items: list[ClaudeTranscriptItem] = []
    response_id: str | None = None
    used = 0
    offset = start
    line_number = 0
    with transcript_path.open("rb") as handle:
        handle.seek(start)
        while True:
            raw = _next_budgeted_line(handle, used=used, have_items=bool(items))
            if raw is None:
                return _dedupe_compact_noop_echo(items), True
            if not raw.endswith(b"\n"):
                # End of file, or a record still being written.
                return _dedupe_compact_noop_echo(items), False
            record_offset = offset
            offset += len(raw)
            used += len(raw)
            line_number += 1
            try:
                entry = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            response_id, parsed = _transcript_items_from_entry(
                entry,
                line_number=line_number,
                record_offset=record_offset,
                agent_name="claude-native-ui",
                current_response_id=response_id,
            )
            if not parsed:
                continue
            if len(items) >= limit:
                return _dedupe_compact_noop_echo(items), True
            items.extend(parsed)
            if len(items) > limit:
                del items[limit:]
                return _dedupe_compact_noop_echo(items), True


def _load_claude_budgeted(session_id: str, transcript_path: Path, size: int) -> LocalSessionImport:
    """:func:`load_claude_session` for a transcript past the read budget.

    Trims to the last compaction the way the full read does, keeping the turns it
    retained, then keeps the first items that fit.
    """
    compacted = size > _IMPORT_COMPACT_TRIM_BYTES
    summary_offset = _last_claude_compaction_offset(transcript_path) if compacted else 0
    start = _claude_read_start(transcript_path, summary_offset) if compacted else 0
    parsed, stopped_early = _read_claude_head(transcript_path, start)
    if (
        compacted
        and start < summary_offset
        and not any(item.is_compact_summary for item in parsed)
    ):
        # The budget ended before the summary, so the read holds turns the compaction
        # discarded; the agent resumes from the summary, so read from it instead.
        parsed, stopped_early = _read_claude_head(transcript_path, summary_offset)
    source_items = _items_from_last_compaction(parsed, transcript_path) if compacted else parsed
    items = tuple(_claude_import_item(item) for item in source_items)
    if not items:
        _raise_if_unreadable_transcript(transcript_path)
        raise SessionImportEmptyError(
            f"Claude Code session {session_id!r} has no importable history"
        )
    session = LocalSessionImport(
        source="claude",
        external_session_id=session_id,
        workspace=_claude_workspace(transcript_path),
        items=items,
        native_title=_claude_native_title(transcript_path),
    )
    return _budgeted_session(session, stopped_early=stopped_early)


def load_claude_session(
    session_id: str,
    *,
    claude_home: Path | None = None,
    full_history: bool = False,
) -> LocalSessionImport:
    """Load one Claude Code parent session from its local JSONL transcript.

    With ``full_history``, nothing is trimmed and each compaction summary becomes a
    compaction item, as Codex imports keep theirs.
    """
    configured_home = os.environ.get("CLAUDE_CONFIG_DIR")
    home = claude_home or (Path(configured_home).expanduser() if configured_home else None)
    root = (home or Path.home() / ".claude") / "projects"
    transcript_path = _find_transcript(root, session_id)
    if transcript_path is None:
        raise SessionImportNotFoundError(f"Claude Code session {session_id!r} was not found")
    if transcript_path.with_suffix(RESUME_COPY_MARKER_SUFFIX).exists():
        raise SessionImportNotFoundError(
            f"Claude Code session {session_id!r} is an Omnigent resume copy"
        )
    budgeted_size = _size_over_read_budget(transcript_path)
    # A full-history import keeps every turn, so it is read whole.
    if budgeted_size is not None and not full_history:
        return _load_claude_budgeted(session_id, transcript_path, budgeted_size)

    parsed = read_transcript_items_from_offset(
        transcript_path,
        0,
        start_line=0,
        agent_name="claude-native-ui",
        legacy_agent_messages=True,
    )
    # A large transcript has almost certainly compacted; by default import only what
    # the agent would still see (from the last compaction boundary). See
    # docs/session-compaction.md.
    source_items: Sequence[ClaudeTranscriptItem] = parsed.items
    if not full_history and _exceeds_compaction_trim_size(transcript_path):
        source_items = _items_from_last_compaction(parsed.items, transcript_path)
    compacted = full_history and any(item.is_compact_summary for item in source_items)
    records = _claude_compaction_records(transcript_path) if compacted else {}
    items = [
        _claude_compaction_item(item, records)
        if compacted and item.is_compact_summary
        else _claude_import_item(item)
        for item in source_items
    ]
    capped = _items_within_import_cap(items) if full_history else items
    if not capped:
        _raise_if_unreadable_transcript(transcript_path)
        raise SessionImportEmptyError(
            f"Claude Code session {session_id!r} has no importable history"
        )
    return LocalSessionImport(
        source="claude",
        external_session_id=session_id,
        workspace=_claude_workspace(transcript_path),
        items=tuple(capped),
        native_title=_claude_native_title(transcript_path),
        trimmed=len(source_items) < len(parsed.items) or len(capped) < len(items),
    )


def _codex_message_data(payload: dict[str, object]) -> dict[str, object] | None:
    """Convert a visible Codex message payload to Omnigent message data."""
    role = payload.get("role")
    if not isinstance(role, str) or role not in {"user", "assistant"}:
        return None
    expected_type = "input_text" if role == "user" else "output_text"
    raw_content = payload.get("content")
    if not isinstance(raw_content, list):
        return None
    content: list[dict[str, object]] = []
    for block in raw_content:
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if isinstance(text, str) and text:
            content.append({"type": expected_type, "text": text})
        elif role == "user" and _str_in(block.get("type"), {"input_image", "input_file"}):
            content.append(dict(block))
    if not content:
        return None
    data: dict[str, object] = {"role": role, "content": content}
    if role == "assistant":
        data["agent"] = "codex-native-ui"
    elif _codex_internal_user_message(content):
        data["is_meta"] = True
    return data


_CODEX_INTERNAL_USER_PREFIXES = (
    "# AGENTS.md instructions for ",
    "<app-context>",
    "<collaboration_mode>",
    "<environment_context>",
    "<permissions instructions>",
    "<plugins_instructions>",
    "<skill>",
    "<skills_instructions>",
    "The following is the Codex agent history ",
    "The following is the Codex agent history added ",
)


def _codex_internal_user_message(content: list[dict[str, object]]) -> bool:
    """Identify Codex-injected user-role context that should stay hidden."""
    text = next(
        (block.get("text") for block in content if isinstance(block.get("text"), str)),
        None,
    )
    return isinstance(text, str) and text.lstrip().startswith(_CODEX_INTERNAL_USER_PREFIXES)


def _codex_tool_output(value: object) -> str | None:
    """Flatten Codex string or typed-text-block tool output."""
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return None
    text_blocks = [
        block["text"]
        for block in value
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    ]
    return "".join(text_blocks) if text_blocks else None


def _codex_response_item(
    payload: dict[str, object],
    *,
    response_id: str,
) -> NewConversationItem | None:
    """Convert one supported Codex response item to an Omnigent item."""
    item_type = payload.get("type")
    normalized_type = item_type
    data: dict[str, object] | None = None
    if item_type == "message":
        data = _codex_message_data(payload)
    elif _str_in(item_type, {"function_call", "custom_tool_call"}):
        name = payload.get("name")
        arguments = payload.get("arguments" if item_type == "function_call" else "input")
        call_id = payload.get("call_id")
        if all(isinstance(value, str) for value in (name, arguments, call_id)):
            data = {
                "agent": "codex-native-ui",
                "name": name,
                "arguments": arguments,
                "call_id": call_id,
            }
            namespace = payload.get("namespace")
            if isinstance(namespace, str) and namespace:
                data["namespace"] = namespace
            normalized_type = "function_call"
    elif _str_in(item_type, {"function_call_output", "custom_tool_call_output"}):
        call_id = payload.get("call_id")
        output = _codex_tool_output(payload.get("output"))
        if isinstance(call_id, str) and output is not None:
            data = {"call_id": call_id, "output": output}
            normalized_type = "function_call_output"
    if data is None or not isinstance(normalized_type, str):
        return None
    return NewConversationItem(
        type=normalized_type,
        response_id=response_id[:64],
        data=parse_item_data(normalized_type, data),
    )


def _find_codex_rollout_in_homes(
    homes: Sequence[Path], session_id: str
) -> tuple[Path, Path] | None:
    """Return the newest matching Codex rollout and its containing home."""
    selected: tuple[Path, Path] | None = None
    selected_mtime = 0.0
    for path, home, candidate_id in _codex_rollout_candidates(homes):
        if candidate_id != session_id:
            continue
        try:
            modified_at = path.stat().st_mtime
        except OSError:
            continue
        if selected is None or modified_at > selected_mtime:
            selected = (path, home)
            selected_mtime = modified_at
    return selected


def _codex_thread_name_from_index(home: Path, session_id: str) -> str | None:
    """Return the user's thread rename from ``session_index.jsonl``, if any.

    Renaming a Codex thread appends ``{id, thread_name, updated_at}`` here; it
    is codex's authoritative rename store and, unlike ``threads.title`` in the
    state DB, always reflects the rename. Last entry for the id wins.
    """
    index = home / "session_index.jsonl"
    name: str | None = None
    try:
        with index.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if session_id not in line:  # cheap prefilter before JSON parse
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict) and record.get("id") == session_id:
                    value = record.get("thread_name")
                    if isinstance(value, str) and value.strip():
                        name = value.strip()
    except OSError:
        return None
    return name


def _codex_native_title(
    home: Path, session_id: str, thread_row: dict[str, object] | None = None
) -> str | None:
    """Return the user's custom Codex thread title, or None if auto-derived.

    A rename lands in ``session_index.jsonl`` (``thread_name``) — the reliable
    source — so check that first. As a fallback, the thread store's
    ``threads.title`` holds the raw first user message until renamed, so only a
    title that diverges from ``first_user_message`` is a real custom name;
    otherwise the first-message synthesis is better.
    """
    indexed = _codex_thread_name_from_index(home, session_id)
    if indexed:
        return indexed
    if thread_row is None:
        return None
    title = str(thread_row.get("title") or "").strip()
    first_message = str(thread_row.get("first_user_message") or "").strip()
    return title if title and title != first_message else None


def _codex_compacted_baseline_items(payload: dict[str, object]) -> list[NewConversationItem]:
    """Convert a Codex ``compacted`` record's replacement_history into items.

    Codex appends ``{type: "compacted", payload: {replacement_history: [...]}}``
    after compacting; ``replacement_history`` is the post-compaction context
    baseline it resumes from (the summary plus any retained messages), each entry
    response-item shaped. Unsupported entries (e.g. reasoning) parse to ``None``
    and are skipped, mirroring the ordinary response-item path.
    """
    history = payload.get("replacement_history")
    if not isinstance(history, list):
        return []
    baseline: list[NewConversationItem] = []
    for entry in history:
        if not isinstance(entry, dict):
            continue
        item = _codex_response_item(entry, response_id="codex:compaction")
        if item is not None:
            baseline.append(item)
    return baseline


def _codex_has_visible_history(items: Sequence[NewConversationItem]) -> bool:
    """Whether a Codex session has anything beyond its injected context.

    Codex records hidden context (AGENTS.md, environment) as user messages
    before the first prompt, so a session closed without one holds only those
    and would import as a blank session. A compaction baseline counts as
    history even when its summary is hidden.
    """
    return any(
        item.response_id == "codex:compaction"
        or not (isinstance(item.data, MessageData) and item.data.is_meta)
        for item in items
    )


def _scan_codex_rollout(rollout_path: Path) -> tuple[int, str, str | None]:
    """Where a budgeted Codex read starts, without a full parse.

    Returns ``(offset, turn_id, workspace)``: the byte offset of the last
    ``compacted`` record with a usable baseline (``0`` when none), the turn id
    in effect there, and the last ``session_meta`` cwd — what the full read in
    :func:`load_codex_session` ends up with. Only lines naming one of those
    record types are decoded.
    """
    offset = 0
    last = 0
    turn_id = "history"
    turn_at_last = turn_id
    workspace: str | None = None
    with rollout_path.open("rb") as handle:
        for raw in handle:
            record_offset = offset
            offset += len(raw)
            if (
                b'"compacted"' not in raw
                and b'"turn_context"' not in raw
                and b'"session_meta"' not in raw
            ):
                continue
            try:
                record = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
                continue
            payload = record["payload"]
            kind = record.get("type")
            if kind == "session_meta":
                cwd = payload.get("cwd")
                if isinstance(cwd, str) and cwd.strip():
                    workspace = cwd.strip()
            elif kind == "turn_context":
                candidate = payload.get("turn_id")
                if isinstance(candidate, str) and candidate:
                    turn_id = candidate
            elif kind == "compacted" and _codex_compacted_baseline_items(payload):
                last = record_offset
                turn_at_last = turn_id
    return last, turn_at_last, workspace


def _read_codex_head(
    rollout_path: Path, start: int, *, turn_id: str, trim_at_compaction: bool
) -> tuple[list[NewConversationItem], bool, str | None, int]:
    """Parse a rollout from byte ``start`` until the cap or the byte budget.

    Returns ``(items, stopped_early, workspace, resume)`` with the record handling of
    :func:`load_codex_session`: at most ``IMPORT_MAX_ITEMS - 1`` items (room
    for the notice), whether reading stopped with importable history (or
    unread bytes) still ahead, the last ``session_meta`` cwd read, and the byte
    offset ``resume`` where history not in ``items`` starts.
    """
    limit = IMPORT_MAX_ITEMS - 1
    items: list[NewConversationItem] = []
    workspace: str | None = None
    used = 0
    with rollout_path.open("rb") as handle:
        handle.seek(start)
        while True:
            raw = _next_budgeted_line(handle, used=used, have_items=bool(items))
            if raw is None:
                return items, True, workspace, start + used
            if not raw:
                return items, False, workspace, start + used
            used += len(raw)
            try:
                record = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
                continue
            payload = record["payload"]
            kind = record.get("type")
            if kind == "session_meta":
                cwd = payload.get("cwd")
                if isinstance(cwd, str) and cwd.strip():
                    workspace = cwd.strip()
            elif kind == "turn_context":
                candidate = payload.get("turn_id")
                if isinstance(candidate, str) and candidate:
                    turn_id = candidate
            elif kind == "compacted":
                compaction = _codex_compaction_item(payload)
                if compaction is not None:
                    if trim_at_compaction:
                        items = [compaction]
                    else:
                        items.append(compaction)
            elif kind == "response_item":
                item = _codex_response_item(payload, response_id=f"codex:{turn_id}")
                if item is None:
                    continue
                if len(items) >= limit:
                    # The line past the cap is not kept, so a remainder check resumes at it.
                    return items, True, workspace, start + used - len(raw)
                items.append(item)


def _codex_remainder_has_visible_history(rollout_path: Path, offset: int) -> bool:
    """Whether the rollout from byte ``offset`` on holds visible history, keeping no items.

    Only response items and compactions can be visible, so other records are not parsed.
    """
    with rollout_path.open("rb") as handle:
        handle.seek(offset)
        for raw in handle:
            if b'"response_item"' not in raw and b'"compacted"' not in raw:
                continue
            items, _ = _codex_items_from_lines(
                [raw.decode("utf-8", errors="replace")], trim_at_compaction=False
            )
            if _codex_has_visible_history(items):
                return True
    return False


def _load_codex_budgeted(
    session_id: str, home: Path, rollout_path: Path, scan: tuple[int, str, str | None]
) -> LocalSessionImport:
    """:func:`load_codex_session` for a rollout past the read budget.

    Such a rollout cannot import whole, so it starts at the last compaction
    boundary, as a thread past the import caps does, then keeps the first items
    that fit. ``scan`` is :func:`_scan_codex_rollout`'s result for ``rollout_path``.
    """
    start, turn_id, scanned_workspace = scan
    items, stopped_early, read_workspace, resume = _read_codex_head(
        rollout_path, start, turn_id=turn_id, trim_at_compaction=True
    )
    # Hidden context can use up the budget before the first prompt, so the unread rest decides.
    if not _codex_has_visible_history(items) and not (
        stopped_early and _codex_remainder_has_visible_history(rollout_path, resume)
    ):
        _raise_if_unreadable_transcript(rollout_path)
        raise SessionImportEmptyError(f"Codex session {session_id!r} has no importable history")
    session = LocalSessionImport(
        source="codex",
        external_session_id=session_id,
        workspace=scanned_workspace or read_workspace,
        items=tuple(items),
        native_title=_codex_native_title(home, session_id),
    )
    return _budgeted_session(session, stopped_early=stopped_early)


def _codex_state_db_version(path: Path) -> int:
    match = re.search(r"state_(\d+)\.sqlite$", path.name)
    return int(match.group(1)) if match else -1


def _codex_thread_row(home: Path, thread_id: str) -> dict[str, object] | None:
    """Thread row from the newest ``state_<n>.sqlite``; its columns vary by Codex version.

    Older stores answer only for a thread the newer, readable ones lack, such as one
    recorded before a store upgrade. An unreadable store yields no row instead.
    """
    try:
        # Lazy import: some Python builds lack ``_sqlite3``; without it the
        # rollout is found by filename.
        import sqlite3
    except ImportError:
        return None
    dbs = sorted(home.glob("state_*.sqlite"), key=_codex_state_db_version, reverse=True)
    for db in dbs:
        try:
            # as_uri() percent-encodes path characters such as ? and # that a raw URI misparses.
            con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
            try:
                con.row_factory = sqlite3.Row
                row = con.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
            finally:
                con.close()
        except sqlite3.Error as exc:
            _logger.warning("Codex thread store %s could not be read: %s", db, exc)
            return None
        if row is not None:
            return dict(row)
    return None


def _codex_recorded_rollout(home: Path, thread_row: dict[str, object] | None) -> Path | None:
    """Return the rollout the thread store names, if it is a file under this home's rollouts.

    Both sides are resolved, as Codex checks a shared rollout, so a symlinked
    ``sessions/`` root is followed.
    """
    recorded = thread_row.get("rollout_path") if thread_row else None
    if not isinstance(recorded, str) or not recorded.strip():
        return None
    path = (home / Path(recorded.strip()).expanduser()).resolve()
    roots = ((home / "sessions").resolve(), (home / "archived_sessions").resolve())
    if not any(root in path.parents for root in roots):
        return None
    return path if path.suffix == ".jsonl" and path.is_file() else None


def _codex_thread_location(
    homes: Sequence[Path], thread_id: str
) -> tuple[Path, Path, dict[str, object] | None] | None:
    """A thread's current rollout, its home, and its thread-store row.

     a revert starts a new rollout
     (``rollout-<ts>-<thread>_<rollout>.jsonl``) and can leave the old one newer
     by mtime, so the thread store's ``rollout_path`` wins over a filename match
    . Across homes the newest rollout wins.
    """
    selected: tuple[Path, Path, dict[str, object] | None] | None = None
    selected_mtime = 0.0
    for home in homes:
        thread_row = _codex_thread_row(home, thread_id)
        rollout_path = _codex_recorded_rollout(home, thread_row)
        if rollout_path is None:
            located = _find_codex_rollout_in_homes((home,), thread_id)
            rollout_path = located[0] if located is not None else None
        if rollout_path is None:
            continue
        try:
            modified_at = rollout_path.stat().st_mtime
        except OSError:
            continue
        if selected is None or modified_at > selected_mtime:
            selected = (rollout_path, home, thread_row)
            selected_mtime = modified_at
    return selected


def _codex_thread_archived(
    home: Path, thread_row: dict[str, object] | None, rollout_path: Path
) -> bool:
    """Whether Codex archived the thread: ``threads.archived`` or an archived_sessions/ rollout."""
    if thread_row is not None and thread_row.get("archived"):
        return True
    return (home / "archived_sessions").resolve() in rollout_path.resolve().parents


def _codex_record_ordinal(record: dict[str, object], position: int) -> int:
    """A record's ``ordinal``; rollouts written before ordinals fall back to the line position."""
    ordinal = record.get("ordinal")
    if isinstance(ordinal, int) and not isinstance(ordinal, bool):
        return ordinal
    return position


def _codex_compaction_item(payload: dict[str, object]) -> NewConversationItem | None:
    """A ``compacted`` record as a compaction item, the shape a live session stores.

    ``replacement_history`` is the context Codex resumes from. Every entry is kept as
    Codex wrote it, including the opaque reasoning and compaction entries a cold
    resume replays. ``None`` when the record has no entries.
    """
    history = payload.get("replacement_history")
    if not isinstance(history, list):
        return None
    messages = [entry for entry in history if isinstance(entry, dict)]
    if not messages:
        return None
    summary = payload.get("message")
    data: dict[str, object] = {
        "summary": summary.strip()
        if isinstance(summary, str) and summary.strip()
        else _CODEX_COMPACTION_FALLBACK_SUMMARY,
        "last_item_id": _CODEX_COMPACTION_PLACEHOLDER_ITEM_ID,
        "token_count": 0,
        "compacted_messages": messages,
    }
    window_id = payload.get("window_id")
    if isinstance(window_id, (int, str)) and not isinstance(window_id, bool):
        data["window_id"] = window_id
    return NewConversationItem(
        type="compaction", response_id="codex:compaction", data=parse_item_data("compaction", data)
    )


def _codex_native_bridge_dirs() -> tuple[Path, ...]:
    """Return real bridge directories under the producer's bridge root."""
    root = bridge_root()
    try:
        entries = tuple(root.iterdir())
    except OSError:
        return ()
    bridge_dirs: list[Path] = []
    for entry in entries:
        try:
            if entry.is_dir() and not entry.is_symlink():
                bridge_dirs.append(entry)
        except OSError:
            continue
    return tuple(bridge_dirs)


def _codex_native_thread_ids(omnigent_session_id: str) -> frozenset[str]:
    """Return the Codex thread ids that native bridges record for an Omnigent session id.

    The web UI shows Omnigent's session id, which "Session by ID" import also accepts.
    """
    thread_ids: set[str] = set()
    for bridge_dir in _codex_native_bridge_dirs():
        try:
            state = read_bridge_state(bridge_dir)
        except (ValueError, RecursionError):
            # The JSON decoder rejects oversized integers and deep nesting this way.
            continue
        if state is not None and state.session_id == omnigent_session_id:
            thread_ids.add(state.thread_id)
    return frozenset(thread_ids)


def _raise_if_unreadable_transcript(path: Path) -> None:
    """Raise the decode error when every non-blank line of a transcript fails to decode.

    A loader calls this only after it found no history, so a readable session costs
    one line: the scan stops at the first line that decodes. The error reaches the
    host as a malformed-record read failure instead of a skipped empty session.
    """
    error: json.JSONDecodeError | None = None
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                json.loads(line)
            except json.JSONDecodeError as exc:
                error = exc
                continue
            return
    if error is not None:
        raise error


def _first_codex_record(lines: Iterable[str]) -> tuple[str, dict[str, object]] | None:
    """The first line that decodes to a JSON object, with its record; others are skipped."""
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            return line, record
    return None


def _codex_rollout_meta(path: Path) -> dict[str, object] | None:
    """Return a Codex rollout's ``session_meta`` payload, if present.

    ``session_meta`` is the first record in a rollout, so the read stops at the
    first record that decodes. ``None`` when the file is unreadable or does not
    start with one.
    """
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            found = _first_codex_record(handle)
    except OSError:
        return None
    if found is None or found[1].get("type") != "session_meta":
        return None
    payload = found[1].get("payload")
    return payload if isinstance(payload, dict) else None


def _codex_history_base(meta: dict[str, object] | None) -> tuple[str, int] | None:
    """``(base rollout id, exclusive end ordinal)`` from ``session_meta.history_base``."""
    base = meta.get("history_base") if meta else None
    if not isinstance(base, dict):
        return None
    base_id = base.get("thread_id")
    end = base.get("end_ordinal_exclusive")
    if not isinstance(base_id, str) or isinstance(end, bool) or not isinstance(end, int):
        return None
    return (base_id, end) if end > 0 else None


def _find_codex_rollout_by_rollout_id(homes: Sequence[Path], rollout_id: str) -> Path | None:
    """A fork base's newest rollout from the first home, in order, that holds it."""
    for home in homes:
        selected: Path | None = None
        selected_mtime = 0.0
        for path in _codex_rollout_paths(home):
            ids = _codex_rollout_ids(path)
            if ids is None or ids[1] != rollout_id:
                continue
            try:
                modified_at = path.stat().st_mtime
            except OSError:
                continue
            if selected is None or modified_at > selected_mtime:
                selected, selected_mtime = path, modified_at
        if selected is not None:
            return selected
    return None


def _codex_inherited_lines(
    homes: Sequence[Path], meta: dict[str, object], *, seen: set[str]
) -> Iterator[str]:
    """The rollout lines a forked or reverted rollout inherits, oldest first.

    A forked or reverted rollout holds only its ``session_meta`` plus its new turns;
    the rest is the base rollout's records before ``history_base.end_ordinal_exclusive``.
    ``history_base.thread_id`` names the base *rollout*: the id a rollout filename ends
    with. Bases are looked up in ``homes`` in order, the fork's own home first; ``seen``
    (rollout ids) stops cycles, and each cutoff is capped by its descendant's. Yields
    raw lines, so a long inherited history is never held whole.
    """
    # (base rollout, cutoff, ordinal of its first record), nearest base first.
    lineage: list[tuple[Path, int, int]] = []
    base = _codex_history_base(meta)
    while base is not None and base[0] not in seen:
        base_id, end = base
        seen.add(base_id)
        path = _find_codex_rollout_by_rollout_id(homes, base_id)
        if path is None:
            break
        base = _codex_history_base(_codex_rollout_meta(path))
        # A fork numbers its own records from its cutoff, which a legacy line position omits.
        first_ordinal = base[1] if base is not None else 0
        lineage.append((path, min(end, lineage[-1][1]) if lineage else end, first_ordinal))
    for path, end, first_ordinal in reversed(lineage):
        position = first_ordinal
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
                    continue
                # Paginated rollouts append records in ordinal order.
                if _codex_record_ordinal(record, position) >= end:
                    break
                yield line
                position += 1


def _codex_items_from_lines(
    lines: Iterable[str], *, trim_at_compaction: bool
) -> tuple[list[NewConversationItem], str | None]:
    """Rollout lines to items, with the last ``session_meta`` cwd.

    Each usable ``compacted`` record becomes a compaction item. Past the size
    threshold the import restarts at each one, so it matches what the agent
    resumes with and drops the records it no longer sees. See
    docs/session-compaction.md.
    """
    workspace: str | None = None
    turn_id = "history"
    items: list[NewConversationItem] = []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
            continue
        payload = record["payload"]
        kind = record.get("type")
        if kind == "session_meta":
            cwd = payload.get("cwd")
            if isinstance(cwd, str) and cwd.strip():
                workspace = cwd.strip()
        elif kind == "turn_context":
            candidate = payload.get("turn_id")
            if isinstance(candidate, str) and candidate:
                turn_id = candidate
        elif kind == "compacted":
            compaction = _codex_compaction_item(payload)
            if compaction is not None:
                items = [compaction] if trim_at_compaction else [*items, compaction]
        elif kind == "response_item":
            item = _codex_response_item(payload, response_id=f"codex:{turn_id}")
            if item is not None:
                items.append(item)
    return items, workspace


def _codex_import_title(
    home: Path,
    thread_id: str,
    thread_row: dict[str, object] | None,
    items: Sequence[NewConversationItem],
) -> str | None:
    """The thread's custom title, or its thread-store title when no visible prompt was imported.

    a thread trimmed to its last
    compaction can hold no user message to name it.
    """
    custom = _codex_native_title(home, thread_id, thread_row)
    if custom or thread_row is None:
        return custom
    if any(
        isinstance(item.data, MessageData) and item.data.role == "user" and not item.data.is_meta
        for item in items
    ):
        return None
    title = thread_row.get("title")
    if not isinstance(title, str):
        return None
    return synthesize_conversation_title([{"type": "input_text", "text": title}])


def _codex_located_thread(
    homes: Sequence[Path], session_id: str, *, explicit_home: bool
) -> tuple[str, Path, Path, dict[str, object] | None] | None:
    """``(thread_id, rollout, home, thread_row)`` for a Codex thread id or a native Omnigent id.

     the web UI shows Omnigent's session
     id; a codex-native bridge records which thread serves it
    .
    """
    located = _codex_thread_location(homes, session_id)
    if located is not None:
        return (session_id, *located)
    if explicit_home:
        return None
    selected: tuple[str, Path, Path, dict[str, object] | None] | None = None
    selected_mtime = 0.0
    for thread_id in sorted(_codex_native_thread_ids(session_id)):
        location = _codex_thread_location(homes, thread_id)
        if location is None:
            continue
        try:
            modified_at = location[0].stat().st_mtime
        except OSError:
            continue
        if selected is None or modified_at > selected_mtime:
            selected = (thread_id, *location)
            selected_mtime = modified_at
    return selected


# Session JSON the server reassembles for one import, less room for its fields besides items.
_MAX_IMPORT_ITEMS_JSON_CHARS = IMPORT_SESSION_MAX_REASSEMBLED_CHARS - 64 * 1024


def _import_items_json_chars(items: Sequence[NewConversationItem]) -> int:
    """Length of the items' JSON array as sent, without building the whole string."""
    sizes = [len(json.dumps(import_item_payload(item))) for item in items]
    return 2 + sum(sizes) + 2 * max(len(sizes) - 1, 0)


def _items_within_import_cap(
    items: list[NewConversationItem],
) -> list[NewConversationItem]:
    """Trim an import too large to send whole to its last compaction onward.

    Within ``MAX_IMPORT_ITEMS`` items and the server's session-size cap, the whole history
    imports. Past either, keep the last compaction item and everything after it.
    Without a compaction, nothing is trimmed.
    """
    if (
        len(items) <= MAX_IMPORT_ITEMS
        and _import_items_json_chars(items) <= _MAX_IMPORT_ITEMS_JSON_CHARS
    ):
        return items
    trimmed = from_last_compaction(items)
    return items if trimmed is None else list(trimmed)


def load_codex_session(
    session_id: str,
    *,
    codex_home: Path | None = None,
) -> LocalSessionImport:
    """Load one Codex thread by thread id, or by the Omnigent id of a native session.

    reads the rollout the thread store
    names plus the history it inherits through ``history_base``; each
    ``compacted`` record becomes a compaction item.
    """
    homes = _codex_storage_homes(codex_home)
    located = _codex_located_thread(homes, session_id, explicit_home=codex_home is not None)
    if located is None:
        raise SessionImportNotFoundError(f"Codex session {session_id!r} was not found")
    thread_id, rollout_path, home, thread_row = located
    archived = _codex_thread_archived(home, thread_row, rollout_path)
    budgeted_size = _size_over_read_budget(rollout_path)
    if budgeted_size is not None:
        scan = _scan_codex_rollout(rollout_path)
        # A compaction baseline stands in for inherited history. A fork without one takes
        # the full read below, which keeps that history; the full read is not byte-budgeted.
        if scan[0] > 0 or _codex_history_base(_codex_rollout_meta(rollout_path)) is None:
            session = _load_codex_budgeted(thread_id, home, rollout_path, scan)
            return dataclasses.replace(
                session,
                archived=archived,
                native_title=_codex_import_title(home, thread_id, thread_row, session.items),
            )

    with rollout_path.open(encoding="utf-8", errors="replace") as handle:
        # A blank or corrupt leading line must not hide the metadata that names the base;
        # the lines before the metadata are not kept, since they hold no history.
        head = _first_codex_record(handle)
        meta: dict[str, object] = {}
        if head is not None and head[1].get("type") == "session_meta":
            payload = head[1].get("payload")
            meta = payload if isinstance(payload, dict) else {}
        own_ids = _codex_rollout_ids(rollout_path)
        own_rollout_id = own_ids[1] if own_ids is not None else thread_id
        inherited_lines = _codex_inherited_lines(
            _unique_paths((home, *homes)), meta, seen={own_rollout_id}
        )
        own_lines = chain([head[0]] if head is not None else [], handle)
        items, workspace = _codex_items_from_lines(
            chain(inherited_lines, own_lines), trim_at_compaction=False
        )
    capped = _items_within_import_cap(items)
    if not _codex_has_visible_history(capped):
        _raise_if_unreadable_transcript(rollout_path)
        raise SessionImportEmptyError(f"Codex session {session_id!r} has no importable history")
    return LocalSessionImport(
        source="codex",
        external_session_id=thread_id,
        workspace=workspace,
        items=tuple(capped),
        native_title=_codex_import_title(home, thread_id, thread_row, capped),
        archived=archived,
        trimmed=len(capped) < len(items),
    )


def _qwen_message_data(record: dict[str, object]) -> dict[str, object] | None:
    """Convert one visible Qwen recording row to Omnigent message data."""
    # Qwen records assistant events as type="assistant" while message.role is "model".
    record_type = record.get("type")
    if record_type == "user":
        role = "user"
        content_type = "input_text"
    elif record_type == "assistant":
        role = "assistant"
        content_type = "output_text"
    else:
        return None
    message = record.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("parts"), list):
        return None
    content = [
        {"type": content_type, "text": part["text"]}
        for part in message["parts"]
        if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"]
    ]
    if not content:
        return None
    data: dict[str, object] = {"role": role, "content": content}
    if role == "assistant":
        data["agent"] = "qwen-native-ui"
    return data


def _qwen_imports_line(raw: bytes) -> bool:
    """Whether a raw Qwen transcript line is a record that can produce a history item."""
    try:
        record = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return False
    return isinstance(record, dict) and _qwen_message_data(record) is not None


def _qwen_records(lines: Iterable[str]) -> list[dict[str, object]]:
    """The JSON object lines of a Qwen transcript; undecodable lines are skipped."""
    records: list[dict[str, object]] = []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _qwen_active_branch(records: list[dict[str, object]]) -> list[dict[str, object]]:
    """Return Qwen records on the current leaf's root-to-leaf path."""
    linked = [record for record in records if isinstance(record.get("uuid"), str)]
    if not linked or all("parentUuid" not in record for record in linked):
        return records
    by_id = {record["uuid"]: record for record in linked}
    if len(by_id) != len(linked):
        return []

    branch: list[dict[str, object]] = []
    current = linked[-1]
    seen: set[str] = set()
    while True:
        record_id = current["uuid"]
        if not isinstance(record_id, str) or record_id in seen:
            return []
        seen.add(record_id)
        branch.append(current)
        parent_id = current.get("parentUuid")
        if parent_id is None:
            branch.reverse()
            return branch
        if not isinstance(parent_id, str) or parent_id not in by_id:
            return []
        current = by_id[parent_id]


def load_qwen_session(
    session_id: str,
    *,
    qwen_home: Path | None = None,
) -> LocalSessionImport:
    """Load one Qwen Code session from its project chat recording."""
    configured_home = os.environ.get("QWEN_HOME")
    home = qwen_home or (Path(configured_home).expanduser() if configured_home else None)
    root = (home or Path.home() / ".qwen") / "projects"
    qualified = ":" in session_id
    matches = [
        path
        for path in root.glob("*/chats/*.jsonl")
        if path.is_file()
        and (_qwen_session_locator(path) == session_id if qualified else path.stem == session_id)
    ]
    if not matches:
        raise SessionImportNotFoundError(f"Qwen Code session {session_id!r} was not found")
    if len(matches) > 1:
        choices = ", ".join(sorted(_qwen_session_locator(path) for path in matches))
        raise SessionImportNotFoundError(
            f"Qwen Code session {session_id!r} is ambiguous; use one of: {choices}"
        )
    transcript_path = matches[0]

    lines, stopped_early = _read_transcript_lines(transcript_path, first_record=_qwen_imports_line)
    # The active branch ends at the transcript's last record, which a budgeted read may not
    # reach, so the branch comes from the whole transcript. The budget keeps the part of it
    # that the read covered; a branch that starts past the budget keeps its first record with
    # history, as the Pi loader does.
    covered_count = len(_qwen_records(lines)) if stopped_early else 0
    if stopped_early:
        lines = _read_transcript_lines(transcript_path, budgeted=False)[0]
    records = _qwen_records(lines)
    position = {id(record): index for index, record in enumerate(records)}

    workspace: str | None = None
    history: list[tuple[int, dict[str, object], dict[str, object]]] = []
    for record_number, record in enumerate(_qwen_active_branch(records), start=1):
        if workspace is None:
            cwd = record.get("cwd")
            if isinstance(cwd, str) and cwd.strip():
                workspace = cwd.strip()
        data = _qwen_message_data(record)
        if data is not None:
            history.append((record_number, record, data))
    kept = history
    if stopped_early:
        kept = [entry for entry in history if position[id(entry[1])] < covered_count]
        kept = kept or history[:1]
    items: list[NewConversationItem] = []
    for record_number, record, data in kept:
        record_id = record.get("uuid")
        response_id = (
            f"qwen:{record_id}"
            if isinstance(record_id, str) and record_id
            else f"qwen:{record_number}"
        )
        items.append(
            NewConversationItem(
                type="message",
                response_id=_bounded_response_id(response_id),
                data=parse_item_data("message", data),
            )
        )
    if not items:
        _raise_if_unreadable_transcript(transcript_path)
        raise SessionImportEmptyError(
            f"Qwen Code session {session_id!r} has no importable history"
        )
    session = LocalSessionImport(
        source="qwen",
        external_session_id=_qwen_session_locator(transcript_path),
        workspace=workspace,
        items=tuple(items),
    )
    return _budgeted_session(session, stopped_early=stopped_early and len(kept) < len(history))


def _kiro_imports_line(raw: bytes) -> bool:
    """Whether a raw Kiro transcript line parses to a message that becomes an item."""
    return parse_kiro_jsonl_line(raw.decode("utf-8", errors="replace")) is not None


def load_kiro_session(
    session_id: str,
    *,
    kiro_home: Path | None = None,
) -> LocalSessionImport:
    """Load one Kiro CLI session from its metadata and JSONL transcript."""
    root = kiro_cli_sessions_dir(kiro_home)
    transcript_path = next(
        (path for path in root.glob("*.jsonl") if path.is_file() and path.stem == session_id),
        None,
    )
    if transcript_path is None:
        raise SessionImportNotFoundError(f"Kiro session {session_id!r} was not found")
    metadata_path = transcript_path.with_suffix(".json")
    if not metadata_path.is_file():
        raise SessionImportNotFoundError(f"Kiro session {session_id!r} was not found")
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError) as exc:
        raise SessionImportNotFoundError(
            f"Kiro session {session_id!r} has unreadable metadata"
        ) from exc
    workspace_value = metadata.get("cwd") if isinstance(metadata, dict) else None
    workspace = workspace_value.strip() if isinstance(workspace_value, str) else None
    try:
        lines, stopped_early = _read_transcript_lines(
            transcript_path, first_record=_kiro_imports_line
        )
        messages = [
            message for line in lines if (message := parse_kiro_jsonl_line(line)) is not None
        ]
    except OSError as exc:
        raise SessionImportNotFoundError(
            f"Kiro session {session_id!r} has an unreadable transcript"
        ) from exc
    items = tuple(
        NewConversationItem(
            type="message",
            response_id=_bounded_response_id(f"kiro:{message.message_id}"),
            data=parse_item_data(
                "message",
                {
                    "role": message.role,
                    **({"agent": "kiro-native-ui"} if message.role == "assistant" else {}),
                    "content": [
                        {
                            "type": "output_text" if message.role == "assistant" else "input_text",
                            "text": message.text,
                        }
                    ],
                },
            ),
        )
        for message in messages
    )
    if not items:
        _raise_if_unreadable_transcript(transcript_path)
        raise SessionImportEmptyError(f"Kiro session {session_id!r} has no importable history")
    session = LocalSessionImport(
        source="kiro",
        external_session_id=session_id,
        workspace=workspace or None,
        items=items,
    )
    return _budgeted_session(session, stopped_early=stopped_early)


def _pi_text(content: object) -> str:
    """Flatten Pi string or typed-text content."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        block["text"]
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    )


def _pi_message_content(content: object, *, role: str) -> list[dict[str, object]]:
    """Map Pi text and user-image blocks without changing their order."""
    content_type = "input_text" if role == "user" else "output_text"
    if isinstance(content, str):
        return [{"type": content_type, "text": content}] if content else []
    if not isinstance(content, list):
        return []
    normalized: list[dict[str, object]] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if block.get("type") == "text" and isinstance(text, str) and text:
            normalized.append({"type": content_type, "text": text})
            continue
        data = block.get("data")
        mime_type = block.get("mimeType")
        if (
            role == "user"
            and block.get("type") == "image"
            and isinstance(data, str)
            and data
            and isinstance(mime_type, str)
            and mime_type.startswith("image/")
        ):
            normalized.append(
                {"type": "input_image", "image_url": f"data:{mime_type};base64,{data}"}
            )
    return normalized


def _pi_entries(records: list[dict[str, object]]) -> list[dict[str, object]]:
    """A Pi transcript's entries in file order; legacy (version < 2) transcripts get ids."""
    header = next((record for record in records if record.get("type") == "session"), {})
    version = header.get("version")
    if not isinstance(version, int) or version < 2:
        legacy_parent_id: str | None = None
        migrated: list[dict[str, object]] = []
        for index, record in enumerate(records):
            if record.get("type") == "session":
                migrated.append(record)
                continue
            entry = dict(record)
            legacy_entry_id = f"legacy-{index}"
            entry["id"] = legacy_entry_id
            entry["parentId"] = legacy_parent_id
            if entry.get("type") == "compaction":
                kept_index = entry.get("firstKeptEntryIndex")
                if type(kept_index) is int and 0 < kept_index <= index:
                    entry["firstKeptEntryId"] = f"legacy-{kept_index}"
            migrated.append(entry)
            legacy_parent_id = legacy_entry_id
        records = migrated
    return [
        record
        for record in records
        if record.get("type") != "session" and isinstance(record.get("id"), str)
    ]


def _pi_active_branch(records: list[dict[str, object]]) -> list[dict[str, object]]:
    """Return Pi entries on the current leaf's root-to-leaf path."""
    entries = _pi_entries(records)
    if not entries:
        return []
    if all("parentId" not in entry for entry in entries):
        return entries
    by_id = {entry["id"]: entry for entry in entries}
    if len(by_id) != len(entries):
        return []
    branch: list[dict[str, object]] = []
    current = entries[-1]
    seen: set[str] = set()
    while True:
        entry_id = current["id"]
        if not isinstance(entry_id, str) or entry_id in seen:
            return []
        seen.add(entry_id)
        branch.append(current)
        parent_id = current.get("parentId")
        if parent_id is None:
            branch.reverse()
            return branch
        if not isinstance(parent_id, str) or parent_id not in by_id:
            return []
        current = by_id[parent_id]


def _pi_message_items(
    record: dict[str, object], *, text_only: bool = False
) -> tuple[NewConversationItem, ...]:
    """Convert one Pi message entry to visible Omnigent items."""
    if record.get("type") == "branch_summary":
        summary = record.get("summary")
        if not isinstance(summary, str) or not summary:
            return ()
        entry_id = record.get("id")
        response_id = f"pi:{entry_id}" if isinstance(entry_id, str) else "pi:history"
        return (
            NewConversationItem(
                type="message",
                response_id=_bounded_response_id(response_id),
                data=parse_item_data(
                    "message",
                    {
                        "role": "user",
                        "is_meta": True,
                        "content": [
                            {
                                "type": "input_text",
                                "text": (
                                    "The following is a summary of a branch that this "
                                    "conversation came back from:\n\n<summary>\n"
                                    f"{summary}\n</summary>"
                                ),
                            }
                        ],
                    },
                ),
            ),
        )
    message = record.get("message")
    if record.get("type") != "message" or not isinstance(message, dict):
        return ()
    entry_id = record.get("id")
    response_id = f"pi:{entry_id}" if isinstance(entry_id, str) else "pi:history"
    role = message.get("role")
    if role == "toolResult":
        call_id = message.get("toolCallId")
        if not isinstance(call_id, str) or not call_id:
            return ()
        return (
            NewConversationItem(
                type="function_call_output",
                response_id=_bounded_response_id(response_id),
                data=parse_item_data(
                    "function_call_output",
                    {"call_id": call_id, "output": _pi_text(message.get("content"))},
                ),
            ),
        )
    if not isinstance(role, str) or role not in {"user", "assistant"}:
        return ()

    items: list[NewConversationItem] = []
    content = message.get("content")
    if role == "user":
        normalized = _pi_message_content(_pi_text(content) if text_only else content, role=role)
        if not normalized:
            return ()
        items.append(
            NewConversationItem(
                type="message",
                response_id=_bounded_response_id(response_id),
                data=parse_item_data(
                    "message",
                    {"role": "user", "content": normalized},
                ),
            )
        )
        return tuple(items)

    interrupted = message.get("stopReason") == "aborted"

    def append_assistant_text(blocks: list[dict[str, object]]) -> None:
        if not blocks:
            return
        data: dict[str, object] = {
            "role": "assistant",
            "agent": "pi-native-ui",
            "content": blocks,
        }
        if interrupted:
            data["interrupted"] = True
        items.append(
            NewConversationItem(
                type="message",
                response_id=_bounded_response_id(response_id),
                data=parse_item_data("message", data),
            )
        )

    if isinstance(content, str):
        append_assistant_text(_pi_message_content(content, role="assistant"))
    elif isinstance(content, list):
        pending_text: list[dict[str, object]] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                pending_text.extend(_pi_message_content([block], role="assistant"))
                continue
            if block.get("type") != "toolCall":
                continue
            append_assistant_text(pending_text)
            pending_text = []
            call_id = block.get("id")
            name = block.get("name")
            if (
                not isinstance(call_id, str)
                or not call_id
                or not isinstance(name, str)
                or not name
            ):
                continue
            arguments = block.get("arguments")
            serialized_arguments = (
                arguments
                if isinstance(arguments, str)
                else json.dumps(arguments if arguments is not None else {}, separators=(",", ":"))
            )
            # Only message items support interrupted state; retain aborted-turn tool calls.
            items.append(
                NewConversationItem(
                    type="function_call",
                    response_id=_bounded_response_id(response_id),
                    data=parse_item_data(
                        "function_call",
                        {
                            "agent": "pi-native-ui",
                            "name": name,
                            "arguments": serialized_arguments,
                            "call_id": call_id,
                        },
                    ),
                )
            )
        append_assistant_text(pending_text)
    return tuple(items)


def _pi_compaction_item(
    branch: list[dict[str, object]], index: int
) -> tuple[NewConversationItem, ...]:
    """Keep a checkpoint alongside history for the shared native resume converter."""
    checkpoint = branch[index]
    summary = checkpoint.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return ()
    first_kept = checkpoint.get("firstKeptEntryId")
    kept_index = next(
        (position for position in range(index + 1) if branch[position]["id"] == first_kept),
        None,
    )
    # A damaged boundary cannot justify discarding any of the readable history.
    if kept_index is None:
        return ()
    # Match the live extension's text-only resume snapshot; keep images in history.
    snapshot = [
        {
            "type": "message",
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": "The conversation history before this point was compacted into "
                    f"the following summary:\n\n<summary>\n{summary}\n</summary>",
                }
            ],
        },
        *(
            {"type": item.type, **item.data.model_dump()}
            for record in branch[kept_index:index]
            for item in _pi_message_items(record, text_only=True)
        ),
    ]
    return (
        NewConversationItem(
            type="compaction",
            response_id=_bounded_response_id(f"pi:{checkpoint['id']}"),
            data=parse_item_data(
                "compaction",
                {
                    "summary": summary,
                    "last_item_id": "",
                    "token_count": (len(summary) + 3) // 4,
                    "window_id": checkpoint["id"],
                    "compacted_messages": snapshot,
                },
            ),
        ),
    )


# Pi records that produce history items; the session header and metadata do not.
_PI_IMPORTABLE_RECORD_TYPES = frozenset({"message", "branch_summary", "compaction"})


def _pi_imports_line(raw: bytes) -> bool:
    """Whether a raw Pi transcript line is a record that can produce a history item."""
    try:
        record = json.loads(raw)
    except ValueError:
        return False
    kind = record.get("type") if isinstance(record, dict) else None
    return isinstance(kind, str) and kind in _PI_IMPORTABLE_RECORD_TYPES


def _pi_records(lines: Iterable[str]) -> list[dict[str, object]]:
    """The JSON object lines of a Pi transcript; undecodable lines are skipped."""
    records: list[dict[str, object]] = []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _pi_history_groups(
    branch: list[dict[str, object]],
) -> list[tuple[object, tuple[NewConversationItem, ...]]]:
    """Each active-branch entry's history items, keyed by its id, in branch order."""
    return [
        (
            record.get("id"),
            _pi_compaction_item(branch, index)
            if record.get("type") == "compaction"
            else _pi_message_items(record),
        )
        for index, record in enumerate(branch)
    ]


def _pi_entry_ids(records: list[dict[str, object]]) -> set[object]:
    """The ids of a Pi transcript's entries, legacy ids included."""
    return {entry.get("id") for entry in _pi_entries(records)}


def load_pi_session(
    session_id: str,
    *,
    pi_home: Path | None = None,
) -> LocalSessionImport:
    """Load the active branch of one Pi coding-agent JSONL session."""
    configured_home = os.environ.get("PI_CODING_AGENT_DIR")
    home = pi_home or (Path(configured_home).expanduser() if configured_home else None)
    root = (home or Path.home() / ".pi" / "agent") / "sessions"
    if not _is_safe_pi_import_session_id(session_id):
        raise SessionImportNotFoundError(f"Pi session {session_id!r} was not found")
    matches = [
        path
        for path in root.rglob("*.jsonl")
        if path.is_file() and _pi_session_id_from_path(path) == session_id
    ]
    if not matches:
        raise SessionImportNotFoundError(f"Pi session {session_id!r} was not found")
    if len(matches) > 1:
        raise SessionImportNotFoundError(f"Pi session {session_id!r} is ambiguous across projects")
    transcript_path = matches[0]
    lines, stopped_early = _read_transcript_lines(transcript_path, first_record=_pi_imports_line)
    # The active branch ends at the transcript's last entry, which a budgeted read may not
    # reach, so the branch comes from the whole transcript. The budget keeps the part of
    # it that the read covered, and the first entry with history is always kept.
    covered = _pi_entry_ids(_pi_records(lines)) if stopped_early else None
    if stopped_early:
        lines = _read_transcript_lines(transcript_path, budgeted=False)[0]
    records = _pi_records(lines)
    groups = _pi_history_groups(_pi_active_branch(records))
    kept = [items for entry_id, items in groups if covered is None or entry_id in covered]
    if covered is not None and not any(kept):
        kept = [next((items for _entry_id, items in groups if items), ())]
    items = tuple(item for group in kept for item in group)
    stopped_early = covered is not None and len([g for g in kept if g]) < len(
        [items for _entry_id, items in groups if items]
    )
    header = next((record for record in records if record.get("type") == "session"), {})
    if header.get("id") != session_id:
        raise SessionImportNotFoundError(
            f"Pi session {session_id!r} has mismatched transcript metadata"
        )
    workspace_value = header.get("cwd")
    workspace = workspace_value.strip() if isinstance(workspace_value, str) else None
    if not items:
        _raise_if_unreadable_transcript(transcript_path)
        raise SessionImportEmptyError(f"Pi session {session_id!r} has no importable history")
    session = LocalSessionImport(
        source="pi",
        external_session_id=session_id,
        workspace=workspace or None,
        items=items,
    )
    return _budgeted_session(session, stopped_early=stopped_early)


def _kimi_imports_line(raw: bytes) -> bool:
    """Whether a raw wire-log line maps to a conversation item, as the row mapping below does."""
    stripped = raw.decode("utf-8", errors="replace").strip()
    if not stripped.startswith("{"):
        return False
    try:
        row = json.loads(stripped)
    except ValueError:
        return False
    return isinstance(row, dict) and _row_to_item(0, row) is not None


def _read_kimi_wire_items_budgeted(wire_path: Path) -> tuple[list[KimiWireItem], bool]:
    """:func:`read_kimi_wire_items` from line 0, read no further than the byte budget.

    A wire log within the budget takes the forwarder's own reader unchanged;
    a larger one is parsed line by line until the budget, with the same row
    mapping. Returns ``(items, stopped_early)``.
    """
    if _size_over_read_budget(wire_path) is None:
        return read_kimi_wire_items(wire_path, 0), False
    lines, stopped_early = _read_transcript_lines(wire_path, first_record=_kimi_imports_line)
    items: list[KimiWireItem] = []
    for line_no, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            row = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(row, dict) and (item := _row_to_item(line_no, row)) is not None:
            items.append(item)
    return items, stopped_early


def load_kimi_session(
    session_id: str,
    *,
    kimi_home: Path | None = None,
) -> LocalSessionImport:
    """Load one Kimi Code session from its append-only wire log."""
    home = kimi_home or resolve_user_kimi_home()
    matches = [
        path
        for path in (home / "sessions").glob("*/session_*/agents/main/wire.jsonl")
        if path.is_file() and path.parent.parent.parent.name == session_id
    ]
    if not matches:
        raise SessionImportNotFoundError(f"Kimi session {session_id!r} was not found")
    if len(matches) > 1:
        raise SessionImportNotFoundError(
            f"Kimi session {session_id!r} is ambiguous across workspaces"
        )
    wire_path = matches[0]
    session_dir = wire_path.parent.parent.parent
    workspace_value = workdirs_for_kimi_sessions(home).get(str(session_dir))
    workspace = workspace_value.strip() if isinstance(workspace_value, str) else None
    mirrored, stopped_early = _read_kimi_wire_items_budgeted(wire_path)
    items = tuple(
        NewConversationItem(
            type="message",
            response_id=_bounded_response_id(item.response_id),
            data=parse_item_data(
                "message",
                {
                    "role": item.role,
                    **({"agent": "kimi-native-ui"} if item.role == "assistant" else {}),
                    "content": [
                        {
                            "type": "output_text" if item.role == "assistant" else "input_text",
                            "text": item.text,
                        }
                    ],
                },
            ),
        )
        for item in mirrored
        if item.kind == "message"
    )
    if not items:
        _raise_if_unreadable_transcript(wire_path)
        raise SessionImportEmptyError(f"Kimi session {session_id!r} has no importable history")
    session = LocalSessionImport(
        source="kimi",
        external_session_id=session_id,
        workspace=workspace or None,
        items=items,
    )
    return _budgeted_session(session, stopped_early=stopped_early)


def _opencode_user_file_content(attachment: dict[str, object]) -> dict[str, object]:
    """Convert one v2 user ``FileAttachment`` to a durable content block."""
    mime = attachment.get("mime")
    data = attachment.get("data")
    if isinstance(mime, str) and mime.startswith("image/") and isinstance(data, str) and data:
        return {"type": "input_image", "image_url": f"data:{mime};base64,{data}"}
    name = attachment.get("name")
    label = name if isinstance(name, str) and name else mime
    if not isinstance(label, str) or not label:
        label = "attachment"
    return {"type": "input_text", "text": f"[attachment: {label}]"}


def _opencode_tool_content_text(content: object) -> str:
    """Flatten v2 tool ``content`` (``Tool.TextContent`` / ``Tool.FileContent``)."""
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif block.get("type") == "file":
            label = block.get("name") or block.get("mime") or "file"
            parts.append(f"[file: {label}]")
    return "\n".join(part for part in parts if part)


def _opencode_tool_items(
    tool: dict[str, object], *, response_id: str
) -> tuple[NewConversationItem, ...]:
    """Normalize one v2 assistant ``tool`` content block into call (+ output) items."""
    call_id = tool.get("id")
    name = tool.get("name")
    state = tool.get("state")
    if (
        not isinstance(call_id, str)
        or not call_id
        or not isinstance(name, str)
        or not name
        or not isinstance(state, dict)
    ):
        return ()
    arguments = state.get("input")
    serialized_arguments = (
        arguments
        if isinstance(arguments, str)
        else json.dumps(
            arguments if arguments is not None else {},
            separators=(",", ":"),
            ensure_ascii=True,
        )
    )
    items = [
        NewConversationItem(
            type="function_call",
            response_id=response_id,
            data=parse_item_data(
                "function_call",
                {
                    "agent": "opencode-native-ui",
                    "name": name,
                    "arguments": serialized_arguments,
                    "call_id": call_id,
                },
            ),
        )
    ]
    status = state.get("status")
    output: str | None = None
    if status == "completed":
        output = _opencode_tool_content_text(state.get("content"))
    elif status == "error":
        error = state.get("error")
        message = error.get("message") if isinstance(error, dict) else None
        output = f"[error] {message}" if message else "[error]"
    if output is not None:
        items.append(
            NewConversationItem(
                type="function_call_output",
                response_id=response_id,
                data=parse_item_data(
                    "function_call_output",
                    {"call_id": call_id, "output": output},
                ),
            )
        )
    return tuple(items)


def _opencode_message_items(
    message: dict[str, object],
    *,
    message_number: int,
) -> tuple[NewConversationItem, ...]:
    """Normalize one v2 ``Session.Message.Info`` while preserving content order."""
    message_type = message.get("type")
    if not isinstance(message_type, str) or message_type not in {"user", "assistant"}:
        return ()
    message_id = message.get("id")
    native_id = message_id if isinstance(message_id, str) and message_id else str(message_number)
    response_id = _bounded_response_id(f"opencode:{native_id}")

    if message_type == "user":
        content: list[dict[str, object]] = []
        text = message.get("text")
        if isinstance(text, str) and text:
            content.append({"type": "input_text", "text": text})
        files = message.get("files")
        for attachment in files if isinstance(files, list) else []:
            if isinstance(attachment, dict):
                content.append(_opencode_user_file_content(attachment))
        if not content:
            return ()
        return (
            NewConversationItem(
                type="message",
                response_id=response_id,
                data=parse_item_data("message", {"role": "user", "content": content}),
            ),
        )

    items: list[NewConversationItem] = []
    pending_text: list[dict[str, object]] = []

    def flush_text() -> None:
        if not pending_text:
            return
        items.append(
            NewConversationItem(
                type="message",
                response_id=response_id,
                data=parse_item_data(
                    "message",
                    {
                        "role": "assistant",
                        "agent": "opencode-native-ui",
                        "content": list(pending_text),
                    },
                ),
            )
        )
        pending_text.clear()

    blocks = message.get("content")
    for block in blocks if isinstance(blocks, list) else []:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text":
            text = block.get("text")
            if isinstance(text, str) and text:
                pending_text.append({"type": "output_text", "text": text})
        elif block_type == "tool":
            flush_text()
            items.extend(_opencode_tool_items(block, response_id=response_id))
    flush_text()
    return tuple(items)


async def _fetch_opencode_session(
    session_id: str,
) -> tuple[OpenCodeSession, list[dict[str, object]]]:
    """Read one session and its full message history from the import server."""
    async with _opencode_import_client() as client:
        try:
            session = await client.get_session(session_id)
            if session is None:
                raise SessionImportNotFoundError(f"OpenCode session {session_id!r} was not found")
            messages = await client.list_messages(session_id)
        except (OpenCodeClientError, httpx.HTTPError) as exc:
            raise SessionImportNotFoundError(
                f"OpenCode session {session_id!r} could not be read: {exc}"
            ) from exc
    return session, messages


def load_opencode_session(session_id: str) -> LocalSessionImport:
    """Load one session from the user's OpenCode store via ``GET /api/session/{id}/message``."""
    if not _is_safe_opencode_import_session_id(session_id):
        raise SessionImportNotFoundError(f"OpenCode session {session_id!r} was not found")
    session, messages = _run_opencode_import(_fetch_opencode_session(session_id))
    items = tuple(
        item
        for message_number, message in enumerate(messages, start=1)
        if isinstance(message, dict)
        for item in _opencode_message_items(message, message_number=message_number)
    )
    if not items:
        raise SessionImportEmptyError(f"OpenCode session {session_id!r} has no importable history")
    workspace = session.directory.strip() if session.directory else None
    native_title = session.title.strip() if session.title and session.title.strip() else None
    return LocalSessionImport(
        source="opencode",
        external_session_id=session_id,
        workspace=workspace or None,
        items=items,
        native_title=native_title,
    )


# A 32-hex conversation id or a numeric Omnigent one: never a harness session id.
_OMNIGENT_SESSION_ID_RE = re.compile(r"[0-9a-f]{32}|[0-9]{10,}")
OMNIGENT_SESSION_ID_HINT = (
    "That looks like an Omnigent session id; import takes the harness's own session id."
)


def load_local_session(
    source: ImportSource, session_id: str, *, full_history: bool = False
) -> LocalSessionImport:
    """Load one local session from the selected first-party harness.

    Shared by ``omnigent import`` and the host's import handler. A history over
    :data:`IMPORT_MAX_ITEMS` keeps its first items (after any compaction trim
    the harness loader applied); a Claude, Codex, Qwen, Pi, Kiro or Kimi
    transcript over :data:`IMPORT_READ_BUDGET_BYTES` is parsed only that far.
    ``full_history`` keeps a large Claude Code session whole; other harnesses ignore it.
    """
    try:
        return _cap_session_items(
            _load_uncapped_local_session(source, session_id, full_history=full_history)
        )
    except SessionImportEmptyError:
        raise
    except SessionImportNotFoundError as exc:
        # People paste the id from an Omnigent URL; say which id is wanted.
        if str(exc).endswith("was not found") and _OMNIGENT_SESSION_ID_RE.fullmatch(
            session_id.strip().lower()
        ):
            raise SessionImportNotFoundError(f"{exc}. {OMNIGENT_SESSION_ID_HINT}") from exc
        raise


def _load_uncapped_local_session(
    source: ImportSource, session_id: str, *, full_history: bool = False
) -> LocalSessionImport:
    if source == "claude":
        return load_claude_session(session_id, full_history=full_history)
    if source == "codex":
        return load_codex_session(session_id)
    if source == "qwen":
        return load_qwen_session(session_id)
    if source == "kiro":
        return load_kiro_session(session_id)
    if source == "pi":
        return load_pi_session(session_id)
    if source == "kimi":
        return load_kimi_session(session_id)
    if source == "opencode":
        return load_opencode_session(session_id)
    raise ValueError(f"Unsupported import source: {source}")


__all__ = [
    "IMPORT_MAX_ITEMS",
    "IMPORT_READ_BUDGET_BYTES",
    "IMPORT_TRIMMED_NOTICE_CODE",
    "OMNIGENT_SESSION_ID_HINT",
    "cap_import_items",
    "list_recent_local_session_ids",
    "load_claude_session",
    "load_codex_session",
    "load_kimi_session",
    "load_kiro_session",
    "load_local_session",
    "load_opencode_session",
    "load_pi_session",
    "load_qwen_session",
]
