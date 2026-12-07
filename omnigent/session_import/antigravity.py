"""Read and normalize local Antigravity (``agy``) CLI conversation databases."""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import sqlite3
import tempfile
import urllib.parse
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from omnigent.entities import NewConversationItem, parse_item_data
from omnigent.session_import.models import (
    MAX_EXTERNAL_SESSION_ID_LENGTH,
    LocalSessionImport,
    SessionImportNotFoundError,
    bounded_response_id,
)

# CortexStepType enum values persisted in Antigravity's per-conversation SQLite DBs.
_STEP_TYPE_USER_INPUT = 14
_STEP_TYPE_PLANNER_RESPONSE = 15

# CortexStep protobuf field numbers (step_format == 0).
_FIELD_STEP_USER_INPUT = 19
_FIELD_STEP_PLANNER_RESPONSE = 20

# UserInput submessage fields.
_FIELD_USER_RESPONSE = 2
_FIELD_USER_ITEMS = 3
_FIELD_TEXT_OR_SCOPE_ITEM_CHUNK = 1

# PlannerResponse submessage fields.
_FIELD_PLANNER_RESPONSE_TEXT = 1
_FIELD_PLANNER_MODIFIED_RESPONSE = 8

# TrajectoryMetadata submessage fields (trajectory_metadata_blob).
_FIELD_META_WORKSPACES = 1
_FIELD_WORKSPACE_FOLDER_URI = 1
_FIELD_WORKSPACE_GIT_ROOT_URI = 2

_SAFE_SESSION_ID_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
_FRACTIONAL_SECONDS_RE = re.compile(r"(\.\d{6})\d+")
_WINDOWS_DRIVE_URI_PATH_RE = re.compile(r"^/([A-Za-z]:/)")
_ANTIGRAVITY_AGENT_NAME = "antigravity-native-ui"
_MAX_IMPORT_TITLE_LENGTH = 512
_MAX_IMPORT_WORKSPACE_LENGTH = 2048


class _ProtoDecodeError(ValueError):
    """Raised when a protobuf wire buffer is truncated or uses an unknown wire type."""


@dataclass(frozen=True)
class _SummaryMetadata:
    """Subset of one ``conversation_summaries`` row needed for listing and loading."""

    title: str | None
    workspace: str | None
    step_count: int | None
    recency: float | None
    is_subagent: bool | None


def resolve_antigravity_home(antigravity_home: Path | None = None) -> Path:
    """Return the directory holding Antigravity's ``conversations/`` and summary index."""
    if antigravity_home is not None:
        return antigravity_home.expanduser()
    return Path.home() / ".gemini" / "antigravity-cli"


def _is_safe_session_id(session_id: str) -> bool:
    """Validate *session_id* against path traversal and the import API length limit."""
    return (
        bool(session_id)
        and len(session_id) <= MAX_EXTERNAL_SESSION_ID_LENGTH
        and ".." not in session_id
        and _SAFE_SESSION_ID_RE.fullmatch(session_id) is not None
    )


def _is_confined_regular_file(path: Path, root: Path) -> bool:
    """Return whether *path* is a non-symlink regular file confined inside *root*."""
    if path.is_symlink() or not path.is_file():
        return False
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


@contextlib.contextmanager
def _open_readonly_sqlite(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Open *db_path* read-only without modifying or locking the source directory.

    Falls back to a writable temporary snapshot of ``.db`` + optional ``-wal``
    when SQLite refuses ``?mode=ro`` directly (e.g. a WAL-mode database in a
    read-only directory without a ``-shm`` index).
    """
    resolved = db_path.resolve()
    uri = f"{resolved.as_uri()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        except Exception:
            conn.close()
            raise
    except sqlite3.OperationalError:
        with tempfile.TemporaryDirectory(prefix="omnigent-agy-import-") as tmp_dir:
            tmp_root = Path(tmp_dir)
            snapshot = tmp_root / resolved.name
            # copyfile avoids carrying read-only source bits (e.g. 0o444) onto the temp copy.
            shutil.copyfile(resolved, snapshot)
            wal_sibling = Path(f"{resolved}-wal")
            if wal_sibling.is_file() and not wal_sibling.is_symlink():
                with contextlib.suppress(OSError):
                    shutil.copyfile(wal_sibling, tmp_root / wal_sibling.name)
            snap_conn = sqlite3.connect(snapshot, timeout=5.0)
            try:
                yield snap_conn
            finally:
                snap_conn.close()
        return

    try:
        yield conn
    finally:
        conn.close()


def _decode_varint(buf: bytes, offset: int) -> tuple[int, int]:
    """Decode an unsigned protobuf varint starting at *offset*."""
    value = 0
    shift = 0
    length = len(buf)
    while offset < length and shift < 70:
        byte = buf[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, offset
        shift += 7
    raise _ProtoDecodeError("truncated or malformed varint")


def _iter_proto_fields(buf: bytes) -> Iterator[tuple[int, int, int | bytes]]:
    """Yield ``(field_number, wire_type, value)`` triples from raw protobuf bytes."""
    offset = 0
    length = len(buf)
    while offset < length:
        tag, offset = _decode_varint(buf, offset)
        field_number = tag >> 3
        wire_type = tag & 0x07
        if field_number <= 0:
            raise _ProtoDecodeError("invalid protobuf field number")
        if wire_type == 0:
            val, offset = _decode_varint(buf, offset)
            yield field_number, wire_type, val
        elif wire_type == 1:
            if offset + 8 > length:
                raise _ProtoDecodeError("truncated 64-bit field")
            yield field_number, wire_type, buf[offset : offset + 8]
            offset += 8
        elif wire_type == 2:
            size, offset = _decode_varint(buf, offset)
            if offset + size > length:
                raise _ProtoDecodeError("truncated length-delimited field")
            yield field_number, wire_type, buf[offset : offset + size]
            offset += size
        elif wire_type == 5:
            if offset + 4 > length:
                raise _ProtoDecodeError("truncated 32-bit field")
            yield field_number, wire_type, buf[offset : offset + 4]
            offset += 4
        else:
            raise _ProtoDecodeError(f"unsupported wire type {wire_type}")


def _decode_utf8(raw: object) -> str | None:
    """Decode *raw* protobuf bytes as UTF-8, returning ``None`` on failure."""
    if not isinstance(raw, bytes):
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _decode_user_input_proto(payload: bytes) -> str | None:
    """Extract user text from a ``UserInput`` protobuf submessage."""
    direct: str | None = None
    item_chunks: list[str] = []
    for field_number, wire_type, value in _iter_proto_fields(payload):
        if wire_type != 2 or not isinstance(value, bytes):
            continue
        if field_number == _FIELD_USER_RESPONSE:
            decoded = _decode_utf8(value)
            if decoded is not None:
                direct = decoded
        elif field_number == _FIELD_USER_ITEMS:
            with contextlib.suppress(_ProtoDecodeError):
                for sub_field, sub_wire, sub_val in _iter_proto_fields(value):
                    if sub_field == _FIELD_TEXT_OR_SCOPE_ITEM_CHUNK and sub_wire == 2:
                        chunk = _decode_utf8(sub_val)
                        if chunk:
                            item_chunks.append(chunk)
    if direct and direct.strip():
        return direct
    joined = "".join(item_chunks)
    return joined if joined.strip() else None


def _decode_planner_response_proto(payload: bytes) -> str | None:
    """Extract assistant text from a ``PlannerResponse`` protobuf submessage."""
    response: str | None = None
    modified: str | None = None
    for field_number, wire_type, value in _iter_proto_fields(payload):
        if wire_type != 2 or not isinstance(value, bytes):
            continue
        if field_number == _FIELD_PLANNER_MODIFIED_RESPONSE:
            decoded = _decode_utf8(value)
            if decoded is not None:
                modified = decoded
        elif field_number == _FIELD_PLANNER_RESPONSE_TEXT:
            decoded = _decode_utf8(value)
            if decoded is not None:
                response = decoded
    if modified and modified.strip():
        return modified
    if response and response.strip():
        return response
    return None


def _decode_step_json(step_type: int, payload: bytes) -> tuple[str, str] | None:
    """Fallback decoder when a step payload is serialized as JSON."""
    try:
        parsed = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    if step_type == _STEP_TYPE_USER_INPUT:
        user_input = parsed.get("userInput")
        if not isinstance(user_input, dict):
            return None
        direct = user_input.get("userResponse")
        if isinstance(direct, str) and direct.strip():
            return ("user", direct)
        items = user_input.get("items")
        if isinstance(items, list):
            chunks = [
                entry["text"]
                for entry in items
                if isinstance(entry, dict) and isinstance(entry.get("text"), str)
            ]
            joined = "".join(chunks)
            if joined.strip():
                return ("user", joined)
        return None
    if step_type == _STEP_TYPE_PLANNER_RESPONSE:
        planner = parsed.get("plannerResponse")
        if not isinstance(planner, dict):
            return None
        for key in ("modifiedResponse", "response"):
            text = planner.get(key)
            if isinstance(text, str) and text.strip():
                return ("assistant", text)
    return None


def _decode_step_message(step_type: int, payload: object) -> tuple[str, str] | None:
    """Return ``(role, text)`` for visible user/assistant steps, else ``None``."""
    if step_type not in {_STEP_TYPE_USER_INPUT, _STEP_TYPE_PLANNER_RESPONSE}:
        return None
    if isinstance(payload, str):
        raw = payload.encode("utf-8")
    elif isinstance(payload, (bytes, bytearray, memoryview)):
        raw = bytes(payload)
    else:
        return None
    if not raw:
        return None

    # Try JSON when payload looks like a JSON object, falling through to protobuf if
    # JSON decoding fails (protobuf wire bytes can begin with 0x0a/0x20 + '{').
    if raw.lstrip().startswith(b"{"):
        json_decoded = _decode_step_json(step_type, raw)
        if json_decoded is not None:
            return json_decoded

    target_field = (
        _FIELD_STEP_USER_INPUT
        if step_type == _STEP_TYPE_USER_INPUT
        else _FIELD_STEP_PLANNER_RESPONSE
    )
    chunks: list[bytes] = []
    try:
        for field_number, wire_type, value in _iter_proto_fields(raw):
            if field_number == target_field and wire_type == 2 and isinstance(value, bytes):
                chunks.append(value)
        if not chunks:
            return None
        merged = b"".join(chunks)
        if step_type == _STEP_TYPE_USER_INPUT:
            text = _decode_user_input_proto(merged)
            return ("user", text) if text else None
        text = _decode_planner_response_proto(merged)
        return ("assistant", text) if text else None
    except _ProtoDecodeError:
        return None


def _workspace_from_uri(uri: object) -> str | None:
    """Convert a ``file://`` workspace URI into a local filesystem path."""
    if not isinstance(uri, str):
        return None
    stripped = uri.strip()
    if not stripped:
        return None
    parsed = urllib.parse.urlparse(stripped)
    if parsed.scheme.lower() != "file":
        return None
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        return None
    decoded = urllib.parse.unquote(parsed.path)
    # Normalize Windows drive-letter URIs (/C:/... or /C%3A/...) without double-unquoting.
    local_path = _WINDOWS_DRIVE_URI_PATH_RE.sub(r"\1", decoded)
    if not local_path or not local_path.strip():
        return None
    if len(local_path) > _MAX_IMPORT_WORKSPACE_LENGTH:
        return None
    return local_path


def _workspace_from_uris_json(raw: object) -> str | None:
    """Return the first local workspace path from a JSON-encoded URI list."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        uris = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(uris, list):
        return None
    for entry in uris:
        workspace = _workspace_from_uri(entry)
        if workspace:
            return workspace
    return None


def _workspace_from_trajectory_metadata(conn: sqlite3.Connection) -> str | None:
    """Extract a local workspace path from ``trajectory_metadata_blob`` if present."""
    try:
        row = conn.execute(
            "SELECT data FROM trajectory_metadata_blob WHERE id = 'main' LIMIT 1"
        ).fetchone()
    except sqlite3.Error:
        return None
    if not row or not isinstance(row[0], (bytes, bytearray, memoryview)):
        return None
    with contextlib.suppress(_ProtoDecodeError):
        for field_number, wire_type, value in _iter_proto_fields(bytes(row[0])):
            if (
                field_number != _FIELD_META_WORKSPACES
                or wire_type != 2
                or not isinstance(value, bytes)
            ):
                continue
            folder_uri: str | None = None
            git_uri: str | None = None
            with contextlib.suppress(_ProtoDecodeError):
                for sub_field, sub_wire, sub_val in _iter_proto_fields(value):
                    if sub_wire != 2:
                        continue
                    if sub_field == _FIELD_WORKSPACE_FOLDER_URI:
                        folder_uri = _workspace_from_uri(_decode_utf8(sub_val))
                    elif sub_field == _FIELD_WORKSPACE_GIT_ROOT_URI:
                        git_uri = _workspace_from_uri(_decode_utf8(sub_val))
            if folder_uri:
                return folder_uri
            if git_uri:
                return git_uri
    return None


def _parse_iso_timestamp(raw: object) -> float | None:
    """Parse an Antigravity SQLite ISO timestamp (including 9-digit nanoseconds) to epoch."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    normalized = _FRACTIONAL_SECONDS_RE.sub(r"\1", text)
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    # Antigravity writes Go's zero time (0001-01-01) for conversations with no turns.
    if dt.year <= 1970:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _parse_summary_row(
    row: tuple[object, ...],
    *,
    has_step_count: bool,
    has_subagent_cols: bool,
) -> _SummaryMetadata:
    """Normalize one ``conversation_summaries`` row while respecting schema evolution."""
    raw_title = row[1]
    stripped_title = raw_title.strip() if isinstance(raw_title, str) else ""
    title = stripped_title[:_MAX_IMPORT_TITLE_LENGTH] if stripped_title else None
    workspace = _workspace_from_uris_json(row[2])
    step_count: int | None = None
    if has_step_count and isinstance(row[3], int):
        step_count = row[3]

    user_ts = _parse_iso_timestamp(row[5])
    mod_ts = _parse_iso_timestamp(row[4])
    if user_ts is not None and mod_ts is not None:
        recency: float | None = max(user_ts, mod_ts)
    else:
        recency = user_ts if user_ts is not None else mod_ts

    is_subagent: bool | None = None
    if has_subagent_cols:
        parent_id = row[6]
        nesting_depth = row[7]
        is_subagent = (isinstance(parent_id, str) and bool(parent_id.strip())) or (
            isinstance(nesting_depth, int) and nesting_depth > 0
        )
    return _SummaryMetadata(
        title=title,
        workspace=workspace,
        step_count=step_count,
        recency=recency,
        is_subagent=is_subagent,
    )


def _summary_query_spec(conn: sqlite3.Connection) -> tuple[str, bool, bool] | None:
    """Return ``(select_clause, has_step_count, has_subagent_cols)`` for summaries."""
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()
    }
    if "conversation_id" not in columns:
        return None
    select_cols = [
        col if col in columns else "NULL"
        for col in (
            "conversation_id",
            "title",
            "workspace_uris",
            "step_count",
            "last_modified_time",
            "last_user_input_time",
            "parent_conversation_id",
            "nesting_depth",
        )
    ]
    has_step_count = "step_count" in columns
    has_subagent_cols = "parent_conversation_id" in columns or "nesting_depth" in columns
    return (
        f"SELECT {', '.join(select_cols)} FROM conversation_summaries",
        (has_step_count),
        has_subagent_cols,
    )


def _read_summary_index(home: Path) -> dict[str, _SummaryMetadata]:
    """Read metadata keyed by ``conversation_id`` from ``conversation_summaries.db``."""
    summary_db = home / "conversation_summaries.db"
    if not _is_confined_regular_file(summary_db, home):
        return {}
    result: dict[str, _SummaryMetadata] = {}
    try:
        with _open_readonly_sqlite(summary_db) as conn:
            spec = _summary_query_spec(conn)
            if spec is None:
                return {}
            select_sql, has_step_count, has_subagent_cols = spec
            for row in conn.execute(select_sql):
                conv_id = row[0]
                if not isinstance(conv_id, str) or not _is_safe_session_id(conv_id):
                    continue
                result[conv_id] = _parse_summary_row(
                    row,
                    has_step_count=has_step_count,
                    has_subagent_cols=has_subagent_cols,
                )
    except (sqlite3.Error, OSError):
        return {}
    return result


def _read_summary_entry(home: Path, session_id: str) -> _SummaryMetadata | None:
    """Look up one conversation's summary row without scanning the full table."""
    summary_db = home / "conversation_summaries.db"
    if not _is_confined_regular_file(summary_db, home):
        return None
    try:
        with _open_readonly_sqlite(summary_db) as conn:
            spec = _summary_query_spec(conn)
            if spec is None:
                return None
            select_sql, has_step_count, has_subagent_cols = spec
            row = conn.execute(
                f"{select_sql} WHERE conversation_id = ? LIMIT 1",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            return _parse_summary_row(
                row,
                has_step_count=has_step_count,
                has_subagent_cols=has_subagent_cols,
            )
    except (sqlite3.Error, OSError):
        return None


def _db_file_recency(db_path: Path) -> float:
    """Return the newest mtime across *db_path* and its optional WAL file."""
    best = 0.0
    for candidate in (db_path, Path(f"{db_path}-wal")):
        with contextlib.suppress(OSError):
            best = max(best, candidate.stat().st_mtime)
    return best


def _inspect_conversation_db(db_path: Path) -> tuple[bool, bool]:
    """Return ``(is_subagent, has_visible_steps)`` from a per-conversation DB."""
    try:
        with _open_readonly_sqlite(db_path) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if "parent_references" in tables:
                has_parent = (
                    conn.execute("SELECT 1 FROM parent_references LIMIT 1").fetchone() is not None
                )
                if has_parent:
                    return True, False
            if "steps" not in tables:
                return False, False
            cursor = conn.execute(
                "SELECT step_type, step_payload FROM steps WHERE step_type IN (?, ?) "
                "ORDER BY idx ASC",
                (_STEP_TYPE_USER_INPUT, _STEP_TYPE_PLANNER_RESPONSE),
            )
            for step_type, step_payload in cursor:
                if isinstance(step_type, int) and (
                    _decode_step_message(step_type, step_payload) is not None
                ):
                    return False, True
            return False, False
    except (sqlite3.Error, OSError):
        return False, False


def list_recent_antigravity_sessions(
    *,
    limit: int,
    antigravity_home: Path | None = None,
) -> list[tuple[str, float]]:
    """List recent top-level Antigravity ``(session_id, recency)`` pairs, newest first."""
    if limit <= 0:
        return []
    home = resolve_antigravity_home(antigravity_home)
    conversations_dir = home / "conversations"
    if not conversations_dir.is_dir():
        return []

    summaries = _read_summary_index(home)
    candidates: list[tuple[float, str, Path]] = []
    for db_path in conversations_dir.glob("*.db"):
        if not _is_confined_regular_file(db_path, conversations_dir):
            continue
        session_id = db_path.stem
        if not _is_safe_session_id(session_id):
            continue
        summary = summaries.get(session_id)
        if summary is not None and summary.is_subagent is True:
            continue
        recency = (
            summary.recency
            if summary is not None and summary.recency is not None
            else _db_file_recency(db_path)
        )
        candidates.append((recency, session_id, db_path))

    # Sort before opening per-conversation DBs so we lazily verify only top candidates.
    candidates.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    selected: list[tuple[str, float]] = []
    for recency, session_id, db_path in candidates:
        is_subagent, has_visible = _inspect_conversation_db(db_path)
        if is_subagent or not has_visible:
            continue
        selected.append((session_id, recency))
        if len(selected) >= limit:
            break
    return selected


def load_antigravity_session(
    session_id: str,
    *,
    antigravity_home: Path | None = None,
) -> LocalSessionImport:
    """Load one local Antigravity conversation from its SQLite database."""
    if not _is_safe_session_id(session_id):
        raise SessionImportNotFoundError(f"Antigravity session {session_id!r} was not found")

    home = resolve_antigravity_home(antigravity_home)
    conversations_dir = home / "conversations"
    db_path = conversations_dir / f"{session_id}.db"
    if not _is_confined_regular_file(db_path, conversations_dir):
        raise SessionImportNotFoundError(f"Antigravity session {session_id!r} was not found")

    summary = _read_summary_entry(home, session_id)
    items: list[NewConversationItem] = []
    workspace: str | None = summary.workspace if summary is not None else None
    try:
        with _open_readonly_sqlite(db_path) as conn:
            if workspace is None:
                workspace = _workspace_from_trajectory_metadata(conn)
            cursor = conn.execute(
                "SELECT idx, step_type, step_payload FROM steps "
                "WHERE step_type IN (?, ?) ORDER BY idx ASC",
                (_STEP_TYPE_USER_INPUT, _STEP_TYPE_PLANNER_RESPONSE),
            )
            for idx, step_type, step_payload in cursor:
                if not isinstance(idx, int) or not isinstance(step_type, int):
                    continue
                decoded = _decode_step_message(step_type, step_payload)
                if decoded is None:
                    continue
                role, text = decoded
                content_type = "input_text" if role == "user" else "output_text"
                data_dict: dict[str, object] = {
                    "role": role,
                    "content": [{"type": content_type, "text": text}],
                }
                if role == "assistant":
                    data_dict["agent"] = _ANTIGRAVITY_AGENT_NAME
                items.append(
                    NewConversationItem(
                        type="message",
                        response_id=bounded_response_id(f"agy_{session_id}_{idx}"),
                        data=parse_item_data("message", data_dict),
                    )
                )
    except (sqlite3.Error, OSError) as exc:
        raise SessionImportNotFoundError(
            f"Antigravity session {session_id!r} could not be read"
        ) from exc

    if not items:
        raise SessionImportNotFoundError(
            f"Antigravity session {session_id!r} has no importable history"
        )

    return LocalSessionImport(
        source="antigravity",
        external_session_id=session_id,
        workspace=workspace,
        items=tuple(items),
        native_title=summary.title if summary is not None else None,
    )


__all__ = [
    "list_recent_antigravity_sessions",
    "load_antigravity_session",
    "resolve_antigravity_home",
]
