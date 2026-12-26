"""Read and normalize local coding-harness transcripts."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import mmap
import os
import re
import tempfile
from collections import deque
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
from typing import Any, NamedTuple, NoReturn, TypeVar, cast, get_args

import httpx

from omnigent.entities import ErrorData, MessageData, NewConversationItem, parse_item_data
from omnigent.entities.conversation import synthesize_conversation_title
from omnigent.harnesses.claude_native.bridge import (
    RESUME_COPY_MARKER_SUFFIX,
    ClaudeTranscriptItem,
    TranscriptReadResult,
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
from omnigent.harnesses.kimi_native.credentials import resolve_user_kimi_home
from omnigent.harnesses.kimi_native.forwarder import (
    read_kimi_wire_result,
    workdirs_for_kimi_sessions,
)
from omnigent.harnesses.kiro_native.session_forwarder import (
    KiroConversationMessage,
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
    IMPORT_SOURCE_LABELS,
    MAX_IMPORT_ITEMS,
    ImportSource,
    LocalSessionImport,
    SessionImportEmptyError,
    SessionImportNotFoundError,
    SessionReadBudgetError,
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

# Claude transcript size above which import keeps only the last compaction onward.
# See docs/session-compaction.md.
_IMPORT_COMPACT_TRIM_BYTES = 2 * 1024 * 1024

# Most items one imported session keeps, counting the notice that says the rest
# was left out: the server's own ``session_import.models.MAX_IMPORT_ITEMS``. A
# longer history keeps its first items instead of failing.
IMPORT_MAX_ITEMS = 100_000
IMPORT_TRIMMED_NOTICE_CODE = "import_history_trimmed"
_IMPORT_TRIMMED_NOTICE_RESPONSE_ID = "import:trimmed"

# Most bytes of a transcript the import reads. A Claude or Codex transcript past it is
# read from its last compaction that far on, and the import says the later history was
# left out. A Qwen, Pi, Kiro or Kimi transcript is read that far back from its end, so
# the newest history is kept, and the import says the earlier history was left out.
# ``None`` reads every transcript whole. Codex forks without a compaction and Claude
# ``full_history`` imports are always read whole.
IMPORT_READ_BUDGET_BYTES: int | None = None


def _trimmed_history_notice(dropped: int | None, kept: int) -> NewConversationItem:
    """The visible last item of a trimmed import, saying what was left out.

    ``dropped`` is ``None`` when a read stopped early, so the later history was never
    counted and the notice doesn't claim a number.
    """
    imported = "item was" if kept == 1 else "items were"
    if dropped is None:
        left_out = "later history was left out"
    else:
        left_out = f"the {dropped:,} later {'item was' if dropped == 1 else 'items were'} left out"
    return _history_notice(
        "Later history not imported",
        f"This session was too long to import in full, so only its first "
        f"{kept:,} {imported} imported; {left_out}.",
    )


def _earlier_history_notice(kept: int) -> NewConversationItem:
    """The visible first item of an import read from the transcript's end.

    The earlier history was never read, so the notice doesn't claim a number.
    """
    imported = "item was" if kept == 1 else "items were"
    return _history_notice(
        "Earlier history not imported",
        f"This session was too long to import in full, so only its last {kept:,} "
        f"{imported} imported; earlier history was left out.",
    )


def _history_notice(title: str, message: str) -> NewConversationItem:
    """An import's notice item, saying part of the history was left out."""
    return NewConversationItem(
        type="error",
        response_id=_IMPORT_TRIMMED_NOTICE_RESPONSE_ID,
        data=ErrorData(
            source="execution",
            code=IMPORT_TRIMMED_NOTICE_CODE,
            level="info",
            title=title,
            message=message,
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
    """Fit a session's history under the import cap, the one place an import is trimmed.

    A read the budget stopped early (``later_history_omitted``) ends with the notice that
    later history was left out, and one read from the transcript's end that left history
    out (``earlier_history_omitted``) starts with the notice that earlier history was
    left out; otherwise a history over the cap ends with one counting what it left out.
    The resend a too-large refusal needs is computed from the whole history read, before
    anything is dropped.
    """
    stopped_early = session.later_history_omitted
    earlier_omitted = session.earlier_history_omitted
    if not stopped_early and not earlier_omitted and len(session.items) <= IMPORT_MAX_ITEMS:
        return session
    items, dropped = _fit_under_cap(
        session.items, stopped_early=stopped_early, earlier_omitted=earlier_omitted
    )
    resend_items, resend_dropped = _resend_past_cap(
        session.items, stopped_early=stopped_early, earlier_omitted=earlier_omitted
    )
    return dataclasses.replace(
        session,
        items=items,
        trimmed_item_count=dropped,
        resend_items=resend_items,
        resend_trimmed_item_count=resend_dropped,
    )


def _fit_under_cap(
    items: Sequence[NewConversationItem], *, stopped_early: bool, earlier_omitted: bool = False
) -> tuple[tuple[NewConversationItem, ...], int]:
    """``(items, dropped)`` that one import request sends, as :func:`cap_import_items`.

    After an early stop the items always end with the notice that later history was left
    out, after the first ones that fit with it. When earlier history was left out they
    start with the notice that says so, before the last ones that fit with it, so the
    newest history is kept. Either way ``dropped`` is ``0``: what was left out was never
    read, so it isn't counted.
    """
    if earlier_omitted:
        kept = tuple(items[max(len(items) - (IMPORT_MAX_ITEMS - 1), 0) :])
        return (_earlier_history_notice(len(kept)), *kept), 0
    if not stopped_early:
        return cap_import_items(items, max_items=IMPORT_MAX_ITEMS)
    kept = tuple(items[: IMPORT_MAX_ITEMS - 1])
    return (*kept, _trimmed_history_notice(None, len(kept))), 0


def _resend_past_cap(
    items: Sequence[NewConversationItem], *, stopped_early: bool, earlier_omitted: bool = False
) -> tuple[tuple[NewConversationItem, ...] | None, int]:
    """The history from the latest compaction that the cap cut off, fitted for a resend.

    A request the server refuses as too large is re-sent from the last compaction.
    The capped items keep that compaction only when it falls within the ones the first
    request keeps (its first, or its last when earlier history was left out), so
    otherwise the resend would fall back to an older compaction or find none. Returns
    ``(items, dropped)`` for the suffix from the full history's compaction, with the
    later notice the first request has, or ``(None, 0)`` when the capped items already
    hold it and the resend is exact.
    """
    # A window that left earlier history out can start at its compaction, which keeping
    # its last items may still cut, so the first item counts here too.
    start = next(
        (index for index in range(len(items) - 1, -1, -1) if items[index].type == "compaction"),
        None,
    )
    if start is None:
        return None, 0
    first_kept = max(len(items) - (IMPORT_MAX_ITEMS - 1), 0) if earlier_omitted else 0
    if first_kept <= start < first_kept + IMPORT_MAX_ITEMS - 1:
        return None, 0
    return _fit_under_cap(items[start:], stopped_early=stopped_early)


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


@dataclasses.dataclass
class TranscriptRead:
    """What a loader saw while reading one session, for the empty-or-unreadable verdict.

    A loader counts as it reads and hands the counts to :func:`raise_without_history`
    only when it found no history, so "empty" is decided by what was read rather
    than by what converted.
    """

    # Records the reader couldn't decode, or whose role or type isn't a string.
    undecodable: int = 0
    # Lines that aren't valid UTF-8 (decoded with replacement, or dropped by a parser).
    replaced: int = 0
    # A Codex base, or a Qwen/Pi parent, is missing, cyclic or duplicated.
    unresolved_ancestry: bool = False
    # A read error a lower layer would otherwise swallow.
    os_error: OSError | None = None
    # Whether the parser consumed the final record. A trailing record it dropped (a torn
    # write, or one without its newline) can't prove a session empty.
    complete: bool = True
    # The read budget ended the read before the transcript's end, so later history was
    # not read. Such a read is never complete.
    stopped_early: bool = False
    # The read started past the transcript's beginning, and the history it kept goes on
    # before it, so earlier history was not read.
    earlier_history_omitted: bool = False

    def stop_early(self) -> None:
        """Record that the read ended before the transcript's end, not at it."""
        self.stopped_early = True
        self.complete = False


def raise_without_history(source: str, session_id: str, read: TranscriptRead) -> NoReturn:
    """Raise why a session that converted to no importable item has none.

    A session the reader could read in full, with no record it couldn't decode and no
    trailing record it dropped, is empty. Anything else is raised as the read failure it
    is, so a corrupt or torn transcript never reads as "nothing to import".
    """
    label = IMPORT_SOURCE_LABELS.get(source, source)
    if read.os_error is not None:
        raise read.os_error
    if read.unresolved_ancestry:
        raise FileNotFoundError(f"{label} session {session_id!r} has a broken parent chain")
    if read.undecodable:
        raise json.JSONDecodeError(
            f"{label} session {session_id!r} has undecodable records", "", 0
        )
    if read.replaced:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
    if read.stopped_early or read.earlier_history_omitted:
        raise SessionReadBudgetError(
            f"{label} session {session_id!r} has no history within the read budget"
        )
    if not read.complete:
        raise OSError(f"{label} session {session_id!r} was not read to its end")
    raise SessionImportEmptyError(f"{label} session {session_id!r} has no importable history")


class _TranscriptLine(NamedTuple):
    """One non-blank line of a JSONL transcript, as the reader found it."""

    text: str
    # The line as a JSON object, or None when it isn't one.
    record: dict[str, object] | None
    # Whether the line decodes as UTF-8 without replacement.
    decodes: bool
    # Whether the line ends with a newline. Only a file's last line can lack one.
    complete: bool


def _transcript_lines(
    path: Path, read: TranscriptRead, *, byte_offset: int = 0, byte_limit: int | None = None
) -> Iterator[_TranscriptLine]:
    """Yield each non-blank line of a JSONL transcript from ``byte_offset``, counting nothing.

    Opened in binary so invalid UTF-8 is visible: text mode with replacement hides it.
    A caller counts the lines it uses, so a line past a fork's cutoff can stay out of
    the diagnostics. With ``byte_limit``, the read stops before the line that would take
    it more than that many bytes past ``byte_offset``, and records that stop in ``read``.
    """
    with path.open("rb") as handle:
        handle.seek(byte_offset)
        left = byte_limit
        # One byte more than is left shows whether the next line would pass the limit.
        while raw := handle.readline(-1 if left is None else left + 1):
            if left is not None:
                if len(raw) > left:
                    read.stop_early()
                    return
                left -= len(raw)
            if not raw.strip():
                continue
            complete = raw.endswith(b"\n")
            try:
                text = raw.decode("utf-8")
                decodes = True
            except UnicodeDecodeError:
                text = raw.decode("utf-8", errors="replace")
                decodes = False
            try:
                record = json.loads(text)
            except ValueError:
                record = None
            yield _TranscriptLine(
                text, record if isinstance(record, dict) else None, decodes, complete
            )


def _count_line(line: _TranscriptLine, read: TranscriptRead) -> dict[str, object] | None:
    """The line's JSON object when it has one, counting what the reader can't use of it.

    Only the last line can lack a newline. A live harness may still be writing it, so if
    it doesn't parse, the read stopped short of the file's end: the transcript can't be
    called empty. If it parses it is a record like any other.
    """
    if line.record is None:
        if line.complete:
            if not line.decodes:
                read.replaced += 1
            read.undecodable += 1
        else:
            read.complete = False
        return None
    if not line.decodes:
        read.replaced += 1
    return line.record


def _transcript_records(
    path: Path, read: TranscriptRead, *, byte_offset: int = 0, byte_limit: int | None = None
) -> Iterator[tuple[str, dict[str, object]]]:
    """Yield ``(line, record)`` for each JSON-object line of a JSONL transcript.

    Counts what the reader can't use of the other lines. ``byte_offset`` and
    ``byte_limit`` bound the read as :func:`_transcript_lines` does.
    """
    for line in _transcript_lines(path, read, byte_offset=byte_offset, byte_limit=byte_limit):
        record = _count_line(line, read)
        if record is not None:
            yield line.text, record


def _over_read_budget(path: Path) -> bool:
    """Whether a transcript is larger than the read budget; an unreadable size isn't."""
    if IMPORT_READ_BUDGET_BYTES is None:
        return False
    try:
        return path.stat().st_size > IMPORT_READ_BUDGET_BYTES
    except OSError:
        return False


def _lines_before(path: Path, offset: int) -> int:
    """How many lines of a file end before byte ``offset``.

    Counted over a memory map a mebibyte at a time, so the lines aren't held.
    """
    step = 1 << 20
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as view:
        return sum(
            view[start : min(start + step, offset)].count(b"\n")
            for start in range(0, offset, step)
        )


def _tail_window(path: Path) -> tuple[int, int | None]:
    """``(byte_offset, byte_limit)`` of a read of a transcript's end, ``(0, None)`` within it.

    The window starts at the first line start at most the budget from the end, found over
    a memory map so no line is read; the line the edge cuts into isn't read at all. It
    ends at the end the file has now, so what is written after isn't read either: that
    is newer than the import, so the loaders don't report it as later history left out.
    """
    budget = IMPORT_READ_BUDGET_BYTES
    if budget is None or not _over_read_budget(path):
        return 0, None
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as view:
        newline = view.find(b"\n", max(len(view) - budget - 1, 0))
        start = len(view) if newline < 0 else newline + 1
        return start, len(view) - start


# The records a budgeted read can start at; the format's own reader confirms each.
_CLAUDE_SUMMARY_MARKER = re.compile(rb'"isCompactSummary":\s*true')
_CODEX_COMPACTION_MARKER = re.compile(rb'"type":\s*"compacted"')
# The Claude records a budgeted import reads its title and workspace from.
_CLAUDE_TITLE_MARKER = re.compile(rb'"type":\s*"(?:custom-title|ai-title)"')
_CLAUDE_CWD_MARKER = re.compile(rb'"cwd":\s*"')


def _marked_lines(
    path: Path, marker: re.Pattern[bytes], *, last_first: bool, end: int | None = None
) -> tuple[list[tuple[int, int]], bool]:
    """``(start, length)`` of each line ``marker`` matches that a budgeted read may check.

    A regex runs over a memory map of the file, before byte ``end`` when given, and keeps
    only offsets, so finding the lines copies none. They come in file order, or last
    first. A line longer than the read budget is skipped, and the lines stop where their
    total would pass the budget: the first ones in file order, the last ones last first,
    so the offsets kept never outgrow the budget. The flag says whether a matched line was
    left out. Without a budget there are none.
    """
    budget = IMPORT_READ_BUDGET_BYTES
    if budget is None:
        return [], False
    kept: deque[tuple[int, int]] = deque()
    total = 0
    left_out = False
    with path.open("rb") as handle:
        if os.fstat(handle.fileno()).st_size == 0:
            return [], False
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as view:
            line_end = 0
            for match in marker.finditer(view, 0, len(view) if end is None else end):
                if match.start() < line_end:
                    continue
                start = view.rfind(b"\n", 0, match.start()) + 1
                newline = view.find(b"\n", match.end())
                line_end = len(view) if newline < 0 else newline + 1
                length = line_end - start
                if length > budget:
                    left_out = True
                    continue
                if not last_first and total + length > budget:
                    return list(kept), True
                kept.append((start, length))
                total += length
                while total > budget:
                    total -= kept.popleft()[1]
                    left_out = True
    return (list(reversed(kept)) if last_first else list(kept)), left_out


def _line_texts(path: Path, lines: Iterable[tuple[int, int]]) -> Iterator[str]:
    """The text of each ``(start, length)`` line of ``path``, decoded with replacement."""
    with path.open("rb") as handle:
        for start, length in lines:
            handle.seek(start)
            yield handle.read(length).decode("utf-8", errors="replace")


def _last_start_offset(
    path: Path, marker: re.Pattern[bytes], starts_at: Callable[[Path, int, int], bool]
) -> int:
    """Byte offset of the last line ``marker`` matches that ``starts_at`` confirms, else ``0``.

    ``starts_at(path, offset, length)`` reads one line :func:`_marked_lines` finds, last
    first, with the format's own reader. A line longer than the read budget is skipped,
    since the budgeted read couldn't hold it. When none is confirmed within the budget,
    the read starts at the beginning, as without a compaction.
    """
    lines, _ = _marked_lines(path, marker, last_first=True)
    return next((start for start, length in lines if starts_at(path, start, length)), 0)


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


# How many leading transcript records to scan for the ``session`` header. A Pi
# transcript writes it first; an omp transcript leads with a few ``title`` /
# model records before it. The cap bounds the read so discovery never parses an
# unbounded prefix of a large transcript just to find (or miss) the header.
_SESSION_HEADER_SCAN_RECORDS = 20


def _pi_leading_title(path: Path) -> str | None:
    """The leading ``title`` record's title, for a budgeted omp import.

    A budgeted tail read starts past the transcript's head, where an omp
    ``title`` record lives, so the tail scan never sees it. This reads the
    leading records (bounded by :data:`_SESSION_HEADER_SCAN_RECORDS`) for the
    first ``title`` record. Each line is read with a size limit so one huge
    leading record cannot pull the whole file into memory. Returns ``None``
    when there is none or the head cannot be read.
    """
    try:
        with path.open("rb") as handle:
            scanned = 0
            while raw := handle.readline(_SESSION_HEADER_SCAN_RECORDS * 64):
                if not raw.endswith(b"\n"):
                    # The size limit cut this line: it is not a complete record, and a
                    # title record is short, so stop rather than parse a fragment.
                    return None
                line = raw.strip()
                if not line:
                    continue
                scanned += 1
                if scanned > _SESSION_HEADER_SCAN_RECORDS:
                    return None
                try:
                    record = json.loads(line.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if isinstance(record, dict) and record.get("type") == "title":
                    title = record.get("title")
                    if isinstance(title, str) and title:
                        return title
    except OSError:
        return None
    return None


def _pi_session_id_from_path(path: Path) -> str | None:
    """Read a safe native session id from a Pi transcript header.

    omp transcripts lead with a ``title`` record instead of the ``session``
    header Pi writes first, so scan past non-``session`` records for it, up to
    :data:`_SESSION_HEADER_SCAN_RECORDS` records.
    """
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            scanned = 0
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                scanned += 1
                if scanned > _SESSION_HEADER_SCAN_RECORDS:
                    return None
                try:
                    header = json.loads(line)
                except ValueError:
                    continue
                if isinstance(header, dict) and header.get("type") == "session":
                    session_id = header.get("id")
                    if isinstance(session_id, str) and _is_safe_pi_import_session_id(session_id):
                        return session_id
                    return None
    except OSError:
        return None
    return None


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
        proc = getattr(server, "process", None)
        client = (
            client_for_state(
                base_url=server.base_url,
                auth_secret=server.auth_secret,
                server_pid=proc.pid,
                server_start_id=getattr(server, "process_start_id", None),
            )
            if proc is not None
            else client_for_state(base_url=server.base_url, auth_secret=server.auth_secret)
        )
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


def _codex_rollout_meta(path: Path) -> dict[str, object] | None:
    """Return a Codex rollout's ``session_meta`` payload, if present.

    ``session_meta`` is the first record in a rollout, so only the first line is
    read. ``None`` when the file is unreadable or does not start with one.
    """
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            first = handle.readline()
    except OSError:
        return None
    try:
        record = json.loads(first)
    except ValueError:
        return None
    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return None
    payload = record.get("payload")
    return payload if isinstance(payload, dict) else None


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


class _CodexRolloutFile(NamedTuple):
    """One rollout file, with the home holding it and the ids its filename carries."""

    path: Path
    home: Path
    thread_id: str
    rollout_id: str


def _codex_rollout_candidates(homes: Sequence[Path]) -> list[_CodexRolloutFile]:
    """Return rollout files with the thread and rollout ids parsed from their filenames."""
    candidates: list[_CodexRolloutFile] = []
    for home in homes:
        for path in _codex_rollout_paths(home):
            ids = _codex_rollout_ids(path)
            if ids is not None:
                candidates.append(_CodexRolloutFile(path, home, *ids))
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

    if source == "omp":
        # omp is a pi-coding-agent fork: it reads the same PI_CODING_AGENT_DIR
        # override (there is no OMP_CODING_AGENT_DIR), so discovery honours it
        # too and defaults to ~/.omp/agent.
        configured_home = os.environ.get("PI_CODING_AGENT_DIR")
        home = (
            Path(configured_home).expanduser()
            if configured_home
            else Path.home() / ".omp" / "agent"
        )
        # omp shares Pi's transcript format; discovery reads one header line per file.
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
        for path, _, session_id, _ in _codex_rollout_candidates(_codex_storage_homes()):
            meta = _codex_rollout_meta(path)
            # Skip non-interactive runs (exec / mcp / sub-agent / internal)
            # that Codex itself hides.
            if not _codex_source_is_interactive(meta.get("source") if meta else None):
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


def _claude_workspace(transcript_path: Path, *, budgeted: bool = False) -> str | None:
    """Read the first usable cwd recorded in a Claude transcript.

    A budgeted import reads only the lines that name a cwd, from the first, within the
    read budget (see :func:`_marked_lines`); when the budget runs out first there is none.
    """
    if budgeted:
        lines, _ = _marked_lines(transcript_path, _CLAUDE_CWD_MARKER, last_first=False)
        for line in _line_texts(transcript_path, lines):
            if (cwd := _claude_line_cwd(line)) is not None:
                return cwd
        return None
    with transcript_path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if (cwd := _claude_line_cwd(line)) is not None:
                return cwd
    return None


def _claude_line_cwd(line: str) -> str | None:
    """The usable cwd one transcript line records, if any."""
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return None
    cwd_value = record.get("cwd") if isinstance(record, dict) else None
    if isinstance(cwd_value, str):
        cwd = cwd_value.strip()
        if cwd:
            return cwd
    return None


def _claude_native_title(transcript_path: Path, *, budgeted: bool = False) -> str | None:
    """Return Claude Code's own session title, custom name over AI-generated.

    Claude appends ``custom-title`` (user rename) and ``ai-title`` (generated)
    lines to the JSONL as they change; the last of each wins. A user's rename
    beats the AI title. A budgeted import reads only the title lines, from the last,
    within the read budget (see :func:`_marked_lines`). When one is left out, there is no
    title: the line left out could be a rename that beats the title found.
    """
    custom: str | None = None
    ai: str | None = None
    try:
        if budgeted:
            lines, left_out = _marked_lines(transcript_path, _CLAUDE_TITLE_MARKER, last_first=True)
            if left_out:
                return None
            for line in _line_texts(transcript_path, lines):
                title = _claude_line_title(line)
                if title is not None and title[0]:
                    return title[1]
                if title is not None and ai is None:
                    ai = title[1]
            return ai
        with transcript_path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if "-title" not in line:  # cheap prefilter; the type is custom-title / ai-title
                    continue
                title = _claude_line_title(line)
                if title is not None and title[0]:
                    custom = title[1]
                elif title is not None:
                    ai = title[1]
    except OSError:
        return None
    return custom or ai


def _claude_line_title(line: str) -> tuple[bool, str] | None:
    """``(is_custom, title)`` from one transcript line, when it records a usable title."""
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(record, dict):
        return None
    if record.get("type") == "custom-title":
        value, is_custom = record.get("customTitle"), True
    elif record.get("type") == "ai-title":
        value, is_custom = record.get("aiTitle"), False
    else:
        return None
    return (is_custom, value.strip()) if isinstance(value, str) and value.strip() else None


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
    kept = _claude_kept_record_uuids(transcript_path, items[last])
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


def _claude_kept_record_uuids(transcript_path: Path, summary: ClaudeTranscriptItem) -> list[str]:
    """Return the records a compaction kept outside ``summary``, in its snapshot's order."""
    summary_uuid = _claude_record_uuid(summary)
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


def _claude_read(parsed: TranscriptReadResult) -> TranscriptRead:
    """What the Claude parser read: records it couldn't decode, any trailing record it dropped,
    whether the byte limit stopped it, and the error when the transcript couldn't be opened."""
    read = TranscriptRead(
        undecodable=parsed.undecodable_records,
        replaced=parsed.invalid_utf8_records,
        complete=not parsed.dropped_trailing_record,
        os_error=parsed.os_error,
    )
    if parsed.byte_limit_reached:
        read.stop_early()
    return read


def _read_claude_transcript(
    transcript_path: Path, byte_offset: int = 0, byte_limit: int | None = None
) -> TranscriptReadResult:
    """Parse a transcript as the import does, from ``byte_offset`` and at most ``byte_limit``
    bytes past it."""
    return read_transcript_items_from_offset(
        transcript_path,
        byte_offset,
        start_line=0,
        agent_name="claude-native-ui",
        legacy_agent_messages=True,
        byte_limit=byte_limit,
    )


def _claude_summary_at(transcript_path: Path, offset: int, length: int) -> bool:
    """Whether the transcript line at ``offset`` parses to a compaction summary."""
    parsed = _read_claude_transcript(transcript_path, offset, length)
    return any(item.is_compact_summary for item in parsed.items)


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

    budgeted = not full_history and _over_read_budget(transcript_path)
    # Past the budget, a compacted transcript is read from its last summary, which the
    # agent resumes from, however small the budget; the turns that compaction kept before
    # the summary aren't read.
    byte_offset = (
        _last_start_offset(transcript_path, _CLAUDE_SUMMARY_MARKER, _claude_summary_at)
        if budgeted
        else 0
    )
    parsed = _read_claude_transcript(
        transcript_path, byte_offset, IMPORT_READ_BUDGET_BYTES if budgeted else None
    )
    # A large transcript has almost certainly compacted; by default import only what
    # the agent would still see (from the last compaction boundary). See
    # docs/session-compaction.md. A budgeted read is kept as read: it starts at the last
    # summary it could confirm, or at the beginning.
    source_items: Sequence[ClaudeTranscriptItem] = parsed.items
    if not full_history and not budgeted and _exceeds_compaction_trim_size(transcript_path):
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
    read = _claude_read(parsed)
    if not capped:
        raise_without_history("claude", session_id, read)
    return LocalSessionImport(
        source="claude",
        external_session_id=session_id,
        workspace=_claude_workspace(transcript_path, budgeted=budgeted),
        items=tuple(capped),
        native_title=_claude_native_title(transcript_path, budgeted=budgeted),
        trimmed=bool(byte_offset)
        or len(source_items) < len(parsed.items)
        or len(capped) < len(items),
        later_history_omitted=read.stopped_early,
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


_CODEX_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
# rollout-<timestamp>-<thread id>.jsonl; a reverted thread's new rollout adds _<rollout id>.
_CODEX_ROLLOUT_NAME_RE = re.compile(rf"^rollout-.+-({_CODEX_UUID})(?:_({_CODEX_UUID}))?\.jsonl$")


def _codex_rollout_ids(path: Path) -> tuple[str, str] | None:
    """``(thread id, rollout id)`` from a rollout filename; they differ only after a revert.

    Codex names every rollout for its thread, so a reverted thread's ``<thread>_<rollout>``
    file lists under the thread id.
    """
    match = _CODEX_ROLLOUT_NAME_RE.match(path.name)
    if match is None:
        return None
    thread_id, rollout_id = match.groups()
    return thread_id, rollout_id or thread_id


def _newest_codex_rollout(paths: Iterable[Path]) -> Path | None:
    """Return the most recently modified of ``paths``, skipping files that cannot be read."""
    selected: Path | None = None
    selected_mtime = 0.0
    for path in paths:
        try:
            modified_at = path.stat().st_mtime
        except OSError:
            continue
        if selected is None or modified_at > selected_mtime:
            selected = path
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


def _codex_state_db_version(path: Path) -> int:
    match = re.search(r"state_(\d+)\.sqlite$", path.name)
    return int(match.group(1)) if match else -1


def _codex_thread_row(home: Path, session_id: str) -> dict[str, object] | None:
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
                row = con.execute("SELECT * FROM threads WHERE id = ?", (session_id,)).fetchone()
            finally:
                con.close()
        except sqlite3.Error as exc:
            _logger.warning("Codex thread store %s could not be read: %s", db, exc)
            return None
        if row is not None:
            return dict(row)
    return None


def _codex_native_title(
    home: Path, session_id: str, thread_row: dict[str, object] | None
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
    homes: Sequence[Path], session_id: str, rollouts: Sequence[_CodexRolloutFile]
) -> tuple[Path, Path, dict[str, object] | None] | None:
    """Resolve the thread's newest rollout across Codex homes, preferring ``threads.rollout_path``.

    Returns that rollout, its home, and the home's thread row.
    """
    candidates_by_home: dict[Path, list[Path]] | None = None
    selected: tuple[Path, Path, dict[str, object] | None] | None = None
    selected_mtime = 0.0
    for home in homes:
        thread_row = _codex_thread_row(home, session_id)
        rollout_path = _codex_recorded_rollout(home, thread_row)
        if rollout_path is None:
            if candidates_by_home is None:
                # Native sessions have private homes; scan the catalog once, not per home.
                candidates_by_home = {}
                for rollout in rollouts:
                    if rollout.thread_id == session_id:
                        candidates_by_home.setdefault(rollout.home, []).append(rollout.path)
            rollout_path = _newest_codex_rollout(candidates_by_home.get(home, ()))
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


def _codex_located_thread(
    homes: Sequence[Path],
    session_id: str,
    rollouts: Sequence[_CodexRolloutFile],
    *,
    explicit_home: bool,
) -> tuple[str, Path, Path, dict[str, object] | None] | None:
    """``(thread_id, rollout, home, thread_row)`` for a Codex thread id or a native Omnigent id.

    The web UI shows Omnigent's session id, and a codex-native bridge records which
    thread serves it, so an id that names no thread is looked up there. A caller
    that names its Codex home asks for that home's threads only.
    """
    located = _codex_thread_location(homes, session_id, rollouts)
    if located is not None:
        return (session_id, *located)
    if explicit_home:
        return None
    selected: tuple[str, Path, Path, dict[str, object] | None] | None = None
    selected_mtime = 0.0
    for thread_id in sorted(_codex_native_thread_ids(session_id)):
        location = _codex_thread_location(homes, thread_id, rollouts)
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


def _codex_import_title(
    home: Path,
    thread_id: str,
    thread_row: dict[str, object] | None,
    items: Sequence[NewConversationItem],
) -> str | None:
    """The thread's custom title, or its thread-store title when no visible prompt was imported.

    A thread trimmed to its last compaction can hold no user message to name it.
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


def _codex_thread_archived(
    home: Path, thread_row: dict[str, object] | None, rollout_path: Path
) -> bool:
    """Whether Codex archived the thread: ``threads.archived`` or an archived_sessions/ rollout."""
    if thread_row is not None and thread_row.get("archived"):
        return True
    return (home / "archived_sessions").resolve() in rollout_path.resolve().parents


def _codex_rollout_records(
    path: Path,
    read: TranscriptRead,
    *,
    start: int = 0,
    end: int | None = None,
    byte_offset: int = 0,
    byte_limit: int | None = None,
) -> Iterator[tuple[int, dict[str, object]]]:
    """Yield ``(position, record)`` for each record of a rollout that the import reads.

    ``position`` counts every non-blank line before it, malformed ones included, so a record
    keeps the ordinal a fork's cutoff refers to. With ``end``, the rollout is read only up to
    that ordinal, and only the lines read are counted: damage past a fork's cutoff isn't part
    of the history the child inherits. A record whose type isn't a string is malformed; one
    without a dict payload has nothing to import. ``byte_offset`` and ``byte_limit`` bound
    the read as :func:`_transcript_lines` does.
    """
    lines = _transcript_lines(path, read, byte_offset=byte_offset, byte_limit=byte_limit)
    for position, line in enumerate(lines, start=start):
        # Paginated rollouts append records in ordinal order.
        ordinal = position if line.record is None else _codex_record_ordinal(line.record, position)
        if end is not None and ordinal >= end:
            break
        record = _count_line(line, read)
        if record is None:
            continue
        if not isinstance(record.get("type"), str):
            read.undecodable += 1
        elif isinstance(record.get("payload"), dict):
            yield position, record


def _codex_record_ordinal(record: dict[str, object], position: int) -> int:
    """A paginated record's ``ordinal``; legacy rollouts fall back to ``position``."""
    ordinal = record.get("ordinal")
    if isinstance(ordinal, int) and not isinstance(ordinal, bool):
        return ordinal
    return position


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


def _codex_base_rollout(
    homes: Sequence[Path], rollouts: Sequence[_CodexRolloutFile], rollout_id: str
) -> Path | None:
    """Return a fork base's newest rollout from the first home, in order, that holds it."""
    for home in homes:
        path = _newest_codex_rollout(
            rollout.path
            for rollout in rollouts
            if rollout.home == home and rollout.rollout_id == rollout_id
        )
        if path is not None:
            return path
    return None


def _codex_inherited_records(
    homes: Sequence[Path],
    rollouts: Sequence[_CodexRolloutFile],
    meta: dict[str, object],
    *,
    seen: set[str],
    read: TranscriptRead,
) -> Iterator[dict[str, object]]:
    """Yield inherited rollout records oldest first; each cutoff is capped by its descendant's.

    ``history_base.thread_id`` names the base rollout, and ``seen`` holds rollout ids so a
    cycle stops. Bases are looked up in ``homes`` in order, the fork's own home first. A
    missing or cyclic base is recorded in ``read``, so a fork with nothing else to import
    reads as unreadable rather than empty.
    """
    # (base rollout, cutoff, ordinal of its first record), nearest base first.
    lineage: list[tuple[Path, int, int]] = []
    base = _codex_history_base(meta)
    while base is not None:
        base_id, end = base
        if base_id in seen:
            read.unresolved_ancestry = True
            break
        seen.add(base_id)
        path = _codex_base_rollout(homes, rollouts, base_id)
        if path is None:
            read.unresolved_ancestry = True
            break
        base = _codex_history_base(_codex_rollout_meta(path))
        # A fork numbers its own records from its cutoff, which a legacy line position omits.
        first_ordinal = base[1] if base is not None else 0
        lineage.append((path, min(end, lineage[-1][1]) if lineage else end, first_ordinal))
    for path, end, first_ordinal in reversed(lineage):
        for _, record in _codex_rollout_records(path, read, start=first_ordinal, end=end):
            yield record


_CODEX_COMPACTION_FALLBACK_SUMMARY = "[Codex compaction — context was compacted in Codex]"


def _codex_compaction_item(payload: dict[str, object]) -> NewConversationItem | None:
    """Carry a ``compacted`` record as a compaction item, as a live codex-native session does."""
    history = payload.get("replacement_history")
    if not isinstance(history, list):
        return None
    messages = [entry for entry in history if isinstance(entry, dict)]
    if not messages:
        return None
    summary = payload.get("message")
    data: dict[str, object] = {
        "summary": (
            summary.strip()
            if isinstance(summary, str) and summary.strip()
            else _CODEX_COMPACTION_FALLBACK_SUMMARY
        ),
        # Placeholder; the import route anchors it to the item stored before it.
        "last_item_id": "codex:compaction",
        "token_count": 0,
        "compacted_messages": messages,
    }
    window_id = payload.get("window_id")
    if isinstance(window_id, (int, str)) and not isinstance(window_id, bool):
        data["window_id"] = window_id
    return NewConversationItem(
        type="compaction",
        response_id="codex:compaction",
        data=parse_item_data("compaction", data),
    )


def _codex_items_from_records(
    records: Iterable[dict[str, object]],
    read: TranscriptRead,
) -> tuple[list[NewConversationItem], str | None]:
    """Convert rollout records to items; also returns the last recorded cwd.

    A response item without a string type, or a message without a string role, is
    malformed and counted in ``read``. Anything the import doesn't convert is skipped.
    """
    workspace: str | None = None
    turn_id = "history"
    items: list[NewConversationItem] = []
    for record in records:
        payload = cast(dict[str, object], record["payload"])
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
                items.append(compaction)
        elif kind == "response_item":
            if not isinstance(payload.get("type"), str) or (
                payload.get("type") == "message" and not isinstance(payload.get("role"), str)
            ):
                read.undecodable += 1
                continue
            item = _codex_response_item(payload, response_id=f"codex:{turn_id}")
            if item is not None:
                items.append(item)
    return items, workspace


_CODEX_SESSION_META_MARKER = re.compile(rb'"type":\s*"session_meta"')
_CODEX_TURN_CONTEXT_MARKER = re.compile(rb'"type":\s*"turn_context"')


def _codex_last_record_before(
    rollout_path: Path, marker: re.Pattern[bytes], kind: str, offset: int
) -> dict[str, object] | None:
    """The last ``kind`` record before byte ``offset``, as the rollout reader reads it.

    Only the lines :func:`_marked_lines` finds within the read budget are read, from the
    last; ``None`` when none of them is one.
    """
    lines, _ = _marked_lines(rollout_path, marker, last_first=True, end=offset)
    for start, length in lines:
        found = next(
            _codex_rollout_records(
                rollout_path, TranscriptRead(), byte_offset=start, byte_limit=length
            ),
            None,
        )
        if found is not None and found[1].get("type") == kind:
            return found[1]
    return None


def _codex_compaction_at(rollout_path: Path, offset: int, length: int) -> bool:
    """Whether the rollout line at ``offset`` converts to a compaction item."""
    read = TranscriptRead()
    records = _codex_rollout_records(rollout_path, read, byte_offset=offset, byte_limit=length)
    items, _ = _codex_items_from_records((record for _, record in records), read)
    return any(item.type == "compaction" for item in items)


def _codex_has_visible_history(items: Sequence[NewConversationItem]) -> bool:
    """Whether a Codex session has anything beyond its injected context.

    Codex records hidden context (AGENTS.md, environment) as user messages before the
    first prompt, so a session closed without one holds only those and would import as a
    blank session. A compaction baseline counts as history even when its summary is hidden.
    """
    return any(
        item.response_id == "codex:compaction"
        or not (isinstance(item.data, MessageData) and item.data.is_meta)
        for item in items
    )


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
    """Load one Codex thread, by thread id or by the Omnigent id of a native session.

    Reads the thread-store rollout, the fork history it inherits and its compaction items.
    """
    homes = _codex_storage_homes(codex_home)
    rollouts = _codex_rollout_candidates(homes)
    located = _codex_located_thread(
        homes, session_id, rollouts, explicit_home=codex_home is not None
    )
    if located is None:
        raise SessionImportNotFoundError(f"Codex session {session_id!r} was not found")
    thread_id, rollout_path, home, thread_row = located

    byte_offset, byte_limit = 0, None
    head: dict[str, object] = {}
    if _over_read_budget(rollout_path):
        # The first record, read within the budget, says whether the session is a fork. A
        # session_meta longer than that isn't read, and the session isn't taken for one.
        first_record = next(
            _codex_rollout_records(
                rollout_path, TranscriptRead(), byte_limit=IMPORT_READ_BUDGET_BYTES
            ),
            None,
        )
        if first_record is not None and first_record[1].get("type") == "session_meta":
            head = cast(dict[str, object], first_record[1]["payload"])
        # Past the budget, the read starts at the last compaction, as an import over the
        # caps does. A fork without one still reads all the history it inherits, so the
        # budget can't bound its read; it reads whole rather than lose its latest turns.
        byte_offset = _last_start_offset(
            rollout_path, _CODEX_COMPACTION_MARKER, _codex_compaction_at
        )
        if byte_offset or _codex_history_base(head) is None:
            byte_limit = IMPORT_READ_BUDGET_BYTES
    read = TranscriptRead()
    own_records = (
        record
        for _, record in _codex_rollout_records(
            rollout_path, read, byte_offset=byte_offset, byte_limit=byte_limit
        )
    )
    first = next(own_records, None)
    meta: dict[str, object] = (
        cast(dict[str, object], first["payload"])
        if first is not None and first.get("type") == "session_meta"
        else {}
    )
    own_ids = _codex_rollout_ids(rollout_path)
    inherited = _codex_inherited_records(
        _unique_paths((home, *homes)),
        rollouts,
        meta,
        seen={own_ids[1] if own_ids is not None else thread_id},
        read=read,
    )
    # A read from a compaction starts past the records that set its workspace and turn
    # id, so the last of each before it goes first. One the lookup doesn't find within
    # the budget is left out, and the read's own records decide that value.
    preceding: list[dict[str, object]] = []
    if byte_offset:
        for marker, kind in (
            (_CODEX_SESSION_META_MARKER, "session_meta"),
            (_CODEX_TURN_CONTEXT_MARKER, "turn_context"),
        ):
            record = _codex_last_record_before(rollout_path, marker, kind, byte_offset)
            if record is not None:
                preceding.append(record)
    items, workspace = _codex_items_from_records(
        chain(preceding, inherited, [] if first is None else [first], own_records), read
    )
    capped = _items_within_import_cap(items)
    if not _codex_has_visible_history(capped):
        raise_without_history("codex", session_id, read)
    return LocalSessionImport(
        source="codex",
        external_session_id=thread_id,
        workspace=workspace,
        items=tuple(capped),
        native_title=_codex_import_title(home, thread_id, thread_row, capped),
        archived=_codex_thread_archived(home, thread_row, rollout_path),
        trimmed=bool(byte_offset) or len(capped) < len(items),
        later_history_omitted=read.stopped_early,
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


def _qwen_active_branch(
    records: list[dict[str, object]], read: TranscriptRead, *, starts_mid_file: bool = False
) -> list[dict[str, object]]:
    """Return Qwen records on the current leaf's root-to-leaf path.

    A duplicate id, a cycle or a missing parent leaves no path to read; that is
    recorded in ``read`` rather than read as an empty transcript. With
    ``starts_mid_file`` the records are the transcript's end: a parent before them ends
    the path there, and ``read`` records that earlier history was left out, as it does
    for a transcript without parent links.
    """
    linked = [record for record in records if isinstance(record.get("uuid"), str)]
    if not linked or all("parentUuid" not in record for record in linked):
        if starts_mid_file:
            read.earlier_history_omitted = True
        return records
    by_id = {record["uuid"]: record for record in linked}
    if len(by_id) != len(linked):
        read.unresolved_ancestry = True
        return []

    branch: list[dict[str, object]] = []
    current = linked[-1]
    seen: set[str] = set()
    while True:
        record_id = current["uuid"]
        if not isinstance(record_id, str) or record_id in seen:
            read.unresolved_ancestry = True
            return []
        seen.add(record_id)
        branch.append(current)
        parent_id = current.get("parentUuid")
        if parent_id is None:
            branch.reverse()
            return branch
        if starts_mid_file and isinstance(parent_id, str) and parent_id not in by_id:
            read.earlier_history_omitted = True
            branch.reverse()
            return branch
        if not isinstance(parent_id, str) or parent_id not in by_id:
            read.unresolved_ancestry = True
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

    read = TranscriptRead()
    # Past the budget only the transcript's end is read: the current branch ends there.
    byte_offset, byte_limit = _tail_window(transcript_path)
    records: list[dict[str, object]] = []
    for _, record in _transcript_records(
        transcript_path, read, byte_offset=byte_offset, byte_limit=byte_limit
    ):
        if not isinstance(record.get("type"), str):
            read.undecodable += 1
        records.append(record)

    workspace: str | None = None
    items: list[NewConversationItem] = []
    branch = _qwen_active_branch(records, read, starts_mid_file=bool(byte_offset))
    for record_number, record in enumerate(branch, start=1):
        if workspace is None:
            cwd = record.get("cwd")
            if isinstance(cwd, str) and cwd.strip():
                workspace = cwd.strip()
        data = _qwen_message_data(record)
        if data is None:
            continue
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
        raise_without_history("qwen", session_id, read)
    return LocalSessionImport(
        source="qwen",
        external_session_id=_qwen_session_locator(transcript_path),
        workspace=workspace,
        items=tuple(items),
        earlier_history_omitted=read.earlier_history_omitted,
    )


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
    read = TranscriptRead()
    # Past the budget only the transcript's end is read, and what came before is left out.
    byte_offset, byte_limit = _tail_window(transcript_path)
    read.earlier_history_omitted = bool(byte_offset)
    messages: list[KiroConversationMessage] = []
    try:
        for line, record in _transcript_records(
            transcript_path, read, byte_offset=byte_offset, byte_limit=byte_limit
        ):
            if not isinstance(record.get("kind"), str):
                read.undecodable += 1
            elif (message := parse_kiro_jsonl_line(line)) is not None:
                messages.append(message)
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
        raise_without_history("kiro", session_id, read)
    return LocalSessionImport(
        source="kiro",
        external_session_id=session_id,
        workspace=workspace or None,
        items=items,
        earlier_history_omitted=read.earlier_history_omitted,
    )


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


def _pi_active_branch(
    records: list[dict[str, object]], read: TranscriptRead, *, starts_mid_file: bool = False
) -> list[dict[str, object]]:
    """Return Pi entries on the current leaf's root-to-leaf path.

    A duplicate id, a cycle or a missing parent is recorded in ``read``, so the branch
    reads as unreadable rather than empty. With ``starts_mid_file`` the entries are the
    transcript's end, after its header: a parent before them ends the path there, and
    ``read`` records that earlier history was left out, as it does for a linear
    transcript.
    """
    header = next((record for record in records if record.get("type") == "session"), {})
    version = header.get("version")
    if not isinstance(version, int) or version < 2:
        if starts_mid_file:
            read.earlier_history_omitted = True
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
            if entry.get("type") == "compaction" and starts_mid_file:
                # Its entry index counts from the file's start, which a window doesn't hold,
                # so it has no boundary there and converts to nothing.
                entry.pop("firstKeptEntryId", None)
            elif entry.get("type") == "compaction":
                kept_index = entry.get("firstKeptEntryIndex")
                if type(kept_index) is int and 0 < kept_index <= index:
                    entry["firstKeptEntryId"] = f"legacy-{kept_index}"
            migrated.append(entry)
            legacy_parent_id = legacy_entry_id
        records = migrated
    entries = [
        record
        for record in records
        if record.get("type") != "session" and isinstance(record.get("id"), str)
    ]
    if not entries:
        if starts_mid_file:
            read.earlier_history_omitted = True
        return []
    if all("parentId" not in entry for entry in entries):
        if starts_mid_file:
            read.earlier_history_omitted = True
        return entries
    by_id = {entry["id"]: entry for entry in entries}
    if len(by_id) != len(entries):
        read.unresolved_ancestry = True
        return []
    branch: list[dict[str, object]] = []
    current = entries[-1]
    seen: set[str] = set()
    while True:
        entry_id = current["id"]
        if not isinstance(entry_id, str) or entry_id in seen:
            read.unresolved_ancestry = True
            return []
        seen.add(entry_id)
        branch.append(current)
        parent_id = current.get("parentId")
        if parent_id is None:
            branch.reverse()
            return branch
        if starts_mid_file and isinstance(parent_id, str) and parent_id not in by_id:
            read.earlier_history_omitted = True
            branch.reverse()
            return branch
        if not isinstance(parent_id, str) or parent_id not in by_id:
            read.unresolved_ancestry = True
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
    branch: list[dict[str, object]],
    index: int,
    entry_positions: dict[str, int],
    *,
    window_ids: frozenset[str] | None = None,
) -> tuple[NewConversationItem, ...]:
    """Keep a checkpoint alongside history for the shared native resume converter.

    ``window_ids`` are the entry ids of a read from the transcript's end whose branch
    goes back further: a kept range that starts at an id outside them starts before the
    window, so the checkpoint keeps the entries of it the window holds.
    """
    checkpoint = branch[index]
    summary = checkpoint.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return ()
    if not entry_positions:
        for position, record in enumerate(branch):
            # Index once; unlinked transcripts can repeat ids, and the first wins.
            entry_positions.setdefault(cast(str, record["id"]), position)
    first_kept = checkpoint.get("firstKeptEntryId")
    kept_index = entry_positions.get(first_kept) if isinstance(first_kept, str) else None
    if (
        kept_index is None
        and window_ids is not None
        and isinstance(first_kept, str)
        and first_kept not in window_ids
    ):
        kept_index = 0
    # A damaged boundary cannot justify discarding any of the readable history.
    if kept_index is None or kept_index > index:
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


def load_pi_session(
    session_id: str,
    *,
    pi_home: Path | None = None,
    source: ImportSource = "pi",
) -> LocalSessionImport:
    """Load the active branch of one Pi-format coding-agent JSONL session.

    omp writes the same transcript format Pi does, so :func:`load_omp_session`
    delegates here with ``source="omp"`` and an omp home; only the home
    directory, the error label and the transcript's leading record differ.
    """
    # omp is a pi-coding-agent fork: it reads the same PI_CODING_AGENT_DIR override
    # and writes the same transcript format, so the only differences are the default
    # home (``~/.omp/agent`` vs ``~/.pi/agent``) and the error label.
    default_home = Path.home() / (".omp" if source == "omp" else ".pi") / "agent"
    label = "omp" if source == "omp" else "Pi"
    configured_home = os.environ.get("PI_CODING_AGENT_DIR")
    home = pi_home or (Path(configured_home).expanduser() if configured_home else None)
    root = (home or default_home) / "sessions"
    if not _is_safe_pi_import_session_id(session_id):
        raise SessionImportNotFoundError(f"{label} session {session_id!r} was not found")
    matches = [
        path
        for path in root.rglob("*.jsonl")
        if path.is_file() and _pi_session_id_from_path(path) == session_id
    ]
    if not matches:
        raise SessionImportNotFoundError(f"{label} session {session_id!r} was not found")
    if len(matches) > 1:
        raise SessionImportNotFoundError(
            f"{label} session {session_id!r} is ambiguous across projects"
        )
    transcript_path = matches[0]
    read = TranscriptRead()
    records: list[dict[str, object]] = []
    # Past the budget only the transcript's end is read, where the current branch ends;
    # the header that names the session and its workspace is read first, within the budget.
    # An omp transcript leads with a ``title`` record, so scan past non-``session``
    # records for the header instead of assuming it is the very first one.
    byte_offset, byte_limit = _tail_window(transcript_path)
    if byte_offset:
        header_read = TranscriptRead()
        first_session = next(
            (
                record
                for _, record in _transcript_records(
                    transcript_path, header_read, byte_limit=IMPORT_READ_BUDGET_BYTES
                )
                if record.get("type") == "session"
            ),
            None,
        )
        if first_session is None and header_read.stopped_early:
            raise_without_history(source, session_id, header_read)
        if first_session is not None:
            records.append(first_session)
    for _, record in _transcript_records(
        transcript_path, read, byte_offset=byte_offset, byte_limit=byte_limit
    ):
        message = record.get("message")
        if not isinstance(record.get("type"), str):
            read.undecodable += 1
        elif record.get("type") == "message" and not (
            isinstance(message, dict) and isinstance(message.get("role"), str)
        ):
            # The message is converted by its role, so without a string one it can't be read.
            read.undecodable += 1
        records.append(record)
    header = next((record for record in records if record.get("type") == "session"), {})
    if header.get("id") != session_id:
        raise SessionImportNotFoundError(
            f"{label} session {session_id!r} has mismatched transcript metadata"
        )
    native_title = None
    title_record = next(
        (
            record
            for record in records
            if record.get("type") == "title" and isinstance(record.get("title"), str)
        ),
        None,
    )
    if title_record is not None:
        native_title = title_record["title"]
    if native_title is None and byte_offset and source == "omp":
        # A budgeted tail read starts past the transcript's head, where an omp
        # ``title`` record lives (Pi writes no leading title). Scan the leading
        # records for it so the title survives a budgeted import; bounded so a
        # large head is never parsed.
        native_title = _pi_leading_title(transcript_path)
    workspace_value = header.get("cwd")
    workspace = workspace_value.strip() if isinstance(workspace_value, str) else None
    branch = _pi_active_branch(records, read, starts_mid_file=bool(byte_offset))
    # A compaction can keep entries from before the window the branch was cut at.
    window_ids = (
        frozenset(
            record["id"]
            for record in records
            if record.get("type") != "session" and isinstance(record.get("id"), str)
        )
        if read.earlier_history_omitted
        else None
    )
    entry_positions: dict[str, int] = {}
    items = tuple(
        item
        for index, record in enumerate(branch)
        for item in (
            _pi_compaction_item(branch, index, entry_positions, window_ids=window_ids)
            if record.get("type") == "compaction"
            else _pi_message_items(record)
        )
    )
    if not items:
        raise_without_history(source, session_id, read)
    return LocalSessionImport(
        source=source,
        external_session_id=session_id,
        workspace=workspace or None,
        items=items,
        earlier_history_omitted=read.earlier_history_omitted,
        native_title=native_title,
    )


def load_omp_session(
    session_id: str,
    *,
    omp_home: Path | None = None,
) -> LocalSessionImport:
    """Load the active branch of one omp (oh-my-pi) JSONL session.

    omp is a pi-coding-agent fork: it writes the same transcript format Pi
    does, so this delegates to :func:`load_pi_session` with ``source="omp"``.
    The only differences are the default home (``~/.omp/agent``) and the
    error label; both live in :func:`load_pi_session`.
    """
    return load_pi_session(session_id, pi_home=omp_home, source="omp")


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
    # Past the budget only the log's end is read, and what came before is left out. Its
    # lines keep their numbers, which the items' ids carry.
    byte_offset, byte_limit = _tail_window(wire_path)
    wire = read_kimi_wire_result(
        wire_path,
        0,
        byte_offset=byte_offset,
        first_line=_lines_before(wire_path, byte_offset) if byte_offset else 0,
        byte_limit=byte_limit,
    )
    read = TranscriptRead(
        undecodable=wire.undecodable,
        replaced=wire.invalid_utf8,
        complete=wire.complete,
        os_error=wire.os_error,
        earlier_history_omitted=bool(byte_offset),
    )
    if wire.byte_limit_reached:
        read.stop_early()
    mirrored = wire.items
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
        raise_without_history("kimi", session_id, read)
    return LocalSessionImport(
        source="kimi",
        external_session_id=session_id,
        workspace=workspace or None,
        items=items,
        earlier_history_omitted=read.earlier_history_omitted,
    )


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
    read: TranscriptRead,
) -> tuple[NewConversationItem, ...]:
    """Normalize one v2 ``Session.Message.Info`` while preserving content order.

    A message or block without a string type is malformed and counted in ``read``.
    """
    message_type = message.get("type")
    if not isinstance(message_type, str):
        read.undecodable += 1
        return ()
    if message_type not in {"user", "assistant"}:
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
            read.undecodable += 1
            continue
        block_type = block.get("type")
        if not isinstance(block_type, str):
            read.undecodable += 1
        elif block_type == "text":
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
    read = TranscriptRead()
    converted: list[NewConversationItem] = []
    for message_number, message in enumerate(messages, start=1):
        if not isinstance(message, dict):
            read.undecodable += 1
            continue
        converted.extend(
            _opencode_message_items(message, message_number=message_number, read=read)
        )
    if not converted:
        raise_without_history("opencode", session_id, read)
    workspace = session.directory.strip() if session.directory else None
    native_title = session.title.strip() if session.title and session.title.strip() else None
    return LocalSessionImport(
        source="opencode",
        external_session_id=session_id,
        workspace=workspace or None,
        items=tuple(converted),
        native_title=native_title,
    )


def load_local_session(
    source: ImportSource, session_id: str, *, full_history: bool = False
) -> LocalSessionImport:
    """Load one local session from the selected first-party harness.

    Shared by ``omnigent import`` and the host's import handler. A history over
    :data:`IMPORT_MAX_ITEMS` keeps its first items (after any compaction trim
    the harness loader applied). A Claude or Codex transcript is read no further than
    :data:`IMPORT_READ_BUDGET_BYTES`, and one the budget stopped ends with a notice that
    later history was left out. A Qwen, Pi, Kiro or Kimi transcript is read only that
    far back from its end, and one whose history goes back further starts with a notice
    that earlier history was left out. ``full_history`` keeps a large Claude Code
    session whole; other harnesses ignore it.
    """
    return _cap_session_items(
        _load_uncapped_local_session(source, session_id, full_history=full_history)
    )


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
    if source == "omp":
        return load_omp_session(session_id)
    if source == "kimi":
        return load_kimi_session(session_id)
    if source == "opencode":
        return load_opencode_session(session_id)
    raise ValueError(f"Unsupported import source: {source}")


__all__ = [
    "IMPORT_MAX_ITEMS",
    "IMPORT_READ_BUDGET_BYTES",
    "IMPORT_TRIMMED_NOTICE_CODE",
    "cap_import_items",
    "list_recent_local_session_ids",
    "load_claude_session",
    "load_codex_session",
    "load_kimi_session",
    "load_kiro_session",
    "load_local_session",
    "load_omp_session",
    "load_opencode_session",
    "load_pi_session",
    "load_qwen_session",
]
