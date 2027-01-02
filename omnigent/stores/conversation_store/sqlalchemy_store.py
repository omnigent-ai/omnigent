"""SQLAlchemy-backed conversation store."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import asdict, fields, replace
from itertools import batched
from pathlib import PureWindowsPath
from typing import Any, ClassVar, Literal, Protocol, cast

from sqlalchemy import (
    Cast,
    ColumnElement,
    LargeBinary,
    Select,
    and_,
    asc,
    bindparam,
    case,
    delete,
    desc,
    false,
    func,
    insert,
    inspect,
    literal,
    literal_column,
    or_,
    select,
    text,
    tuple_,
    type_coerce,
    union_all,
    update,
)
from sqlalchemy.dialects.sqlite.base import SQLiteDialect
from sqlalchemy.engine import CursorResult, Row
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import QueryableAttribute, Session, load_only
from sqlalchemy.orm.attributes import flag_modified

from omnigent._wrapper_labels import UI_MODE_LABEL_KEY, WRAPPER_LABEL_KEY
from omnigent.chrome_browser_desktop_binding import (
    FOREIGN_INPUT_LABEL_KEY,
    PROVENANCE_TRACKED_LABEL_KEY,
    RETIRED_PROVENANCE_TRACKED_LABEL_KEY,
)
from omnigent.db.account_authority import AccountAuthority, require_active_account
from omnigent.db.compression import encode as compress_text
from omnigent.db.converters import sql_agent_to_entity
from omnigent.db.db_models import (
    LABEL_VALUE_MAX_LEN,
    SqlAgent,
    SqlComment,
    SqlConversation,
    SqlConversationItem,
    SqlConversationLabel,
    SqlConversationMetadata,
    SqlHost,
    SqlPolicy,
    SqlPreference,
    SqlProject,
    SqlProjectIdentity,
    SqlSessionPermission,
    SqlUser,
    SqlUserDailyCost,
    current_workspace_id,
    id_bytes_to_hex,
    uuid_to_bytes,
)
from omnigent.db.enum_codecs import (
    ITEM_STATUS,
    decode_item_status,
    decode_item_type,
    decode_session_live_status,
    encode_agent_kind,
    encode_conversation_kind,
    encode_host_status,
    encode_item_status,
    encode_item_type,
    encode_policy_scope,
    encode_session_live_status,
)
from omnigent.db.keyset import keyset_after
from omnigent.db.query_context import query_name_scope
from omnigent.db.utils import (
    SchemaPolicy,
    _supports_fts5,
    build_search_snippet,
    delete_fts_by_conversation_ids,
    ensure_fts_table,
    extract_search_text,
    generate_conversation_id,
    generate_item_id,
    get_or_create_conversation_engine,
    get_or_create_engine,
    insert_fts_bulk,
    is_postgresql_family,
    make_named_managed_session_maker,
    now_epoch,
    release_shared_read_session,
    run_write_transaction,
    schema_options,
    shared_read_scope,
    strip_nul_bytes,
)
from omnigent.entities import (
    Agent,
    Conversation,
    ConversationItem,
    MessageData,
    NewConversationItem,
    PagedList,
    Project,
    SessionPermission,
    SlashCommandData,
    parse_item_data,
)
from omnigent.errors import ErrorCode, OmnigentError, StaleCursorError
from omnigent.native.native_coding_agents import native_coding_agent_for_wrapper_label
from omnigent.native.session_todos import validate_session_todos
from omnigent.server.feature_flags import (
    bounded_store_reads_enabled,
    bounded_store_reads_p1_enabled,
)
from omnigent.session_import.models import IMPORT_SOURCE_LABEL_KEY
from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL
from omnigent.session_recovery import (
    RECOVERY_LABEL_PREFIX,
    RECOVERY_NOTICE,
    SessionRecovery,
    reject_recovery_labels,
)
from omnigent.stores.automatic_updates import EXPIRED_AUTOMATIC_LABEL
from omnigent.stores.conversation_store import (
    _FORK_ONLY_DROPPED_LABEL_KEYS,
    _INSTANCE_SCOPED_LABEL_KEYS,
    _INSTANCE_SCOPED_LABEL_PREFIXES,
    _SANDBOX_REPO_LABEL_KEY,
    _SANDBOX_REQUESTED_HOST_ID_LABEL_KEY,
    ARCHIVED_AT_LABEL_KEY,
    AUTO_COMPACT_WINDOW_LABEL_KEY,
    CREATED_BY_SESSION_LABEL_KEY,
    FACTORY_STOPPED_BY_LABEL_KEY,
    FAMILY_PIN_LABEL_PREFIX,
    FORK_CARRY_HISTORY_LABEL_KEY,
    FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
    FORK_SOURCE_LABEL_KEY,
    LOOP_TIMER_LABEL_KEY,
    LOOP_TIMER_LABEL_PREFIX,
    LOOP_TIMER_SUPERSEDED_LABEL_KEY,
    MAX_PENDING_INPUTS,
    MAX_SESSION_FAMILY_MEMBERS,
    MAX_STORED_PENDING_INPUTS,
    MUTED_LABEL_KEY,
    PENDING_INPUT_RESPONSE_ID,
    PINNED_LABEL_KEY,
    PROJECT_CLEANUP_COMPLETED_LABEL_KEY,
    PROJECT_CLEANUP_MEMBER_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    RETIRED_PROJECT_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    ROLE_LAUNCH_WITHDRAWN_LABEL_KEY,
    RUN_INTERRUPTED_AT_LABEL_KEY,
    SCHEDULED_TASK_ACTIVITY_LABEL_KEY,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SIDE_CHAT_COPY_ID_PREFIX_LEN,
    SIDE_CHAT_LABEL_KEY,
    STARTUP_FAILURE_DETAIL_LABEL_KEYS,
    STARTUP_FAILURE_SETTLED_BY_LABEL,
    STARTUP_LABEL,
    STARTUP_SETTLED_BY_LABEL,
    STARTUP_WITHDRAWN,
    STUCK_LABEL_KEY,
    STUCK_NOTIFIED_LABEL_KEY,
    TIMER_WAKE_FAILURE_LABEL_PREFIX,
    BoundedSessionOwner,
    CleanupArchivedLaunchError,
    ConcurrentLabelInsert,
    ConversationAlreadyExistsError,
    ConversationHostChangedError,
    ConversationNotFoundError,
    ConversationPlacement,
    ConversationStore,
    ConversationUpdateResult,
    CreatedSession,
    DailyCostDelta,
    DailyCostState,
    DeletedConversation,
    DeliveryClaim,
    LabelChange,
    LoopSessionSupersededError,
    ProfileHostBinding,
    ProjectFence,
    ProjectFenceOptions,
    ProjectTextRefreshPage,
    SessionActivity,
    SessionConnectivity,
    SessionListCursor,
    SessionRepairMember,
    SessionTodosUpdate,
    SpawnTreeUsage,
    StartupAttemptSuperseded,
    family_head_key,
    family_pinned_label_key,
    pending_input_is_waiting,
    pinned_label_key,
    project_cleanup_certificate_project,
    project_cleanup_launch_withdrawn,
    runner_seen_is_fresh,
)
from omnigent.stores.conversation_store.activity_error import (
    LATEST_ACTIVITY_ERROR_LABEL_KEY,
    LATEST_ACTIVITY_ERROR_RESPONSE_LABEL_KEY,
    ActivityErrorSummary,
    fold_activity_error,
)
from omnigent.stores.conversation_store.overrides import (
    decode_session_overrides as _decode_session_overrides,
)
from omnigent.stores.conversation_store.overrides import (
    encode_session_overrides as _encode_session_overrides,
)
from omnigent.stores.factory_delivery import (
    RECEIPT_LABEL_PREFIX,
    RECEIPT_LABEL_PREFIX_END,
    FactoryDeliveryCollision,
    FactoryDeliveryDeferred,
    delivery_fingerprint,
    delivery_matches,
    receipt_bucket,
    receipt_exists,
    reserve_receipt,
)
from omnigent.stores.host_store import (
    HOST_LIVENESS_TTL_S,
    Host,
    delete_host_in_session,
    delete_unused_host_in_session,
    host_has_bindings_in_session,
    host_is_live,
    lock_host_for_binding,
)
from omnigent.stores.project_store import ProjectAdmissionError, require_project_admission
from omnigent.stores.project_store.sqlalchemy_store import (
    decode_config,
    project_entity,
    require_project_for_filing,
)
from omnigent.stores.sandbox_profile_store import (
    PROFILE_LABEL_KEYS,
    PROFILE_LABEL_PREFIX,
    encode_snapshot,
    has_profile_reference,
    profile_from_labels,
    profile_labels,
    reject_profile_labels,
    same_profile_identity,
)
from omnigent.stores.session_journal_store import (
    JOURNAL_DELETE_BATCH,
    copy_journal_for_fork,
    delete_journal_entries_batch,
    delete_journal_heads,
    discard_fork_journal,
    fork_journal_entry_id,
    reserve_fork_journal,
)
from omnigent.util.session_lifecycle import title_without_closed_marker

_logger = logging.getLogger(__name__)

_DELETE_METADATA_BATCH_SIZE = 100
_DELETE_LABEL_BATCH_SIZE = 100
_LABEL_KEY_BATCH_SIZE = 500
_USAGE_METADATA_BATCH_SIZE = 500
# Remembered external ids checked per call. An id past the bound is not reported present,
# so its session is read again, which is safe.
_MAX_EXTERNAL_ID_PROBES = 200
_FAMILY_READ_BATCH_SIZE = 10
# Children one sub-agent label lookup statement examines, and matches one hydration reads.
_CHILD_LABEL_WINDOW = 500
_CHILD_LABEL_HYDRATE_BATCH_SIZE = 100
# Runners show agents only the first 200 characters of an error body; this fits.
FAMILY_FULL_MESSAGE = (
    f"Session family full: {MAX_SESSION_FAMILY_MEMBERS} sessions. "
    "Archive finished sessions to free room; the oldest archived workers leave the family "
    "automatically."
)
_RECOVERY_LABEL_KEYS = tuple(
    RECOVERY_LABEL_PREFIX + field.name for field in fields(SessionRecovery)
)

_SESSION_TODOS_STATE_KEY = "_omnigent_native_plan_snapshot_v1"
_RUNNER_BINDING_LIMIT = 200
_RUNNER_HOST_LOOKUP_LIMIT = 10_000
_RUNNER_HOST_PAGE_SIZE = 500


def _decode_session_state(
    value: str | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Split policy state from the reserved native Plan snapshot."""
    state = json.loads(value) if value else {}
    if not isinstance(state, dict):
        raise TypeError("session_state must decode to an object")
    raw_todos = state.pop(_SESSION_TODOS_STATE_KEY, None)
    todos: list[dict[str, Any]] = []
    if raw_todos is not None:
        with suppress(TypeError, ValueError):
            todos = validate_session_todos(raw_todos)
    return state, todos


def _encode_session_state(
    state: dict[str, Any],
    todos: list[dict[str, Any]] | None,
) -> str:
    """Serialize policy state while preserving an optional Plan snapshot."""
    payload = dict(state)
    payload.pop(_SESSION_TODOS_STATE_KEY, None)
    if todos:
        payload[_SESSION_TODOS_STATE_KEY] = todos
    return json.dumps(payload, separators=(",", ":"))


# Server-side deadline (ms) for the content-search query in
# ``list_conversations``. Session search matches ``LOWER(search_text) LIKE
# '%q%'`` across ``conversation_items``; that is index-backed by the pg_trgm
# GIN index (migration ``d5e9f1a2b3c4``), but if the index is ever missing the
# scan can run unbounded and — since the query runs in a worker thread — a
# client disconnect does not stop it. ``SET LOCAL statement_timeout`` caps it so
# a degraded deployment fails the search fast instead of pinning a DB
# connection. Postgres-only; ``SET LOCAL`` reverts on commit so it never leaks
# to the connection's next pooled use. Longer than the client's own
# ``SEARCH_FETCH_TIMEOUT_MS`` so the browser gives up first on the happy path.
_SEARCH_STATEMENT_TIMEOUT_MS = 15_000

# ``list_conversations(search_scope=...)`` values; see its docstring.
_SEARCH_SCOPES = frozenset({"all", "title", "content"})

# Ranked search candidates checked per round when permissions live in another
# database. Bounds the metadata lookup to one indexed IN batch.
_SEARCH_CANDIDATE_WINDOW = 200

# Ranked candidates one search reads. Bounds the total work when most matches
# are unreadable; readable matches ranked below it are not returned.
_SEARCH_MAX_CANDIDATES = 2_000

# Escapes LIKE wildcards in a search query. ``/``, as SQLAlchemy's own
# ``autoescape`` uses, sidesteps MySQL's backslash handling in string literals.
_LIKE_ESCAPE = "/"


def _binary_id_hex(value: bytes | memoryview | str) -> str:
    """
    Return the bare 32-char hex of a raw or Uuid16 conversation/item id.

    :param value: Raw 16-byte id bytes from the driver, or an already-hex string.
    :returns: The lowercase bare hex form, e.g. ``"a1b2c3..."``.
    """
    if isinstance(value, (bytes, memoryview)):
        return bytes(value).hex()
    return uuid_to_bytes(value).hex()


def _like_contains_pattern(query: str) -> str:
    """
    Return a lowercase ``LIKE`` pattern matching ``query`` as a literal substring.

    :param query: The user's search string, e.g. ``"50%_off"``.
    :returns: The pattern with ``%``, ``_`` and the escape character escaped,
        e.g. ``"%50/%/_off%"``; pass ``escape=_LIKE_ESCAPE`` alongside it.
    """
    escaped = (
        query.lower()
        .replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
        .replace("%", f"{_LIKE_ESCAPE}%")
        .replace("_", f"{_LIKE_ESCAPE}_")
    )
    return f"%{escaped}%"


# Upper bound on rows fetched per SQL statement when listing conversation
# items. A deployed managed-Postgres backend failed one oversized read of a
# large conversation (multi-megabyte pages 500'd at limit>=500 while limit<=400
# served fine), so ``list_items`` assembles bigger pages from bounded reads
# stitched on ``position``. 200 keeps 2x headroom under the last known-good
# read size (row payloads vary) while the default 100-row page stays the
# single statement it always was.
_LIST_ITEMS_MAX_ROWS_PER_STATEMENT = 200
# Fixed aggregate raw-row ceiling across pending-input refills in a single bounded
# ``list_items`` call (strictly within the 10,001-row query-scan bound).
_LIST_ITEMS_MAX_RAW_ROWS_PER_CALL = 10_000

# Bounds for ``list_child_conversation_ids_by_parent`` behind ``bounded_store_reads``:
# each UNION ALL batch reads at most 20 * 500 = 10,000 rows (<= 10,001).
_CHILD_IDS_UNION_PARENTS = 20
_CHILD_IDS_MAX_ROWS_PER_STATEMENT = 500

# Bounds for ``find_conversation_by_external_session_id`` behind ``bounded_store_reads``:
# 500-row keyset pages over ``ix_conversation_metadata_external_session_id`` and
# <=200-id ``get_conversations(..., label_keys=())`` candidate chunks (<=99 on Cloudflare D1
# to stay within D1's 100-bind parameter limit). Labels are paged only for the winning row.
_EXTERNAL_SESSION_ID_PAGE_SIZE = 500
_EXTERNAL_SESSION_HYDRATE_CHUNK_SIZE = 200
_EXTERNAL_SESSION_HYDRATE_D1_CHUNK_SIZE = 99


def _external_session_hydrate_chunk_size(dialect_name: str) -> int:
    """Return the per-chunk ``get_conversations`` batch cap for *dialect_name*."""
    if dialect_name == "cloudflare_d1":
        return min(_EXTERNAL_SESSION_HYDRATE_CHUNK_SIZE, _EXTERNAL_SESSION_HYDRATE_D1_CHUNK_SIZE)
    return _EXTERNAL_SESSION_HYDRATE_CHUNK_SIZE


# Max stable ids bound per idempotency-probe statement; each can match a full row.
_APPEND_STABLE_ID_PROBE_BATCH = _LIST_ITEMS_MAX_ROWS_PER_STATEMENT
_SCHEDULED_RUN_ACTIVITY_LABEL_KEYS = (
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SCHEDULED_TASK_ACTIVITY_LABEL_KEY,
)
# Labels an agent-output append reads under the row lock it already takes.
_AGENT_OUTPUT_LABEL_KEYS = (*_SCHEDULED_RUN_ACTIVITY_LABEL_KEYS, RUN_INTERRUPTED_AT_LABEL_KEY)


# Transaction-wide candidate ceiling for bounded append stable-ID probes (<= 10,001).
_APPEND_STABLE_ID_MAX_CANDIDATES_PER_CALL = 10_000
# SQLite/Cloudflare D1 bind workspace_id, conversation_id, id, LIMIT, and OFFSET per branch.
_APPEND_STABLE_ID_BINDS_PER_BRANCH = 5


def _append_stable_id_batch_size(dialect_name: str, is_sqlite_family: bool) -> int:
    """Return the per-UNION-ALL stable-ID batch size respecting dialect bind-parameter ceilings."""
    if dialect_name == "cloudflare_d1":
        return max(
            1,
            min(
                _APPEND_STABLE_ID_PROBE_BATCH,
                _D1_MAX_BOUND_PARAMETERS // _APPEND_STABLE_ID_BINDS_PER_BRANCH,
            ),
        )
    if is_sqlite_family:
        return max(
            1,
            min(
                _APPEND_STABLE_ID_PROBE_BATCH,
                _SQLITE_MAX_BOUND_PARAMETERS // _APPEND_STABLE_ID_BINDS_PER_BRANCH,
            ),
        )
    return _APPEND_STABLE_ID_PROBE_BATCH


def _latest_eligible_stored_items_by_id(
    session: Session,
    conversation_id: str,
    item_ids: Sequence[str],
    *,
    excluded_pending_ids: Collection[str] = (),
) -> list[SqlConversationItem]:
    """
    Return the newest eligible stored row per id in *item_ids* within a fixed candidate budget.

    ``created_at`` is part of ``conversation_items``'s primary key
    ``(workspace_id, conversation_id, id, created_at)``, so one id can own several rows.
    Each batch probes stable ids newest-first with subquery-wrapped ``UNION ALL`` equality seeks
    (``ORDER BY created_at DESC LIMIT 1``, matching ``_read_pending_input_statuses`` so SQLite,
    Cloudflare D1, MySQL, PostgreSQL, and CockroachDB share one SQL shape within each dialect's
    bind-parameter ceiling). Only when an id in *excluded_pending_ids* hits a newest
    ``pending_input`` row does the helper walk older timestamps descending via ``keyset_after``
    until the first non-pending row or EOF.

    Total probes and continuation rows examined across the locked ``append`` transaction are
    capped at ``_APPEND_STABLE_ID_MAX_CANDIDATES_PER_CALL`` (10,000 <= 10,001); exhausting the
    budget raises ``OmnigentError(ErrorCode.CONFLICT)`` rather than silently truncating.
    """
    in_conversation = (
        SqlConversationItem.workspace_id == current_workspace_id(),
        SqlConversationItem.conversation_id == conversation_id,
    )
    dialect = session.get_bind().dialect
    dialect_name = dialect.name
    batch_size = _append_stable_id_batch_size(dialect_name, isinstance(dialect, SQLiteDialect))
    # Normalize to bare 32-char lowercase hex so Python order matches BINARY(16)/BLOB byte order.
    canonical_ids = sorted({uuid_to_bytes(item_id).hex() for item_id in item_ids})
    canonical_excluded = {uuid_to_bytes(item_id).hex() for item_id in excluded_pending_ids}
    candidates_examined = 0
    winners: list[SqlConversationItem] = []

    start = 0
    while start < len(canonical_ids):
        remaining_budget = _APPEND_STABLE_ID_MAX_CANDIDATES_PER_CALL - candidates_examined
        if remaining_budget <= 0:
            raise OmnigentError(
                "Too many historical rows examined while probing stable item IDs",
                code=ErrorCode.CONFLICT,
            )
        batch = canonical_ids[start : start + min(batch_size, remaining_budget)]
        start += len(batch)
        branches = [
            select(SqlConversationItem)
            .with_hint(SqlConversationItem, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
            .where(*in_conversation, SqlConversationItem.id == item_id)
            .order_by(desc(SqlConversationItem.created_at))
            .limit(1)
            for item_id in batch
        ]
        if len(branches) == 1:
            batch_rows = list(session.scalars(branches[0]).all())
        else:
            combined = union_all(*(select(branch.subquery()) for branch in branches))
            batch_rows = list(
                session.scalars(select(SqlConversationItem).from_statement(combined)).all()
            )
        candidates_examined += len(batch)
        newest_by_id = {row.id: row for row in batch_rows}
        for item_id in batch:
            newest = newest_by_id.get(item_id)
            if newest is None:
                continue
            if not (
                item_id in canonical_excluded and newest.response_id == PENDING_INPUT_RESPONSE_ID
            ):
                winners.append(newest)
                continue
            # Newest row is an excluded pending input for a replacement; walk older timestamps
            # descending until the first non-pending row or EOF within the aggregate budget.
            after_created_at = newest.created_at
            while True:
                remaining_budget = _APPEND_STABLE_ID_MAX_CANDIDATES_PER_CALL - candidates_examined
                if remaining_budget <= 0:
                    raise OmnigentError(
                        "Too many historical rows examined while probing stable item IDs",
                        code=ErrorCode.CONFLICT,
                    )
                chunk_size = min(_APPEND_STABLE_ID_PROBE_BATCH, remaining_budget)
                tail = list(
                    session.scalars(
                        select(SqlConversationItem)
                        .with_hint(
                            SqlConversationItem,
                            "FORCE INDEX (PRIMARY)",
                            dialect_name="mysql",
                        )
                        .where(
                            *in_conversation,
                            SqlConversationItem.id == item_id,
                            keyset_after(
                                dialect_name,
                                (SqlConversationItem.created_at,),
                                (after_created_at,),
                                descending=True,
                            ),
                        )
                        .order_by(desc(SqlConversationItem.created_at))
                        .limit(chunk_size)
                    ).all()
                )
                candidates_examined += len(tail)
                eligible = next(
                    (row for row in tail if row.response_id != PENDING_INPUT_RESPONSE_ID),
                    None,
                )
                if eligible is not None:
                    winners.append(eligible)
                    break
                if len(tail) < chunk_size:
                    break
                after_created_at = tail[-1].created_at
    return winners


def _last_item_position(session: Session, conversation_id: str) -> int:
    """Return the highest item position stored for *conversation_id*, or ``-1`` if empty."""
    position = session.scalar(
        select(SqlConversationItem.position)
        .with_hint(
            SqlConversationItem,
            "FORCE INDEX (ix_conversation_items_conversation_id_position)",
            dialect_name="mysql",
        )
        .where(
            SqlConversationItem.workspace_id == current_workspace_id(),
            SqlConversationItem.conversation_id == conversation_id,
        )
        .order_by(SqlConversationItem.position.desc())
        .limit(1)
    )
    return -1 if position is None else position


def _is_agent_output(item: NewConversationItem) -> bool:
    """Whether an item is agent output: an assistant message, tool call or result, or reasoning."""
    return item.type in {"function_call", "function_call_output", "reasoning", "native_tool"} or (
        item.type == "message" and getattr(item.data, "role", None) == "assistant"
    )


# How many co-located sessions ``has_other_live_session_in_workspace`` will
# name before it stops looking. Real directories hold one or two sessions; the
# bound keeps the archived-filter query's ``IN`` list small and caps the work a
# pathological directory can impose on a delete. Hitting it answers "in use".
_WORKSPACE_SHARER_SCAN_LIMIT = 32


class _RowCountResult(Protocol):
    rowcount: int


def _bind_runner(meta: SqlConversationMetadata, runner_id: str | None) -> None:
    """
    Set a session's runner, resetting its background flag when the runner changes.

    Only the bound runner reports the flag, so the old runner's value would stay
    on a moved or unbound session, and report times from two runners' clocks
    would be compared. The reset is written even when the row was read with no
    flag, since the old runner may have stored one after that read.

    :param meta: The session's metadata row, inside the write transaction.
    :param runner_id: The runner to bind, e.g. ``"runner_abc123"``, or ``None``.
    """
    if meta.runner_id != runner_id:
        meta.background_work_running = None
        meta.background_work_reported_at = None
        flag_modified(meta, "background_work_running")
        flag_modified(meta, "background_work_reported_at")
    meta.runner_id = runner_id


def _to_conversation(
    row: SqlConversation,
    meta: SqlConversationMetadata | None = None,
    labels: dict[str, str] | None = None,
) -> Conversation:
    """
    Convert a :class:`SqlConversation` ORM row (plus optional metadata) to a
    :class:`Conversation` entity.

    The agent binding (``agent_id``) and per-session overrides live on the
    conversation row itself — the latter packed in the ``session_overrides``
    JSON blob, unpacked here via :func:`_decode_session_overrides`.

    :param row: The SQLAlchemy ORM row to convert.
    :param meta: Optional metadata row from
        ``omnigent_conversation_metadata``. When ``None``, all
        Omnigent-operational fields default (``kind="default"``,
        everything else ``None`` / ``False``).
    :param labels: Pre-fetched guardrails labels for this
        conversation. ``None`` means "no label fetch was
        performed" (callers that don't need labels pass
        ``None`` rather than forcing a second query); this
        maps to an empty dict on the entity. Populated
        callers pass the JOINed ``{key: value}`` map.
    :returns: A :class:`Conversation` dataclass instance.
    """
    session_state, session_todos = _decode_session_state(meta.session_state if meta else None)
    session_usage: dict[str, Any] = {}
    if meta and meta.session_usage:
        session_usage = json.loads(meta.session_usage)
    overrides = _decode_session_overrides(row.session_overrides)
    return Conversation(
        id=row.id,
        created_at=row.created_at,
        updated_at=row.updated_at,
        title=row.title or None,  # empty string → None at entity layer
        # kind is derived from parent-nullness, not the stored metadata column:
        # a conversation is a sub-agent iff it has a parent. This is the single
        # source of truth (every writer couples them) and stays correct even for
        # an orphaned row whose metadata write crashed (``meta is None``).
        kind="sub_agent" if row.parent_conversation_id is not None else "default",
        parent_conversation_id=row.parent_conversation_id,
        root_conversation_id=row.root_conversation_id,
        agent_id=row.agent_id,
        runner_id=meta.runner_id if meta else None,
        host_id=meta.host_id if meta else None,
        labels=labels if labels is not None else {},
        session_state=session_state,
        session_usage=session_usage,
        session_todos=session_todos,
        reasoning_effort=overrides["reasoning_effort"],
        model_override=overrides["model_override"],
        inference_snapshot=(
            json.loads(meta.inference_snapshot)
            if meta and meta.inference_snapshot is not None
            else None
        ),
        reported_model=overrides["reported_model"],
        cost_control_mode_override=overrides["cost_control_mode_override"],
        subagent_routing_override=overrides["subagent_routing_override"],
        harness_override=overrides["harness_override"],
        # Stored as ``"on"`` / absent; surfaced as a plain bool on the entity.
        share_workspace_files=overrides["share_workspace_files"] == "on",
        sub_agent_name=meta.sub_agent_name if meta else None,
        task_summary=meta.task_summary if meta else None,
        external_session_id=meta.external_session_id if meta else None,
        # NULL → None; a stored JSON array (e.g. ``"[]"`` or
        # ``'["--foo"]'``) decodes back to a list. ``"[]"`` is a
        # non-empty, truthy string, so an explicitly-empty arg list
        # round-trips as ``[]`` and stays distinct from NULL/None.
        terminal_launch_args=(
            json.loads(meta.terminal_launch_args)
            if meta and meta.terminal_launch_args is not None
            else None
        ),
        workspace=meta.workspace if meta else None,
        git_branch=meta.git_branch if meta else None,
        archived=row.archived,
        live_status=(
            decode_session_live_status(meta.live_status)
            if meta and meta.live_status is not None
            else None
        ),
        pending_elicitation_count=meta.pending_elicitation_count if meta else None,
        runner_last_seen=meta.runner_last_seen if meta else None,
        next_position=row.next_position,
        background_work_running=meta.background_work_running if meta else None,
        blocked_on=meta.blocked_on if meta else None,
        project_id=meta.project_id if meta else None,
        side_chat_parent_id=meta.side_chat_parent_id if meta else None,
        family_id=meta.family_id if meta else None,
    )


def _new_session_conversation_row(
    conversation_id: str,
    now: int,
    title: str | None,
    parent_conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    agent_id: str | None = None,
    session_overrides: str | None = None,
) -> SqlConversation:
    """
    Build the AP conversation row for atomic session creation.

    The agent binding (``agent_id``) and the per-session override blob
    (``session_overrides``) live on this row; Omnigent operational fields
    (runner_id, host_id, workspace, terminal_launch_args, kind, etc.)
    live on the paired metadata row.

    :param conversation_id: New conversation id, e.g.
        ``"conv_abc123"``.
    :param now: Unix epoch seconds used for created/updated fields.
    :param title: Optional session title.
    :param parent_conversation_id: Optional parent conversation id,
        e.g. ``"conv_parent1"``. ``None`` creates a top-level row.
    :param root_conversation_id: Root of the spawn tree. Required
        when ``parent_conversation_id`` is set; ``None`` for
        top-level rows where the root mirrors the primary key.
    :param agent_id: Optional agent binding. ``None`` leaves it NULL.
    :param session_overrides: Optional pre-encoded per-session override
        JSON blob (see :func:`_encode_session_overrides`). ``None`` leaves
        it NULL.
    :returns: Unsaved :class:`SqlConversation` row.
    """
    # Sub-agent children must have a unique title per parent.
    # Fall back to the conversation id to guarantee uniqueness.
    if parent_conversation_id and not title:
        title = f"untitled:{conversation_id}"
    return SqlConversation(
        id=conversation_id,
        created_at=now,
        updated_at=now,
        title=title or "",  # None → '' for top-level conversations
        parent_conversation_id=parent_conversation_id,
        # Top-level row: ``root_conversation_id`` mirrors the
        # primary key so tree-scoped lookups treat it as its own
        # root. Child rows inherit their parent's root.
        root_conversation_id=root_conversation_id or conversation_id,
        agent_id=agent_id,
        session_overrides=session_overrides,
    )


def _validate_inference_snapshot(value: str | None) -> None:
    """Reject snapshots that cannot fit a MySQL BLOB before writing either database."""
    stored = compress_text(value)
    if stored is not None and len(stored) > 65_535:
        raise OmnigentError(
            "Inference snapshot exceeds the 65,535-byte compressed storage limit. "
            "Reduce the configured model catalog or allowlist.",
            code=ErrorCode.INVALID_INPUT,
        )


def _new_session_metadata_row(
    conversation_id: str,
    parent_conversation_id: str | None = None,
    runner_id: str | None = None,
    workspace: str | None = None,
    git_branch: str | None = None,
    terminal_launch_args: list[str] | None = None,
    project_id: str | None = None,
    host_id: str | None = None,
    inference_snapshot: str | None = None,
) -> SqlConversationMetadata:
    """
    Build the Omnigent metadata row paired with a new session conversation.

    :param conversation_id: New conversation id, e.g. ``"conv_abc123"``.
    :param parent_conversation_id: When set, the row is created as a
        sub-agent child (``kind="sub_agent"``); ``None`` → ``"default"``.
    :param runner_id: Optional runner binding inherited from the
        parent session. ``None`` leaves the column NULL.
    :param workspace: Optional starting cwd. ``None`` leaves it NULL.
    :param terminal_launch_args: Optional pass-through CLI args for a
        native terminal wrapper. ``None`` leaves it NULL; a list
        (including ``[]``) is JSON-encoded.
    :param host_id: Optional external host the session binds to. Callers
        must supply ``workspace`` alongside it (the
        ``workspace_required_for_host`` check constraint enforces the
        pairing). ``None`` leaves the column NULL.
    :param inference_snapshot: Pre-encoded JSON configuration saved for this session.
    :returns: Unsaved :class:`SqlConversationMetadata` row.
    """
    return SqlConversationMetadata(
        id=conversation_id,
        kind=encode_conversation_kind("sub_agent" if parent_conversation_id else "default"),
        runner_id=runner_id,
        project_id=project_id,
        host_id=host_id,
        inference_snapshot=inference_snapshot,
        workspace=workspace,
        git_branch=git_branch,
        terminal_launch_args=(
            json.dumps(terminal_launch_args) if terminal_launch_args is not None else None
        ),
    )


def _new_session_agent_row(
    *,
    agent_id: str,
    agent_name: str,
    agent_bundle_location: str,
    agent_description: str | None,
    now: int,
    created_by: str | None = None,
) -> SqlAgent:
    """
    Build the session-scoped agent row for atomic creation.

    :param agent_id: New agent id, e.g. ``"ag_abc123"``.
    :param agent_name: Agent name loaded from the uploaded spec.
    :param agent_bundle_location: Artifact-store key for the bundle.
    :param agent_description: Optional description from the spec.
    :param now: Unix epoch seconds used for the created field.
    :param created_by: Identity of the creating user, recorded so
        agent-code mutation can be restricted to the owner. ``None`` in
        single-user mode.
    :returns: Unsaved :class:`SqlAgent` row.
    """
    return SqlAgent(
        id=agent_id,
        created_at=now,
        name=agent_name,
        bundle_location=agent_bundle_location,
        version=1,
        kind=encode_agent_kind("user"),
        description=agent_description,
        created_by=created_by,
    )


def _created_session_from_rows(
    conversation_row: SqlConversation,
    meta_row: SqlConversationMetadata | None,
    agent_row: SqlAgent,
    labels: dict[str, str] | None,
) -> CreatedSession:
    """
    Convert committed session creation rows to store entities.

    :param conversation_row: Inserted conversation row (carries the agent
        binding + per-session override blob).
    :param meta_row: Inserted metadata row, or ``None`` when not yet
        persisted (entity defaults apply).
    :param agent_row: Inserted session-scoped agent row.
    :param labels: Labels written during creation, or ``None``.
    :returns: :class:`CreatedSession` with entity objects.
    """
    return CreatedSession(
        conversation=_to_conversation(
            conversation_row,
            meta_row,
            labels if labels is not None else {},
        ),
        agent=sql_agent_to_entity(agent_row, session_id=conversation_row.id),
    )


def _prepare_label_updates(updates: dict[str, str]) -> dict[str, str]:
    """Return the exact label values accepted by the persistence schema."""
    reject_profile_labels(updates)
    if any(key.startswith(FAMILY_PIN_LABEL_PREFIX) for key in updates):
        raise OmnigentError("Session family labels are server-owned", code=ErrorCode.INVALID_INPUT)
    reject_recovery_labels(updates)
    # Clamp by characters, matching PostgreSQL ``VARCHAR(n)`` semantics.
    return {key: value[:LABEL_VALUE_MAX_LEN] for key, value in updates.items()}


# Why a Factory bind is refused: cleanup archived the session, or its binding changed.
_BIND_CLEANUP_ARCHIVED = "cleanup_archived"
_BIND_CHANGED = "changed"


def _factory_bind_refusal(
    session: Session, conversation_id: str, *, launch_archived: bool, project_id: str
) -> str | None:
    """Why a Factory launch into *project_id* may not bind under the history lock, if so."""
    row = session.get(
        SqlConversation, (current_workspace_id(), conversation_id), with_for_update=True
    )
    if row is None:
        return _BIND_CHANGED
    if not row.archived:
        return None
    # A resume reads cleanup's certificate; any other launch reads cleanup's withdrawal.
    key = (
        PROJECT_CLEANUP_COMPLETED_LABEL_KEY if launch_archived else ROLE_LAUNCH_WITHDRAWN_LABEL_KEY
    )
    # A current read: under REPEATABLE READ, the bind's earlier project read fixed a snapshot
    # that predates cleanup's label.
    labels = _fetch_labels(session, conversation_id, keys=(key,), for_update=True)
    # An owner's archive binds as on main. A resume is refused by a certificate from this
    # project's cleanup; any other launch by cleanup's withdrawal for this session.
    if launch_archived:
        refused = project_cleanup_certificate_project(labels.get(key)) == project_id
    else:
        refused = labels.get(ROLE_LAUNCH_WITHDRAWN_LABEL_KEY) == project_cleanup_launch_withdrawn(
            row.id
        )
    return _BIND_CLEANUP_ARCHIVED if refused else None


def _upsert_labels(
    session: Session,
    conversation_id: str,
    updates: dict[str, str],
    updated_at: int,
) -> None:
    """
    Atomically UPSERT multiple labels on one conversation.

    Keys whose stored value already matches are left untouched, so their
    ``updated_at`` keeps the time of the last real change; see
    :func:`_upsert_prepared_labels`.

    :param session: Active SQLAlchemy session (the atomic
        unit of work).
    :param conversation_id: Owning conversation ID.
    :param updates: Non-empty dict of label key → value.
    :param updated_at: Timestamp to write on every row this call changes.
    """
    # Defense-in-depth: clamp every value to the column width so no label
    # writer can overflow ``String(256)`` and raise ``DataError`` on
    # PostgreSQL. Creation paths prepare once before both persistence and
    # response construction; all other writers normalize at this boundary.
    prepared = _prepare_label_updates(updates)
    clear_claim = (
        prepared.get(STARTUP_LABEL) == "pending" and prepared.get(STARTUP_SETTLED_BY_LABEL) == ""
    )
    if clear_claim:
        del prepared[STARTUP_SETTLED_BY_LABEL]
    _upsert_prepared_labels(session, conversation_id, prepared, updated_at)
    # Launch resets own cleanup. Saving an ordinary message writes ready
    # only when startup is absent, so it has no failure to clear.
    if prepared.get(STARTUP_LABEL) == "pending":
        _clear_launch_failure(session, conversation_id, clear_claim=clear_claim)


def _clear_launch_failure(session: Session, conversation_id: str, *, clear_claim: bool) -> None:
    """Drop the previous attempt's details while holding the startup label lock."""
    keys = STARTUP_FAILURE_DETAIL_LABEL_KEYS
    if clear_claim:
        keys = (*keys, STARTUP_SETTLED_BY_LABEL)
    session.execute(
        delete(SqlConversationLabel).where(
            SqlConversationLabel.workspace_id == current_workspace_id(),
            SqlConversationLabel.conversation_id == conversation_id,
            SqlConversationLabel.key.in_(keys),
        )
    )


_INTERRUPTION_ERROR_LABEL_KEY = "omnigent.last_task_error_code"


def _label_stamp_is_read(key: str) -> bool:
    """Whether readers treat this label's ``updated_at`` as an event time.

    Rewrites of these keys must restamp the row even when the value repeats.
    """
    return key == _INTERRUPTION_ERROR_LABEL_KEY or key.startswith(
        SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX
    )


def _label_restamp_condition(exact: Callable[[Any], Any] = lambda expression: expression) -> Any:
    """SQL form of :func:`_label_stamp_is_read` for conflict-time filters.

    :param exact: Wraps each compared operand so the comparison is byte-exact
        on dialects whose default collation is not.
    """
    prefix = SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX
    # ``substr`` instead of ``LIKE``, which ignores ASCII case on SQLite.
    return or_(
        exact(SqlConversationLabel.key) == exact(literal(_INTERRUPTION_ERROR_LABEL_KEY)),
        exact(func.substr(SqlConversationLabel.key, 1, len(prefix))) == exact(literal(prefix)),
    )


def _mysql_byte_exact(expression: Any) -> Any:
    """Compare as bytes, since MySQL collations usually ignore case and trailing spaces."""
    return Cast(expression, LargeBinary)


def _upsert_skips_unchanged_rows(dialect: str) -> bool:
    """Whether the dialect's UPSERT can skip unchanged rows in the same statement."""
    return dialect == "sqlite" or is_postgresql_family(dialect)


def _stored_label_values(
    session: Session, conversation_id: str, keys: list[str]
) -> dict[str, str]:
    """Read the stored values of *keys* in one query."""
    with query_name_scope("omnigent.conversation_store.select_labels_before_upsert"):
        return dict(
            session.execute(
                select(SqlConversationLabel.key, SqlConversationLabel.value).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id == conversation_id,
                    SqlConversationLabel.key.in_(keys),
                )
            )
            .tuples()
            .all()
        )


def _upsert_prepared_labels(
    session: Session,
    conversation_id: str,
    updates: dict[str, str],
    updated_at: int,
    *,
    skip_pre_read: bool = False,
) -> None:
    """UPSERT label values already normalized for the persistence schema.

    Unchanged values keep their row and timestamp on SQLite, PostgreSQL and
    MySQL, decided at write time so a batch is never split against a concurrent
    writer. Dialects without a conflict-time filter first read the keys once and
    skip the write entirely when the whole batch already matches; other
    dialects' ``merge`` fallback restamps every key in a batch it writes.

    :param skip_pre_read: Write directly when the caller already checked the keys
        or needs the dialect's atomic upsert regardless of their current values.
    """
    if not updates:
        return
    dialect = session.bind.dialect.name if session.bind is not None else ""
    if not skip_pre_read and not _upsert_skips_unchanged_rows(dialect):
        stored = _stored_label_values(session, conversation_id, list(updates))
        if all(
            stored.get(key) == value and not _label_stamp_is_read(key)
            for key, value in updates.items()
        ):
            return
    rows = [
        {
            "workspace_id": current_workspace_id(),
            "conversation_id": conversation_id,
            "key": key,
            "value": value,
            "updated_at": updated_at,
        }
        for key, value in updates.items()
    ]
    statement = _label_upsert_statement(dialect, rows)
    if statement is not None:
        session.execute(statement)
        return
    for row in rows:
        session.merge(SqlConversationLabel(**row))


def _label_upsert_statement(dialect: str, rows: list[dict[str, Any]]) -> Any | None:
    """
    Build one multi-row label UPSERT for the session's dialect.

    Existing rows whose value is unchanged keep their timestamp, except keys
    whose timestamp is read as an event time. SQLite and PostgreSQL-family
    databases skip such rows with ``ON CONFLICT DO UPDATE ... WHERE``; MySQL and
    MariaDB keep ``updated_at`` in ``ON DUPLICATE KEY UPDATE``.

    :param dialect: SQLAlchemy dialect name, e.g. ``"sqlite"``, ``"postgresql"``,
        ``"cockroachdb"`` or ``"mysql"``.
    :param rows: Pre-built row dicts to upsert.
    :returns: The statement, or ``None`` for a dialect without an UPSERT builder.
    """
    # Typed as Any to sidestep the mypy variance issue between
    # the dialect-specific ``Insert`` classes; their runtime use is identical.
    stmt: Any
    if dialect in ("mysql", "mariadb"):
        from sqlalchemy.dialects.mysql import insert as mysql_insert

        stmt = mysql_insert(SqlConversationLabel).values(rows)
        unchanged = and_(
            _mysql_byte_exact(SqlConversationLabel.value)
            == _mysql_byte_exact(stmt.inserted.value),
            ~_label_restamp_condition(_mysql_byte_exact),
        )
        # MySQL applies assignments left to right, so compare before ``value`` changes.
        return stmt.on_duplicate_key_update(
            [
                (
                    "updated_at",
                    case(
                        (unchanged, SqlConversationLabel.updated_at),
                        else_=stmt.inserted.updated_at,
                    ),
                ),
                ("value", stmt.inserted.value),
            ]
        )
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        stmt = sqlite_insert(SqlConversationLabel).values(rows)
    elif is_postgresql_family(dialect):
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        stmt = pg_insert(SqlConversationLabel).values(rows)
    else:
        return None
    return stmt.on_conflict_do_update(
        index_elements=["workspace_id", "conversation_id", "key"],
        set_={
            "value": stmt.excluded.value,
            "updated_at": stmt.excluded.updated_at,
        },
        where=or_(
            SqlConversationLabel.value != stmt.excluded.value,
            _label_restamp_condition(),
        ),
    )


def _row_columns(model: type[Any]) -> list[Any]:
    """Return the columns an ORM load of ``model`` reads: every mapped column not deferred."""
    return [prop.columns[0] for prop in inspect(model).column_attrs if not prop.deferred]


_CONVERSATIONS = SqlConversation.__table__
_CONVERSATION_METADATA = SqlConversationMetadata.__table__
_CONVERSATION_LABELS = SqlConversationLabel.__table__
_CONVERSATION_ITEMS = SqlConversationItem.__table__

# Session reads run on nearly every request. Building their selects on each call,
# and loading them as ORM rows, costs more than the queries, so these are built
# once over table columns and take every value as a bind parameter.
_SELECT_CONVERSATION_ROW = select(*_row_columns(SqlConversation)).where(
    _CONVERSATIONS.c.workspace_id == bindparam("workspace_id"),
    _CONVERSATIONS.c.id == bindparam("conversation_id"),
)
_SELECT_CONVERSATION_ROWS = select(*_row_columns(SqlConversation)).where(
    _CONVERSATIONS.c.workspace_id == bindparam("workspace_id"),
    _CONVERSATIONS.c.id.in_(bindparam("conversation_ids", expanding=True)),
)
_SELECT_CONVERSATION_ROWS_BOUNDED = _SELECT_CONVERSATION_ROWS.with_hint(
    _CONVERSATIONS, "FORCE INDEX (PRIMARY)", dialect_name="mysql"
)
_SELECT_METADATA_ROW = select(*_row_columns(SqlConversationMetadata)).where(
    _CONVERSATION_METADATA.c.workspace_id == bindparam("workspace_id"),
    _CONVERSATION_METADATA.c.id == bindparam("conversation_id"),
)
_SELECT_METADATA_ROWS = select(*_row_columns(SqlConversationMetadata)).where(
    _CONVERSATION_METADATA.c.workspace_id == bindparam("workspace_id"),
    _CONVERSATION_METADATA.c.id.in_(bindparam("conversation_ids", expanding=True)),
)
_SELECT_METADATA_ROWS_BOUNDED = _SELECT_METADATA_ROWS.with_hint(
    _CONVERSATION_METADATA, "FORCE INDEX (PRIMARY)", dialect_name="mysql"
)


def _external_session_probe(external_session_id: str, workspace_id: int) -> Select:
    """The metadata lookup for the conversation recording an external session id.

    External ids are not unique, so an ``IN`` lookup could read every duplicate row. One
    row is enough: the candidate it finds is then read by primary key before it counts.
    """
    return (
        select(SqlConversationMetadata.id)
        .where(
            SqlConversationMetadata.workspace_id == workspace_id,
            SqlConversationMetadata.external_session_id == external_session_id,
        )
        .limit(1)
    )


# Policy and Plan writers share one state blob; unrelated metadata stays deferred.
_SELECT_SESSION_STATE_ROW = (
    select(SqlConversationMetadata)
    .options(load_only(SqlConversationMetadata.session_state))
    .where(
        SqlConversationMetadata.workspace_id == bindparam("workspace_id"),
        SqlConversationMetadata.id == bindparam("conversation_id"),
    )
)
# Bounds for single-conversation label reads: rows per keyset page and keys per IN chunk.
_LABEL_PAGE_SIZE = 500
_LABEL_KEY_CHUNK_SIZE = 200
_ORDINARY_LABEL_RANGES = (
    _CONVERSATION_LABELS.c.key < bindparam("receipt_prefix", RECEIPT_LABEL_PREFIX),
    _CONVERSATION_LABELS.c.key >= bindparam("receipt_prefix_end", RECEIPT_LABEL_PREFIX_END),
)
_SELECT_LABELS_BASE = select(_CONVERSATION_LABELS.c.key, _CONVERSATION_LABELS.c.value).where(
    _CONVERSATION_LABELS.c.workspace_id == bindparam("workspace_id"),
    _CONVERSATION_LABELS.c.conversation_id == bindparam("conversation_id"),
)
_SELECT_LABELS_BOUNDED_BASE = _SELECT_LABELS_BASE.with_hint(
    _CONVERSATION_LABELS, "FORCE INDEX (PRIMARY)", dialect_name="mysql"
)
_SELECT_LABELS_WITH_KEYS = _SELECT_LABELS_BASE.where(
    _CONVERSATION_LABELS.c.key.in_(bindparam("keys", expanding=True))
)
_SELECT_LABELS_WITH_KEYS_ORDERED = _SELECT_LABELS_BOUNDED_BASE.where(
    _CONVERSATION_LABELS.c.key.in_(bindparam("keys", expanding=True))
).order_by(_CONVERSATION_LABELS.c.key)
_SELECT_LABELS = _SELECT_LABELS_BASE.where(or_(*_ORDINARY_LABEL_RANGES))
_SELECT_LABEL_RANGE_FIRST_PAGES = tuple(
    (
        key_range,
        _SELECT_LABELS_BOUNDED_BASE.where(key_range)
        .order_by(_CONVERSATION_LABELS.c.key)
        .limit(_LABEL_PAGE_SIZE),
    )
    for key_range in _ORDINARY_LABEL_RANGES
)
_SELECT_BULK_LABEL_ROWS = select(
    # Raw bytes, converted once per conversation instead of once per label row.
    type_coerce(_CONVERSATION_LABELS.c.conversation_id, LargeBinary),
    _CONVERSATION_LABELS.c.key,
    _CONVERSATION_LABELS.c.value,
).where(
    _CONVERSATION_LABELS.c.workspace_id == bindparam("workspace_id"),
    _CONVERSATION_LABELS.c.conversation_id.in_(bindparam("conversation_ids", expanding=True)),
)
_SELECT_BULK_LABELS_WITH_KEYS = _SELECT_BULK_LABEL_ROWS.where(
    _CONVERSATION_LABELS.c.key.in_(bindparam("keys", expanding=True))
)
# Separate disjoint ranges keep bulk IN reads from scanning the receipt interval.
_SELECT_BULK_LABELS = union_all(
    *(_SELECT_BULK_LABEL_ROWS.where(key_range) for key_range in _ORDINARY_LABEL_RANGES)
)
_SELECT_ITEM_ROWS_BASE = select(
    _CONVERSATION_ITEMS.c.id,
    _CONVERSATION_ITEMS.c.response_id,
    _CONVERSATION_ITEMS.c.created_at,
    _CONVERSATION_ITEMS.c.status,
    _CONVERSATION_ITEMS.c.position,
    _CONVERSATION_ITEMS.c.type,
    _CONVERSATION_ITEMS.c.data,
    _CONVERSATION_ITEMS.c.created_by,
).where(
    _CONVERSATION_ITEMS.c.workspace_id == bindparam("workspace_id"),
    _CONVERSATION_ITEMS.c.conversation_id == bindparam("conversation_id"),
)
_SELECT_ITEM_ROWS = _SELECT_ITEM_ROWS_BASE.where(
    _CONVERSATION_ITEMS.c.response_id != PENDING_INPUT_RESPONSE_ID,
)
# Project the database-evaluated visibility comparison so Python filtering preserves
# case-insensitive collations (e.g. MySQL) without putting != in WHERE before LIMIT.
_SELECT_ITEM_ROWS_BOUNDED = _SELECT_ITEM_ROWS_BASE.add_columns(
    (_CONVERSATION_ITEMS.c.response_id != PENDING_INPUT_RESPONSE_ID).label("is_visible")
)
_SELECT_PENDING_INPUTS_TO_SETTLE = (
    select(SqlConversationItem)
    .options(load_only(SqlConversationItem.id, SqlConversationItem.status))
    .where(
        SqlConversationItem.workspace_id == bindparam("workspace_id"),
        SqlConversationItem.conversation_id == bindparam("conversation_id"),
        SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
    )
    .order_by(SqlConversationItem.id)
    .limit(MAX_STORED_PENDING_INPUTS + 1)
)


def _pending_inputs_to_settle(session: Session, conversation_id: str) -> list[SqlConversationItem]:
    """Read at most one queue plus an overflow sentinel under the conversation lock."""
    rows = list(
        session.scalars(
            _SELECT_PENDING_INPUTS_TO_SETTLE,
            {"workspace_id": current_workspace_id(), "conversation_id": conversation_id},
        )
    )
    if len(rows) > MAX_STORED_PENDING_INPUTS:
        raise OmnigentError("Too many startup inputs to settle", code=ErrorCode.CONFLICT)
    return rows


def _fetch_labels(
    session: Session,
    conversation_id: str,
    *,
    keys: tuple[str, ...] | None = None,
    for_update: bool = False,
) -> dict[str, str]:
    """
    Load guardrails labels for a conversation, optionally restricted to exact keys.

    Returns an empty dict when no labels have been written
    yet — a conversation that was created before its spec
    declared guardrails, or before any policy wrote a label.

    When ``bounded_store_reads`` is enabled, reads execute as bounded
    primary-key statements (one per key range/page or key chunk). Under
    ``READ COMMITTED`` isolation, separate statements can observe concurrent
    commits between ranges or pages rather than one dictionary-wide snapshot.

    :param session: The active SQLAlchemy session.
    :param conversation_id: Unique conversation identifier,
        e.g. ``"conv_abc123"``.
    :param for_update: Lock the selected labels until the transaction ends.
    :returns: Mapping from label key to value (string-typed).
        Empty dict when no rows match.
    """
    if keys == ():
        return {}
    params: dict[str, Any] = {
        "workspace_id": current_workspace_id(),
        "conversation_id": conversation_id,
    }
    if not bounded_store_reads_enabled():
        statement = _SELECT_LABELS
        if keys is not None:
            statement = _SELECT_LABELS_WITH_KEYS
            params["keys"] = list(keys)
        if for_update:
            statement = statement.with_for_update()
        with query_name_scope("omnigent.conversation_store.select_conversation_labels"):
            rows = session.execute(statement, params).tuples().all()
        return {key: value for key, value in rows if not key.startswith(RECOVERY_LABEL_PREFIX)}

    collected: list[tuple[str, str]] = []
    with query_name_scope("omnigent.conversation_store.select_conversation_labels"):
        if keys is not None:
            # Sort keys so chunked FOR UPDATE reads lock rows in primary-key order.
            unique_keys = sorted(set(keys))
            statement = _SELECT_LABELS_WITH_KEYS_ORDERED
            if for_update:
                statement = statement.with_for_update()
            for start in range(0, len(unique_keys), _LABEL_KEY_CHUNK_SIZE):
                chunk = unique_keys[start : start + _LABEL_KEY_CHUNK_SIZE]
                collected.extend(
                    session.execute(statement, {**params, "keys": chunk}).tuples().all()
                )
        else:
            # Walk each disjoint non-receipt range in primary-key order so no statement
            # scans unbounded rows or touches receipt buckets.
            dialect_name = session.get_bind().dialect.name
            for key_range, first_stmt in _SELECT_LABEL_RANGE_FIRST_PAGES:
                first = first_stmt.with_for_update() if for_update else first_stmt
                page = session.execute(first, params).tuples().all()
                collected.extend(page)
                while len(page) == _LABEL_PAGE_SIZE:
                    later = (
                        _SELECT_LABELS_BOUNDED_BASE.where(
                            key_range,
                            keyset_after(
                                dialect_name, (_CONVERSATION_LABELS.c.key,), (page[-1][0],)
                            ),
                        )
                        .order_by(_CONVERSATION_LABELS.c.key)
                        .limit(_LABEL_PAGE_SIZE)
                    )
                    if for_update:
                        later = later.with_for_update()
                    page = session.execute(later, params).tuples().all()
                    collected.extend(page)
    return {key: value for key, value in collected if not key.startswith(RECOVERY_LABEL_PREFIX)}


def _oldest_archived(labels_session: Session, member_ids: list[str], count: int) -> list[str]:
    """Return the members archived longest ago, breaking timestamp ties by ID."""
    if not member_ids:
        return []
    rows = (
        labels_session.execute(
            select(SqlConversation.id, SqlConversation.updated_at)
            .where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.id.in_(member_ids),
                SqlConversation.archived.is_(True),
            )
            .with_for_update()
        )
        .tuples()
        .all()
    )
    archived_at = dict(
        labels_session.execute(
            select(SqlConversationLabel.conversation_id, SqlConversationLabel.value).where(
                SqlConversationLabel.workspace_id == current_workspace_id(),
                SqlConversationLabel.conversation_id.in_([row[0] for row in rows]),
                SqlConversationLabel.key == ARCHIVED_AT_LABEL_KEY,
            )
        )
        .tuples()
        .all()
    )

    def archived_since(row: tuple[str, int]) -> tuple[int, str]:
        stamp = archived_at.get(row[0], "")
        return (int(stamp) if stamp.isdigit() else row[1] or 0, row[0])

    return [row[0] for row in sorted(rows, key=archived_since)[:count]]


def _leave_family(session: Session, family_id: str, member_ids: list[str]) -> None:
    """Detach archived members from a full family."""
    session.execute(
        update(SqlConversationMetadata)
        .where(
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlConversationMetadata.id.in_(member_ids),
            SqlConversationMetadata.family_id == family_id,
        )
        .values(family_id=None)
        .execution_options(synchronize_session=False)
    )


def _fetch_labels_bulk(
    session: Session,
    conversation_ids: list[str],
    *,
    keys: tuple[str, ...] | None = None,
) -> dict[str, dict[str, str]]:
    """
    Load labels for many conversations in a single query.

    Used by ``list_conversations`` to avoid an N+1 fan-out.
    Empty input or empty keys return an empty map without touching the
    database.

    :param session: The active SQLAlchemy session.
    :param conversation_ids: Conversation IDs to fetch labels
        for, e.g. ``["conv_a", "conv_b"]``. Duplicates are
        tolerated but yield the same map entries.
    :param keys: Optional exact label keys to load, e.g.
        ``PROFILE_LABEL_KEYS``. ``None`` loads every label.
    :returns: Mapping ``{conversation_id: {key: value}}``.
        Conversations with no label rows are absent from the
        outer map (callers should default to ``{}``).
    """
    if not conversation_ids or keys == ():
        return {}
    params: dict[str, Any] = {
        "workspace_id": current_workspace_id(),
        "conversation_ids": list(conversation_ids),
    }
    statement = _SELECT_BULK_LABELS_WITH_KEYS if keys is not None else _SELECT_BULK_LABELS
    if keys is not None:
        params["keys"] = list(keys)
    rows = session.execute(statement, params).all()
    by_raw_id: dict[bytes, dict[str, str]] = {}
    for raw_id, key, value in rows:
        # Recovery pages opt into the expiry count; ordinary reads keep it private.
        if not key.startswith(RECOVERY_LABEL_PREFIX) or (
            key == EXPIRED_AUTOMATIC_LABEL and keys is not None and key in keys
        ):
            by_raw_id.setdefault(raw_id, {})[key] = value
    return {cast(str, id_bytes_to_hex(raw_id)): labels for raw_id, labels in by_raw_id.items()}


# Row and chunk bounds for ``list_conversations_by_runner_id`` and ``get_conversations``
# behind ``bounded_store_reads``.
# Each UNION ALL label batch reads at most 10 * 2 * 500 = 10,000 rows (<= 10,001). It has
# 82 unique parameters but compiles to exactly 100 positional binds on SQLite-family
# dialects, which is at (not under) the D1 100-bind ceiling: do not grow it.
_RUNNER_SESSIONS_PAGE_SIZE = 500
_RUNNER_SESSIONS_ID_CHUNK_SIZE = 200
_GET_CONVERSATIONS_CHUNK_SIZE = 200
_RUNNER_SESSION_LABELS_PAGE_SIZE = 500
_RUNNER_SESSION_LABELS_UNION_CONVS = 10


def _build_bulk_label_union_stmt(
    workspace_id: int,
    batch_ids: list[str],
    page_size: int,
    *,
    is_sqlite_family: bool,
) -> Any:
    """Build one bounded UNION ALL equality-seek statement across both non-receipt key ranges."""
    label = SqlConversationLabel
    key_ranges = (label.key < RECEIPT_LABEL_PREFIX, label.key >= RECEIPT_LABEL_PREFIX_END)
    branches = [
        select(
            label.conversation_id,
            label.key,
            label.value,
            literal_column(str(range_idx)).label("range_idx"),
        )
        .with_hint(label, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
        .where(
            label.workspace_id == workspace_id,
            label.conversation_id == conv_id,
            key_range,
        )
        .order_by(label.key)
        .limit(page_size)
        for conv_id in batch_ids
        for range_idx, key_range in enumerate(key_ranges)
    ]
    if is_sqlite_family:
        # SQLite and Cloudflare D1 reject parenthesized per-branch ORDER BY/LIMIT inside
        # UNION ALL; subquery wrapping keeps <= 20 branches within D1's 100-bind ceiling.
        return union_all(*(select(branch.subquery()) for branch in branches))
    return union_all(*branches)


def _fetch_runner_session_labels(
    open_session: Callable[[], AbstractContextManager[Session]],
    conversation_ids: list[str],
    *,
    keys: tuple[str, ...] | None = None,
) -> dict[str, dict[str, str]]:
    """
    Load the same label map as :func:`_fetch_labels_bulk` in bounded statements and transactions.

    Each exact-key chunk, ``UNION ALL`` first-page batch, and continuation page opens its own
    short-lived read session (matching ``READ COMMITTED`` cross-statement visibility rather than
    holding one transaction open across an unbounded number of label pages).

    :param open_session: Factory yielding a managed conversation-database session.
    :param conversation_ids: Conversation IDs to hydrate.
    :param keys: Optional exact label keys to load; ``None`` loads all ordinary labels.
    :returns: Mapping ``{conversation_id: {key: value}}``; ids with no labels are absent.
    """
    out: dict[str, dict[str, str]] = {}
    unique_ids = list(dict.fromkeys(conversation_ids))
    if not unique_ids or keys == ():
        return out
    label = SqlConversationLabel
    workspace_id = current_workspace_id()
    base = (
        select(label.conversation_id, label.key, label.value)
        .with_hint(label, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
        .where(label.workspace_id == workspace_id)
    )

    if keys is not None:
        exact_keys = list(dict.fromkeys(keys))
        exact_key_set = set(exact_keys)
        max_pairs = _RUNNER_SESSIONS_ID_CHUNK_SIZE
        # Inspect dialect once on the first chunk to respect Cloudflare D1's 100-bind ceiling.
        key_idx = 0
        while key_idx < len(exact_keys):
            with open_session() as probe_sess:
                is_d1 = probe_sess.get_bind().dialect.name == "cloudflare_d1"
                max_key_chunk = (
                    min(max_pairs, _D1_MAX_BOUND_PARAMETERS - 2) if is_d1 else max_pairs
                )
                key_chunk = exact_keys[key_idx : key_idx + max_key_chunk]
                ids_per_statement = max(1, max_pairs // len(key_chunk))
                if is_d1:
                    ids_per_statement = max(
                        1, min(ids_per_statement, _D1_MAX_BOUND_PARAMETERS - 1 - len(key_chunk))
                    )
                first_rows = list(
                    probe_sess.execute(
                        base.where(
                            label.conversation_id.in_(unique_ids[:ids_per_statement]),
                            label.key.in_(key_chunk),
                        )
                    ).all()
                )
            for conv_id, key, value in first_rows:
                if not key.startswith(RECOVERY_LABEL_PREFIX) or (
                    key == EXPIRED_AUTOMATIC_LABEL and key in exact_key_set
                ):
                    out.setdefault(conv_id, {})[key] = value
            for id_start in range(ids_per_statement, len(unique_ids), ids_per_statement):
                with open_session() as session:
                    rows = list(
                        session.execute(
                            base.where(
                                label.conversation_id.in_(
                                    unique_ids[id_start : id_start + ids_per_statement]
                                ),
                                label.key.in_(key_chunk),
                            )
                        ).all()
                    )
                for conv_id, key, value in rows:
                    if not key.startswith(RECOVERY_LABEL_PREFIX) or (
                        key == EXPIRED_AUTOMATIC_LABEL and key in exact_key_set
                    ):
                        out.setdefault(conv_id, {})[key] = value
            key_idx += len(key_chunk)
        return out

    page_size = _RUNNER_SESSION_LABELS_PAGE_SIZE
    union_convs = _RUNNER_SESSION_LABELS_UNION_CONVS
    # Walk the two disjoint non-receipt key intervals per conversation using bounded UNION ALL
    # equality-seek batches (<= 10 conversations * 2 intervals * 500 rows = 10,000 <= 10,001) so
    # every engine seeks PRIMARY directly without IN-before-ORDER-BY.
    key_ranges = (label.key < RECEIPT_LABEL_PREFIX, label.key >= RECEIPT_LABEL_PREFIX_END)
    for batch_start in range(0, len(unique_ids), union_convs):
        batch_ids = unique_ids[batch_start : batch_start + union_convs]
        with open_session() as session:
            dialect = session.get_bind().dialect
            is_sqlite_family = (
                isinstance(dialect, SQLiteDialect) or dialect.name == "cloudflare_d1"
            )
            batch_stmt = _build_bulk_label_union_stmt(
                workspace_id,
                batch_ids,
                page_size,
                is_sqlite_family=is_sqlite_family,
            )
            batch_rows = list(session.execute(batch_stmt).all())
        # Map returned DB-decoded conversation_ids back to their batch bind_id so short-decoded
        # inputs never miss lookups or raise on re-bind, and group rows per (conv_id, range_idx).
        by_branch: dict[tuple[str, int], list[tuple[str, str]]] = {}
        bind_for_db_id: dict[str, str] = {}
        for bind_id in batch_ids:
            try:
                bind_for_db_id[uuid_to_bytes(bind_id).hex()] = bind_id
            except ValueError:
                bind_for_db_id[bind_id] = bind_id
        for conv_id, key, value, range_idx in batch_rows:
            by_branch.setdefault((conv_id, int(range_idx)), []).append((key, value))
        # Short ranges (< page_size) are complete from the UNION ALL statement; full ranges
        # page cleanly from the start in single-query DB collation order (never relying on
        # compound UNION ALL arrival order or Python ASCII sorting against MySQL collations).
        for (db_conv_id, range_idx), kvs in by_branch.items():
            if len(kvs) < page_size:
                for key, value in kvs:
                    if not key.startswith(RECOVERY_LABEL_PREFIX):
                        out.setdefault(db_conv_id, {})[key] = value
                continue
            conv_bind_id = bind_for_db_id.get(db_conv_id, db_conv_id)
            key_range = key_ranges[range_idx]
            after_key: str | None = None
            while True:
                with open_session() as session:
                    dialect_name = session.get_bind().dialect.name
                    stmt = base.where(
                        label.conversation_id == conv_bind_id,
                        key_range,
                    )
                    if after_key is not None:
                        stmt = stmt.where(keyset_after(dialect_name, (label.key,), (after_key,)))
                    page = list(session.execute(stmt.order_by(label.key).limit(page_size)).all())
                for row_conv_id, key, value in page:
                    if not key.startswith(RECOVERY_LABEL_PREFIX):
                        out.setdefault(row_conv_id, {})[key] = value
                if len(page) < page_size:
                    break
                after_key = page[-1][1]
    return out


def _read_session_recovery(session: Session, conversation_id: str) -> SessionRecovery | None:
    rows = session.execute(
        select(SqlConversationLabel.key, SqlConversationLabel.value).where(
            SqlConversationLabel.workspace_id == current_workspace_id(),
            SqlConversationLabel.conversation_id == conversation_id,
            SqlConversationLabel.key.in_(_RECOVERY_LABEL_KEYS),
        )
    ).all()
    if not rows:
        return None
    try:
        return SessionRecovery(
            **{key.removeprefix(RECOVERY_LABEL_PREFIX): json.loads(value) for key, value in rows}
        )
    except (TypeError, ValueError):
        # These keys could be user-authored before recovery reserved the prefix.
        return None


def _write_session_recovery(
    session: Session, conversation_id: str, recovery: SessionRecovery | None
) -> None:
    """Caller holds the conversation lock; all fields share its input transaction."""
    if recovery is None:
        session.execute(
            delete(SqlConversationLabel).where(
                SqlConversationLabel.workspace_id == current_workspace_id(),
                SqlConversationLabel.conversation_id == conversation_id,
                SqlConversationLabel.key.in_(_RECOVERY_LABEL_KEYS),
            )
        )
        return
    # Each field fits an existing label; never truncate recovery identity or state.
    updates = {
        RECOVERY_LABEL_PREFIX + key: json.dumps(value, ensure_ascii=False)
        for key, value in asdict(recovery).items()
    }
    if any(len(value) > LABEL_VALUE_MAX_LEN for value in updates.values()):
        raise ValueError("Session recovery field exceeds label storage limit")
    _upsert_prepared_labels(session, conversation_id, updates, now_epoch())


def _fetch_search_snippets(
    session: Session,
    conversation_ids: list[str],
    query: str,
) -> dict[str, str]:
    """
    Build a per-conversation preview excerpt of matching chat content.

    For each conversation whose body matched ``query`` (case-insensitive
    substring on ``search_text``), returns a short snippet centered on the
    match so the search UI can show *where* the session matched. The
    earliest matching item per conversation wins.

    Bulk (no N+1) *and* bounded to one row per conversation: a grouped
    subquery finds the min matching ``position`` per conversation, then the
    outer query materializes only those rows. Without the ``MIN(position)``
    join, the plain ``LIKE`` would stream every matching item's full
    ``search_text`` body — potentially thousands per long conversation —
    just to keep the first.

    :param session: The active SQLAlchemy session.
    :param conversation_ids: Conversation IDs to build snippets for,
        e.g. ``["conv_a", "conv_b"]``.
    :param query: The user's search string.
    :returns: Mapping ``{conversation_id: snippet}``. Conversations whose
        only match was the title (no item body match) are absent — the
        caller leaves their ``search_snippet`` as ``None``.
    """
    if not conversation_ids or not query:
        return {}
    pattern = _like_contains_pattern(query)
    workspace_id = current_workspace_id()
    # workspace_id leads the (workspace_id, conversation_id, position) index.
    # Both the aggregate and the join-back below must include it or Postgres
    # can't use that index and falls back to a full table scan of every item.
    # ILIKE on the raw column rather than ``lower(search_text) LIKE`` for the
    # same reason as the content match in ``list_conversations``: the lower()
    # form matches the pg_trgm index expression, and the planner then scans the
    # whole workspace even though this is already scoped to one page of ids.
    match_pred = and_(
        SqlConversationItem.workspace_id == workspace_id,
        SqlConversationItem.conversation_id.in_(conversation_ids),
        SqlConversationItem.search_text.ilike(pattern, escape=_LIKE_ESCAPE),
    )
    # Earliest matching position per conversation — a small (conv_id, position)
    # aggregate, no bodies materialized.
    earliest = (
        select(
            SqlConversationItem.conversation_id.label("cid"),
            func.min(SqlConversationItem.position).label("pos"),
        )
        .where(match_pred)
        .group_by(SqlConversationItem.conversation_id)
        .subquery()
    )
    # Join back to pull exactly one search_text body per conversation. The
    # workspace_id predicate keeps this on the composite index.
    rows = session.execute(
        select(
            SqlConversationItem.conversation_id,
            SqlConversationItem.search_text,
        ).join(
            earliest,
            and_(
                SqlConversationItem.workspace_id == workspace_id,
                SqlConversationItem.conversation_id == earliest.c.cid,
                SqlConversationItem.position == earliest.c.pos,
            ),
        )
    ).all()
    out: dict[str, str] = {}
    for conv_id, search_text in rows:
        if not search_text:
            continue
        snippet = build_search_snippet(search_text, query)
        if snippet is not None:
            out[conv_id] = snippet
    return out


def _waiting_input_status_codes(startup_state: str | None) -> list[int]:
    return [
        code
        for status, code in ITEM_STATUS.items()
        if pending_input_is_waiting(status, startup_state)
    ]


_PENDING_INPUT_TRANSACTION_ROWS = 101


def _count_waiting_inputs(
    session: Session,
    conversation_id: str,
    startup_state: str | None,
    *,
    limit: int = MAX_PENDING_INPUTS,
) -> int:
    count = 0
    for status in _waiting_input_status_codes(startup_state):
        count += len(
            list(
                session.scalars(
                    _pending_input_status_query(
                        conversation_id, status, limit - count
                    ).with_only_columns(SqlConversationItem.id)
                )
            )
        )
        if count == limit:
            break
    return count


def _pending_input_status_query(conversation_id: str, status: int, limit: int) -> Select:
    return (
        select(SqlConversationItem)
        .where(
            SqlConversationItem.workspace_id == current_workspace_id(),
            SqlConversationItem.conversation_id == conversation_id,
            SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
            SqlConversationItem.status == status,
        )
        .order_by(SqlConversationItem.position, SqlConversationItem.id)
        .limit(limit)
    )


def _read_pending_input_statuses(
    session: Session, conversation_id: str, statuses: list[int], limit: int, failed_limit: int = 0
) -> list[SqlConversationItem]:
    if not statuses:
        return []
    queries = [_pending_input_status_query(conversation_id, status, limit) for status in statuses]
    if failed_limit:
        queries.append(
            _pending_input_status_query(
                conversation_id, encode_item_status("failed"), failed_limit
            ).order_by(SqlConversationItem.created_at)
        )
    combined = union_all(*(select(part.subquery()) for part in queries))
    if failed_limit:
        combined = combined.limit(_LIST_ITEMS_MAX_ROWS_PER_STATEMENT)
    query = select(SqlConversationItem).from_statement(combined)
    rows = sorted(session.scalars(query), key=lambda row: (row.position, row.id))
    return rows if failed_limit else rows[:limit]


# Per-query bound-parameter ceilings: Cloudflare D1 caps a single query at
# 100 binds; SQLite's floor is 999 on pre-3.32 builds (MySQL allows 65535).
_D1_MAX_BOUND_PARAMETERS = 100
_SQLITE_MAX_BOUND_PARAMETERS = 999
# Reads bind the workspace alongside the IDs.
_D1_IDS_PER_STATEMENT = _D1_MAX_BOUND_PARAMETERS - 1
# Byte budget for dialects without a per-statement packet limit. MySQL reads
# the connection's actual max_allowed_packet instead (see
# _bulk_insert_budget_bytes).
_BULK_ITEM_INSERT_MAX_BYTES = 32 * 1024 * 1024
# Worst-case wire growth for one bound text or binary value: MySQL's text
# protocol escapes backslashes, quotes and control characters, which at most
# doubles the value's UTF-8 encoding.
_BULK_VALUE_ESCAPE_HEADROOM = 2
# Flat per-value estimate covering quoting, separators, the column names a
# row repeats, and non-text values (ints, enum codes) bound per row.
_BULK_VALUE_OVERHEAD_BYTES = 32


def _bulk_insert_max_rows(dialect_name: str, column_count: int) -> int:
    """
    Rows per multi-row conversation-item INSERT statement on *dialect_name*.

    Sized so one chunk's bind-parameter count stays under the dialect's
    per-query ceiling.

    :param dialect_name: The engine's dialect name, e.g. ``"mysql"``.
    :param column_count: Number of physical columns each row binds.
    :returns: Rows per statement, at least 1.
    """
    max_parameters = (
        _D1_MAX_BOUND_PARAMETERS
        if dialect_name == "cloudflare_d1"
        else _SQLITE_MAX_BOUND_PARAMETERS
    )
    return max(1, max_parameters // column_count)


def _bulk_insert_budget_bytes(session: Session, dialect_name: str) -> int:
    """
    Estimated maximum encoded bytes for one multi-row INSERT statement.

    MySQL serializes a statement into one packet bounded by the connection's
    ``max_allowed_packet``, which deployments configure individually, so read
    it from the transaction's own connection (one query per fork, not per
    chunk). The budget is half the packet: the per-row estimate
    (:func:`_estimated_row_bytes`) already doubles bound values for
    escaping, and the remaining margin covers the statement text itself and
    any per-statement prefixes a deployment adds. Other dialects have no
    comparable per-statement packet limit and keep the static byte budget.

    :param session: Active SQLAlchemy session (one fork transaction).
    :param dialect_name: The session's dialect name, e.g. ``"mysql"``.
    :returns: A byte budget a single maximum-size row can always exceed alone.
    """
    if dialect_name != "mysql":
        return _BULK_ITEM_INSERT_MAX_BYTES
    max_packet = session.execute(text("SELECT @@max_allowed_packet")).scalar_one()
    return max_packet // 2


def _estimated_row_bytes(item_values: dict[str, Any]) -> int:
    """
    Conservative wire bytes one row adds to a multi-row INSERT statement.

    Counts every bound value, not just the payload column, and measures
    text in UTF-8 bytes with escape headroom, so a chunk kept under the
    byte budget stays under the server's packet limit even for payloads
    whose escaped wire form is much larger than their Python string length
    (backslash-heavy or multi-byte text can roughly double).

    :param item_values: One row's value dict keyed by table column.
    :returns: The estimated encoded bytes for the row.
    """
    total = 0
    for value in item_values.values():
        if isinstance(value, (bytes, bytearray)):
            total += _BULK_VALUE_ESCAPE_HEADROOM * len(value) + _BULK_VALUE_OVERHEAD_BYTES
        elif isinstance(value, str):
            encoded_bytes = len(value.encode("utf-8", "surrogatepass"))
            total += _BULK_VALUE_ESCAPE_HEADROOM * encoded_bytes + _BULK_VALUE_OVERHEAD_BYTES
        else:
            total += _BULK_VALUE_OVERHEAD_BYTES
    return total


def _bulk_insert_conversation_items(session: Session, rows: list[dict[str, Any]]) -> None:
    """
    Persist conversation-item rows via chunked multi-row INSERT statements.

    Explicit multi-VALUES INSERTs keep the copy batched even when a SQL
    comment prefix makes the driver skip its executemany rewriting. Chunks
    are split by the dialect's bind and byte budgets (see
    :func:`_bulk_insert_max_rows` and :func:`_bulk_insert_budget_bytes`),
    with each row's contribution estimated conservatively
    (:func:`_estimated_row_bytes`); a row larger than the byte budget goes
    in a statement of its own. The whole copy rides the caller's single
    fork transaction.

    :param session: Active SQLAlchemy session (one fork transaction).
    :param rows: Pre-built item value dicts keyed by mapped table column.
        An unknown key fails statement compilation loudly instead of being
        silently dropped.
    """
    if not rows:
        return
    column_count = len(SqlConversationItem.__table__.columns)
    dialect_name = session.get_bind().dialect.name
    max_rows = _bulk_insert_max_rows(dialect_name, column_count)
    budget_bytes = _bulk_insert_budget_bytes(session, dialect_name)
    chunk: list[dict[str, Any]] = []
    chunk_bytes = 0
    for row in rows:
        row_bytes = _estimated_row_bytes(row)
        if chunk and (len(chunk) >= max_rows or chunk_bytes + row_bytes > budget_bytes):
            session.execute(insert(SqlConversationItem).values(chunk))
            chunk = []
            chunk_bytes = 0
        chunk.append(row)
        chunk_bytes += row_bytes
    if chunk:
        session.execute(insert(SqlConversationItem).values(chunk))


def _to_item(row: SqlConversationItem | Row[Any], data_json: str) -> ConversationItem:
    """
    Convert an item row to a :class:`ConversationItem` entity.

    Parses *data_json* into the appropriate typed data model.

    :param row: An item row with the projected fields needed for the entity.
    :param data_json: The row's already-decoded ``data`` JSON. Callers decode a
        page of rows up front via
        :meth:`SqlAlchemyConversationStore._decode_item_data_batch` (identity by
        default), so this builds the entity from plaintext and never reads
        ``row.data`` directly — letting a subclass decode a whole page in one
        pass (e.g. a single batched decrypt) rather than once per row.
    :returns: A :class:`ConversationItem` Pydantic model.
    """
    item_type = decode_item_type(row.type)
    return ConversationItem(
        id=row.id,
        type=item_type,
        status=decode_item_status(row.status),
        response_id=row.response_id,
        created_at=row.created_at,
        data=parse_item_data(item_type, json.loads(data_json)),
        created_by=row.created_by,
    )


def _remap_item_file_references(
    item_data: dict[str, Any],
    file_id_map: Mapping[str, str],
    fork_conversation_id: str,
) -> bool:
    """
    Rewrite a copied item's file references to the fork's own file copies.

    Handles the two payload shapes that reference session-scoped files:
    message content blocks carrying a raw ``file_id`` (pre-resolution
    attachments) and file ``resource_event`` payloads (``resource_id``
    plus the embedded resource object).

    :param item_data: Decoded item ``data`` JSON, mutated in place.
    :param file_id_map: Source file id → fork-owned file id.
    :param fork_conversation_id: The fork's conversation id, stamped into
        a remapped resource object's ``session_id``.
    :returns: Whether anything was rewritten.
    """
    changed = False
    content = item_data.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            block_file_id = block.get("file_id")
            if isinstance(block_file_id, str) and block_file_id in file_id_map:
                block["file_id"] = file_id_map[block_file_id]
                changed = True
    if item_data.get("resource_type") == "file":
        resource_id = item_data.get("resource_id")
        if isinstance(resource_id, str) and resource_id in file_id_map:
            item_data["resource_id"] = file_id_map[resource_id]
            resource = item_data.get("resource")
            if isinstance(resource, dict):
                resource["id"] = file_id_map[resource_id]
                resource["session_id"] = fork_conversation_id
            changed = True
    return changed


def _latest_message_items_query(
    conversation_ids: list[str], per_conversation_limit: int
) -> Select[Any]:
    """
    Build the newest-``per_conversation_limit`` message query for several conversations.

    Ranks only ``(conversation_id, position)``, which
    ``ix_conversation_items_conv_type_position`` covers, so the window scan never
    touches item payloads. It then loads the projected columns for just the
    top-N ``(conversation_id, position)`` keys, each by an exact index lookup.
    A join, or an ``ORDER BY``, lets SQLite drive from a wider index instead and
    read every item of the conversations, or of the workspace. Rows come
    unordered. The heavy ``search_text`` column is omitted because the
    message-preview caller never reads it.

    :param conversation_ids: Conversation ids to fetch messages for,
        e.g. ``["conv_child1", "conv_child2"]``.
    :param per_conversation_limit: Maximum message rows per conversation, e.g. ``10``.
    :returns: Select of the columns :func:`_to_item` needs, in no set order.
    """
    workspace_id = current_workspace_id()
    message_type = encode_item_type("message")
    ranked_positions = (
        select(
            SqlConversationItem.conversation_id,
            SqlConversationItem.position,
            func.row_number()
            .over(
                partition_by=SqlConversationItem.conversation_id,
                order_by=desc(SqlConversationItem.position),
            )
            .label("row_num"),
        )
        .where(
            SqlConversationItem.workspace_id == workspace_id,
            SqlConversationItem.conversation_id.in_(conversation_ids),
            SqlConversationItem.type == message_type,
        )
        .subquery("ranked_positions")
    )
    newest_positions = select(
        ranked_positions.c.conversation_id, ranked_positions.c.position
    ).where(ranked_positions.c.row_num <= per_conversation_limit)
    return select(
        SqlConversationItem.conversation_id,
        SqlConversationItem.id,
        SqlConversationItem.response_id,
        SqlConversationItem.created_at,
        SqlConversationItem.status,
        SqlConversationItem.position,
        SqlConversationItem.type,
        SqlConversationItem.data,
        SqlConversationItem.created_by,
    ).where(
        SqlConversationItem.workspace_id == workspace_id,
        SqlConversationItem.type == message_type,
        tuple_(SqlConversationItem.conversation_id, SqlConversationItem.position).in_(
            newest_positions
        ),
    )


# Page-level transaction budgets for bounded latest-message reads (strictly <= 10,001 rows/txn).
_LATEST_MESSAGES_MAX_ROWS_PER_TRANSACTION = 10_000
_LATEST_MESSAGES_MAX_STATEMENTS_PER_TRANSACTION = 200
_SELECT_LATEST_MESSAGE_ROWS = (
    select(
        _CONVERSATION_ITEMS.c.conversation_id,
        _CONVERSATION_ITEMS.c.id,
        _CONVERSATION_ITEMS.c.response_id,
        _CONVERSATION_ITEMS.c.created_at,
        _CONVERSATION_ITEMS.c.status,
        _CONVERSATION_ITEMS.c.position,
        _CONVERSATION_ITEMS.c.type,
        _CONVERSATION_ITEMS.c.data,
        _CONVERSATION_ITEMS.c.created_by,
    )
    # Pin the covering type+position index on MySQL so LIMIT stops without filtering type.
    .with_hint(
        _CONVERSATION_ITEMS,
        "FORCE INDEX (ix_conversation_items_conv_type_position)",
        dialect_name="mysql",
    )
    .where(
        _CONVERSATION_ITEMS.c.workspace_id == bindparam("workspace_id"),
        _CONVERSATION_ITEMS.c.conversation_id == bindparam("conversation_id"),
        _CONVERSATION_ITEMS.c.type == bindparam("message_type"),
    )
    .order_by(desc(_CONVERSATION_ITEMS.c.position))
)


def _latest_message_chunk(
    session: Session,
    workspace_id: int,
    conversation_id: str,
    message_type: int,
    chunk_size: int,
    last_position: int | None,
) -> list[Row[Any]]:
    """Read one bounded index-ordered chunk of latest message rows for *conversation_id*."""
    stmt = _SELECT_LATEST_MESSAGE_ROWS
    if last_position is not None:
        stmt = stmt.where(
            keyset_after(
                session.get_bind().dialect.name,
                (_CONVERSATION_ITEMS.c.position,),
                (last_position,),
                descending=True,
            )
        )
    return list(
        session.execute(
            stmt.limit(chunk_size),
            {
                "workspace_id": workspace_id,
                "conversation_id": conversation_id,
                "message_type": message_type,
            },
        ).all()
    )


# Side chats and children read per run by a sandbox retirement; more refuses (fails closed).
_SATELLITE_LIMIT = 100


def _satellite_metadata_blocks(rows: Sequence[Any], now: int) -> bool:
    """Whether a locked side-chat or child row has an approval or a fresh runner stamp."""
    return any(
        row.pending_elicitation_count or runner_seen_is_fresh(row.runner_last_seen, now)
        for row in rows
    )


class SqlAlchemyConversationStore(ConversationStore):
    """
    SQLAlchemy-backed implementation of :class:`ConversationStore`.

    Persists conversations and their items in a relational database
    via SQLAlchemy ORM. Also manages a full-text search (FTS) table
    for item content.
    """

    def __init__(
        self,
        storage_location: str,
        conversation_storage_location: str | None = None,
        *,
        schema_policy: SchemaPolicy = "create",
    ) -> None:
        """
        Initialize the SQLAlchemy conversation store.

        Creates or reuses a SQLAlchemy engine and session factory,
        and ensures the FTS virtual table exists.

        :param storage_location: SQLAlchemy database URI for the Omnigent DB,
            e.g. ``"sqlite:///omnigent.db"`` or
            ``"postgresql://<user>:<password>@host/db"``.
        :param conversation_storage_location: SQLAlchemy database URI for the Agent
            Platform DB (conversations, items, labels). Defaults to
            ``storage_location`` when ``None`` (single-DB mode).
        """
        super().__init__(storage_location, conversation_storage_location)
        # Omnigent DB: agents, hosts, policies, files, user_daily_costs,
        # session_permissions, comments, omnigent_conversation_metadata,
        # session_journal_entries, session_journal_heads.
        self._engine = get_or_create_engine(storage_location, **schema_options(schema_policy))
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.conversation_store",
        )
        self._unshared_session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.conversation_store",
            reuse_shared_reads=False,
        )
        # Immediate session: used for read-modify-write operations that must be
        # atomic. On SQLite, ``BEGIN IMMEDIATE`` acquires the write lock before
        # the first read, preventing ``SQLITE_BUSY_SNAPSHOT`` under concurrent
        # writers. On other dialects ``immediate=True`` is a no-op — those paths
        # use ``SELECT … FOR UPDATE`` via ``_supports_for_update`` instead.
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.conversation_store",
            immediate=True,
        )

        # Agent Platform DB: conversations, conversation_items, conversation_labels.
        # Defaults to the Omnigent DB when not separately configured. Always creates
        # a separate session factory so AP and Omnigent writes run in independent
        # transactions, even when both point at the same underlying engine.
        conv_uri = conversation_storage_location or storage_location
        self._conv_engine = (
            self._engine
            if conv_uri == storage_location
            else get_or_create_conversation_engine(conv_uri, **schema_options(schema_policy))
        )
        # Routing markers and host bindings must commit in one transaction.
        self._can_handoff_archived_host = self._conv_engine is self._engine
        self._conv_session = make_named_managed_session_maker(
            self._conv_engine,
            query_name_prefix="omnigent.conversation_store",
        )
        self._conv_unshared_session = make_named_managed_session_maker(
            self._conv_engine,
            query_name_prefix="omnigent.conversation_store",
            reuse_shared_reads=False,
        )
        self._conv_session_immediate = make_named_managed_session_maker(
            self._conv_engine,
            query_name_prefix="omnigent.conversation_store",
            immediate=True,
        )

        # Dialect-appropriate row-locking flags. Each flag is derived from its
        # own engine so a mixed-dialect split-DB (e.g. Postgres AP + SQLite
        # Omnigent) gets the correct lock strategy for each table group.
        self._supports_for_update = self._conv_engine.dialect.name != "sqlite"
        self._supports_no_key_update = self._conv_engine.dialect.name == "postgresql"
        self._meta_supports_for_update = self._engine.dialect.name != "sqlite"
        # SQLite rowid is monotonically increasing absent deletions; it serves
        # as an insertion-ordered tiebreaker for timestamp ties. Note: without
        # the AUTOINCREMENT keyword, SQLite may reuse a rowid if the max-rowid
        # row is deleted — acceptable here since deletions won't cause
        # same-timestamp collisions in practice. Other dialects fall back to
        # the string id column (non-deterministic for ties; proper fix: add a
        # BIGSERIAL seq col).
        self._tiebreaker_col: ColumnElement[Any] = (
            literal_column("conversations.rowid")
            if self._conv_engine.dialect.name == "sqlite"
            else cast(ColumnElement[Any], SqlConversation.id)
        )
        ensure_fts_table(self._conv_engine, **schema_options(schema_policy))

    def _get_meta(self, conversation_id: str) -> SqlConversationMetadata | None:
        """
        Fetch the metadata row for a conversation from the Omnigent DB.

        Always goes through the Omnigent-DB session maker: in split-DB mode
        ``omnigent_conversation_metadata`` lives on a different engine than the
        caller's AP session, so the caller's session cannot serve it. A caller
        inside :func:`shared_read_scope` pays no second pool checkout for it
        when both logical databases share one engine.
        """
        with self._session("select_conversation_metadata_by_id") as meta_sess:
            row = meta_sess.execute(
                _SELECT_METADATA_ROW,
                {"workspace_id": current_workspace_id(), "conversation_id": conversation_id},
            ).one_or_none()
        # A Core row reads by attribute like the ORM row, but has no deferred columns.
        return cast(SqlConversationMetadata | None, row)

    def _lock_conversation(self, session: Session, conversation_id: str) -> None:
        """
        Acquire a row-level lock on the conversation to serialize
        position writes.

        On PostgreSQL, issues ``SELECT ... FOR UPDATE`` on the
        conversation row.

        On SQLite, issues a no-op ``UPDATE`` on the conversation
        row to escalate the transaction to ``RESERVED``. SQLite
        starts transactions as ``DEFERRED`` (read-only) by
        default — concurrent ``append()`` calls would otherwise
        both read the same ``next_position`` counter (or, for a
        pre-counter conversation, the same ``max(position)``) without
        holding any write lock, both allocate the same position, and
        both try to INSERT it → UNIQUE
        constraint failure on
        ``ix_conversation_items_conversation_id_position``.
        Reproduced 2026-04-30 in the user's 20-shell scenario:
        the agent loop's incremental tool-call persist raced the
        steering inbox's auto-injection of idle-notification user
        messages, both grabbed positions 34 + 35, the loser
        crashed with ``IntegrityError``. Issuing an UPDATE here
        escalates this transaction to ``RESERVED`` immediately,
        so a second concurrent transaction blocks on
        ``busy_timeout`` (20s, set in :func:`make_managed_session_maker`)
        rather than racing the read, and re-reads the up-to-date
        ``next_position`` counter (or, for a pre-counter conversation,
        ``max(position)``) once the holder commits.

        :param session: The active SQLAlchemy session.
        :param conversation_id: The conversation to lock,
            e.g. ``"conv_abc123"``.
        """
        if self._supports_for_update:
            stmt = (
                select(SqlConversation.id)
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.id == conversation_id,
                )
                .with_for_update()
            )
            session.execute(stmt)
        else:
            # SQLite: any UPDATE escalates the transaction to
            # RESERVED. Setting ``updated_at`` to itself is the
            # cheapest no-op write that achieves this — SQLite
            # actually executes it (no statement-level
            # short-circuit on equal values), which is what we
            # want here.
            session.execute(
                text(
                    "UPDATE conversations SET updated_at = updated_at "
                    "WHERE workspace_id = :workspace_id AND id = :id"
                ),
                # Raw SQL bypasses the Uuid16 decorator; bind the 16-byte form.
                {"workspace_id": current_workspace_id(), "id": uuid_to_bytes(conversation_id)},
            )

    def _lock_and_load_conversation(
        self,
        session: Session,
        conversation_id: str,
        label_keys: Sequence[str] = (),
        *,
        allow_key_share: bool = False,
    ) -> tuple[SqlConversation | None, dict[str, str]]:
        """
        Lock the conversation like :meth:`_lock_conversation` and load its row
        and the requested labels in the same read.

        Where ``FOR UPDATE`` is supported this is one statement; the label
        scalar subqueries are not locked. On SQLite the no-op ``UPDATE`` lock
        runs first, then one plain ``SELECT``.

        Under ``READ COMMITTED`` the labels come from the statement's snapshot,
        so a label committed while ``FOR UPDATE`` waited is not seen; callers
        that need it must re-read after locking.

        :param allow_key_share: Use PostgreSQL's FOR NO KEY UPDATE when the
            caller needs to exclude deletes but can allow key-share readers.
        :returns: The locked row (``None`` when it does not exist) and the
            requested labels that are set, keyed by label key.
        """
        workspace_id = current_workspace_id()
        label_columns = [
            select(SqlConversationLabel.value)
            .where(
                SqlConversationLabel.workspace_id == workspace_id,
                SqlConversationLabel.conversation_id == conversation_id,
                SqlConversationLabel.key == key,
            )
            .scalar_subquery()
            for key in label_keys
        ]
        stmt = (
            select(SqlConversation, *label_columns)
            .where(
                SqlConversation.workspace_id == workspace_id,
                SqlConversation.id == conversation_id,
            )
            .execution_options(populate_existing=True)
        )
        if self._supports_for_update:
            stmt = stmt.with_for_update(key_share=allow_key_share)
        else:
            self._lock_conversation(session, conversation_id)
        row = session.execute(stmt).first()
        if row is None:
            return None, {}
        labels = {
            key: value for key, value in zip(label_keys, row[1:], strict=True) if value is not None
        }
        return row[0], labels

    def create_conversation(
        self,
        kind: str = "default",
        title: str | None = None,
        parent_conversation_id: str | None = None,
        agent_id: str | None = None,
        runner_id: str | None = None,
        sub_agent_name: str | None = None,
        host_id: str | None = None,
        workspace: str | None = None,
        git_branch: str | None = None,
        terminal_launch_args: list[str] | None = None,
        conversation_id: str | None = None,
        project_id: str | None = None,
        inference_snapshot: dict[str, Any] | None = None,
        labels: dict[str, str] | None = None,
        reasoning_effort: str | None = None,
        model_override: str | None = None,
        cost_control_mode_override: str | None = None,
        subagent_routing_override: str | None = None,
        harness_override: str | None = None,
        side_chat_parent_id: str | None = None,
        *,
        fence_project: ProjectFence = False,
    ) -> Conversation:
        """
        Create a new conversation in the database.

        :param kind: Conversation type. ``"default"`` for
            user-initiated, ``"sub_agent"`` for sub-agent
            execution conversations.
        :param title: Optional title. Phase 4 named sub-agents
            store ``"<type>:<name>"`` so the partial unique
            index enforces ``(parent_conversation_id, title)``
            uniqueness within a parent.
        :param parent_conversation_id: Phase 4 — id of the
            owning parent conversation. ``None`` for top-level.
        :param agent_id: Agent to bind at creation time, e.g.
            ``"ag_abc123"``. ``None`` only for legacy rows or
            callers that cannot bind a conversation.
        :param runner_id: Optional runner binding to persist at
            creation time, e.g. ``"runner_abc123"``. Child
            sub-agent conversations inherit the parent's binding
            through this field so runner dispatch remains explicit
            in store state.
        :param sub_agent_name: For sub-agent sessions, the
            sub-agent type name within the parent's spec tree,
            e.g. ``"summarizer"``. ``None`` for top-level.
        :param host_id: Host that should launch the runner for
            this session, e.g. ``"host_a1b2c3d4..."``. ``None``
            for CLI-initiated sessions.
        :param workspace: Absolute path on disk where the runner
            should start, e.g. ``"/Users/corey/universe/src/foo"``.
            Required when ``host_id`` is set (DB check constraint
            ``ck_conversations_workspace_required_for_host``);
            optional for CLI-launched sessions that record their
            starting cwd for display. The caller passes the
            already-canonicalized realpath from
            ``host.stat`` — this method does no expansion. When a git
            worktree was created, this is the worktree directory path.
        :param git_branch: Git branch checked out in the session's
            worktree, e.g. ``"feature/login"``. Set only when the
            session was created with a server-created worktree;
            ``None`` otherwise. See designs/SESSION_GIT_WORKTREE.md.
        :param terminal_launch_args: Optional pass-through CLI args
            for a native terminal wrapper (claude / codex), e.g.
            ``["--dangerously-skip-permissions"]``. ``None`` leaves
            the column NULL; a list (including ``[]``) is JSON-encoded
            so the runner applies it when it auto-launches the
            terminal.
        :param conversation_id: Optional caller-supplied identifier.
            ``None`` generates a new random id.
        :returns: The newly created :class:`Conversation`.
        :raises NameAlreadyExistsError: If
            ``parent_conversation_id`` is set and a sibling row
            with the same ``title`` already exists.
        :raises IntegrityError: If ``host_id`` is set without
            ``workspace`` (the check constraint catches it).
        :raises ConversationAlreadyExistsError: If a caller-supplied
            ``conversation_id`` is already in use.
        """
        from sqlalchemy.exc import IntegrityError

        from omnigent.stores.conversation_store import (
            ConversationNotFoundError,
            NameAlreadyExistsError,
        )

        now = now_epoch()
        new_id = conversation_id if conversation_id is not None else generate_conversation_id()
        encoded_kind = encode_conversation_kind(kind)
        encoded_terminal_launch_args = (
            json.dumps(terminal_launch_args) if terminal_launch_args is not None else None
        )
        encoded_inference_snapshot = (
            json.dumps(inference_snapshot) if inference_snapshot is not None else None
        )
        encoded_overrides = _encode_session_overrides(
            {
                "reasoning_effort": reasoning_effort,
                "model_override": model_override,
                "cost_control_mode_override": cost_control_mode_override,
                "subagent_routing_override": subagent_routing_override,
                "harness_override": harness_override,
            }
        )
        prepared_labels = _prepare_label_updates(labels) if labels else {}
        try:
            # Get parent's root from AP, then write AP row and Omnigent meta separately.
            root_id = new_id
            if parent_conversation_id is not None:
                with self._conv_session("select_parent_conversation") as ap_sess:
                    parent_row = ap_sess.get(
                        SqlConversation,
                        (current_workspace_id(), parent_conversation_id),
                    )
                    if parent_row is None:
                        raise ConversationNotFoundError(
                            f"parent conversation {parent_conversation_id!r} does not exist"
                        )
                    root_id = parent_row.root_conversation_id
                    role_labels = _fetch_labels(
                        ap_sess,
                        parent_conversation_id,
                        keys=(PROJECT_IDENTITY_LABEL_KEY, ROLE_APPROVAL_REQUIRED_LABEL_KEY),
                    )
                    if role_labels:
                        prepared_labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] = "1"
                if inference_snapshot is None:
                    parent_meta = self._get_meta(parent_conversation_id)
                    encoded_inference_snapshot = (
                        parent_meta.inference_snapshot if parent_meta else None
                    )
            _validate_inference_snapshot(encoded_inference_snapshot)
            if parent_conversation_id is not None and not title:
                title = f"untitled:{new_id}"

            def insert_conversation(ap_sess: Session) -> tuple[SqlConversation, dict[str, str]]:
                # Application-level (parent, title) uniqueness — there is no DB
                # unique constraint. Only children are scoped; top-level sessions
                # (NULL parent) may reuse titles freely. The SELECT seeks this
                # parent's children via idx_conversations_parent and filters
                # title as a residual. Best-effort: a concurrent same-name create
                # can still race past this check, yielding a duplicate child
                # rather than an error (the common repeat-send path is served by
                # the runner's find-or-create pre-check, so this fires only on a
                # genuine collision).
                if parent_conversation_id is not None:
                    with query_name_scope(
                        "omnigent.conversation_store.select_duplicate_child_title"
                    ):
                        duplicate = ap_sess.execute(
                            select(SqlConversation.id)
                            .where(
                                SqlConversation.workspace_id == current_workspace_id(),
                                SqlConversation.parent_conversation_id == parent_conversation_id,
                                SqlConversation.title == (title or ""),
                            )
                            .limit(1)
                        ).first()
                    if duplicate is not None:
                        raise NameAlreadyExistsError(
                            f"sub-agent name already exists under parent "
                            f"{parent_conversation_id!r}: title={title!r}"
                        )
                creation_labels = dict(prepared_labels)
                # Workers retain the automated work that launched them even if
                # their parent later returns to an interactive turn. The creator
                # label holds the id callers see, so look its labels up by the stored id.
                creator_id = prepared_labels.get(CREATED_BY_SESSION_LABEL_KEY)
                for source_id in dict.fromkeys(
                    (
                        self._conversation_storage_id(creator_id) if creator_id else None,
                        parent_conversation_id,
                    )
                ):
                    if source_id is None:
                        continue
                    inherited = {}
                    for key in (SCHEDULED_TASK_ORIGIN_LABEL_KEY, SCHEDULED_TASK_RUN_LABEL_KEY):
                        label = ap_sess.get(
                            SqlConversationLabel, (current_workspace_id(), source_id, key)
                        )
                        if label is not None:
                            inherited[key] = label.value
                    if inherited:
                        creation_labels = {**inherited, **creation_labels}
                        break
                row = SqlConversation(
                    id=new_id,
                    created_at=now,
                    updated_at=now,
                    title=title or "",
                    parent_conversation_id=parent_conversation_id,
                    root_conversation_id=root_id,
                    agent_id=agent_id,
                    session_overrides=encoded_overrides,
                )
                ap_sess.add(row)
                if creation_labels:
                    _upsert_prepared_labels(ap_sess, new_id, creation_labels, now)
                return row, creation_labels

            row, creation_labels = run_write_transaction(
                self._conv_session_immediate,
                "insert_conversation",
                insert_conversation,
            )

            def insert_metadata(meta_sess: Session) -> SqlConversationMetadata:
                if fence_project:
                    require_project_for_filing(meta_sess, project_id, fence_project=fence_project)
                lock_host_for_binding(meta_sess, host_id)
                previous = (
                    meta_sess.get(SqlConversationMetadata, (current_workspace_id(), new_id))
                    if conversation_id is not None
                    else None
                )
                if previous is not None:
                    # ponytail: keep the binding so replacement can resume after a crash.
                    if previous.host_id != host_id:
                        raise OmnigentError(
                            "Incomplete conversation replacement must reuse its host",
                            code=ErrorCode.CONFLICT,
                        )
                    meta_sess.delete(previous)
                    meta_sess.flush()
                meta = SqlConversationMetadata(
                    id=new_id,
                    kind=encoded_kind,
                    runner_id=runner_id,
                    host_id=host_id,
                    sub_agent_name=sub_agent_name,
                    workspace=workspace,
                    git_branch=git_branch,
                    terminal_launch_args=encoded_terminal_launch_args,
                    inference_snapshot=encoded_inference_snapshot,
                    project_id=project_id,
                    side_chat_parent_id=side_chat_parent_id,
                )
                meta_sess.add(meta)
                return meta

            try:
                meta = run_write_transaction(
                    self._session_immediate,
                    "insert_conversation_metadata",
                    insert_metadata,
                )
            except OmnigentError:
                self._discard_unbound_conversation(new_id)
                raise
            return _to_conversation(row, meta, creation_labels)
        except IntegrityError as exc:
            # Translate a caller-supplied-id PK collision into a clean exception
            # type. Per-parent title uniqueness is enforced by the SELECT above,
            # not a DB constraint, so only the id PK violation is handled here;
            # other integrity violations (FK, check constraints) re-raise.
            #
            # Detection prefers the PK constraint name (Postgres/MySQL surface it
            # directly), and falls back on SQLite's failed-column signature:
            #   Postgres → "pk_conversations" (repo naming convention; the stock
            #     "conversations_pkey" is kept as a defensive fallback)
            #   MySQL    → duplicate entry ... for key '...PRIMARY'
            #   SQLite   → "conversations.id" (dotted) in the failed-UNIQUE clause.
            msg = str(exc).lower()
            is_id_unique_violation = conversation_id is not None and (
                "pk_conversations" in msg
                or "conversations_pkey" in msg
                or (
                    "duplicate entry" in msg
                    and ("for key 'primary'" in msg or "for key 'conversations.primary'" in msg)
                )
                or ("unique" in msg and "conversations.id" in msg)
            )
            if is_id_unique_violation:
                raise ConversationAlreadyExistsError(
                    f"conversation id {conversation_id!r} already exists"
                ) from exc
            raise

    def _discard_unbound_conversation(self, conversation_id: str) -> None:
        """Undo an unpublished conversation when metadata admission was rejected."""

        def write(session: Session) -> bool:
            keys = list(
                session.scalars(
                    select(SqlConversationLabel.key)
                    .where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id == conversation_id,
                    )
                    .order_by(SqlConversationLabel.key)
                    .limit(_DELETE_LABEL_BATCH_SIZE)
                )
            )
            if keys:
                session.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id == conversation_id,
                        SqlConversationLabel.key.in_(keys),
                    )
                )
            else:
                session.execute(
                    delete(SqlConversation).where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id == conversation_id,
                    )
                )
            return bool(keys)

        while run_write_transaction(
            self._conv_session_immediate, "discard_unbound_conversation", write
        ):
            pass

    def get_conversation(
        self, conversation_id: str, *, label_keys: tuple[str, ...] | None = None
    ) -> Conversation | None:
        """
        Fetch a conversation by its unique ID.

        Issues up to three queries: the conversation row (which carries the agent
        binding + per-session override blob), the Omnigent-DB metadata row, and
        a label fetch on ``conversation_labels``. They run inside a
        :func:`shared_read_scope` so the whole read costs one pool checkout per
        engine — one in single-DB mode, where the metadata table would otherwise
        force a second checkout (and, with ``pool_pre_ping``, a second network
        round trip) for every session read in the product.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param label_keys: Exact label keys to load; ``None`` loads all labels.
            An empty tuple skips the label query.
        :returns: The :class:`Conversation` if found, otherwise
            ``None``.
        """
        with shared_read_scope(), self._conv_session("select_conversation_by_id") as session:
            row = session.execute(
                _SELECT_CONVERSATION_ROW,
                {"workspace_id": current_workspace_id(), "conversation_id": conversation_id},
            ).one_or_none()
            if row is None:
                return None
            meta = self._get_meta(conversation_id)
            return _to_conversation(
                cast(SqlConversation, row),
                meta,
                _fetch_labels(session, conversation_id, keys=label_keys),
            )

    def get_session_list_cursor(self, conversation_id: str) -> SessionListCursor | None:
        with self._conv_session("resolve_session_list_cursor") as session:
            row = session.execute(
                select(
                    SqlConversation.id,
                    SqlConversation.root_conversation_id,
                    SqlConversation.created_at,
                    SqlConversation.updated_at,
                    self._tiebreaker_col,
                ).where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.id == conversation_id,
                )
            ).one_or_none()
        return SessionListCursor(*row) if row is not None else None

    def get_parent_launch_context(self, parent: Conversation) -> tuple[Conversation, Agent | None]:
        """Read the inference snapshot and bound agent together using both primary keys."""
        with self._session("get_parent_launch_context") as session:
            row = session.execute(
                select(SqlConversationMetadata.inference_snapshot, SqlAgent)
                .outerjoin(
                    SqlAgent,
                    and_(
                        SqlAgent.workspace_id == SqlConversationMetadata.workspace_id,
                        SqlAgent.id == parent.agent_id,
                    ),
                )
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == parent.id,
                )
            ).one_or_none()
            if row is None:
                return parent, None
            snapshot, agent = row
            return (
                replace(parent, inference_snapshot=json.loads(snapshot) if snapshot else None),
                sql_agent_to_entity(agent, session_id=parent.id) if agent is not None else None,
            )

    def get_conversation_placement(self, conversation_id: str) -> ConversationPlacement | None:
        """Read the session's root, parent, archived flag and side-chat parent alone.

        Unlike :meth:`get_conversation`, this skips the labels and every other
        metadata column, including the session state, which can grow.
        """
        # As in get_conversation, one pool checkout serves both reads when the metadata,
        # which can live on another engine, shares this one.
        with shared_read_scope(), self._conv_session("select_conversation_placement") as session:
            row = session.execute(
                select(
                    SqlConversation.id,
                    SqlConversation.root_conversation_id,
                    SqlConversation.parent_conversation_id,
                    SqlConversation.archived,
                ).where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.id == conversation_id,
                )
            ).first()
            if row is None:
                return None
            with self._session("select_conversation_side_chat_parent") as meta_session:
                side_chat_parent_id = meta_session.scalar(
                    select(SqlConversationMetadata.side_chat_parent_id).where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id == conversation_id,
                    )
                )
        return ConversationPlacement(
            id=row.id,
            root_conversation_id=row.root_conversation_id,
            parent_conversation_id=row.parent_conversation_id,
            archived=bool(row.archived),
            side_chat=side_chat_parent_id is not None,
        )

    def has_stored_conversation(self, conversation_id: str) -> bool:
        """Read an AP primary key in the database id form emitted by delete hooks."""
        with self._conv_session("select_stored_conversation_exists") as session:
            return (
                session.scalar(
                    select(SqlConversation.id)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id == conversation_id,
                    )
                    .limit(1)
                )
                is not None
            )

    def find_conversation_by_external_session_id(
        self,
        external_session_id: str,
    ) -> Conversation | None:
        """Find an existing conversation wrapping one external (harness) session id.

        Matches the ``external_session_id`` column, which both an imported
        transcript and a natively-run session populate, so an import dedupes
        against a prior import and against a native run of the same underlying
        session alike. Returns the earliest-created match when more than one row
        carries the id (the historical duplicate a fixed dedup should collapse).
        """
        if bounded_store_reads_enabled():
            workspace_id = current_workspace_id()
            meta_dialect_name = self._engine.dialect.name
            hydrate_chunk = _external_session_hydrate_chunk_size(self._conv_engine.dialect.name)
            # Release any ambient shared_read_scope() checkout before opening sequential
            # per-page transactions so pool_size=1, max_overflow=0 never deadlocks.
            release_shared_read_session(self._engine)
            release_shared_read_session(self._conv_engine)
            earliest: Conversation | None = None
            after_id: str | None = None
            while True:
                stmt = (
                    select(SqlConversationMetadata.id)
                    .with_hint(
                        SqlConversationMetadata,
                        "FORCE INDEX (ix_conversation_metadata_external_session_id)",
                        dialect_name="mysql",
                    )
                    .where(
                        SqlConversationMetadata.workspace_id == workspace_id,
                        SqlConversationMetadata.external_session_id == external_session_id,
                    )
                )
                if after_id is not None:
                    stmt = stmt.where(
                        keyset_after(meta_dialect_name, (SqlConversationMetadata.id,), (after_id,))
                    )
                stmt = stmt.order_by(SqlConversationMetadata.id).limit(
                    _EXTERNAL_SESSION_ID_PAGE_SIZE
                )
                with self._unshared_session(
                    "select_conversation_by_external_session_id"
                ) as session:
                    page = list(session.execute(stmt).scalars().all())
                for start in range(0, len(page), hydrate_chunk):
                    chunk = page[start : start + hydrate_chunk]
                    for conv in self.get_conversations(chunk, label_keys=()).values():
                        if earliest is None or (conv.created_at, conv.id) < (
                            earliest.created_at,
                            earliest.id,
                        ):
                            earliest = conv
                    # Release any shared checkout opened by get_conversations before the next
                    # chunk or unshared metadata page.
                    release_shared_read_session(self._engine)
                    release_shared_read_session(self._conv_engine)
                if len(page) < _EXTERNAL_SESSION_ID_PAGE_SIZE:
                    if earliest is not None:
                        earliest = replace(
                            earliest,
                            labels=self._fetch_labels_independent_pages(workspace_id, earliest.id),
                        )
                    return earliest
                after_id = page[-1]

        with self._session("select_conversation_by_external_session_id") as session:
            ids = list(
                session.execute(
                    select(SqlConversationMetadata.id).where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.external_session_id == external_session_id,
                    )
                ).scalars()
            )
        matches = sorted(
            self.get_conversations(ids).values(),
            key=lambda c: (c.created_at, c.id),
        )
        return matches[0] if matches else None

    def _fetch_labels_independent_pages(
        self, workspace_id: int, conversation_id: str
    ) -> dict[str, str]:
        """Page all ordinary labels for one conversation in independent unshared transactions."""
        params: dict[str, Any] = {
            "workspace_id": workspace_id,
            "conversation_id": conversation_id,
        }
        dialect_name = self._conv_engine.dialect.name
        collected: list[tuple[str, str]] = []
        for key_range, first_stmt in _SELECT_LABEL_RANGE_FIRST_PAGES:
            with self._conv_unshared_session("select_conversation_labels") as session:
                page = session.execute(first_stmt, params).tuples().all()
            collected.extend(page)
            while len(page) == _LABEL_PAGE_SIZE:
                later = (
                    _SELECT_LABELS_BOUNDED_BASE.where(
                        key_range,
                        keyset_after(dialect_name, (_CONVERSATION_LABELS.c.key,), (page[-1][0],)),
                    )
                    .order_by(_CONVERSATION_LABELS.c.key)
                    .limit(_LABEL_PAGE_SIZE)
                )
                with self._conv_unshared_session("select_conversation_labels") as session:
                    page = session.execute(later, params).tuples().all()
                collected.extend(page)
        return {
            key: value for key, value in collected if not key.startswith(RECOVERY_LABEL_PREFIX)
        }

    def existing_external_session_ids(self, external_session_ids: list[str]) -> set[str]:
        """Which of these external ids a live conversation still records.

        One ``LIMIT 1`` metadata probe per id, at most :data:`_MAX_EXTERNAL_ID_PROBES` per call.
        Each candidate is then read by primary key in the conversation store. A delete commits
        the conversation rows first and its metadata cleanup is best effort, so a metadata row
        can outlive its conversation; that id must not count as imported. A candidate hidden
        behind a duplicate row is reported absent too, and its session is then read again.
        """
        probed = external_session_ids[:_MAX_EXTERNAL_ID_PROBES]
        if not probed:
            return set()
        workspace_id = current_workspace_id()
        candidates: dict[str, str] = {}
        with self._session("select_existing_external_session_ids") as session:
            for external_session_id in probed:
                conversation_id = session.scalar(
                    _external_session_probe(external_session_id, workspace_id)
                )
                if conversation_id is not None:
                    candidates[conversation_id] = external_session_id
        live = self.get_conversations(list(candidates), label_keys=())
        return {
            external_session_id
            for conversation_id, external_session_id in candidates.items()
            if conversation_id in live
        }

    def get_runner_ids(self, conversation_ids: list[str]) -> dict[str, str | None]:
        """
        Single ``SELECT id, runner_id WHERE id IN (...)`` — bulk
        variant of :meth:`get_conversation` for the runner-dot path.
        Missing ids are omitted; ids without a bound runner map to
        ``None``.
        """
        if not conversation_ids:
            return {}
        unique_ids = list(set(conversation_ids))
        with self._session("select_runner_ids") as session:
            rows = session.execute(
                select(SqlConversationMetadata.id, SqlConversationMetadata.runner_id).where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id.in_(unique_ids),
                )
            ).all()
        return {row.id: row.runner_id for row in rows}

    def get_runner_liveness(self, conversation_id: str) -> tuple[str | None, int | None] | None:
        """Read one session's bound runner and heartbeat from the metadata DB only."""
        with self._session("get_runner_liveness") as session:
            row = session.execute(
                select(
                    SqlConversationMetadata.runner_id,
                    SqlConversationMetadata.runner_last_seen,
                ).where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == conversation_id,
                )
            ).one_or_none()
        return (row.runner_id, row.runner_last_seen) if row is not None else None

    def get_session_connectivity(
        self, conversation_ids: list[str]
    ) -> dict[str, SessionConnectivity]:
        """
        Return connectivity fields for a batch of sessions in one query.

        Two bulk ``SELECT`` s — one over ``conversations`` for the
        runner/host binding, one over ``conversation_labels`` for the
        fork-source connectivity marker — instead of the per-id
        ``get_conversation`` + labels fan-out the sidebar online-dot used
        to drive. See the abstract method for the contract.

        :param conversation_ids: Session/conversation IDs to look up,
            e.g. ``["conv_abc123", "conv_def456"]``.
        :returns: Mapping ``conversation_id -> SessionConnectivity``;
            ids without a conversation row are omitted.
        """
        if not conversation_ids:
            return {}
        unique_ids = list(set(conversation_ids))
        # runner_id and host_id are in the Omnigent DB (metadata).
        with self._session("get_session_connectivity") as session:
            meta_rows = session.execute(
                select(
                    SqlConversationMetadata.id,
                    SqlConversationMetadata.runner_id,
                    SqlConversationMetadata.host_id,
                    SqlConversationMetadata.runner_last_seen,
                ).where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id.in_(unique_ids),
                )
            ).all()
        # Connectivity markers are in the AP DB. Both signal on presence:
        # the fork-source label forces an unbound clone to pick a workspace;
        # the import-source label marks a transcript with no live executor.
        with self._conv_session("get_session_connectivity") as ap_sess:
            label_rows = ap_sess.execute(
                select(
                    SqlConversationLabel.conversation_id,
                    SqlConversationLabel.key,
                    SqlConversationLabel.value,
                ).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id.in_(unique_ids),
                    SqlConversationLabel.key.in_([FORK_SOURCE_LABEL_KEY, IMPORT_SOURCE_LABEL_KEY]),
                )
            ).all()
        needs_workspace_ids = {
            row.conversation_id for row in label_rows if row.key == FORK_SOURCE_LABEL_KEY
        }
        imported_ids = {
            row.conversation_id for row in label_rows if row.key == IMPORT_SOURCE_LABEL_KEY
        }
        return {
            row.id: SessionConnectivity(
                runner_id=row.runner_id,
                host_id=row.host_id,
                needs_workspace=row.id in needs_workspace_ids,
                imported=row.id in imported_ids,
                runner_last_seen=row.runner_last_seen,
            )
            for row in meta_rows
        }

    def get_session_activity(self, conversation_ids: list[str]) -> dict[str, SessionActivity]:
        """One ``SELECT`` per database for the ids' activity and usage."""
        if not conversation_ids:
            return {}
        unique_ids = list(set(conversation_ids))
        with self._conv_session("get_session_activity") as session:
            updated = session.execute(
                select(
                    SqlConversation.id, SqlConversation.updated_at, SqlConversation.archived
                ).where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.id.in_(unique_ids),
                )
            ).all()
            current_runs = dict(
                session.execute(
                    select(SqlConversationLabel.conversation_id, SqlConversationLabel.value).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id.in_(unique_ids),
                        SqlConversationLabel.key == SCHEDULED_TASK_RUN_LABEL_KEY,
                    )
                )
                .tuples()
                .all()
            )
        if not updated:
            return {}
        with self._session("get_session_activity") as session:
            meta_rows = session.execute(
                select(
                    SqlConversationMetadata.id,
                    SqlConversationMetadata.live_status,
                    SqlConversationMetadata.session_usage,
                    SqlConversationMetadata.pending_elicitation_count,
                    SqlConversationMetadata.runner_id,
                    SqlConversationMetadata.blocked_on,
                    SqlConversationMetadata.runner_last_seen,
                ).where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id.in_([row.id for row in updated]),
                )
            ).all()
        statuses = {row.id: row.live_status for row in meta_rows}
        pending_counts = {row.id: row.pending_elicitation_count for row in meta_rows}
        runner_ids = {row.id: row.runner_id for row in meta_rows}
        blocked = {row.id: row.blocked_on for row in meta_rows}
        runner_seen = {row.id: row.runner_last_seen for row in meta_rows}
        costs = {
            row.id: json.loads(row.session_usage).get("total_cost_usd")
            for row in meta_rows
            if row.session_usage
        }
        activity: dict[str, SessionActivity] = {}
        for row in updated:
            status = statuses.get(row.id)
            try:
                live_status = decode_session_live_status(status) if status is not None else None
            except ValueError:
                # A newer replica's status must not drop the rest of the batch.
                live_status = None
            activity[row.id] = SessionActivity(
                updated_at=row.updated_at,
                live_status=live_status,
                total_cost_usd=costs.get(row.id),
                pending_elicitation_count=pending_counts.get(row.id),
                runner_id=runner_ids.get(row.id),
                archived=bool(row.archived),
                current_run_id=current_runs.get(row.id),
                blocked_on=blocked.get(row.id) or None,
                runner_last_seen=runner_seen.get(row.id),
            )
        return activity

    def get_conversations(
        self, conversation_ids: list[str], *, label_keys: tuple[str, ...] | None = None
    ) -> dict[str, Conversation]:
        """
        Bulk variant of :meth:`get_conversation` — one ``SELECT ... WHERE
        id IN (...)`` for the rows plus one batched label query, so the
        watch-set rescan costs a constant number of round-trips instead
        of one per id. Missing ids are omitted from the result.

        :param conversation_ids: Conversation ids to fetch,
            e.g. ``["conv_abc123", "conv_def456"]``. Duplicates are
            tolerated; empty input returns ``{}`` without a query.
        :param label_keys: Exact label keys to hydrate; ``None`` loads all labels.
        :returns: Mapping ``{conversation_id: Conversation}`` for the
            ids that resolved to a row.
        """
        if not conversation_ids:
            return {}
        workspace_id = current_workspace_id()
        if bounded_store_reads_enabled():
            return self._get_conversations_bounded(
                workspace_id, conversation_ids, label_keys=label_keys
            )
        with self._conv_session("get_conversations") as session:
            rows = session.execute(
                _SELECT_CONVERSATION_ROWS,
                {"workspace_id": workspace_id, "conversation_ids": list(set(conversation_ids))},
            ).all()
            # Batch the labels in the same session so the bulk fetch sees a
            # consistent snapshot and avoids the per-row label fan-out that
            # get_conversation incurs.
            labels_by_conv = _fetch_labels_bulk(session, [row.id for row in rows], keys=label_keys)
        meta_rows: Sequence[Any] = []
        if rows:
            with self._session("get_conversations") as meta_sess:
                meta_rows = meta_sess.execute(
                    _SELECT_METADATA_ROWS,
                    {"workspace_id": workspace_id, "conversation_ids": [row.id for row in rows]},
                ).all()
        meta_by_id = {meta.id: meta for meta in meta_rows}
        # Core rows read by attribute like ORM rows, but have no deferred columns.
        return {
            row.id: _to_conversation(
                cast(SqlConversation, row),
                cast(SqlConversationMetadata | None, meta_by_id.get(row.id)),
                labels_by_conv.get(row.id, {}),
            )
            for row in rows
        }

    def _get_conversations_bounded(
        self,
        workspace_id: int,
        conversation_ids: list[str],
        *,
        label_keys: tuple[str, ...] | None = None,
    ) -> dict[str, Conversation]:
        """Hydrate conversations in <=200-ID PK chunks and bounded label pages."""
        # Deduplicate by Uuid16 bind bytes: canonicalize 16-byte UUIDs while preserving
        # accepted short-decoded and invalid strings verbatim for legacy bind/result parity.
        seen_bytes: set[bytes] = set()
        canonical_ids: list[str] = []
        passthrough_ids: list[str] = []
        bind_for_db_id: dict[str, str] = {}
        for cid in dict.fromkeys(conversation_ids):
            try:
                decoded = uuid_to_bytes(cid)
            except ValueError:
                passthrough_ids.append(cid)
                continue
            if decoded in seen_bytes:
                continue
            seen_bytes.add(decoded)
            hex_id = decoded.hex()
            if len(decoded) == 16:
                canonical_ids.append(hex_id)
                bind_for_db_id[hex_id] = hex_id
            else:
                passthrough_ids.append(cid)
                bind_for_db_id[hex_id] = cid
        query_ids = sorted(canonical_ids) + passthrough_ids

        # Release any ambient shared_read_scope() checkouts before sequential unshared
        # chunk/page transactions so pool_size=1, max_overflow=0 never deadlocks.
        release_shared_read_session(self._conv_engine)
        release_shared_read_session(self._engine)

        conv_chunk_size = (
            _D1_IDS_PER_STATEMENT
            if self._conv_engine.dialect.name == "cloudflare_d1"
            else _GET_CONVERSATIONS_CHUNK_SIZE
        )
        rows: list[Any] = []
        for start in range(0, len(query_ids), conv_chunk_size):
            chunk = query_ids[start : start + conv_chunk_size]
            with self._conv_unshared_session("get_conversations") as session:
                rows.extend(
                    session.execute(
                        _SELECT_CONVERSATION_ROWS_BOUNDED,
                        {"workspace_id": workspace_id, "conversation_ids": chunk},
                    ).all()
                )
        if not rows:
            return {}

        found_bind_ids = [
            bind_for_db_id.get(row.id, row.id) for row in sorted(rows, key=lambda r: r.id)
        ]
        labels_by_conv = _fetch_runner_session_labels(
            lambda: self._conv_unshared_session("get_conversations"),
            found_bind_ids,
            keys=label_keys,
        )

        meta_chunk_size = (
            _D1_IDS_PER_STATEMENT
            if self._engine.dialect.name == "cloudflare_d1"
            else _GET_CONVERSATIONS_CHUNK_SIZE
        )
        meta_rows: list[Any] = []
        for start in range(0, len(found_bind_ids), meta_chunk_size):
            chunk = found_bind_ids[start : start + meta_chunk_size]
            with self._unshared_session("get_conversations") as meta_sess:
                meta_rows.extend(
                    meta_sess.execute(
                        _SELECT_METADATA_ROWS_BOUNDED,
                        {"workspace_id": workspace_id, "conversation_ids": chunk},
                    ).all()
                )
        meta_by_id = {meta.id: meta for meta in meta_rows}
        return {
            row.id: _to_conversation(
                cast(SqlConversation, row),
                cast(SqlConversationMetadata | None, meta_by_id.get(row.id)),
                labels_by_conv.get(row.id, {}),
            )
            for row in rows
        }

    def list_child_conversation_ids_by_parent(
        self,
        parent_conversation_ids: list[str],
    ) -> dict[str, list[str]]:
        """
        Return direct sub-agent child ids grouped by parent conversation.

        A conversation has a parent iff it is a sub-agent (``kind`` is fully
        determined by parent nullness), so filtering on
        ``parent_conversation_id IN (...)`` alone already yields exactly the
        sub-agent children — no metadata ``kind`` lookup needed. This resolves
        as one batched query on the AP ``idx_conversations_parent`` index,
        giving sidebar session-list status roll-up one identity query instead
        of one full child listing per visible parent row.

        :param parent_conversation_ids: Parent conversation ids to
            inspect, e.g. ``["conv_parent1", "conv_parent2"]``.
            Duplicates are tolerated.
        :returns: Mapping from every unique input parent id to direct
            child ids. Parents with no direct sub-agent children, or ids
            that do not exist, map to an empty list.
        """
        if not parent_conversation_ids:
            return {}
        if bounded_store_reads_enabled():
            # Release any ambient shared_read_scope() checkout on _conv_engine first so
            # independent per-page transactions never require two concurrent pool slots
            # (e.g. pool_size=1, max_overflow=0) while still bounding transaction lifetime.
            release_shared_read_session(self._conv_engine)
            return self._child_conversation_ids_by_parent_paged(
                lambda: self._conv_unshared_session("list_child_conversation_ids_by_parent"),
                parent_conversation_ids,
            )
        with self._conv_session("list_child_conversation_ids_by_parent") as ap_sess:
            return self._child_conversation_ids_by_parent(ap_sess, parent_conversation_ids)

    def _child_conversation_ids_by_parent(
        self, ap_sess: Session, parent_conversation_ids: list[str]
    ) -> dict[str, list[str]]:
        if bounded_store_reads_enabled():
            return self._child_conversation_ids_by_parent_paged(
                lambda: nullcontext(ap_sess), parent_conversation_ids
            )
        unique_ids = list(dict.fromkeys(parent_conversation_ids))
        result: dict[str, list[str]] = {parent_id: [] for parent_id in unique_ids}
        if not unique_ids:
            return result
        stmt = (
            select(SqlConversation.parent_conversation_id, SqlConversation.id)
            .where(SqlConversation.workspace_id == current_workspace_id())
            .where(SqlConversation.parent_conversation_id.in_(unique_ids))
            .order_by(
                SqlConversation.parent_conversation_id,
                desc(SqlConversation.created_at),
                desc(self._tiebreaker_col),
            )
        )
        rows = ap_sess.execute(stmt).all()
        for parent_id, child_id in rows:
            if parent_id is not None:
                result[parent_id].append(child_id)
        return result

    def _child_conversation_ids_by_parent_paged(
        self,
        open_session: Callable[[], AbstractContextManager[Session]],
        parent_conversation_ids: list[str],
    ) -> dict[str, list[str]]:
        """
        Bounded equivalent of :meth:`_child_conversation_ids_by_parent`.

        Reads ``idx_conversations_parent`` in bounded ``UNION ALL`` equality-seek
        batches (at most ``_CHILD_IDS_UNION_PARENTS * _CHILD_IDS_MAX_ROWS_PER_STATEMENT``
        = 10,000 rows per statement) and continues any full parent via ``keyset_after``
        on ``(created_at DESC, id DESC)`` across all dialects, matching
        :meth:`list_child_conversation_ids_page` without a SQLite temp B-tree.
        Each batch and continuation page runs in its own session from *open_session*
        (short-lived ``READ COMMITTED`` reads for ``list_child_conversation_ids_by_parent``,
        or the caller's transaction when invoked from subtree deletion).
        """
        unique_ids = list(dict.fromkeys(parent_conversation_ids))
        result: dict[str, list[str]] = {parent_id: [] for parent_id in unique_ids}
        if not unique_ids:
            return result
        # Canonicalize and deduplicate DB-equivalent spellings (bare hex, dashed UUIDs,
        # legacy conv_-prefixed IDs) before constructing SQL branches, while mapping each
        # canonical ID back to every original caller key in ``result``.
        canonical_ids: list[str] = []
        keys_by_canonical: dict[str, list[str]] = {}
        for parent_id in unique_ids:
            try:
                canonical = uuid_to_bytes(parent_id).hex()
            except ValueError:
                canonical = parent_id
            if canonical not in keys_by_canonical:
                canonical_ids.append(canonical)
                keys_by_canonical[canonical] = []
            keys_by_canonical[canonical].append(parent_id)
        workspace_id = current_workspace_id()
        dialect = self._conv_engine.dialect
        dialect_name = dialect.name
        is_sqlite_family = isinstance(dialect, SQLiteDialect) or dialect_name == "cloudflare_d1"
        newest_first = (desc(SqlConversation.created_at), desc(SqlConversation.id))
        page_rows = _CHILD_IDS_MAX_ROWS_PER_STATEMENT
        union_parents = _CHILD_IDS_UNION_PARENTS
        for start in range(0, len(canonical_ids), union_parents):
            batch_ids = canonical_ids[start : start + union_parents]
            branches = [
                select(
                    SqlConversation.parent_conversation_id,
                    SqlConversation.created_at,
                    SqlConversation.id,
                )
                .with_hint(
                    SqlConversation,
                    "FORCE INDEX (idx_conversations_parent)",
                    dialect_name="mysql",
                )
                .where(
                    SqlConversation.workspace_id == workspace_id,
                    SqlConversation.parent_conversation_id == parent_id,
                )
                .order_by(*newest_first)
                .limit(page_rows)
                for parent_id in batch_ids
            ]
            with open_session() as ap_sess:
                if len(branches) == 1:
                    batch_rows = list(ap_sess.execute(branches[0]).all())
                elif is_sqlite_family:
                    # SQLite and Cloudflare D1 reject parenthesized per-branch ORDER BY/LIMIT
                    # inside UNION ALL; wrapping each branch in a subquery keeps one statement
                    # (and <= 20 * 4 = 80 binds <= D1's 100-bind ceiling).
                    batch_rows = list(
                        ap_sess.execute(
                            union_all(*(select(branch.subquery()) for branch in branches))
                        ).all()
                    )
                else:
                    batch_rows = list(ap_sess.execute(union_all(*branches)).all())
            first_page_by_parent: dict[str, list[tuple[int, str]]] = {}
            for parent_id, created_at, child_id in batch_rows:
                if parent_id is None:
                    continue
                first_page_by_parent.setdefault(parent_id, []).append((created_at, child_id))
            for canonical_id in batch_ids:
                parent_rows = first_page_by_parent.get(canonical_id)
                if not parent_rows:
                    continue
                # Branch-local ORDER BY selects page membership, not compound arrival order.
                parent_rows.sort(key=lambda row: (row[0], row[1]), reverse=True)
                children = [child_id for _, child_id in parent_rows]
                if len(parent_rows) >= page_rows:
                    created_at, child_id = parent_rows[-1]
                    while True:
                        with open_session() as ap_sess:
                            tail = list(
                                ap_sess.execute(
                                    select(SqlConversation.created_at, SqlConversation.id)
                                    .with_hint(
                                        SqlConversation,
                                        "FORCE INDEX (idx_conversations_parent)",
                                        dialect_name="mysql",
                                    )
                                    .where(
                                        SqlConversation.workspace_id == workspace_id,
                                        SqlConversation.parent_conversation_id == canonical_id,
                                        keyset_after(
                                            dialect_name,
                                            (SqlConversation.created_at, SqlConversation.id),
                                            (created_at, child_id),
                                            descending=True,
                                        ),
                                    )
                                    .order_by(*newest_first)
                                    .limit(page_rows)
                                ).all()
                            )
                        children.extend(row[1] for row in tail)
                        if len(tail) < page_rows:
                            break
                        created_at, child_id = tail[-1][0], tail[-1][1]
                for orig_key in keys_by_canonical[canonical_id]:
                    result[orig_key].extend(children)
        return result

    def list_child_conversation_ids_page(
        self,
        parent_conversation_id: str,
        *,
        after: tuple[int, str] | None = None,
        limit: int = 128,
    ) -> list[tuple[str, int]]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        stmt = select(SqlConversation.id, SqlConversation.created_at).where(
            SqlConversation.workspace_id == current_workspace_id(),
            SqlConversation.parent_conversation_id == parent_conversation_id,
        )
        if after is not None:
            stmt = stmt.where(tuple_(SqlConversation.created_at, SqlConversation.id) < after)
        with self._conv_session("list_child_conversation_ids_page") as ap_sess:
            return [
                (child_id, created_at)
                for child_id, created_at in ap_sess.execute(
                    stmt.order_by(
                        desc(SqlConversation.created_at), desc(SqlConversation.id)
                    ).limit(limit)
                ).all()
            ]

    # The window read below queries the tables directly. A subclass whose listing
    # translates ids or filters rows would get children its listing doesn't
    # return, so it serves only a class that sets this in its own body.
    _CHILD_LABEL_WINDOW_READ: ClassVar[bool] = True

    def find_sub_agent_children_by_label_page(
        self,
        parent_conversation_id: str,
        label_values: Mapping[str, Collection[str]],
        *,
        after: str | None = None,
        include_archived: bool = False,
    ) -> PagedList[Conversation]:
        """Examine the next window of the parent's children and hydrate its matches.

        One window SELECT, plus a cursor lookup on later pages, then the matches'
        hydration in batches. A subclass gets the listing-based
        default until it sets ``_CHILD_LABEL_WINDOW_READ = True`` in its own class
        body.
        """
        # SQLite's listing breaks creation-time ties by rowid, which the parent index
        # does not serve, so a bounded window cannot follow its order.
        if (
            not type(self).__dict__.get("_CHILD_LABEL_WINDOW_READ", False)
            or self._conv_engine.dialect.name == "sqlite"
        ):
            return super().find_sub_agent_children_by_label_page(
                parent_conversation_id,
                label_values,
                after=after,
                include_archived=include_archived,
            )
        matched_ids, last_id, has_more = self._sub_agent_child_label_window(
            parent_conversation_id, label_values, after, include_archived=include_archived
        )
        children: dict[str, Conversation] = {}
        for batch_ids in batched(matched_ids, _CHILD_LABEL_HYDRATE_BATCH_SIZE):
            children.update(self.get_conversations(list(batch_ids)))
        # Recheck archival after hydration; deletion can also race the window read.
        data = [
            children[child_id]
            for child_id in matched_ids
            if child_id in children and (include_archived or not children[child_id].archived)
        ]
        return PagedList(
            data=data,
            first_id=data[0].id if data else None,
            last_id=last_id,
            has_more=has_more,
        )

    def _sub_agent_child_label_window(
        self,
        parent_conversation_id: str,
        label_values: Mapping[str, Collection[str]],
        after: str | None,
        *,
        include_archived: bool = False,
    ) -> tuple[list[str], str | None, bool]:
        """
        Match labels over the next ``_CHILD_LABEL_WINDOW`` children of a parent.

        One window SELECT, plus a cursor lookup on later pages; nothing is hydrated
        here. The window is an index range on ``idx_conversations_parent``
        with no residual filter, so it examines at most the window's rows however
        many of them are archived; ``archived`` and the label probe (on the
        ``conversation_labels`` primary key) apply to the window's rows only.

        :param parent_conversation_id: Parent conversation id, e.g. ``"conv_parent987"``.
        :param label_values: Accepted values per label key; keys with no values
            are ignored.
        :param after: Id of the last child the previous window examined, or ``None``.
        :param include_archived: Also match archived children.
        :returns: The window's matching child ids in ``list_conversations``
            order, the last child id examined (``None`` for an empty window), and
            whether children remain after it.
        :raises StaleCursorError: If *after* no longer exists.
        """
        wanted = {key: list(values) for key, values in label_values.items() if values}
        if not wanted:
            return [], None, False
        with self._conv_session("find_sub_agent_children_by_label_page") as session:
            window_stmt: Any = select(
                SqlConversation.workspace_id,
                SqlConversation.id,
                SqlConversation.archived,
                SqlConversation.created_at,
                self._tiebreaker_col.label("tiebreaker"),
            ).where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.parent_conversation_id == parent_conversation_id,
            )
            if after:
                window_stmt = self._apply_cursor(
                    session,
                    window_stmt,
                    after,
                    SqlConversation.created_at,
                    True,
                    tiebreaker_col=self._tiebreaker_col,
                    forward=True,
                )
            # A derived table, since MySQL rejects LIMIT inside IN (subquery).
            window = (
                window_stmt.order_by(desc(SqlConversation.created_at), desc(self._tiebreaker_col))
                .limit(_CHILD_LABEL_WINDOW + 1)
                .subquery("child_window")
            )
            # MySQL collations usually ignore case and trailing spaces. The plain key
            # comparison stays beside the exact one so the probe seeks the primary key.
            exact: Callable[[Any], Any] = (
                _mysql_byte_exact
                if self._conv_engine.dialect.name == "mysql"
                else lambda expression: expression
            )
            label_match = (
                select(SqlConversationLabel.conversation_id)
                .where(
                    SqlConversationLabel.workspace_id == window.c.workspace_id,
                    SqlConversationLabel.conversation_id == window.c.id,
                    or_(
                        *(
                            and_(
                                SqlConversationLabel.key == key,
                                exact(SqlConversationLabel.key) == exact(literal(key)),
                                exact(SqlConversationLabel.value).in_(
                                    [exact(literal(value)) for value in values]
                                ),
                            )
                            for key, values in wanted.items()
                        )
                    ),
                )
                .exists()
            )
            rows = session.execute(
                select(
                    window.c.id,
                    case(
                        (
                            label_match
                            if include_archived
                            else and_(window.c.archived.is_(False), label_match),
                            1,
                        ),
                        else_=0,
                    ),
                ).order_by(desc(window.c.created_at), desc(window.c.tiebreaker))
            ).all()
        has_more = len(rows) > _CHILD_LABEL_WINDOW
        rows = rows[:_CHILD_LABEL_WINDOW]
        return (
            [child_id for child_id, matched in rows if matched],
            rows[-1][0] if rows else None,
            has_more,
        )

    def list_project_conversation_ids_page(
        self,
        project_id: str,
        *,
        after: str | None = None,
        include_after: bool = False,
        limit: int = 128,
    ) -> list[str]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        meta = SqlConversationMetadata
        stmt = select(meta.id).where(
            meta.workspace_id == current_workspace_id(), meta.project_id == project_id
        )
        if after is not None:
            stmt = stmt.where(meta.id >= after if include_after else meta.id > after)
        with self._session("list_project_conversation_ids_page") as session:
            return list(session.scalars(stmt.order_by(meta.id).limit(limit)))

    def project_text_refresh_page(
        self,
        project_id: str,
        *,
        identity_id: str | None,
        after: str | None,
        examined_budget: int,
    ) -> ProjectTextRefreshPage:
        """Examine up to *examined_budget* project rows and keep the matching session ids.

        The metadata rows come from the project index in id order, with the runner
        binding read alongside them. Conversation and label rows, which may live in the
        conversations database, are then read for just those ids.
        """
        if examined_budget <= 0:
            raise ValueError("examined_budget must be positive")
        meta = SqlConversationMetadata
        conversation = SqlConversation
        label = SqlConversationLabel
        workspace = current_workspace_id()
        bound = select(meta.id, meta.runner_id).where(
            meta.workspace_id == workspace, meta.project_id == project_id
        )
        if after is not None:
            bound = bound.where(meta.id > after)
        with self._session("project_text_refresh_metadata_page") as session:
            rows = list(session.execute(bound.order_by(meta.id).limit(examined_budget)))
        if not rows:
            return ProjectTextRefreshPage(candidates=[], examined=0, next_after=None)
        ids = [session_id for session_id, _runner_id in rows]
        bound_ids = {session_id for session_id, runner_id in rows if runner_id is not None}
        with self._conv_session("project_text_refresh_conversation_page") as session:
            live = set(
                session.scalars(
                    select(conversation.id).where(
                        conversation.workspace_id == workspace,
                        conversation.id.in_(bound_ids),
                        conversation.agent_id.is_not(None),
                        conversation.archived.is_(False),
                    )
                )
            )
            if identity_id is not None:
                live &= set(
                    session.scalars(
                        select(label.conversation_id).where(
                            label.workspace_id == workspace,
                            label.conversation_id.in_(live),
                            label.key == PROJECT_IDENTITY_LABEL_KEY,
                            label.value == identity_id,
                        )
                    )
                )
        candidates = [session_id for session_id in ids if session_id in live]
        full_page = len(rows) == examined_budget
        return ProjectTextRefreshPage(
            candidates=candidates,
            examined=len(rows),
            next_after=ids[-1] if full_page else None,
        )

    def retire_idle_run_sandbox(
        self,
        host_id: str,
        *,
        expected_host: Any,
        conversation_id: str | None,
        offline_before: int,
        within_budget: Callable[[], bool] | None = None,
    ) -> Any | None:
        """
        Tombstone a managed sandbox host that is offline, and unbind its run.

        Retires only when the host, read under its row lock, is not live and its heartbeat is at
        or before *offline_before*. The session and every side chat or child of it are refused
        while one has a pending elicitation, a fresh runner stamp, or pending input, or while a
        satellite has a satellite of its own. Other sessions and retained tasks bound to the host
        also refuse.

        Locks are taken in this order: the host row, the session's metadata row, the listed
        side-chat rows, the listed child metadata rows (all main database), then the session's
        conversation row, the listed child rows, and their pending input (conversation database).
        The listed satellite rows are locked unconditionally, so a concurrent approval on one of
        them waits for this decision. Runs through :func:`run_write_transaction`.

        *within_budget* is checked immediately before the commit. When it is false, nothing is
        written. The tombstone keeps the sandbox ids and clears every host binding in one commit,
        so teardown responsibility is recorded before any provider call.

        :param host_id: The run's sandbox host.
        :param expected_host: The host snapshot the caller read; a replaced generation is refused.
        :param conversation_id: The run's session, or ``None``.
        :param offline_before: Epoch seconds; a heartbeat at or after this keeps the host.
        :param within_budget: Returns whether the caller's time budget still holds.
        :returns: The tombstone to terminate, or ``None``.
        """
        same_engine = self._conv_engine is self._engine

        def attempt(main: Session) -> Any | None:
            host = main.execute(
                select(SqlHost)
                .where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.host_id == host_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if (
                host is None
                or host.deleted_at is not None
                or host.sandbox_provider is None
                or host.sandbox_provider != expected_host.sandbox_provider
                or host.sandbox_id != expected_host.sandbox_id
            ):
                return None
            now = now_epoch()
            if host.status == encode_host_status("online") and host.updated_at >= (
                now - HOST_LIVENESS_TTL_S
            ):
                return None
            if host.updated_at > offline_before:
                return None
            side_chat_rows: list[Any] = []
            child_ids: list[str] = []
            child_rows: list[Any] = []
            listed_ids: list[str] = []
            if conversation_id is not None:
                parent = main.execute(
                    select(
                        SqlConversationMetadata.pending_elicitation_count,
                        SqlConversationMetadata.runner_last_seen,
                    )
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id == conversation_id,
                    )
                    .with_for_update()
                ).one_or_none()
                if parent is not None and _satellite_metadata_blocks([parent], now):
                    return None
                # Locks every listed side chat's metadata row, whatever its state.
                side_chat_rows = list(
                    main.execute(
                        select(
                            SqlConversationMetadata.id,
                            SqlConversationMetadata.pending_elicitation_count,
                            SqlConversationMetadata.runner_last_seen,
                        )
                        .where(
                            SqlConversationMetadata.workspace_id == current_workspace_id(),
                            SqlConversationMetadata.side_chat_parent_id == conversation_id,
                        )
                        .limit(_SATELLITE_LIMIT + 1)
                        .with_for_update()
                    )
                )
                if len(side_chat_rows) > _SATELLITE_LIMIT:
                    return None
                # Child ids are read without a lock here, and verified under the conversation lock
                # below. Their metadata rows are locked in the main database now.
                hint = (
                    nullcontext(main)
                    if same_engine
                    else self._conv_session("list_retirement_children")
                )
                with hint as hint_session:
                    child_ids = list(
                        hint_session.scalars(
                            select(SqlConversation.id)
                            .where(
                                SqlConversation.workspace_id == current_workspace_id(),
                                SqlConversation.parent_conversation_id == conversation_id,
                            )
                            .limit(_SATELLITE_LIMIT + 1)
                        )
                    )
                if len(child_ids) > _SATELLITE_LIMIT:
                    return None
                if child_ids:
                    child_rows = list(
                        main.execute(
                            select(
                                SqlConversationMetadata.id,
                                SqlConversationMetadata.pending_elicitation_count,
                                SqlConversationMetadata.runner_last_seen,
                            )
                            .where(
                                SqlConversationMetadata.workspace_id == current_workspace_id(),
                                SqlConversationMetadata.id.in_(child_ids),
                            )
                            .with_for_update()
                        )
                    )
                satellite_rows = [*side_chat_rows, *child_rows]
                if _satellite_metadata_blocks(satellite_rows, now):
                    return None
                listed_ids = [row.id for row in satellite_rows]
                if listed_ids and (
                    main.scalar(
                        select(SqlConversationMetadata.id)
                        .where(
                            SqlConversationMetadata.workspace_id == current_workspace_id(),
                            SqlConversationMetadata.side_chat_parent_id.in_(listed_ids),
                        )
                        .limit(1)
                        .with_for_update()
                    )
                    is not None
                ):
                    return None
            conversation_context = (
                nullcontext(main)
                if same_engine
                else self._conv_session_immediate("retire_idle_run_sandbox")
            )
            with conversation_context as conv_session:
                if conversation_id is not None:
                    conv_session.execute(
                        select(SqlConversation.id)
                        .where(
                            SqlConversation.workspace_id == current_workspace_id(),
                            SqlConversation.id == conversation_id,
                        )
                        .with_for_update()
                    ).one_or_none()
                    # Side chats and children are locked by primary key, in id order, before the
                    # pending-input checks. An append to one of them locks only its own row.
                    if listed_ids:
                        list(
                            conv_session.scalars(
                                select(SqlConversation.id)
                                .where(
                                    SqlConversation.workspace_id == current_workspace_id(),
                                    SqlConversation.id.in_(sorted(listed_ids)),
                                )
                                .order_by(SqlConversation.id)
                                .with_for_update()
                            )
                        )
                    pending = conv_session.scalar(
                        select(SqlConversationItem.id)
                        .where(
                            SqlConversationItem.workspace_id == current_workspace_id(),
                            SqlConversationItem.conversation_id == conversation_id,
                            SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
                        )
                        .limit(1)
                        .with_for_update()
                    )
                    if pending is not None:
                        return None
                    locked_child_ids = list(
                        conv_session.scalars(
                            select(SqlConversation.id)
                            .where(
                                SqlConversation.workspace_id == current_workspace_id(),
                                SqlConversation.parent_conversation_id == conversation_id,
                            )
                            .limit(_SATELLITE_LIMIT + 1)
                            .with_for_update()
                        )
                    )
                    # A child added after the unlocked read is not in the locked set: refuse.
                    if set(locked_child_ids) != set(child_ids):
                        return None
                    if listed_ids:
                        if (
                            conv_session.scalar(
                                select(SqlConversationItem.conversation_id)
                                .where(
                                    SqlConversationItem.workspace_id == current_workspace_id(),
                                    SqlConversationItem.conversation_id.in_(listed_ids),
                                    SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
                                )
                                .limit(1)
                                .with_for_update()
                            )
                            is not None
                        ):
                            return None
                        if (
                            conv_session.scalar(
                                select(SqlConversation.id)
                                .where(
                                    SqlConversation.workspace_id == current_workspace_id(),
                                    SqlConversation.parent_conversation_id.in_(listed_ids),
                                )
                                .limit(1)
                                .with_for_update()
                            )
                            is not None
                        ):
                            return None
                if host_has_bindings_in_session(
                    main, host, except_conversation_id=conversation_id
                ):
                    return None
                if within_budget is not None and not within_budget():
                    main.rollback()
                    return None
                tombstone = delete_host_in_session(main, host)
                # Commit while the conversation locks are still held.
                main.commit()
                return tombstone

        return run_write_transaction(self._session_immediate, "retire_idle_run_sandbox", attempt)

    def list_side_chat_ids(
        self,
        parent_id: str,
        *,
        after: str | None = None,
        limit: int = 100,
    ) -> list[str]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        meta = SqlConversationMetadata
        stmt = (
            select(meta.id)
            .with_hint(
                meta,
                "FORCE INDEX (ix_conversation_metadata_side_chat_parent_id)",
                dialect_name="mysql",
            )
            .where(
                meta.workspace_id == current_workspace_id(),
                meta.side_chat_parent_id == parent_id,
            )
        )
        if after is not None:
            stmt = stmt.where(meta.id > after)
        with self._session("list_side_chat_ids") as session:
            return list(session.scalars(stmt.order_by(meta.id).limit(limit)))

    def set_labels(
        self,
        conversation_id: str,
        updates: dict[str, str],
        updated_at: int | None = None,
        *,
        require_conversation: bool = False,
    ) -> None:
        """
        Upsert guardrails labels on a conversation.

        Single-transaction batched UPSERT — either every key
        lands or none do (POLICIES.md §6.3). Keys whose value
        is unchanged are not rewritten, so their ``updated_at``
        stays at the last real change. Empty updates is a no-op.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``.
        :param updates: Mapping from label key to new value.
            Example: ``{"integrity": "0"}``. Empty dict
            returns immediately without opening a transaction.
        :param updated_at: Caller-supplied timestamp
            (``None`` → current wall-clock). See the abstract
            method docstring for why callers may want to
            pass their own.
        """
        if not updates:
            return
        self._write_labels(
            conversation_id,
            updates,
            updated_at,
            settle_failure=False,
            require_conversation=require_conversation,
        )

    def settle_launch_failure(self, conversation_id: str, labels: dict[str, str]) -> bool:
        if labels.get(STARTUP_LABEL) != "failed":
            raise ValueError("Only a failed launch can fail pending inputs")
        return self._write_labels(conversation_id, labels, None, settle_failure=True)

    def _write_labels(
        self,
        conversation_id: str,
        updates: dict[str, str],
        updated_at: int | None,
        *,
        settle_failure: bool,
        require_conversation: bool = False,
    ) -> bool:
        stamp = updated_at if updated_at is not None else now_epoch()
        stable_updates = dict(updates)

        def write(session: Session) -> bool:
            # Labels have no foreign key, so a write racing a delete would leave them
            # behind; the key share excludes the delete until this commits.
            if require_conversation and (
                session.get(
                    SqlConversation,
                    (current_workspace_id(), conversation_id),
                    with_for_update={"key_share": self._supports_no_key_update},
                )
                is None
            ):
                raise ConversationNotFoundError(conversation_id)
            closing = stable_updates.get("omnigent.closed") == "true"
            recording_failure = stable_updates.get(STARTUP_LABEL) == "failed" or not (
                stable_updates.keys().isdisjoint(STARTUP_FAILURE_DETAIL_LABEL_KEYS)
            )
            if recording_failure or stable_updates.get(STARTUP_LABEL) == "pending":
                # Exclude deletion but allow a writer holding startup to take
                # a PostgreSQL key share on the parent before we lock the labels.
                row = session.get(
                    SqlConversation,
                    (current_workspace_id(), conversation_id),
                    with_for_update={"key_share": self._supports_no_key_update},
                )
                if row is None:
                    raise ConversationNotFoundError(conversation_id)
            elif closing or LOOP_TIMER_SUPERSEDED_LABEL_KEY in stable_updates:
                self._lock_conversation(session, conversation_id)
            if recording_failure:
                # Read after acquiring the parent lock so a reset that committed
                # while we waited is visible. A missing claim identifies a create.
                current = _fetch_labels(
                    session,
                    conversation_id,
                    keys=(STARTUP_LABEL, STARTUP_SETTLED_BY_LABEL),
                    for_update=True,
                )
                state = current.get(STARTUP_LABEL)
                claim = current.get(STARTUP_SETTLED_BY_LABEL)
                if STARTUP_LABEL in stable_updates:
                    if claim != stable_updates.get(STARTUP_SETTLED_BY_LABEL) or state not in (
                        None,
                        "pending",
                        "failed",
                    ):
                        raise StartupAttemptSuperseded(conversation_id)
                elif state != "failed" or (claim or "") != stable_updates.get(
                    STARTUP_FAILURE_SETTLED_BY_LABEL
                ):
                    return False
            if closing:
                recovery = _read_session_recovery(session, conversation_id)
                if recovery is not None:
                    _write_session_recovery(
                        session, conversation_id, replace(recovery, phase="stopped")
                    )
            _upsert_labels(session, conversation_id, stable_updates, stamp)
            if not settle_failure:
                return False
            # The launch owns the locked startup labels until commit. Appends,
            # delivery claims and resets all serialize on this conversation.
            pending_keys = [
                (row.id, row.created_at)
                for row in _pending_inputs_to_settle(session, conversation_id)
                if row.status == encode_item_status("in_progress")
            ]
            if not pending_keys:
                return False
            result = session.execute(
                update(SqlConversationItem)
                .where(
                    SqlConversationItem.workspace_id == current_workspace_id(),
                    SqlConversationItem.conversation_id == conversation_id,
                    tuple_(SqlConversationItem.id, SqlConversationItem.created_at).in_(
                        pending_keys
                    ),
                    SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
                    SqlConversationItem.status == encode_item_status("in_progress"),
                )
                .values(status=encode_item_status("failed"))
                .execution_options(synchronize_session=False)
            )
            return cast("CursorResult[Any]", result).rowcount > 0

        operation = "settle_launch_failure" if settle_failure else "set_labels"
        return run_write_transaction(self._conv_session_immediate, operation, write)

    def restore_startup_failure(
        self, conversation_id: str, labels: dict[str, str], *, expected_runner_id: str
    ) -> bool:
        """Restore a refused recovery's failure while locking its move claim."""
        keys = (STARTUP_LABEL, STARTUP_SETTLED_BY_LABEL, *STARTUP_FAILURE_DETAIL_LABEL_KEYS)
        saved = {key: value for key, value in labels.items() if key in keys}
        if saved.get(STARTUP_LABEL) != "failed":
            raise ValueError("Only a failed startup can be restored")

        def write(session: Session) -> bool:
            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=True,
            )
            if meta is None or meta.runner_id != expected_runner_id:
                return False
            with self._profile_label_session(
                session, operation="restore_startup_failure"
            ) as label_session:
                row, _ = self._lock_and_load_conversation(
                    label_session, conversation_id, allow_key_share=self._supports_no_key_update
                )
                if row is None:
                    raise ConversationNotFoundError(conversation_id)
                label_session.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id == conversation_id,
                        SqlConversationLabel.key.in_(keys),
                    )
                )
                _upsert_labels(label_session, conversation_id, saved, now_epoch())
            return True

        return run_write_transaction(self._session_immediate, "restore_startup_failure", write)

    def set_labels_if_match(
        self,
        conversation_id: str,
        expected: dict[str, str | None],
        updates: dict[str, str],
        *,
        terminal_launch_args: list[str] | None = None,
        expected_terminal_launch_args: list[str] | None = None,
    ) -> bool:
        """Compare launch args in metadata before conditionally writing labels."""
        if not updates and terminal_launch_args is None:
            return True
        stamp = now_epoch()

        if terminal_launch_args is not None:

            def write_metadata(session: Session) -> bool:
                meta = session.get(
                    SqlConversationMetadata,
                    (current_workspace_id(), conversation_id),
                    with_for_update=self._meta_supports_for_update,
                )
                if meta is None:
                    return False
                current_args = (
                    json.loads(meta.terminal_launch_args)
                    if meta.terminal_launch_args is not None
                    else None
                )
                if current_args != expected_terminal_launch_args:
                    return False
                meta.terminal_launch_args = json.dumps(terminal_launch_args)
                return True

            # Commit arguments first; labels never authorize a launch. A later
            # label conflict leaves the validated arguments available for retry.
            if not run_write_transaction(
                self._session_immediate, "reconcile_role_launch_args", write_metadata
            ):
                return False

        def write(session: Session) -> bool:
            self._lock_conversation(session, conversation_id)
            current = _fetch_labels(session, conversation_id, keys=tuple(expected))
            if any(current.get(key) != value for key, value in expected.items()):
                return False
            _upsert_labels(session, conversation_id, updates, stamp)
            return True

        return bool(
            run_write_transaction(self._conv_session_immediate, "set_labels_if_match", write)
        )

    def set_session_state(
        self,
        conversation_id: str,
        state: dict[str, Any],
    ) -> None:
        """
        Persist policy session state while preserving the reserved Plan key.

        Writes the encoded object to conversation metadata. The internal Plan
        snapshot is retained but never exposed through the caller's *state*.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``.
        :param state: The complete session-state dict to persist.
        """

        def write(session: Session) -> None:
            q = _SELECT_SESSION_STATE_ROW
            if self._meta_supports_for_update:
                q = q.with_for_update()
            meta = session.scalars(
                q, {"workspace_id": current_workspace_id(), "conversation_id": conversation_id}
            ).first()
            if meta is not None:
                _, todos = _decode_session_state(meta.session_state)
                meta.session_state = _encode_session_state(state, todos)

        run_write_transaction(self._session_immediate, "set_session_state", write)

    def set_session_usage(
        self,
        conversation_id: str,
        usage: dict[str, Any],
        *,
        daily_cost: DailyCostDelta | None = None,
    ) -> None:
        """
        Persist the cumulative LLM token usage for a conversation.

        Serializes *usage* as JSON and writes it to the
        ``session_usage`` column on the ``conversations`` table.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``.
        :param usage: The complete usage dict to persist, e.g.
            ``{"input_tokens": 1500, "output_tokens": 350,
            "total_tokens": 1850}``. May carry a nested ``"by_model"``
            sub-dict (per-model token/cost buckets), hence ``Any``.
        :param daily_cost: When set, also adds this increment to the
            user's daily rollup (as :meth:`add_daily_cost` does) in the
            same transaction, so a priced usage report costs one commit.
        """
        import json

        encoded_usage = json.dumps(usage)

        now = now_epoch()

        def write(session: Session) -> None:
            if daily_cost is not None:
                # Account rows lock first, as in add_daily_cost and other owned-resource writes.
                require_active_account(session, daily_cost.user_id)
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == conversation_id,
                )
                .values(session_usage=encoded_usage)
            )
            if daily_cost is not None and daily_cost.delta_usd > 0:
                self._add_daily_cost_rows(
                    session, daily_cost.user_id, daily_cost.day_utc, daily_cost.delta_usd, now
                )

        run_write_transaction(self._session_immediate, "set_session_usage", write)

    def set_session_todos(
        self,
        conversation_id: str,
        todos: list[dict[str, Any]],
    ) -> SessionTodosUpdate | None:
        """Store a validated Plan snapshot in metadata; empty clears it.

        :returns: The accepted update and its previous snapshot, or ``None`` if missing.
        """
        validated = validate_session_todos(todos)

        def write(session: Session) -> SessionTodosUpdate | None:
            q = _SELECT_SESSION_STATE_ROW
            if self._meta_supports_for_update:
                q = q.with_for_update()
            meta = session.scalars(
                q, {"workspace_id": current_workspace_id(), "conversation_id": conversation_id}
            ).first()
            if meta is None:
                return None
            state, previous = _decode_session_state(meta.session_state)
            meta.session_state = _encode_session_state(state, validated)
            return SessionTodosUpdate(id=uuid.uuid4().hex, previous=previous)

        return run_write_transaction(self._session_immediate, "set_session_todos", write)

    def _lock_session_family(self, session: Session, family_id: str) -> SqlPreference:
        """Keep the family lock after the member naming it is deleted."""
        # ponytail: one retained lock per family; reclaim only with
        # coordinated deletion and admission across split databases.
        from sqlalchemy.dialects.mysql import insert as mysql_insert
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        values = {
            "workspace_id": current_workspace_id(),
            "user_id": "__session_families__",
            "key": family_id,
            "value": "{}",
        }
        dialect = self._engine.dialect.name
        if dialect == "mysql":
            statement = (
                mysql_insert(SqlPreference).values(**values).on_duplicate_key_update(key=family_id)
            )
        elif dialect == "sqlite":
            statement = sqlite_insert(SqlPreference).values(**values).on_conflict_do_nothing()
        else:
            statement = pg_insert(SqlPreference).values(**values).on_conflict_do_nothing()
        session.execute(statement)
        return session.execute(
            select(SqlPreference)
            .where(
                SqlPreference.workspace_id == current_workspace_id(),
                SqlPreference.user_id == "__session_families__",
                SqlPreference.key == family_id,
            )
            .with_for_update()
        ).scalar_one()

    def _family_member_ids(self, session: Session, family_id: str) -> list[str]:
        ids = list(
            session.scalars(
                select(SqlConversationMetadata.id)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.family_id == family_id,
                )
                .order_by(SqlConversationMetadata.id)
                .limit(MAX_SESSION_FAMILY_MEMBERS + 1)
            )
        )
        if len(ids) > MAX_SESSION_FAMILY_MEMBERS:
            raise OmnigentError("Session family is too large", code=ErrorCode.CONFLICT)
        return ids

    def check_sibling_room(self, source_id: str) -> None:
        # Refuse only what add_new_sibling's admission would refuse now, as it decides.
        source_id = self._conversation_storage_id(source_id)
        source = self.get_conversation(source_id, label_keys=())
        if source is None or source.family_id is None or source.archived:
            return
        family_id = source.family_id
        # Admission counts the members, the source and the newcomer. A store may leave
        # out stored members, never add any, so a family with at most cap - 2 stored
        # members has room. The read stops one past that, on the family index.
        room_bound = MAX_SESSION_FAMILY_MEMBERS - 2
        with self._session("count_sibling_family") as session:
            stored = session.scalars(
                select(SqlConversationMetadata.id)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.family_id == family_id,
                )
                .order_by(SqlConversationMetadata.id)
                .limit(room_bound + 1)
            ).all()
        if len(stored) <= room_bound:
            return

        def full(session: Session) -> bool:
            # Admission's own checks, under its lock and in its order. Any that fails
            # leaves the outcome to admission; its errors (a non-owner) propagate.
            try:
                self._lock_session_family(session, family_id)
                source_meta = session.get(
                    SqlConversationMetadata,
                    (current_workspace_id(), source_id),
                    with_for_update=True,
                )
                if source_meta is None or source_meta.family_id != family_id:
                    return False
                with self._profile_label_session(
                    session, read_only=True, operation="check_sibling_room"
                ) as labels_session:
                    source_row = labels_session.get(
                        SqlConversation,
                        (current_workspace_id(), source_id),
                        with_for_update=True,
                    )
                    if (
                        source_row is None
                        or source_row.archived
                        or source_row.parent_conversation_id is not None
                    ):
                        return False
                members = self._family_member_ids(session, family_id)
                if source_id not in members:
                    return False
                overflow = len(set(members) | {source_id}) + 1 - MAX_SESSION_FAMILY_MEMBERS
                if overflow <= 0:
                    return False
                with self._profile_label_session(
                    session, read_only=True, operation="check_sibling_room"
                ) as labels_session:
                    archived = labels_session.scalar(
                        select(func.count())
                        .select_from(SqlConversation)
                        .where(
                            SqlConversation.workspace_id == current_workspace_id(),
                            SqlConversation.id.in_(
                                [m for m in members if m not in (family_id, source_id)]
                            ),
                            SqlConversation.archived.is_(True),
                        )
                    )
                return (archived or 0) < overflow
            finally:
                # Admission makes any write these reads imply (the lock row, a store's
                # cleanup of members it leaves out).
                session.rollback()

        if run_write_transaction(self._session_immediate, "check_sibling_room", full):
            raise OmnigentError(FAMILY_FULL_MESSAGE, code=ErrorCode.INVALID_INPUT)

    def _conversation_storage_id(self, conversation_id: str) -> str:
        """
        Return the stored id of a session that callers or labels name.

        Rows are keyed by stored ids. The default returns *conversation_id*
        unchanged; a store whose readers return sessions under other ids
        overrides this to map them back before an id is used as a row key.

        :param conversation_id: A session id as callers see it, e.g. a
            ``CREATED_BY_SESSION_LABEL_KEY`` value.
        :returns: The id rows are stored under.
        """
        return conversation_id

    def _public_conversation_id(self, stored: str) -> str:
        """Return the public id of a stored session; stores that map ids override this."""
        return stored

    def get_session_family(self, session_id: str) -> list[Conversation]:
        source = self.get_conversation(session_id)
        if source is None:
            return []
        family_id = source.family_id
        if family_id is None:
            return [source]
        return self.get_session_families([family_id])[family_id]

    def _session_repair_members(
        self,
        session: Session,
        session_id: str,
        *,
        lock: bool = False,
        history_session: Session | None = None,
    ) -> list[SessionRepairMember]:
        source = session.get(SqlConversationMetadata, (current_workspace_id(), session_id))
        if source is None:
            return []
        ids = (
            self._family_member_ids(session, source.family_id)
            if source.family_id
            else [session_id]
        )
        query = (
            select(
                SqlConversationMetadata.id,
                SqlConversationMetadata.project_id,
                SqlConversationMetadata.family_id,
                SqlConversationMetadata.runner_id,
                SqlConversationMetadata.host_id,
            )
            .where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id.in_(ids),
            )
            .order_by(SqlConversationMetadata.id)
        )
        rows = session.execute(query.with_for_update() if lock else query).all()
        history_context = (
            nullcontext(history_session)
            if history_session is not None
            else self._profile_label_session(
                session, read_only=True, operation="read_session_repair_archive_state"
            )
        )
        with history_context as history:
            archived_query = (
                select(SqlConversation.id, SqlConversation.archived)
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.id.in_(ids),
                )
                .order_by(SqlConversation.id)
            )
            archived = dict(
                history.execute(archived_query.with_for_update() if lock else archived_query)
                .tuples()
                .all()
            )
        return [
            SessionRepairMember(
                id=row.id,
                project_id=row.project_id,
                family_id=row.family_id,
                runner_id=row.runner_id,
                host_id=row.host_id,
                archived=archived.get(row.id),
            )
            for row in rows
        ]

    def get_session_repair_members(self, session_id: str) -> list[SessionRepairMember]:
        session_id = self._conversation_storage_id(uuid_to_bytes(session_id).hex())
        with self._session("read_session_repair_members") as session:
            return self._session_repair_members(session, session_id)

    def repair_missing_session(
        self, session_id: str, expected: list[SessionRepairMember], labels: dict[str, str]
    ) -> bool:
        session_id = self._conversation_storage_id(uuid_to_bytes(session_id).hex())
        source = next((member for member in expected if member.id == session_id), None)
        if source is None or source.archived is not None or not source.project_id:
            return False

        def write(session: Session) -> bool:
            self._lock_session_family(session, source.family_id or session_id)
            # Archive state commits while metadata locks prevent rebinding, including split stores.
            with self._profile_label_session(
                session, operation="repair_missing_session"
            ) as history:
                current = self._session_repair_members(
                    session, session_id, lock=True, history_session=history
                )
                if current != expected or any(
                    member.project_id != source.project_id or member.archived is False
                    for member in current
                ):
                    raise OmnigentError(
                        "Session repair refused: session_changed", code=ErrorCode.CONFLICT
                    )
                ids = [member.id for member in current]
                history.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id.in_(ids),
                        SqlConversationLabel.key == RETIRED_PROJECT_LABEL_KEY,
                    )
                )
                if labels:
                    _upsert_labels(history, session_id, labels, now_epoch())
                session.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id.in_(ids),
                    )
                    .values(project_id=None)
                )
            return True

        return run_write_transaction(self._session_immediate, "repair_missing_session", write)

    def get_session_families(self, family_ids: list[str]) -> dict[str, list[Conversation]]:
        families: dict[str, list[Conversation]] = {family_id: [] for family_id in family_ids}
        if not families:
            return families
        for family_batch in batched(families, _FAMILY_READ_BATCH_SIZE):
            with self._session("read_session_families") as session:
                rows = session.execute(
                    select(SqlConversationMetadata.id, SqlConversationMetadata.family_id)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.family_id.in_(family_batch),
                    )
                    .order_by(SqlConversationMetadata.family_id, SqlConversationMetadata.id)
                    .limit(len(family_batch) * MAX_SESSION_FAMILY_MEMBERS + 1)
                ).all()
            members = self.get_conversations([row.id for row in rows])
            for row in rows:
                if row.id in members:
                    families[row.family_id].append(members[row.id])
        for family_id, family in families.items():
            if len(family) > MAX_SESSION_FAMILY_MEMBERS:
                raise OmnigentError("Session family is too large", code=ErrorCode.CONFLICT)
            family.sort(key=lambda member: (member.id != family_id, member.created_at, member.id))
        return families

    def add_new_sibling(
        self,
        source_id: str,
        session_id: str,
        *,
        user_id: str | None,
        move_existing: bool = False,
        fence_project: ProjectFence = False,
    ) -> None:
        # Admission inspects only the side-chat label; pins are read by fixed key below.
        source = self.get_conversation(source_id, label_keys=(SIDE_CHAT_LABEL_KEY,))
        if source is None:
            raise ConversationNotFoundError(source_id)
        family_id = source.family_id or self._conversation_storage_id(source.id)
        target = (
            self.get_conversation(session_id, label_keys=(SIDE_CHAT_LABEL_KEY,))
            if move_existing
            else None
        )
        if source.family_id is None:
            with self._session("prepare_sibling_membership") as session:
                members = self._family_member_ids(session, family_id)
                if members and source_id not in members:
                    family_id = uuid.uuid4().hex
        pin_key = pinned_label_key(user_id)
        family_pin_key = family_pinned_label_key(user_id)

        def clear_departing_pins(labels_session: Session, leaving_ids: list[str]) -> None:
            if leaving_ids:
                labels_session.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id.in_(leaving_ids),
                        SqlConversationLabel.key == family_pin_key,
                    )
                )

        def copy_labels(
            labels_session: Session,
            member_ids: list[str],
            *,
            leaving_ids: list[str],
            label_source_id: str,
            promote_pin: bool,
        ) -> None:
            if move_existing:
                labels_session.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id == session_id,
                        SqlConversationLabel.key == family_pin_key,
                    )
                )
            clear_departing_pins(labels_session, leaving_ids)
            source_labels = _fetch_labels(
                labels_session, label_source_id, keys=(pin_key, family_pin_key)
            )
            updates: dict[str, str] = {}
            # Older servers still file by this label; joining a family clears it until 0.29.0.
            labels_session.execute(
                delete(SqlConversationLabel).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id.in_(member_ids),
                    SqlConversationLabel.key == RETIRED_PROJECT_LABEL_KEY,
                )
            )
            if promote_pin and pin_key in source_labels:
                updates[family_pin_key] = source_labels[pin_key]
                labels_session.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id == label_source_id,
                        SqlConversationLabel.key == pin_key,
                    )
                )
            elif family_pin_key in source_labels:
                updates[family_pin_key] = source_labels[family_pin_key]
            if updates:
                for member_id in member_ids:
                    _upsert_prepared_labels(labels_session, member_id, updates, now_epoch())

        def write(session: Session) -> None:
            leaving: list[str] = []
            if fence_project:
                require_project_for_filing(
                    session, source.project_id, fence_project=fence_project, inherited=True
                )
            lock_ids = {family_id}
            if move_existing:
                lock_ids.update(
                    key
                    for key in (source_id, session_id, target.family_id if target else None)
                    if key
                )
            locks = {key: self._lock_session_family(session, key) for key in sorted(lock_ids)}
            family_lock = locks[family_id]
            source_meta = session.get(
                SqlConversationMetadata, (current_workspace_id(), source_id), with_for_update=True
            )
            target_meta = session.get(
                SqlConversationMetadata, (current_workspace_id(), session_id), with_for_update=True
            )
            if source_meta is None or target_meta is None:
                raise ConversationNotFoundError(source_id if source_meta is None else session_id)
            # A moved source would admit under a project whose fence we did not lock.
            if fence_project and source_meta.project_id != source.project_id:
                raise OmnigentError("Sibling source changed projects", code=ErrorCode.CONFLICT)
            with self._profile_label_session(session) as labels_session:
                source_row = labels_session.get(
                    SqlConversation, (current_workspace_id(), source_id), with_for_update=True
                )
                target_row = labels_session.get(
                    SqlConversation, (current_workspace_id(), session_id), with_for_update=True
                )
                if (
                    source_row is None
                    or target_row is None
                    or source_row.archived
                    or target_row.archived
                    or source_row.parent_conversation_id is not None
                    or target_row.parent_conversation_id is not None
                    or (not move_existing and target_meta.family_id is not None)
                    or (
                        move_existing
                        and target_meta.family_id != (target.family_id if target else None)
                    )
                    or source_meta.family_id not in (source.family_id, family_id)
                    or (
                        move_existing
                        and any(
                            row.labels.get(SIDE_CHAT_LABEL_KEY) for row in (source, target) if row
                        )
                    )
                ):
                    raise OmnigentError(
                        "Sibling source is no longer available", code=ErrorCode.CONFLICT
                    )
                members = self._family_member_ids(session, family_id)
                if source_meta.family_id is None and members:
                    raise OmnigentError(
                        "This session ID is still used by another family",
                        code=ErrorCode.CONFLICT,
                    )
                overflow = len(set(members) | {source_id, session_id}) - MAX_SESSION_FAMILY_MEMBERS
                if overflow > 0:
                    # Keep the member naming the family: it is the representative's first choice.
                    # The live source must also stay available for this admission.
                    leaving = _oldest_archived(
                        labels_session,
                        [member for member in members if member not in (family_id, source_id)],
                        overflow,
                    )
                    if len(leaving) < overflow:
                        raise OmnigentError(FAMILY_FULL_MESSAGE, code=ErrorCode.INVALID_INPUT)
                    if self._conv_engine is not self._engine:
                        # The pin commit precedes detachment; a retry can safely clear it again.
                        clear_departing_pins(labels_session, leaving)
                    _leave_family(session, family_id, leaving)
                    _logger.info(
                        "Session family %s: %d archived member(s) left it to admit %s",
                        family_id,
                        len(leaving),
                        session_id,
                    )
                if self._conv_engine is self._engine:
                    copy_labels(
                        labels_session,
                        [source_id, session_id],
                        leaving_ids=leaving,
                        label_source_id=source_id,
                        promote_pin=source_meta.family_id is None,
                    )
            if self._conv_engine is not self._engine and source_meta.family_id is None:
                family_lock.value = "pending_initial_labels"
            target_meta.project_id = source_meta.project_id
            source_meta.family_id = family_id
            target_meta.family_id = family_id

        run_write_transaction(self._session_immediate, "create_sibling_membership", write)
        if self._conv_engine is not self._engine:
            # Copy the admitted member's labels after membership commits in the other database.
            def finish_labels(session: Session) -> None:
                family_lock = self._lock_session_family(session, family_id)
                source_meta = session.get(
                    SqlConversationMetadata, (current_workspace_id(), source_id)
                )
                members = self._family_member_ids(session, family_id)
                if source_meta is None or source_id not in members or session_id not in members:
                    raise OmnigentError(
                        "Sibling source is no longer available", code=ErrorCode.CONFLICT
                    )
                initialize_labels = family_lock.value == "pending_initial_labels"
                with self._profile_label_session(session) as labels_session:
                    copy_labels(
                        labels_session,
                        members if initialize_labels else [session_id],
                        leaving_ids=[],
                        label_source_id=family_id
                        if initialize_labels and family_id in members
                        else source_id,
                        promote_pin=initialize_labels,
                    )
                # Clear only after the separate label transaction commits.
                family_lock.value = "{}"

            run_write_transaction(self._session_immediate, "copy_sibling_labels", finish_labels)

    def set_session_nest(
        self,
        session_id: str,
        source_id: str | None,
        *,
        user_id: str | None,
        fence_project: ProjectFence = False,
    ) -> None:
        if source_id == session_id:
            return
        if source_id is not None:
            fence_options: ProjectFenceOptions = (
                {"fence_project": fence_project} if fence_project else {}
            )
            self.add_new_sibling(
                source_id, session_id, user_id=user_id, move_existing=True, **fence_options
            )
            return
        source = self.get_conversation(session_id)
        if source is None:
            raise ConversationNotFoundError(session_id)
        if (
            source.archived
            or source.parent_conversation_id
            or source.labels.get(SIDE_CHAT_LABEL_KEY)
        ):
            raise OmnigentError(
                "Only active independent sessions can leave a nest", code=ErrorCode.INVALID_INPUT
            )

        def write(session: Session) -> None:
            self._lock_session_family(session, source.family_id or session_id)
            meta = session.get(
                SqlConversationMetadata, (current_workspace_id(), session_id), with_for_update=True
            )
            if meta is None or meta.family_id != source.family_id:
                raise OmnigentError(
                    "Session family changed; retry the move", code=ErrorCode.CONFLICT
                )
            meta.family_id = None
            with self._profile_label_session(
                session, operation="move_session_nest"
            ) as labels_session:
                labels_session.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id == session_id,
                        SqlConversationLabel.key == family_pinned_label_key(user_id),
                    )
                )

        run_write_transaction(self._session_immediate, "move_session_nest", write)

    def set_family_pin(self, session_id: str, value: str, *, user_id: str | None) -> None:
        value = _prepare_label_updates({PINNED_LABEL_KEY: value})[PINNED_LABEL_KEY]
        source = self.get_conversation(session_id)
        if source is None or source.family_id is None:
            raise OmnigentError("Session has no family", code=ErrorCode.INVALID_INPUT)
        family_id = source.family_id
        key = family_pinned_label_key(user_id)

        def write(session: Session) -> None:
            self._lock_session_family(session, family_id)
            ids = self._family_member_ids(session, family_id)
            with self._profile_label_session(session) as labels_session:
                self._require_family_representative(labels_session, ids, session_id, family_id)
                if value:
                    for member_id in ids:
                        _upsert_prepared_labels(
                            labels_session, member_id, {key: value}, now_epoch()
                        )
                else:
                    labels_session.execute(
                        delete(SqlConversationLabel).where(
                            SqlConversationLabel.workspace_id == current_workspace_id(),
                            SqlConversationLabel.conversation_id.in_(ids),
                            SqlConversationLabel.key == key,
                        )
                    )

        run_write_transaction(self._session_immediate, "pin_session_family", write)

    def _require_family_representative(
        self, session: Session, ids: list[str], source_id: str, family_id: str
    ) -> None:
        rows = session.execute(
            select(SqlConversation.id, SqlConversation.archived, SqlConversation.created_at)
            .where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.id.in_(ids),
            )
            .with_for_update()
        ).all()
        labels = _fetch_labels_bulk(
            session, ids, keys=(CREATED_BY_SESSION_LABEL_KEY, PROJECT_IDENTITY_LABEL_KEY)
        )
        representative = min(
            (
                family_head_key(
                    row.id,
                    family_id,
                    archived=bool(row.archived),
                    created_at=row.created_at,
                    labels=labels.get(row.id, {}),
                )
                for row in rows
            ),
            default=None,
        )
        if representative is None or representative[-1] != source_id:
            raise OmnigentError(
                "Only the family representative can move or pin the family",
                code=ErrorCode.CONFLICT,
            )

    def set_conversation_project(
        self,
        conversation_id: str,
        project_id: str | None,
        *,
        fence_project: ProjectFence = False,
    ) -> bool:
        """
        File a conversation into a first-class project (or unfile it).

        Sets ``omnigent_conversation_metadata.project_id``. ``None`` unfiles the
        session.

        :param conversation_id: The conversation to update, e.g. ``"conv_abc"``.
        :param project_id: The project id to file under, or ``None`` to unfile.
        :returns: ``True`` if a metadata row was updated; ``False`` if the
            conversation has no metadata row.
        """

        source = self.get_conversation(conversation_id)
        if source is None:
            return False
        if source.family_id is None:

            def move_standalone(session: Session) -> bool:
                if fence_project:
                    require_project_for_filing(session, project_id, fence_project=fence_project)
                result = session.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id == conversation_id,
                        SqlConversationMetadata.family_id.is_(None),
                    )
                    .values(project_id=project_id)
                )
                if not cast(_RowCountResult, result).rowcount:
                    if (
                        session.get(
                            SqlConversationMetadata, (current_workspace_id(), conversation_id)
                        )
                        is None
                    ):
                        return False
                    raise OmnigentError("Session family changed", code=ErrorCode.CONFLICT)
                return True

            return run_write_transaction(self._session_immediate, "move_session", move_standalone)
        family_id = source.family_id

        def family_members(session: Session) -> list[str]:
            meta = session.get(SqlConversationMetadata, (current_workspace_id(), conversation_id))
            if meta is None or meta.family_id is None:
                return []
            if meta.family_id != family_id:
                raise OmnigentError("Session family changed", code=ErrorCode.CONFLICT)
            return self._family_member_ids(session, family_id)

        def clear_legacy_labels(labels_session: Session, ids: list[str]) -> None:
            # Clear until 0.29.0 because older servers still file sessions by this label.
            labels_session.execute(
                delete(SqlConversationLabel).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id.in_(ids),
                    SqlConversationLabel.key == RETIRED_PROJECT_LABEL_KEY,
                )
            )

        def write(session: Session) -> bool:
            if fence_project:
                require_project_for_filing(session, project_id, fence_project=fence_project)
            self._lock_session_family(session, family_id)
            ids = family_members(session)
            with self._profile_label_session(session) as labels_session:
                if ids:
                    self._require_family_representative(
                        labels_session, ids, conversation_id, family_id
                    )
                    if self._conv_engine is self._engine:
                        clear_legacy_labels(labels_session, ids)
                else:
                    ids = [conversation_id]
            result = session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id.in_(ids),
                )
                .values(project_id=project_id)
            )
            return cast(_RowCountResult, result).rowcount > 0

        changed = run_write_transaction(self._session_immediate, "move_session_family", write)
        if changed and self._conv_engine is not self._engine:

            def clear_labels(session: Session) -> None:
                self._lock_session_family(session, family_id)
                ids = family_members(session)
                if ids:
                    with self._profile_label_session(session) as labels_session:
                        clear_legacy_labels(labels_session, ids)

            run_write_transaction(
                self._session_immediate, "clear_family_project_labels", clear_labels
            )
        return changed

    def increment_session_usage(
        self,
        conversation_id: str,
        delta: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Atomically increment the session usage for one conversation.

        Runs the read-modify-write in a single database transaction, serialising
        concurrent writers via two complementary mechanisms:

        - **PostgreSQL / MySQL / MariaDB**: ``SELECT … FOR UPDATE`` acquires an
          exclusive row lock for the duration of the transaction; a concurrent
          second writer blocks until this one commits.
        - **SQLite**: the session is opened with ``BEGIN IMMEDIATE``
          (``self._session_immediate``), which acquires SQLite's write lock
          *before* the first read. A plain ``SELECT``-then-``UPDATE`` in a
          deferred transaction would expose concurrent writers to
          ``SQLITE_BUSY_SNAPSHOT`` because each writer takes a read snapshot
          first; ``BEGIN IMMEDIATE`` prevents that by serialising at lock
          acquisition time.

        :param conversation_id: The conversation to update.
        :param delta: Usage increments (see
            :meth:`ConversationStore.increment_session_usage`).
        :returns: The updated ``session_usage`` dict.
        """
        import json

        from omnigent.stores.conversation_store import apply_session_usage_delta

        def write(session: Session) -> dict[str, Any]:
            # Select only the usage column: the lock is held on the row either
            # way, and this avoids loading the full metadata row (incl. blobs).
            q = select(SqlConversationMetadata.session_usage).where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == conversation_id,
            )
            if self._meta_supports_for_update:
                q = q.with_for_update()
            raw_usage = session.scalars(q).first()
            current: dict[str, Any] = dict(json.loads(raw_usage)) if raw_usage else {}
            apply_session_usage_delta(current, delta)
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == conversation_id,
                )
                .values(session_usage=json.dumps(current))
            )
            return current

        return run_write_transaction(
            self._session_immediate,
            "increment_session_usage",
            write,
        )

    def add_daily_cost(self, user_id: str, day_utc: str, delta_usd: float) -> None:
        """
        Atomically add *delta_usd* to a user's spend for one UTC day.

        Dialect-aware: SQLite, PostgreSQL and MySQL support an atomic
        upsert (``ON CONFLICT ... DO UPDATE`` / ``ON DUPLICATE KEY
        UPDATE``), used here for a true atomic increment
        (``cost_usd = cost_usd + :delta``) so concurrent turns never
        lose updates. Other dialects fall back
        to a SELECT-then-INSERT/UPDATE inside the same transaction.
        ``delta_usd <= 0`` is a no-op (never creates a row).

        :param user_id: The user the cost is attributed to (session
            creator), e.g. ``"alice@example.com"``.
        :param day_utc: UTC day as ``"YYYY-MM-DD"``, e.g.
            ``"2026-06-05"``.
        :param delta_usd: USD amount to add; ``<= 0`` is a no-op.
        """
        if delta_usd <= 0:
            return
        now = now_epoch()

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            self._add_daily_cost_rows(session, user_id, day_utc, delta_usd, now)

        run_write_transaction(
            self._session_immediate,
            "add_daily_cost",
            write,
        )

    def _add_daily_cost_rows(
        self,
        session: Session,
        user_id: str,
        day_utc: str,
        delta_usd: float,
        now: int,
    ) -> None:
        """Add *delta_usd* to the user's day row in the caller's transaction (account checked)."""
        dialect = session.bind.dialect.name if session.bind is not None else ""
        if dialect in ("sqlite", "mysql", "mariadb") or is_postgresql_family(dialect):
            self._upsert_daily_cost_dialect(session, dialect, user_id, day_utc, delta_usd, now)
            return
        # Generic dialect fallback — SELECT-then-INSERT/UPDATE in one
        # transaction (race-safe under SERIALIZABLE / SQLite's
        # single-writer semantics).
        existing = session.get(
            SqlUserDailyCost,
            (current_workspace_id(), user_id, day_utc),
        )
        if existing is None:
            session.add(
                SqlUserDailyCost(
                    user_id=user_id,
                    day_utc=day_utc,
                    cost_usd=delta_usd,
                    updated_at=now,
                )
            )
        else:
            existing.cost_usd = existing.cost_usd + delta_usd
            existing.updated_at = now

    def _upsert_daily_cost_dialect(
        self,
        session: Session,
        dialect: str,
        user_id: str,
        day_utc: str,
        delta_usd: float,
        now: int,
    ) -> None:
        """
        Atomic upsert increment for SQLite / PostgreSQL (``ON CONFLICT DO
        UPDATE``) and MySQL / MariaDB (``ON DUPLICATE KEY UPDATE``).

        Extracted from :meth:`add_daily_cost` so each method stays
        small; the outer method selects the dialect branch and this
        one executes the dedicated INSERT builder. The conflict target
        is the ``(user_id, day_utc)`` primary key; on conflict the
        existing ``cost_usd`` is incremented by the new row's value.

        :param session: Active SQLAlchemy session.
        :param dialect: ``"sqlite"``, ``"postgresql"``, ``"mysql"`` or
            ``"mariadb"`` (the caller gates all other dialects onto the
            generic fallback).
        :param user_id: The user the cost is attributed to, e.g.
            ``"alice@example.com"``.
        :param day_utc: UTC day as ``"YYYY-MM-DD"``, e.g.
            ``"2026-06-05"``.
        :param delta_usd: USD amount to add (already validated ``> 0``).
        :param now: Unix epoch seconds to stamp on ``updated_at``.
        """
        # Typed as Any to sidestep the mypy variance between the two
        # dialect-specific ``Insert`` classes; their runtime shape is
        # identical for this UPSERT.
        stmt: Any
        if dialect in ("mysql", "mariadb"):
            from sqlalchemy.dialects.mysql import insert as mysql_insert

            stmt = mysql_insert(SqlUserDailyCost).values(
                user_id=user_id,
                day_utc=day_utc,
                cost_usd=delta_usd,
                updated_at=now,
            )
            session.execute(
                stmt.on_duplicate_key_update(
                    cost_usd=SqlUserDailyCost.cost_usd + stmt.inserted.cost_usd,
                    updated_at=stmt.inserted.updated_at,
                )
            )
            return
        if dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert

            stmt = sqlite_insert(SqlUserDailyCost)
        else:
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            stmt = pg_insert(SqlUserDailyCost)
        stmt = stmt.values(
            user_id=user_id,
            day_utc=day_utc,
            cost_usd=delta_usd,
            updated_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["workspace_id", "user_id", "day_utc"],
            set_={
                "cost_usd": SqlUserDailyCost.cost_usd + stmt.excluded.cost_usd,
                "updated_at": stmt.excluded.updated_at,
            },
        )
        session.execute(stmt)

    def get_daily_cost(self, user_id: str, day_utc: str) -> float:
        """
        Return a user's accumulated LLM spend for one UTC day.

        :param user_id: The user to read, e.g. ``"alice@example.com"``.
        :param day_utc: UTC day as ``"YYYY-MM-DD"``, e.g.
            ``"2026-06-05"``.
        :returns: The accumulated ``cost_usd``, or ``0.0`` when no row
            exists for ``(user_id, day_utc)``.
        """
        with self._session("get_daily_cost") as session:
            row = session.get(
                SqlUserDailyCost,
                (current_workspace_id(), user_id, day_utc),
            )
            return float(row.cost_usd) if row is not None else 0.0

    def sum_daily_cost(self, user_id: str, since_day_utc: str) -> float:
        """
        Sum a user's LLM spend over all UTC days ``>= since_day_utc``.

        See :meth:`ConversationStore.sum_daily_cost`. Day strings compare
        lexicographically (zero-padded ``"YYYY-MM-DD"``), so the range is
        a plain ``>=`` on the string column; ``SUM`` returns ``NULL`` for
        an empty range, coalesced to ``0.0``.
        """
        with self._session("sum_daily_cost") as session:
            total = session.execute(
                select(func.coalesce(func.sum(SqlUserDailyCost.cost_usd), 0.0))
                .where(SqlUserDailyCost.workspace_id == current_workspace_id())
                .where(SqlUserDailyCost.user_id == user_id)
                .where(SqlUserDailyCost.day_utc >= since_day_utc)
                .where(func.length(SqlUserDailyCost.day_utc) == 10)
            ).scalar_one()
            return float(total or 0.0)

    def list_daily_costs(self, user_id: str, since_day_utc: str) -> list[tuple[str, float]]:
        """
        List a user's per-day LLM spend for all days ``>= since_day_utc``.

        Filters to daily rows only (``LENGTH(day_utc) = 10``) to exclude
        period rollup rows (week/month/quarter/year) stored in the same table.
        """
        with self._session("list_daily_costs") as session:
            rows = session.execute(
                select(SqlUserDailyCost.day_utc, SqlUserDailyCost.cost_usd)
                .where(SqlUserDailyCost.workspace_id == current_workspace_id())
                .where(SqlUserDailyCost.user_id == user_id)
                .where(SqlUserDailyCost.day_utc >= since_day_utc)
                .where(func.length(SqlUserDailyCost.day_utc) == 10)
                .order_by(SqlUserDailyCost.day_utc.asc())
            ).all()
            return [(row.day_utc, float(row.cost_usd)) for row in rows]

    def get_daily_cost_state(self, user_id: str, day_utc: str) -> dict[str, float]:
        """
        Return a user's daily cost rollup state for one UTC day.

        Reads both fields the per-user daily cost-budget policy needs in
        a single point lookup: the accumulated spend and the highest
        soft checkpoint already approved that day.

        :param user_id: The user to read, e.g. ``"alice@example.com"``.
        :param day_utc: UTC day as ``"YYYY-MM-DD"``, e.g.
            ``"2026-06-05"``.
        :returns: ``{"cost_usd": <float>, "ask_approved_usd": <float>}``;
            both ``0.0`` when no row exists for ``(user_id, day_utc)``.
        """
        with self._session("get_daily_cost_state") as session:
            row = session.get(
                SqlUserDailyCost,
                (current_workspace_id(), user_id, day_utc),
            )
            if row is None:
                return {"cost_usd": 0.0, "ask_approved_usd": 0.0}
            return {
                "cost_usd": float(row.cost_usd),
                "ask_approved_usd": float(row.ask_approved_usd or 0.0),
            }

    def set_daily_ask_approved(self, user_id: str, day_utc: str, ask_approved_usd: float) -> None:
        """
        Record the highest approved soft checkpoint for a user+day.

        UPSERT that sets ``ask_approved_usd`` **without touching
        ``cost_usd``** (inserts a ``cost_usd = 0`` row when none exists
        yet, otherwise updates only the approval field). Called when a
        per-user daily cost-budget ASK is approved, so the same
        checkpoint won't re-prompt for that user again that day — even
        from a different session.

        :param user_id: The user the approval is for, e.g.
            ``"alice@example.com"``.
        :param day_utc: UTC day as ``"YYYY-MM-DD"``, e.g.
            ``"2026-06-05"``.
        :param ask_approved_usd: The crossed checkpoint value (USD) the
            user approved continuing past, e.g. ``0.05``.
        """
        now = now_epoch()

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            dialect = session.bind.dialect.name if session.bind is not None else ""
            if dialect in ("sqlite", "mysql", "mariadb") or is_postgresql_family(dialect):
                # Typed as Any to sidestep the mypy variance between the
                # dialect-specific ``Insert`` classes.
                stmt: Any
                if dialect in ("mysql", "mariadb"):
                    from sqlalchemy.dialects.mysql import insert as mysql_insert

                    mysql_stmt = mysql_insert(SqlUserDailyCost).values(
                        user_id=user_id,
                        day_utc=day_utc,
                        cost_usd=0.0,
                        ask_approved_usd=ask_approved_usd,
                        updated_at=now,
                    )
                    # Touch only the approval (+ stamp), never the accumulated cost.
                    session.execute(
                        mysql_stmt.on_duplicate_key_update(
                            ask_approved_usd=mysql_stmt.inserted.ask_approved_usd,
                            updated_at=mysql_stmt.inserted.updated_at,
                        )
                    )
                    return
                if dialect == "sqlite":
                    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

                    stmt = sqlite_insert(SqlUserDailyCost)
                else:
                    from sqlalchemy.dialects.postgresql import insert as pg_insert

                    stmt = pg_insert(SqlUserDailyCost)
                stmt = stmt.values(
                    user_id=user_id,
                    day_utc=day_utc,
                    cost_usd=0.0,
                    ask_approved_usd=ask_approved_usd,
                    updated_at=now,
                )
                # On conflict touch only the approval (+ stamp) — never
                # the accumulated cost.
                stmt = stmt.on_conflict_do_update(
                    index_elements=["workspace_id", "user_id", "day_utc"],
                    set_={
                        "ask_approved_usd": stmt.excluded.ask_approved_usd,
                        "updated_at": stmt.excluded.updated_at,
                    },
                )
                session.execute(stmt)
                return
            # Generic dialect fallback — SELECT-then-INSERT/UPDATE.
            existing = session.get(
                SqlUserDailyCost,
                (current_workspace_id(), user_id, day_utc),
            )
            if existing is None:
                session.add(
                    SqlUserDailyCost(
                        user_id=user_id,
                        day_utc=day_utc,
                        cost_usd=0.0,
                        ask_approved_usd=ask_approved_usd,
                        updated_at=now,
                    )
                )
            else:
                existing.ask_approved_usd = ask_approved_usd
                existing.updated_at = now

        run_write_transaction(
            self._session_immediate,
            "set_daily_ask_approved",
            write,
        )

    def list_daily_cost_states(
        self,
        user_id: str,
        since_day_utc: str,
    ) -> list[DailyCostState]:
        """
        Return daily cost states for a user from since_day_utc onward.

        Reads cost_usd, ask_approved_usd, and day_utc for each day
        >= since_day_utc. Used by period cost policies to aggregate
        daily records at read time.
        """
        with self._session("list_daily_cost_states") as session:
            rows = session.execute(
                select(SqlUserDailyCost)
                .where(SqlUserDailyCost.workspace_id == current_workspace_id())
                .where(SqlUserDailyCost.user_id == user_id)
                .where(SqlUserDailyCost.day_utc >= since_day_utc)
                .order_by(SqlUserDailyCost.day_utc.asc())
            ).scalars()
            return [
                {
                    "cost_usd": float(row.cost_usd),
                    "ask_approved_usd": float(row.ask_approved_usd or 0.0),
                    "day_utc": row.day_utc,
                    "user_id": row.user_id,
                }
                for row in rows
            ]

    def get_session_owner(self, conversation_id: str, *, owner_only: bool = False) -> str | None:
        """
        Return the highest-privilege non-public grantee of a session.

        By default, lower-level grants are a fallback when no owner grant exists,
        preserving cost attribution for shared sessions. Use ``owner_only=True``
        for ownership checks; sharing alone does not establish ownership.

        :param conversation_id: The session to look up, e.g. ``"conv_abc123"``.
        :param owner_only: Require an explicit owner-level grant.
        :returns: The grantee's user id, or ``None`` if no qualifying grant exists.
        """
        owner = self.get_session_owner_authority(conversation_id, owner_only=owner_only)
        return owner.user_id if owner is not None else None

    def get_session_owner_bounded(
        self,
        conversation_id: str,
        *,
        include_grants: bool = False,
        cursor_viewer: str | None = None,
    ) -> BoundedSessionOwner:
        from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_PUBLIC

        max_grants = 100
        grants_query = select(SqlSessionPermission.user_id, SqlSessionPermission.level)
        if include_grants:
            grants_query = grants_query.add_columns(
                (SqlSessionPermission.user_id == cursor_viewer).label("viewer_matches"),
                (SqlSessionPermission.user_id >= cursor_viewer).label("viewer_reached")
                if cursor_viewer is not None
                else literal(False).label("viewer_reached"),
            )
        grants = (
            grants_query.where(SqlSessionPermission.workspace_id == current_workspace_id())
            .where(SqlSessionPermission.conversation_id == conversation_id)
            .order_by(SqlSessionPermission.user_id)
            .limit(max_grants + 1)
            .subquery()
        )
        query = (
            select(grants, SqlUser.deleted_at)
            if include_grants
            else select(grants.c.user_id, grants.c.level, SqlUser.deleted_at)
        ).outerjoin(
            SqlUser,
            and_(
                SqlUser.workspace_id == current_workspace_id(),
                SqlUser.id == grants.c.user_id,
            ),
        )
        if include_grants:
            query = query.order_by(grants.c.user_id)
        with self._session("select_session_owner_bounded") as session:
            rows = session.execute(query).all()
        snapshot = (
            tuple(SessionPermission(row.user_id, conversation_id, row.level) for row in rows)
            if include_grants
            else None
        )
        complete = len(rows) <= max_grants
        cursor_granted = None
        if include_grants and cursor_viewer is not None:
            if any(row.viewer_matches for row in rows):
                cursor_granted = True
            elif complete or any(row.viewer_reached for row in rows):
                cursor_granted = False
        return BoundedSessionOwner(
            user_id=next(
                (
                    row.user_id
                    for row in rows
                    if row.level == LEVEL_OWNER
                    and row.user_id != RESERVED_USER_PUBLIC
                    and row.deleted_at is None
                ),
                None,
            )
            if complete
            else None,
            complete=complete,
            grants=snapshot,
            cursor_viewer=cursor_viewer if include_grants else None,
            cursor_granted=cursor_granted,
        )

    def get_session_owner_authority(
        self, conversation_id: str, *, owner_only: bool = False
    ) -> AccountAuthority | None:
        """Read the owner grant and registration together, including external identities."""
        from omnigent.server.auth import LEVEL_OWNER, LEVEL_RANKS, RESERVED_USER_PUBLIC

        query = (
            select(SqlSessionPermission.user_id, SqlUser.account_generation)
            .outerjoin(
                SqlUser,
                and_(
                    SqlUser.workspace_id == SqlSessionPermission.workspace_id,
                    SqlUser.id == SqlSessionPermission.user_id,
                ),
            )
            .where(SqlSessionPermission.workspace_id == current_workspace_id())
            .where(SqlSessionPermission.conversation_id == conversation_id)
            .where(SqlSessionPermission.user_id != RESERVED_USER_PUBLIC)
            .where(SqlUser.deleted_at.is_(None))
            .order_by(case(LEVEL_RANKS, value=SqlSessionPermission.level, else_=0).desc())
            .limit(1)
        )
        if owner_only:
            query = query.where(SqlSessionPermission.level == LEVEL_OWNER)
        with self._session("select_session_owner") as session:
            row = session.execute(query).one_or_none()
            if row is None:
                return None
            return AccountAuthority(row.user_id, row.account_generation, current_workspace_id())

    def search(
        self,
        query: str,
        conversation_id: str | None = None,
        limit: int = 20,
        *,
        accessible_by: str,
    ) -> list[ConversationItem]:
        """
        Full-text search over conversation items.

        Uses the FTS virtual table to match items by
        ``search_text``, ranked by relevance.

        :param query: The FTS search query string,
            e.g. ``"deployment error"``.
        :param conversation_id: Optional conversation to scope
            the search to, e.g. ``"conv_abc123"``.
        :param limit: Maximum number of results to return.
        :param accessible_by: Authenticated user whose permissions restrict
            matches before ranking and limiting results.
        :returns: A list of matching :class:`ConversationItem`
            objects in relevance order.
        """
        if not accessible_by:
            return []
        workspace_id = current_workspace_id()
        conversation_key = (
            uuid_to_bytes(conversation_id).hex() if conversation_id is not None else None
        )
        with self._conv_session("search_conversations") as session:
            # Dialect-specific search: the SQLite family (SQLite + D1) has
            # FTS5 virtual tables (MATCH + rank); PostgreSQL doesn't. ILIKE on
            # the JSON data column is a functional fallback there. Proper
            # tsvector indexing is a future optimization (tracked in GAPS.md).
            use_fts = _supports_fts5(self._conv_engine.dialect.name)
            if use_fts:
                # The FTS mirror has no workspace column and stores ids as text
                # in any accepted spelling. Ids are normalized in Python, then
                # checked against conversation_items by primary key.
                params: dict[str, str | int | bytes] = {"query": query}
                conversation_filter = ""
                if conversation_key is not None:
                    # Match the stored spellings of this id, so a scoped
                    # search does not rank other conversations' matches.
                    conversation_filter = (
                        "AND f.conversation_id IN (:cid_hex, :cid_dashed, :cid_prefixed) "
                    )
                    params["cid_hex"] = conversation_key
                    params["cid_dashed"] = str(uuid.UUID(conversation_key))
                    params["cid_prefixed"] = f"conv_{conversation_key}"
                candidate_sql = (
                    "SELECT f.conversation_id, f.item_id "
                    "FROM conversation_items_fts AS f "
                    "WHERE f.search_text MATCH :query "
                    f"{conversation_filter}"
                    "ORDER BY f.rank, f.conversation_id, f.item_id"
                )
            else:
                # Non-FTS fallback: LIKE/ILIKE on the data column.
                # PostgreSQL: cast MEDIUMBLOB/JSONB to text and use ILIKE.
                # MySQL: CONVERT(data USING utf8mb4) + LIKE (case-insensitive
                #        by default with utf8mb4_unicode_ci collation).
                like_pattern = f"%{query}%"
                is_mysql = self._conv_engine.dialect.name == "mysql"
                if is_mysql:
                    data_expr = "CONVERT(ci.data USING utf8mb4)"
                    like_op = "LIKE"
                elif self._conv_engine.dialect.name in {"sqlite", "cloudflare_d1"}:
                    # The fallback can also run on SQLite when FTS is disabled.
                    data_expr = "CAST(ci.data AS TEXT)"
                    like_op = "LIKE"
                else:
                    data_expr = "ci.data::text"
                    like_op = "ILIKE"
                conversation_filter = (
                    "AND ci.conversation_id = :cid " if conversation_id is not None else ""
                )
                candidate_sql = (
                    "SELECT ci.conversation_id, ci.id FROM conversation_items AS ci "
                    "WHERE ci.workspace_id = :ws "
                    f"{conversation_filter}"
                    f"AND {data_expr} {like_op} :query "
                    "ORDER BY ci.created_at DESC, ci.conversation_id, ci.id"
                )
                params = {"query": like_pattern, "ws": workspace_id}
                if conversation_id is not None:
                    params["cid"] = uuid_to_bytes(conversation_id)
            # Read the ranked candidates once, so the match is not evaluated again.
            ranked_keys = list(
                dict.fromkeys(
                    (_binary_id_hex(conv), _binary_id_hex(item))
                    for conv, item in session.execute(
                        text(f"{candidate_sql} LIMIT :limit"),
                        {**params, "limit": _SEARCH_MAX_CANDIDATES},
                    ).fetchall()
                )
            )

            # Check candidates in windows and keep only permitted, existing items
            # in this workspace, so denied or foreign matches never use up the limit.
            item_keys: list[tuple[str, str]] = []
            for start in range(0, len(ranked_keys), _SEARCH_CANDIDATE_WINDOW):
                if len(item_keys) >= limit:
                    break
                candidates = [
                    key
                    for key in ranked_keys[start : start + _SEARCH_CANDIDATE_WINDOW]
                    if conversation_key is None or key[0] == conversation_key
                ]
                if candidates:
                    permitted = self._permitted_conversation_hexes(
                        {conv for conv, _ in candidates}, accessible_by
                    )
                    candidates = [key for key in candidates if key[0] in permitted]
                if candidates:
                    existing = set(
                        session.execute(
                            select(
                                SqlConversationItem.conversation_id, SqlConversationItem.id
                            ).where(
                                SqlConversationItem.workspace_id == workspace_id,
                                tuple_(
                                    SqlConversationItem.conversation_id,
                                    SqlConversationItem.id,
                                ).in_(candidates),
                            )
                        ).all()
                    )
                    item_keys.extend(key for key in candidates if key in existing)
            item_keys = item_keys[:limit]
            if not item_keys:
                return []
            rows = (
                session.execute(
                    select(SqlConversationItem)
                    .options(
                        load_only(
                            SqlConversationItem.conversation_id,
                            SqlConversationItem.id,
                            SqlConversationItem.response_id,
                            SqlConversationItem.created_at,
                            SqlConversationItem.status,
                            SqlConversationItem.type,
                            SqlConversationItem.data,
                            SqlConversationItem.created_by,
                        )
                    )
                    .where(
                        SqlConversationItem.workspace_id == workspace_id,
                        tuple_(
                            SqlConversationItem.conversation_id,
                            SqlConversationItem.id,
                        ).in_(item_keys),
                    )
                )
                .scalars()
                .all()
            )
            # Preserve FTS rank or recency order without widening the result
            # to a second conversation that reused an item id.
            order = {key: i for i, key in enumerate(item_keys)}
            ordered = sorted(rows, key=lambda r: order[(r.conversation_id, r.id)])
            decoded = self._decode_item_data_batch([r.data for r in ordered])
            return [_to_item(r, d) for r, d in zip(ordered, decoded, strict=True)]

    def _permitted_conversation_hexes(
        self, conversation_hexes: set[str], user_id: str
    ) -> set[str]:
        """
        Return the subset of *conversation_hexes* that *user_id* can read.

        Reads the metadata database, which holds ``session_permissions`` when
        the conversation tables live elsewhere. The caller bounds the set size.

        :param conversation_hexes: Bare 32-char hex conversation ids.
        :param user_id: The grantee to check, e.g. ``"alice@example.com"``.
        :returns: The permitted bare 32-char hex ids.
        """
        with self._session("search_conversations_acl") as meta_session:
            rows = (
                meta_session.execute(
                    select(SqlSessionPermission.conversation_id).where(
                        SqlSessionPermission.workspace_id == current_workspace_id(),
                        SqlSessionPermission.user_id == user_id,
                        SqlSessionPermission.conversation_id.in_(sorted(conversation_hexes)),
                    )
                )
                .scalars()
                .all()
            )
            return set(rows)

    supports_session_recovery = True
    atomic_label_cas = True

    def get_session_interruption_time(self, conversation_id: str) -> int | None:
        """Read the interruption error's write time without loading conversation data."""
        with self._conv_session("get_session_interruption_time") as session:
            row = session.execute(
                select(SqlConversationLabel.value, SqlConversationLabel.updated_at).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id == conversation_id,
                    SqlConversationLabel.key == "omnigent.last_task_error_code",
                )
            ).one_or_none()
        if row is None or row.value not in {"runner_disconnected", "runner_interrupted"}:
            return None
        return row.updated_at

    def get_session_recovery(self, conversation_id: str) -> SessionRecovery | None:
        with self._conv_session("get_session_recovery") as session:
            return _read_session_recovery(session, conversation_id)

    def replace_session_recovery(
        self,
        conversation_id: str,
        expected: SessionRecovery | None,
        recovery: SessionRecovery | None,
        *,
        expected_conversation: Conversation | None = None,
    ) -> bool:
        def write(session: Session) -> bool:
            self._lock_conversation(session, conversation_id)
            conversation = session.get(SqlConversation, (current_workspace_id(), conversation_id))
            if conversation is None or conversation.archived:
                return False
            if (
                expected_conversation is not None
                and conversation.next_position != expected_conversation.next_position
            ):
                return False
            actual = _read_session_recovery(session, conversation_id)
            if actual != expected:
                return False
            _write_session_recovery(session, conversation_id, recovery)
            return True

        return run_write_transaction(
            self._conv_session_immediate, "replace_session_recovery", write
        )

    def admit_session_recovery(self, conversation_id: str, expected: SessionRecovery) -> bool:
        """Order turn admission against binding changes and accepted input."""
        if expected.phase != "dispatching":
            return False

        def check_binding(meta_session: Session) -> bool:
            meta = meta_session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=True,
            )
            if (
                meta is None
                or meta.host_id != expected.host_id
                or meta.runner_id != expected.runner_id
                or meta.pending_elicitation_count
                or meta.live_status == encode_session_live_status("waiting")
            ):
                return False

            def check_input(session: Session) -> bool:
                self._lock_conversation(session, conversation_id)
                row = session.get(SqlConversation, (current_workspace_id(), conversation_id))
                return (
                    row is not None
                    and not row.archived
                    and _read_session_recovery(session, conversation_id) == expected
                )

            if self._conv_engine is self._engine:
                return check_input(meta_session)
            return run_write_transaction(
                self._conv_session_immediate, "admit_session_recovery_input", check_input
            )

        return run_write_transaction(
            self._session_immediate, "admit_session_recovery", check_binding
        )

    def list_host_conversation_ids(
        self,
        host_id: str,
        *,
        after: str | None = None,
        limit: int = 32,
    ) -> list[str]:
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        query = select(SqlConversationMetadata.id).where(
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlConversationMetadata.host_id == host_id,
        )
        if after is not None:
            query = query.where(SqlConversationMetadata.id > after)
        with self._session("list_host_conversations") as session:
            return list(session.scalars(query.order_by(SqlConversationMetadata.id).limit(limit)))

    # The host listing list_host_startup_work_page filters; an override or a replacement
    # of the method no longer matches it.
    _startup_work_listing = list_host_conversation_ids

    def list_host_startup_work_page(
        self,
        host_id: str,
        *,
        after: str | None = None,
        limit: int = 500,
    ) -> tuple[list[str], str | None]:
        """
        Read a window of the host's sessions, then which of them have startup work.

        The window is up to *limit* sessions from the host index in id order, read with
        their runner ids, where a move's claim shows. The window's ids then bound one
        read of their saved inputs still waiting (``in_progress`` or ``incomplete``) and
        one of their startup and catch-up labels.

        A store whose host listing isn't the one defined here (a subclass that
        translates ids, say, or a wrapper set on the class or the instance) gets the
        unfiltered default through that listing, unless it overrides this method too;
        such an override may call this one.
        """
        if (
            getattr(self.list_host_conversation_ids, "__func__", None)
            is not SqlAlchemyConversationStore._startup_work_listing
            and getattr(self.list_host_startup_work_page, "__func__", None)
            is SqlAlchemyConversationStore._startup_work_page
        ):
            return super().list_host_startup_work_page(host_id, after=after, limit=limit)
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        from omnigent.server.managed_hosts import is_move_claim
        from omnigent.stores.automatic_updates import (
            EXPIRED_AUTOMATIC_LABEL,
            parse_automatic_expiry,
        )

        query = select(SqlConversationMetadata.id, SqlConversationMetadata.runner_id).where(
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlConversationMetadata.host_id == host_id,
        )
        if after is not None:
            query = query.where(SqlConversationMetadata.id > after)
        with self._session("list_host_startup_work") as session:
            window = session.execute(query.order_by(SqlConversationMetadata.id).limit(limit)).all()
        next_after = window[-1].id if len(window) == limit else None
        if not window:
            return [], next_after
        ids = [row.id for row in window]
        with self._conv_session("list_host_startup_work_flags") as session:
            waiting = set(
                session.scalars(
                    select(SqlConversationItem.conversation_id)
                    .where(
                        SqlConversationItem.workspace_id == current_workspace_id(),
                        SqlConversationItem.conversation_id.in_(ids),
                        SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
                        SqlConversationItem.status.in_(
                            [encode_item_status("in_progress"), encode_item_status("incomplete")]
                        ),
                    )
                    .distinct()
                )
            )
            labels = session.execute(
                select(
                    SqlConversationLabel.conversation_id,
                    SqlConversationLabel.key,
                    SqlConversationLabel.value,
                ).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id.in_(ids),
                    SqlConversationLabel.key.in_([STARTUP_LABEL, EXPIRED_AUTOMATIC_LABEL]),
                )
            ).all()
        startup = {row.conversation_id: row.value for row in labels if row.key == STARTUP_LABEL}
        unreported = {
            row.conversation_id
            for row in labels
            if row.key == EXPIRED_AUTOMATIC_LABEL and parse_automatic_expiry(row.value).count
        }
        # Recovery's own order: a move's claim first, then a failed startup ends it.
        return [
            row.id
            for row in window
            if is_move_claim(row.runner_id)
            or (
                startup.get(row.id) != "failed"
                and (row.id in startup or row.id in waiting or row.id in unreported)
            )
        ], next_after

    _startup_work_page = list_host_startup_work_page

    def sessions_with_pending_inputs(self, session_ids: list[str]) -> list[str]:
        """Find pending work for at most 200 session IDs with one indexed, unordered read."""
        if not session_ids:
            return []
        if len(session_ids) > 200:
            raise ValueError("at most 200 session ids are allowed")
        query = (
            select(SqlConversationItem.conversation_id)
            .where(
                SqlConversationItem.workspace_id == current_workspace_id(),
                SqlConversationItem.conversation_id.in_(session_ids),
                SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
                SqlConversationItem.status.in_(
                    [encode_item_status("in_progress"), encode_item_status("incomplete")]
                ),
            )
            .distinct()
        )
        with self._conv_session("sessions_with_pending_inputs") as session:
            return list(session.scalars(query))

    def list_pending_inputs_page(
        self,
        conversation_id: str,
        *,
        after: int | None = None,
        limit: int = MAX_PENDING_INPUTS,
    ) -> tuple[list[ConversationItem], int | None]:
        query = select(SqlConversationItem).where(
            SqlConversationItem.workspace_id == current_workspace_id(),
            SqlConversationItem.conversation_id == conversation_id,
            SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
        )
        if bounded_store_reads_enabled():
            # Read the stored queue in response-id index order to avoid a filesort.
            with self._conv_session("list_pending_inputs") as session:
                query = query.with_hint(
                    SqlConversationItem,
                    "FORCE INDEX (ix_conversation_items_response_id)",
                    dialect_name="mysql",
                )
                rows = list(
                    session.scalars(
                        query.order_by(SqlConversationItem.id).limit(MAX_STORED_PENDING_INPUTS + 1)
                    )
                )
            if len(rows) > MAX_STORED_PENDING_INPUTS:
                raise OmnigentError("Too many startup inputs to read", code=ErrorCode.CONFLICT)
            rows = sorted(
                (row for row in rows if after is None or row.position > after),
                key=lambda row: (row.position, row.id),
            )
        else:
            # The cursor is the last returned position. The response-id index bounds
            # the read to the conversation's pending rows, including retained failures.
            if after is not None:
                query = query.where(SqlConversationItem.position > after)
            with self._conv_session("list_pending_inputs") as session:
                rows = list(
                    session.scalars(
                        query.order_by(SqlConversationItem.position, SqlConversationItem.id).limit(
                            limit + 1
                        )
                    )
                )
        more = len(rows) > limit
        rows = rows[:limit]
        decoded = self._decode_item_data_batch([row.data for row in rows])
        items = [_to_item(row, data) for row, data in zip(rows, decoded, strict=True)]
        return items, rows[-1].position if more else None

    def list_pending_inputs_by_status(
        self,
        conversation_id: str,
        *,
        statuses: tuple[str, ...] = ("completed", "in_progress", "incomplete"),
        limit: int = MAX_PENDING_INPUTS,
    ) -> list[ConversationItem]:
        limit = max(1, min(limit, MAX_PENDING_INPUTS))
        with self._conv_session("list_pending_inputs_by_status") as session:
            rows = _read_pending_input_statuses(
                session,
                conversation_id,
                list(dict.fromkeys(encode_item_status(status) for status in statuses)),
                limit,
            )
        decoded = self._decode_item_data_batch([row.data for row in rows])
        return [_to_item(row, data) for row, data in zip(rows, decoded, strict=True)]

    def pending_input_snapshot(
        self, conversation_id: str, startup_state: str | None
    ) -> tuple[list[ConversationItem], dict[str, tuple[list[str], list[str]]]]:
        delivery_enabled = self.saved_message_delivery_enabled
        if delivery_enabled is None or not delivery_enabled():
            items = self.list_pending_inputs(conversation_id)
            neighbors = {}
            for item in items:
                if item.status == "failed":
                    try:
                        preceding = self.list_items(
                            conversation_id, limit=20, after=item.id, order="desc"
                        )
                        following = self.list_items(
                            conversation_id, limit=20, after=item.id, order="asc"
                        )
                    except StaleCursorError:
                        continue
                    neighbors[item.id] = (
                        [neighbor.id for neighbor in preceding.data],
                        [neighbor.id for neighbor in following.data],
                    )
            return items, neighbors
        neighbor_limit = 20
        # Five failures keep their two sets of neighbors within the existing row budget.
        failed_limit = _LIST_ITEMS_MAX_ROWS_PER_STATEMENT // (2 * neighbor_limit)
        failed_status = encode_item_status("failed")
        scope = (
            SqlConversationItem.workspace_id == current_workspace_id(),
            SqlConversationItem.conversation_id == conversation_id,
        )
        with self._conv_session("pending_input_snapshot") as session:
            # Read waiting inputs and the first page of failures together.
            page_size = _LIST_ITEMS_MAX_ROWS_PER_STATEMENT - MAX_PENDING_INPUTS
            rows = _read_pending_input_statuses(
                session,
                conversation_id,
                _waiting_input_status_codes(startup_state),
                MAX_PENDING_INPUTS,
                failed_limit=page_size,
            )
            waiting = [row for row in rows if row.status != failed_status][:MAX_PENDING_INPUTS]
            failures = [row for row in rows if row.status == failed_status]
            if len(failures) == page_size:
                last = max(failures, key=lambda row: (row.position, row.id, row.created_at))
                remaining = MAX_STORED_PENDING_INPUTS + 1 - page_size
                after = keyset_after(
                    session.get_bind().dialect.name,
                    (
                        SqlConversationItem.position,
                        SqlConversationItem.id,
                        SqlConversationItem.created_at,
                    ),
                    (last.position, last.id, last.created_at),
                )
                page = (
                    _pending_input_status_query(conversation_id, failed_status, remaining)
                    .where(after)
                    .order_by(SqlConversationItem.created_at)
                )
                # Skip rows already loaded as waiting if they failed between reads.
                failures.extend(
                    row for row in session.scalars(page) if row.status == failed_status
                )
                if len(failures) > MAX_STORED_PENDING_INPUTS:
                    raise OmnigentError("Too many startup inputs to read", code=ErrorCode.CONFLICT)
        rows = sorted(waiting + failures, key=lambda row: (row.position, row.id))
        decoded = self._decode_item_data_batch([row.data for row in rows])
        items = [_to_item(row, data) for row, data in zip(rows, decoded, strict=True)]
        neighbors: dict[str, tuple[list[str], list[str]]] = {}
        for batch in batched(failures, failed_limit):
            with self._conv_session("pending_input_neighbors") as session:
                anchors = session.execute(
                    select(SqlConversationItem.id, SqlConversationItem.position).where(
                        *scope,
                        tuple_(SqlConversationItem.id, SqlConversationItem.created_at).in_(
                            [(row.id, row.created_at) for row in batch]
                        ),
                        SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
                        SqlConversationItem.status == failed_status,
                    )
                ).all()
                parts = []
                for item_id, position in anchors:
                    neighbors[item_id] = ([], [])
                    for direction in (0, 1):
                        part = (
                            select(
                                literal(item_id).label("anchor_id"),
                                SqlConversationItem.id.label("neighbor_id"),
                                literal(direction).label("direction"),
                                SqlConversationItem.position.label("neighbor_position"),
                            )
                            .where(
                                *scope,
                                SqlConversationItem.response_id != PENDING_INPUT_RESPONSE_ID,
                                SqlConversationItem.position < position
                                if direction == 0
                                else SqlConversationItem.position > position,
                            )
                            .order_by(
                                SqlConversationItem.position.desc()
                                if direction == 0
                                else SqlConversationItem.position.asc()
                            )
                            .limit(neighbor_limit)
                            .subquery()
                        )
                        parts.append(select(part))
                if parts:
                    combined = union_all(*parts).subquery()
                    query = select(combined).order_by(
                        combined.c.anchor_id,
                        combined.c.direction,
                        case(
                            (combined.c.direction == 0, -combined.c.neighbor_position),
                            else_=combined.c.neighbor_position,
                        ),
                    )
                    for item_id, neighbor_id, direction, _position in session.execute(query):
                        neighbors[item_id][direction].append(neighbor_id)
        return items, neighbors

    def retry_pending_inputs(self, conversation_id: str) -> int:
        def write(session: Session) -> int:
            self._lock_conversation(session, conversation_id)
            label = session.get(
                SqlConversationLabel, (current_workspace_id(), conversation_id, STARTUP_LABEL)
            )
            waiting = _count_waiting_inputs(
                session,
                conversation_id,
                label.value if label is not None else None,
                limit=_PENDING_INPUT_TRANSACTION_ROWS,
            )
            room = min(MAX_PENDING_INPUTS - waiting, _PENDING_INPUT_TRANSACTION_ROWS - waiting)
            if room <= 0:
                return 0
            retried = list(
                session.scalars(
                    _pending_input_status_query(
                        conversation_id, encode_item_status("failed"), room
                    )
                )
            )
            for row in retried:
                row.status = encode_item_status("in_progress")
            return len(retried)

        return run_write_transaction(self._conv_session_immediate, "retry_pending_inputs", write)

    def settle_pending_inputs(self, conversation_id: str, *, cancel: bool = False) -> list[str]:
        """Settle startup and queued inputs under the same lock as claims and appends."""

        def write(session: Session) -> list[str]:
            self._lock_conversation(session, conversation_id)
            rows = _pending_inputs_to_settle(session, conversation_id)
            submitted = [row.id for row in rows if row.status == encode_item_status("incomplete")]
            label = None
            if cancel or rows:
                label = session.get(
                    SqlConversationLabel,
                    (current_workspace_id(), conversation_id, STARTUP_LABEL),
                    with_for_update=cancel,
                )
            # An interrupt can arrive after the failure commits but before
            # the launch has marked its undelivered inputs failed.
            if cancel and label is not None and label.value == "failed":
                for row in rows:
                    if row.status == encode_item_status("in_progress"):
                        row.status = encode_item_status("failed")
                return submitted
            remaining = rows
            if cancel:
                remaining = []
                for row in rows:
                    if row.status == encode_item_status("incomplete"):
                        remaining.append(row)
                    else:
                        session.delete(row)
            if not remaining:
                session.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id == conversation_id,
                        SqlConversationLabel.key.in_(
                            (STARTUP_LABEL, *STARTUP_FAILURE_DETAIL_LABEL_KEYS)
                        ),
                    )
                )
            else:
                cancelled = submitted and (
                    cancel or (label is not None and label.value == "cancelled")
                )
                _upsert_labels(
                    session,
                    conversation_id,
                    {STARTUP_LABEL: "cancelled" if cancelled else "ready"},
                    now_epoch(),
                )
                if label is not None and label.value == "failed":
                    _clear_launch_failure(session, conversation_id, clear_claim=False)
            return submitted

        return run_write_transaction(self._conv_session_immediate, "settle_pending_inputs", write)

    def transition_pending_input(
        self,
        conversation_id: str,
        item_id: str,
        *,
        expected: str,
        status: str | None,
        expired_since: int | None = None,
        created_at: int | None = None,
        label_change: LabelChange | None = None,
    ) -> bool:
        from omnigent.stores.automatic_updates import (
            EXPIRED_AUTOMATIC_LABEL,
            advance_expired_automatic,
        )

        if expired_since is not None and status is not None:
            raise ValueError("Only a discard can count an expired input")
        match = (
            SqlConversationItem.workspace_id == current_workspace_id(),
            SqlConversationItem.conversation_id == conversation_id,
            SqlConversationItem.id == item_id,
            SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
            SqlConversationItem.status == encode_item_status(expected),
        )
        if created_at is not None:
            # The full primary key lets a created_at-partitioned table touch one partition.
            match = (*match, SqlConversationItem.created_at == created_at)
        statement = (
            delete(SqlConversationItem).where(*match)
            if status is None
            else update(SqlConversationItem)
            .where(*match)
            .values(status=encode_item_status(status))
        )

        def write(session: Session) -> bool:
            # Settlement decides from the statuses it reads under this lock, so a
            # transition must not slip between its read and its deletes.
            self._lock_conversation(session, conversation_id)
            result = cast("CursorResult[Any]", session.execute(statement))
            dropped = result.rowcount > 0
            if dropped and label_change is not None:
                self._apply_label_change(session, conversation_id, label_change)
            if dropped and expired_since is not None:
                # The count shares this transaction, so a failed ledger write rolls
                # back the discard instead of deleting an input that is never counted.
                label = session.get(
                    SqlConversationLabel,
                    (current_workspace_id(), conversation_id, EXPIRED_AUTOMATIC_LABEL),
                )
                value = advance_expired_automatic(
                    label.value if label is not None else None,
                    trigger=item_id,
                    since=expired_since,
                )
                self._write_automatic_expiry(session, conversation_id, label, value)
            return dropped

        return run_write_transaction(
            self._conv_session_immediate, "transition_pending_input", write
        )

    def _apply_label_change(
        self, session: Session, conversation_id: str, change: LabelChange
    ) -> None:
        """Called under the conversation lock; raising rolls back the input write too."""
        row = session.get(
            SqlConversationLabel,
            (current_workspace_id(), conversation_id, change.key),
            with_for_update=True,
        )
        previous = row.value if row is not None else None
        value = change.apply(previous)
        if change.key == STARTUP_LABEL and value == "pending" and previous != value:
            # A first prompt can race an ordinary ready write. Only a settled
            # move relinquishes its claim when the prompt starts a new launch.
            _upsert_prepared_labels(
                session, conversation_id, {change.key: value}, now_epoch(), skip_pre_read=True
            )
            if previous in ("failed", STARTUP_WITHDRAWN):
                _clear_launch_failure(session, conversation_id, clear_claim=True)
            return
        if (
            row is None
            and value is not None
            and is_postgresql_family(session.get_bind().dialect.name)
        ):
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            # A legacy writer can insert the missing key without locking the conversation.
            statement = (
                pg_insert(SqlConversationLabel)
                .values(
                    workspace_id=current_workspace_id(),
                    conversation_id=conversation_id,
                    key=change.key,
                    value=value,
                    updated_at=now_epoch(),
                )
                .on_conflict_do_nothing(index_elements=["workspace_id", "conversation_id", "key"])
                .returning(SqlConversationLabel.key)
            )
            if session.scalar(statement) is None:
                raise ConcurrentLabelInsert
        elif value != previous:
            self._write_locked_label(session, conversation_id, change.key, row, value)

    def _write_automatic_expiry(
        self,
        session: Session,
        conversation_id: str,
        label: SqlConversationLabel | None,
        value: str | None,
    ) -> None:
        """Set, create or clear the expiry ledger; *label* is the row read under the lock."""
        from omnigent.stores.automatic_updates import EXPIRED_AUTOMATIC_LABEL

        self._write_locked_label(session, conversation_id, EXPIRED_AUTOMATIC_LABEL, label, value)

    def _write_locked_label(
        self,
        session: Session,
        conversation_id: str,
        key: str,
        label: SqlConversationLabel | None,
        value: str | None,
    ) -> None:
        if value is not None and len(value) > LABEL_VALUE_MAX_LEN:
            raise ValueError("Label value exceeds label storage limit")
        if value is None:
            if label is not None:
                session.delete(label)
        elif label is None:
            session.add(
                SqlConversationLabel(
                    workspace_id=current_workspace_id(),
                    conversation_id=conversation_id,
                    key=key,
                    value=value,
                    updated_at=now_epoch(),
                )
            )
        else:
            label.value = value
            label.updated_at = now_epoch()

    def replace_automatic_expiry(
        self, conversation_id: str, *, expected: str | None, value: str | None
    ) -> bool:
        from omnigent.stores.automatic_updates import EXPIRED_AUTOMATIC_LABEL

        def write(session: Session) -> bool:
            self._lock_conversation(session, conversation_id)
            label = session.get(
                SqlConversationLabel,
                (current_workspace_id(), conversation_id, EXPIRED_AUTOMATIC_LABEL),
            )
            if (label.value if label is not None else None) != expected:
                return False
            self._write_automatic_expiry(session, conversation_id, label, value)
            return True

        return run_write_transaction(
            self._conv_session_immediate, "replace_automatic_expiry", write
        )

    def get_automatic_expiry(self, conversation_id: str) -> str | None:
        from omnigent.stores.automatic_updates import EXPIRED_AUTOMATIC_LABEL

        with self._conv_session("get_automatic_expiry") as session:
            return session.scalar(
                select(SqlConversationLabel.value).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id == conversation_id,
                    SqlConversationLabel.key == EXPIRED_AUTOMATIC_LABEL,
                )
            )

    def get_item(
        self, conversation_id: str, item_id: str, *, reject_ambiguous: bool = False
    ) -> ConversationItem | None:
        """
        Fetch one persisted item by id, or ``None`` when absent.

        :param conversation_id: The conversation to look in, e.g. ``"conv_abc123"``.
        :param item_id: The item id, e.g. a source-derived ``stable_id``.
        :param reject_ambiguous: Read at most two candidates in primary-key order,
            returning ``None`` unless exactly one matches.
        :returns: The item, or ``None``.
        """
        with self._conv_session("get_item") as session:
            query = select(SqlConversationItem).where(
                SqlConversationItem.workspace_id == current_workspace_id(),
                SqlConversationItem.conversation_id == conversation_id,
                SqlConversationItem.id == item_id,
            )
            if reject_ambiguous:
                rows = session.scalars(
                    query.order_by(SqlConversationItem.created_at).limit(2)
                ).all()
                row = rows[0] if len(rows) == 1 else None
            else:
                row = session.execute(query).scalar_one_or_none()
        if row is None:
            return None
        [data] = self._decode_item_data_batch([row.data])
        return _to_item(row, data)

    def factory_delivery_saved(
        self, conversation_id: str, item_id: str, *, candidate: NewConversationItem | None = None
    ) -> bool:
        with self._conv_session("check_factory_delivery_receipt") as session:
            row = session.get(
                SqlConversationLabel,
                (current_workspace_id(), conversation_id, receipt_bucket(item_id)),
            )
            if row is None:
                return False
            return receipt_exists(
                row.value,
                item_id,
                delivery_fingerprint(candidate) if candidate is not None else None,
            )

    def transcript_boundary_after_item(self, conversation_id: str, item_id: str) -> int | None:
        with self._conv_session("capture_transcript_boundary") as session:
            position = session.scalar(
                select(SqlConversationItem.position).where(
                    SqlConversationItem.workspace_id == current_workspace_id(),
                    SqlConversationItem.conversation_id == conversation_id,
                    SqlConversationItem.id == item_id,
                )
            )
            return None if position is None else position + 1

    def list_items(
        self,
        conversation_id: str,
        limit: int = 100,
        after: str | None = None,
        before: str | None = None,
        order: str = "asc",
        type: str | None = None,
        *,
        before_position: int | None = None,
    ) -> PagedList[ConversationItem]:
        """
        List items in a conversation with cursor-based pagination.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param limit: Maximum number of items to return.
        :param after: Cursor item ID; return items appearing
            after this item in sort order,
            e.g. ``"msg_xyz789"``.
        :param before: Cursor item ID; return items appearing
            before this item in sort order.
        :param order: Sort direction on position,
            ``"asc"`` or ``"desc"``.
        :param type: Optional item type filter. When provided, only items
            with this type are returned, e.g. ``"compaction"``. ``None``
            means return all types.
        :param before_position: Exclusive transcript position bound captured by a turn event.
        :returns: A :class:`PagedList` of
            :class:`ConversationItem` objects.
        """
        bounded = bounded_store_reads_enabled()
        with self._conv_session("list_items") as session:
            is_asc = order == "asc"
            sort_fn = asc if is_asc else desc
            # Load only the columns _to_item reads. search_text is a wide Text
            # column (roughly mirrors the message body) that this read path never
            # touches; on Postgres it is TOAST-ed, so omitting it skips a detoast
            # and roughly halves the bytes pulled per row on a chatty conversation.
            # When bounded_store_reads is on, pending inputs are filtered in Python via
            # the projected DB comparison so the position index satisfies every SQL
            # predicate before LIMIT while preserving database collation semantics.
            stmt = _SELECT_ITEM_ROWS_BOUNDED if bounded else _SELECT_ITEM_ROWS
            parameters = {
                "workspace_id": current_workspace_id(),
                "conversation_id": conversation_id,
            }
            item_columns = _CONVERSATION_ITEMS.c
            if before_position is not None:
                stmt = stmt.where(item_columns.position < before_position)
            if type is not None:
                stmt = stmt.where(item_columns.type == encode_item_type(type))
            if bounded:
                # Pin the index covering every predicate and ORDER BY so MySQL does
                # not filter type after reading the plain position index.
                stmt = stmt.with_hint(
                    _CONVERSATION_ITEMS,
                    "FORCE INDEX (ix_conversation_items_conv_type_position)"
                    if type is not None
                    else "FORCE INDEX (ix_conversation_items_conversation_id_position)",
                    dialect_name="mysql",
                )
            if after:
                after_pos = self._resolve_item_cursor_position(
                    session, conversation_id, after, bounded=bounded
                )
                # "after" = further in sort direction
                stmt = stmt.where(
                    item_columns.position > after_pos
                    if is_asc
                    else item_columns.position < after_pos
                )
            if before:
                before_pos = self._resolve_item_cursor_position(
                    session, conversation_id, before, bounded=bounded
                )
                # "before" = opposite of sort direction
                stmt = stmt.where(
                    item_columns.position < before_pos
                    if is_asc
                    else item_columns.position > before_pos
                )
            # Never ask the backend for more than the per-statement row cap:
            # deployed managed Postgres failed one oversized read of a large
            # conversation while serving the same rows fine in smaller
            # statements. Chunks stitch on position (unique per conversation
            # via the append counter); pages at or under the cap remain the
            # single statement they always were.
            stmt = stmt.order_by(sort_fn(item_columns.position))
            target = limit + 1  # one sentinel row decides has_more
            rows: list[Row[Any]] = []
            last_position: int | None = None
            dropped = 0
            raw_rows_read = 0
            refilled = False
            while len(rows) < target:
                chunk_stmt = stmt
                if last_position is not None:
                    chunk_stmt = chunk_stmt.where(
                        item_columns.position > last_position
                        if is_asc
                        else item_columns.position < last_position
                    )
                wanted = target - len(rows)
                if bounded and dropped:
                    # First refill adds the dropped count; later refills read full chunks so
                    # large hidden runs cannot degrade into single-row refill loops.
                    wanted = _LIST_ITEMS_MAX_ROWS_PER_STATEMENT if refilled else wanted + dropped
                    refilled = True
                chunk_size = min(wanted, _LIST_ITEMS_MAX_ROWS_PER_STATEMENT)
                if bounded:
                    remaining_budget = _LIST_ITEMS_MAX_RAW_ROWS_PER_CALL - raw_rows_read
                    if remaining_budget <= 0:
                        raise OmnigentError(
                            "Too many hidden items scanned while listing conversation items",
                            code=ErrorCode.CONFLICT,
                        )
                    chunk_size = min(chunk_size, remaining_budget)
                chunk = list(session.execute(chunk_stmt.limit(chunk_size), parameters).all())
                if bounded:
                    raw_rows_read += len(chunk)
                    kept = [row for row in chunk if row.is_visible]
                    dropped += len(chunk) - len(kept)
                    rows.extend(kept[: target - len(rows)])
                else:
                    rows.extend(chunk)
                if len(chunk) < chunk_size:
                    break
                last_position = chunk[-1].position
            has_more = len(rows) > limit
            if has_more:
                rows = rows[:limit]
        decoded = self._decode_item_data_batch([r.data for r in rows])
        items = [_to_item(row, data_json) for row, data_json in zip(rows, decoded, strict=True)]
        return PagedList(
            data=items,
            first_id=items[0].id if items else None,
            last_id=items[-1].id if items else None,
            has_more=has_more,
        )

    @staticmethod
    def _resolve_item_cursor_position(
        session: Session,
        conversation_id: str,
        cursor_id: str,
        *,
        bounded: bool | None = None,
    ) -> int:
        """
        Resolve an item cursor id to its ``position`` at read time.

        Scoped to ``conversation_id`` so the lookup lands on the
        ``(workspace_id, conversation_id, id)`` primary key as a point
        lookup, and so another conversation's cursor id can never supply a
        cutoff position. Resolving eagerly (instead of a correlated scalar
        subquery, which yields NULL for a missing row) makes an
        unresolvable cursor distinguishable from a completed enumeration
        rather than silently truncating it.

        :param session: Open conversation-DB session.
        :param conversation_id: The conversation being listed.
        :param cursor_id: The ``after``/``before`` item id.
        :param bounded: Whether to cap the lookup at ``LIMIT 2``; defaults to
            :func:`bounded_store_reads_enabled`.
        :returns: The cursor item's position.
        :raises StaleCursorError: If no such item exists in this
            conversation — deleted between two page fetches, or a cursor
            id from another conversation.
        """
        use_bounded = bounded_store_reads_enabled() if bounded is None else bounded
        stmt = select(SqlConversationItem.position).where(
            SqlConversationItem.workspace_id == current_workspace_id(),
            SqlConversationItem.conversation_id == conversation_id,
            SqlConversationItem.id == cursor_id,
        )
        if use_bounded:
            # Primary key ends in created_at, so id alone is a key prefix; FORCE INDEX
            # (PRIMARY) pins the prefix seek on MySQL and LIMIT 2 bounds the scan while
            # preserving MultipleResultsFound on duplicate ids.
            stmt = stmt.with_hint(
                SqlConversationItem, "FORCE INDEX (PRIMARY)", dialect_name="mysql"
            ).limit(2)
        position = session.execute(stmt).scalar_one_or_none()
        if position is None:
            raise StaleCursorError(cursor_id)
        return position

    def list_latest_message_items_for_conversations(
        self,
        conversation_ids: list[str],
        per_conversation_limit: int = 10,
    ) -> dict[str, list[ConversationItem]]:
        """
        Return newest message items for multiple conversations.

        Ranks message positions per conversation on the covering index and
        loads item payloads only for the newest ``per_conversation_limit``
        rows of each conversation. This keeps
        child-session summary rendering to one query instead of an N+1
        ``list_items`` fan-out.

        :param conversation_ids: Conversation ids to fetch messages for,
            e.g. ``["conv_child1", "conv_child2"]``.
        :param per_conversation_limit: Maximum number of message items per
            conversation, e.g. ``10``.
        :returns: Mapping from every unique input id to its newest message
            items in descending position order.
        """
        unique_ids = list(dict.fromkeys(conversation_ids))
        result: dict[str, list[ConversationItem]] = {cid: [] for cid in unique_ids}
        if not unique_ids or per_conversation_limit <= 0:
            return result

        if bounded_store_reads_enabled():
            workspace_id = current_workspace_id()
            message_type = encode_item_type("message")
            # Deduplicate DB-equivalent UUID spellings (e.g. bare hex vs hyphenated) so each
            # conversation is queried once while keeping the exact caller keys in ``result``.
            query_ids: list[str] = []
            seen_canonical: set[bytes] = set()
            for cid in unique_ids:
                try:
                    canonical = uuid_to_bytes(cid)
                except ValueError:
                    canonical = cid.encode()
                if canonical not in seen_canonical:
                    seen_canonical.add(canonical)
                    query_ids.append(cid)

            # Roll over a fresh unshared transaction at the page-budget boundary, carrying
            # ``last_position`` across transactions so even a large ``per_conversation_limit``
            # or ambient ``shared_read_scope()`` cannot hold an unbounded transaction open.
            bounded_rows: list[Row[Any]] = []
            pending: list[tuple[str, int, int | None]] = [
                (cid, per_conversation_limit, None) for cid in query_ids
            ]
            idx = 0
            while idx < len(pending):
                txn_rows = 0
                txn_stmts = 0
                with self._conv_unshared_session(
                    "list_latest_message_items_for_conversations"
                ) as session:
                    while idx < len(pending):
                        cid, remaining, last_position = pending[idx]
                        chunk_size = min(
                            remaining,
                            _LIST_ITEMS_MAX_ROWS_PER_STATEMENT,
                            _LATEST_MESSAGES_MAX_ROWS_PER_TRANSACTION,
                        )
                        if txn_stmts > 0 and (
                            txn_stmts >= _LATEST_MESSAGES_MAX_STATEMENTS_PER_TRANSACTION
                            or txn_rows + chunk_size > _LATEST_MESSAGES_MAX_ROWS_PER_TRANSACTION
                        ):
                            break
                        chunk = _latest_message_chunk(
                            session, workspace_id, cid, message_type, chunk_size, last_position
                        )
                        txn_stmts += 1
                        txn_rows += chunk_size
                        bounded_rows.extend(chunk)
                        remaining -= len(chunk)
                        if len(chunk) < chunk_size or remaining <= 0:
                            idx += 1
                        else:
                            pending[idx] = (cid, remaining, chunk[-1].position)
            decoded = self._decode_item_data_batch([row.data for row in bounded_rows])
            for row, data_json in zip(bounded_rows, decoded, strict=True):
                result[row.conversation_id].append(_to_item(row, data_json))
            return result

        with self._conv_session("list_latest_message_items_for_conversations") as session:
            rows = session.execute(
                _latest_message_items_query(unique_ids, per_conversation_limit)
            ).all()
        rows = sorted(rows, key=lambda row: row.position, reverse=True)
        decoded = self._decode_item_data_batch([row.data for row in rows])
        for row, data_json in zip(rows, decoded, strict=True):
            result[row.conversation_id].append(_to_item(row, data_json))  # type: ignore[arg-type]
        return result

    def _encode_item_data(self, data_json: str) -> str:
        """
        Transform an item's serialized ``data`` JSON on its way into the
        ``conversation_items.data`` column. Inverse of
        :meth:`_decode_item_data_batch`.

        The default is identity — the column stays plaintext ``Text`` and the
        JSON is returned unchanged. A subclass may override to compress or
        encrypt the payload, provided it applies the matching inverse in
        :meth:`_decode_item_data_batch` (and maps the column to a binary type if
        the transform yields non-text bytes).
        """
        return data_json

    def _encode_item_data_batch(self, data_jsons: list[str]) -> list[str]:
        """
        Encode a whole page of item ``data`` JSONs on write, the write-side
        mirror of :meth:`_decode_item_data_batch`. Returns one encoded value per
        input, in order.

        The default fans out to per-item :meth:`_encode_item_data`, so a store
        that overrides only the per-item hook is unaffected. A subclass whose
        encode carries a per-call cost (e.g. one encrypt RPC) should override
        *this* method to transform every item in a single call instead of one
        per item — :meth:`append` invokes it once for the whole batch.
        """
        return [self._encode_item_data(data_json) for data_json in data_jsons]

    def _decode_item_data_batch(self, stored: list[str]) -> list[str]:
        """
        Inverse of :meth:`_encode_item_data` for a whole page of rows, applied
        when reading. Returns one decoded ``data`` JSON per input, in order.

        The default returns the values unchanged (the column is plaintext). A
        subclass that encoded the column on write reverses it here; overriding
        the *batch* — rather than a per-row hook — lets it decode the page in a
        single pass (e.g. one bulk decrypt call) instead of once per row.
        """
        return stored

    def _item_search_text(self, item: NewConversationItem) -> str | None:
        """
        Plain-text extraction of *item* persisted in ``search_text`` and indexed
        for full-text search by :meth:`append`.

        The default extracts the searchable text as before. A subclass whose
        schema omits ``search_text`` (e.g. because ``data`` is stored opaquely
        and cannot be searched in SQL) returns ``None`` to skip persisting the
        column and its FTS row entirely.
        """
        return strip_nul_bytes(extract_search_text(item))

    def append(
        self,
        conversation_id: str,
        items: list[NewConversationItem],
        *,
        delivery_claim: DeliveryClaim | None = None,
        label_change: LabelChange | None = None,
        startup_failure_claim: str | None = None,
    ) -> list[ConversationItem]:
        """
        Append items to a conversation.

        Assigns a globally unique ID, timestamp, and incrementing
        position to each item. Also inserts FTS records for
        searchability.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param items: List of :class:`NewConversationItem` objects
            to persist.
        :returns: The persisted :class:`ConversationItem` list
            with store-assigned IDs and timestamps.
        """
        if delivery_claim is not None and (
            len(items) != 1 or items[0].stable_id != delivery_claim.completed
        ):
            raise ValueError("A delivery claim requires its single stable input")
        if label_change is not None and (
            len(items) != 1
            or not items[0].stable_id
            or items[0].response_id != PENDING_INPUT_RESPONSE_ID
        ):
            raise ValueError("A label change requires one stable pending input")
        now = now_epoch()

        # Encode every item payload up front, in one batch, BEFORE opening the
        # write transaction. The transform depends only on item data, not on any
        # row we lock, so a subclass whose encode is a per-call RPC (encrypt)
        # issues one call for the page and never holds the conversation's
        # FOR UPDATE lock while it round-trips. strip_nul_bytes runs here so a
        # Postgres text column never sees a NUL (tool output can embed one, e.g.
        # reading a binary file), which would abort the whole INSERT.
        recovery_candidates: dict[int, NewConversationItem] = {}
        factory_inputs = [
            (item, delivery_fingerprint(item))
            for item in items
            if item.stable_id is not None
            and item.response_id == PENDING_INPUT_RESPONSE_ID
            and isinstance(item.data, MessageData)
            and item.data.startup_options is not None
            and item.data.startup_options.factory_delivery
        ]
        input_candidates: set[int] = set()
        interruption_notices: set[int] = set()
        for index, item in enumerate(items):
            if (
                isinstance(item.data, MessageData)
                and item.data.role == "user"
                and (not item.data.is_meta or item.data.user_authored)
            ) or (isinstance(item.data, SlashCommandData) and item.data.kind == "skill"):
                input_candidates.add(index)
            if isinstance(item.data, MessageData) and not item.data.user_authored:
                from omnigent.inner.executor import is_interruption_marker

                if is_interruption_marker({"role": item.data.role, "content": item.data.content}):
                    interruption_notices.add(index)
            if (
                isinstance(item.data, MessageData)
                and item.data.role == "user"
                and not item.data.is_meta
                and not item.data.user_authored
                and len(item.data.content) == 1
                and item.data.content[0].get("type") == "input_text"
                and isinstance(text := item.data.content[0].get("text"), str)
                and text.startswith(f"{RECOVERY_NOTICE}\n")
                and text[len(RECOVERY_NOTICE) :].strip()
            ):
                recovery_candidates[index] = item.model_copy(
                    update={"data": item.data.model_copy(update={"is_meta": True})}
                )
        # Native echoes omit the submitted input ID. Prepare both forms so the
        # locked recovery claim can decide without an encryption RPC under lock.
        raw_jsons = [
            strip_nul_bytes(json.dumps(item.data.model_dump(exclude_none=True)))
            for item in [*items, *recovery_candidates.values()]
        ]
        encoded_data = self._encode_item_data_batch(raw_jsons)
        recovery_encoded = dict(zip(recovery_candidates, encoded_data[len(items) :], strict=True))
        workspace_id = current_workspace_id()
        # Precompute per-item row values (sans position) BEFORE the write
        # transaction so a CockroachDB 40001 replay reuses the same generated
        # ids: a retry must be indistinguishable from the first attempt. A
        # stable id doubles as the row id so an idempotent re-post targets the
        # same primary key (see the dedup probe inside ``write``).
        prepared_rows: list[tuple[NewConversationItem, dict[str, object], str | None]] = []
        for item, data in zip(items, encoded_data[: len(items)], strict=True):
            search = self._item_search_text(item)
            if item.response_id == PENDING_INPUT_RESPONSE_ID and search is not None:
                search = ""
            item_id = item.stable_id or generate_item_id(item.type)
            values: dict[str, object] = {
                "workspace_id": workspace_id,
                "id": item_id,
                "conversation_id": conversation_id,
                "response_id": item.response_id,
                "created_at": now,
                "status": encode_item_status(item.status),
                "type": encode_item_type(item.type),
                "data": data,
                "created_by": item.created_by,
            }
            # A backend may omit search_text (see _item_search_text): when it
            # returns None we drop the column so a schema without it still
            # works, and skip its FTS row. The hook is all-or-nothing per
            # store, so the key set stays uniform across the executemany.
            if search is not None:
                values["search_text"] = search
            prepared_rows.append((item, values, search))

        stored_limit = MAX_PENDING_INPUTS
        delivery_enabled = self.saved_message_delivery_enabled
        count_waiting = (
            any(item.response_id == PENDING_INPUT_RESPONSE_ID for item in items)
            and delivery_enabled is not None
            and delivery_enabled()
        )
        # Only agent output latches scheduled-run activity or ends a run interruption,
        # so other appends skip these labels; output racing a run's start predates
        # its prompt, so the snapshot read need not see that run's label.
        activity_label_keys = (
            _AGENT_OUTPUT_LABEL_KEYS if any(_is_agent_output(item) for item in items) else ()
        )

        def write(session: Session) -> list[ConversationItem]:
            # Built fresh on every attempt: a CockroachDB 40001 replay must
            # re-run the dedup probe against a fresh snapshot and rebuild the
            # result list rather than appending to a previous attempt's.
            persisted: list[ConversationItem] = []
            # Lock the conversation row to serialize position writes, loading
            # the row and scheduled-run labels used below in the same read.
            conv_row, scheduled_run_labels = self._lock_and_load_conversation(
                session,
                conversation_id,
                activity_label_keys,
                allow_key_share=startup_failure_claim is not None and self._supports_no_key_update,
            )
            if startup_failure_claim is not None:
                if conv_row is None:
                    return []
                current = _fetch_labels(
                    session,
                    conversation_id,
                    keys=(STARTUP_LABEL, STARTUP_SETTLED_BY_LABEL),
                    for_update=True,
                )
                if (
                    current.get(STARTUP_LABEL) != "failed"
                    or current.get(STARTUP_SETTLED_BY_LABEL, "") != startup_failure_claim
                ):
                    return []

            # Idempotent-append probe: rows already stored under a stable id are
            # those items' result. Each id is a bind parameter, so probe in bounded
            # batches; the lock just taken serializes concurrent retries.
            bounded = bounded_store_reads_enabled()
            stable_ids = list(
                dict.fromkeys(item.stable_id for item in items if item.stable_id is not None)
            )
            deduped_by_id: dict[str, ConversationItem] = {}
            if stable_ids:
                replaced_ids = {
                    item.replaces_pending_id
                    for item in items
                    if item.replaces_pending_id is not None
                }
                if bounded:
                    existing_rows = _latest_eligible_stored_items_by_id(
                        session,
                        conversation_id,
                        stable_ids,
                        excluded_pending_ids=replaced_ids,
                    )
                else:
                    existing_rows = []
                    for start in range(0, len(stable_ids), _APPEND_STABLE_ID_PROBE_BATCH):
                        batch = stable_ids[start : start + _APPEND_STABLE_ID_PROBE_BATCH]
                        existing_rows.extend(
                            session.execute(
                                select(SqlConversationItem).where(
                                    SqlConversationItem.workspace_id == current_workspace_id(),
                                    SqlConversationItem.conversation_id == conversation_id,
                                    SqlConversationItem.id.in_(batch),
                                )
                            )
                            .scalars()
                            .all()
                        )
                    existing_rows = [
                        row
                        for row in existing_rows
                        if not (
                            row.id in replaced_ids and row.response_id == PENDING_INPUT_RESPONSE_ID
                        )
                    ]
                decoded = self._decode_item_data_batch([row.data for row in existing_rows])
                deduped_by_id.update(
                    {
                        row.id: _to_item(row, data).model_copy(update={"deduplicated": True})
                        for row, data in zip(existing_rows, decoded, strict=True)
                    }
                )
                reserved_here: set[str] = set()
                for item, fingerprint in factory_inputs:
                    assert item.stable_id is not None
                    existing = deduped_by_id.get(item.stable_id)
                    key = receipt_bucket(item.stable_id)
                    label = session.get(SqlConversationLabel, (workspace_id, conversation_id, key))
                    try:
                        value, saved_at = reserve_receipt(
                            label.value if label else None,
                            item.stable_id,
                            fingerprint,
                            now,
                            LABEL_VALUE_MAX_LEN,
                        )
                    except FactoryDeliveryDeferred:
                        if existing is None:
                            raise
                        if not delivery_matches(existing, item):
                            raise FactoryDeliveryCollision() from None
                        continue
                    if (
                        saved_at is None
                        and existing is not None
                        and not delivery_matches(existing, item)
                    ):
                        raise FactoryDeliveryCollision()
                    if saved_at is not None and item.stable_id not in reserved_here:
                        deduped_by_id[item.stable_id] = existing or ConversationItem(
                            id=item.stable_id,
                            type=item.type,
                            status="completed",
                            response_id=item.response_id,
                            created_at=saved_at,
                            data=item.data,
                            created_by=item.created_by,
                            deduplicated=True,
                        )
                    elif label is None:
                        reserved_here.add(item.stable_id)
                        session.add(
                            SqlConversationLabel(
                                workspace_id=workspace_id,
                                conversation_id=conversation_id,
                                key=key,
                                value=value,
                                updated_at=now,
                            )
                        )
                    elif saved_at is None:
                        reserved_here.add(item.stable_id)
                        label.value, label.updated_at = value, now
                if label_change is not None and items[0].stable_id not in deduped_by_id:
                    self._apply_label_change(session, conversation_id, label_change)

            all_saved = all(item.stable_id in deduped_by_id for item in items)
            if delivery_claim is not None and (not all_saved or not factory_inputs):
                # Lock order: destination conversation, then per-conversation claim label.
                # Re-pinning locks only the label; it never locks the destination.
                changed = cast(
                    "CursorResult[Any]",
                    session.execute(
                        update(SqlConversationLabel)
                        .where(
                            SqlConversationLabel.workspace_id == current_workspace_id(),
                            SqlConversationLabel.conversation_id == delivery_claim.conversation_id,
                            SqlConversationLabel.key == delivery_claim.label_key,
                            SqlConversationLabel.value == delivery_claim.expected,
                        )
                        .values(
                            value=(
                                delivery_claim.completed
                                if delivery_claim.complete
                                else delivery_claim.expected
                            ),
                            updated_at=now_epoch(),
                        )
                    ),
                )
                if changed.rowcount == 0:
                    raise OmnigentError("Delivery claim changed", code=ErrorCode.CONFLICT)

            if all_saved:
                # Factory evidence acknowledges a retry even after its claim changes.
                return [
                    deduped_by_id[item.stable_id] for item in items if item.stable_id is not None
                ]

            has_new_input = any(
                index in input_candidates and item.stable_id not in deduped_by_id
                for index, item in enumerate(items)
            )
            recovery = _read_session_recovery(session, conversation_id) if has_new_input else None
            append_rows = []
            seen_stable_ids: set[str] = set(deduped_by_id)
            for index, (item, prepared, search) in enumerate(prepared_rows):
                if item.stable_id is None or item.stable_id not in seen_stable_ids:
                    if (
                        recovery is not None
                        and recovery.phase in {"dispatching", "submitted", "failed", "stopped"}
                        and recovery.attempt_id
                        and index in recovery_candidates
                    ):
                        item = recovery_candidates[index]
                        prepared = {**prepared, "data": recovery_encoded[index]}
                    elif (
                        recovery is not None
                        and index in input_candidates
                        and index not in interruption_notices
                        and (
                            not isinstance(item.data, MessageData)
                            or item.data.user_authored
                            or item.response_id != recovery.response_id
                        )
                    ):
                        # A native turn's delayed input echo must retain its lifecycle fence.
                        recovery = (
                            SessionRecovery(
                                recovery.host_id,
                                recovery.runner_id,
                                recovery.interrupted_at,
                                phase="active",
                                response_id=item.response_id,
                            )
                            if isinstance(item.data, MessageData)
                            and not item.data.user_authored
                            and item.response_id == recovery.next_response_id
                            else None
                        )
                        _write_session_recovery(session, conversation_id, recovery)
                    if item.stable_id is not None:
                        seen_stable_ids.add(item.stable_id)
                append_rows.append((item, prepared, search))

            replacements: dict[str, tuple[int, int]] = {}
            for item, prepared, _ in prepared_rows:
                if item.replaces_pending_id is None or item.stable_id in deduped_by_id:
                    continue
                row = session.execute(
                    select(
                        SqlConversationItem.id,
                        SqlConversationItem.position,
                        SqlConversationItem.created_at,
                    )
                    .where(
                        SqlConversationItem.workspace_id == workspace_id,
                        SqlConversationItem.conversation_id == conversation_id,
                        SqlConversationItem.id == item.replaces_pending_id,
                        SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
                    )
                    .limit(1)
                ).first()
                if row is not None:
                    replacements[cast(str, prepared["id"])] = (row.position, row.created_at)
                    session.execute(
                        delete(SqlConversationItem).where(
                            SqlConversationItem.workspace_id == workspace_id,
                            SqlConversationItem.conversation_id == conversation_id,
                            SqlConversationItem.id == row.id,
                            SqlConversationItem.created_at == row.created_at,
                        )
                    )

            new_pending = {}
            seen_stable_ids = set(deduped_by_id)
            for item, values, _ in append_rows:
                if item.stable_id is not None:
                    if item.stable_id in seen_stable_ids:
                        continue
                    seen_stable_ids.add(item.stable_id)
                if item.response_id == PENDING_INPUT_RESPONSE_ID:
                    new_pending[cast(str, values["id"])] = item.status
            if new_pending:
                stored = session.scalar(
                    select(func.count()).select_from(
                        select(SqlConversationItem.id)
                        .where(
                            SqlConversationItem.workspace_id == workspace_id,
                            SqlConversationItem.conversation_id == conversation_id,
                            SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
                        )
                        .limit(stored_limit)
                        .subquery()
                    )
                )
                if (stored or 0) + len(new_pending) > stored_limit:
                    raise OmnigentError(
                        "Undelivered messages are piling up. Resend them or start a new session.",
                        code=ErrorCode.CONFLICT,
                    )
                if count_waiting:
                    startup = session.get(
                        SqlConversationLabel, (workspace_id, conversation_id, STARTUP_LABEL)
                    )
                    startup_state = startup.value if startup is not None else None
                    queued = _count_waiting_inputs(session, conversation_id, startup_state)
                    new_waiting = sum(
                        pending_input_is_waiting(status, startup_state)
                        for status in new_pending.values()
                    )
                    if queued + new_waiting > MAX_PENDING_INPUTS:
                        raise OmnigentError(
                            "Too many messages waiting for startup", code=ErrorCode.CONFLICT
                        )

            has_new_conversation_activity = any(
                item.type != "resource_event"
                and (item.stable_id is None or item.stable_id not in deduped_by_id)
                for item in items
            )
            if conv_row is not None and has_new_conversation_activity:
                conv_row.updated_at = now

            # Allocate item positions from the conversation's maintained
            # next_position counter instead of running a MAX(position) aggregate
            # on every append. Reading + advancing the counter under
            # _lock_conversation keeps allocation O(1), drops a query per write,
            # and stays collision-free. The aggregate is an index lookup on this
            # schema (ix_conversation_items_conversation_id_position), but a
            # maintained counter avoids the per-append round-trip regardless and
            # scales to backends where that same allocation is a full scan.
            #
            # Backwards compatibility: conversations created before this counter
            # existed have next_position = NULL; fall back to a one-time
            # MAX(position) scan (coalesce to -1 so the first item gets 0), then
            # persist the counter below so every later append is scan-free.
            if conv_row is not None and conv_row.next_position is not None:
                next_pos = conv_row.next_position
            elif bounded:
                next_pos = _last_item_position(session, conversation_id) + 1
            else:
                next_pos = (
                    session.execute(
                        select(func.coalesce(func.max(SqlConversationItem.position), -1)).where(
                            SqlConversationItem.workspace_id == current_workspace_id(),
                            SqlConversationItem.conversation_id == conversation_id,
                        )
                    ).scalar_one()
                    + 1
                )

            fts_rows: list[tuple[str, str, str]] = []
            row_values: list[dict[str, object]] = []
            fresh_items: list[tuple[int, NewConversationItem]] = []
            batch_stable: dict[str, ConversationItem] = {}
            for item, prepared, search in append_rows:
                if item.stable_id is not None:
                    if item.stable_id in deduped_by_id:
                        persisted.append(deduped_by_id[item.stable_id])
                        continue
                    if item.stable_id in batch_stable:
                        # Same stable id twice in one batch: the first
                        # occurrence is this one's result too (inserting both
                        # would collide on the primary key).
                        persisted.append(
                            batch_stable[item.stable_id].model_copy(update={"deduplicated": True})
                        )
                        continue
                position = next_pos
                values = dict(prepared)
                replacement = replacements.get(cast(str, values["id"]))
                if replacement is not None:
                    position, values["created_at"] = replacement
                else:
                    next_pos += 1
                values["position"] = position
                fresh_items.append((position, item))
                item_id = cast(str, values["id"])
                if search:
                    fts_rows.append((item_id, conversation_id, search))
                row_values.append(values)
                persisted.append(
                    ConversationItem(
                        id=item_id,
                        type=item.type,
                        status=item.status,
                        response_id=item.response_id,
                        created_at=cast(int, values["created_at"]),
                        data=item.data,
                        created_by=item.created_by,
                    )
                )
                if item.stable_id is not None:
                    batch_stable[item.stable_id] = persisted[-1]
            if row_values:
                # Otherwise the ORM omits created_by on unattributed items and
                # splits the batch at each change in attribution.
                session.execute(
                    insert(SqlConversationItem),
                    row_values,
                    execution_options={"render_nulls": len(row_values) > 1},
                )
            insert_fts_bulk(session, fts_rows)
            self._fold_latest_activity_error(session, conversation_id, fresh_items, now)
            self._record_scheduled_run_activity(
                session, conversation_id, fresh_items, scheduled_run_labels, now
            )
            self._clear_run_interruption(
                session, conversation_id, fresh_items, scheduled_run_labels, now
            )

            # Persist the advanced counter so the next append reads it instead
            # of scanning; this also lazily backfills a pre-counter conversation.
            if conv_row is not None:
                conv_row.next_position = next_pos

            return persisted

        return run_write_transaction(
            self._conv_session_immediate,
            "append_conversation_items",
            write,
        )

    @staticmethod
    def _record_scheduled_run_activity(
        session: Session,
        conversation_id: str,
        fresh_items: list[tuple[int, NewConversationItem]],
        labels: Mapping[str, str],
        stamp: int,
    ) -> None:
        """Latch the session-creating run's activity independently of continuations.

        ``labels`` holds the conversation's scheduled-run labels, read under its lock.
        """
        if not any(_is_agent_output(item) for _, item in fresh_items):
            return
        run_id = labels.get(SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY) or labels.get(
            SCHEDULED_TASK_RUN_LABEL_KEY
        )
        if run_id and labels.get(SCHEDULED_TASK_ACTIVITY_LABEL_KEY) != run_id:
            _upsert_prepared_labels(
                session,
                conversation_id,
                {SCHEDULED_TASK_ACTIVITY_LABEL_KEY: run_id},
                stamp,
                skip_pre_read=True,
            )

    @staticmethod
    def _clear_run_interruption(
        session: Session,
        conversation_id: str,
        fresh_items: list[tuple[int, NewConversationItem]],
        labels: Mapping[str, str],
        stamp: int,
    ) -> None:
        """New agent output means an interrupted run continued, so its marker ends.

        ``labels`` holds the conversation's agent-output labels, read under its lock.
        """
        interrupted_at = labels.get(RUN_INTERRUPTED_AT_LABEL_KEY)
        if not interrupted_at:
            return
        if not any(_is_agent_output(item) for _, item in fresh_items):
            return
        # Clear only the marker read above; the read doesn't lock the label row,
        # so a newer interruption committed since then must survive.
        session.execute(
            update(SqlConversationLabel)
            .where(
                SqlConversationLabel.workspace_id == current_workspace_id(),
                SqlConversationLabel.conversation_id == conversation_id,
                SqlConversationLabel.key == RUN_INTERRUPTED_AT_LABEL_KEY,
                SqlConversationLabel.value == interrupted_at,
            )
            .values(value="", updated_at=stamp)
        )

    def _fold_latest_activity_error(
        self,
        session: Session,
        conversation_id: str,
        fresh_items: list[tuple[int, NewConversationItem]],
        stamp: int,
    ) -> None:
        """
        Fold newly inserted items into the latest-activity-error label.

        Runs inside the append transaction under the conversation row lock. The
        stored value is read once and rewritten only when the fold changes it.

        :param session: The append's open write session.
        :param conversation_id: The conversation being appended to.
        :param fresh_items: ``(position, item)`` for every inserted item, in order.
        :param stamp: The append's timestamp, e.g. ``1753900000``.
        """
        items = [item for _, item in fresh_items]
        if fold_activity_error(items) is None:
            return
        keys = (LATEST_ACTIVITY_ERROR_LABEL_KEY, LATEST_ACTIVITY_ERROR_RESPONSE_LABEL_KEY)
        stored = dict(
            session.execute(
                select(SqlConversationLabel.key, SqlConversationLabel.value).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id == conversation_id,
                    SqlConversationLabel.key.in_(keys),
                )
            )
            .tuples()
            .all()
        )
        previous_value = stored.get(LATEST_ACTIVITY_ERROR_LABEL_KEY)
        previous = ActivityErrorSummary(
            previous_value if previous_value in ("error", "disconnected") else "",
            stored.get(LATEST_ACTIVITY_ERROR_RESPONSE_LABEL_KEY, ""),
        )
        summary = fold_activity_error(items, previous)
        assert summary is not None
        labels = {
            LATEST_ACTIVITY_ERROR_LABEL_KEY: summary.value,
            LATEST_ACTIVITY_ERROR_RESPONSE_LABEL_KEY: summary.response_id,
        }
        changed = {key: value for key, value in labels.items() if stored.get(key) != value}
        if changed:
            _upsert_prepared_labels(session, conversation_id, changed, stamp, skip_pre_read=True)

    def delete_label(
        self,
        conversation_id: str,
        key: str,
    ) -> None:
        """
        Delete a single label key from a conversation.

        No-op if the label does not exist.

        :param conversation_id: The conversation to update.
        :param key: The label key to remove, e.g. ``"category"``.
        """
        reject_recovery_labels([key])

        _prepare_label_updates({key: ""})

        def write(session: Session) -> None:
            session.execute(
                delete(SqlConversationLabel).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id == conversation_id,
                    SqlConversationLabel.key == key,
                )
            )

        run_write_transaction(self._conv_session_immediate, "delete_label", write)

    def get_labels(self, conversation_id: str, keys: tuple[str, ...]) -> dict[str, str]:
        """Select only the named label rows. See base class for contract."""
        if not keys:
            return {}
        with self._conv_session("read_labels_by_key") as session:
            labels: dict[str, str] = {}
            for batch in batched(keys, _LABEL_KEY_BATCH_SIZE):
                labels.update(_fetch_labels(session, conversation_id, keys=batch))
            return labels

    def arm_loop(self, conversation_id: str, timer_id: str) -> str | None:
        key = LOOP_TIMER_LABEL_KEY

        def write(session: Session) -> str | None:
            self._lock_conversation(session, conversation_id)
            labels = _fetch_labels(
                session, conversation_id, keys=(key, LOOP_TIMER_SUPERSEDED_LABEL_KEY)
            )
            if LOOP_TIMER_SUPERSEDED_LABEL_KEY in labels:
                raise LoopSessionSupersededError
            _upsert_labels(session, conversation_id, {key: timer_id}, now_epoch())
            return labels.get(key)

        return run_write_transaction(self._conv_session_immediate, "arm_loop", write)

    def replace_label_if(
        self,
        conversation_id: str,
        key: str,
        *,
        expected: str | None,
        value: str | None,
    ) -> bool:
        """Change one label in a single conditional write. See base class for contract."""
        from sqlalchemy.exc import IntegrityError

        if expected is None and value is None:
            raise ValueError("replace_label_if needs an expected value or a new value")
        if value is not None:
            value = _prepare_label_updates({key: value})[key]
        else:
            _prepare_label_updates({key: ""})
        if expected is None:

            def insert_absent(session: Session) -> None:
                if key == FORWARDED_INPUT_CAP_LABEL or key.startswith(LOOP_TIMER_LABEL_PREFIX):
                    self._lock_conversation(session, conversation_id)
                session.execute(
                    insert(SqlConversationLabel).values(
                        workspace_id=current_workspace_id(),
                        conversation_id=conversation_id,
                        key=key,
                        value=value,
                        updated_at=now_epoch(),
                    )
                )

            try:
                run_write_transaction(
                    self._conv_session_immediate, "replace_label_if", insert_absent
                )
            except IntegrityError:
                # Another writer set the label first.
                return False
            return True
        match = (
            SqlConversationLabel.workspace_id == current_workspace_id(),
            SqlConversationLabel.conversation_id == conversation_id,
            SqlConversationLabel.key == key,
            SqlConversationLabel.value == expected,
        )

        def write(session: Session) -> bool:
            if key == FORWARDED_INPUT_CAP_LABEL or key.startswith(LOOP_TIMER_LABEL_PREFIX):
                self._lock_conversation(session, conversation_id)
            statement = (
                delete(SqlConversationLabel).where(*match)
                if value is None
                else update(SqlConversationLabel)
                .where(*match)
                .values(value=value, updated_at=now_epoch())
            )
            result = cast("CursorResult[Any]", session.execute(statement))
            return result.rowcount > 0

        return run_write_transaction(self._conv_session_immediate, "replace_label_if", write)

    def clear_scheduled_run_label(
        self, conversation_id: str, run_id: str, *, pending_run_finished: bool = False
    ) -> bool:
        """Clear only the observed run, recovering an abandoned pending stamp."""
        from omnigent.server.scheduled.run_reconciler import STALE_RUN_MAX_AGE_SECONDS

        def write(session: Session) -> bool:
            self._lock_conversation(session, conversation_id)
            owner_key = (current_workspace_id(), conversation_id)
            current = session.get(SqlConversationLabel, (*owner_key, SCHEDULED_TASK_RUN_LABEL_KEY))
            if current is None or current.value != run_id:
                return False
            pending = session.get(
                SqlConversationLabel,
                (*owner_key, SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX + run_id),
            )
            if (
                pending is not None
                and not pending_run_finished
                and pending.updated_at > now_epoch() - STALE_RUN_MAX_AGE_SECONDS
            ):
                return False
            session.delete(current)
            if pending is not None:
                # Older pending nodes cannot restore a label that no longer names them.
                session.delete(pending)
            return True

        return run_write_transaction(
            self._conv_session_immediate, "clear_scheduled_run_label", write
        )

    def update_scheduled_run_label(
        self,
        conversation_id: str,
        run_id: str,
        *,
        action: Literal["begin", "commit", "rollback"],
    ) -> None:
        """Splice tentative run attribution under the conversation's row lock.

        Each pending label holds two run IDs: its predecessor and successor.
        A change touches only this node, its immediate neighbors and the current
        run label, so overlapping attempts never require an unbounded scan.
        """
        if action not in ("begin", "commit", "rollback"):
            raise ValueError(f"unknown scheduled run label action: {action}")

        def write(session: Session) -> None:
            self._lock_conversation(session, conversation_id)
            owner_key = (current_workspace_id(), conversation_id)
            updates: dict[str, str] = {}
            stamp = now_epoch()

            def pending(pending_id: str | None) -> SqlConversationLabel | None:
                if not pending_id:
                    return None
                return session.get(
                    SqlConversationLabel,
                    (*owner_key, SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX + pending_id),
                )

            def link(pending_id: str, previous: str | None, following: str | None) -> None:
                value = json.dumps([previous, following], separators=(",", ":"))
                if len(value) > LABEL_VALUE_MAX_LEN:
                    raise ValueError("pending scheduled run links exceed the label size limit")
                updates[SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX + pending_id] = value

            node = pending(run_id)
            if action == "begin":
                if node is not None:
                    return
                current = session.get(
                    SqlConversationLabel, (*owner_key, SCHEDULED_TASK_RUN_LABEL_KEY)
                )
                previous = current.value if current is not None else None
                if previous == run_id:
                    return
                predecessor = pending(previous)
                if previous is not None and predecessor is not None:
                    older, _ = json.loads(predecessor.value)
                    link(previous, older, run_id)
                link(run_id, previous, None)
                updates[SCHEDULED_TASK_RUN_LABEL_KEY] = run_id
            elif node is not None:
                previous, following = json.loads(node.value)
                predecessor = pending(previous)
                if predecessor is not None:
                    older, next_id = json.loads(predecessor.value)
                    if next_id == run_id:
                        link(previous, older, following if action == "rollback" else None)
                if action == "rollback":
                    successor = pending(following)
                    if successor is not None:
                        prior_id, newer = json.loads(successor.value)
                        if prior_id == run_id:
                            link(following, previous, newer)
                    match = (
                        SqlConversationLabel.workspace_id == owner_key[0],
                        SqlConversationLabel.conversation_id == conversation_id,
                        SqlConversationLabel.key == SCHEDULED_TASK_RUN_LABEL_KEY,
                        SqlConversationLabel.value == run_id,
                    )
                    session.execute(
                        delete(SqlConversationLabel).where(*match)
                        if previous is None
                        else update(SqlConversationLabel)
                        .where(*match)
                        .values(value=previous, updated_at=stamp)
                    )
                session.delete(node)
            if updates:
                _upsert_labels(session, conversation_id, updates, stamp)

        run_write_transaction(self._conv_session_immediate, "update_scheduled_run_label", write)

    def list_conversations(
        self,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        kind: str | None = "default",
        parent_conversation_id: str | None = None,
        root_conversation_id: str | None = None,
        agent_id: str | None = None,
        agent_name: str | None = None,
        has_agent_id: bool | None = None,
        order: str = "desc",
        sort_by: str = "created_at",
        search_query: str | None = None,
        search_scope: str = "all",
        accessible_by: str | None = None,
        owned_by: str | None = None,
        shared_only: bool = False,
        include_archived: bool = False,
        archived_only: bool = False,
        project: str | None = None,
        pinned: bool = False,
        pinned_owner: str | None = None,
        title: str | None = None,
        cursor_positions: Mapping[str, SessionListCursor] | None = None,
        cursor_grants: Mapping[str, BoundedSessionOwner] | None = None,
    ) -> PagedList[Conversation]:
        """
        List conversations with cursor-based pagination.

        :param limit: Maximum number of conversations to return.
        :param after: Cursor conversation ID; return
            conversations appearing after this one in sort
            order, e.g. ``"conv_abc123"``.
        :param before: Cursor conversation ID; return
            conversations appearing before this one in sort
            order.
        :param kind: Filter to conversations of this kind.
        :param parent_conversation_id: Phase 4 — when set, only
            return conversations whose parent matches. ``None``
            disables the filter.
        :param agent_id: When set, only return conversations
            that have at least one task whose ``agent_id``
            matches. Implemented as an EXISTS subquery on
            ``tasks`` so the resulting rows stay distinct (no
            JOIN duplication). ``None`` disables the filter.
        :param agent_name: When set, only return conversations
            whose bound ``conversations.agent_id`` points at an
            agent row with this name. Unlike ``agent_id``, this
            intentionally matches session-scoped agents that share
            a user-authored name. ``None`` disables the filter.
        :param has_agent_id: When ``True``, only return
            conversations whose ``agent_id`` column is not
            ``None``. Powers ``GET /v1/sessions`` — sessions
            always have an agent binding. ``None`` disables.
        :param order: Sort direction, ``"desc"`` or ``"asc"``.
        :param sort_by: Column to sort on, ``"created_at"``,
            ``"updated_at"``, or ``"id"``.
        :param search_query: Case-insensitive substring filter on
            the session title OR conversation item content.
            ``None`` or empty string disables the filter;
            otherwise matches conversations where
            ``LOWER(title) LIKE %query%`` or any
            ``conversation_items.search_text`` contains the
            query. Implemented with the SQL ``LIKE`` operator
            (no FTS) so it works against both SQLite and
            Postgres without extra extensions.
        :param search_scope: Which matches ``search_query`` returns:
            ``"all"`` (title or content), ``"title"`` (title matches
            only), or ``"content"`` (content matches whose title does
            not match), so the two groups never overlap. Ignored when
            ``search_query`` is empty.
        :param include_archived: When ``False`` (default), exclude
            rows where ``archived`` is true. When ``True``, include
            archived rows alongside non-archived ones.
        :param project: Filter by the owner's project name through ``project_id``.
            ``""`` returns sessions with no project id (unfiled); ``None``
            disables the filter. Pass ``owned_by`` for owner-scoped resolution.
        :param pinned: When ``True``, restrict to sessions ``pinned_owner`` has
            pinned (their per-user ``omnigent.pinned.<user>`` label — the
            sidebar's Pinned section). ``False`` (default) disables the filter.
            Lets the client enumerate its pinned sessions independent of the
            loaded pagination window.
        :param pinned_owner: The user whose pins ``pinned=True`` filters to.
            ``None`` → the single-user ``local`` sentinel.
        :param owned_by: When set, restrict to sessions the user owns
            (an ``owner``-level grant) — stricter than ``accessible_by``,
            which also matches sessions merely shared with them. Powers
            the per-project folder fetch. ``None`` disables the filter.
        :param shared_only: When ``True``, restrict to sessions the user
            can access but does NOT own — i.e. sessions shared with them
            by another user. Requires ``accessible_by`` to be set.
            ``False`` (default) disables the filter.
        :returns: A :class:`PagedList` of :class:`Conversation`
            objects.
        :raises ValueError: If ``search_scope`` is not a known scope.
        :raises StaleCursorError: If a cursor names a vanished conversation,
            or one that ``accessible_by``/``owned_by`` has no grant on.
        """
        from omnigent.server.auth import LEVEL_OWNER

        sort_col = self._resolve_sort_column(sort_by)
        is_desc = order == "desc"
        sort_fn = desc if is_desc else asc

        # ``kind`` is fully determined by ``parent_conversation_id`` nullness — a
        # child always has a parent, a top-level session never does — so the kind
        # filter is expressed directly on the AP ``conversations`` table below
        # instead of prefetching the metadata ``kind`` column across the pool.
        kind_requires_parent: bool | None = None
        if kind == "sub_agent":
            kind_requires_parent = True
        elif kind == "default":
            kind_requires_parent = False

        # kind and archived both live on the AP ``conversations`` table now
        # (kind derived from parent-nullness, archived a real column), so they
        # are filtered directly on the AP query below. The only filters that
        # still require Omnigent-side data are the permission scopes.
        # shared_only (accessible − owned) is a permission scope too.
        needs_meta_filter = (accessible_by is not None) or (owned_by is not None) or shared_only
        if shared_only and accessible_by is None:
            raise ValueError("shared_only=True requires accessible_by to be set")
        if search_scope not in _SEARCH_SCOPES:
            raise ValueError(f"invalid search_scope: {search_scope!r}")

        # ACL strategy. Single-DB (the AP and Omnigent tables share one bind):
        # push the permission check into the conversations query as a
        # correlated EXISTS, so LIMIT bounds the work and no ids round-trip
        # through Python — the prefetch otherwise costs O(all-accessible) per
        # request (ids out, ids back in as an IN clause, two UUID conversions
        # each). Split-DB: a cross-DB EXISTS is impossible, so keep the
        # prefetch fallback.
        acl_pushdown = needs_meta_filter and self._conv_engine is self._engine

        # Callers that can resolve private cursors validate before split-DB prefetch.
        cursor_viewer = accessible_by if accessible_by is not None else owned_by
        if cursor_viewer is not None and cursor_positions is not None:
            for cursor_id in (after, before):
                if cursor_id:
                    self._require_cursor_grant(
                        cursor_id, cursor_viewer, snapshot=(cursor_grants or {}).get(cursor_id)
                    )

        qualifying_ids: list[str] | None = None
        if needs_meta_filter and not acl_pushdown:
            # Pre-fetch permission-qualifying IDs from the Omnigent DB
            # (session_permissions), then filter the AP query. accessible_by and
            # owned_by are intersected (both applied) to match the prior
            # behaviour.
            with self._session("list_conversations") as meta_sess:
                accessible_set: set[str] | None = None
                owned_set: set[str] | None = None
                if accessible_by is not None or shared_only:
                    acl_user = accessible_by
                    accessible_set = set(
                        meta_sess.execute(
                            select(SqlSessionPermission.conversation_id).where(
                                SqlSessionPermission.workspace_id == current_workspace_id(),
                                SqlSessionPermission.user_id == acl_user,
                            )
                        ).scalars()
                    )
                if owned_by is not None or shared_only:
                    # shared_only needs the owned set to subtract from the
                    # accessible set; use accessible_by as the user anchor when
                    # owned_by isn't explicitly set (they refer to the same user).
                    owner_user = owned_by if owned_by is not None else accessible_by
                    owned_set = set(
                        meta_sess.execute(
                            select(SqlSessionPermission.conversation_id).where(
                                SqlSessionPermission.workspace_id == current_workspace_id(),
                                SqlSessionPermission.user_id == owner_user,
                                SqlSessionPermission.level == LEVEL_OWNER,
                            )
                        ).scalars()
                    )
                if shared_only:
                    # shared_only = accessible but NOT owned
                    qualifying_ids = list((accessible_set or set()) - (owned_set or set()))
                elif accessible_set is not None and owned_set is not None:
                    qualifying_ids = list(accessible_set & owned_set)
                else:
                    qualifying_ids = list(
                        accessible_set if accessible_set is not None else owned_set or set()
                    )

        # Preserve raw cursor validation after the split-DB prefetch.
        if cursor_viewer is not None and cursor_positions is None:
            for cursor_id in (after, before):
                if cursor_id:
                    self._require_cursor_grant(cursor_id, cursor_viewer)

        # Split databases can't join to agents. Resolve the IDs before opening
        # the conversation session so the lookups don't overlap.
        agent_ids_for_name: Sequence[str] | None = None
        if agent_name is not None and self._conv_engine is not self._engine:
            with self._session("list_conversations") as agent_sess:
                agent_ids_for_name = agent_sess.scalars(
                    select(SqlAgent.id).where(
                        SqlAgent.workspace_id == current_workspace_id(),
                        SqlAgent.name == agent_name,
                    )
                ).all()

        with self._conv_session("list_conversations") as session:
            # Bound the content-search scan server-side (Postgres only), the only
            # bound a client disconnect can't skip; see _SEARCH_STATEMENT_TIMEOUT_MS.
            # SET LOCAL ends with the transaction (a shared_read_scope commit), not later.
            is_postgres = session.bind is not None and is_postgresql_family(
                session.bind.dialect.name
            )
            if search_query and is_postgres:
                # Postgres SET does not accept a bind parameter, so the value is
                # inlined. Safe from injection: it is an int module constant, not
                # caller input — coerced through int() to keep it that way.
                session.execute(
                    text(f"SET LOCAL statement_timeout = {int(_SEARCH_STATEMENT_TIMEOUT_MS)}")
                )

            stmt = select(*_row_columns(SqlConversation)).where(
                SqlConversation.workspace_id == current_workspace_id()
            )

            if qualifying_ids is not None:
                stmt = stmt.where(SqlConversation.id.in_(qualifying_ids))

            if acl_pushdown:
                # Correlated on both PK members so Postgres can drive the
                # semi-join off pk_session_permissions
                # (workspace_id, user_id, conversation_id). accessible_by and
                # owned_by are intersected (both applied), matching the
                # prefetch path.
                if accessible_by is not None:
                    access_query = select(SqlSessionPermission.conversation_id).where(
                        SqlSessionPermission.workspace_id == SqlConversation.workspace_id,
                        SqlSessionPermission.conversation_id == SqlConversation.id,
                        SqlSessionPermission.user_id == accessible_by,
                    )
                    # A user's grant is unique per session, so access and
                    # ownership can use the same primary-key probe.
                    if owned_by is None or owned_by == accessible_by:
                        if shared_only:
                            access_query = access_query.where(
                                SqlSessionPermission.level != LEVEL_OWNER
                            )
                        elif owned_by is not None:
                            access_query = access_query.where(
                                SqlSessionPermission.level == LEVEL_OWNER
                            )
                    stmt = stmt.where(access_query.exists())
                if shared_only:
                    owner_user = owned_by if owned_by is not None else accessible_by
                    if owner_user != accessible_by:
                        stmt = stmt.where(
                            ~select(SqlSessionPermission.conversation_id)
                            .where(
                                SqlSessionPermission.workspace_id == SqlConversation.workspace_id,
                                SqlSessionPermission.conversation_id == SqlConversation.id,
                                SqlSessionPermission.user_id == owner_user,
                                SqlSessionPermission.level == LEVEL_OWNER,
                            )
                            .exists()
                        )
                elif owned_by is not None and owned_by != accessible_by:
                    stmt = stmt.where(
                        select(SqlSessionPermission.conversation_id)
                        .where(
                            SqlSessionPermission.workspace_id == SqlConversation.workspace_id,
                            SqlSessionPermission.conversation_id == SqlConversation.id,
                            SqlSessionPermission.user_id == owned_by,
                            SqlSessionPermission.level == LEVEL_OWNER,
                        )
                        .exists()
                    )

            # Kind filter as parent-nullness (see above): sub_agent ⇔ parent set.
            if kind_requires_parent is True:
                stmt = stmt.where(SqlConversation.parent_conversation_id.is_not(None))
            elif kind_requires_parent is False:
                stmt = stmt.where(SqlConversation.parent_conversation_id.is_(None))

            # archived lives on the AP conversations table, so exclude it inline
            # (no metadata prefetch, no post-fetch filtering).
            if archived_only:
                stmt = stmt.where(SqlConversation.archived.is_(True))
            elif not include_archived:
                # MySQL needs equality, not IS FALSE, to walk the archived/updated index in order.
                stmt = stmt.where(SqlConversation.archived == false())

            if parent_conversation_id is not None:
                stmt = stmt.where(
                    SqlConversation.parent_conversation_id == parent_conversation_id,
                )
            if root_conversation_id is not None:
                stmt = stmt.where(
                    SqlConversation.root_conversation_id == root_conversation_id,
                )
            if has_agent_id is True:
                stmt = stmt.where(SqlConversation.agent_id.is_not(None))
            if agent_ids_for_name is not None:
                stmt = stmt.where(SqlConversation.agent_id.in_(agent_ids_for_name))
            elif agent_name is not None:
                # Session-scoped copies can share a name. Match the bound agent by its
                # primary key so copies never multiply the sessions on a page.
                stmt = stmt.join_from(
                    SqlConversation,
                    SqlAgent,
                    and_(
                        SqlAgent.workspace_id == SqlConversation.workspace_id,
                        SqlAgent.id == SqlConversation.agent_id,
                    ),
                ).where(SqlAgent.name == agent_name)
            if agent_id is not None:
                # Conversations without an agent binding (legacy rows) correctly
                # return no results: their agent_id column is NULL.
                stmt = stmt.where(SqlConversation.agent_id == agent_id)
            if title is not None:
                stmt = stmt.where(SqlConversation.title == title)
            if search_query:
                pattern = _like_contains_pattern(search_query)
                title_match = func.lower(SqlConversation.title).like(pattern, escape=_LIKE_ESCAPE)
                # Correlated EXISTS rather than ``id IN (SELECT ...)``: the IN
                # form is uncorrelated, so the match set is built for the WHOLE
                # workspace before the outer query discards every row the caller
                # cannot see. Correlating on conversation_id keeps each probe on
                # the (workspace_id, conversation_id) index and lets it stop at
                # the first matching item per conversation.
                # ``ILIKE`` on the raw column, NOT ``lower(search_text) LIKE``:
                # the latter matches the ``lower(search_text)`` pg_trgm index
                # expression, and the planner then prefers that index — scanning
                # every item in the workspace out of a multi-GB index that does
                # not fit in shared_buffers. ILIKE is the same case-insensitive
                # match but cannot use that index, so the probe stays on the
                # (workspace_id, conversation_id) btree above. Do not "simplify"
                # this back to lower(...) LIKE; see the covering test.
                content_match = (
                    select(SqlConversationItem.conversation_id)
                    .where(
                        SqlConversationItem.workspace_id == current_workspace_id(),
                        SqlConversationItem.conversation_id == SqlConversation.id,
                        SqlConversationItem.search_text.ilike(pattern, escape=_LIKE_ESCAPE),
                    )
                    .exists()
                )
                if search_scope == "title":
                    stmt = stmt.where(title_match)
                elif search_scope == "content":
                    stmt = stmt.where(~title_match, content_match)
                else:
                    stmt = stmt.where(or_(title_match, content_match))
            if project is not None:
                if project == "":
                    # Unfiled: probe each candidate's keys instead of building
                    # exclusion lists for every filed session in the workspace.
                    first_class_stmt = select(SqlConversationMetadata.id).where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.project_id.is_not(None),
                    )
                    if self._conv_engine is self._engine:
                        filed: ColumnElement[bool] = first_class_stmt.where(
                            SqlConversationMetadata.id == SqlConversation.id
                        ).exists()
                    else:
                        # Split-DB: metadata lives elsewhere, so prefetch the ids.
                        # Bound to qualifying_ids (when permission-scoped) so the
                        # NOT IN list stays capped to the caller's own sessions.
                        if qualifying_ids is not None:
                            first_class_stmt = first_class_stmt.where(
                                SqlConversationMetadata.id.in_(qualifying_ids)
                            )
                        with self._session("list_conversations") as meta_sess:
                            filed_ids = list(meta_sess.execute(first_class_stmt).scalars())
                        filed = SqlConversation.id.in_(filed_ids)
                    stmt = stmt.where(~filed)
                else:
                    # Resolve the owner's project name to its member ids.
                    member_stmt = (
                        select(SqlConversationMetadata.id)
                        .join(
                            SqlProject,
                            SqlConversationMetadata.project_id == SqlProject.id,
                        )
                        .where(
                            SqlConversationMetadata.workspace_id == current_workspace_id(),
                            SqlProject.workspace_id == current_workspace_id(),
                            SqlProject.user_id == owned_by,
                            SqlProject.name == project,
                        )
                    )
                    if self._conv_engine is self._engine:
                        # Single-DB: metadata + projects are colocated with
                        # conversations, so use the SELECT as an IN subquery — no
                        # need to pull member ids into Python.
                        member_match: Any = member_stmt
                    else:
                        # Split-DB: resolve member ids first, bounded to
                        # qualifying_ids (when permission-scoped) so the IN list
                        # stays capped to the caller's own sessions.
                        if qualifying_ids is not None:
                            member_stmt = member_stmt.where(
                                SqlConversationMetadata.id.in_(qualifying_ids)
                            )
                        with self._session("list_conversations") as meta_sess:
                            member_match = list(meta_sess.execute(member_stmt).scalars())
                    stmt = stmt.where(SqlConversation.id.in_(member_match))
            if pinned:
                # Restrict to sessions the caller has pinned. Pins are per-user,
                # so match the caller's own key (``omnigent.pinned.<user>``), not
                # a shared key — otherwise one user's pin would surface for every
                # user with access. The row exists only while pinned (unpin
                # deletes it), so key presence alone is the filter; the value is
                # the pin timestamp, not a flag. Colocated on the AP DB, so an
                # inline IN-subquery is enough (no cross-DB prefetch).
                stmt = stmt.where(
                    SqlConversation.id.in_(
                        select(SqlConversationLabel.conversation_id).where(
                            SqlConversationLabel.workspace_id == current_workspace_id(),
                            SqlConversationLabel.key.in_(
                                [
                                    pinned_label_key(pinned_owner),
                                    family_pinned_label_key(pinned_owner),
                                ]
                            ),
                        )
                    )
                )
            if after:
                stmt = self._apply_cursor(
                    session,
                    stmt,
                    after,
                    sort_col,
                    is_desc,
                    tiebreaker_col=self._tiebreaker_col,
                    forward=True,
                    cursor_position=(cursor_positions or {}).get(after),
                )
            if before:
                stmt = self._apply_cursor(
                    session,
                    stmt,
                    before,
                    sort_col,
                    is_desc,
                    tiebreaker_col=self._tiebreaker_col,
                    forward=False,
                    cursor_position=(cursor_positions or {}).get(before),
                )
            stmt = stmt.order_by(
                sort_fn(sort_col),
                sort_fn(self._tiebreaker_col),  # insertion-order tiebreaker for timestamp ties
            ).limit(limit + 1)
            rows = list(session.execute(stmt).all())
            has_more = len(rows) > limit
            if has_more:
                rows = rows[:limit]
            row_ids = [r.id for r in rows]
            # Fetch labels for all returned conversations in a single IN-clause
            # query so the list-path is O(1) queries regardless of page size.
            # The agent binding + overrides ride on each conversation row.
            labels_by_conv = _fetch_labels_bulk(session, row_ids)
            # On a content search, fetch a preview excerpt of the matching
            # chat text so the UI can show *where* each session matched (the
            # match is often invisible in the title). Title-only matches keep
            # search_snippet=None — the title already shows the hit. Items
            # are AP-side, so this must run inside the conv session.
            snippets = (
                _fetch_search_snippets(session, row_ids, search_query)
                if search_query and search_scope != "title"
                else {}
            )
            # Build AP-only entities; metadata fetched separately below.
            ap_entities = [(r, labels_by_conv.get(r.id, {})) for r in rows]

        # Fetch metadata from Omnigent DB and merge.
        meta_by_id: dict[str, SqlConversationMetadata] = {}
        if row_ids:
            with self._session("list_conversations") as meta_sess:
                meta_rows = meta_sess.execute(
                    _SELECT_METADATA_ROWS,
                    {"workspace_id": current_workspace_id(), "conversation_ids": row_ids},
                ).all()
                meta_by_id = {m.id: cast(SqlConversationMetadata, m) for m in meta_rows}
                convs = [
                    _to_conversation(cast(SqlConversation, r), meta_by_id.get(r.id), labels)
                    for r, labels in ap_entities
                ]
        else:
            convs = []
        for conv in convs:
            conv.search_snippet = snippets.get(conv.id)
        return PagedList(
            data=convs,
            first_id=convs[0].id if convs else None,
            last_id=convs[-1].id if convs else None,
            has_more=has_more,
        )

    def _require_cursor_grant(
        self, cursor_id: str, viewer: str, *, snapshot: BoundedSessionOwner | None = None
    ) -> None:
        """
        Reject a list cursor naming a session the viewer has no grant on.

        Fails the same way as a deleted cursor, so it doesn't reveal whether
        the session exists.

        :param cursor_id: The ``after`` or ``before`` session ID.
        :param viewer: The user whose listing the cursor pages.
        :param snapshot: A bounded scan with a database-collated cursor decision.
        :raises StaleCursorError: If the viewer has no grant on the session.
        """
        if (
            snapshot is not None
            and snapshot.cursor_viewer == viewer
            and snapshot.cursor_granted is not None
        ):
            if not snapshot.cursor_granted:
                raise StaleCursorError(cursor_id)
            return
        with self._session("authorize_session_list_cursor") as meta_sess:
            granted = meta_sess.execute(
                select(SqlSessionPermission.conversation_id).where(
                    SqlSessionPermission.workspace_id == current_workspace_id(),
                    SqlSessionPermission.conversation_id == cursor_id,
                    SqlSessionPermission.user_id == viewer,
                )
            ).first()
        if granted is None:
            raise StaleCursorError(cursor_id)

    def list_spawn_tree(self, root_conversation_id: str, *, limit: int) -> PagedList[Conversation]:
        """Read one spawn tree, breaking timestamp ties by this store's tiebreaker.

        The one-level listing orders siblings by ``(created_at,
        _tiebreaker_col)`` (insertion order on SQLite, id elsewhere), so the
        tree is ordered the same way. Both reads walk the
        ``(workspace_id, root_conversation_id, id)`` index in id order, so
        *limit* bounds the rows each examines.

        :param root_conversation_id: Root of the spawn tree.
        :param limit: Maximum conversations to return.
        :returns: The tree's conversations in listing order.
        """
        page = super().list_spawn_tree(root_conversation_id, limit=limit)
        if self._conv_engine.dialect.name != "sqlite":
            return page
        with self._conv_session("list_spawn_tree") as session:
            tiebreakers: dict[str, Any] = {
                str(row[0]): row[1]
                for row in session.execute(
                    select(SqlConversation.id, self._tiebreaker_col)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.root_conversation_id == root_conversation_id,
                    )
                    .order_by(SqlConversation.id)
                    .limit(limit)
                ).all()
            }
        rows = sorted(
            page.data, key=lambda c: (c.created_at, tiebreakers.get(c.id, 0)), reverse=True
        )
        return PagedList(
            data=rows,
            first_id=rows[0].id if rows else None,
            last_id=rows[-1].id if rows else None,
            has_more=page.has_more,
        )

    # The policy-tree walk below reads the tables directly. A subclass whose own
    # reads translate ids or filter rows would get members its listing doesn't
    # return, so the walk serves only a class that sets this in its own body.
    _POLICY_TREE_WALK: ClassVar[bool] = True

    def list_spawn_tree_for_policy_page(
        self,
        root_conversation_id: str,
        *,
        full_row_ids: frozenset[str],
        limit: int,
        after: str | None = None,
    ) -> PagedList[Conversation | SpawnTreeUsage] | None:
        """Page the root index by id; usage by id; full rows only for *full_row_ids*.

        The tree listing's members: every conversation under the root in this
        workspace, archived ones and every kind included. The full-row members
        come from one :meth:`get_conversations`; the rest are three columns,
        read with the walk when conversations and metadata share a database.

        A subclass gets ``None``, so the engine keeps the full listing, until it
        sets ``_POLICY_TREE_WALK = True`` in its own class body.
        """
        if not type(self).__dict__.get("_POLICY_TREE_WALK", False):
            return None
        stored_root_id = self._conversation_storage_id(root_conversation_id)
        # Single database: the walk carries each member's usage, in one query.
        joined = self._conv_engine is self._engine
        with self._conv_session("list_spawn_tree_for_policy_page") as session:
            columns = [SqlConversation.id, SqlConversation.parent_conversation_id]
            stmt = (
                select(*columns, SqlConversationMetadata.session_usage).outerjoin(
                    SqlConversationMetadata,
                    (SqlConversationMetadata.workspace_id == SqlConversation.workspace_id)
                    & (SqlConversationMetadata.id == SqlConversation.id),
                )
                if joined
                else select(*columns)
            ).where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.root_conversation_id == stored_root_id,
            )
            if after is not None:
                stmt = stmt.where(SqlConversation.id > self._conversation_storage_id(after))
            members = session.execute(stmt.order_by(SqlConversation.id).limit(limit + 1)).all()
        has_more = len(members) > limit
        members = members[:limit]
        tree = [
            (
                self._public_conversation_id(str(row.id)),
                self._public_conversation_id(str(row.parent_conversation_id))
                if row.parent_conversation_id is not None
                else None,
                row.id,
            )
            for row in members
        ]
        usage_by_id: dict[str, str | None] = (
            {str(row.id): row.session_usage for row in members} if joined else {}
        )
        light = [stored for public, _parent, stored in tree if public not in full_row_ids]
        if light and not joined:
            with self._session("list_spawn_tree_for_policy_page") as session:
                usage_by_id = {
                    str(row.id): row.session_usage
                    for row in session.execute(
                        select(
                            SqlConversationMetadata.id, SqlConversationMetadata.session_usage
                        ).where(
                            SqlConversationMetadata.workspace_id == current_workspace_id(),
                            SqlConversationMetadata.id.in_(light),
                        )
                    ).all()
                }
        # One bulk read after the walk, so these rows are no older than the
        # listing they replace. A row recreated under another root since the
        # walk is no longer this tree's member: leave it out, so the engine
        # re-resolves the session's tree rather than summing it from this one.
        full_ids = [public for public, _parent, _stored in tree if public in full_row_ids]
        full_rows = {
            conv.id: conv
            for conv in self.get_conversations(full_ids).values()
            if conv.root_conversation_id == root_conversation_id
        }
        rows: list[Conversation | SpawnTreeUsage] = []
        for public, parent, stored in tree:
            if public in full_row_ids:
                if (full := full_rows.get(public)) is not None:
                    rows.append(full)
                continue
            usage = usage_by_id.get(str(stored))
            rows.append(
                SpawnTreeUsage(
                    id=public,
                    parent_conversation_id=parent,
                    session_usage=json.loads(usage) if usage else {},
                )
            )
        return PagedList(
            data=rows,
            first_id=tree[0][0] if tree else None,
            last_id=tree[-1][0] if tree else None,
            has_more=has_more,
        )

    def list_spawn_tree_usage_page(
        self, root_conversation_id: str, *, limit: int, after: str | None = None
    ) -> PagedList[SpawnTreeUsage] | None:
        """Read a paged usage tree without hydrating session labels."""
        if not type(self).__dict__.get("_POLICY_TREE_WALK", False):
            return None
        stored_root_id = self._conversation_storage_id(root_conversation_id)
        joined = self._conv_engine is self._engine
        with self._conv_session("list_spawn_tree_usage_page") as session:
            columns = [SqlConversation.id, SqlConversation.parent_conversation_id]
            stmt = (
                select(*columns, SqlConversationMetadata.session_usage).outerjoin(
                    SqlConversationMetadata,
                    (SqlConversationMetadata.workspace_id == SqlConversation.workspace_id)
                    & (SqlConversationMetadata.id == SqlConversation.id),
                )
                if joined
                else select(*columns)
            ).where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.root_conversation_id == stored_root_id,
            )
            if after is not None:
                stmt = stmt.where(
                    keyset_after(
                        self._conv_engine.dialect.name,
                        (SqlConversation.id,),
                        (self._conversation_storage_id(after),),
                    )
                )
                cursor = SqlConversation.__table__.alias("tree_cursor")
                cursor_exists = (
                    select(cursor.c.id)
                    .where(
                        cursor.c.workspace_id == current_workspace_id(),
                        cursor.c.id == self._conversation_storage_id(after),
                        cursor.c.root_conversation_id == stored_root_id,
                    )
                    .exists()
                )
                stmt = stmt.add_columns(cursor_exists.label("cursor_exists"))
                members = session.execute(stmt.order_by(SqlConversation.id).limit(limit + 1)).all()
                cursor_is_current = (
                    bool(members[0].cursor_exists)
                    if members
                    else bool(session.scalar(select(cursor_exists)))
                )
                if not cursor_is_current:
                    raise StaleCursorError(after)
            else:
                members = session.execute(stmt.order_by(SqlConversation.id).limit(limit + 1)).all()
        has_more = len(members) > limit
        members = members[:limit]
        usage_by_id: dict[str, str | None] = (
            {str(row.id): row.session_usage for row in members} if joined else {}
        )
        if members and not joined:
            batch_size = _USAGE_METADATA_BATCH_SIZE
            if self._engine.dialect.name == "cloudflare_d1" and bounded_store_reads_enabled():
                batch_size = min(batch_size, _D1_IDS_PER_STATEMENT)
            with self._session("list_spawn_tree_usage_page") as session:
                for member_ids in batched([row.id for row in members], batch_size):
                    for row in session.execute(
                        select(
                            SqlConversationMetadata.id, SqlConversationMetadata.session_usage
                        ).where(
                            SqlConversationMetadata.workspace_id == current_workspace_id(),
                            SqlConversationMetadata.id.in_(member_ids),
                        )
                    ).all():
                        usage_by_id[str(row.id)] = row.session_usage
        rows = [
            SpawnTreeUsage(
                id=self._public_conversation_id(str(row.id)),
                parent_conversation_id=(
                    self._public_conversation_id(str(row.parent_conversation_id))
                    if row.parent_conversation_id is not None
                    else None
                ),
                session_usage=json.loads(usage) if (usage := usage_by_id.get(str(row.id))) else {},
            )
            for row in members
        ]
        return PagedList(
            data=rows,
            first_id=rows[0].id if rows else None,
            last_id=rows[-1].id if rows else None,
            has_more=has_more,
        )

    def list_spawn_tree_usage(
        self, root_conversation_id: str, *, limit: int
    ) -> PagedList[SpawnTreeUsage]:
        """Walk the root index for ids and parents, then read usage by those ids."""
        stored_root_id = self._conversation_storage_id(root_conversation_id)
        with self._conv_session("list_spawn_tree_usage") as session:
            members = session.execute(
                select(SqlConversation.id, SqlConversation.parent_conversation_id)
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.root_conversation_id == stored_root_id,
                )
                .order_by(SqlConversation.id)
                .limit(limit + 1)
            ).all()
        has_more = len(members) > limit
        members = members[:limit]
        usage_by_id: dict[str, str | None] = {}
        if members:
            with self._session("list_spawn_tree_usage") as session:
                stmt = select(
                    SqlConversationMetadata.id, SqlConversationMetadata.session_usage
                ).where(SqlConversationMetadata.workspace_id == current_workspace_id())
                if self._engine.dialect.name == "cloudflare_d1" and bounded_store_reads_enabled():
                    for member_ids in batched(
                        [row.id for row in members],
                        _D1_IDS_PER_STATEMENT,
                    ):
                        for row in session.execute(
                            stmt.where(SqlConversationMetadata.id.in_(member_ids))
                        ).all():
                            usage_by_id[str(row.id)] = row.session_usage
                else:
                    usage_by_id = {
                        str(row.id): row.session_usage
                        for row in session.execute(
                            stmt.where(SqlConversationMetadata.id.in_([row.id for row in members]))
                        ).all()
                    }
        rows = [
            SpawnTreeUsage(
                id=self._public_conversation_id(str(row.id)),
                parent_conversation_id=(
                    self._public_conversation_id(str(row.parent_conversation_id))
                    if row.parent_conversation_id is not None
                    else None
                ),
                session_usage=json.loads(usage) if (usage := usage_by_id.get(str(row.id))) else {},
            )
            for row in members
        ]
        return PagedList(
            data=rows,
            first_id=rows[0].id if rows else None,
            last_id=rows[-1].id if rows else None,
            has_more=has_more,
        )

    @staticmethod
    def _resolve_sort_column(sort_by: str) -> QueryableAttribute[Any]:
        """
        Map a ``sort_by`` string to the corresponding
        :class:`SqlConversation` column.

        :param sort_by: ``"created_at"``, ``"updated_at"``, or ``"id"``
            (index order, for bounded reads of one spawn tree).
        :returns: The mapped column attribute.
        :raises ValueError: If ``sort_by`` is not a valid column
            name.
        """
        allowed = {
            "created_at": SqlConversation.created_at,
            "updated_at": SqlConversation.updated_at,
            "id": SqlConversation.id,
        }
        col = allowed.get(sort_by)
        if col is None:
            raise ValueError(f"invalid sort_by: {sort_by!r}")
        return col

    @staticmethod
    def _apply_cursor(
        session: Session,
        stmt: Select[Any],
        cursor_id: str,
        sort_col: QueryableAttribute[Any],
        is_desc: bool,
        tiebreaker_col: ColumnElement[Any],
        forward: bool,
        cursor_position: SessionListCursor | None = None,
    ) -> Select[Any]:
        """
        Add a cursor-based WHERE clause to the query.

        Add a ``(sort_col, tiebreaker_col)`` composite WHERE clause so
        that cursor pagination is consistent with the ORDER BY key. The
        cursor row's position is resolved here with a point lookup and
        embedded as literal bounds (a keyset cursor) rather than left as a
        correlated scalar subquery: on a row deleted between two page
        fetches the subquery yields NULL, every comparison evaluates to
        NULL, and the page reads as empty with ``has_more=False`` — silent
        truncation indistinguishable from a completed enumeration. A
        vanished cursor row now raises instead, and a delete landing after
        the lookup still pages from the resolved position.

        :param session: Open conversation-DB session used to resolve the
            cursor row's position.
        :param stmt: The current SELECT statement to augment.
        :param cursor_id: The conversation ID acting as the page cursor,
            e.g. ``"conv_abc123"``.
        :param sort_col: Primary sort column (``created_at`` or ``updated_at``).
        :param is_desc: ``True`` for descending, ``False`` for ascending.
        :param tiebreaker_col: Secondary sort column; must match the
            secondary ORDER BY column. See ``_tiebreaker_col`` in
            ``__init__`` for the SQLite/non-SQLite choice.
        :param forward: ``True`` for ``after`` cursors, ``False`` for
            ``before`` cursors.
        :param cursor_position: Ordering values already read for this request.
        :returns: The statement with the cursor WHERE clause applied.
        :raises StaleCursorError: If the cursor row no longer exists (it
            was deleted between two page fetches).
        """
        # Point lookup on the (workspace_id, id) key. For the non-SQLite id
        # tiebreaker this re-selects cursor_id; for SQLite it fetches rowid.
        # The tiebreaker is a UUID string or a SQLite rowid, bound below by column kind.
        tiebreaker_val: Any
        if cursor_position is not None and cursor_position.id == cursor_id:
            sort_val = getattr(cursor_position, sort_col.key)
            tiebreaker_val = cursor_position.tiebreaker
        else:
            cursor_row = session.execute(
                select(sort_col, tiebreaker_col).where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.id == cursor_id,
                )
            ).first()
            if cursor_row is None:
                raise StaleCursorError(cursor_id)
            sort_val, tiebreaker_val = cursor_row
        # "after" (forward=True) = further in sort direction;
        # "before" (forward=False) = opposite of sort direction.
        #
        # Emitted as a ROW-VALUES comparison — ``(sort, tiebreak) < (:ts, :id)``
        # — not the equivalent ``sort < :ts OR (sort = :ts AND tiebreak < :id)``.
        # The two are semantically identical, but PostgreSQL can only turn the
        # row-values form into an index range condition; the OR form is left as
        # a residual Filter, so a deep cursor re-reads and discards every row
        # between the index start and the cursor (cost growing with cursor
        # depth, not page size). Row values are supported by every dialect the
        # store targets (PostgreSQL, SQLite >= 3.15, MySQL).
        row = tuple_(sort_col, tiebreaker_col)
        # Bind the tiebreaker with its column's type. Inside ``tuple_`` a bare
        # Python value gets no type context, so the ``Uuid16`` decorator never
        # runs and PostgreSQL is handed a hex string against a ``bytea``
        # column ("operator does not exist: bytea < character varying"). The
        # SQLite-rowid branch is an untyped ``literal_column``, whose plain int
        # value SQLAlchemy already binds correctly.
        cursor_tiebreaker = (
            literal(tiebreaker_val, tiebreaker_col.type)
            if isinstance(tiebreaker_col, QueryableAttribute)
            else tiebreaker_val
        )
        cursor_row_values = tuple_(literal(sort_val, sort_col.type), cursor_tiebreaker)
        descending_scan = is_desc if forward else not is_desc
        if session.get_bind().dialect.name == "mysql":
            # MySQL is the reverse of PostgreSQL: it filters on the row-values form, reading
            # every row before the cursor, and seeks only when given the bounds spelled out.
            sort_bound = literal(sort_val, sort_col.type)
            if descending_scan:
                return stmt.where(
                    or_(
                        sort_col < sort_bound,
                        and_(sort_col == sort_bound, tiebreaker_col < cursor_tiebreaker),
                    )
                )
            return stmt.where(
                or_(
                    sort_col > sort_bound,
                    and_(sort_col == sort_bound, tiebreaker_col > cursor_tiebreaker),
                )
            )
        return stmt.where(row < cursor_row_values if descending_scan else row > cursor_row_values)

    def update_conversation_with_changes(
        self,
        conversation_id: str,
        title: str | None = None,
        reasoning_effort: str | None = None,
        _unset_reasoning_effort: bool = False,
        model_override: str | None = None,
        _unset_model_override: bool = False,
        cost_control_mode_override: str | None = None,
        _unset_cost_control_mode_override: bool = False,
        subagent_routing_override: str | None = None,
        _unset_subagent_routing_override: bool = False,
        harness_override: str | None = None,
        _unset_harness_override: bool = False,
        share_workspace_files: bool | None = None,
        terminal_launch_args: list[str] | None = None,
        archived: bool | None = None,
        reported_model: str | None = None,
        label_updates: dict[str, str] | None = None,
    ) -> ConversationUpdateResult | None:
        """
        Update mutable fields on a conversation.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param title: New title, or ``None`` to leave unchanged.
        :param reasoning_effort: Per-session reasoning effort,
            e.g. ``"high"``. ``None`` leaves unchanged.
        :param _unset_reasoning_effort: When ``True``, clear
            ``reasoning_effort`` to ``None``.
        :param model_override: Per-session LLM model override — the
            user's request, e.g. ``"claude-opus-4-7"``. ``None``
            leaves unchanged.
        :param _unset_model_override: When ``True``, clear
            ``model_override`` to ``None``.
        :param reported_model: The model the harness last reported the
            session is actually on, verbatim, e.g.
            ``"claude-opus-4-8[1m]"``. ``None`` leaves unchanged.
            No ``_unset`` variant — reports only ever move forward.
        :param cost_control_mode_override: Per-session cost-control
            switch, ``"on"`` or ``"off"``. ``None`` leaves unchanged.
        :param _unset_cost_control_mode_override: When ``True``, clear
            ``cost_control_mode_override`` to ``None``.
        :param subagent_routing_override: Per-session subagent-routing
            switch, ``"on"`` or ``"off"``. ``None`` leaves unchanged.
        :param _unset_subagent_routing_override: When ``True``, clear
            ``subagent_routing_override`` to ``None``, which reads as
            Default (the switch is two-state; nothing is inherited).
        :param harness_override: Per-session brain-harness override,
            e.g. ``"pi"``. ``None`` leaves unchanged.
        :param _unset_harness_override: When ``True``, clear
            ``harness_override`` to ``None`` (used to replace the
            ``"auto"`` sentinel after first-message routing resolves).
        :param share_workspace_files: Whether view-level collaborators may
            browse the workspace. ``True`` stores the share flag, ``False``
            clears it (back to the default, where browsing needs comment
            access), ``None`` leaves it unchanged.
        :param terminal_launch_args: Per-session native-terminal
            pass-through args, e.g.
            ``["--dangerously-skip-permissions"]``. ``None`` leaves
            unchanged; a list (including ``[]``) replaces the stored
            value wholesale (resume is last-write-wins, never an
            append). JSON-encoded into the column.
        :param archived: New archived state. ``True`` archives,
            ``False`` unarchives, ``None`` leaves unchanged.
        :param label_updates: Labels to merge in the same transaction as model
            and effort settings. Omitted labels remain unchanged.
        :returns: The updated conversation and requested model-setting change
            flags, or ``None`` if the conversation does not exist.
        """
        now = now_epoch()
        encoded_terminal_launch_args = (
            json.dumps(terminal_launch_args) if terminal_launch_args is not None else None
        )

        # Two transactions: AP (the conversation row, which carries the agent
        # binding + per-session override blob) and Omnigent (metadata).
        def update_ap(
            ap_sess: Session,
        ) -> tuple[SqlConversation, bool, bool] | None:
            row_query = select(SqlConversation).where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.id == conversation_id,
            )
            if self._supports_for_update:
                row_query = row_query.with_for_update()
            row = ap_sess.scalar(row_query)
            if not row:
                return None
            # Only real value changes write the row and stamp ``updated_at``, which
            # drives sidebar ordering; a PATCH resending current values is a no-op.
            ap_changed = False
            if title is not None and (title or "") != row.title:
                row.title = title or ""
                ap_changed = True
            # This pure JSON merge stays beside the locked read so partial updates
            # preserve keys changed by another writer. It is deterministic on replay.
            overrides = _decode_session_overrides(row.session_overrides)
            original_overrides = dict(overrides)
            overrides_changed = False
            reasoning_effort_changed = False
            model_override_changed = False
            if _unset_reasoning_effort:
                reasoning_effort_changed = overrides["reasoning_effort"] is not None
                overrides["reasoning_effort"] = None
                overrides_changed = True
            elif reasoning_effort is not None:
                reasoning_effort_changed = overrides["reasoning_effort"] != reasoning_effort
                overrides["reasoning_effort"] = reasoning_effort
                overrides_changed = True
            if _unset_model_override:
                model_override_changed = overrides["model_override"] is not None
                overrides["model_override"] = None
                overrides_changed = True
            elif model_override is not None:
                model_override_changed = overrides["model_override"] != model_override
                overrides["model_override"] = model_override
                overrides_changed = True
            if reported_model is not None:
                overrides["reported_model"] = reported_model
                overrides_changed = True
            if _unset_cost_control_mode_override:
                overrides["cost_control_mode_override"] = None
                overrides_changed = True
            elif cost_control_mode_override is not None:
                overrides["cost_control_mode_override"] = cost_control_mode_override
                overrides_changed = True
            if _unset_subagent_routing_override:
                overrides["subagent_routing_override"] = None
                overrides_changed = True
            elif subagent_routing_override is not None:
                overrides["subagent_routing_override"] = subagent_routing_override
                overrides_changed = True
            if _unset_harness_override:
                overrides["harness_override"] = None
                overrides_changed = True
            elif harness_override is not None:
                overrides["harness_override"] = harness_override
                overrides_changed = True
            # Two-state flag: True stores ``"on"``, False clears it (back to the
            # default, where browsing needs comment access), None leaves it untouched.
            if share_workspace_files is not None:
                overrides["share_workspace_files"] = "on" if share_workspace_files else None
                overrides_changed = True
            if overrides_changed and overrides != original_overrides:
                row.session_overrides = _encode_session_overrides(overrides)
                ap_changed = True
            if archived is not None:
                # archived lives on the AP conversations row; a visible state change.
                # Record the archive time as a label on the false->true transition
                # only, so a redundant re-archive PATCH can't reset the retention
                # clock; unarchiving clears it. Same transaction as the flag.
                if archived and not row.archived:
                    _upsert_labels(
                        ap_sess, conversation_id, {ARCHIVED_AT_LABEL_KEY: str(now)}, now
                    )
                elif not archived:
                    ap_sess.execute(
                        delete(SqlConversationLabel).where(
                            SqlConversationLabel.workspace_id == current_workspace_id(),
                            SqlConversationLabel.conversation_id == conversation_id,
                            SqlConversationLabel.key.in_(
                                (
                                    ARCHIVED_AT_LABEL_KEY,
                                    FACTORY_STOPPED_BY_LABEL_KEY,
                                    ROLE_LAUNCH_WITHDRAWN_LABEL_KEY,
                                )
                            ),
                        )
                    )
                if archived:
                    recovery = _read_session_recovery(ap_sess, conversation_id)
                    if recovery is not None:
                        _write_session_recovery(
                            ap_sess, conversation_id, replace(recovery, phase="stopped")
                        )
                if archived:
                    self._clear_stuck_tool_call_labels(conversation_id, session=ap_sess)
                if row.archived != archived:
                    row.archived = archived
                    ap_changed = True
            if label_updates:
                if label_updates.get("omnigent.closed") == "true":
                    recovery = _read_session_recovery(ap_sess, conversation_id)
                    if recovery is not None:
                        _write_session_recovery(
                            ap_sess, conversation_id, replace(recovery, phase="stopped")
                        )
                _upsert_labels(ap_sess, conversation_id, label_updates, now)
                ap_changed = True
            if ap_changed:
                row.updated_at = now
            return row, reasoning_effort_changed, model_override_changed

        ap_result = run_write_transaction(
            self._conv_session_immediate,
            "update_conversation",
            update_ap,
        )
        if ap_result is None:
            return None
        row, reasoning_effort_changed, model_override_changed = ap_result
        meta: SqlConversationMetadata | None = None
        if terminal_launch_args is not None:
            recreated_metadata_kind = encode_conversation_kind(
                "sub_agent" if row.parent_conversation_id else "default"
            )

            def update_metadata(meta_sess: Session) -> SqlConversationMetadata:
                meta = meta_sess.get(
                    SqlConversationMetadata, (current_workspace_id(), conversation_id)
                )
                if meta is None:
                    # Orphaned conversation (a crash between the AP and
                    # metadata transactions during creation left no metadata
                    # row). Recreate it rather than silently dropping the
                    # update; kind derives from the parent pointer, same as
                    # at creation.
                    _logger.warning(
                        "conversation %s has no metadata row; recreating it",
                        conversation_id,
                    )
                    meta = SqlConversationMetadata(
                        id=conversation_id,
                        kind=recreated_metadata_kind,
                    )
                    meta_sess.add(meta)
                meta.terminal_launch_args = encoded_terminal_launch_args
                return meta

            meta = run_write_transaction(
                self._session_immediate,
                "update_conversation_metadata",
                update_metadata,
            )
        # Labels are read after commit so the conversation row lock is not held for it.
        with (
            shared_read_scope(),
            self._conv_session("select_updated_conversation_labels") as labels_session,
        ):
            labels = _fetch_labels(labels_session, conversation_id)
            if meta is None:
                meta = self._get_meta(conversation_id)
        return ConversationUpdateResult(
            conversation=_to_conversation(row, meta, labels),
            reasoning_effort_changed=reasoning_effort_changed,
            model_override_changed=model_override_changed,
        )

    def update_conversation(
        self,
        conversation_id: str,
        title: str | None = None,
        reasoning_effort: str | None = None,
        _unset_reasoning_effort: bool = False,
        model_override: str | None = None,
        _unset_model_override: bool = False,
        cost_control_mode_override: str | None = None,
        _unset_cost_control_mode_override: bool = False,
        subagent_routing_override: str | None = None,
        _unset_subagent_routing_override: bool = False,
        harness_override: str | None = None,
        _unset_harness_override: bool = False,
        share_workspace_files: bool | None = None,
        terminal_launch_args: list[str] | None = None,
        archived: bool | None = None,
        reported_model: str | None = None,
    ) -> Conversation | None:
        """Update a conversation, preserving the legacy return contract."""
        result = self.update_conversation_with_changes(
            conversation_id=conversation_id,
            title=title,
            reasoning_effort=reasoning_effort,
            _unset_reasoning_effort=_unset_reasoning_effort,
            model_override=model_override,
            _unset_model_override=_unset_model_override,
            cost_control_mode_override=cost_control_mode_override,
            _unset_cost_control_mode_override=_unset_cost_control_mode_override,
            subagent_routing_override=subagent_routing_override,
            _unset_subagent_routing_override=_unset_subagent_routing_override,
            harness_override=harness_override,
            _unset_harness_override=_unset_harness_override,
            share_workspace_files=share_workspace_files,
            terminal_launch_args=terminal_launch_args,
            archived=archived,
            reported_model=reported_model,
        )
        return result.conversation if result is not None else None

    def archive_conversation_if_project(
        self,
        conversation_id: str,
        *,
        expected_project_id: str,
        return_transition: bool = False,
    ) -> bool | None:
        """Hold the metadata lock until the archive commits, including on split stores."""
        now = now_epoch()

        def write(metadata_session: Session) -> bool | None:
            metadata = metadata_session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=True,
            )
            if metadata is None or metadata.project_id != expected_project_id:
                return None
            with self._profile_label_session(
                metadata_session, operation="archive_project_member"
            ) as session:
                row = session.get(
                    SqlConversation,
                    (current_workspace_id(), conversation_id),
                    with_for_update=True,
                )
                if row is None:
                    return None
                transitioned = not row.archived
                if transitioned:
                    _upsert_labels(
                        session,
                        conversation_id,
                        {
                            ARCHIVED_AT_LABEL_KEY: str(now),
                            ROLE_LAUNCH_WITHDRAWN_LABEL_KEY: project_cleanup_launch_withdrawn(
                                row.id
                            ),
                        },
                        now,
                    )
                    row.archived = True
                    row.updated_at = now
                recovery = _read_session_recovery(session, conversation_id)
                if recovery is not None:
                    _write_session_recovery(
                        session, conversation_id, replace(recovery, phase="stopped")
                    )
                self._clear_stuck_tool_call_labels(conversation_id, session=session)
            return transitioned

        transitioned = run_write_transaction(
            self._session_immediate, "archive_project_member", write
        )
        return transitioned if return_transition else transitioned is not None

    def archive_conversation_if_runner(
        self,
        conversation_id: str,
        *,
        expected_runner: Conversation,
        expected_identity: tuple[str, str] | None = None,
        stopped_by: str | None = None,
        withdraw_startup: bool = False,
    ) -> Conversation | None:
        """Commit archive under the runner lock, returning only Factory lifecycle labels."""
        now = now_epoch()

        def write(metadata_session: Session) -> Conversation | None:
            if expected_identity is not None:
                require_active_account(metadata_session, None)
            metadata = metadata_session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=True,
            )
            if metadata is None or (
                metadata.runner_id != expected_runner.runner_id
                or metadata.host_id != expected_runner.host_id
                or metadata.project_id != expected_runner.project_id
                or (expected_identity is not None and metadata.project_id != expected_identity[0])
            ):
                return None
            # Same-DB deployments use one transaction. Separate AP storage commits
            # its archive while the metadata lock still prevents runner rebinding.
            archive_session = (
                nullcontext(metadata_session)
                if self._engine is self._conv_engine
                else self._conv_session_immediate("archive_if_runner")
            )
            with archive_session as session:
                row = session.get(
                    SqlConversation,
                    (current_workspace_id(), conversation_id),
                    with_for_update=True,
                )
                # A concurrent ordinary archive retains its undoable launch.
                if row is None or (withdraw_startup and row.archived):
                    return None
                keys = [PROJECT_IDENTITY_LABEL_KEY]
                if withdraw_startup:
                    keys.append(STARTUP_LABEL)
                label_query = (
                    select(SqlConversationLabel.key, SqlConversationLabel.value)
                    .where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id == conversation_id,
                        SqlConversationLabel.key.in_(keys),
                    )
                    .with_for_update()
                )
                locked_labels = dict(session.execute(label_query).tuples().all())
                identity = locked_labels.get(PROJECT_IDENTITY_LABEL_KEY)
                if identity != expected_runner.labels.get(PROJECT_IDENTITY_LABEL_KEY) or (
                    expected_identity is not None and identity != expected_identity[1]
                ):
                    return None
                if not row.archived:
                    row.archived, row.updated_at = True, now
                    archive_labels = {ARCHIVED_AT_LABEL_KEY: str(now)}
                    if withdraw_startup:
                        archive_labels[ROLE_LAUNCH_WITHDRAWN_LABEL_KEY] = "1"
                        if locked_labels.get(STARTUP_LABEL) != "failed":
                            archive_labels[STARTUP_LABEL] = STARTUP_WITHDRAWN
                    _upsert_labels(session, conversation_id, archive_labels, now)
                    if expected_identity is not None:
                        if stopped_by is not None:
                            _upsert_labels(
                                session,
                                conversation_id,
                                {FACTORY_STOPPED_BY_LABEL_KEY: stopped_by},
                                now,
                            )
                        else:
                            session.execute(
                                delete(SqlConversationLabel).where(
                                    SqlConversationLabel.workspace_id == current_workspace_id(),
                                    SqlConversationLabel.conversation_id == conversation_id,
                                    SqlConversationLabel.key == FACTORY_STOPPED_BY_LABEL_KEY,
                                )
                            )
                    recovery = _read_session_recovery(session, conversation_id)
                    if recovery is not None:
                        _write_session_recovery(
                            session, conversation_id, replace(recovery, phase="stopped")
                        )
                self._clear_stuck_tool_call_labels(conversation_id, session=session)
                # A retry after a separate AP commit must still schedule teardown.
                # Keep the original archive time, matching an ordinary redundant archive.
                labels = _fetch_labels(
                    session,
                    conversation_id,
                    keys=(PROJECT_IDENTITY_LABEL_KEY, ARCHIVED_AT_LABEL_KEY),
                )
                return _to_conversation(row, metadata, labels)

        return run_write_transaction(self._session_immediate, "archive_if_runner", write)

    def restore_session_settings_if_matches(
        self,
        conversation_id: str,
        *,
        previous: Conversation,
        attempted: Conversation,
        restore_effort: bool = True,
        restore_model: bool = False,
    ) -> None:
        """Roll back refused settings under the row lock, retaining newer field values."""
        settings: dict[str, tuple[str | None, str | None]] = {}
        if restore_effort:
            settings["reasoning_effort"] = (attempted.reasoning_effort, previous.reasoning_effort)
        if restore_model:
            settings["model_override"] = (attempted.model_override, previous.model_override)
        if not settings:
            return

        def restore(session: Session) -> None:
            query = select(SqlConversation).where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.id == conversation_id,
            )
            if self._supports_for_update:
                query = query.with_for_update()
            row = session.scalar(query)
            if row is None:
                return
            overrides = _decode_session_overrides(row.session_overrides)
            changed = False
            for key, (expected, original) in settings.items():
                if overrides.get(key) == expected and expected != original:
                    overrides[key] = original
                    changed = True
            if changed:
                row.session_overrides = _encode_session_overrides(overrides)
                row.updated_at = now_epoch()

        run_write_transaction(
            self._conv_session_immediate, "restore_session_settings_if_matches", restore
        )

    def clear_model_override_if_matches(
        self,
        conversation_id: str,
        expected_model_override: str,
    ) -> bool:
        """Clear only a matching model selection with an atomic settings compare-and-swap."""
        workspace_id = current_workspace_id()
        with self._conv_session("clear_model_override_if_matches") as session:
            original = session.scalar(
                select(SqlConversation.session_overrides).where(
                    SqlConversation.workspace_id == workspace_id,
                    SqlConversation.id == conversation_id,
                )
            )
            overrides: dict[str, Any] = json.loads(original) if original else {}
            if overrides.get("model_override") != expected_model_override:
                return False
            del overrides["model_override"]
            encoded = json.dumps(overrides, separators=(",", ":")) if overrides else None
            unchanged = SqlConversation.session_overrides == original
            if self._conv_engine.dialect.name == "mysql":
                # MySQL text collations can equate distinct, case-only model selections.
                unchanged = SqlConversation.session_overrides.cast(LargeBinary) == (
                    original.encode("utf-8") if original is not None else None
                )
            # Comparing the whole blob preserves concurrent updates to sibling settings too.
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == workspace_id,
                        SqlConversation.id == conversation_id,
                        unchanged,
                    )
                    .values(session_overrides=encoded, updated_at=now_epoch())
                ),
            )
            return result.rowcount == 1

    def rename_conversation_if_title_matches(
        self,
        conversation_id: str,
        expected_title: str,
        title: str,
    ) -> Conversation | None:
        """Rename a conversation with an atomic title compare-and-swap."""
        updated_at = now_epoch()

        def write(session: Session) -> bool:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id == conversation_id,
                        SqlConversation.title == expected_title,
                    )
                    .values(
                        title=title,
                        updated_at=updated_at,
                    )
                ),
            )
            return result.rowcount == 1

        if not run_write_transaction(
            self._conv_session_immediate,
            "rename_conversation_if_title_matches",
            write,
        ):
            return None
        # Bulk UPDATE leaves no in-session ORM row to reuse; re-read.
        return self.get_conversation(conversation_id)

    def set_task_summary(self, conversation_id: str, task_summary: str) -> Conversation | None:
        """Set a human-readable task summary on a sub-agent conversation."""

        def write(session: Session) -> bool:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id == conversation_id,
                    )
                    .values(task_summary=task_summary)
                ),
            )
            return result.rowcount == 1

        if not run_write_transaction(self._session_immediate, "set_task_summary", write):
            return None
        return self.get_conversation(conversation_id)

    def _live_binding_project(
        self, conversation: Conversation | None, session: Session
    ) -> str | None:
        """Resolve a launch's Factory project, reading its row on the bind's own session."""
        resolve = self.runner_binding_project
        if conversation is None or resolve is None:
            return None

        def read_project(project_id: str) -> Project | None:
            row = session.get(SqlProject, (current_workspace_id(), project_id))
            return project_entity(row) if row is not None else None

        return resolve(conversation, read_project)

    @contextmanager
    def _runner_binding_scope(
        self,
        metadata: Session,
        conversation_id: str,
        project_id: str | None,
        launch: Conversation | None,
    ) -> Iterator[tuple[str | None, Session | None]]:
        if project_id is None:
            yield None, None
            return
        # History commits first. Cleanup's archive also locks metadata before history, so
        # the metadata lock, held until the caller commits, keeps it and this bind in order.
        with self._profile_label_session(metadata, operation="claim_factory_runner") as labels:
            refusal = _factory_bind_refusal(
                labels,
                conversation_id,
                launch_archived=launch is not None and launch.archived,
                project_id=project_id,
            )
            yield refusal, labels

    def set_runner_id(
        self,
        conversation_id: str,
        runner_id: str,
        *,
        launch_binding: Conversation | None = None,
    ) -> bool:
        """
        Pin a conversation to a runner via atomic
        ``UPDATE ... WHERE runner_id IS NULL``.

        See :meth:`ConversationStore.set_runner_id` for the
        contract. Implementation: a single ``UPDATE`` statement
        whose ``WHERE`` clause matches both the conversation id
        and ``runner_id IS NULL``. Concurrent first-dispatches
        racing to pin the same conversation are serialized by
        the database — exactly one wins, the other's UPDATE
        affects zero rows and returns ``False``. The caller can
        then re-read the row to discover the winning runner.

        :param conversation_id: Conversation to pin.
        :param runner_id: Runner UUID to pin to.
        :returns: ``True`` if this call won the race and
            transitioned the row from NULL → ``runner_id``;
            ``False`` if the row was already pinned or doesn't
            exist.
        """
        from sqlalchemy import update

        def write(session: Session) -> bool:
            expected_project_id = self._live_binding_project(launch_binding, session)
            if expected_project_id is not None:
                meta = session.get(
                    SqlConversationMetadata,
                    (current_workspace_id(), conversation_id),
                    with_for_update=True,
                )
                if meta is None or meta.project_id != expected_project_id:
                    return False
            stmt = (
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == conversation_id,
                )
                .where(SqlConversationMetadata.runner_id.is_(None))
                # A flag written while unbound is not the new runner's to report.
                .values(
                    runner_id=runner_id,
                    background_work_running=None,
                    background_work_reported_at=None,
                )
            )
            if expected_project_id is not None:
                stmt = stmt.where(SqlConversationMetadata.project_id == expected_project_id)
            with self._runner_binding_scope(
                session, conversation_id, expected_project_id, launch_binding
            ) as (refusal, _labels):
                if refusal == _BIND_CLEANUP_ARCHIVED:
                    raise CleanupArchivedLaunchError(conversation_id)
                if refusal is not None:
                    return False
                result = cast(_RowCountResult, session.execute(stmt))
                return result.rowcount == 1

        return run_write_transaction(self._session_immediate, "set_runner_id", write)

    def touch_runner_liveness(self, runner_ids: list[str], now: int) -> None:
        """
        Stamp ``runner_last_seen`` for sessions bound to live runners.

        One bulk ``UPDATE`` on ``omnigent_conversation_metadata``, so
        ``conversations.updated_at`` (sidebar ordering) is untouched by
        construction. See the abstract method.

        :param runner_ids: Runner ids with a live tunnel. Empty = no-op.
        :param now: Epoch seconds to stamp.
        """
        if not runner_ids:
            return
        from sqlalchemy import update

        def write(session: Session) -> None:
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.runner_id.in_(runner_ids),
                )
                .values(runner_last_seen=now)
            )

        run_write_transaction(self._session_immediate, "touch_runner_liveness", write)

    def clear_runner_liveness(self, runner_id: str, not_after: int | None = None) -> None:
        """
        Clear ``runner_last_seen`` for sessions bound to a runner.

        Lives on ``omnigent_conversation_metadata``, so ``conversations.updated_at``
        (sidebar ordering) is untouched by construction. See the abstract method.

        :param runner_id: The disconnected runner's id.
        :param not_after: When given, skip a row whose stamp is newer —
            another replica already re-stamped it after the runner
            reconnected there.
        """
        from sqlalchemy import update

        def write(session: Session) -> None:
            stmt = update(SqlConversationMetadata).where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.runner_id == runner_id,
            )
            if not_after is not None:
                stmt = stmt.where(
                    or_(
                        SqlConversationMetadata.runner_last_seen.is_(None),
                        SqlConversationMetadata.runner_last_seen <= not_after,
                    )
                )
            session.execute(stmt.values(runner_last_seen=None))

        run_write_transaction(self._session_immediate, "clear_runner_liveness", write)

    def _clear_stuck_tool_call_labels(
        self, conversation_id: str, *, session: Session | None = None
    ) -> None:
        """Best-effort cleanup; a stale label is inert after the stored status changes."""
        enabled = self.stuck_tool_call_cleanup_enabled
        if enabled is None:
            return

        def clear(transaction: Session) -> None:
            transaction.execute(
                delete(SqlConversationLabel).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id == conversation_id,
                    SqlConversationLabel.key.in_((STUCK_LABEL_KEY, STUCK_NOTIFIED_LABEL_KEY)),
                )
            )

        try:
            if not enabled():
                return
            if session is not None:
                # A failed cleanup must not abort the surrounding archive transaction.
                with session.begin_nested():
                    clear(session)
            else:
                run_write_transaction(
                    self._conv_session_immediate,
                    "clear_stuck_tool_call_labels",
                    clear,
                    max_retries=0,
                )
        except Exception:
            _logger.warning(
                "Could not clear stuck-call labels for %s", conversation_id, exc_info=True
            )

    def set_session_live_status(self, conversation_id: str, status: str) -> None:
        """
        Persist the relay-observed turn status for one session.

        Lives on ``omnigent_conversation_metadata``, so ``conversations.updated_at``
        (sidebar ordering) is untouched by construction. See the abstract method.

        :param conversation_id: Session/conversation identifier.
        :param status: One of ``enum_codecs.SESSION_LIVE_STATUS``.
        """
        from sqlalchemy import update

        encoded_status = encode_session_live_status(status)

        def write(session: Session) -> None:
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == conversation_id,
                )
                .values(live_status=encoded_status)
            )

        run_write_transaction(self._session_immediate, "set_session_live_status", write)
        if status != "running":
            self._clear_stuck_tool_call_labels(conversation_id)

    def settle_intentionally_stopped_session(self, conversation_id: str, runner_id: str) -> bool:
        """Settle stop intent without overwriting a replacement runner or failure."""

        def write(session: Session) -> bool:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id == conversation_id,
                        SqlConversationMetadata.runner_id == runner_id,
                        or_(
                            SqlConversationMetadata.live_status.is_(None),
                            SqlConversationMetadata.live_status.in_(
                                [
                                    encode_session_live_status("idle"),
                                    encode_session_live_status("running"),
                                    encode_session_live_status("waiting"),
                                ]
                            ),
                        ),
                    )
                    .values(live_status=encode_session_live_status("idle"))
                ),
            )
            return result.rowcount == 1

        settled = run_write_transaction(
            self._session_immediate, "settle_intentionally_stopped_session", write
        )
        if settled:
            self._clear_stuck_tool_call_labels(conversation_id)
        return settled

    def settle_orphaned_live_status(self, conversation_id: str, stale_before: int) -> bool:
        """Settle a stale running row with one conditional update."""

        def write(session: Session) -> bool:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id == conversation_id,
                        SqlConversationMetadata.runner_id.is_not(None),
                        SqlConversationMetadata.live_status.in_(
                            [
                                encode_session_live_status("running"),
                                encode_session_live_status("waiting"),
                            ]
                        ),
                        or_(
                            SqlConversationMetadata.runner_last_seen.is_(None),
                            SqlConversationMetadata.runner_last_seen < stale_before,
                        ),
                    )
                    .values(live_status=encode_session_live_status("idle"))
                ),
            )
            return result.rowcount == 1

        settled = run_write_transaction(
            self._session_immediate, "settle_orphaned_live_status", write
        )
        if settled:
            self._clear_stuck_tool_call_labels(conversation_id)
        return settled

    def set_pending_elicitation_count(self, conversation_id: str, count: int) -> None:
        """
        Persist the outstanding elicitation count for one session.

        Lives on ``omnigent_conversation_metadata``, so ``conversations.updated_at``
        (sidebar ordering) is untouched by construction. See the abstract method.

        :param conversation_id: Session/conversation identifier.
        :param count: Outstanding elicitations, ``>= 0``.
        """
        from sqlalchemy import update

        def write(session: Session) -> None:
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == conversation_id,
                )
                .values(pending_elicitation_count=count)
            )

        run_write_transaction(self._session_immediate, "set_pending_elicitation_count", write)

    def set_background_work_running(
        self,
        conversation_id: str,
        running: bool,
        *,
        runner_id: str | None = None,
        unseen_since: int | None = None,
        reported_at: int | None = None,
    ) -> None:
        """
        Persist whether a session's background shells outlive its ended turn.

        Lives on ``omnigent_conversation_metadata``, so ``conversations.updated_at``
        (sidebar ordering) is untouched by construction. See the abstract method.

        :param conversation_id: Session/conversation identifier.
        :param running: ``True`` while a background shell outlives the turn.
        :param runner_id: When set, write only while the session is bound to it.
        :param unseen_since: When set, write only while the runner was last seen
            before this epoch second, or never.
        :param reported_at: When set, write only if no newer report is stored.
        """
        from sqlalchemy import or_, update

        conditions = [
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlConversationMetadata.id == conversation_id,
        ]
        if runner_id is not None:
            conditions.append(SqlConversationMetadata.runner_id == runner_id)
        if unseen_since is not None:
            conditions.append(
                or_(
                    SqlConversationMetadata.runner_last_seen.is_(None),
                    SqlConversationMetadata.runner_last_seen < unseen_since,
                )
            )

        values: dict[str, object] = {"background_work_running": running}
        if reported_at is not None:
            conditions.append(
                or_(
                    SqlConversationMetadata.background_work_reported_at.is_(None),
                    SqlConversationMetadata.background_work_reported_at < reported_at,
                )
            )
            values["background_work_reported_at"] = reported_at

        def write(session: Session) -> None:
            session.execute(update(SqlConversationMetadata).where(*conditions).values(**values))

        run_write_transaction(self._session_immediate, "set_background_work_running", write)

    def set_blocked_on(self, conversation_id: str, blocked_on: str | None) -> None:
        """
        Persist why a running session's agent is parked on a terminal prompt.

        Lives on ``omnigent_conversation_metadata``, so ``conversations.updated_at``
        (sidebar ordering) is untouched by construction. See the abstract method.

        :param conversation_id: Session/conversation identifier.
        :param blocked_on: The reason, at most 128 characters, or ``None``.
        """
        from sqlalchemy import update

        def write(session: Session) -> None:
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == conversation_id,
                )
                .values(blocked_on=blocked_on)
            )

        run_write_transaction(self._session_immediate, "set_blocked_on", write)

    def replace_runner_id(
        self,
        conversation_id: str,
        runner_id: str,
        *,
        expected_runner_id: str | None = None,
        expected_binding: Conversation | None = None,
        expected_runner: Conversation | None = None,
    ) -> Conversation:
        """
        Atomically overwrite ``conversations.runner_id``.

        Public ``PATCH /v1/sessions/{id}`` callers validate
        session-scoped agent ownership in the route before calling
        this method. Internal sub-agent code may also use this to
        rebind child conversations to their parent's current runner.

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param runner_id: New runner id, e.g. ``"runner_abc123"``.
        :param expected_runner: Require its runner (``None`` included) to still be
            the current one, whatever the host is now, checked under the row lock.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            exists for ``conversation_id``.
        :raises ConversationHostChangedError: If *expected_binding* names a different host.
        :raises ValueError: If *expected_binding* or *expected_runner* no longer matches.
        """

        previous = expected_binding or expected_runner

        def write(session: Session) -> SqlConversationMetadata:
            expected_project_id = self._live_binding_project(previous, session)
            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=expected_binding is not None or expected_runner is not None,
            )
            if meta is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            if expected_binding is not None and meta.host_id != expected_binding.host_id:
                raise ConversationHostChangedError(
                    "The session binding changed; retry the request"
                )
            if expected_project_id is not None and meta.project_id != expected_project_id:
                raise ValueError("The session binding changed; retry the request")
            if expected_binding is not None and meta.runner_id != expected_binding.runner_id:
                raise ValueError("The session binding changed; retry the request")
            if expected_runner is not None and meta.runner_id != expected_runner.runner_id:
                raise ValueError("The session binding changed; retry the request")
            with self._runner_binding_scope(
                session, conversation_id, expected_project_id, previous
            ) as (refusal, _labels):
                if refusal is not None:
                    raise ValueError(
                        "The session binding or archive state changed; retry the request"
                    )
                if expected_runner_id is None:
                    _bind_runner(meta, runner_id)
                else:
                    # The old runner's background work is not the new runner's to report.
                    reset = (
                        {"background_work_running": None, "background_work_reported_at": None}
                        if runner_id != expected_runner_id
                        else {}
                    )
                    session.execute(
                        update(SqlConversationMetadata)
                        .where(
                            SqlConversationMetadata.workspace_id == current_workspace_id(),
                            SqlConversationMetadata.id == conversation_id,
                            SqlConversationMetadata.runner_id == expected_runner_id,
                        )
                        .values(runner_id=runner_id, **reset)
                    )
                    session.refresh(meta)
            return meta

        meta = run_write_transaction(self._session_immediate, "replace_runner_id", write)
        with self._conv_session("replace_runner_id") as ap_sess:
            ap_row = ap_sess.get(SqlConversation, (current_workspace_id(), conversation_id))
            if ap_row is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            labels = _fetch_labels(ap_sess, conversation_id)
        return _to_conversation(ap_row, meta, labels)

    def clear_runner_id(
        self,
        conversation_id: str,
        *,
        expected_binding: Conversation | None = None,
        expected_runner: Conversation | None = None,
    ) -> Conversation:
        """
        Null out ``conversations.runner_id``. Atomic last-write-wins.

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param expected_binding: Require its runner and host to still be current.
        :param expected_runner: Require its runner (``None`` included) to still be
            the current one, whatever the host is now.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            exists for ``conversation_id``.
        """

        def write(session: Session) -> SqlConversationMetadata:
            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=expected_binding is not None or expected_runner is not None,
            )
            if meta is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            if expected_binding is not None and (
                meta.runner_id != expected_binding.runner_id
                or meta.host_id != expected_binding.host_id
            ):
                raise ValueError("The session binding changed; retry the request")
            if expected_runner is not None and meta.runner_id != expected_runner.runner_id:
                raise ValueError("The session binding changed; retry the request")
            _bind_runner(meta, None)
            return meta

        meta = run_write_transaction(self._session_immediate, "clear_runner_id", write)
        with self._conv_session("clear_runner_id") as ap_sess:
            ap_row = ap_sess.get(SqlConversation, (current_workspace_id(), conversation_id))
            if ap_row is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            labels = _fetch_labels(ap_sess, conversation_id)
        return _to_conversation(ap_row, meta, labels)

    def handoff_archived_host(
        self,
        previous: Conversation,
        successor: Conversation,
        host: Host,
        *,
        reuse: bool,
        to_stored: Callable[[str], str | None] | None = None,
        locally_busy: Callable[[Conversation], bool] | None = None,
    ) -> bool:
        """Serialize a stopped session's handoff with other bindings and generation changes."""
        if not self._can_handoff_archived_host:
            return False
        storage_id = to_stored or self._conversation_storage_id
        source_id, target_id = storage_id(previous.id), storage_id(successor.id)
        if source_id is None or target_id is None or self.has_runner_dependents(source_id):
            return False
        workspace = current_workspace_id()

        def write(session: Session) -> bool:
            row = session.get(SqlHost, (workspace, host.host_id), with_for_update=True)
            if (
                row is None
                or row.deleted_at is not None
                or row.user_id != host.user_id
                or row.account_generation != host.account_generation
                or not row.sandbox_id
                or not row.sandbox_provider
                or row.sandbox_id != host.sandbox_id
                or row.sandbox_provider != host.sandbox_provider
                or row.status != encode_host_status(host.status)
                or (reuse and not host_is_live(replace(host, updated_at=row.updated_at)))
                or host_has_bindings_in_session(session, row, except_conversation_id=source_id)
            ):
                return False
            source = session.get(
                SqlConversationMetadata, (workspace, source_id), with_for_update=True
            )
            target = session.get(
                SqlConversationMetadata, (workspace, target_id), with_for_update=True
            )
            if (
                source is None
                or target is None
                or source.project_id != successor.project_id
                or target.project_id != successor.project_id
                or source.host_id != host.host_id
                or source.workspace != previous.workspace
                or source.runner_id != previous.runner_id
                or runner_seen_is_fresh(source.runner_last_seen)
                or source.live_status
                in (
                    encode_session_live_status("running"),
                    encode_session_live_status("waiting"),
                )
                or (reuse and (target.host_id is not None or target.runner_id is not None))
                or (not reuse and target.host_id in (None, host.host_id))
            ):
                return False
            active = session.scalar(
                select(SqlProjectIdentity.active_session_id)
                .where(
                    SqlProjectIdentity.workspace_id == workspace,
                    SqlProjectIdentity.project_id == target.project_id,
                    SqlProjectIdentity.id == successor.labels.get(PROJECT_IDENTITY_LABEL_KEY),
                )
                .with_for_update()
            )
            if active != target_id:
                return False
            with self._profile_label_session(
                session, operation="handoff_archived_host"
            ) as conversations:
                # Undo and re-archive can renew the grace while leaving archived true.
                archived_at = (
                    select(SqlConversationLabel.value)
                    .where(
                        SqlConversationLabel.workspace_id == workspace,
                        SqlConversationLabel.conversation_id == source_id,
                        SqlConversationLabel.key == ARCHIVED_AT_LABEL_KEY,
                    )
                    .with_for_update()
                    .scalar_subquery()
                )
                states = {
                    row.id: row
                    for row in conversations.execute(
                        select(
                            SqlConversation.id,
                            SqlConversation.archived,
                            SqlConversation.next_position,
                            archived_at.label("archived_at"),
                        )
                        .where(
                            SqlConversation.workspace_id == workspace,
                            SqlConversation.id.in_((source_id, target_id)),
                        )
                        .with_for_update()
                    )
                }
                if (
                    len(states) != 2
                    or not states[source_id].archived
                    or states[source_id].archived_at is None
                    or states[source_id].archived_at != previous.labels.get(ARCHIVED_AT_LABEL_KEY)
                    or states[target_id].archived
                    # Without a relay status, only an empty session is known not to have a turn.
                    or (source.live_status is None and states[source_id].next_position != 0)
                    or (locally_busy is not None and locally_busy(previous))
                ):
                    return False
                if reuse:
                    target.host_id, target.workspace = source.host_id, source.workspace
                    target.git_branch = source.git_branch
                    # Move only this host's routing marker so internal wakes keep its shard.
                    routing_key = _SANDBOX_REQUESTED_HOST_ID_LABEL_KEY
                    delete_marker = (
                        delete(SqlConversationLabel)
                        .where(
                            SqlConversationLabel.workspace_id == workspace,
                            SqlConversationLabel.conversation_id == source_id,
                            SqlConversationLabel.key == routing_key,
                            SqlConversationLabel.value == host.host_id,
                        )
                        .execution_options(synchronize_session=False)
                    )
                    if self._conv_engine.dialect.name in ("mysql", "mariadb"):
                        delete_marker = delete_marker.where(
                            _mysql_byte_exact(SqlConversationLabel.key)
                            == _mysql_byte_exact(literal(routing_key)),
                            _mysql_byte_exact(SqlConversationLabel.value)
                            == _mysql_byte_exact(literal(host.host_id)),
                        )
                    deleted = cast(_RowCountResult, conversations.execute(delete_marker))
                    if deleted.rowcount == 1:
                        _upsert_prepared_labels(
                            conversations,
                            target_id,
                            {routing_key: host.host_id},
                            now_epoch(),
                            skip_pre_read=True,
                        )
                # Deferred archive skips the host runner stop only once no live runner remains.
                source.host_id = source.workspace = source.git_branch = None
                _bind_runner(source, None)
                return True

        return run_write_transaction(self._session_immediate, "handoff_archived_host", write)

    def clear_host_binding(
        self,
        conversation_id: str,
        *,
        expected_host_id: str | None = None,
        expected_sandbox_id: str | None = None,
        expected_runner_id: str | None = None,
        keep_runner: bool = False,
        clear_profile: bool = False,
        return_conversation: bool = True,
    ) -> Conversation | None:
        """
        NULL ``host_id``/``workspace``/``git_branch``/``runner_id`` together.

        Single-transaction full unbind — see
        :meth:`ConversationStore.clear_host_binding`. ``host_id`` and
        ``workspace`` are cleared together so the row never violates
        ``ck_conversations_workspace_required_for_host`` mid-update.

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param expected_host_id: When supplied, clear only if the current host
            still matches this identity; otherwise leave every binding field unchanged.
        :param expected_runner_id: When supplied, clear only if the current
            runner is still this one; otherwise leave every binding field unchanged.
        :param keep_runner: Leave ``runner_id`` in place and clear only the host fields.
        :param return_conversation: Set to false to skip loading the result and its labels.
        :returns: The current :class:`Conversation` if requested, otherwise ``None``.
        :raises ConversationNotFoundError: If no conversation row
            exists for ``conversation_id``.
        """

        if expected_host_id is not None:
            expected_host_id = uuid_to_bytes(expected_host_id).hex()

        def write(session: Session) -> SqlConversationMetadata:
            host = (
                session.get(
                    SqlHost, (current_workspace_id(), expected_host_id), with_for_update=True
                )
                if expected_host_id
                else None
            )

            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=True,
            )
            if meta is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            if expected_host_id is not None and meta.host_id != expected_host_id:
                return meta
            if expected_runner_id is not None and meta.runner_id != expected_runner_id:
                return meta
            if expected_sandbox_id is not None and (
                host is None or host.sandbox_id != expected_sandbox_id
            ):
                return meta
            if not clear_profile and meta.host_id is not None:
                with self._profile_label_session(session, read_only=True) as labels:
                    profiled = has_profile_reference(
                        _fetch_labels(labels, conversation_id, keys=PROFILE_LABEL_KEYS)
                    )
                host = session.get(SqlHost, (current_workspace_id(), meta.host_id))
                if profiled and host is not None and host.deleted_at is None:
                    return meta
            meta.host_id = None
            meta.workspace = None
            meta.git_branch = None
            if not keep_runner:
                _bind_runner(meta, None)
            return meta

        meta = run_write_transaction(self._session_immediate, "clear_host_binding", write)
        if not return_conversation:
            return None
        with self._conv_session("clear_host_binding") as ap_sess:
            ap_row = ap_sess.get(SqlConversation, (current_workspace_id(), conversation_id))
            if ap_row is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            labels = _fetch_labels(ap_sess, conversation_id)
        return _to_conversation(ap_row, meta, labels)

    def list_runner_session_statuses(
        self, runner_id: str, *, after: str | None = None, limit: int = 200
    ) -> list[tuple[str, str | None]]:
        """Page teardown candidates through the workspace/runner/session-ID index."""
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        statement = select(SqlConversationMetadata.id, SqlConversationMetadata.live_status).where(
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlConversationMetadata.runner_id == runner_id,
        )
        if after is not None:
            statement = statement.where(SqlConversationMetadata.id > after)
        statement = statement.order_by(SqlConversationMetadata.id).limit(limit)
        with self._session("list_runner_session_statuses") as session:
            rows = session.execute(statement).all()
        statuses: list[tuple[str, str | None]] = []
        for session_id, status in rows:
            try:
                decoded = decode_session_live_status(status) if status is not None else None
            except ValueError:
                # A newer replica's status must not discard the rest of this page.
                _logger.debug(
                    "Unknown live status %r for session %s during runner teardown",
                    status,
                    session_id,
                )
                decoded = None
            statuses.append((session_id, decoded))
        return statuses

    def get_runner_host_ids(self, runner_id: str) -> list[str]:
        """Resolve legacy runner-only clients through the existing runner index."""
        # One statement keeps a consistent snapshot during concurrent runner rotation.
        # Discovery has its own safety budget; mutation source lookups stay smaller.
        with self._session("resolve_runner_host") as session:
            rows = (
                session.execute(
                    select(SqlConversationMetadata.host_id)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.runner_id == runner_id,
                    )
                    .order_by(SqlConversationMetadata.id)
                    .limit(_RUNNER_HOST_LOOKUP_LIMIT + 1)
                )
                .scalars()
                .all()
            )
        host_ids = sorted({host_id for host_id in rows if host_id is not None})
        if len(host_ids) > 1:
            return host_ids[:2]
        if len(rows) > _RUNNER_HOST_LOOKUP_LIMIT:
            raise ValueError("Runner host lookup exceeds the safety limit; launch a new runner")
        return host_ids

    def touch_profile_runner_liveness(self, runner_id: str, now: int) -> None:
        def write(session: Session) -> None:
            ids = list(
                session.scalars(
                    select(SqlConversationMetadata.id)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.runner_id == runner_id,
                    )
                    .order_by(SqlConversationMetadata.id)
                    .limit(_RUNNER_HOST_LOOKUP_LIMIT + 1)
                    .with_for_update()
                )
            )
            if len(ids) > _RUNNER_HOST_LOOKUP_LIMIT:
                raise ValueError(
                    "Runner host lookup exceeds the safety limit; launch a new runner"
                )
            if ids:
                # Row locks retain each runner binding until its liveness stamp commits.
                session.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id.in_(ids),
                    )
                    .values(runner_last_seen=now)
                )

        run_write_transaction(self._session_immediate, "admit_profile_runner", write)

    @staticmethod
    def _runner_binding_candidates(session: Session, runner_id: str | None) -> list[Any]:
        # Apply residual host/source checks in Python after this indexed, bounded read.
        statement = select(
            SqlConversationMetadata.id,
            SqlConversationMetadata.host_id,
            SqlConversationMetadata.workspace,
            SqlConversationMetadata.git_branch,
        ).where(
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlConversationMetadata.runner_id == runner_id,
        )
        return list(
            session.execute(
                statement.order_by(SqlConversationMetadata.id).limit(_RUNNER_BINDING_LIMIT + 1)
            )
        )

    @contextmanager
    def _profile_label_session(
        self, metadata_session: Session, *, read_only: bool = False, operation: str | None = None
    ) -> Iterator[Session]:
        if self._conv_engine is self._engine:
            yield metadata_session
        else:
            session_maker = self._conv_session if read_only else self._conv_session_immediate
            operation = operation or (
                "check_profile_host_affinity" if read_only else "accept_sandbox_profile"
            )
            with session_maker(operation) as session:
                yield session

    @staticmethod
    def _accept_profile_labels(
        session: Session, conversation_id: str, snapshot: dict[str, Any]
    ) -> None:
        row = session.get(
            SqlConversation, (current_workspace_id(), conversation_id), with_for_update=True
        )
        if row is None:
            raise ConversationNotFoundError(f"conversation {conversation_id!r} does not exist")
        saved = profile_from_labels(
            _fetch_labels(session, conversation_id, keys=PROFILE_LABEL_KEYS)
        )
        if saved is not None:
            if not same_profile_identity(saved, snapshot):
                raise ValueError("A session's sandbox profile cannot be changed")
            return
        _upsert_prepared_labels(session, conversation_id, profile_labels(snapshot), now_epoch())

    def accept_sandbox_profile(self, conversation_id: str, snapshot: dict[str, Any]) -> None:
        run_write_transaction(
            self._conv_session_immediate,
            "accept_sandbox_profile",
            lambda session: self._accept_profile_labels(session, conversation_id, snapshot),
        )

    @staticmethod
    def _can_bind_profile_host(session: Session, previous_host: str | None, host_id: str) -> bool:
        if previous_host in (None, host_id):
            return True
        previous = session.get(SqlHost, (current_workspace_id(), previous_host))
        return previous is None or previous.deleted_at is not None

    def can_bind_profile_host(self, conversation_id: str, host_id: str) -> bool:
        host_id = uuid_to_bytes(host_id).hex()
        with self._session("check_profile_host_affinity") as session:
            meta = session.get(SqlConversationMetadata, (current_workspace_id(), conversation_id))
            return meta is not None and self._can_bind_profile_host(session, meta.host_id, host_id)

    def reassign_runner_with_host(
        self,
        conversation_id: str,
        host_id: str,
        runner_id: str | None,
        *,
        expected_runner_id: str | None,
        keep_hostless: bool = False,
        profile_snapshot: dict[str, Any] | None = None,
        launch_binding: Conversation | None = None,
    ) -> None:
        """Validate the source before accepting labels and transferring its binding."""
        host_id = uuid_to_bytes(host_id).hex()

        def write(session: Session) -> None:
            expected_project_id = self._live_binding_project(launch_binding, session)
            host = session.get(SqlHost, (current_workspace_id(), host_id), with_for_update=True)
            if host is None or host.deleted_at is not None:
                raise ValueError("The runner's host is no longer available")
            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=True,
            )
            if meta is None:
                raise ConversationNotFoundError(f"conversation {conversation_id!r} does not exist")
            if meta.runner_id != expected_runner_id or meta.host_id not in (None, host_id):
                raise ValueError("The session binding changed; retry the request")
            if expected_project_id is not None and meta.project_id != expected_project_id:
                raise ValueError("The session binding changed; retry the request")
            candidates = self._runner_binding_candidates(session, runner_id or expected_runner_id)
            source = next(
                (
                    row
                    for row in candidates
                    if row.host_id == host_id and row.id != conversation_id
                ),
                None,
            )
            if source is None:
                raise ValueError(
                    "Bind the replacement session before detaching the managed runner"
                )
            with self._runner_binding_scope(
                session, conversation_id, expected_project_id, launch_binding
            ) as (refusal, guarded_labels):
                if refusal is not None:
                    raise ValueError(
                        "The session binding or archive state changed; retry the request"
                    )
                if profile_snapshot is not None and guarded_labels is not None:
                    # A second immediate history transaction would wait on the guard's own.
                    self._accept_profile_labels(guarded_labels, conversation_id, profile_snapshot)
                elif profile_snapshot is not None:
                    with self._profile_label_session(session) as labels:
                        self._accept_profile_labels(labels, conversation_id, profile_snapshot)
                if runner_id is not None and not keep_hostless:
                    meta.host_id, meta.workspace, meta.git_branch = (
                        source.host_id,
                        source.workspace,
                        source.git_branch,
                    )
                _bind_runner(meta, runner_id)

        run_write_transaction(self._session_immediate, "rotate_profiled_runner", write)

    @staticmethod
    def _profile_host_binding(
        meta: SqlConversationMetadata, snapshot: dict[str, Any] | None
    ) -> ProfileHostBinding:
        return ProfileHostBinding(
            meta.id,
            meta.host_id,
            meta.workspace,
            meta.git_branch,
            meta.runner_id,
            encode_snapshot(snapshot) if snapshot else None,
            meta.host_id if snapshot else None,
        )

    def get_profile_host_binding(self, conversation_id: str) -> ProfileHostBinding:
        with self._conv_session("read_session_profile") as labels:
            snapshot = profile_from_labels(
                _fetch_labels(labels, conversation_id, keys=PROFILE_LABEL_KEYS)
            )
        with self._session("read_profile_host_binding") as session:
            meta = session.get(SqlConversationMetadata, (current_workspace_id(), conversation_id))
            if meta is None:
                raise ConversationNotFoundError(f"conversation {conversation_id!r} does not exist")
            return self._profile_host_binding(meta, snapshot)

    def get_profile_labels(self, conversation_ids: list[str]) -> dict[str, dict[str, str]]:
        with self._conv_session("read_host_session_profiles") as labels:
            return _fetch_labels_bulk(labels, conversation_ids, keys=PROFILE_LABEL_KEYS)

    def bind_profiled_host(
        self,
        conversation_id: str,
        host_id: str,
        workspace: str,
        snapshot: dict[str, Any],
        *,
        runner_id: str | None = None,
        git_branch: str | None = None,
        expected_binding: ProfileHostBinding | None = None,
        replace_stale_runner: bool = False,
        expected_runner_id: str | None = None,
        expected_host_id: str | None = None,
        launch_binding: Conversation | None = None,
    ) -> ProfileHostBinding:
        """Check a host pin under the metadata lock before accepting any profile labels."""
        host_id = uuid_to_bytes(host_id).hex()

        def write(session: Session) -> ProfileHostBinding:
            expected_project_id = self._live_binding_project(launch_binding, session)
            lock_host_for_binding(session, host_id)
            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=True,
            )
            if meta is None:
                raise ConversationNotFoundError(f"conversation {conversation_id!r} does not exist")
            if expected_host_id is not None and meta.host_id != expected_host_id:
                raise ConversationHostChangedError(
                    "The session binding changed; retry the request"
                )
            if not self._can_bind_profile_host(session, meta.host_id, host_id):
                raise ValueError("The session binding changed; retry the request")
            if expected_runner_id is not None and (
                meta.runner_id != expected_runner_id
                or (meta.host_id is not None and meta.host_id != host_id)
            ):
                # A deleted or unregistered host passes the profile-affinity check above,
                # but a launch holding the claim never replaces another host's binding.
                raise ValueError("The session binding changed; retry the request")
            if runner_id is not None and meta.runner_id is not None:
                if (
                    not replace_stale_runner
                    or expected_binding is None
                    or meta.host_id != host_id
                    or meta.runner_id != expected_binding.runner_id
                ):
                    raise ValueError("The session binding changed; retry the request")
                if runner_seen_is_fresh(meta.runner_last_seen):
                    raise ValueError(
                        "The previous runner is still connected; retry after disconnect"
                    )
            with self._profile_label_session(session) as labels:
                if expected_project_id is not None:
                    refusal = _factory_bind_refusal(
                        labels,
                        conversation_id,
                        launch_archived=launch_binding is not None and launch_binding.archived,
                        project_id=expected_project_id,
                    )
                    if meta.project_id != expected_project_id or refusal is not None:
                        raise ValueError("The session binding or archive state changed; retry")
                saved = profile_from_labels(
                    _fetch_labels(labels, conversation_id, keys=PROFILE_LABEL_KEYS)
                )
                previous = self._profile_host_binding(meta, saved)
                if expected_binding is not None and previous != expected_binding:
                    raise ValueError("The session binding changed; retry the request")
                self._accept_profile_labels(labels, conversation_id, snapshot)
                if (
                    git_branch is not None
                    or meta.host_id != host_id
                    or meta.workspace != workspace
                ):
                    meta.git_branch = git_branch
                meta.host_id, meta.workspace = host_id, workspace
                if runner_id is not None:
                    _bind_runner(meta, runner_id)
                    meta.runner_last_seen = None
            return previous

        return run_write_transaction(self._session_immediate, "bind_profiled_host", write)

    def rollback_profiled_host(
        self, previous: ProfileHostBinding, *, expected_host_id: str, expected_runner_id: str
    ) -> bool:
        expected_host_id = uuid_to_bytes(expected_host_id).hex()

        def write(session: Session) -> bool:
            previous_host = (
                session.get(
                    SqlHost, (current_workspace_id(), previous.host_id), with_for_update=True
                )
                if previous.host_id is not None
                else None
            )
            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), previous.session_id),
                with_for_update=True,
            )
            if meta is None:
                return False
            if meta.host_id != expected_host_id or meta.runner_id != expected_runner_id:
                return (meta.host_id, meta.workspace, meta.git_branch, meta.runner_id) == (
                    previous.host_id,
                    previous.workspace,
                    previous.git_branch,
                    previous.runner_id,
                )
            if previous.host_id is not None and (
                previous_host is None or previous_host.deleted_at is not None
            ):
                # A removed source host cannot be restored; leave the session
                # unbound so a failed transfer can be retried.
                meta.host_id = meta.workspace = meta.git_branch = None
                _bind_runner(meta, None)
            else:
                meta.host_id, meta.workspace, meta.git_branch = (
                    previous.host_id,
                    previous.workspace,
                    previous.git_branch,
                )
                _bind_runner(meta, previous.runner_id)
            # Split databases retain the accepted reference if metadata rolls back;
            # deleting it first could leave a live binding without its profile.
            if previous.profile_snapshot is None and self._conv_engine is self._engine:
                with self._profile_label_session(session) as labels:
                    labels.execute(
                        delete(SqlConversationLabel).where(
                            SqlConversationLabel.workspace_id == current_workspace_id(),
                            SqlConversationLabel.conversation_id == previous.session_id,
                            SqlConversationLabel.key.in_(PROFILE_LABEL_KEYS),
                        )
                    )
            return True

        return run_write_transaction(self._session_immediate, "rollback_profiled_host", write)

    def rollback_runner_reassignment(
        self,
        previous: Conversation,
        *,
        expected_runner_id: str,
        expected_host_id: str | None,
    ) -> bool:
        """Undo a failed rotation without erasing a newer binding or the last host link."""

        def write(session: Session) -> bool:
            hosts = {
                host_id: session.get(
                    SqlHost, (current_workspace_id(), host_id), with_for_update=True
                )
                for host_id in sorted(
                    {value for value in (previous.host_id, expected_host_id) if value}
                )
            }
            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), previous.id),
                with_for_update=True,
            )
            if meta is None:
                raise ConversationNotFoundError(f"conversation {previous.id!r} does not exist")
            if meta.runner_id != expected_runner_id or meta.host_id != expected_host_id:
                return False
            if meta.host_id is not None:
                candidates = self._runner_binding_candidates(session, expected_runner_id)
                if not any(
                    row.host_id == expected_host_id and row.id != previous.id for row in candidates
                ):
                    return False
            if previous.runner_id is not None:
                previous_host = hosts.get(previous.host_id) if previous.host_id else None
                if previous_host is not None and previous_host.deleted_at is not None:
                    return False
                meta.host_id = previous.host_id
                meta.workspace = previous.workspace
                meta.git_branch = previous.git_branch
            _bind_runner(meta, previous.runner_id)
            return True

        return run_write_transaction(self._session_immediate, "rollback_profiled_runner", write)

    def list_host_ids_for_runner(self, runner_id: str) -> set[str]:
        """Read the runner's host ids from metadata alone, in keyset pages of the runner index."""
        host_ids: set[str] = set()
        after: str | None = None
        while True:
            # Filter null hosts here: a host_id predicate lets the planner pick the host index.
            query = (
                select(SqlConversationMetadata.id, SqlConversationMetadata.host_id)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.runner_id == runner_id,
                )
                .order_by(SqlConversationMetadata.id)
                .limit(_RUNNER_HOST_PAGE_SIZE)
            )
            if after is not None:
                query = query.where(
                    keyset_after(
                        self._engine.dialect.name, (SqlConversationMetadata.id,), (after,)
                    )
                )
            with self._session("list_runner_host_ids") as session:
                rows = session.execute(query).all()
            host_ids.update(host_id for _, host_id in rows if host_id is not None)
            if len(rows) < _RUNNER_HOST_PAGE_SIZE:
                return host_ids
            after = rows[-1][0]

    def list_conversations_by_runner_id(
        self,
        runner_id: str,
        *,
        limit: int | None = None,
        after: str | None = None,
        label_keys: tuple[str, ...] | None = None,
    ) -> list[Conversation]:
        """
        Return the conversations bound to the given ``runner_id``.

        :param runner_id: Runner identifier, e.g.
            ``"runner_token_a1b2c3d4..."``.
        :param limit: The maximum number of conversations to return, taking the first
            ones by id, in id order, e.g. ``51``. ``None`` returns all of them.
        :param after: Exclusive session-id cursor for bounded recovery scans.
        :param label_keys: Exact label keys to hydrate; ``None`` loads all labels.
        :returns: List of :class:`Conversation` entities.
        """
        if not bounded_store_reads_enabled():
            query = select(SqlConversationMetadata).where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.runner_id == runner_id,
            )
            if after is not None:
                query = query.where(SqlConversationMetadata.id > after)
            if limit is not None:
                query = query.order_by(SqlConversationMetadata.id).limit(limit)
            with self._session("list_conversations_by_runner_id") as session:
                meta_rows = session.execute(query).scalars().all()
            if not meta_rows:
                return []
            conv_ids = [m.id for m in meta_rows]
            meta_by_id = {m.id: m for m in meta_rows}
            with self._conv_session("list_conversations_by_runner_id") as ap_sess:
                ap_rows = (
                    ap_sess.execute(
                        select(SqlConversation).where(
                            SqlConversation.workspace_id == current_workspace_id(),
                            SqlConversation.id.in_(conv_ids),
                        )
                    )
                    .scalars()
                    .all()
                )
                # Hydrate labels (one batched query, no N+1): the runner
                # session-init envelope is built from ``conversation.labels``, and
                # the reconnect path (``_on_runner_connect``) sources its
                # conversations here. Without this the envelope ships empty labels,
                # so fork directives (carry-history / source transcript) never reach
                # the runner and a forked native session launches without history.
                labels_by_conv = _fetch_labels_bulk(ap_sess, conv_ids, keys=label_keys)
            if limit is not None:
                position = {conv_id: index for index, conv_id in enumerate(conv_ids)}
                ap_rows = sorted(ap_rows, key=lambda row: position[row.id])
            return [
                _to_conversation(r, meta_by_id.get(r.id), labels_by_conv.get(r.id, {}))
                for r in ap_rows
            ]

        if limit is not None and limit <= 0:
            return []
        workspace_id = current_workspace_id()
        meta_rows_paged: list[SqlConversationMetadata] = []
        cursor = after
        while True:
            page_size = (
                _RUNNER_SESSIONS_PAGE_SIZE
                if limit is None
                else min(_RUNNER_SESSIONS_PAGE_SIZE, limit - len(meta_rows_paged))
            )
            with self._session("list_conversations_by_runner_id") as session:
                dialect_name = session.get_bind().dialect.name
                query = (
                    select(SqlConversationMetadata)
                    .with_hint(
                        SqlConversationMetadata,
                        "FORCE INDEX (ix_conversation_metadata_runner_id)",
                        dialect_name="mysql",
                    )
                    .where(
                        SqlConversationMetadata.workspace_id == workspace_id,
                        SqlConversationMetadata.runner_id == runner_id,
                    )
                )
                if cursor is not None:
                    query = query.where(
                        keyset_after(dialect_name, (SqlConversationMetadata.id,), (cursor,))
                    )
                query = query.order_by(SqlConversationMetadata.id).limit(page_size)
                page = list(session.execute(query).scalars().all())
            meta_rows_paged.extend(page)
            if len(page) < page_size or (limit is not None and len(meta_rows_paged) >= limit):
                break
            cursor = page[-1].id
        if not meta_rows_paged:
            return []
        conv_ids = [m.id for m in meta_rows_paged]
        meta_by_id = {m.id: m for m in meta_rows_paged}
        result: list[Conversation] = []
        for start in range(0, len(conv_ids), _RUNNER_SESSIONS_ID_CHUNK_SIZE):
            id_chunk = conv_ids[start : start + _RUNNER_SESSIONS_ID_CHUNK_SIZE]
            with self._conv_session("list_conversations_by_runner_id") as ap_sess:
                ap_rows = (
                    ap_sess.execute(
                        select(SqlConversation)
                        .with_hint(SqlConversation, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                        .where(
                            SqlConversation.workspace_id == workspace_id,
                            SqlConversation.id.in_(id_chunk),
                        )
                    )
                    .scalars()
                    .all()
                )
            ap_by_id = {row.id: row for row in ap_rows}
            found_ids = [conv_id for conv_id in id_chunk if conv_id in ap_by_id]
            labels_by_conv = _fetch_runner_session_labels(
                lambda: self._conv_session("list_conversations_by_runner_id"),
                found_ids,
                keys=label_keys,
            )
            for conv_id in found_ids:
                result.append(
                    _to_conversation(
                        ap_by_id[conv_id], meta_by_id.get(conv_id), labels_by_conv.get(conv_id, {})
                    )
                )
        return result

    def set_host_id(
        self,
        conversation_id: str,
        host_id: str,
        workspace: str | None = None,
        git_branch: str | None = None,
        *,
        expected_runner_id: str | None = None,
        expected_host_id: str | None = None,
    ) -> Conversation:
        """
        Set the host that launched (or should launch) the runner.

        Last-write-wins — mirrors :meth:`replace_runner_id` — unless
        an expected runner or host is set.

        ``workspace`` is updated together with ``host_id`` when
        provided so the row never violates
        ``ck_conversations_workspace_required_for_host`` mid-update.
        Callers that already populated ``workspace`` at session
        create can pass ``None`` to leave it untouched.

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param host_id: Host identifier, e.g.
            ``"host_a1b2c3d4..."``.
        :param workspace: Optional canonical absolute workspace
            path to set alongside ``host_id``, e.g.
            ``"/Users/corey/projects/myapp"``. ``None`` (default)
            leaves the existing workspace value untouched —
            useful when the workspace was set at session create.
        :param git_branch: Optional git branch checked out in a
            server-created worktree, e.g. ``"feature/login"``. Set
            together with ``host_id``/``workspace`` when binding an
            existing session to a freshly created worktree (the fork
            resume path). ``None`` preserves the branch on the same
            host/workspace, but clears it when the host or an explicitly
            supplied workspace changes.
        :param expected_runner_id: Bind only while the session's runner is
            still this one and it has no other host, checked under the row lock.
        :param expected_host_id: Preserve a concurrent move by checking the locked host binding.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            exists for ``conversation_id``.
        :raises ValueError: If an expected runner or host no longer matches the binding.
        :raises IntegrityError: If the resulting row violates
            ``ck_conversations_workspace_required_for_host`` (i.e.
            ``host_id`` is being set on a row with no ``workspace``
            and the caller did not supply one).
        """

        def write(session: Session) -> SqlConversationMetadata:
            lock_host_for_binding(session, host_id)
            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=True,
            )
            if meta is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            if expected_host_id is not None and meta.host_id != expected_host_id:
                raise ConversationHostChangedError(
                    "The session binding changed; retry the request"
                )
            if expected_runner_id is not None and (
                meta.runner_id != expected_runner_id
                or (meta.host_id is not None and meta.host_id != host_id)
            ):
                raise ValueError("The session binding changed; retry the request")
            if meta.host_id is not None and meta.host_id != host_id:
                with self._profile_label_session(session, read_only=True) as labels:
                    profiled = has_profile_reference(
                        _fetch_labels(labels, conversation_id, keys=PROFILE_LABEL_KEYS)
                    )
                if profiled and not self._can_bind_profile_host(session, meta.host_id, host_id):
                    raise ValueError("A profiled session cannot be moved to a different host")
            binding_changed = meta.host_id != host_id or (
                workspace is not None and meta.workspace != workspace
            )
            meta.host_id = host_id
            if workspace is not None:
                meta.workspace = workspace
            if git_branch is not None or binding_changed:
                meta.git_branch = git_branch
            return meta

        meta = run_write_transaction(self._session_immediate, "set_host_id", write)
        with self._conv_session("set_host_id") as ap_sess:
            ap_row = ap_sess.get(SqlConversation, (current_workspace_id(), conversation_id))
            if ap_row is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            labels = _fetch_labels(ap_sess, conversation_id)
        return _to_conversation(ap_row, meta, labels)

    def set_external_session_id(
        self,
        conversation_id: str,
        value: str,
    ) -> Conversation:
        """
        Persist the runtime-native session id this conversation wraps.

        Idempotent on same-value writes; raises ``ValueError`` on
        attempted overwrite of an existing different value. See
        :meth:`ConversationStore.set_external_session_id` for the
        full contract.

        :param conversation_id: Conversation to update, e.g.
            ``"conv_abc123"``.
        :param value: Runtime-native session id, e.g.
            ``"a1b2c3d4-..."``.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            exists for ``conversation_id``.
        :raises ValueError: If the row already has a different
            ``external_session_id``.
        """
        updated_at = now_epoch()

        def update_metadata(session: Session) -> tuple[SqlConversationMetadata, bool]:
            meta_query = select(SqlConversationMetadata).where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == conversation_id,
            )
            if self._meta_supports_for_update:
                meta_query = meta_query.with_for_update()
            meta = session.scalar(meta_query)
            if meta is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            existing = meta.external_session_id
            if existing is not None and existing != value:
                raise ValueError(
                    f"conversation {conversation_id!r} already has "
                    f"external_session_id={existing!r}; refusing to "
                    f"overwrite with {value!r}",
                )
            changed = existing != value
            if changed:
                meta.external_session_id = value
            return meta, changed

        meta, changed = run_write_transaction(
            self._session_immediate,
            "set_external_session_id_metadata",
            update_metadata,
        )

        def update_ap(ap_sess: Session) -> tuple[SqlConversation, dict[str, str]]:
            ap_row = ap_sess.get(SqlConversation, (current_workspace_id(), conversation_id))
            if ap_row is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            if changed:
                ap_row.updated_at = updated_at
            labels = _fetch_labels(ap_sess, conversation_id)
            return ap_row, labels

        ap_row, labels = run_write_transaction(
            self._conv_session_immediate,
            "set_external_session_id_conversation",
            update_ap,
        )
        return _to_conversation(ap_row, meta, labels)

    def create_session_with_agent(
        self,
        *,
        agent_id: str,
        agent_name: str,
        agent_bundle_location: str,
        agent_description: str | None,
        title: str | None = None,
        labels: dict[str, str] | None = None,
        reasoning_effort: str | None = None,
        model_override: str | None = None,
        workspace: str | None = None,
        git_branch: str | None = None,
        terminal_launch_args: list[str] | None = None,
        parent_conversation_id: str | None = None,
        runner_id: str | None = None,
        project_id: str | None = None,
        host_id: str | None = None,
        inference_snapshot: dict[str, Any] | None = None,
        created_by: str | None = None,
        fence_project: ProjectFence = False,
    ) -> CreatedSession:
        """
        Insert a conversation row and session-scoped agent.

        The AP conversation phase commits before the Omnigent agent and
        metadata phase. Each transaction retries independently on CRDB;
        the split databases cannot provide one atomic commit across both.

        :param agent_id: Pre-generated agent id, e.g.
            ``"ag_abc123"``.
        :param agent_name: Human-readable agent name from the
            uploaded spec, e.g. ``"code-assistant"``.
        :param agent_bundle_location: Artifact-store key for the
            uploaded bundle, e.g. ``"ag_abc123/a1b2c3d4"``.
        :param agent_description: Optional spec description.
            ``None`` when the spec omits it.
        :param title: Optional session title, e.g.
            ``"debugging auth flow"``.
        :param labels: Optional initial guardrails labels,
            e.g. ``{"env": "test"}``. ``None`` writes no labels.
        :param reasoning_effort: Optional per-session
            reasoning-effort hint, e.g. ``"high"``. ``None``
            means use the agent default.
        :param workspace: Optional starting cwd to record on the
            session for display, e.g.
            ``"/Users/corey/projects/myapp"``. CLI-launched
            sessions populate this with ``os.getcwd()``;
            multipart bundle uploads from the Web UI may pass
            ``None`` — but only when ``host_id`` is also unset (the
            ``ck_conversations_workspace_required_for_host``
            constraint requires the pair).
        :param git_branch: Optional branch associated with ``workspace``.
        :param terminal_launch_args: Optional pass-through CLI args
            for a native terminal wrapper (claude / codex), e.g.
            ``["--dangerously-skip-permissions"]``. ``None`` leaves
            the column NULL.
        :param parent_conversation_id: Optional parent conversation
            id, e.g. ``"conv_parent1"``. When set, the new session
            is a sub-agent child of that conversation
            (``kind="sub_agent"``) and inherits its spawn-tree root.
            ``None`` creates a top-level session.
        :param runner_id: Optional runner binding to persist at
            creation time, e.g. ``"runner_abc123"``. Child sessions
            inherit the parent's binding through this field so
            runner dispatch remains explicit in store state.
        :param host_id: Optional external host the session binds to,
            e.g. ``"host_a1b2c3d4..."``. Persisted at creation so a
            bundled create with a caller-supplied host can launch a
            runner on it, mirroring the JSON create path. Requires a
            non-``None`` ``workspace``.
        :param created_by: Identity of the creating user, recorded on the
            session-scoped agent so its code can only be mutated by the
            owner. ``None`` in single-user mode.
        :returns: A :class:`CreatedSession` with both entities.
        :raises ConversationNotFoundError: If
            ``parent_conversation_id`` is set but no such
            conversation exists.
        """
        fence_options: ProjectFenceOptions = (
            {"fence_project": fence_project} if fence_project else {}
        )
        return self._create_session_with_agent_with_id(
            generate_conversation_id(),
            agent_id=agent_id,
            agent_name=agent_name,
            agent_bundle_location=agent_bundle_location,
            agent_description=agent_description,
            title=title,
            labels=labels,
            reasoning_effort=reasoning_effort,
            model_override=model_override,
            workspace=workspace,
            git_branch=git_branch,
            terminal_launch_args=terminal_launch_args,
            parent_conversation_id=parent_conversation_id,
            runner_id=runner_id,
            project_id=project_id,
            host_id=host_id,
            inference_snapshot=inference_snapshot,
            created_by=created_by,
            **fence_options,
        )

    def _create_session_with_agent_with_id(
        self,
        conversation_id: str,
        *,
        agent_id: str,
        agent_name: str,
        agent_bundle_location: str,
        agent_description: str | None,
        title: str | None = None,
        labels: dict[str, str] | None = None,
        reasoning_effort: str | None = None,
        model_override: str | None = None,
        workspace: str | None = None,
        git_branch: str | None = None,
        terminal_launch_args: list[str] | None = None,
        parent_conversation_id: str | None = None,
        runner_id: str | None = None,
        project_id: str | None = None,
        host_id: str | None = None,
        inference_snapshot: dict[str, Any] | None = None,
        created_by: str | None = None,
        fence_project: ProjectFence = False,
    ) -> CreatedSession:
        """Body of :meth:`create_session_with_agent` under a caller-supplied
        ``conversation_id``. The public method generates a fresh id; this seam
        lets a subclass inject one (MAS's WHS-homed store injects the WHS node id)."""
        from omnigent.stores.conversation_store import ConversationNotFoundError

        now = now_epoch()
        encoded_overrides = _encode_session_overrides(
            {
                "reasoning_effort": reasoning_effort,
                "model_override": model_override,
            }
        )
        encoded_inference_snapshot = (
            json.dumps(inference_snapshot) if inference_snapshot is not None else None
        )
        prepared_labels = _prepare_label_updates(labels) if labels else {}

        # Conversation + labels go to AP; agent + metadata go to Omnigent.
        # Get parent root_id from AP first.
        root_conversation_id: str | None = None
        if parent_conversation_id is not None:
            with self._conv_session("create_session_with_agent") as ap_sess:
                parent_row = ap_sess.get(
                    SqlConversation, (current_workspace_id(), parent_conversation_id)
                )
                if parent_row is None:
                    raise ConversationNotFoundError(
                        f"parent conversation {parent_conversation_id!r} does not exist"
                    )
                root_conversation_id = parent_row.root_conversation_id
                role_labels = _fetch_labels(
                    ap_sess,
                    parent_conversation_id,
                    keys=(PROJECT_IDENTITY_LABEL_KEY, ROLE_APPROVAL_REQUIRED_LABEL_KEY),
                )
                if role_labels:
                    prepared_labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] = "1"
            if inference_snapshot is None:
                parent_meta = self._get_meta(parent_conversation_id)
                encoded_inference_snapshot = (
                    parent_meta.inference_snapshot if parent_meta else None
                )

        _validate_inference_snapshot(encoded_inference_snapshot)

        def insert_ap(ap_sess: Session) -> SqlConversation:
            conversation_row = _new_session_conversation_row(
                conversation_id,
                now,
                title,
                parent_conversation_id=parent_conversation_id,
                root_conversation_id=root_conversation_id,
                agent_id=agent_id,
                session_overrides=encoded_overrides,
            )
            ap_sess.add(conversation_row)
            if prepared_labels:
                _upsert_prepared_labels(ap_sess, conversation_id, prepared_labels, now)
            return conversation_row

        conversation_row = run_write_transaction(
            self._conv_session_immediate,
            "create_session_with_agent_conversation",
            insert_ap,
        )

        def insert_metadata(
            session: Session,
        ) -> tuple[SqlConversationMetadata, SqlAgent]:
            if fence_project:
                require_project_for_filing(session, project_id, fence_project=fence_project)
            lock_host_for_binding(session, host_id)
            agent_row = _new_session_agent_row(
                created_by=created_by,
                agent_id=agent_id,
                agent_name=agent_name,
                agent_bundle_location=agent_bundle_location,
                agent_description=agent_description,
                now=now,
            )
            meta_row = _new_session_metadata_row(
                conversation_id,
                parent_conversation_id=parent_conversation_id,
                runner_id=runner_id,
                project_id=project_id,
                workspace=workspace,
                git_branch=git_branch,
                terminal_launch_args=terminal_launch_args,
                host_id=host_id,
                inference_snapshot=encoded_inference_snapshot,
            )
            session.add(agent_row)
            session.add(meta_row)
            return meta_row, agent_row

        try:
            meta_row, agent_row = run_write_transaction(
                self._session_immediate,
                "create_session_with_agent_metadata",
                insert_metadata,
            )
        except OmnigentError:
            self._discard_unbound_conversation(conversation_id)
            raise

        return _created_session_from_rows(
            conversation_row,
            meta_row,
            agent_row,
            prepared_labels,
        )

    def fork_conversation(
        self,
        source_conversation_id: str,
        *,
        title: str | None = None,
        agent_id: str | None = None,
        cloned_agent_name: str | None = None,
        cloned_agent_bundle_location: str | None = None,
        cloned_agent_description: str | None = None,
        copy_model_settings: bool = True,
        copy_terminal_launch_args: bool = True,
        copy_inference_snapshot: bool = True,
        override_model_override: str | None = None,
        override_model_override_set: bool = False,
        override_reasoning_effort: str | None = None,
        override_reasoning_effort_set: bool = False,
        override_terminal_launch_args: list[str] | None = None,
        override_terminal_launch_args_set: bool = False,
        dropped_label_keys: frozenset[str] = frozenset(),
        extra_labels: dict[str, str] | None = None,
        carry_history_into_native: bool = False,
        resume_source_native_session: bool = True,
        presentation_labels: dict[str, str] | None = None,
        up_to_response_id: str | None = None,
        before_item_id: str | None = None,
        copy_items: bool = True,
        copy_journal: bool = True,
        continue_source: bool = False,
        project_id: str | None = None,
        file_id_map: Mapping[str, str] | None = None,
        created_by: str | None = None,
        conversation_id: str | None = None,
        side_chat_parent_id: str | None = None,
        forked_by_owner: bool | None = None,
        max_copied_items: int | None = None,
        fence_project: ProjectFence = False,
    ) -> Conversation:
        """
        Deep-copy a conversation and its items into a new conversation.

        Reads the source conversation and all its items in one
        transaction, creates a new top-level ``SqlConversation``
        (``kind="default"``, ``parent_conversation_id=None``)
        with the source's ``reasoning_effort``,
        ``terminal_launch_args``, and (unless overridden)
        ``agent_id``, copies each item with a fresh ID and position
        while preserving its original timestamp, and inserts FTS records
        for each copied item. Identity-bound
        columns (``external_session_id``, ``workspace``,
        ``git_branch``) are deliberately NOT copied — a fork is a
        fresh session that re-binds those on its own launch. Source
        ``workspace_missing`` errors become notices about that old binding.
        Labels are copied EXCEPT instance-scoped ones
        (:data:`_INSTANCE_SCOPED_LABEL_KEYS` — native bridge ids,
        context metrics), which belong to the source's running instance
        and would mis-route or mis-display on the clone.
        When the source had a ``workspace`` — or is a runner-bound native
        session whose workspace metadata was lost — the fork is additionally
        stamped with ``FORK_SOURCE_LABEL_KEY`` (value = source id) so the
        unbound clone reports offline until it rebinds a directory (see
        :class:`SessionConnectivity`).

        :param source_conversation_id: ID of the conversation to
            fork, e.g. ``"conv_abc123"``.
        :param title: Title for the new conversation. When
            ``None``, defaults to ``"Fork of <source_title>"``
            (or ``"Fork of <source_id>"`` when the source has no
            title).
        :param agent_id: Agent ID to bind the fork to. When ``None``,
            the fork inherits the source's ``agent_id``. With
            ``cloned_agent_bundle_location`` set, a fresh agent row is
            created with this id; otherwise it must name an existing
            agent, whose ``session_id`` is repointed at the fork.
        :param cloned_agent_name: Name for the cloned agent row.
            Required when ``cloned_agent_bundle_location`` is set.
        :param cloned_agent_bundle_location: When set, clone this
            bundle into a new session-scoped agent row (id
            ``agent_id``) in the same Omnigent transaction as the fork
            metadata. ``None`` keeps the legacy bind-existing behavior.
        :param cloned_agent_description: Optional description for the
            cloned agent row. Ignored unless
            ``cloned_agent_bundle_location`` is set.
        :param copy_model_settings: When ``True`` (default), copy the
            source's ``model_override`` and ``reasoning_effort``. When
            ``False``, both are left ``None`` so the fork falls back to
            the bound agent's defaults — used when the fork switches to
            an agent in a different provider family, where the source's
            model id is meaningless (a model is provider-bound).
        :param copy_inference_snapshot: When ``True`` (default), the fork
            keeps the source's saved provider binding. When ``False``, it has
            none and resolves its provider like a new session: used when the
            fork binds another agent, whose provider may differ.
        :param override_model_override: Explicit ``model_override`` for the
            fork, applied only when ``override_model_override_set`` is
            ``True`` — then it supersedes the ``copy_model_settings`` copy
            (a value pins that model; ``None`` clears to the agent default).
        :param override_model_override_set: Whether the caller chose an
            explicit ``model_override`` (the fork dialog's model picker).
            ``False`` (default) inherits per ``copy_model_settings``.
        :param override_reasoning_effort: Explicit ``reasoning_effort`` for
            the fork, applied only when ``override_reasoning_effort_set`` is
            ``True``.
        :param override_reasoning_effort_set: Whether the caller chose an
            explicit ``reasoning_effort``. ``False`` (default) inherits per
            ``copy_model_settings``.
        :param override_terminal_launch_args: Explicit
            ``terminal_launch_args`` for the fork (e.g. the permission-mode
            selector's ``["--permission-mode", "auto"]``), applied only when
            ``override_terminal_launch_args_set`` is ``True`` — then it
            supersedes the ``copy_terminal_launch_args`` copy (``[]`` clears
            them, ``None`` also clears).
        :param override_terminal_launch_args_set: Whether the caller chose
            explicit launch args. ``False`` (default) inherits per
            ``copy_terminal_launch_args``.
        :param dropped_label_keys: Source labels to NOT copy onto the fork,
            beyond the always-dropped instance-scoped set. The fork route
            passes the permission-mode / codex-bypass label keys here when
            the dialog picks explicit launch args, so the stale copied label
            can't shadow the freshly chosen mode.
        :param extra_labels: Labels to stamp on the fork AFTER the copy /
            drop / presentation-label logic, so a deliberate opt-in wins over
            the always-drop rule. The fork route passes the DANGEROUS
            ``codex_native.bypass_sandbox`` label here when the dialog's
            approval selector explicitly re-arms bypass — the only path that
            sets it, since the source's own bypass label is always dropped.
        :param carry_history_into_native: When ``True``, stamp
            :data:`FORK_CARRY_HISTORY_LABEL_KEY` on the fork so a native
            target harness rebuilds its transcript instead of starting
            fresh. Set by the route only for native targets whose harness can
            replay fork history.
        :param resume_source_native_session: When ``True`` (default), a
            full fork of a source with a native session stamps
            :data:`FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY` so the runner
            clones the source's local native transcript. ``False`` on a
            cross-family agent switch: the source's native transcript is
            the wrong format for the target harness, so the directive is
            skipped and the runner builds the native transcript from the
            copied Omnigent items instead.
        :param presentation_labels: When not ``None``, drop the source's
            ``omnigent.ui`` / ``omnigent.wrapper`` labels from the clone
            and apply these instead, so the clone's Web UI mode matches the
            switched-to TARGET harness (native → ``{ui: terminal, wrapper:
            ...}``; SDK → ``{}``). ``None`` keeps the copied labels (same-
            agent fork).
        :param up_to_response_id: When set, copy only the items up to and
            including the last item of this response (by position), e.g.
            ``"resp_abc123"`` — a "fork from this response" truncation.
            A truncated fork skips the
            :data:`FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY` directive so a
            native target rebuilds its transcript from the truncated
            items (the carry-history fork-rebuild path) instead of
            resuming the source's full native transcript; when the
            response is the source's last one the copy is equivalent to a
            full fork, so the directive is kept. ``None`` (default)
            copies the full history.
        :param before_item_id: When set, copy only the items positioned
            before this item, e.g. ``"msg_abc123"``; the item and everything
            after it are dropped. Always a truncation, so the
            external-session directive is skipped. Mutually exclusive with
            *up_to_response_id*.
        :param copy_items: ``False`` copies no items at all, whatever the
            source holds when the fork commits. A truncation; exclusive with
            both cutoffs.
        :param copy_journal: ``False`` leaves the source's journal behind, so
            the fork starts with none, e.g. an automation run's copy of its
            source session, which plans its own work.
        :param continue_source: Also copy the source's workspace and branch,
            its host (in the same write that creates the fork, holding the
            host row lock; a deleted host is not copied), its routing
            switches and its workspace-file sharing, for a same-owner
            continuation of the source's work.
        :param project_id: First-class project to file the fork into
            (``metadata.project_id``), or ``None`` (default) to leave it
            unfiled. The caller resolves whether the fork keeps the
            source's project — projects are owner-private, so the route
            passes the source's id only when the forker owns it.
        :param file_id_map: Source file id → fork-owned file id for the
            session-scoped file resources the caller copies into the fork.
            Copied items referencing a mapped id are rewritten to the
            fork's copy; ``None`` or empty copies every payload verbatim.
        :param created_by: Identity of the forking user, recorded on the
            cloned session-scoped agent (when a clone is created) so its
            code can only be mutated by the owner. ``None`` in single-user
            mode, or when the fork binds an existing agent (no clone).
        :param conversation_id: Id for the fork, chosen by a caller that must
            be able to remove it even if this call is interrupted; ``None``
            generates one.
        :param side_chat_parent_id: The session whose Workspace rail lists the
            fork as a side chat, e.g. ``"conv_abc123"``; written with the fork's
            metadata. Its copied items get ids starting with the fork's first
            ``SIDE_CHAT_COPY_ID_PREFIX_LEN`` id characters, so the side chat can
            hide them.
        :param forked_by_owner: Whether the forking user owns the source's tree,
            decided by the caller while Mac Chrome provenance is tracked. ``False``
            gives the fork the foreign-input mark, since its history is another
            person's input; ``True`` marks it only when the source's root is
            marked. Either way the fork is tracked when the source's root is.
            ``None`` (tracking off) reads nothing beyond the source's own labels,
            so only a fork of a root keeps its tracked stamp.
        :param max_copied_items: Most items the fork may copy, e.g. ``20000``.
            Counted with one read of at most this many rows plus one, before any item
            is loaded; a longer history raises instead of being copied in part.
            ``None`` copies all of it.
        :returns: The newly created :class:`Conversation`.
        :raises LookupError: If no conversation with
            *source_conversation_id* exists.
        :raises ValueError: If *up_to_response_id* is set but no item in
            the source conversation has that ``response_id``, if the history to
            copy has more than *max_copied_items* items, if
            *before_item_id* names no source item, or if both are set.
        """
        fence_options: ProjectFenceOptions = (
            {"fence_project": fence_project} if fence_project else {}
        )
        return self._fork_conversation_with_id(
            conversation_id or generate_conversation_id(),
            source_conversation_id,
            title=title,
            agent_id=agent_id,
            cloned_agent_name=cloned_agent_name,
            cloned_agent_bundle_location=cloned_agent_bundle_location,
            cloned_agent_description=cloned_agent_description,
            copy_model_settings=copy_model_settings,
            copy_terminal_launch_args=copy_terminal_launch_args,
            copy_inference_snapshot=copy_inference_snapshot,
            override_model_override=override_model_override,
            override_model_override_set=override_model_override_set,
            override_reasoning_effort=override_reasoning_effort,
            override_reasoning_effort_set=override_reasoning_effort_set,
            override_terminal_launch_args=override_terminal_launch_args,
            override_terminal_launch_args_set=override_terminal_launch_args_set,
            dropped_label_keys=dropped_label_keys,
            extra_labels=extra_labels,
            carry_history_into_native=carry_history_into_native,
            resume_source_native_session=resume_source_native_session,
            presentation_labels=presentation_labels,
            up_to_response_id=up_to_response_id,
            before_item_id=before_item_id,
            copy_items=copy_items,
            copy_journal=copy_journal,
            continue_source=continue_source,
            project_id=project_id,
            file_id_map=file_id_map,
            created_by=created_by,
            side_chat_parent_id=side_chat_parent_id,
            forked_by_owner=forked_by_owner,
            max_copied_items=max_copied_items,
            **fence_options,
        )

    def _fork_conversation_with_id(
        self,
        conversation_id: str,
        source_conversation_id: str,
        *,
        title: str | None = None,
        agent_id: str | None = None,
        cloned_agent_name: str | None = None,
        cloned_agent_bundle_location: str | None = None,
        cloned_agent_description: str | None = None,
        copy_model_settings: bool = True,
        copy_terminal_launch_args: bool = True,
        copy_inference_snapshot: bool = True,
        override_model_override: str | None = None,
        override_model_override_set: bool = False,
        override_reasoning_effort: str | None = None,
        override_reasoning_effort_set: bool = False,
        override_terminal_launch_args: list[str] | None = None,
        override_terminal_launch_args_set: bool = False,
        dropped_label_keys: frozenset[str] = frozenset(),
        extra_labels: dict[str, str] | None = None,
        carry_history_into_native: bool = False,
        resume_source_native_session: bool = True,
        presentation_labels: dict[str, str] | None = None,
        up_to_response_id: str | None = None,
        before_item_id: str | None = None,
        copy_items: bool = True,
        copy_journal: bool = True,
        continue_source: bool = False,
        project_id: str | None = None,
        file_id_map: Mapping[str, str] | None = None,
        created_by: str | None = None,
        side_chat_parent_id: str | None = None,
        forked_by_owner: bool | None = None,
        max_copied_items: int | None = None,
        fence_project: ProjectFence = False,
    ) -> Conversation:
        """Body of :meth:`fork_conversation` under a caller-supplied
        ``conversation_id``. The public method generates a fresh id; this seam
        lets a subclass inject one (MAS's WHS-homed store injects the WHS node id
        so a forked session keeps a single identity across storage backends)."""
        now = now_epoch()
        new_conv_id = conversation_id
        creating_clone = cloned_agent_bundle_location is not None
        encoded_default_kind = encode_conversation_kind("default")
        encoded_session_agent_kind = encode_agent_kind("user")

        # Fetch source metadata (workspace, external_session_id, terminal_launch_args)
        # from the Omnigent DB before opening the AP session.
        with self._session("fork_conversation") as meta_sess:
            source_meta_ref: SqlConversationMetadata | None = meta_sess.get(
                SqlConversationMetadata, (current_workspace_id(), source_conversation_id)
            )
            if fence_project and project_id is not None:
                project = meta_sess.get(SqlProject, (current_workspace_id(), project_id))
                if project is None:
                    raise ProjectAdmissionError("Project not found", code=ErrorCode.NOT_FOUND)
                if not callable(fence_project) or fence_project(project.user_id):
                    require_project_admission(decode_config(project.config))

        if copy_inference_snapshot:
            _validate_inference_snapshot(
                source_meta_ref.inference_snapshot if source_meta_ref else None
            )

        with self._conv_session("prepare_fork_conversation") as session:
            if session.get(SqlConversation, (current_workspace_id(), new_conv_id)) is not None:
                raise ConversationAlreadyExistsError(
                    f"conversation id {new_conv_id!r} already exists"
                )
            # Resolve the live flag once so source locking and paged reads share one decision.
            bounded_p1 = bounded_store_reads_p1_enabled()
            # SQLite ignores FOR UPDATE and does not emit BEGIN on SELECT under default
            # isolation_level="", so explicitly start a physical read snapshot before paging.
            if bounded_p1 and self._conv_engine.dialect.name == "sqlite":
                raw_conn = session.connection().connection.dbapi_connection
                if raw_conn is not None and not getattr(raw_conn, "in_transaction", False):
                    raw_conn.execute("BEGIN")
            # Lock the source conversation when paging history so concurrent append()
            # pending-input replacements cannot split across pages on READ COMMITTED engines.
            source = session.get(
                SqlConversation,
                (current_workspace_id(), source_conversation_id),
                with_for_update=bounded_p1,
            )
            if source is None:
                raise LookupError(f"conversation not found: {source_conversation_id!r}")
            source_overrides = _decode_session_overrides(source.session_overrides)

            fork_title = (
                title
                if title is not None
                # A legacy closed child's title carries the closed marker,
                # which would seal the fork as well.
                else (
                    "Fork of "
                    + (title_without_closed_marker(source.title, conversation_id=source.id) or "")
                    if source.title
                    else f"Fork of {source_conversation_id[:16]}…"
                )
            )
            # Model-family-bound overrides (reasoning_effort, model_override, and
            # — same gate — harness_override) copy only when copy_model_settings.
            # The routing switches (cost_control_mode_override,
            # subagent_routing_override) are carried only onto a continuation.
            # An explicit dialog pick (override_*_set) supersedes the inherited
            # value — the fork dialog seeds the picker from the source, so an
            # untouched picker sends nothing and inheritance stands.
            fork_effort = (
                override_reasoning_effort
                if override_reasoning_effort_set
                else (source_overrides["reasoning_effort"] if copy_model_settings else None)
            )
            fork_model = (
                override_model_override
                if override_model_override_set
                else (source_overrides["model_override"] if copy_model_settings else None)
            )
            fork_overrides = _encode_session_overrides(
                {
                    "reasoning_effort": fork_effort,
                    "model_override": fork_model,
                    "harness_override": (
                        source_overrides["harness_override"] if copy_model_settings else None
                    ),
                    # A continuation is the same chat in the same workspace, shared
                    # exactly as its source, so the file-sharing opt-in carries over.
                    **(
                        {
                            key: source_overrides[key]
                            for key in (
                                "cost_control_mode_override",
                                "subagent_routing_override",
                                "share_workspace_files",
                            )
                        }
                        if continue_source
                        else {}
                    ),
                }
            )
            new_conv_values: dict[str, Any] = {
                "id": new_conv_id,
                "created_at": now,
                "updated_at": now,
                "title": fork_title or "",  # None → empty string at DB layer
                # A fork is a fresh top-level conversation, so its
                # root mirrors its own id (matches the
                # ``_new_session_conversation_row`` invariant).
                "root_conversation_id": new_conv_id,
                # An explicit agent_id (clone or existing) beats inheriting the
                # source's binding.
                "agent_id": agent_id if agent_id is not None else source.agent_id,
                "session_overrides": fork_overrides,
            }

            # Resolve the truncation cutoff: the position of the LAST item
            # of the selected response, so the fork never ends mid-turn.
            # When the selected response is also the conversation's last
            # one, the "truncation" copies everything — treat it as a full
            # fork (``truncated`` stays False) so the native fork-resume
            # directive below is preserved and the runner can still clone
            # the source's native transcript verbatim.
            truncated = False
            cutoff_position: int | None = None
            workspace_id = current_workspace_id()
            conv_dialect = self._conv_engine.dialect.name
            if up_to_response_id is not None:
                if bounded_p1:
                    after_resp_id: str | None = None
                    seen_resp_keys: set[tuple[str, int]] = set()
                    while True:
                        resp_limit = (
                            min(500, max_copied_items + 1 - len(seen_resp_keys))
                            if max_copied_items is not None
                            else 500
                        )
                        resp_stmt = (
                            select(
                                SqlConversationItem.id,
                                SqlConversationItem.created_at,
                                SqlConversationItem.position,
                            )
                            .with_hint(
                                SqlConversationItem,
                                "FORCE INDEX (ix_conversation_items_response_id)",
                                dialect_name="mysql",
                            )
                            .where(
                                SqlConversationItem.workspace_id == workspace_id,
                                SqlConversationItem.conversation_id == source_conversation_id,
                                SqlConversationItem.response_id == up_to_response_id,
                            )
                        )
                        if after_resp_id is not None:
                            resp_stmt = resp_stmt.where(
                                keyset_after(
                                    conv_dialect, (SqlConversationItem.id,), (after_resp_id,)
                                )
                            )
                        resp_stmt = resp_stmt.order_by(SqlConversationItem.id.asc()).limit(
                            resp_limit
                        )
                        resp_page = list(session.execute(resp_stmt).all())
                        for item_id, created_at, pos in resp_page:
                            seen_resp_keys.add((item_id, created_at))
                            if cutoff_position is None or pos > cutoff_position:
                                cutoff_position = pos
                        if max_copied_items is not None and len(seen_resp_keys) > max_copied_items:
                            raise ValueError(
                                f"history too large to copy: more than {max_copied_items} items"
                            )
                        if len(resp_page) < resp_limit:
                            break
                        last_id = resp_page[-1][0]
                        # Drain any sibling rows sharing ``last_id`` at different ``created_at``
                        # timestamps via PRIMARY before advancing strictly past ``last_id``,
                        # charging every examined sibling against a fixed aggregate budget.
                        tie_after_ts: int | None = None
                        tie_examined = 0
                        max_tie_examined = 10_000
                        while True:
                            tie_limit = min(200, max_tie_examined - tie_examined + 1)
                            tie_stmt = (
                                select(
                                    SqlConversationItem.created_at,
                                    SqlConversationItem.position,
                                    SqlConversationItem.response_id,
                                )
                                .with_hint(
                                    SqlConversationItem,
                                    "FORCE INDEX (PRIMARY)",
                                    dialect_name="mysql",
                                )
                                .where(
                                    SqlConversationItem.workspace_id == workspace_id,
                                    SqlConversationItem.conversation_id == source_conversation_id,
                                    SqlConversationItem.id == last_id,
                                )
                                .order_by(SqlConversationItem.created_at.asc())
                                .limit(tie_limit)
                            )
                            if tie_after_ts is not None:
                                tie_stmt = tie_stmt.where(
                                    keyset_after(
                                        conv_dialect,
                                        (SqlConversationItem.created_at,),
                                        (tie_after_ts,),
                                    )
                                )
                            tie_rows = list(session.execute(tie_stmt).all())
                            tie_examined += len(tie_rows)
                            if tie_examined > max_tie_examined:
                                raise OmnigentError(
                                    "Too many duplicate-ID sibling rows to resolve fork cutoff",
                                    code=ErrorCode.CONFLICT,
                                )
                            for created_at, pos, resp_id in tie_rows:
                                if resp_id == up_to_response_id:
                                    seen_resp_keys.add((last_id, created_at))
                                    if cutoff_position is None or pos > cutoff_position:
                                        cutoff_position = pos
                            if (
                                max_copied_items is not None
                                and len(seen_resp_keys) > max_copied_items
                            ):
                                msg = (
                                    f"history too large to copy: more than "
                                    f"{max_copied_items} items"
                                )
                                raise ValueError(msg)
                            if len(tie_rows) < tie_limit:
                                break
                            tie_after_ts = tie_rows[-1][0]
                        after_resp_id = last_id
                elif max_copied_items is None:
                    cutoff_position = session.execute(
                        select(func.max(SqlConversationItem.position)).where(
                            SqlConversationItem.workspace_id == workspace_id,
                            SqlConversationItem.conversation_id == source_conversation_id,
                            SqlConversationItem.response_id == up_to_response_id,
                        )
                    ).scalar_one()
                else:
                    # A capped copy reads the response's positions through the
                    # response_id index, at most cap + 1 of them: a response with more
                    # items than the cap cannot fit, and is refused before anything is
                    # copied rather than aggregated over in full.
                    response_positions = (
                        session.execute(
                            select(SqlConversationItem.position)
                            .where(
                                SqlConversationItem.workspace_id == workspace_id,
                                SqlConversationItem.conversation_id == source_conversation_id,
                                SqlConversationItem.response_id == up_to_response_id,
                            )
                            .limit(max_copied_items + 1)
                        )
                        .scalars()
                        .all()
                    )
                    if len(response_positions) > max_copied_items:
                        raise ValueError(
                            f"history too large to copy: more than {max_copied_items} items"
                        )
                    cutoff_position = max(response_positions, default=None)
                if cutoff_position is None:
                    raise ValueError(
                        f"response not found in conversation "
                        f"{source_conversation_id!r}: {up_to_response_id!r}"
                    )
                if bounded_p1:
                    last_position = session.scalar(
                        select(SqlConversationItem.position)
                        .with_hint(
                            SqlConversationItem,
                            "FORCE INDEX (ix_conversation_items_conversation_id_position)",
                            dialect_name="mysql",
                        )
                        .where(
                            SqlConversationItem.workspace_id == workspace_id,
                            SqlConversationItem.conversation_id == source_conversation_id,
                        )
                        .order_by(SqlConversationItem.position.desc())
                        .limit(1)
                    )
                else:
                    last_position = session.execute(
                        select(func.max(SqlConversationItem.position)).where(
                            SqlConversationItem.workspace_id == workspace_id,
                            SqlConversationItem.conversation_id == source_conversation_id,
                        )
                    ).scalar_one()
                truncated = last_position is not None and cutoff_position < last_position
            if before_item_id is not None:
                if up_to_response_id is not None:
                    raise ValueError("up_to_response_id and before_item_id are mutually exclusive")
                before_stmt = select(SqlConversationItem.position).where(
                    SqlConversationItem.workspace_id == workspace_id,
                    SqlConversationItem.conversation_id == source_conversation_id,
                    SqlConversationItem.id == before_item_id,
                )
                if bounded_p1:
                    before_stmt = (
                        before_stmt.with_hint(
                            SqlConversationItem, "FORCE INDEX (PRIMARY)", dialect_name="mysql"
                        )
                        .order_by(SqlConversationItem.created_at.asc())
                        .limit(2)
                    )
                before_position = session.execute(before_stmt).scalar_one_or_none()
                if before_position is None:
                    raise ValueError(
                        f"item not found in conversation "
                        f"{source_conversation_id!r}: {before_item_id!r}"
                    )
                cutoff_position = before_position - 1
                truncated = True
            if not copy_items:
                if cutoff_position is not None:
                    raise ValueError("copy_items=False excludes a history cutoff")
                truncated = True

            # Copy items ordered by position so the fork preserves
            # the original chronological order.
            if bounded_p1 and copy_items:
                # D1 executes each HTTP /raw call in autocommit mode without a cross-page
                # lock/snapshot; retry up to 3 times if source.next_position advances mid-copy
                # (e.g. a concurrent append() replacing a pending input and appending a reply).
                max_d1_attempts = 3 if conv_dialect == "cloudflare_d1" else 1
                source_items_list: list[SqlConversationItem] = []
                expected_next_pos = (
                    source.next_position if conv_dialect == "cloudflare_d1" else None
                )
                for attempt in range(max_d1_attempts):
                    source_items_list = []
                    skipped_pending_positions: list[int] = []
                    after_pos: int | None = None
                    while True:
                        page_stmt = (
                            select(
                                SqlConversationItem,
                                (
                                    SqlConversationItem.response_id != PENDING_INPUT_RESPONSE_ID
                                ).label("is_visible"),
                            )
                            .with_hint(
                                SqlConversationItem,
                                "FORCE INDEX (ix_conversation_items_conversation_id_position)",
                                dialect_name="mysql",
                            )
                            .where(
                                SqlConversationItem.workspace_id == workspace_id,
                                SqlConversationItem.conversation_id == source_conversation_id,
                            )
                        )
                        if after_pos is not None:
                            page_stmt = page_stmt.where(
                                keyset_after(
                                    conv_dialect, (SqlConversationItem.position,), (after_pos,)
                                )
                            )
                        if cutoff_position is not None:
                            page_stmt = page_stmt.where(
                                SqlConversationItem.position <= cutoff_position
                            )
                        page_stmt = page_stmt.order_by(SqlConversationItem.position.asc()).limit(
                            500
                        )
                        item_page = list(session.execute(page_stmt).all())
                        for item, is_visible in item_page:
                            if is_visible:
                                source_items_list.append(item)
                                if (
                                    max_copied_items is not None
                                    and len(source_items_list) > max_copied_items
                                ):
                                    msg = (
                                        f"history too large to copy: more than "
                                        f"{max_copied_items} items"
                                    )
                                    raise ValueError(msg)
                            elif conv_dialect == "cloudflare_d1":
                                skipped_pending_positions.append(item.position)
                        if len(item_page) < 500:
                            break
                        after_pos = item_page[-1][0].position
                    if conv_dialect != "cloudflare_d1":
                        break
                    current_next_pos = session.scalar(
                        select(SqlConversation.next_position).where(
                            SqlConversation.workspace_id == workspace_id,
                            SqlConversation.id == source_conversation_id,
                        )
                    )
                    # Verify source still exists with unchanged counter and, if items were
                    # copied across D1 autocommit pages, that the first copied item was not
                    # concurrently removed by delete_conversation mid-copy.
                    first_still_exists = True
                    if source_items_list:
                        first_item = source_items_list[0]
                        first_still_exists = (
                            session.scalar(
                                select(SqlConversationItem.id)
                                .where(
                                    SqlConversationItem.workspace_id == workspace_id,
                                    SqlConversationItem.conversation_id == source_conversation_id,
                                    SqlConversationItem.id == first_item.id,
                                    SqlConversationItem.created_at == first_item.created_at,
                                )
                                .limit(1)
                            )
                            is not None
                        )
                    if (
                        current_next_pos is not None
                        and current_next_pos == expected_next_pos
                        and first_still_exists
                    ):
                        break
                    if attempt + 1 >= max_d1_attempts:
                        raise OmnigentError(
                            "Source conversation changed concurrently during fork",
                            code=ErrorCode.CONFLICT,
                        )
                    if current_next_pos is None:
                        raise LookupError(f"conversation not found: {source_conversation_id!r}")
                    expected_next_pos = current_next_pos
                    # Expire cached ORM item instances so the retry reloads replaced rows.
                    session.expire_all()
                source_items: Sequence[SqlConversationItem] = source_items_list
            else:
                items_query = (
                    select(SqlConversationItem)
                    .where(
                        SqlConversationItem.workspace_id == workspace_id,
                        SqlConversationItem.conversation_id == source_conversation_id,
                        SqlConversationItem.response_id != PENDING_INPUT_RESPONSE_ID,
                    )
                    .order_by(SqlConversationItem.position.asc())
                )
                if cutoff_position is not None:
                    items_query = items_query.where(
                        SqlConversationItem.position <= cutoff_position
                    )
                if copy_items and max_copied_items is not None:
                    # The candidates are read once, one past the cap: an overflow is refused
                    # from that same result, so the copy is exactly what was checked even
                    # while a pending input is replaced in range by a concurrent writer.
                    items_query = items_query.limit(max_copied_items + 1)
                if session.get_bind().dialect.driver == "mysqldb":
                    # mysqlclient's buffered cursor keeps the whole native result while it
                    # builds the rows, about doubling a long history's peak memory; streamed,
                    # the read peaks at the rows' own size. PyMySQL builds rows as it reads,
                    # so it keeps its default cursor.
                    items_query = items_query.execution_options(stream_results=True)
                source_items = session.execute(items_query).scalars().all() if copy_items else []
                if (
                    copy_items
                    and max_copied_items is not None
                    and len(source_items) > max_copied_items
                ):
                    raise ValueError(
                        f"history too large to copy: more than {max_copied_items} items"
                    )
            # The fork carries the journal its history wrote: all of it, or for a
            # truncated fork what was written by its last copied item. A side chat
            # is about the session, not a continuation, so it starts with none, as
            # does a fork whose caller leaves the journal behind.
            copy_journal = copy_journal and copy_items and side_chat_parent_id is None
            journal_through: list[str] | None = [] if cutoff_position is not None else None
            remapped_journal_data: dict[int, str] = {}
            if copy_journal:
                marker_positions = [
                    pos
                    for pos, item in enumerate(source_items)
                    if decode_item_type(item.type) == "resource_event"
                    and item.response_id.startswith("journal_")
                ]
                decoded_markers = (
                    self._decode_item_data_batch(
                        [source_items[pos].data for pos in marker_positions]
                    )
                    if marker_positions
                    else []
                )
                changed_positions: list[int] = []
                changed_markers: list[str] = []
                for pos, payload in zip(marker_positions, decoded_markers, strict=True):
                    data = json.loads(payload)
                    resource = data.get("resource")
                    if data.get("resource_type") != "journal" or not isinstance(resource, dict):
                        continue
                    entry_id = resource.get("entry_id")
                    if not isinstance(entry_id, str):
                        continue
                    try:
                        entry_id = uuid_to_bytes(entry_id).hex()
                    except ValueError:
                        continue
                    if journal_through is not None:
                        journal_through.append(entry_id)
                    resource["entry_id"] = fork_journal_entry_id(new_conv_id, entry_id)
                    if data.get("resource_id") == entry_id:
                        data["resource_id"] = resource["entry_id"]
                    changed_positions.append(pos)
                    changed_markers.append(json.dumps(data))
                if changed_markers:
                    remapped_journal_data = dict(
                        zip(
                            changed_positions,
                            self._encode_item_data_batch(changed_markers),
                            strict=True,
                        )
                    )
                if journal_through == []:
                    copy_journal = False

            # Compaction cursors refer to item IDs. Since every copied item gets
            # a fresh ID, build the complete mapping before copying any payloads
            # so compaction records can point at the fork's boundary item.
            copy_prefix = (
                new_conv_id[:SIDE_CHAT_COPY_ID_PREFIX_LEN]
                if side_chat_parent_id is not None
                else ""
            )
            copied_item_ids = {
                src_item.id: copy_prefix
                + generate_item_id(decode_item_type(src_item.type))[len(copy_prefix) :]
                for src_item in source_items
            }

            # A fork binds its own workspace. Keep the source diagnosis as a
            # historical notice, preserving item order and compaction cursors.
            error_positions = [
                pos
                for pos, item in enumerate(source_items)
                if decode_item_type(item.type) == "error"
            ]
            remapped_error_data: dict[int, str] = {}
            remapped_error_search_text: dict[int, str | None] = {}
            if error_positions:
                decoded_errors = self._decode_item_data_batch(
                    [source_items[pos].data for pos in error_positions]
                )
                changed_positions: list[int] = []
                changed_errors: list[str] = []
                for pos, payload in zip(error_positions, decoded_errors, strict=True):
                    error_data = json.loads(payload)
                    if error_data.get("code") != ErrorCode.WORKSPACE_MISSING:
                        continue
                    error_data.update(
                        code="source_workspace_missing",
                        level="info",
                        title="The original session’s workspace was unavailable.",
                        cause=None,
                        remediation=None,
                    )
                    changed_positions.append(pos)
                    changed_errors.append(json.dumps(error_data))
                    remapped_error_search_text[pos] = self._item_search_text(
                        NewConversationItem(
                            type="error",
                            response_id=source_items[pos].response_id,
                            data=parse_item_data("error", error_data),
                        )
                    )
                if changed_errors:
                    remapped_error_data = dict(
                        zip(
                            changed_positions,
                            self._encode_item_data_batch(changed_errors),
                            strict=True,
                        )
                    )
            # Payload rewrites use batch codecs before the insert transaction;
            # a CockroachDB retry repeats SQL only. Unchanged payloads reuse
            # their stored encoding, avoiding per-item codec round-trips.
            compaction_positions = [
                pos
                for pos, src_item in enumerate(source_items)
                if decode_item_type(src_item.type) == "compaction"
            ]
            remapped_compaction_data: dict[int, str] = {}
            if compaction_positions:
                decoded_compactions = self._decode_item_data_batch(
                    [source_items[pos].data for pos in compaction_positions]
                )
                remapped: list[str] = []
                for decoded_data in decoded_compactions:
                    compaction_data = json.loads(decoded_data)
                    boundary_id = compaction_data.get("last_item_id")
                    mapped_boundary_id = copied_item_ids.get(boundary_id)
                    if mapped_boundary_id is not None:
                        compaction_data["last_item_id"] = mapped_boundary_id
                    # Replay snapshots own attachment references just like message rows.
                    if file_id_map:
                        for message in compaction_data.get("compacted_messages") or []:
                            if isinstance(message, dict):
                                _remap_item_file_references(message, file_id_map, new_conv_id)
                    remapped.append(json.dumps(compaction_data))
                remapped_compaction_data = dict(
                    zip(
                        compaction_positions,
                        self._encode_item_data_batch(remapped),
                        strict=True,
                    )
                )

            # Copied items reference session-scoped files by file_id
            # (message attachment blocks, file resource events) that the
            # fork does not own. When the caller copied those files into
            # the fork, rewrite the references to the fork's own copies.
            remapped_file_data: dict[int, str] = {}
            if file_id_map:
                file_ref_positions = [
                    pos
                    for pos, src_item in enumerate(source_items)
                    if decode_item_type(src_item.type) in ("message", "resource_event")
                ]
                if file_ref_positions:
                    decoded_payloads = self._decode_item_data_batch(
                        [source_items[pos].data for pos in file_ref_positions]
                    )
                    changed_positions: list[int] = []
                    changed_payloads: list[str] = []
                    for ref_pos, decoded_payload in zip(
                        file_ref_positions, decoded_payloads, strict=True
                    ):
                        item_data = json.loads(decoded_payload)
                        if _remap_item_file_references(item_data, file_id_map, new_conv_id):
                            changed_positions.append(ref_pos)
                            changed_payloads.append(json.dumps(item_data))
                    if changed_payloads:
                        remapped_file_data = dict(
                            zip(
                                changed_positions,
                                self._encode_item_data_batch(changed_payloads),
                                strict=True,
                            )
                        )

            prepared_item_rows: list[dict[str, Any]] = []
            fts_rows: list[tuple[str, str, str]] = []
            for pos, src_item in enumerate(source_items):
                # Rewrite referenced IDs and historical workspace notices;
                # other payloads are copied verbatim.
                new_item_id = copied_item_ids[src_item.id]
                search_text = remapped_error_search_text.get(pos, src_item.search_text)
                # Forked items keep the source item's original timestamp
                # (#6924); only the conversation row itself is stamped `now`.
                prepared_item_rows.append(
                    {
                        "id": new_item_id,
                        # Complete primary keys let the copies ride multi-row
                        # INSERTs (see _bulk_insert_conversation_items).
                        "workspace_id": src_item.workspace_id,
                        "conversation_id": new_conv_id,
                        "response_id": src_item.response_id,
                        "created_at": src_item.created_at,
                        "status": src_item.status,
                        "position": pos,
                        "type": src_item.type,
                        "data": remapped_compaction_data.get(
                            pos,
                            remapped_file_data.get(
                                pos,
                                remapped_journal_data.get(
                                    pos, remapped_error_data.get(pos, src_item.data)
                                ),
                            ),
                        ),
                        "search_text": search_text,
                        "created_by": src_item.created_by,
                    }
                )
                fts_rows.append((new_item_id, new_conv_id, search_text or ""))

            # The clone copied len(source_items) items at dense positions
            # 0..N-1, so its position allocator starts at N. Seed it from the
            # snapshot (not the source row's counter) so the fork is correct
            # even when the source predates the counter.
            new_conv_values["next_position"] = len(source_items)

            # Cloned agent: the row itself is written to the Omnigent DB after
            # the AP session commits (see the block below the with-statement);
            # the fork's binding already lives on new_conv.agent_id.
            if creating_clone:
                assert (
                    agent_id is not None
                    and cloned_agent_name is not None
                    and cloned_agent_bundle_location is not None
                )

            # Copy labels from the source conversation, minus the
            # instance-scoped ones (native bridge ids, context metrics)
            # — those belong to the source's running instance and would
            # mis-route or mis-display on the clone
            # (see _INSTANCE_SCOPED_LABEL_KEYS). When the source had a
            # working directory, also stamp the fork-source label: the
            # clone is unbound (workspace/host not copied) and must rebind
            # a directory before it can run, so the online-dot reports it
            # offline and the UI opens the directory picker on the first
            # message instead of dropping it. A runner-bound native source
            # with no workspace gets the same recovery treatment because
            # that combination reflects lost metadata, not a chat-only
            # session. Other workspace-less sources resume in-process like
            # a brand-new chat session.
            # Per-user pin keys (``omnigent.pinned.<user>``) and per-repo sandbox
            # labels (``omnigent.sandbox.repo.<index>``) are dynamic-suffix, so
            # they're never in the exact-match drop sets — drop them by prefix
            # instead. A fork is a NEW conversation; inheriting the source's pins
            # would show the clone as pinned for the forker AND carry every other
            # user's pin key along as dead data, and inheriting the repo labels
            # would re-clone the source's repos even into a fork asked for empty.
            source_labels = _fetch_labels(session, source_conversation_id)
            source_workspace_missing = (
                source_labels.get("omnigent.last_task_error_code") == ErrorCode.WORKSPACE_MISSING
            )
            fork_labels = {
                key: value
                for key, value in source_labels.items()
                if not key.startswith(PROFILE_LABEL_PREFIX)
                if not key.startswith(_INSTANCE_SCOPED_LABEL_PREFIXES)
                if key
                not in {
                    PROJECT_IDENTITY_LABEL_KEY,
                    PROJECT_IDENTITY_PENDING_LABEL_KEY,
                    AUTO_COMPACT_WINDOW_LABEL_KEY,
                }
                if key
                not in (
                    _INSTANCE_SCOPED_LABEL_KEYS
                    | _FORK_ONLY_DROPPED_LABEL_KEYS
                    | dropped_label_keys
                )
                and not key.startswith(f"{PINNED_LABEL_KEY}.")
                and not key.startswith(f"{MUTED_LABEL_KEY}.")
                and not key.startswith(FAMILY_PIN_LABEL_PREFIX)
                # A loop's timer stays with its session; the fork has none.
                and not key.startswith(LOOP_TIMER_LABEL_PREFIX)
                and not key.startswith(TIMER_WAKE_FAILURE_LABEL_PREFIX)
                and not key.startswith(SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX)
                and not key.startswith(f"{_SANDBOX_REPO_LABEL_KEY}.")
                and not (source_workspace_missing and key.startswith("omnigent.last_task_error_"))
            }
            # The fork's history is its source tree's, whose root carries every mark and the
            # tracked stamp: it is tracked only when that root is, and marked when the root
            # is or when someone other than its owner forks it.
            source_is_root = source.root_conversation_id == source_conversation_id
            # The retired key proves nothing; a fork doesn't carry it on.
            fork_labels.pop(RETIRED_PROVENANCE_TRACKED_LABEL_KEY, None)
            if not source_is_root:
                fork_labels.pop(PROVENANCE_TRACKED_LABEL_KEY, None)
            if forked_by_owner is not None:
                root_labels = (
                    fork_labels
                    if source_is_root
                    else _fetch_labels(
                        session,
                        source.root_conversation_id,
                        keys=(FOREIGN_INPUT_LABEL_KEY, PROVENANCE_TRACKED_LABEL_KEY),
                    )
                )
                if not source_is_root and PROVENANCE_TRACKED_LABEL_KEY in root_labels:
                    fork_labels[PROVENANCE_TRACKED_LABEL_KEY] = "1"
                if not forked_by_owner or FOREIGN_INPUT_LABEL_KEY in root_labels:
                    fork_labels[FOREIGN_INPUT_LABEL_KEY] = "1"
            source_workspace = source_meta_ref.workspace if source_meta_ref else None
            source_ext_session = source_meta_ref.external_session_id if source_meta_ref else None
            # ``terminal_launch_args`` are CLI-specific launch flags. A fork
            # that switches CLI family (e.g. claude-code → pi) must NOT inherit
            # them: the source's flags are meaningless or rejected by the new
            # CLI — Claude Code's ``--permission-mode auto`` makes ``pi`` exit 1
            # at launch (unknown option), which surfaces as
            # ``required_terminal_exited``. Drop them on a switching fork.
            # An explicit dialog pick (the permission-/approval-mode selector)
            # supersedes the inherited launch args; an untouched picker sends
            # nothing, so the same-agent copy / switch-drop rule stands. The
            # metadata column stores the JSON-encoded string, so the copy path
            # reuses the source's already-encoded value while an override list
            # is encoded here (matching create_conversation).
            source_terminal_args = (
                (
                    json.dumps(override_terminal_launch_args)
                    if override_terminal_launch_args is not None
                    else None
                )
                if override_terminal_launch_args_set
                else (
                    source_meta_ref.terminal_launch_args
                    if source_meta_ref and copy_terminal_launch_args
                    else None
                )
            )
            source_has_bound_native_runner = bool(
                source_meta_ref
                and source_meta_ref.runner_id
                and native_coding_agent_for_wrapper_label(source_labels.get(WRAPPER_LABEL_KEY))
                is not None
            )
            if source_workspace is not None or source_has_bound_native_runner:
                fork_labels[FORK_SOURCE_LABEL_KEY] = source_conversation_id
            # Carry the source's native session id as a one-shot fork
            # directive so a native harness can resume + branch the source's
            # local transcript into the clone (see
            # FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY). external_session_id
            # itself stays NULL — the clone isn't that session yet. A
            # TRUNCATED fork must not resume the source's full transcript,
            # and a CROSS-FAMILY fork can't (wrong transcript format —
            # ``resume_source_native_session=False``); in both cases the
            # directive is skipped so the runner's carry-history
            # fork-rebuild path synthesizes the native transcript from the
            # copied items instead.
            if source_ext_session and not truncated and resume_source_native_session:
                fork_labels[FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY] = source_ext_session
            elif truncated or not resume_source_native_session:
                # A directive the source inherited from its own fork source
                # would resume that ancestor's full transcript instead.
                fork_labels.pop(FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY, None)
            # When the fork binds a native target, mark it so the runner
            # rebuilds the native transcript (clone the source's native
            # transcript when same-family, else build from the copied
            # Omnigent items) rather than launching fresh (see
            # FORK_CARRY_HISTORY_LABEL_KEY).
            if carry_history_into_native:
                fork_labels[FORK_CARRY_HISTORY_LABEL_KEY] = "1"
            # On an agent switch, the harness-presentation labels
            # (omnigent.ui / omnigent.wrapper) must reflect the TARGET
            # harness, not the source's: copying the source's would leave an
            # SDK clone of a claude-native session wrongly in terminal-first
            # mode (a stale interactive terminal + the source's transcript).
            # Drop the source's and apply the route-computed target labels.
            if presentation_labels is not None:
                for _pkey in (UI_MODE_LABEL_KEY, WRAPPER_LABEL_KEY):
                    fork_labels.pop(_pkey, None)
                fork_labels.update(presentation_labels)
            # Caller-supplied labels stamped LAST so a deliberate opt-in beats
            # both the copy and the always-drop rules — e.g. the fork dialog
            # re-arming the DANGEROUS codex bypass. The source's own bypass
            # label was already dropped (it's instance-scoped), so this is the
            # only path that sets it, and only from an explicit request field.
            if extra_labels:
                fork_labels.update(extra_labels)
            # A continuation can retain placement, but it needs its own teardown proof.
            fork_labels.pop(PROJECT_CLEANUP_MEMBER_LABEL_KEY, None)
            fork_labels.pop(PROJECT_CLEANUP_COMPLETED_LABEL_KEY, None)

        def insert_ap(session: Session) -> SqlConversation:
            if (
                session.get(
                    SqlConversation,
                    (current_workspace_id(), source_conversation_id),
                )
                is None
            ):
                raise LookupError(f"conversation not found: {source_conversation_id!r}")
            new_conv = SqlConversation(**new_conv_values)
            session.add(new_conv)
            # Flush the parent conversation before the item copies so the
            # parent-before-items write order holds regardless of autoflush.
            session.flush()
            # Explicit multi-row INSERTs avoid comment-sensitive MySQL
            # executemany rewriting (see _bulk_insert_conversation_items).
            _bulk_insert_conversation_items(session, prepared_item_rows)
            insert_fts_bulk(session, fts_rows)
            if fork_labels:
                _upsert_labels(session, new_conv_id, fork_labels, now)
            return new_conv

        # Journal rows are invisible until the conversation is published. A failed
        # batch must not expose a fork with only part of its plan history.
        reserve_fork_journal(self._session_immediate, new_conv_id)
        try:
            if copy_journal:
                copy_journal_for_fork(
                    self._session_immediate,
                    source_conversation_id,
                    new_conv_id,
                    through_entry_ids=journal_through,
                )
            new_conv = run_write_transaction(
                self._conv_session_immediate,
                "insert_fork_conversation",
                insert_ap,
            )
        except BaseException:
            discard_fork_journal(self._session_immediate, new_conv_id)
            raise

        # Write fork metadata (and cloned agent if any) to the Omnigent DB.
        def insert_metadata(
            meta_sess: Session,
            destination_project_id: str | None = project_id,
            *,
            check_admission: bool = True,
        ) -> SqlConversationMetadata:
            if fence_project and check_admission:
                require_project_for_filing(
                    meta_sess, destination_project_id, fence_project=fence_project
                )
            fork_meta = SqlConversationMetadata(
                id=new_conv_id,
                kind=encoded_default_kind,
                terminal_launch_args=source_terminal_args,
                inference_snapshot=(
                    source_meta_ref.inference_snapshot
                    if source_meta_ref and copy_inference_snapshot
                    else None
                ),
                project_id=destination_project_id,
                side_chat_parent_id=side_chat_parent_id,
            )
            if continue_source:
                current = meta_sess.get(
                    SqlConversationMetadata, (current_workspace_id(), source_conversation_id)
                )
                if current is not None:
                    fork_meta.workspace = current.workspace
                    fork_meta.git_branch = current.git_branch
                    # Born on the source's host under the host row lock that
                    # host deletion takes, so a teardown either sees this
                    # reference or already removed the host (left unplaced).
                    host = (
                        meta_sess.get(
                            SqlHost,
                            (current_workspace_id(), current.host_id),
                            with_for_update=True,
                        )
                        if current.host_id and current.workspace
                        else None
                    )
                    if host is not None and host.deleted_at is None:
                        fork_meta.host_id = current.host_id
            meta_sess.add(fork_meta)
            if creating_clone and agent_id is not None:
                assert cloned_agent_name is not None and cloned_agent_bundle_location is not None
                meta_sess.add(
                    SqlAgent(
                        id=agent_id,
                        created_at=now,
                        name=cloned_agent_name,
                        bundle_location=cloned_agent_bundle_location,
                        version=1,
                        kind=encoded_session_agent_kind,
                        description=cloned_agent_description,
                        created_by=created_by,
                    )
                )
            return fork_meta

        try:
            fork_meta = run_write_transaction(
                self._session_immediate,
                "insert_fork_metadata",
                insert_metadata,
            )
        except ProjectAdmissionError:
            # A destination refusal after copying must not discard the fork's history.
            fork_meta = run_write_transaction(
                self._session_immediate,
                "insert_fork_metadata",
                lambda session: insert_metadata(session, None, check_admission=False),
            )

        return _to_conversation(new_conv, fork_meta, fork_labels)

    def list_session_roots_for_agent(self, agent_id: str, limit: int) -> list[str]:
        """
        Up to *limit* distinct roots of sessions using *agent_id* (see the protocol docstring).

        Pages ``ix_conversations_agent_id`` in id order and dedupes as it goes, so
        one tree's children never crowd out other roots.
        """
        # ponytail: reads at most 1,000 rows, so an agent used by more sessions can
        # hide later roots; an index on (agent_id, root_conversation_id) lifts that.
        page_size, max_pages = 200, 5
        roots: dict[str, None] = {}
        after: str | None = None
        with self._conv_session("list_session_roots_for_agent") as session:
            for _ in range(max_pages):
                stmt = select(SqlConversation.id, SqlConversation.root_conversation_id).where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.agent_id == agent_id,
                )
                if after is not None:
                    stmt = stmt.where(SqlConversation.id > after)
                rows = session.execute(stmt.order_by(SqlConversation.id).limit(page_size)).all()
                roots.update(
                    dict.fromkeys(
                        row.root_conversation_id for row in rows if row.root_conversation_id
                    )
                )
                if len(rows) < page_size or len(roots) >= limit:
                    break
                after = rows[-1].id
        return list(roots)[:limit]

    def count_sessions_for_agent(self, agent_id: str, cap: int) -> int:
        """Unordered ``LIMIT`` over ``ix_conversations_agent_id``; reads at most *cap* rows."""
        with self._conv_session("count_sessions_for_agent") as session:
            rows = (
                select(SqlConversation.id)
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.agent_id == agent_id,
                )
                .limit(cap)
                .subquery()
            )
            return session.execute(select(func.count()).select_from(rows)).scalar_one()

    def has_other_live_session_in_workspace(
        self,
        *,
        host_id: str,
        workspace: str,
        exclude_conversation_id: str,
        include_subdirectories: bool = False,
        include_archived: bool = False,
    ) -> bool:
        """
        Does another conversation use this workspace (active only unless ``include_archived``)?
        See the protocol docstring for the semantics.

        Two queries, not one: ``host_id`` / ``workspace`` live on the metadata
        table (Omnigent DB) while ``archived`` lives on ``conversations`` (AP
        DB, which may be a separate engine), so they cannot be joined. They
        are ordered so the overwhelmingly common answer — nothing else is in
        the directory — costs a single metadata query and returns before the AP
        DB is touched at all.
        """
        workspace_column: ColumnElement[str | None] = SqlConversationMetadata.workspace.expression
        workspace_match: ColumnElement[bool] = workspace_column == workspace
        windows_workspace = include_subdirectories and PureWindowsPath(workspace).is_absolute()
        if include_subdirectories:
            if windows_workspace:
                workspace = workspace.replace("\\", "/").lower()
            prefix = workspace.rstrip("/") + "/"
            if windows_workspace:
                # SQL lower() is not consistently Unicode-aware across databases.
                workspace_match = workspace_column.is_not(None)
            else:
                workspace_match = or_(
                    workspace_column == workspace,
                    # SQLite LIKE ignores ASCII case even for case-sensitive POSIX paths.
                    func.substr(workspace_column, 1, len(prefix)) == prefix,
                )
        with self._session("check_workspace_used_by_other_session") as meta_sess:
            candidates = list(
                meta_sess.execute(
                    select(SqlConversationMetadata.id, workspace_column)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.host_id == host_id,
                        workspace_match,
                        SqlConversationMetadata.id != exclude_conversation_id,
                    )
                    .limit(_WORKSPACE_SHARER_SCAN_LIMIT)
                )
            )
        if not candidates:
            return False
        if len(candidates) >= _WORKSPACE_SHARER_SCAN_LIMIT:
            # The candidate bound was reached. "In use" is the safe
            # answer: a wrong "free" deletes a directory out from under a
            # running session, while a wrong "in use" only leaves it behind.
            return True
        if windows_workspace:
            candidate_ids = []
            prefix = workspace.rstrip("/") + "/"
            for candidate_id, candidate_workspace in candidates:
                normalized = (candidate_workspace or "").replace("\\", "/").lower()
                if normalized == workspace or normalized.startswith(prefix):
                    candidate_ids.append(candidate_id)
        else:
            candidate_ids = [candidate_id for candidate_id, _ in candidates]
        if not candidate_ids:
            return False
        if include_archived:
            return True
        with self._conv_session("check_workspace_sharers_are_archived") as conv_sess:
            return (
                conv_sess.scalar(
                    select(SqlConversation.id)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id.in_(candidate_ids),
                        SqlConversation.archived.is_(False),
                    )
                    .limit(1)
                )
                is not None
            )

    async def delete_conversation(
        self,
        conversation_id: str,
        *,
        preserve_host_binding: str | None = None,
        run_delete_hooks: bool = True,
    ) -> bool:
        """
        Delete a conversation and all of its descendants, cleaning up
        every related row explicitly (no DB-level CASCADE).

        Collects the full subtree of conversation IDs (the target plus
        all direct/indirect children), then deletes their items, labels,
        comments, policies, and session-permission rows before deleting
        the conversation rows themselves (children before parent), and
        finally their journals.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param preserve_host_binding: Keep the root's metadata reservation for
            same-host replacement. Creation consumes it under the host lock.
        :param run_delete_hooks: Notify lifecycle hooks unless an internal create
            failed or lost the role's compare-and-set.
        :returns: ``True`` if the conversation existed,
            ``False`` otherwise.
        :raises SQLAlchemyError: When deleting the conversation rows fails, which
            leaves the conversation in place; a later cleanup failure is logged.
        """
        # Public deletion removes AP rows first so the conversation is immediately unreachable.
        # Metadata and journal cleanup runs after deletion; failures are logged because the
        # conversation is already gone.
        # Agent rows are never deleted here: agents outlive the sessions using them
        # and only an explicit agent removal deletes one.

        from omnigent.server.scheduled.schedule import continued_sandbox_host_id

        notify_deleted = run_delete_hooks and bool(getattr(self, "_delete_hooks", ()))

        def delete_ap(
            ap_sess: Session,
        ) -> tuple[list[str], dict[str, str], dict[str, dict[str, str]]] | None:
            row = ap_sess.get(SqlConversation, (current_workspace_id(), conversation_id))
            if not row:
                return None
            # One query per tree level, not a recursive CTE: MySQL 8.4 fails a recursive
            # CTE with error 1146 when its temporary table has to be created on disk.
            subtree_ids = [conversation_id]
            seen_ids = {conversation_id}
            level_ids = [conversation_id]
            while level_ids:
                children_by_parent = self._child_conversation_ids_by_parent(ap_sess, level_ids)
                level_ids = [
                    child_id
                    for child_ids in children_by_parent.values()
                    for child_id in child_ids
                    if child_id not in seen_ids
                ]
                seen_ids.update(level_ids)
                subtree_ids.extend(level_ids)
            # Keep origin capture in the same snapshot as the existing subtree deletion.
            deleted_labels: dict[str, dict[str, str]] = {}
            retained_tasks: dict[str, str] = {}
            if notify_deleted:
                for label_ids in batched(subtree_ids, _DELETE_LABEL_BATCH_SIZE):
                    label_rows = ap_sess.execute(
                        select(
                            SqlConversationLabel.conversation_id,
                            SqlConversationLabel.key,
                            SqlConversationLabel.value,
                        ).where(
                            SqlConversationLabel.workspace_id == current_workspace_id(),
                            SqlConversationLabel.conversation_id.in_(label_ids),
                            SqlConversationLabel.key.in_(
                                (SCHEDULED_TASK_ORIGIN_LABEL_KEY, PROJECT_IDENTITY_LABEL_KEY)
                            ),
                        )
                    )
                    for deleted_id, key, value in label_rows:
                        if value is not None:
                            if key == PROJECT_IDENTITY_LABEL_KEY:
                                deleted_labels.setdefault(deleted_id, {})[key] = value
                            if key == SCHEDULED_TASK_ORIGIN_LABEL_KEY:
                                retained_tasks[
                                    continued_sandbox_host_id(value, current_workspace_id())
                                ] = value
            else:
                origin_task_ids = ap_sess.scalars(
                    select(SqlConversationLabel.value).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id.in_(subtree_ids),
                        SqlConversationLabel.key == SCHEDULED_TASK_ORIGIN_LABEL_KEY,
                    )
                ).all()
                retained_tasks = {
                    continued_sandbox_host_id(task_id, current_workspace_id()): task_id
                    for task_id in origin_task_ids
                    if task_id is not None
                }
            delete_fts_by_conversation_ids(ap_sess, list(subtree_ids))
            ap_sess.execute(
                delete(SqlConversationItem).where(
                    SqlConversationItem.workspace_id == current_workspace_id(),
                    SqlConversationItem.conversation_id.in_(subtree_ids),
                )
            )
            ap_sess.execute(
                delete(SqlConversation).where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.id.in_(subtree_ids),
                    SqlConversation.id != conversation_id,
                )
            )
            ap_sess.delete(row)
            # Failure writers lock the conversation before its labels. Delete
            # and flush every conversation first so a waiting writer finds none.
            ap_sess.flush()
            ap_sess.execute(
                delete(SqlConversationLabel).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id.in_(subtree_ids),
                )
            )
            return subtree_ids, retained_tasks, deleted_labels

        def delete_metadata(
            session: Session,
            batch_ids: tuple[str, ...],
            retained_tasks: dict[str, str],
            deleted_labels: dict[str, dict[str, str]],
        ) -> list[DeletedConversation]:
            host_ids = session.scalars(
                select(SqlConversationMetadata.host_id)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id.in_(batch_ids),
                    SqlConversationMetadata.host_id.is_not(None),
                )
                .distinct()
            ).all()
            hosts = session.scalars(
                select(SqlHost)
                .where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.host_id.in_(host_ids),
                )
                .order_by(SqlHost.host_id)
                .with_for_update()
            ).all()
            role_ids = [deleted_id for deleted_id in batch_ids if deleted_id in deleted_labels]
            projects = (
                dict(
                    session.execute(
                        select(
                            SqlConversationMetadata.id, SqlConversationMetadata.project_id
                        ).where(
                            SqlConversationMetadata.workspace_id == current_workspace_id(),
                            SqlConversationMetadata.id.in_(role_ids),
                        )
                    )
                    .tuples()
                    .all()
                )
                if role_ids
                else {}
            )
            session.execute(
                delete(SqlComment).where(
                    SqlComment.workspace_id == current_workspace_id(),
                    SqlComment.conversation_id.in_(batch_ids),
                )
            )
            session.execute(
                delete(SqlPolicy).where(
                    SqlPolicy.workspace_id == current_workspace_id(),
                    # ix_policies_scope_session leads with scope; without it MySQL
                    # cannot seek on session_id and scans the workspace's policies.
                    SqlPolicy.scope == encode_policy_scope("session"),
                    SqlPolicy.session_id.in_(batch_ids),
                )
            )
            session.execute(
                delete(SqlSessionPermission).where(
                    SqlSessionPermission.workspace_id == current_workspace_id(),
                    SqlSessionPermission.conversation_id.in_(batch_ids),
                )
            )
            metadata_delete = delete(SqlConversationMetadata).where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id.in_(batch_ids),
            )
            if preserve_host_binding is not None:
                metadata_delete = metadata_delete.where(
                    or_(
                        SqlConversationMetadata.id != conversation_id,
                        SqlConversationMetadata.host_id.is_(None),
                        SqlConversationMetadata.host_id != preserve_host_binding,
                    )
                )
            session.execute(metadata_delete)

            for host in hosts:
                task_id = retained_tasks.get(host.host_id)
                if task_id is not None:
                    key = (
                        current_workspace_id(),
                        "__host_lifecycle__",
                        "retained_sandbox:" + host.host_id,
                    )
                    marker = session.get(SqlPreference, key, with_for_update=True)
                    if marker is None:
                        session.add(
                            SqlPreference(
                                workspace_id=key[0],
                                user_id=key[1],
                                key=key[2],
                                value=task_id,
                            )
                        )
                    else:
                        marker.value = task_id
            session.flush()
            for host in hosts:
                delete_unused_host_in_session(session, host)
            return (
                [
                    DeletedConversation(
                        deleted_id, projects.get(deleted_id), deleted_labels.get(deleted_id, {})
                    )
                    for deleted_id in batch_ids
                ]
                if deleted_labels
                else []
            )

        def cleanup_metadata(
            subtree_ids: list[str],
            retained_tasks: dict[str, str],
            deleted_labels: dict[str, dict[str, str]],
            deleted_conversations: list[DeletedConversation],
        ) -> None:
            for batch_ids in batched(subtree_ids, _DELETE_METADATA_BATCH_SIZE):
                deleted_conversations.extend(
                    run_write_transaction(
                        self._session_immediate,
                        "delete_conversation_metadata",
                        lambda session, batch=batch_ids: delete_metadata(
                            session, batch, retained_tasks, deleted_labels
                        ),
                    )
                )

        def delete_all() -> list[DeletedConversation] | None:
            ap_result = run_write_transaction(
                self._conv_session_immediate,
                "delete_conversation_rows",
                delete_ap,
            )
            if ap_result is None:
                return None
            subtree_ids, retained_tasks, deleted_labels = ap_result
            # Batches that committed before a failure still notify their hooks.
            deleted_conversations: list[DeletedConversation] = []
            try:
                cleanup_metadata(
                    subtree_ids, retained_tasks, deleted_labels, deleted_conversations
                )
                self._delete_session_journals(subtree_ids)
            except SQLAlchemyError:
                _logger.exception(
                    "Deleted conversation %s but failed to clean up its remaining rows",
                    conversation_id,
                )
            return deleted_conversations

        from omnigent.inner._subprocess_lifecycle import await_cleanup_task

        # The transactions run in a worker so the event loop keeps serving other
        # requests. A caller's cancellation cannot stop them part way: it is
        # absorbed until the delete completes, the hooks below still run, and the
        # caller gets the delete's result rather than CancelledError.
        delete_task = asyncio.create_task(asyncio.to_thread(delete_all))
        await await_cleanup_task(delete_task)
        deleted_conversations = delete_task.result()
        if deleted_conversations is None:
            return False
        if deleted_conversations:
            # Once deletion commits, cancellation cannot turn its result into a failure.
            await await_cleanup_task(
                asyncio.create_task(
                    asyncio.to_thread(self._notify_deleted, tuple(deleted_conversations))
                )
            )

        return True

    def _delete_session_journals(self, conversation_ids: list[str]) -> None:
        """Delete journals in bounded transactions.

        Heads go first, so an append racing the deletion finds its session gone.
        """
        for batch_ids in batched(conversation_ids, _DELETE_METADATA_BATCH_SIZE):
            run_write_transaction(
                self._session_immediate,
                "delete_session_journal_heads",
                lambda session, batch=batch_ids: delete_journal_heads(session, batch),
            )
            while (
                run_write_transaction(
                    self._session_immediate,
                    "delete_session_journal_entries",
                    lambda session, batch=batch_ids: delete_journal_entries_batch(session, batch),
                )
                == JOURNAL_DELETE_BATCH
            ):
                pass
