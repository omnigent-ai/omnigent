"""Core session routes: create, list, get, update, fork."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import hashlib
import inspect
import json
import math
import numbers
import re
import secrets
import time
import unicodedata
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping, Sequence
from itertools import batched
from typing import TYPE_CHECKING, Annotated, Any, NoReturn, TypedDict

import httpx
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
    WebSocketException,
    status,
)
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.requests import HTTPConnection
from starlette.websockets import WebSocketState

from omnigent.codex_approval_modes import (
    CODEX_NATIVE_PERMISSION_VALUES,
)
from omnigent.db.db_models import LABEL_KEY_MAX_LEN
from omnigent.db.utils import (
    generate_agent_id,
    generate_conversation_id,
    generate_file_id,
    rollback_shared_reads,
    shared_read_scope,
)
from omnigent.debug_logging import (
    add_audit_attrs,
    debug_event,
    set_current_runner_id,
    set_current_user_id,
)

if TYPE_CHECKING:
    from omnigent.server.scheduled.task_policies import LaunchTree

from omnigent.entities import (
    Agent,
    CommentsFingerprint,
    Conversation,
    ResolvedAccess,
    ScheduledTask,
    StoredFile,
    synthesize_conversation_title,
)
from omnigent.entities.conversation import RUNTIME_MESSAGE_ORIGIN, MessageData
from omnigent.entities.pagination import PagedList
from omnigent.entities.permission import SessionPermission
from omnigent.errors import (
    ErrorCategory,
    ErrorCode,
    ErrorImpact,
    ErrorPhase,
    OmnigentError,
    StaleCursorError,
    WrongReplicaError,
)
from omnigent.harnesses.codex_native.side_chat import EFFORT_RESET_LABEL, is_side_chat_child
from omnigent.harnesses.codex_native.timeouts import (
    SETTINGS_FORWARD_TIMEOUT_SECONDS as _CODEX_SETTINGS_FORWARD_TIMEOUT_S,
)
from omnigent.inner._subprocess_lifecycle import (
    await_cleanup_task,
    await_joined,
    to_thread_joined,
)
from omnigent.models.model_override import validate_model_override
from omnigent.native._native_supersession import (
    REWIND_LINK_TEXT,
    REWIND_OUTCOME,
    supersession_notice_text,
)
from omnigent.native.native_coding_agents import native_coding_agent_for_wrapper_label
from omnigent.onboarding.sandboxes.registry import SandboxRegistryError
from omnigent.planes.api import RoleSessionRequest
from omnigent.planes.session_harness import resolve_continuation_harness
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
)
from omnigent.runner.routing import RunnerRouter, routing_host_id, routing_host_session
from omnigent.runner.session_init_protocol import build_runner_session_init_payload
from omnigent.runtime import (
    pending_elicitations,
    user_session_stream,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.policies.approval import _ELICITATION_MODE
from omnigent.server import session_live_state
from omnigent.server import session_pull_requests as server_prs
from omnigent.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_elicitation_registry,
    _harness_parked_elicitations,
    _harness_pre_resolved_elicitations,
    _ParkedHarnessElicitation,
    _PreResolvedHarnessElicitation,
)
from omnigent.server.activity_logging import ActivityLog, activity_log
from omnigent.server.agent_session_scope import (
    agent_scope_enabled,
    require_session_scope,
    scope_session_create,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
    AuthProvider,
    level_rank,
    level_satisfies,
)
from omnigent.server.background_session_titles import (
    BackgroundSessionTitleCoordinator,
    BackgroundTitleRequest,
)
from omnigent.server.bundles import (
    agent_needs_own_copy,
    copy_agent_bundle,
    validate_agent_bundle,
    validate_cross_user_agent,
)
from omnigent.server.creation_logging import creation_metadata, creation_stage, session_created
from omnigent.server.failed_status_diagnostics import bound_runner_connection
from omnigent.server.feature_flags import Feature, factory_enabled
from omnigent.server.host_registry import HostLaunchResult, HostRegistry, RunnerExitReports
from omnigent.server.launch_resolver import _derive_terminal_launch_args_from_spec
from omnigent.server.message_sender import session_sender_context
from omnigent.server.openapi_request_bodies import SESSION_CREATE_OPENAPI_EXTRA
from omnigent.server.permissions import (
    check_session_access,
    project_session_levels,
    session_access_roots,
    session_owner_id,
)
from omnigent.server.proactive_agent import (
    finish_provisioning as finish_proactive_provisioning,
)
from omnigent.server.proactive_agent import reject_proactive_agent_id
from omnigent.server.proactive_agent import (
    start_provisioning as start_proactive_provisioning,
)
from omnigent.server.project_session_cleanup import (
    guarded_launch_read,
    project_fence_options,
    project_requires_session_cleanup,
    runner_binding_options,
)
from omnigent.server.routes._agent_origin import is_agent_connection
from omnigent.server.routes._auth_helpers import SessionAccess
from omnigent.server.routes._auth_helpers import (
    get_permission_level as _get_permission_level,
)
from omnigent.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from omnigent.server.routes._auth_helpers import (
    is_session_owner as _is_session_owner,
)
from omnigent.server.routes._auth_helpers import (
    require_access as _require_access,
)
from omnigent.server.routes._auth_helpers import (
    require_access_and_level as _require_access_and_level,
)
from omnigent.server.routes._auth_helpers import (
    require_user as _require_user,
)
from omnigent.server.routes._content_type import (
    require_json_content_type,
    require_json_or_multipart_content_type,
)
from omnigent.server.routes._errors import (
    STALE_CURSOR_RESPONSE,
    agent_removed,
)
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.routes._host_launch import _deployment_is_sharded, routed_slice_key
from omnigent.server.routes._mac_chrome_input import (
    foreign_child_labels,
    stamp_provenance_tracking,
    tree_tracked,
)
from omnigent.server.routes._origin import require_trusted_origin
from omnigent.server.routes._session_create_validation import IdentitySessionTaken
from omnigent.server.routes._sessions.common import (
    _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY,
    _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
    _CLAUDE_NATIVE_PERMISSION_MODE_REVISION_LABEL_KEY,
    _CLAUDE_NATIVE_PERMISSION_MODES,
    _CLAUDE_NATIVE_UI_LABEL_KEY,
    _CLAUDE_NATIVE_UI_LABEL_VALUE,
    _CLAUDE_NATIVE_WRAPPER_LABEL_KEY,
    _CLAUDE_NATIVE_WRAPPER_LABEL_VALUE,
    _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
    _CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY,
    _CODEX_NATIVE_COLLABORATION_MODES,
    _CODEX_NATIVE_WRAPPER_LABEL_VALUE,
    _DEVIN_NATIVE_WRAPPER_LABEL_VALUE,
    _EXTERNAL_CONVERSATION_ITEM_TYPE,
    _FORK_HISTORY_NATIVE_HARNESSES,
    _TURN_LEVEL_CAP_LABEL,
    _logger,
    get_server_runner_router,
    set_server_runner_router,
)
from omnigent.server.routes._sessions.helpers import (
    _TUI_INJECT_FORWARD_TIMEOUT_S,
    SessionLiveness,
    _agent_carries_cursor_fork_history,
    _agent_carries_native_fork_history,
    _agent_forks_opencode_native_session,
    _announce_session_added,
    _apply_liveness_to_items,
    _authorize_bundled_parent_and_inherit_runner,
    _claude_launch_memory_labels_for_mode,
    _claude_native_owner_mode_from_args,
    _codex_plan_mode_enabled,
    _create_session_worktree,
    _delete_stored_session_bundle_after_failure,
    _discovery_key,
    _enforce_filesystem_attachment_policy,
    _filesystem_attachment_in_history,
    _forward_session_change_to_runner,
    _get_runner_client,
    _grant_default_public,
    _is_codex_native_subagent,
    _live_settings_change,
    _LiveSettingsChange,
    _multipart_missing_detail,
    _native_coding_agent_for_agent,
    _native_coding_agent_for_session,
    _note_settings_write,
    _notify_runner_of_bundled_child,
    _owns_host_runner,
    _parse_session_create_metadata,
    _permission_level_from_grants,
    _pin_claude_permission_launch_args,
    _presentation_labels_for_agent,
    _prune_session_read_state,
    _publish_codex_approval_mode,
    _publish_collaboration_mode,
    _publish_permission_mode,
    _publish_sandbox_status,
    _publish_session_superseded,
    _publish_terminal_pending,
    _reject_reserved_cost_control_label_seed,
    _reject_server_reserved_label_seed,
    _remembered_claude_continuation_mode,
    _remove_session_worktree_best_effort,
    _require_codex_approval_mode_forward,
    _require_collaboration_mode_forward,
    _require_cost_control_label_authority,
    _require_permission_mode_forward,
    _resolve_harness,
    _runner_supports_side_chat_settings,
    _RunnerForwardResult,
    _same_provider_family,
    _scope_muted_label_seed,
    _session_change_runner_resolvable,
    _session_status_cache,
    _session_status_from_cache,
    _set_read_state,
    _spec_harness,
    _start_managed_launch_task,
    _stop_superseded_loops,
    _surface_model_change_forward_failure,
    _title_content_from_item,
    _validate_terminal_launch_args,
    _validated_cost_control_mode_override,
    _validated_subagent_routing_override,
    reconcile_orphaned_running_status,
    tunnel_is_local,
)
from omnigent.server.routes._sessions.orchestration import (
    HOST_OFFLINE_HOLD_S,
    _best_effort_stop,
    _build_session_list_item,
    _build_session_response,
    _cancel_pending_archive_stop,
    _create_session_from_bundle,
    _create_session_from_existing_agent,
    _ensure_native_terminal_ready,
    _ensure_runner_relay_ready,
    _ensure_runner_session_initialized,
    _factory_parent_harness_match,
    _get_session_snapshot,
    _host_row_offline,
    _labels_for_viewer,
    _mark_session_moving,
    _NativeTerminalCheck,
    _persist_external_conversation_item,
    _persist_model_change_note,
    _publish_runner_recovered_status,
    _read_session_snapshot_inputs,
    _run_managed_launch,
    _session_is_moving,
    _session_is_starting,
    _settle_orphaned_running_rows,
    _spawn_archive_stop,
    _spec_leaves_permission_mode_open,
    _validate_session_model_selection,
    agent_creator_requires_role_approval,
    agent_home_factory_active,
    ensure_runner_connected,
    require_agent_create_keeps_approval,
)
from omnigent.server.routes.scheduled_task_permissions import request_from_agent
from omnigent.server.runner_session_init import complete_session_init
from omnigent.server.sandbox_profile_launch import prepare_profile, record_profile
from omnigent.server.scheduled import session_triggers
from omnigent.server.schemas import (
    AutomaticSessionRenameRequest,
    AutomaticSessionRenameResponse,
    CreatedSessionResponse,
    PaginatedList,
    ProjectSessionCreateRequest,
    ReadStatePutRequest,
    ResetSessionModelOverrideRequest,
    ResetSessionModelOverrideResponse,
    SessionCreateInput,
    SessionCreateMetadata,
    SessionCreateRequest,
    SessionEventInput,
    SessionFamily,
    SessionForkRequest,
    SessionLabelsResponse,
    SessionList,
    SessionListItem,
    SessionManagedHostRequest,
    SessionProjectSummary,
    SessionResponse,
    SessionRewindAttachment,
    SessionRewindRequest,
    SessionRewindResponse,
    SupersessionReason,
    UpdateSessionRequest,
)
from omnigent.server.session_instructions import SessionInstructionsRead, read_session_init_payload
from omnigent.server.session_journal import titled_for_workflow_run
from omnigent.server.session_level_cap import continuation_level_cap, has_level_cap
from omnigent.server.session_orchestration import (
    require_archive_outside_source_lineage,
    require_named_source_private,
    require_orchestration_source,
)
from omnigent.server.session_provenance import with_execution_source
from omnigent.server.session_sharing import (
    CONTINUATION_MAX_GRANTS,
    ProjectPolicyReads,
    drop_disallowed_continuation_grants,
    factory_session_policy_enabled,
    factory_session_policy_enabled_for,
    project_policy_read_scope,
    project_uses_factory,
)
from omnigent.server.session_stop_status import (
    SessionStopVerificationError,
    verify_session_stopped,
)
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.comment_store import CommentStore
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY as _CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
)
from omnigent.stores.conversation_store import (
    FORK_CONTINUATION_MAX_ITEMS,
    MUTED_LABEL_KEY,
    PINNED_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    RETIRED_PROJECT_LABEL_KEY,
    RUNNER_LIVENESS_TTL_S,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY,
    STARTUP_FAILURE_DETAIL_LABEL_KEYS,
    STARTUP_LABEL,
    STARTUP_SETTLED_BY_LABEL,
    BoundedSessionOwner,
    ConversationNotFoundError,
    SessionListCursor,
    SessionRepairMember,
    family_representative,
    muted_label_key,
    pinned_label_key,
    runner_seen_is_fresh,
)
from omnigent.stores.file_store import FileStore
from omnigent.stores.host_store import host_is_live
from omnigent.stores.permission_store import PermissionStore, read_all_grants
from omnigent.stores.project_store import ProjectStore, factory_config_enabled
from omnigent.stores.project_store.access import MAX_LEVELS_BATCH
from omnigent.stores.session_pull_request_store import SessionSummary
from omnigent.telemetry.surface import CLIENT_SURFACE_LABEL_KEY, resolve_session_surface
from omnigent.util.claude_launch_args import (
    claude_legacy_launch_prompt,
    without_claude_session_id_arg,
)
from omnigent.util.cost_plan import (
    reserved_cost_control_keys,
)
from omnigent.util.reasoning_effort import (
    EFFORT_CLEAR_VALUES,
    EFFORT_VALUES,
    validate_effort,
)
from omnigent.util.session_lifecycle import (
    labels_with_closed_status,
)
from omnigent.util.session_list_cursor import is_private_session_list_cursor
from omnigent.util.uuid import normalize_uuid, uuid_to_bytes
from omnigent.version import VERSION

# Harnesses whose sessions offer ``/rewind``.
_REWIND_HARNESSES = frozenset({"claude-sdk", "claude-native"})

# An image a prompt carries inline rather than as a stored file.
_INLINE_IMAGE_URL = re.compile(r"^data:image/[\w.+-]+;base64,", re.IGNORECASE)
# A document a prompt carries inline as ``input_file.file_data``, e.g. a PDF.
_INLINE_FILE_DATA = re.compile(
    r"^data:[\w.+-]+/[\w.+-]+(;[\w.+-]+=[^;,]*)*;base64,", re.IGNORECASE
)

# Continues a claude-sdk session in a fresh session on ``/clear`` once the
# release callback has freed its client; returns the new session's id.
ClearSessionIntoFreshSession = Callable[
    [Request, Conversation, Callable[[], Awaitable[None]]], Awaitable[str]
]
# Creates a top-level session from a server-built body, as ``POST /v1/sessions`` does
# for a person's request: ``(request, user_id, body, *, identity_source=None,
# level_cap=None, role_session=None)``.
PersonSessionCreate = Callable[..., Awaitable[SessionResponse]]
PersonSessionArchive = Callable[..., Awaitable[bool]]
RoleSessionReplace = Callable[
    [
        Request,
        Conversation,
        str,
        Callable[[], Awaitable[bool]],
        Callable[[], Awaitable[Conversation]],
        Callable[[], Awaitable[None]],
        Callable[[Conversation], Awaitable[tuple[str | None, Agent | None]]],
    ],
    Awaitable[tuple[str, bool]],
]
_SESSION_LIST_BATCH_SIZE = 1000
_SESSION_GRANT_BATCH_SIZE = 500
# Four UTF-8 bytes per character keep each encoded slice within 16 KiB.
_CURSOR_FILTER_CHUNK_CHARS = 4 * 1024
# How many exact label keys one labels read may ask for.
_MAX_LABEL_KEYS = 16


def _fold_label_key(key: str) -> str:
    """Fold a label key the way the MySQL key column compares: case, accents, trailing spaces."""
    if key.isascii():
        return key.lower().rstrip(" ")
    unaccented = "".join(
        char for char in unicodedata.normalize("NFKD", key) if not unicodedata.combining(char)
    )
    return unaccented.casefold().rstrip(" ")


# Labels one session update may set, well above real use, so per-key checks stay bounded.
_MAX_UPDATE_LABEL_KEYS = 1000


# Labels only the session's owner may write, as lowercase keys: each sets how the
# session's host runs it.
_OWNER_ONLY_PERMISSION_LABEL_KEYS: frozenset[str] = frozenset(
    key.lower()
    for key in (
        _CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
        _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
        _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
    )
)


def _is_printable_ascii(key: str) -> bool:
    """Whether every character of a label key is printable ASCII, checked in C."""
    return key.isascii() and key.isprintable()


def _label_key_needs_owner(key: str) -> bool:
    """Whether a request's label key needs owner access, checked before any Unicode work.
    A non-ASCII key may fold onto an owner-only key in the database, so it always needs owner."""
    if not _is_printable_ascii(key):
        return True
    return key.lower().rstrip(" ") in _OWNER_ONLY_PERMISSION_LABEL_KEYS


def _owner_only_label_values(labels: Mapping[str, str], canonical_key: str) -> list[str]:
    """Values of every body key that may be one owner-only key once the database folds it.
    Any non-ASCII key counts too, since some fold onto the canonical key under the collation."""
    canonical = _fold_label_key(canonical_key)
    return [
        value
        for key, value in labels.items()
        if not _is_printable_ascii(key) or _fold_label_key(key) == canonical
    ]


# Wider re-reads one session-list page may spend making room for dropped side
# chats. Past this a long run of side chats returns a short page with
# ``has_more``, and the client continues from ``last_id``.
_SIDE_CHAT_PAGE_REREADS = 3


def _cursor_filter_digest(value: str | None) -> str | None:
    if value is None:
        return None
    digest = hashlib.sha256()
    for offset in range(0, len(value), _CURSOR_FILTER_CHUNK_CHARS):
        digest.update(value[offset : offset + _CURSOR_FILTER_CHUNK_CHARS].encode())
    return digest.hexdigest()


def _project_levels(
    user_id: str | None,
    conversations: Sequence[Conversation],
    perms_by_conv: Mapping[str, list[SessionPermission]],
    user_is_admin: bool,
) -> dict[str, int]:
    """Levels list rows get through their projects, asked only for rows below MANAGE."""
    below = [
        conv
        for conv in conversations
        if conv.agent_id is not None
        and not level_satisfies(
            _permission_level_from_grants(user_id, perms_by_conv.get(conv.id, []), user_is_admin),
            LEVEL_MANAGE,
        )
    ]
    return project_session_levels(user_id, below)


@dataclasses.dataclass
class _ProjectAclReads:
    """A list request's or watch's roots, projects, misses and root access, for all its checks."""

    loaded: dict[str, Conversation | None] = dataclasses.field(default_factory=dict)
    projects: ProjectPolicyReads = dataclasses.field(default_factory=ProjectPolicyReads)
    grants: dict[str, list[SessionPermission]] = dataclasses.field(default_factory=dict)
    snapshots: dict[str, list[SessionPermission]] = dataclasses.field(default_factory=dict)
    levels: dict[str, int | None] = dataclasses.field(default_factory=dict)


def _shared_rows_in_factory_projects(
    user_id: str,
    conversations: Sequence[Conversation],
    perms_by_conv: Mapping[str, list[SessionPermission]],
    permission_store: PermissionStore,
    conversation_store: ConversationStore,
    reads: _ProjectAclReads,
) -> bool:
    """Whether a live Factory project could change a row *user_id*'s grant gives them."""

    def reached(conv: Conversation) -> bool:
        own = _permission_level_from_grants(user_id, perms_by_conv.get(conv.id, []), False)
        if own is None:
            # A child's root governs its access, so it can reach one without a grant of its own.
            return conv.parent_conversation_id is not None
        # The root governs a child's access, so a child's own grant never owns it.
        root = (
            conv
            if conv.parent_conversation_id is None
            else reads.loaded.get(conv.root_conversation_id or conv.parent_conversation_id)
        )
        # Unread roots are read; owning both root and row leaves a live project nothing to change.
        return root is None or not (
            level_satisfies(
                _permission_level_from_grants(user_id, perms_by_conv.get(root.id, []), False),
                LEVEL_OWNER,
            )
            and level_satisfies(own, LEVEL_OWNER)
        )

    shared = [conv for conv in conversations if reached(conv)]
    if not shared:
        return False
    roots = session_access_roots(conversation_store, shared, reads.loaded)
    return bool(
        permission_store.factory_projects(
            [root.project_id for root in roots.values() if root is not None and root.project_id]
        )
    )


# One bounded read: the batch's project rows are read once for both decisions.
@project_policy_read_scope()
def _project_acl_levels(
    user_id: str | None,
    conversations: Sequence[Conversation],
    perms_by_conv: dict[str, list[SessionPermission]],
    user_is_admin: bool,
    permission_store: PermissionStore,
    conversation_store: ConversationStore,
    *,
    follow_project_acl: bool,
    reads: _ProjectAclReads | None = None,
) -> tuple[set[str], dict[str, int]]:
    """A batch's live Factory rows and project levels; shared rows follow their owner's flag."""
    reads = _ProjectAclReads() if reads is None else reads
    reads.loaded.update((conv.id, conv) for conv in conversations)
    follow_project_acl = follow_project_acl or (
        user_id is not None
        and not user_is_admin
        and factory_session_policy_enabled()
        and _shared_rows_in_factory_projects(
            user_id, conversations, perms_by_conv, permission_store, conversation_store, reads
        )
    )
    if user_is_admin or user_id is None or not follow_project_acl:
        return set(), _project_levels(user_id, conversations, perms_by_conv, user_is_admin)
    roots = session_access_roots(conversation_store, conversations, reads.loaded)

    def may_be_governed(conv: Conversation) -> bool:
        if conv.parent_conversation_id is not None:
            return True
        grants = perms_by_conv.get(conv.id, [])
        level = _permission_level_from_grants(user_id, grants, False)
        return level is not None and (
            not level_satisfies(level, LEVEL_OWNER)
            or any(grant.user_id not in (user_id, RESERVED_USER_PUBLIC) for grant in grants)
        )

    candidates = [
        root
        for conv in conversations
        if (root := roots.get(conv.id)) is not None and root.project_id and may_be_governed(conv)
    ]
    enabled_projects = permission_store.factory_projects(
        [root.project_id for root in candidates if root.project_id]
    )
    governed = {
        conv.id: root
        for conv in conversations
        if (root := roots.get(conv.id)) is not None and root.project_id in enabled_projects
    }
    governing_roots = {root.id: root for root in governed.values()}
    cached = {key: value for key, value in reads.snapshots.items() if key in governing_roots}
    perms_by_conv.update({**cached, **reads.grants, **perms_by_conv})
    missing_grants = [root_id for root_id in governing_roots if root_id not in perms_by_conv]
    grantee_roots = {user_id: missing_grants, RESERVED_USER_PUBLIC: missing_grants}
    for root_id in missing_grants:
        root = governing_roots[root_id]
        assert root.project_id is not None
        owner_id = enabled_projects[root.project_id].user_id
        if owner_id is not None and owner_id not in (user_id, RESERVED_USER_PUBLIC):
            grantee_roots.setdefault(owner_id, []).append(root_id)
    for grantee, root_ids in grantee_roots.items():
        for chunk in batched(root_ids, MAX_LEVELS_BATCH):
            grants_by_root = permission_store.list_for_sessions(list(chunk), user_id=grantee)
            for root_id, grants in grants_by_root.items():
                perms_by_conv.setdefault(root_id, []).extend(grants)
    for root in governing_roots.values():
        grants = perms_by_conv.get(root.id, [])
        # One grant per user and session, so each grantee's level is its only grant's.
        by_user = {grant.user_id: grant.level for grant in grants}
        access = permission_store.filter_session_access(
            user_id,
            root.id,
            ResolvedAccess(False, by_user.get(user_id), by_user.get(RESERVED_USER_PUBLIC)),
            project_id=root.project_id,
            factory_project=True,
        )
        kept = [grant for grant in grants if grant.level == LEVEL_OWNER]
        if access.user_grant_level is not None:
            kept.append(SessionPermission(user_id, root.id, access.user_grant_level))
        if access.public_grant_level is not None:
            kept.append(
                SessionPermission(RESERVED_USER_PUBLIC, root.id, access.public_grant_level)
            )
        perms_by_conv[root.id] = reads.grants[root.id] = kept
    unique_roots = {root.id: root for root in roots.values() if root is not None}
    asked = [root for root in unique_roots.values() if root.id not in reads.levels]
    reads.levels.update(dict.fromkeys(root.id for root in asked))
    reads.levels.update(_project_levels(user_id, asked, perms_by_conv, user_is_admin))
    levels = {}
    for conv in conversations:
        root = governed.get(conv.id)
        own = None
        if root is not None and root.id != conv.id:
            own = _permission_level_from_grants(user_id, perms_by_conv.get(conv.id, []), False)
            perms_by_conv[conv.id] = list(perms_by_conv.get(root.id, []))
        level = reads.levels.get(root.id if root is not None else conv.id)
        # A child its root shows also keeps its own grant's level, as GET does.
        if own is not None and (
            level is not None
            or _permission_level_from_grants(user_id, perms_by_conv[conv.id], False) is not None
        ):
            level = own if level is None else max(level, own, key=level_rank)
        if level is not None:
            levels[conv.id] = level
    return set(governed), levels


def _update_skips_approval(body: UpdateSessionRequest, *, harness: str | None = None) -> bool:
    """Whether a session edit asks for a mode or launch args that skip approval, or turns
    on Codex's sandbox bypass."""
    from omnigent.server.routes._session_create_validation import permission_mode_skips_approval
    from omnigent.server.scheduled.fire import launch_args_skip_approval

    labels = body.labels or {}
    return (
        (
            body.permission_mode is not None
            and permission_mode_skips_approval(body.permission_mode, harness=harness)
        )
        or (
            body.approval_mode is not None
            and permission_mode_skips_approval(body.approval_mode, harness="codex-native")
        )
        or launch_args_skip_approval(body.terminal_launch_args or [], harness=harness)
        or "1" in _owner_only_label_values(labels, _CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY)
        or any(
            permission_mode_skips_approval(value, harness="claude-native")
            for value in _owner_only_label_values(labels, _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY)
        )
    )


def _validate_factory_role_edit(
    session: Conversation | None,
    body: UpdateSessionRequest,
    *,
    harness: str | None,
    skips_approval: bool,
) -> None:
    """Validate a Factory role's permission or launch-argument edit.

    A role's session runs with the project owner's credentials, so it never switches to
    a mode that skips approval, even at the owner's request. The server sets the role
    label itself, so this reads only the session row, never a Factory table, and an
    ordinary session is unaffected.

    :raises OmnigentError: ``INVALID_INPUT`` for a role's session.
    """
    from omnigent.factory.role_launch import role_requires_approval

    if session is not None and role_requires_approval(session.labels or {}):
        from omnigent.factory.role_launch import role_permission_args

        if skips_approval:
            _require_exact_update_permission_modes(body, harness="claude-native")
            raise OmnigentError(
                "A Factory role's session can't use a mode that skips approval",
                code=ErrorCode.INVALID_INPUT,
            )
        if body.permission_mode is not None or body.approval_mode is not None:
            role_permission_args(harness, body.permission_mode or body.approval_mode)
        for value in _owner_only_label_values(
            body.labels or {}, _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY
        ):
            role_permission_args("claude-native", value)
        if body.terminal_launch_args is not None:
            body.terminal_launch_args = role_permission_args(harness, None)


def _require_exact_update_permission_modes(
    body: UpdateSessionRequest, *, harness: str | None
) -> None:
    from omnigent.server.routes._session_create_validation import require_exact_permission_mode

    require_exact_permission_mode(body.permission_mode, harness=harness)
    require_exact_permission_mode(body.approval_mode, harness="codex-native")
    for value in _owner_only_label_values(
        body.labels or {}, _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY
    ):
        require_exact_permission_mode(value, harness="claude-native")


def _validate_session_approval_edit(
    session: Conversation | None,
    body: UpdateSessionRequest,
    *,
    agent_scoped: bool,
    agent_store: AgentStore,
    agent_cache: AgentCache | None,
    request: Request | None = None,
) -> bool:
    """Validate role edits and interpret launch settings once, in a worker thread."""
    from omnigent.factory.role_launch import require_role_launch_flags, role_requires_approval
    from omnigent.harness_aliases import canonicalize_harness

    role_edit = session is not None and role_requires_approval(session.labels or {})
    if not agent_scoped and not role_edit:
        return False
    if role_edit:
        require_role_launch_flags(body.terminal_launch_args)
    # Explicit skip flags apply to every harness; only Codex interprets config policy.
    skips_approval = _update_skips_approval(body, harness="claude-native")
    codex_might_skip = (
        not skips_approval and bool(body.terminal_launch_args) and _update_skips_approval(body)
    )
    # Genie runs with full access when its args name no mode, so even [] can skip approval.
    genie_might_skip = (
        not skips_approval
        and body.terminal_launch_args is not None
        and _update_skips_approval(body, harness="genie")
    )
    role_needs_harness = role_edit and (
        body.permission_mode is not None
        or body.approval_mode is not None
        or body.terminal_launch_args is not None
    )
    pi_edit = agent_scoped and not role_edit and body.terminal_launch_args is not None
    harness = None
    if (
        agent_scoped and (skips_approval or codex_might_skip or genie_might_skip or pi_edit)
    ) or role_needs_harness:
        harness = _resolve_harness(session, agent_store=agent_store, agent_cache=agent_cache)
    if codex_might_skip:
        skips_approval = canonicalize_harness(harness) in (None, "codex-native")
    if genie_might_skip and not skips_approval:
        from omnigent.native.permission_modes import genie_permission_mode_from_launch_args

        # An unresolved harness counts as Genie only for a session that carries Genie's flag.
        skips_approval = canonicalize_harness(harness) == "genie" or (
            harness is None
            and session is not None
            and genie_permission_mode_from_launch_args(session.terminal_launch_args) is not None
        )
    if pi_edit and canonicalize_harness(harness) == "pi-native":
        from omnigent.factory.role_launch import agent_approval_launch_args

        try:
            launch_args = agent_approval_launch_args("pi-native", body.terminal_launch_args)
        except ValueError:
            skips_approval = True
        else:
            if request is not None and agent_home_factory_active(request):
                body.terminal_launch_args = launch_args
    _validate_factory_role_edit(session, body, harness=harness, skips_approval=skips_approval)
    return skips_approval


async def _require_role_sessions_stay(
    factory: Any,
    project_store: ProjectStore | None,
    members: list[Conversation],
    target_project_id: str | None,
) -> None:
    """Refuse taking a Factory role session out of its project while its owner has Factory on.

    The role's owner is its project's owner, read by primary key for the projects that
    role sessions would leave, so the lookup is bounded and runs only when one would.

    :raises OmnigentError: ``CONFLICT`` when a role member would leave its project.
    """
    leaving = {
        member.project_id
        for member in members
        if PROJECT_IDENTITY_LABEL_KEY in (member.labels or {})
        and member.project_id is not None
        and member.project_id != target_project_id
    }
    if not leaving or project_store is None:
        return
    projects = await asyncio.to_thread(project_store.get_for_access, sorted(leaving))
    if any(factory.enabled_for(project.user_id) for project in projects.values()):
        raise OmnigentError(
            "A Factory role's session stays in its project. "
            "Its session family can't be moved to another project or unfiled.",
            code=ErrorCode.CONFLICT,
        )


def _heads_family(members: list[Conversation], session_id: str) -> bool:
    """Whether *session_id* moves and pins the family *members* make up, by the listing rule."""
    if not members:
        return True
    representative = family_representative(members, members[0].family_id or session_id)
    return representative is not None and representative.id == session_id


async def _refuse_role_project_move(
    request: Request,
    session_id: str,
    body: UpdateSessionRequest,
    *,
    user_id: str | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    project_store: ProjectStore | None,
) -> list[Conversation] | None:
    """Refuse a project move that would take a role session out of its project, before writes.

    A role's session belongs to its Factory project, and filing a family moves every
    member. Runs no query unless the deployment may enable Factory, and checks the caller
    owns each member before saying why.

    :returns: The family it read for a project move, so the move doesn't read it again.
    :raises OmnigentError: ``CONFLICT`` when a role session would leave its project.
    """
    factory = getattr(request.app.state, "factory", None)
    if factory is None or not factory.may_be_enabled():
        return None
    if body.project_id is None:
        return None
    members = await asyncio.to_thread(conversation_store.get_session_family, session_id)
    # The move path's own representative check, first as there, so a member gets that error.
    if not _heads_family(members, session_id):
        raise OmnigentError(
            "Only the family representative can move or pin the family",
            code=ErrorCode.CONFLICT,
        )
    for member in members:
        await _require_access(
            user_id, member.id, LEVEL_OWNER, permission_store, conversation_store
        )
    # Deleting a project archives and unfiles each family: a role session archived by this
    # request may leave, but unfiling moves the whole family, so no other live role may.
    if body.archived is True and not body.project_id:
        others = [member for member in members if member.id != session_id and not member.archived]
        await _require_role_sessions_stay(factory, project_store, others, None)
        return members
    await _require_role_sessions_stay(factory, project_store, members, body.project_id or None)
    return members


def _without_side_chats(conversations: list[Conversation]) -> list[Conversation]:
    """Drop side chats, which surface as Workspace-rail tabs rather than sidebar rows."""
    return [conv for conv in conversations if SIDE_CHAT_LABEL_KEY not in (conv.labels or {})]


def _list_page_without_side_chats(
    read_page: Callable[[int], PagedList[Conversation]], limit: int, *, allow_reread: bool
) -> PagedList[Conversation]:
    """
    Read up to ``limit`` sessions, re-reading a wider range when side chats crowd them out.

    Every read starts from the caller's cursor and the result is one read's rows and
    cursor, so rows changing between reads cannot duplicate or skip sessions, and no
    internal cursor can go stale.

    :param read_page: Reads the requested range with the given row limit.
    :param limit: Maximum number of visible sessions to return.
    :param allow_reread: Whether a short page may be re-read with a wider limit.
    :returns: The visible sessions and the store's cursor for them.
    """
    page = read_page(limit)
    visible = _without_side_chats(page.data)
    read_limit = limit
    for _ in range(_SIDE_CHAT_PAGE_REREADS if allow_reread else 0):
        if not page.has_more or len(visible) >= limit:
            break
        # The store returned fewer rows than it was asked for while reporting more,
        # so it stopped at a bound of its own (a budgeted search). A wider read from
        # the same cursor would only repeat it.
        if len(page.data) < read_limit:
            break
        # Room for exactly the side chats seen so far, so the wider read holds at
        # most ``limit`` visible rows unless rows changed in between.
        wider_limit = limit + len(page.data) - len(visible)
        wider = read_page(wider_limit)
        read_limit = wider_limit
        wider_visible = _without_side_chats(wider.data)
        if len(wider_visible) > limit:
            break
        page, visible = wider, wider_visible
    page.data = visible
    return page


def _require_attachment_compatible_history(
    session_id: str,
    target_agent: Agent,
    conversation_store: ConversationStore,
    file_store: FileStore | None,
    *,
    up_to_response_id: str | None = None,
    before_item_id: str | None = None,
    target_harness: str | None = None,
) -> str | None:
    """Reject a target that cannot replay files in the retained transcript.

    :param session_id: Source session whose history will be retained.
    :param target_agent: Agent selected for the fork or in-place switch.
    :param conversation_store: Store containing the ordered source history.
    :param file_store: Store containing authoritative attachment filenames.
    :param up_to_response_id: Inclusive fork cutoff, or all history when absent.
    :param before_item_id: Exclusive cutoff, e.g. ``"msg_abc"``.
    :param target_harness: The harness the target runs when it isn't the
        agent's declared one, e.g. a continuation's ``"claude-native"`` override.
    :returns: A retained filesystem attachment's name, or ``None``.
    :raises OmnigentError: If the target cannot open a referenced attachment.
    """
    from omnigent.inner.native_attachments import FILESYSTEM_ATTACHMENT_HARNESSES

    filename = _filesystem_attachment_in_history(
        session_id,
        conversation_store,
        file_store,
        up_to_response_id=up_to_response_id,
        before_item_id=before_item_id,
    )
    if filename is not None:
        if target_harness is None:
            native = _native_coding_agent_for_agent(target_agent)
            target_harness = native.harness if native is not None else None
        if target_harness not in FILESYSTEM_ATTACHMENT_HARNESSES:
            raise OmnigentError(
                f"This history includes '{filename}', which requires "
                "Claude Code or Codex. Choose one of those harnesses, "
                "or fork from before the attachment was sent.",
                code=ErrorCode.INVALID_INPUT,
            )
    return filename


async def _wake_runner_for_model_change(
    request: Request,
    conv: Conversation,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
) -> Conversation:
    """Restore a sleeping native session before applying an explicit model pick."""
    if await _get_runner_client(conv.id, runner_router) is not None:
        return conv
    runner_client, conv = await ensure_runner_connected(
        session_id=conv.id,
        conv=conv,
        app_state=request.app.state,
        conversation_store=conversation_store,
        runner_router=runner_router,
        raise_host_refusal=True,
        request=request,
    )
    if runner_client is None:
        raise OmnigentError(
            "Cannot switch models while the session host is offline. Reconnect the host and retry.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    terminal_ready = await _ensure_runner_session_initialized(
        conv.id,
        conv,
        runner_client,
        conversation_store,
        initializer=getattr(request.app.state, "runner_session_initializer", None),
        suppress_recovery_turn=True,
        require_success=True,
    )
    if not terminal_ready:
        outcome = await _ensure_native_terminal_ready(
            runner_client,
            conv.id,
            conv,
            persist_resource_event=False,
            runner_router=runner_router,
        )
        if outcome.error is not None:
            raise OmnigentError(outcome.error.message, code=ErrorCode.RUNNER_UNAVAILABLE)
    await _ensure_runner_relay_ready(
        conv.id, conv.runner_id, runner_client, conversation_store, conversation=conv
    )
    return conv


_CODEX_SETTINGS_RESTORED_MESSAGE = (
    "The terminal did not apply the model and reasoning effort changes. "
    "The previous selections have been restored."
)


async def _require_archive_teardown_replica(
    request: Request,
    session_id: str,
    conversation_store: ConversationStore,
    conversation: Conversation | None = None,
) -> None:
    """
    Reject an archive this replica cannot tear down, before the flag commits.

    Archive stops the session's host-launched runner over the host's tunnel,
    which only the replica holding that tunnel can reach. Committing the flag
    on any other replica hides the session while its runner keeps running and
    accepting turns, so a live host held elsewhere gets ``WRONG_REPLICA`` and
    the client re-addresses with the host's slice key.

    :param request: The PATCH request, for this replica's host registry/store.
    :param session_id: Session being archived, e.g. ``"conv_abc123"``.
    :param conversation_store: Store to read the session's host binding from.
    :param conversation: The session's row when the caller already read it,
        or ``None`` to read it here.
    :raises WrongReplicaError: When the session's routing host is live on
        another replica of a sharded deployment.
    """
    if not _deployment_is_sharded():
        return
    host_registry = getattr(request.app.state, "host_registry", None)
    host_store = getattr(request.app.state, "host_store", None)
    if host_registry is None or host_store is None:
        return
    conv = conversation or await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if conv is None or conv.runner_id is None:
        return
    # A sub-agent or side chat on its ancestor's runner inherits that ancestor's host.
    owner = await asyncio.to_thread(routing_host_session, conv, conversation_store)
    if owner is None or owner.host_id is None or owner.runner_id != conv.runner_id:
        return
    host_id = owner.host_id
    if host_registry.get(host_id) is not None:
        return
    host = await asyncio.to_thread(host_store.get_host, host_id)
    # An offline host has no runner to stop; archiving it here loses nothing.
    if host is not None and host_is_live(host):
        raise WrongReplicaError(
            "host is on another replica; retry with the host's slice key", host_id=host_id
        )


async def _require_archive_spares_source_runner(
    request: Request,
    session_id: str,
    conversation_store: ConversationStore,
) -> None:
    """
    Refuse an agent-tool archive whose teardown would stop the caller's runner.

    Archive stops a host runner the target owns. A caller on that runner, such
    as a sibling left on it after their parent was rebound, would stop mid-turn.
    A caller archiving itself is deferred until its turn ends, so it is allowed.

    :param request: The PATCH request; its orchestration-source header names the caller.
    :param session_id: Session being archived, e.g. ``"conv_abc123"``.
    :param conversation_store: Store to read both sessions' runner bindings from.
    :raises OmnigentError: ``FORBIDDEN`` when the caller shares a runner the target owns.
    """
    raw_source = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
    if not raw_source:
        return
    source_id = normalize_uuid(raw_source)
    if not source_id or source_id == normalize_uuid(session_id):
        return
    target = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    source = await asyncio.to_thread(conversation_store.get_conversation, source_id)
    if target is None or source is None or not source.runner_id:
        return
    if source.runner_id == target.runner_id and await _owns_host_runner(
        target, conversation_store
    ):
        raise OmnigentError(
            "An agent cannot archive a session that owns the runner it runs on",
            code=ErrorCode.FORBIDDEN,
        )


def _runner_reply_field(body: str, key: str) -> object:
    """Return *key* from a runner's JSON reply, or ``None`` when it has none."""
    try:
        result = json.loads(body)
    except ValueError:
        return None
    return result.get(key) if isinstance(result, dict) else None


async def _restore_refused_settings(
    conversation_store: ConversationStore,
    session_id: str,
    *,
    previous: Conversation,
    attempted: Conversation,
    restore_model: bool,
    live_change: _LiveSettingsChange | None,
    began: int,
    saved: int,
    restore_effort: bool = True,
) -> None:
    """Undo a refused live change, keeping newer writes and restoring what it replaced."""
    from omnigent.server.routes.sessions.routes_events import (
        _raise_if_runner_re_tunnelled_to_another_replica,
    )

    # A runner that re-tunnelled is ordered by its new replica, which may have applied
    # a newer selection; re-address the request there instead of undoing it here.
    await _raise_if_runner_re_tunnelled_to_another_replica(
        session_id, attempted.runner_id, conversation_store
    )
    restore = {"reasoning_effort": restore_effort, "model_override": restore_model}
    replaced = {
        "reasoning_effort": previous.reasoning_effort,
        "model_override": previous.model_override,
    }
    if live_change is not None:
        for key, wanted in restore.items():
            if wanted:
                restore[key], replaced[key] = live_change.restore_target(
                    key, replaced[key], began=began, saved=saved
                )
    await asyncio.to_thread(
        conversation_store.restore_session_settings_if_matches,
        session_id,
        previous=dataclasses.replace(previous, **replaced),
        attempted=attempted,
        restore_effort=restore["reasoning_effort"],
        restore_model=restore["model_override"],
    )


def _codex_update_unconfirmed(result: _RunnerForwardResult) -> bool:
    """Return whether Codex timed out before confirming a settings update it may still apply."""
    return _runner_reply_field(result.body, "error") == "codex_native_settings_update_timeout"


def _unsupported_model_detail(result: _RunnerForwardResult | None) -> str | None:
    """Return the runner's reason when the terminal has no way to select the requested model."""
    if result is None or _runner_reply_field(result.body, "error") != (
        "claude_native_model_unsupported"
    ):
        return None
    detail = _runner_reply_field(result.body, "detail")
    return detail if isinstance(detail, str) and detail else "This terminal cannot use that model."


class _SessionListCursorOptions(TypedDict, total=False):
    cursor_positions: Mapping[str, SessionListCursor]
    cursor_grants: Mapping[str, BoundedSessionOwner]


@dataclasses.dataclass(frozen=True)
class _SessionBatchReads:
    """Per-batch enrichment reads behind one ``GET /sessions`` page."""

    conversations: list[Conversation]
    conv_ids: list[str]
    perms_by_conv: dict[str, list[SessionPermission]]
    agents_by_id: dict[str, Agent]
    child_ids_by_parent: dict[str, list[str]]
    comments_fingerprints: dict[str, CommentsFingerprint]
    pull_request_summaries: dict[str, SessionSummary]
    project_levels: dict[str, int] = dataclasses.field(default_factory=dict)
    # Resolved after the read scope closes: a harness lookup may fetch a bundle.
    agent_names_by_id: dict[str, str] = dataclasses.field(default_factory=dict)
    harnesses_by_id: dict[str, str | None] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class _SessionPageReads:
    """Store reads behind one ``GET /sessions`` page, taken in a single read burst."""

    page: PagedList[Conversation]
    page_boundary: dict[str, Any] | None = None
    family_info: dict[str, SessionFamily] = dataclasses.field(default_factory=dict)
    user_is_admin: bool = False
    batches: list[_SessionBatchReads] = dataclasses.field(default_factory=list)
    side_boundaries: list[Conversation] = dataclasses.field(default_factory=list)
    denied_side_boundaries: set[str] = dataclasses.field(default_factory=set)


@dataclasses.dataclass(frozen=True)
class _WatchedRowReads:
    """Per-row enrichment reads behind one ``WS /sessions/updates`` pull."""

    agents_by_id: dict[str, Agent]
    child_ids_by_parent: dict[str, list[str]]
    comments_fingerprints: dict[str, CommentsFingerprint]
    pull_request_summaries: dict[str, SessionSummary]


# Request work running on after its request was cancelled.
# custom-lint: disable-next=workspace-scoped-cache -- holds globally unique task objects
_unattended_work: set[asyncio.Task[Any]] = set()


def _forget_unattended(done: asyncio.Task[Any]) -> None:
    """Drop finished work, logging a failure no request is left to report."""
    _unattended_work.discard(done)
    if not done.cancelled() and (error := done.exception()) is not None:
        _logger.warning(
            "%s failed after its request was cancelled", done.get_name(), exc_info=error
        )


async def _finish_despite_cancellation[T](
    work: Coroutine[Any, Any, T], *, name: str, store: ConversationStore | None = None
) -> T:
    """Await *work*, letting it run to its end if the request is cancelled.

    *store*, when given, starts the task (:meth:`ConversationStore.create_background_task`).
    """
    task = (
        store.create_background_task(work, name=name)
        if store is not None
        else asyncio.create_task(work, name=name)
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Work that failed just before the cancellation landed still needs its failure logged.
        _unattended_work.add(task)
        task.add_done_callback(_forget_unattended)
        raise


@dataclasses.dataclass
class _UnreturnedCreate:
    """The persisted session a failing create must undo, once one exists."""

    session_id: str | None = None
    # The session as its runner knows it, or None when it was created on no runner.
    runner_routing: Conversation | None = None
    remove_worktree: Callable[[], Awaitable[None]] | None = None
    # Whether the create set the session's terminal spin-up flag.
    terminal_pending: bool = False
    run_delete_hooks: bool = True

    def persisted(
        self,
        session_id: str | None,
        runner_routing: Conversation | None,
        remove_worktree: Callable[[], Awaitable[None]] | None,
    ) -> None:
        """Record the new session, or only its worktree before the insert.

        From here on a failing create undoes what is recorded.
        """
        self.session_id = session_id
        self.runner_routing = (
            runner_routing
            if runner_routing is not None and runner_routing.runner_id is not None
            else None
        )
        self.remove_worktree = remove_worktree


# Most files a continuation fork copies, refused beyond that rather than copied in part.
FORK_CONTINUATION_MAX_FILES = 1000


def _grant_continuation(permission_store: Any, session_id: str, grants: dict[str, int]) -> None:
    """Give *session_id* each of *grants* (grantee to level), in one worker call."""
    for user_id, level in grants.items():
        permission_store.grant(user_id, session_id, level)


async def _check_session_placement(
    request: Request, conversation: Conversation, runner_id: str
) -> None:
    """An extension point for deployments that restrict which runners and hosts a session may use.

    The hook is ``app.state.session_placement_check(request, session_id, runner_id)``.
    Raise to refuse the bind, normally with ``HTTPException`` to return its status and detail.
    The return value is ignored, so returning ``False`` still allows the bind.
    A sync hook receives the live ``Request`` in a worker thread; an async hook
    or a returned awaitable is awaited on the event loop.
    The hook is skipped for an empty target, the session's current runner, or no hook set.
    """
    if not runner_id or runner_id == conversation.runner_id:
        return
    check = getattr(request.app.state, "session_placement_check", None)
    if check is None:
        return
    result = await asyncio.to_thread(check, request, conversation.id, runner_id)
    if inspect.isawaitable(result):
        await result


def _session_updates_rescan_interval_s(app_state: object) -> float:
    """The ``WS /sessions/updates`` rescan cadence, from the optional hook.

    A deployment may set ``app.state.session_updates_rescan_interval_s`` to a
    callable returning seconds. Each open stream reads it before every rescan, so
    it must be cheap and must not block, and a change applies without a restart.
    A hook that raises, or returns anything but a positive finite number (a string
    or a bool doesn't count), logs a warning and uses
    ``_SESSION_UPDATES_RESCAN_INTERVAL_S``. A rescan slower than the heartbeat
    interval still sends an idle stream's heartbeat on time.

    :param app_state: The app's ``state``, e.g. ``websocket.app.state``.
    :returns: The interval in seconds, e.g. ``4.0``.
    """
    from omnigent.server.routes import sessions as _sf

    interval_fn = getattr(app_state, "session_updates_rescan_interval_s", None)
    if interval_fn is None:
        return _sf._SESSION_UPDATES_RESCAN_INTERVAL_S
    try:
        value = interval_fn()
        # Only a number counts; float() would also take "5", b"5" or True.
        is_number = isinstance(value, numbers.Real) and not isinstance(value, bool)
        interval_s = float(value) if is_number else math.nan
    except Exception:  # A deployment hook must not stop the stream.
        _logger.warning(
            "session_updates_rescan_interval_s raised; using the default", exc_info=True
        )
        return _sf._SESSION_UPDATES_RESCAN_INTERVAL_S
    if not math.isfinite(interval_s) or interval_s <= 0:
        _logger.warning("session_updates_rescan_interval_s returned %r; using the default", value)
        return _sf._SESSION_UPDATES_RESCAN_INTERVAL_S
    return interval_s


def register_core_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    file_store: FileStore | None = None,
    artifact_store: ArtifactStore | None = None,
    runner_router: RunnerRouter | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    agent_cache: AgentCache | None = None,
    liveness_lookup: Callable[[list[str]], dict[str, SessionLiveness]] | None = None,
    comment_store: CommentStore | None = None,
    runner_tunnel_tokens: frozenset[str] | None = None,
    runner_exit_reports: RunnerExitReports | None = None,
    host_registry: HostRegistry | None = None,
    project_store: ProjectStore | None = None,
    background_title_coordinator: BackgroundSessionTitleCoordinator | None = None,
    pull_request_refresher: server_prs.PullRequestRefresher | None = None,
    register_session_create: Callable[[PersonSessionCreate], None] | None = None,
    register_session_archive: Callable[[PersonSessionArchive], None] | None = None,
    register_role_session_replace: Callable[[RoleSessionReplace], None] | None = None,
) -> ClearSessionIntoFreshSession:
    """Register the core session routes on router.

    :param register_session_create: Receives the JSON create, for server routes that
        start a session for the person making their request.
    :param register_session_archive: Receives the owner archive operation used by
        internal session-plane callers.
    :param register_role_session_replace: Receives the in-process role replacement
        operation. Split planes deliberately leave it unavailable.
    :returns: The claude-sdk ``/clear`` rotation the events route calls.
    """

    async def _check_initial_input(request: Request, event: SessionEventInput | None) -> None:
        """Refuse a malformed first input before the session exists."""
        from starlette.datastructures import UploadFile as FormUploadFile

        form = (
            await request.form()
            if request.headers.get("content-type", "").startswith("multipart/form-data")
            else None
        )
        files = form.getlist("initial_files") if form is not None else []
        if event is None:
            if files:
                raise OmnigentError(
                    "initial_files requires initial_input", code=ErrorCode.INVALID_INPUT
                )
            return
        if getattr(request.app.state, "startup_inputs", None) is None:
            raise OmnigentError(
                "durable initial input is not configured", code=ErrorCode.INVALID_INPUT
            )
        if files and (
            file_store is None or not all(isinstance(file, FormUploadFile) for file in files)
        ):
            raise OmnigentError(
                "initial_files must contain uploaded files", code=ErrorCode.INVALID_INPUT
            )

    async def _accept_initial_input(
        request: Request,
        session_id: str,
        event: SessionEventInput | None,
        user_id: str | None,
        *,
        first: bool = True,
        user_authored: bool,
    ) -> None:
        """Save a checked first input; a create runs this under its undo guard."""
        if event is None:
            return
        factory = getattr(request.app.state, "factory", None)
        if (
            event.data.get("origin") == RUNTIME_MESSAGE_ORIGIN
            and factory is not None
            and factory.may_be_enabled()
        ):
            # Only runners carry it where sender context is on, as on the events route.
            # The cheap deployment gate comes first, so Factory off reads nothing.
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is not None and await session_sender_context(request.app, conv):
                raise OmnigentError(
                    f"origin {RUNTIME_MESSAGE_ORIGIN!r} is reserved for runner-originated "
                    "messages",
                    code=ErrorCode.FORBIDDEN,
                )
        startup = request.app.state.startup_inputs
        form = (
            await request.form()
            if request.headers.get("content-type", "").startswith("multipart/form-data")
            else None
        )
        blocks = []
        for file in form.getlist("initial_files") if form is not None else []:
            assert file_store is not None  # _check_initial_input refused files without one
            resource = await await_joined(
                request.app.state.initial_file_upload(request, session_id, file)
            )
            stored = await asyncio.to_thread(file_store.get, resource["id"], session_id=session_id)
            assert stored is not None
            blocks.append(
                {
                    "type": "input_image"
                    if (stored.content_type or "").startswith("image/")
                    else "input_file",
                    "file_id": stored.id,
                    "filename": stored.filename,
                }
            )
        if blocks:
            event = event.model_copy(
                update={
                    "data": {
                        **event.data,
                        "content": [*blocks, *event.data.get("content", [])],
                    }
                }
            )
        await startup.enqueue(
            session_id,
            event,
            user_id=user_id,
            headers=request.headers,
            first=first,
            user_authored=user_authored,
        )
        if not first:
            await startup.deliver_pending(request.app, session_id)

    async def _list_session_grants(session_id: str) -> dict[str, int]:
        """Every grant on *session_id*, as grantee to level."""
        assert permission_store is not None
        grants = await asyncio.to_thread(
            read_all_grants, permission_store.list_for_session, session_id
        )
        return {grant.user_id: grant.level for grant in grants}

    async def _copy_session_grants(
        source_id: str, target_id: str, state: Any, workspace: str | None
    ) -> None:
        """Give *target_id*, a session created with no grants, *source_id*'s allowed grants.

        :param state: ``app.state``, whose sharing policy each copied grant must pass.
        :param workspace: The session's working directory, for the sharing mode's checks.
        """
        if permission_store is None:
            return
        grants = await asyncio.to_thread(
            drop_disallowed_continuation_grants,
            state,
            await _list_session_grants(source_id),
            load_workspace=lambda: workspace,
        )
        for user_id, level in grants.items():
            await asyncio.to_thread(permission_store.grant, user_id, target_id, level)

    async def _read_continuation_grants(
        source_id: str, workspace: str | None, state: Any
    ) -> dict[str, int]:
        """Read the grants a continuation fork copies: at most one bounded page, refusing more.

        A grant the sharing policy no longer allows for the source's working directory is
        left off, as for the composer's continuations; an unknown working directory counts
        as disallowing, so the policy fails closed rather than open.

        :param workspace: The source session's working directory, or ``None`` when unknown.
        :param state: ``app.state``, whose sharing policy each copied grant must pass.
        :raises OmnigentError: 400 when the source has more than
            :data:`CONTINUATION_MAX_GRANTS` grants; none is dropped to fit.
        """
        assert permission_store is not None
        page, _ = await asyncio.to_thread(
            permission_store.list_for_session, source_id, limit=CONTINUATION_MAX_GRANTS + 1
        )
        if len(page) > CONTINUATION_MAX_GRANTS:
            raise OmnigentError(
                f"This session has more than {CONTINUATION_MAX_GRANTS} grants, too many to copy "
                "onto a continuation.",
                code=ErrorCode.INVALID_INPUT,
            )
        return await asyncio.to_thread(
            drop_disallowed_continuation_grants,
            state,
            {grant.user_id: grant.level for grant in page},
            load_workspace=lambda: workspace,
            allow_unknown_workspace=False,
        )

    async def _release_unreturned_runner_session(session_id: str, routing: Conversation) -> None:
        """Best-effort: drop a deleted fork's session from the runner it was sent to.

        *routing* names that runner, since the fork's own binding may already
        be rolled back. The runner's delete is idempotent and also stops an
        initialization still in flight there.
        """
        try:
            runner_client = await _get_runner_client(
                session_id, runner_router, conversation=routing, for_control=True
            )
            if runner_client is not None:
                await runner_client.delete(f"/v1/sessions/{session_id}", timeout=30.0)
        except Exception:
            _logger.warning(
                "Failed to release the runner session of unreturned fork %s",
                session_id,
                exc_info=True,
            )

    async def _release_unreturned_fork_host(request: Request, host_id: str | None) -> None:
        """Tear down a deleted fork's managed sandbox if nothing else uses it.

        A fork may have been the sandbox's last reference (its source deleted
        meanwhile), so its removal ends the sandbox like a session delete.
        Best-effort: the original error is what the caller reports.
        """
        host_store = getattr(request.app.state, "host_store", None)
        if host_id is None or host_store is None:
            return
        from omnigent.server.managed_hosts import release_session_managed_host

        try:
            await release_session_managed_host(
                host_id, host_store, getattr(request.app.state, "sandbox_config", None)
            )
        except Exception:
            _logger.warning(
                "Failed to release the managed host %s of an unreturned fork",
                host_id,
                exc_info=True,
            )

    async def _delete_unreturned_session(
        session_id: str, *, run_delete_hooks: bool = True
    ) -> None:
        """Delete a session whose creating request failed, with its unshared files."""
        if file_store is not None:
            try:
                blob_keys = await asyncio.to_thread(file_store.delete_all_for_session, session_id)
            except Exception:  # the session itself must still go
                _logger.warning(
                    "Failed to delete the files of unreturned session %s",
                    session_id,
                    exc_info=True,
                )
                blob_keys = []
            if artifact_store is not None:
                for blob_key in blob_keys:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(artifact_store.delete, blob_key)
        if run_delete_hooks:
            await conversation_store.delete_conversation(session_id)
        else:
            await conversation_store.delete_conversation(session_id, run_delete_hooks=False)

    async def _undo_unreturned_create(unreturned: _UnreturnedCreate) -> None:
        """Undo what a failed create made: its runner session, session and worktree.

        Each step runs even if an earlier one fails, so one bad store call doesn't
        leave the rest behind.
        """
        session_id = unreturned.session_id
        steps: list[tuple[str, Callable[[], Awaitable[None]]]] = []
        if session_id is not None:
            # A cancelled managed launch can still be writing labels for this session.
            await _join_move_writes(session_id)
            if unreturned.terminal_pending:
                # Otherwise the flag stays set for a session that no longer exists.
                _publish_terminal_pending(session_id, False)
            if unreturned.runner_routing is not None:
                routing = unreturned.runner_routing
                steps.append(
                    (
                        "release its runner session",
                        lambda: _release_unreturned_runner_session(session_id, routing),
                    )
                )
            steps.append(
                (
                    "delete it",
                    lambda: _delete_unreturned_session(
                        session_id, run_delete_hooks=unreturned.run_delete_hooks
                    ),
                )
            )
        if unreturned.remove_worktree is not None:
            steps.append(("remove its worktree", unreturned.remove_worktree))
        for description, step in steps:
            try:
                await step()
            except Exception:  # each undo step is best effort
                _logger.warning(
                    "Failed to %s while undoing the create of session %s",
                    description,
                    session_id,
                    exc_info=True,
                )

    async def _finish_undo(unreturned: _UnreturnedCreate) -> None:
        """Undo a failed create to its end, even if its request is cancelled meanwhile."""
        if unreturned.session_id is None and unreturned.remove_worktree is None:
            return
        await await_cleanup_task(asyncio.create_task(_undo_unreturned_create(unreturned)))
        if not unreturned.run_delete_hooks:
            # The internal error can cross two undo scopes; only its creator owns cleanup.
            unreturned.session_id = None
            unreturned.remove_worktree = None

    @contextlib.asynccontextmanager
    async def _create_undone_on_failure(
        *, undo_cancelled: bool
    ) -> AsyncIterator[_UnreturnedCreate]:
        """Undo a create that stops after persisting its session, before it is seeded.

        Seeding is the owner grant and the first input: a create that stops earlier
        would leave a listed session with neither, and no launch. A cancellation is
        undone only when *undo_cancelled*; a cancelled top-level create runs to its
        end instead.
        """
        unreturned = _UnreturnedCreate()
        try:
            yield unreturned
        except asyncio.CancelledError:
            if undo_cancelled:
                await _finish_undo(unreturned)
            raise
        except Exception:
            await _finish_undo(unreturned)
            raise

    async def _unreturned_fork_agent_copy(
        fork_id: str, source_agent_id: str | None
    ) -> Agent | None:
        """The agent copy a failed fork was given in place of its source's agent."""
        try:
            fork = await asyncio.to_thread(conversation_store.get_conversation, fork_id)
            if fork is None or fork.agent_id is None or fork.agent_id == source_agent_id:
                return None
            return await asyncio.to_thread(agent_store.get, fork.agent_id)
        except Exception:
            _logger.exception("Failed to look up rejected fork's agent copy")
            return None

    async def _delete_unreturned_agent_copy(
        session_id: str, agent_id: str, bundle_location: str | None
    ) -> None:
        """Remove the agent copy a failed fork made, once its session is gone."""
        try:
            # Keep the copy if session rollback failed and still references it.
            if (
                await asyncio.to_thread(conversation_store.get_conversation, session_id)
                is not None
            ):
                return
            await asyncio.to_thread(agent_store.delete, agent_id)
            if bundle_location is not None and artifact_store is not None:
                await asyncio.to_thread(
                    _delete_stored_session_bundle_after_failure, artifact_store, bundle_location
                )
        except Exception:
            _logger.exception("Failed to remove rejected fork's agent copy")

    async def _schedule_managed_launch(
        request: Request,
        *,
        session_id: str,
        agent_id: str | None,
        user_id: str | None,
        sandbox_provider: str | None,
        workspaces: list[str],
        requested_host_id: str | None = None,
        caller_slice_keyed: bool = False,
        held_runner_id: str | None = None,
        before_start: Callable[[], Awaitable[bool | None]] | None = None,
        stopped_session_id: str | None = None,
        launch_read: Conversation | None = None,
    ) -> None:
        """
        Provision a managed sandbox host for a session that has no host.

        Shared by the two create paths, the fork path and a move: the JSON
        create (an existing ``agent_id``), the multipart bundle create (a
        freshly-created session-scoped ``agent_id``), a fork (the clone's
        own session-scoped ``agent_id``), and a move of an existing session
        whose old host binding was just cleared. Validates that managed
        hosts are configured and the provider is offered, records the
        repository workspace for relaunch, seeds the launch-progress
        indicator, and schedules the background ``_run_managed_launch`` —
        returning immediately, since provisioning takes tens of seconds
        and must not block the POST. Config problems and malformed repo
        workspaces fail the POST synchronously (4xx).

        :param request: The originating request (for ``app.state``
            lookups).
        :param session_id: The newly-created session id to bind the host
            to, e.g. ``"conv_abc123"``.
        :param agent_id: The session's bound agent id (built-in for the
            JSON create path, session-scoped for the bundle and fork
            paths); the managed runner fetches its spec over the tunnel
            either way.
        :param user_id: Authenticated caller, or ``None`` on an
            auth-disabled server (registers under the reserved local
            owner).
        :param sandbox_provider: Provider to provision, or ``None`` for
            the server's first configured provider.
        :param workspaces: Managed workspaces — git repository URLs
            (each optionally ``#<branch>``) cloned into the sandbox in
            parallel; empty for an empty sandbox. One repo becomes the
            session's working directory; several are cloned as siblings
            and the working directory is the parent that holds them.
        :param requested_host_id: Host id the caller chose for the sandbox
            host (already checked against existing hosts),
            or ``None`` to mint one: here when the caller is keyed on a
            host-sharded deployment, so the host keys by it, else in the launch.
        :param caller_slice_keyed: Whether the original role start was keyed
            before the session plane rebuilt the request.
        :param held_runner_id: The claim a move holds on the session's runner
            until the sandbox binds; see :func:`_run_managed_launch`.
        :param before_start: Run once the launch is visible to message
            handling (startup label and tracker entry) and before it starts,
            e.g. a move detaching the old host. A role that lost its bind
            returns False to withdraw the launch.
        :param launch_read: The session as this request read it, so the runner bind after
            provisioning decides cleanup's guard from it.
        :raises OmnigentError: If managed hosts aren't configured or the
            provider isn't offered.
        """
        sandbox_config = getattr(request.app.state, "sandbox_config", None)
        host_store_for_managed = getattr(request.app.state, "host_store", None)
        managed_launches = getattr(request.app.state, "managed_launches", None)
        if sandbox_config is None or host_store_for_managed is None or managed_launches is None:
            raise OmnigentError(
                "managed hosts are not configured on this server — add a "
                "'sandbox:' section to the server config",
                code=ErrorCode.INVALID_INPUT,
            )
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.server.managed_hosts import (
            REQUESTED_HOST_ID_LABEL_KEY,
            managed_repo_labels,
            parse_repo_workspace,
        )

        profile_catalog = getattr(request.app.state, "sandbox_profiles", None)
        if profile_catalog is not None:
            profile = await asyncio.to_thread(profile_catalog.get_session_snapshot, session_id)
            if profile is not None:
                sandbox_provider = profile["provider"]

        # Reject an unconfigured provider on the POST rather than in the
        # background launch.
        if sandbox_provider is not None and sandbox_config.for_provider(sandbox_provider) is None:
            offered = ", ".join(sandbox_config.launchable_providers()) or "none"
            raise OmnigentError(
                f"sandbox provider '{sandbox_provider}' is not configured "
                f"on this server — available: {offered}",
                code=ErrorCode.INVALID_INPUT,
            )
        # Reject several repos on a provider that clones only one, with a clear
        # 4xx (the web picker already caps this per provider; this guards direct
        # API callers). Resolve the provider the launch will actually use.
        if len(workspaces) > 1:
            resolved = sandbox_provider or sandbox_config.default.provider
            if sandbox_config.factory_allowed_providers is None:
                caps = sandbox_config.provider_ui_capabilities().get(resolved or "", {})
                multi_repo = caps.get("multi_repo", False)
            else:
                # Build only the resolved launcher; another allowed provider may fail to load.
                target = sandbox_config.for_provider(resolved)
                try:
                    multi_repo = (
                        target is not None and target.launcher_factory().capabilities.multi_repo
                    )
                except SandboxRegistryError:
                    raise OmnigentError(
                        "Sandbox provider is unavailable", code=ErrorCode.INVALID_INPUT
                    ) from None
            if not multi_repo:
                raise OmnigentError(
                    f"sandbox provider '{resolved}' clones only one repository; "
                    "select a single repository or choose a provider that supports several",
                    code=ErrorCode.INVALID_INPUT,
                )
        # A managed workspace is a repository URL (schema-validated) the
        # launch clones inside the sandbox; parse each now so a malformed
        # URL is a synchronous 4xx, not a background failure.
        repos = [parse_repo_workspace(w) for w in workspaces]
        if (
            requested_host_id is None
            and _deployment_is_sharded()
            and (caller_slice_keyed or routed_slice_key(request))
        ):
            # Keyed callers re-address via wrong_replica by host id, so mint one to key
            # the host; keyless callers only reach the default replica, so stay unkeyed.
            requested_host_id = uuid.uuid4().hex
        managed_labels: dict[str, str] = {}
        if requested_host_id is not None:
            managed_labels[REQUESTED_HOST_ID_LABEL_KEY] = requested_host_id
        if workspaces:
            # The session row's workspace is overwritten with the CLONED path at
            # bind time; record the raw request value(s) so a sandbox relaunch
            # can re-clone the same repositories. Stored one label per repo (not
            # a single joined value) so the 256-char label-value cap can't
            # silently truncate the list and drop repos on relaunch.
            managed_labels.update(managed_repo_labels(workspaces))
        if managed_labels:
            await _settled_write(
                session_id, conversation_store.set_labels, session_id, managed_labels
            )
        startup = getattr(request.app.state, "startup_inputs", None)
        if startup is not None:
            labels = {STARTUP_LABEL: "pending"}
            if held_runner_id is None:
                labels[STARTUP_SETTLED_BY_LABEL] = ""
            await _settled_write(session_id, conversation_store.set_labels, session_id, labels)
        # A move registers before its claim; keep the entry its sends already await.
        if held_runner_id is None:
            managed_launches.begin(session_id)
        # Seed the launch-progress indicator before the background task
        # starts, so the first GET snapshot (the Web UI navigates to the
        # session page immediately after this 201) already carries the
        # "provisioning" stage and the provider being launched.
        _publish_sandbox_status(
            session_id,
            "provisioning",
            provider=sandbox_provider or sandbox_config.default.provider,
        )
        if before_start is not None:
            if held_runner_id is not None:
                await before_start()
            else:
                # Let the bind settle before a cancelled create rolls back its session.
                try:
                    bound = await await_joined(before_start())
                except (Exception, asyncio.CancelledError):
                    managed_launches.finish(session_id)
                    raise
                if bound is False:
                    managed_launches.finish(session_id)
                    _publish_sandbox_status(session_id, "ready")
                    if startup is not None:
                        await _settled_write(
                            session_id, conversation_store.delete_label, session_id, STARTUP_LABEL
                        )
                    return
        launch = _run_managed_launch(
            session_id=session_id,
            # On auth-disabled servers user_id is None; the sandbox
            # host registers under the reserved local owner.
            owner=user_id if user_id is not None else RESERVED_USER_LOCAL,
            sandbox_config=sandbox_config,
            repos=repos,
            tracker=managed_launches,
            conversation_store=conversation_store,
            host_store=host_store_for_managed,
            host_registry=getattr(request.app.state, "host_registry", None),
            tunnel_registry=getattr(request.app.state, "tunnel_registry", None),
            provider=sandbox_provider,
            agent_store=agent_store,
            agent_id=agent_id,
            host_id=requested_host_id,
            sandbox_profiles=profile_catalog,
            held_runner_id=held_runner_id,
            stopped_session_id=stopped_session_id,
            role_session_ids=getattr(request.app.state, "factory_session_ids", None)
            if stopped_session_id
            else None,
            original_launch=guarded_launch_read(
                getattr(request.app.state, "factory", None), launch_read
            ),
        )
        _start_managed_launch_task(
            session_id,
            launch,
            conversation_store=conversation_store,
            host_store=host_store_for_managed,
            sandbox_config=sandbox_config,
            tracker=managed_launches,
            startup=startup,
            held_runner_id=held_runner_id,
            sandbox_profiles=profile_catalog,
        )

    async def _withdraw_managed_launch(
        request: Request, session_id: str, claim: str, *, restore_failure: bool
    ) -> None:
        """
        Undo a launch registration that never started, so messages stop waiting on it.

        Best effort, like the rest of a refused move's rollback. A message saved
        for the launch in the meantime can't be delivered by it, so it is
        reported as not sent rather than left pending.

        :param request: The request that registered the launch.
        :param session_id: The session it was registered for.
        :param claim: The move's claim on the session's runner.
        :param restore_failure: Whether rollback will restore the previous failed stage.
        """
        managed_launches = getattr(request.app.state, "managed_launches", None)
        if managed_launches is not None and managed_launches.get(session_id) is not None:
            managed_launches.finish(session_id)
            if not restore_failure:
                _publish_sandbox_status(session_id, "ready")
        startup = getattr(request.app.state, "startup_inputs", None)
        if startup is None:
            return
        try:
            await startup.release_held_inputs(
                session_id,
                "The message wasn't sent: the session's move to a new sandbox was "
                "refused. Send it again.",
                move_claim=claim,
            )
        except Exception:  # Must not replace the refusal being raised.
            _logger.warning(
                "Could not withdraw session %s's sandbox launch",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )

    async def _recover_lapsed_move(request: Request, conv: Conversation) -> Conversation:
        """
        Take over a lapsed move's claim, settle what it held, then release the session.

        The move stopped with its server. The claim is first replaced with this
        request's own, so a concurrent recovery or a new move can't take the
        session while its startup is settled: messages held for the lapsed move
        are marked not sent and later ones are dispatched normally again.

        :param request: The runner-update request recovering the session.
        :param conv: The session as read, its runner the lapsed claim.
        :returns: The session as released, with no runner.
        :raises OmnigentError: 409 if another request changed the runner first.
        """
        from omnigent.server.managed_hosts import new_move_claim

        takeover = new_move_claim()
        try:
            held = await asyncio.to_thread(
                conversation_store.replace_runner_id, conv.id, takeover, expected_runner=conv
            )
        except ValueError as exc:
            raise OmnigentError(
                "The session's runner changed. Reload and try again.",
                code=ErrorCode.CONFLICT,
            ) from exc
        managed_launches = getattr(request.app.state, "managed_launches", None)
        if managed_launches is not None and managed_launches.get(conv.id) is not None:
            managed_launches.finish(conv.id)
            _publish_sandbox_status(conv.id, "ready")
        startup = getattr(request.app.state, "startup_inputs", None)
        if startup is not None:
            await startup.release_held_inputs(
                conv.id,
                "The message wasn't sent: the session's move to a new sandbox didn't "
                "finish. Send it again.",
                move_claim=takeover,
            )
        return await asyncio.to_thread(
            conversation_store.clear_runner_id, conv.id, expected_runner=held
        )

    async def _check_requested_host_id(
        request: Request, requested_host_id: str, user_id: str | None
    ) -> None:
        """
        Reject a caller-chosen managed host id the launch could not register.

        Not an idempotency key: the host row is written by the background
        launch, so a retry could not find the session it would replay.

        :param request: The originating request (for ``app.state`` lookups).
        :param requested_host_id: The create's ``requested_host_id``.
        :param user_id: The caller, who will own the host.
        :raises OmnigentError: ``ALREADY_EXISTS`` if a host already has the id,
            or one of the caller's hosts already has its derived name.
        """
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.server.managed_hosts import managed_host_name

        host_store = getattr(request.app.state, "host_store", None)
        if host_store is None:
            return
        name = managed_host_name(requested_host_id)
        if await asyncio.to_thread(
            host_store.host_identity_taken,
            host_id=requested_host_id,
            user_id=user_id if user_id is not None else RESERVED_USER_LOCAL,
            name=name,
        ):
            raise OmnigentError(
                f"host {requested_host_id} or its name {name} is already in use",
                code=ErrorCode.ALREADY_EXISTS,
            )

    def _is_sandbox_launch_label(key: str) -> bool:
        """
        Whether *key* steers a managed launch's relaunches and routing.

        :param key: Session label key, e.g. ``"omnigent.sandbox.repo.1"``.
        :returns: True for the repository and requested-host-id labels.
        """
        from omnigent.server.managed_hosts import (
            MANAGED_REPO_LABEL_KEY,
            REQUESTED_HOST_ID_LABEL_KEY,
        )

        return key in (MANAGED_REPO_LABEL_KEY, REQUESTED_HOST_ID_LABEL_KEY) or key.startswith(
            f"{MANAGED_REPO_LABEL_KEY}."
        )

    # Managed launches and moves share these writes until they settle.
    _move_writes: dict[str, set[asyncio.Future[Any]]] = {}
    # Rollbacks finishing after their request was cancelled.
    _detached_rollbacks: set[asyncio.Task[None]] = set()

    async def _join_move_writes(session_id: str) -> None:
        if writes := _move_writes.get(session_id):
            await asyncio.gather(*writes, return_exceptions=True)

    async def _settled_write(
        session_id: str, call: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        """
        Run a store write for a move in a thread that survives the request's cancellation.

        A cancelled ``asyncio.to_thread`` await still lets the thread commit, so
        the write is tracked until it lands for the rollback to wait on.

        :param session_id: The session being moved.
        :param call: The store method, e.g. ``conversation_store.set_labels``.
        :returns: What *call* returned.
        """
        write = asyncio.ensure_future(asyncio.to_thread(call, *args, **kwargs))
        writes = _move_writes.setdefault(session_id, set())
        writes.add(write)

        def forget(done: asyncio.Future[Any]) -> None:
            writes.discard(done)
            if not writes:
                _move_writes.pop(session_id, None)

        write.add_done_callback(forget)
        return await asyncio.shield(write)

    async def _roll_back_sandbox_move(
        request: Request,
        session_id: str,
        *,
        host_id: str | None,
        workspace: str | None,
        git_branch: str | None,
        labels: dict[str, str] | None,
        previous_failure: dict[str, str] | None,
        claim: str,
    ) -> None:
        """
        Undo a refused sandbox move: old binding, then launch, then claim.

        A refused attach had no host to restore: its first step only restores
        labels, and the session ends with no host.

        Each step is best effort and runs even if an earlier one fails; the
        caller re-raises the refusal, which is the error to report. Whether this
        attempt holds the session is read from the store, after the writes it
        started have landed, so a cancelled claim that still committed counts.
        Only the move releases its claim, so holding it, nothing else can take
        the session until step 3.

        1. Holding the claim, the old host, directory and branch come back,
           with the sandbox labels this attempt removed (*labels*, ``None``
           when it never read them).
        2. Its launch registration is withdrawn, so a message held for it is
           marked not sent and later ones reach the restored host. An attempt
           that never held the claim wrote nothing to withdraw, and must not
           touch another attempt's startup.
        3. The claim is released. It is no runner's; left in place it would
           refuse every later move and launch.

        :param request: The request whose move is being rolled back.
        :param session_id: The session the move unbound, e.g. ``"conv_abc123"``.
        :param host_id: The host it was bound to before the move, or ``None`` for an attach.
        :param workspace: Its working directory on that host, or ``None`` for an attach.
        :param git_branch: Its worktree branch there, or ``None``.
        :param labels: The sandbox labels the move removed, or ``None``.
        :param previous_failure: Startup labels to restore after withdrawing this attempt.
        :param claim: The runner id the move claimed the session with.
        """
        try:
            current = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        except Exception:  # Must not replace the refusal being raised.
            current = None
        holds_claim = current is not None and current.runner_id == claim
        if holds_claim:
            try:
                if host_id is not None and workspace is not None:
                    try:
                        await asyncio.to_thread(
                            conversation_store.set_host_id,
                            session_id,
                            host_id,
                            workspace,
                            git_branch,
                            expected_runner_id=claim,
                        )
                    except ValueError:
                        now = await asyncio.to_thread(
                            conversation_store.get_conversation, session_id
                        )
                        if now is None or now.runner_id != claim:
                            # The claim is gone, which only an expired lease allows:
                            # the session is another host's, and nothing here is this move's.
                            holds_claim = False
                        raise
                if labels is not None:
                    # A launch refused after writing its own sandbox labels leaves them.
                    restored = await asyncio.to_thread(
                        conversation_store.get_conversation, session_id
                    )
                    for key in [] if restored is None else list(restored.labels):
                        if _is_sandbox_launch_label(key) and key not in labels:
                            await asyncio.to_thread(
                                conversation_store.delete_label, session_id, key
                            )
                    if labels:
                        await asyncio.to_thread(conversation_store.set_labels, session_id, labels)
            except Exception:  # Must not replace the refusal being raised.
                _logger.warning(
                    "Could not restore session %s's host binding after a refused sandbox move",
                    session_id,
                    exc_info=True,
                    extra={"session_id": session_id},
                )
        if holds_claim:
            await _withdraw_managed_launch(
                request, session_id, claim, restore_failure=previous_failure is not None
            )
            if previous_failure is not None:
                try:
                    restored_failure = await asyncio.to_thread(
                        conversation_store.restore_startup_failure,
                        session_id,
                        previous_failure,
                        expected_runner_id=claim,
                    )
                    if restored_failure:
                        from omnigent.server.startup_inputs import failed_managed_launch_reason

                        restored = await asyncio.to_thread(
                            conversation_store.get_conversation,
                            session_id,
                            label_keys=(
                                STARTUP_LABEL,
                                STARTUP_SETTLED_BY_LABEL,
                                *STARTUP_FAILURE_DETAIL_LABEL_KEYS,
                            ),
                        )
                        if restored is not None and restored.runner_id == claim:
                            _publish_sandbox_status(
                                session_id,
                                "failed",
                                error=failed_managed_launch_reason(
                                    dataclasses.replace(restored, runner_id=None)
                                ),
                            )
                except Exception:  # Must not replace the refusal being raised.
                    _logger.warning(
                        "Could not restore session %s's startup failure after a refused sandbox move",
                        session_id,
                        exc_info=True,
                        extra={"session_id": session_id},
                    )
        try:
            current = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if current is not None and current.runner_id == claim:
                await asyncio.to_thread(
                    conversation_store.clear_runner_id, session_id, expected_binding=current
                )
        except Exception:  # Must not replace the refusal being raised.
            _logger.warning(
                "Could not release session %s's claim after a refused sandbox move",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )

    async def _bind_and_launch_on_caller_host(
        request: Request,
        *,
        user_id: str | None,
        session_id: str,
        host_id: str,
        workspace: str | None,
        harness: str | None,
        conversation: Conversation | None = None,
    ) -> tuple[str, bool, bool] | None:
        """
        Bind a just-created session to a caller-supplied host and launch.

        Shared by both create forms of ``POST /v1/sessions``: the JSON
        path and the multipart bundle path, so a bundled create with
        ``metadata.host_id`` launches a runner exactly like the JSON
        create does. Authorizes via ``resolve_host_launch`` (caller must
        own the host AND the session — same path as
        ``POST /v1/hosts/{host_id}/runners``), atomically sets
        ``runner_id`` (WHERE runner_id IS NULL closes the TOCTOU), then
        sends the ``host.launch_runner`` frame and waits for the host's
        verdict.

        Lenient on every launch failure: the picker's readiness data can
        be stale (the user may have run ``omnigent setup`` since the host
        last connected), so the create is never blocked. The session
        keeps the binding; the first message drives the real runner
        start, and if the host still refuses there, that path consults
        the daemon and persists a transcript error (see post_event's
        relaunch branch). No create-time harness gating.

        :param request: The create request (for ``app.state`` lookups).
        :param user_id: Authenticated caller, or ``None`` when auth is
            disabled.
        :param session_id: The newly-created session id, whose row
            already carries ``host_id`` and ``workspace``.
        :param host_id: The caller-supplied host to launch on.
        :param workspace: The session's persisted workspace. ``None``
            is impossible for a schema-valid row (the check constraint
            requires it with ``host_id``) and raises.
        :param harness: Canonical harness for the host-side
            configuration check, or ``None`` to skip it.
        :param conversation: Optional authoritative row already returned by
            session creation, used to avoid re-reading it during launch
            authorization. Its id must match ``session_id``.
        :returns: ``(runner_id, launch_failed, host_refused)`` after the
            bind, or ``None`` when the server has no host registry/store
            wired (minimal test wirings — nothing was attempted).
            ``host_refused`` means the host answered that the launch failed;
            after a timeout or an unsent frame the host may still start it.
        :raises OmnigentError: ``CONFLICT`` when a runner is already
            bound; ``INTERNAL_ERROR`` on a NULL workspace.
        :raises HTTPException: 403/404 from ``resolve_host_launch``.
        """
        host_registry = getattr(request.app.state, "host_registry", None)
        host_store_inst = getattr(request.app.state, "host_store", None)
        if host_registry is None or host_store_inst is None:
            return None
        from omnigent.host.frames import (
            HostLaunchRunnerFrame,
            encode_host_frame,
        )
        from omnigent.runner.identity import token_bound_runner_id
        from omnigent.server.routes._host_launch import (
            LAUNCH_TIMEOUT_ENV_VAR,
            resolve_host_launch,
            resolve_launch_timeout_s,
        )

        with creation_stage("create_acl_ms"):
            target = await asyncio.to_thread(
                resolve_host_launch,
                user_id=user_id,
                host_id=host_id,
                session_id=session_id,
                host_store=host_store_inst,
                host_registry=host_registry,
                conversation_store=conversation_store,
                permission_store=permission_store,
                conversation=conversation,
                sandbox_profiles=getattr(request.app.state, "sandbox_profiles", None),
            )
        conn = target.conn
        binding_options = await runner_binding_options(
            getattr(request.app.state, "factory", None),
            target.conv,
            project=getattr(request.state, "launch_project", None),
        )
        await host_registry.admit_launch(conn, session_id)
        binding_token = secrets.token_urlsafe(32)
        runner_id = token_bound_runner_id(binding_token)
        # Atomic bind (WHERE runner_id IS NULL) closes the TOCTOU; cleanup's archive refuses it.
        bound = await asyncio.to_thread(
            conversation_store.set_runner_id,
            session_id,
            runner_id,
            **binding_options,
        )
        if not bound:
            raise OmnigentError(
                f"Session {session_id!r} already has a runner bound",
                code=ErrorCode.CONFLICT,
            )
        profile_catalog = getattr(request.app.state, "sandbox_profiles", None)
        if profile_catalog is not None:
            try:
                await asyncio.to_thread(profile_catalog.require_session_host, session_id, host_id)
            except Exception:
                with contextlib.suppress(ValueError):
                    await asyncio.to_thread(
                        conversation_store.clear_runner_id,
                        session_id,
                        expected_binding=dataclasses.replace(target.conv, runner_id=runner_id),
                    )
                raise
        set_current_runner_id(runner_id)
        add_audit_attrs(runner_id=runner_id)
        _logger.info(
            "Session bound to runner",
            extra=debug_event(
                "session_runner_bound",
                session_id=session_id,
                runner_id=runner_id,
                operation="create",
                stage="runner_launch",
            ),
        )
        request_id = secrets.token_hex(8)
        future: asyncio.Future[HostLaunchResult] = asyncio.get_running_loop().create_future()
        conn.pending_launches[request_id] = future
        if workspace is None:  # pragma: no cover — schema guards
            raise OmnigentError(
                "session has host_id but no workspace; "
                "schema constraint should have prevented this",
                code=ErrorCode.INTERNAL_ERROR,
            )
        launch_frame = encode_host_frame(
            HostLaunchRunnerFrame(
                request_id=request_id,
                binding_token=binding_token,
                workspace=workspace,
                session_id=session_id,
                # Lets the host refuse an unconfigured harness before
                # spawning. None (agent not resolvable) skips the
                # host-side check.
                harness=harness,
                mcp_disabled_servers_active_harnesses=host_registry.mcp_disabled_servers_active_harnesses(),
                inference_config=(
                    target.conv.inference_snapshot["runtime_config"]
                    if target.conv.inference_snapshot
                    else None
                ),
                # The session had no runner bound, so nothing is superseded.
                superseded_runner_ids=(),
            )
        )
        launch_timeout_s = resolve_launch_timeout_s()
        launch_result: HostLaunchResult
        host_answered = False
        try:
            host_registry.send_text(conn, launch_frame)
            launch_result = await asyncio.wait_for(future, timeout=launch_timeout_s)
            host_answered = True
        except ConnectionError as exc:
            launch_result = {"status": "failed", "error": str(exc)}
        except TimeoutError:
            launch_result = {
                "status": "failed",
                "error": (
                    f"host launch timed out after {launch_timeout_s:g}s "
                    f"(raise {LAUNCH_TIMEOUT_ENV_VAR} if this launch needs longer)"
                ),
            }
        finally:
            conn.pending_launches.pop(request_id, None)
            if not future.done():
                future.cancel()
        launch_failed = launch_result.get("status") == "failed"
        if launch_failed:
            # The runner failed to come up (generic launch-failure path with no
            # structured error_code), blocking the session at launch. A coded
            # deployment failure (harness_not_configured, etc.) is attributed
            # CONFIG where it raises as OmnigentError.
            _logger.warning(
                "Host %s failed to launch runner for session %s: %s",
                host_id,
                session_id,
                launch_result.get("error"),
                extra=debug_event(
                    "runner_launch_failed",
                    session_id=session_id,
                    runner_id=runner_id,
                    stage="runner_launch",
                    error_code=launch_result.get("error_code") or "host_launch_failed",
                    error_category=ErrorCategory.RUNNER.value,
                    error_impact=ErrorImpact.BLOCKING.value,
                    error_phase=ErrorPhase.RUNNER_LAUNCH.value,
                ),
            )
        return runner_id, launch_failed, launch_failed and host_answered

    async def _remove_worktree_of_refused_launch(
        request: Request,
        *,
        session_id: str,
        host_id: str,
        runner_id: str,
        worktree_path: str,
        branch: str,
        delete_branch: bool,
    ) -> bool:
        """
        Remove the worktree a create made once its host refused to start the runner.

        A host advertising ``CAP_WORKTREE_REMOVE_IF_UNUSED`` keeps a worktree a runner
        uses or that has uncommitted work, and a branch with commits of its own; older
        hosts get the forced removal create rollback sends. The session is unbound only
        after the directory is removed, so delete or archive can still clean up a kept one.

        :param request: The create request (for ``app.state`` lookups).
        :param session_id: The just-created session.
        :param host_id: Host that refused the launch.
        :param runner_id: The refused runner, still bound to the session.
        :param worktree_path: Root of the worktree the create made, e.g.
            ``"/Users/alice/myrepo-worktrees/feature-login"``.
        :param branch: The worktree's branch, e.g. ``"feature/login"``.
        :param delete_branch: Whether the create made the branch too.
        :returns: Whether the worktree was removed and the session unbound.
        """
        from omnigent.host.frames import CAP_WORKTREE_REMOVE_IF_UNUSED
        from omnigent.server.routes._host_worktree import (
            WORKTREE_ROOT_LABEL_KEY,
            WorktreeProxyError,
            remove_worktree_on_host,
        )

        host_registry = getattr(request.app.state, "host_registry", None)
        host_store_inst = getattr(request.app.state, "host_store", None)
        if host_registry is None:
            return False
        host_conn = host_registry.get(host_id)
        if host_conn is None:
            return False
        try:
            if host_store_inst is not None:
                host = await asyncio.to_thread(
                    host_store_inst.get_host, host_id, include_deleted=True
                )
                # Sandbox files are shared until the sandbox's last binding is torn down.
                if host is not None and host.sandbox_provider is not None:
                    return False
            await remove_worktree_on_host(
                host_registry=host_registry,
                host_conn=host_conn,
                worktree_path=worktree_path,
                branch=branch,
                delete_branch=delete_branch,
                if_unused=CAP_WORKTREE_REMOVE_IF_UNUSED in host_conn.hello.capabilities,
            )
        except WorktreeProxyError as exc:
            _logger.warning(
                "Keeping worktree %s of session %s after its launch failed: %s",
                worktree_path,
                session_id,
                exc,
            )
            return False
        except Exception:  # the create already succeeded
            _logger.warning(
                "Keeping worktree %s of session %s after its launch failed",
                worktree_path,
                session_id,
                exc_info=True,
            )
            return False
        try:
            unbound = await asyncio.to_thread(
                conversation_store.clear_host_binding,
                session_id,
                expected_host_id=host_id,
                expected_runner_id=runner_id,
            )
            if unbound is None or unbound.host_id is not None:
                return False
            await asyncio.to_thread(
                conversation_store.delete_label, session_id, WORKTREE_ROOT_LABEL_KEY
            )
        except Exception:  # the create already succeeded
            _logger.warning(
                "Could not unbind session %s after removing its worktree",
                session_id,
                exc_info=True,
            )
            return False
        return True

    def _side_chat_allowed_sync(user_id: str | None, conversation: Conversation) -> bool:
        """Synchronous :func:`side_chat_allowed` for an already-read *conversation*."""
        return _is_session_owner(
            user_id,
            conversation,
            auth_provider=auth_provider,
            permission_store=permission_store,
        )

    async def side_chat_allowed(
        user_id: str | None, session_id: str, conversation: Conversation | None = None
    ) -> bool:
        """Whether *user_id* may start side chats in a session: its root's owner only."""
        if auth_provider is None or permission_store is None:
            return True
        conv = conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        return conv is not None and await asyncio.to_thread(_side_chat_allowed_sync, user_id, conv)

    @router.post(
        "/sessions/orchestrated/host",
        status_code=201,
        response_model=None,
        include_in_schema=False,
        dependencies=[Depends(require_json_content_type), Depends(require_trusted_origin)],
    )
    @router.post(
        "/sessions/orchestrated",
        status_code=201,
        response_model=None,
        include_in_schema=False,
        dependencies=[Depends(require_json_content_type), Depends(require_trusted_origin)],
    )
    async def create_orchestrated_session(
        request: Request,
    ) -> SessionResponse | CreatedSessionResponse:
        """Use a distinct route so unsupported servers reject before creation."""
        if not request.headers.get(ORCHESTRATION_SOURCE_HEADER):
            raise OmnigentError(
                "Independent sessions require an orchestration source", code=ErrorCode.FORBIDDEN
            )
        if request.url.path.endswith("/sessions/orchestrated/host") and not (
            request.app.state.feature_flags.enabled(Feature.SCRIPTED_SESSIONS)
        ):
            raise OmnigentError("Scripted sessions are disabled", code=ErrorCode.FORBIDDEN)
        return await create_session(request)

    @router.post(
        "/sessions",
        status_code=201,
        response_model=None,
        # CSRF hardening: this route dispatches on Content-Type (JSON vs
        # multipart bundled-create), so reject text/plain and other simple
        # types up front while still allowing both legitimate body shapes.
        # The multipart shape is CORS-safelisted, so the content-type guard
        # alone can't stop a cross-site bundle upload — require_trusted_origin
        # closes that gap (allows absent Origin for non-browser SDK/runner
        # clients; in local mode a present Origin must be loopback).
        dependencies=[
            Depends(require_json_or_multipart_content_type),
            Depends(require_trusted_origin),
        ],
        openapi_extra=SESSION_CREATE_OPENAPI_EXTRA,
    )
    async def create_session(
        request: Request,
    ) -> SessionResponse | CreatedSessionResponse:
        """
        Create a session.

        ``application/json`` preserves the existing contract: bind to
        an already-registered agent by ``agent_id`` and return the full
        session snapshot. ``multipart/form-data`` is the Alpha
        runner-state create path: the request carries a JSON
        ``metadata`` part and a ``bundle`` file part, then the server
        stores the bundle and creates the conversation row plus
        session-scoped agent row in one database transaction.

        :param request: FastAPI request containing either JSON or
            multipart form data.
        :returns: :class:`SessionResponse` for JSON create, or
            :class:`CreatedSessionResponse` for bundled create.
        :raises OmnigentError: If metadata, bundle, or agent lookup
            validation fails, artifact storage is unavailable, or
            database creation fails.
        """
        user_id = _require_user(request, auth_provider)
        # Provision the caller's proactive task alongside the create; it never fails it.
        provisioning = start_proactive_provisioning(request, user_id)
        try:
            return await _create_session(request, user_id)
        finally:
            await finish_proactive_provisioning(provisioning)

    async def _create_session(
        request: Request,
        user_id: str | None,
    ) -> SessionResponse | CreatedSessionResponse:
        """Create a session for *user_id*; see :func:`create_session`."""
        content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
        if (
            content_type == "multipart/form-data"
            and ORCHESTRATION_SOURCE_HEADER in request.headers
        ):
            raise OmnigentError(
                "Independent sessions require agent_id", code=ErrorCode.INVALID_INPUT
            )
        # Form/File parameters or an async form context would close uploads when
        # the request ends, before an outliving create can finish reading them.
        form = await request.form(max_files=21) if content_type == "multipart/form-data" else None
        if form is not None and (form.get("bundle") is not None or "initial_files" not in form):
            with activity_log(
                "session.created", http_status=201, request=request, bundled=True
            ) as activity:
                result = await _create_bundled_session_from_multipart(request, user_id, activity)
            # Surface the freshly-minted session id (the request path has no
            # {session_id} on create); the middleware promotes a bag session_id
            # to the audit row's session_id column.
            add_audit_attrs(session_id=result.session_id, agent=result.agent_id)
            return result

        if form is not None and not isinstance(form.get("metadata"), str):
            raise HTTPException(status_code=422, detail=[_multipart_missing_detail("metadata")])
        try:
            payload = (
                json.loads(str(form.get("metadata", "{}")))
                if form is not None
                else await request.json()
            )
            # Dispatch on the VALUE, not key presence: a null project_id is
            # "no project", so it must keep the legacy request shape (and its
            # 422 contract) byte-identical to an absent key.
            create_model = (
                ProjectSessionCreateRequest
                if isinstance(payload, dict) and payload.get("project_id") is not None
                else SessionCreateRequest
            )
            body = create_model.model_validate(payload)
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status_code=422,
                detail=[
                    {
                        "type": "json_invalid",
                        "loc": ["body"],
                        "msg": "Invalid JSON",
                        "input": None,
                    },
                ],
            ) from exc
        except ValidationError as exc:
            # include_context=False: pydantic v2 puts the RAW exception
            # object in ctx for validator-raised ValueErrors, which
            # JSONResponse cannot serialize — every model_validator 422
            # on this route 500'd as internal_error. The human-readable
            # message survives in each entry's `msg`.
            raise HTTPException(status_code=422, detail=exc.errors(include_context=False)) from exc

        from omnigent.server.routes._session_create_validation import authorize_role_continuation

        continuation = await authorize_role_continuation(
            request,
            body,
            user_id=user_id,
            conversation_store=conversation_store,
            permission_store=permission_store,
        )
        # A verified native replacement retains its source, including an unfiled source.
        if continuation is None or not has_level_cap(continuation.labels):
            await scope_session_create(request, body)
        reject_proactive_agent_id(body.agent_id)
        explicit_host = request.url.path.endswith("/sessions/orchestrated/host")
        if explicit_host and (
            body.host_type != "external" or not body.host_id or not body.workspace
        ):
            raise OmnigentError(
                "Explicit host placement requires host_id and workspace on an external host",
                code=ErrorCode.INVALID_INPUT,
            )
        orchestration_source = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
        source = None
        if orchestration_source is not None:
            source = await asyncio.to_thread(
                require_orchestration_source,
                request,
                user_id,
                conversation_store,
                permission_store,
            )
            if body.parent_session_id is not None:
                raise OmnigentError(
                    "Orchestration creates independent sessions", code=ErrorCode.INVALID_INPUT
                )
            if body.host_type == "managed":
                deployment = getattr(request.app.state, "sandbox_config", None)
                if deployment is None or not deployment.managed_launch_supported:
                    raise OmnigentError(
                        "Managed sandboxes are unavailable; configure a sandbox provider "
                        "or use placement='same_host'",
                        code=ErrorCode.INVALID_INPUT,
                    )

        # Checked before the session exists so a rejected create leaves nothing
        # behind.
        await _check_initial_input(request, body.initial_input)
        if body.requested_host_id is not None:
            await _check_requested_host_id(request, body.requested_host_id, user_id)
        if orchestration_source is not None:
            # Recheck source permissions and placement after asynchronous validation.
            source = await asyncio.to_thread(
                require_orchestration_source,
                request,
                user_id,
                conversation_store,
                permission_store,
            )
            if body.initial_items:
                raise OmnigentError(
                    "Use initial_input for the first task", code=ErrorCode.INVALID_INPUT
                )
            if body.initial_input is not None:
                from omnigent.server.session_orchestration import orchestration_message

                first = body.initial_input
                content = first.data.get("content")
                if (
                    first.type != "message"
                    or first.data.get("role") != "user"
                    or not isinstance(content, list)
                    or len(content) != 1
                    or not isinstance(content[0], dict)
                    or content[0].get("type") != "input_text"
                ):
                    raise OmnigentError(
                        "The first task must be text", code=ErrorCode.INVALID_INPUT
                    )
                body.initial_input = orchestration_message(source.id, content[0].get("text"))
            if body.host_type == "external":
                placement = await asyncio.to_thread(
                    routing_host_session, source, conversation_store
                )
                destination_host = body.host_id
                destination_workspace = body.workspace
                if explicit_host:
                    from omnigent.server.session_families import require_sibling_destination

                    require_sibling_destination(
                        request,
                        placement.host_id if placement is not None else None,
                        host_id=body.host_id,
                        host_type=body.host_type,
                    )
                elif placement is None or not placement.host_id or not placement.workspace:
                    raise OmnigentError(
                        "Sender needs a connected host and workspace", code=ErrorCode.INVALID_INPUT
                    )
                else:
                    destination_host = placement.host_id
                    destination_workspace = placement.workspace
                inherited_project = body.project_id
                explicit_project = "project_id" in body.model_fields_set
                try:
                    body = type(body).model_validate(
                        {
                            **body.model_dump(exclude_unset=True),
                            "host_id": destination_host,
                            "workspace": destination_workspace,
                        }
                    )
                except ValidationError as exc:
                    raise OmnigentError(
                        "Sender host/workspace is invalid for independent creation",
                        code=ErrorCode.INVALID_INPUT,
                    ) from exc
                if not explicit_project:
                    body.project_id = inherited_project
                    body.model_fields_set.discard("project_id")
        running_task = None
        if source is not None and "project_id" not in body.model_fields_set:
            from omnigent.server.scheduled.harness_settings import automation_running_in

            # A worker an automation's run starts goes in the automation's current
            # project, which may differ from the one its kept session was filed in.
            running_task = await automation_running_in(
                getattr(request.app.state, "scheduled_task_store", None),
                source.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY),
                source_session_id=source.id,
                user_id=user_id,
            )
        agent_sibling = False
        if source is not None and request.app.state.feature_flags.enabled(
            Feature.SIBLING_SESSIONS
        ):
            body.sibling_source_id = source.root_conversation_id
            agent_sibling = True
        if body.sibling_source_id is not None:
            from omnigent.server.session_families import authorize_sibling_source

            sibling_source = await asyncio.to_thread(
                authorize_sibling_source,
                request,
                body.sibling_source_id,
                user_id,
                conversation_store,
                permission_store,
                parent_id=body.parent_session_id,
                host_id=body.host_id,
                host_type=body.host_type,
            )
            if body.initial_items:
                raise OmnigentError(
                    "Siblings start a fresh conversation", code=ErrorCode.INVALID_INPUT
                )
            if (
                "project_id" in body.model_fields_set
                and body.project_id != sibling_source.project_id
            ):
                if not agent_sibling:
                    raise OmnigentError(
                        "Nested agents stay in their source session's project",
                        code=ErrorCode.INVALID_INPUT,
                    )
                # An agent that names another project gets a standalone session there;
                # the source and destination checks above still apply.
                body.sibling_source_id = None
            elif running_task is not None and running_task.project_id != sibling_source.project_id:
                body.sibling_source_id = None
            else:
                body.sibling_source_id = sibling_source.id
                body.project_id = sibling_source.project_id
        launching_task = None
        launch_tree: LaunchTree | Exception | None = None
        if source is not None:
            from omnigent.server.scheduled.run_sharing import shared_launch_task
            from omnigent.server.scheduled.task_policies import resolve_launch_tree

            # An agent's launch from an automation run's tree joins that automation's
            # runs and is given its policies. One lookup serves both: a failure only
            # leaves the launch unshared, but it must not pass for "no policies".
            try:
                launch_tree = await asyncio.to_thread(
                    resolve_launch_tree,
                    source,
                    conversation_store=conversation_store,
                    scheduled_task_store=getattr(request.app.state, "scheduled_task_store", None),
                    # Off, a launch from a session with an automation's policies is
                    # refused below, so the automation is not read for them.
                    read_policy_task=request.app.state.feature_flags.enabled(
                        Feature.AUTOMATION_POLICIES
                    ),
                    # The ownership check above read the root already.
                    root=getattr(request.state, "orchestration_source_root", None),
                )
            except Exception as exc:
                _logger.exception(
                    "could not find the automation session %s launches from", source.id
                )
                launch_tree = exc
            else:
                launching_task = shared_launch_task(launch_tree, user_id)
        # With Factory on, an agent's new session starts with its source's cap.
        # With Factory off, nothing here changes.
        source_level_cap = None
        factory = getattr(request.app.state, "factory", None)
        if source is not None and factory is not None and factory.enabled_for(user_id):
            from omnigent.server.factory_turn_cap import effective_level_cap, enabled
            from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL

            forwarded = FORWARDED_INPUT_CAP_LABEL in source.labels and enabled(
                request.app, user_id
            )
            source_level_cap = effective_level_cap(source.labels, forwarded=forwarded)
        create = _create_validated_session(
            request,
            user_id,
            body,
            source=source,
            orchestration_source=orchestration_source,
            launching_task=launching_task,
            launch_tree=launch_tree,
            running_task=running_task,
            continuation=continuation,
            level_cap=source_level_cap,
        )
        if body.parent_session_id is not None:
            # A runner reconciles and retries its own timed-out child create, so
            # finishing an abandoned one would leave a duplicate child.
            return await create
        # A stored session gets its first input and launch even if the client
        # gives up, so a cancelled request never strands it half-made.
        return await _finish_despite_cancellation(create, name="create-session")

    async def _create_validated_session(
        request: Request, user_id: str | None, body: SessionCreateInput, **options: Any
    ) -> SessionResponse:
        """Create a session as :func:`_create_validated_session_inner` does.

        A native continuation closes its source's queue to capped inputs while it is
        created (see ``close_request_for_continuation``). Unless the create returns,
        whether it was refused, failed or cancelled, the queue is reopened here.
        """
        from omnigent.server.factory_turn_cap import release_request_closure

        # A role start has no HTTP request or response of its own.
        role_start = options.get("role_session") is not None
        created = False
        try:
            with activity_log(
                "session.created",
                http_status=None if role_start else 201,
                request=None if role_start else request,
                body=body,
            ) as activity:
                resp = await _create_validated_session_inner(
                    request, user_id, body, activity=activity, **options
                )
                activity.session_id, activity.result = resp.id, resp
            created = True
            return resp
        finally:
            if not created:
                await release_request_closure(request, conversation_store)

    async def _create_validated_session_inner(
        request: Request,
        user_id: str | None,
        body: SessionCreateInput,
        *,
        source: Conversation | None,
        orchestration_source: str | None,
        launching_task: ScheduledTask | None,
        launch_tree: LaunchTree | Exception | None = None,
        running_task: ScheduledTask | None = None,
        identity_source: str | None = None,
        continuation: Conversation | None = None,
        propagate_identity_race: bool = False,
        level_cap: int | None = None,
        role_session: RoleSessionRequest | None = None,
        activity: ActivityLog,
    ) -> SessionResponse:
        """Store, grant, and launch a session from a validated JSON create *body*.

        When another start of the same project identity bound its session first, the
        new one is retired unstarted, its input goes to that session, and that
        session is returned.

        :param running_task: The automation whose run *source* is. A worker that names
            no project is filed in its current project.
        :param identity_source: The verified agent session a server route starts a
            project identity's session for.
        :param level_cap: The most the session may ever do in its project, set only by
            the server.
        :param activity: Gets the session once it stands, until a failure undoes it.
        """
        creation_metadata(parent_session_id=body.parent_session_id, host_type=body.host_type)
        user_authored = (
            role_session is None
            and source is None
            and launching_task is None
            and running_task is None
            and identity_source is None
        )
        # A create that stops before it is seeded leaves no session. Only a child
        # create stops with its request; a cancelled top-level create runs to its end.
        try:
            async with _create_undone_on_failure(
                undo_cancelled=body.parent_session_id is not None or role_session is not None
            ) as unreturned:
                unreturned.run_delete_hooks = role_session is None
                resp, conv, resolved_body = await _create_session_from_existing_agent(
                    conversation_store,
                    agent_store,
                    runner_router,
                    body,
                    request,
                    agent_cache=agent_cache,
                    user_id=user_id,
                    permission_store=permission_store,
                    liveness_lookup=liveness_lookup,
                    file_store=file_store,
                    artifact_store=artifact_store,
                    background_title_coordinator=background_title_coordinator,
                    project_store=project_store,
                    created_by_session_id=source.id if source is not None else None,
                    created_by_project_id=(
                        running_task.project_id
                        if running_task is not None
                        else source.project_id
                        if source is not None
                        else None
                    ),
                    created_by_scheduled_task_id=(
                        source.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY)
                        if source is not None
                        else None
                    ),
                    created_by=source,
                    launched_by_scheduled_task_id=(
                        launching_task.id if launching_task is not None else None
                    ),
                    mute_launched_session=launching_task is not None
                    and not launching_task.notifications,
                    on_persisted=unreturned.persisted,
                    identity_source_session_id=identity_source,
                    continuation=continuation,
                    level_cap=level_cap,
                    role_session=role_session,
                )
                # Notify the runner about the new session so it can resolve
                # the spec and cache sub_agent_name before the first turn.
                # Without this, the runner doesn't know this session exists
                # until the first forwarded event.
                # Mark the terminal spin-up flag at creation — the earliest
                # possible point — for a host-launched terminal-first session
                # (claude-native / codex-native). The runner's own pending emit
                # arrives much later (after host launch, runner boot, spec
                # resolve, and harness spawn — each a round-trip), so the spinner
                # would otherwise only flash for the sub-second window before the
                # already-spawned terminal resolves. Gated on host_id because the
                # runner only auto-creates (and thus only clears) a terminal for
                # host-launched sessions; a CLI-bound terminal-first session
                # manages its own terminal and would strand the flag. Clears come
                # from the runner's finally, the relay's resource.created
                # self-heal, or the host-launch-failure path below.
                _terminal_first_create = (
                    conv is not None
                    and resolved_body.host_id is not None
                    and conv.labels.get(_CLAUDE_NATIVE_UI_LABEL_KEY)
                    == _CLAUDE_NATIVE_UI_LABEL_VALUE
                )
                if _terminal_first_create:
                    _publish_terminal_pending(resp.id, True)
                    unreturned.terminal_pending = True
                _rc = await _get_runner_client(
                    resp.id,
                    runner_router,
                    conversation=conv,
                )
                if _rc is not None and conv is not None:
                    # Send the full session-init envelope (not the legacy id-only body)
                    # so the runner seeds the first spawn from current session state —
                    # notably the persisted /model override and a cross-harness
                    # harness_override — rather than relying on a best-effort reverse
                    # GET whose failure would silently reintroduce the first-turn
                    # respawn. Older runners ignore the extra ``session_init`` key and
                    # still read the top-level id fields.
                    # A session not yet bound to an agent keeps the id-only body: the
                    # envelope builder requires an agent_id.
                    init_body: dict[str, Any] = {
                        "session_id": resp.id,
                        "agent_id": conv.agent_id,
                        "sub_agent_name": conv.sub_agent_name,
                    }
                    enveloped = False
                    instructions_read = SessionInstructionsRead()
                    if conv.agent_id is not None:
                        try:
                            # ``initial_items`` are already persisted and forwarded by
                            # now, so suppress the runner's recovery turn or they run
                            # twice.
                            init_body, instructions_read = await read_session_init_payload(
                                build_runner_session_init_payload(
                                    conv,
                                    server_version=VERSION,
                                    suppress_recovery_turn=True,
                                ),
                                conv,
                            )
                            init_body = await with_execution_source(init_body, conv)
                            enveloped = True
                        except Exception:
                            # Must not fail the create, but the degradation loses the
                            # seeded override — surface it instead of silently
                            # downgrading (a bare ValueError catch would swallow a
                            # pydantic ValidationError here).
                            _logger.warning(
                                "session-init envelope build failed for %s; falling back to the "
                                "id-only body (a model-pinned first turn may respawn)",
                                resp.id,
                                exc_info=True,
                            )
                    initializer = getattr(request.app.state, "runner_session_initializer", None)
                    try:
                        send = _rc.post("/v1/sessions", json=init_body, timeout=10.0)
                        # An id-only fallback isn't a full setup, so it isn't recorded.
                        if initializer is not None and enveloped:
                            # Recorded for the runner's tunnel, so recovering the parent's tree
                            # joins this setup instead of resuming the session's first turn again.
                            send = initializer.record(conv, _rc, send, read=instructions_read)
                        else:
                            send = complete_session_init(
                                resp.id, send, instructions_read, initializer
                            )
                        # A tunnel-backed runner client ignores httpx timeouts, so the
                        # deadline is enforced here. A slow init goes on in the runner.
                        await asyncio.wait_for(send, 10.0)
                    except Exception:  # The notify is best effort: it never fails the create.
                        _logger.warning(
                            "Failed to notify runner about session %s",
                            resp.id,
                            exc_info=True,
                        )
                # Grant the creator ownership BEFORE any host launch so the
                # launch's session-ownership check (shared with
                # POST /v1/hosts/{host_id}/runners via resolve_host_launch)
                # sees the grant.
                if permission_store is not None and user_id is not None:
                    # Joined, so a create undone after a cancellation deletes the grant too.
                    with creation_stage("create_identity_ms"):
                        await to_thread_joined(permission_store.ensure_user, user_id)
                    with creation_stage("create_acl_ms"):
                        grant = await to_thread_joined(
                            permission_store.grant,
                            user_id,
                            resp.id,
                            LEVEL_OWNER,
                        )
                    resp.permission_level = grant.level
                if launching_task is not None and conv is not None and source is not None:
                    from omnigent.server.scheduled.run_sharing import share_launched_session

                    # Before the first input is saved: a sandbox host's recovery may deliver it at
                    # once, and the worker's own launches need these grants. A failed save deletes
                    # the session with its grants, and recipients' lists drop it.
                    await share_launched_session(
                        launching_task,
                        conv,
                        launched_from_root=source.root_conversation_id,
                        managed=resolved_body.host_type == "managed",
                        permission_store=permission_store,
                        app_state=request.app.state,
                        host_registry=getattr(request.app.state, "host_registry", None),
                    )
                if launch_tree is not None:
                    from omnigent.server.scheduled.task_policies import (
                        set_launched_session_policies,
                    )

                    # Before the first input is saved, so a session launched from an
                    # automation's run never runs without that automation's policies.
                    # A failure here undoes the create.
                    await set_launched_session_policies(
                        launch_tree,
                        resp.id,
                        enabled=request.app.state.feature_flags.enabled(
                            Feature.AUTOMATION_POLICIES
                        ),
                        conversation_store=conversation_store,
                        policy_store=getattr(request.app.state, "policy_store", None),
                    )
                await _accept_initial_input(
                    request,
                    resp.id,
                    body.initial_input,
                    user_id,
                    user_authored=user_authored,
                )
                if (
                    role_session is None
                    and conv is not None
                    and PROJECT_IDENTITY_PENDING_LABEL_KEY in conv.labels
                ):
                    await to_thread_joined(
                        request.app.state.factory.finish_identity_session_start, resp.id
                    )
                    resp.labels.pop(PROJECT_IDENTITY_PENDING_LABEL_KEY, None)
            # Stored and seeded: a failure from here leaves the session, unless it's a
            # role start's.
            activity.session_id, activity.result, activity.conversation = resp.id, resp, conv
            # Managed host: schedule a BACKGROUND sandbox provision bound
            # to this session and return immediately — provisioning takes
            # tens of seconds and must not block the create POST. The
            # background task binds host + workspace to the session row
            # and launches the runner once the sandbox host registers; a
            # message POST racing the provision rendezvouses on the
            # tracker entry registered here (see post_event). Config
            # problems and malformed repo workspaces still fail the POST
            # synchronously.
            launch_host_id = resolved_body.host_id
            try:
                if resolved_body.host_type == "managed" and resp.runner_id is None:
                    bind_role = (
                        getattr(request.state, "bind_role_session", None) if role_session else None
                    )
                    await _schedule_managed_launch(
                        request,
                        session_id=resp.id,
                        agent_id=conv.agent_id if conv is not None else None,
                        user_id=user_id,
                        sandbox_provider=resolved_body.sandbox_provider,
                        workspaces=resolved_body.managed_repo_workspaces(),
                        requested_host_id=resolved_body.requested_host_id,
                        caller_slice_keyed=(
                            role_session is not None and role_session.caller_slice_keyed
                        ),
                        before_start=functools.partial(bind_role, resp.id) if bind_role else None,
                        launch_read=conv,
                        stopped_session_id=role_session.stopped_session_id
                        if role_session
                        else None,
                    )
            except (Exception, asyncio.CancelledError):
                if role_session is not None:
                    await _finish_undo(unreturned)
                    activity.session_id = activity.result = activity.conversation = None
                raise
            finally:
                # Announce after managed labels are written. Public creates keep their
                # owned row even when the managed guard fails.
                if role_session is None or unreturned.session_id is not None:
                    _announce_session_added(user_id, resp.id)
                    session_triggers.notify("session.created", resp.id, occurrence="created")

        except IdentitySessionTaken as taken:
            activity.attributes["joined"] = True
            await _accept_initial_input(
                request,
                taken.winner_id,
                body.initial_input,
                user_id,
                first=False,
                user_authored=user_authored,
            )
            if propagate_identity_race:
                from omnigent.factory.runtime import IdentitySessionLive

                raise IdentitySessionLive("Identity", taken.winner_id) from taken
            return await _get_session_snapshot(
                conversation_store,
                taken.winner_id,
                agent_store=agent_store,
                agent_cache=agent_cache,
                liveness_lookup=liveness_lookup,
                request=request,
            )

        try:
            # Host launch: if a host is targeted (caller-supplied or
            # managed) and no runner is bound yet, authorize (caller must
            # own the host AND the session), atomically bind, then launch.
            # Same authorization path as POST /v1/hosts/{host_id}/runners.
            if launch_host_id is not None and resp.runner_id is None:
                with creation_stage("create_host_launch_ms"):
                    launched = await _bind_and_launch_on_caller_host(
                        request,
                        user_id=user_id,
                        session_id=resp.id,
                        host_id=launch_host_id,
                        # Already written by _create_session_from_existing_agent;
                        # only runner_id still needs the atomic set inside.
                        workspace=resp.workspace,
                        # Already canonical (see _resolve_harness).
                        harness=resp.harness,
                        conversation=conv,
                    )
                if launched is not None:
                    runner_id, launch_failed, host_refused = launched
                    if launch_failed and _terminal_first_create:
                        # The runner never booted, so its pending=False clear
                        # will never fire. Clear the spin-up flag here so a
                        # failed launch doesn't strand the Terminal-pill
                        # spinner. No-op when we never set it.
                        _publish_terminal_pending(resp.id, False)
                    from omnigent.server.routes._host_worktree import (
                        WORKTREE_ROOT_LABEL_KEY,
                        recorded_worktree_root,
                    )

                    git = resolved_body.git
                    # Only the create that made the worktree records its root.
                    root_fingerprint = (
                        conv.labels.get(WORKTREE_ROOT_LABEL_KEY) if conv is not None else None
                    )
                    worktree_root = (
                        recorded_worktree_root(resp.workspace, root_fingerprint)
                        if resp.workspace is not None and root_fingerprint is not None
                        else None
                    )
                    if (
                        host_refused
                        and git is not None
                        and worktree_root is not None
                        and resp.git_branch is not None
                        and await await_joined(
                            _remove_worktree_of_refused_launch(
                                request,
                                session_id=resp.id,
                                host_id=launch_host_id,
                                runner_id=runner_id,
                                worktree_path=worktree_root,
                                branch=resp.git_branch,
                                delete_branch=not git.existing_branch,
                            )
                        )
                    ):
                        resp.host_id = resp.workspace = resp.git_branch = None
                        resp.labels.pop(WORKTREE_ROOT_LABEL_KEY, None)
                    else:
                        resp.runner_id = runner_id
                        resp.host_id = launch_host_id
                        if role_session is not None and conv is not None:
                            unreturned.runner_routing = dataclasses.replace(
                                conv, runner_id=runner_id, host_id=launch_host_id
                            )

            # Default-public grant only once every launch step has been accepted, so a
            # rejected request never leaves a public session behind. Sub-agent
            # children follow their parent's grants instead.
            if (
                user_id is not None
                and body.parent_session_id is None
                and orchestration_source is None
                and body.sibling_source_id is None
            ):
                await _grant_default_public(
                    request.app.state,
                    permission_store,
                    resp.id,
                    managed=body.host_type == "managed",
                    workspace=conv.workspace if conv is not None else None,
                    host_id=launch_host_id,
                )
            if body.sibling_source_id is not None and conv is not None:
                from omnigent.server.session_families import project_families

                _, families = await asyncio.to_thread(
                    project_families, conversation_store, permission_store, [conv], user_id
                )
                resp.family = families.get(conv.id)
            add_audit_attrs(session_id=resp.id, agent=resp.agent_id)
            if role_session is not None:
                ready = await to_thread_joined(
                    conversation_store.replace_label_if,
                    resp.id,
                    PROJECT_IDENTITY_PENDING_LABEL_KEY,
                    expected="1",
                    value=None,
                )
                if not ready:
                    raise OmnigentError(
                        "The role start changed; retry the request", code=ErrorCode.CONFLICT
                    )
                resp.labels.pop(PROJECT_IDENTITY_PENDING_LABEL_KEY, None)
            return resp
        except (Exception, asyncio.CancelledError):
            if role_session is not None:
                # Undo failed internal creates before a retry can make another session.
                await _finish_undo(unreturned)
                activity.session_id = activity.result = activity.conversation = None
            raise

    async def create_session_for_person(
        request: Request,
        user_id: str | None,
        body: SessionCreateInput,
        *,
        identity_source: str | None = None,
        level_cap: int | None = None,
        role_session: RoleSessionRequest | None = None,
    ) -> SessionResponse:
        """Create a top-level session from *body* for *user_id*'s own request.

        It takes no creator's placement or mode. A runner's request is refused unless
        the caller verified its source session and passes it as *identity_source*,
        to start a project identity's session with only that identity's settings.

        :param level_cap: The most the session may ever do in its project, below
            *user_id*'s own level, such as ``LEVEL_EDIT`` for a session that works for
            people outside the project. Only server code passes it: no request field
            sets it, and nothing changes it once the session exists.
        """
        if request_from_agent(request) and identity_source is None:
            raise OmnigentError(
                "Only a person's request can start this session", code=ErrorCode.FORBIDDEN
            )
        reject_proactive_agent_id(body.agent_id)
        work = _create_validated_session(
            request,
            user_id,
            body,
            source=None,
            orchestration_source=None,
            launching_task=None,
            identity_source=identity_source,
            propagate_identity_race=True,
            level_cap=level_cap,
            role_session=role_session,
        )
        if role_session is not None:
            # The receiver shields request cancellation and owns cancellation at shutdown.
            return await work
        return await _finish_despite_cancellation(work, name="create-session")

    if register_session_create is not None:
        register_session_create(create_session_for_person)

    async def _create_bundled_session_from_multipart(
        request: Request,
        user_id: str | None,
        activity: ActivityLog,
    ) -> CreatedSessionResponse:
        """
        Handle multipart ``POST /v1/sessions`` with inline agent upload.

        :param request: FastAPI request containing ``metadata`` and
            ``bundle`` form parts.
        :param user_id: Authenticated caller, e.g.
            ``"alice@example.com"``. Used to authorize
            ``metadata.parent_session_id`` and enforce
            runner ownership on parent inheritance.
        :param activity: Gets the session once it stands.
        :returns: :class:`CreatedSessionResponse` with the new
            session id.
        :raises HTTPException: 422 when a required multipart part is
            absent.
        :raises OmnigentError: If metadata or bundle validation
            fails, or ``parent_session_id`` fails authorization.
        """
        if artifact_store is None:
            raise OmnigentError(
                "artifact store is not configured",
                code=ErrorCode.INTERNAL_ERROR,
            )
        form = await request.form()
        metadata = form.get("metadata")
        bundle = form.get("bundle")
        missing = [
            _multipart_missing_detail(field)
            for field, value in (("metadata", metadata), ("bundle", bundle))
            if value is None
        ]
        if missing:
            raise HTTPException(status_code=422, detail=missing)
        if not isinstance(metadata, str):
            raise HTTPException(status_code=422, detail=[_multipart_missing_detail("metadata")])
        if not isinstance(bundle, StarletteUploadFile):
            raise HTTPException(status_code=422, detail=[_multipart_missing_detail("bundle")])
        parsed_metadata = _parse_session_create_metadata(metadata)
        await scope_session_create(request, parsed_metadata)
        if parsed_metadata.sibling_source_id is not None:
            from omnigent.server.session_families import authorize_sibling_source

            sibling_source = await asyncio.to_thread(
                authorize_sibling_source,
                request,
                parsed_metadata.sibling_source_id,
                user_id,
                conversation_store,
                permission_store,
                parent_id=parsed_metadata.parent_session_id,
                host_id=parsed_metadata.host_id,
                host_type=parsed_metadata.host_type,
            )
            if (
                "project_id" in parsed_metadata.model_fields_set
                and parsed_metadata.project_id != sibling_source.project_id
            ):
                raise OmnigentError(
                    "Nested agents stay in their source session's project",
                    code=ErrorCode.INVALID_INPUT,
                )
            parsed_metadata.sibling_source_id = sibling_source.id
            parsed_metadata.project_id = sibling_source.project_id
        creation_metadata(
            parent_session_id=parsed_metadata.parent_session_id,
            host_type=parsed_metadata.host_type,
        )
        from omnigent.server.routes._session_create_validation import (
            resolve_project_session_create,
            server_sandbox_providers,
        )

        if (
            parsed_metadata.sibling_source_id is None
            and "git" not in parsed_metadata.model_fields_set
        ):
            # Ordinary uploads choose worktrees in their separate runner launch.
            parsed_metadata = parsed_metadata.model_copy(update={"git": None})
        project_resolution = await resolve_project_session_create(
            body=parsed_metadata,
            user_id=user_id,
            project_store=project_store,
            launchable_sandbox_providers=server_sandbox_providers(request),
        )
        parsed_metadata = project_resolution.body
        await _check_initial_input(request, parsed_metadata.initial_input)
        if parsed_metadata.requested_host_id is not None:
            await _check_requested_host_id(request, parsed_metadata.requested_host_id, user_id)
        creation_metadata(
            parent_session_id=parsed_metadata.parent_session_id,
            host_type=parsed_metadata.host_type,
        )
        _reject_reserved_cost_control_label_seed(parsed_metadata.labels)
        _reject_server_reserved_label_seed(parsed_metadata.labels, at_creation=True)
        if project_resolution.launch_labels:
            parsed_metadata.labels = {
                **(parsed_metadata.labels or {}),
                **project_resolution.launch_labels,
            }
        _scope_muted_label_seed(parsed_metadata.labels, user_id)
        stamp_provenance_tracking(
            request, parsed_metadata.labels, parent_session_id=parsed_metadata.parent_session_id
        )
        from omnigent.tools.browser_agent_tools import apply_browser_agent_tools_creation_labels

        apply_browser_agent_tools_creation_labels(parsed_metadata.labels, request.headers)

        inherited_runner_id: str | None = None
        parent_conv = None
        factory = getattr(request.app.state, "factory", None)
        if parsed_metadata.parent_session_id is not None:
            from omnigent.factory.runtime import capture_parent_project

            with capture_parent_project(request):
                (
                    parent_conv,
                    inherited_runner_id,
                ) = await _authorize_bundled_parent_and_inherit_runner(
                    parsed_metadata.parent_session_id,
                    user_id=user_id,
                    permission_store=permission_store,
                    conversation_store=conversation_store,
                    runner_router=runner_router,
                    reuse_authorized_parent=factory is not None and factory.may_be_enabled(),
                )

        sandbox_profile = await prepare_profile(
            request,
            parsed_metadata,
            user_id=user_id,
            inherited_session_id=parsed_metadata.parent_session_id,
            inherits_runner=inherited_runner_id is not None,
            project=project_resolution.project,
        )
        if sandbox_profile is not None and parsed_metadata.host_type == "managed":
            parsed_metadata = parsed_metadata.model_copy(
                update={"sandbox_provider": sandbox_profile["provider"]}
            )

        bundle_bytes = await bundle.read()
        parsed_metadata = parsed_metadata.model_copy(
            update={
                "labels": {
                    **parsed_metadata.labels,
                    CLIENT_SURFACE_LABEL_KEY: resolve_session_surface(
                        request.headers,
                        parent_labels=parent_conv.labels if parent_conv is not None else None,
                        requested_labels=parsed_metadata.labels,
                    ),
                }
            }
        )
        # Validate the bundle BEFORE any row exists: the external-host
        # branch below needs the spec's os_env.cwd for workspace
        # validation, and _create_session_from_bundle reuses the parsed
        # spec so the tarball isn't extracted twice.
        spec = await asyncio.to_thread(
            validate_agent_bundle,
            bundle_bytes,
            enforce_handler_allowlist=True,
            validate_policy_params=True,
        )

        if parsed_metadata.mcp_registry_services:
            from omnigent.mcp_selection import registry_selection_labels, selected_mcp_spec
            from omnigent.server.routes.session_mcp_servers import _require_registry_service

            for service_id in parsed_metadata.mcp_registry_services:
                _require_registry_service(request, service_id, user_id)
            labels = {
                **parsed_metadata.labels,
                **registry_selection_labels(spec, parsed_metadata.mcp_registry_services),
            }
            parsed_metadata = parsed_metadata.model_copy(update={"labels": labels})
            spec = selected_mcp_spec(spec, labels)

        from omnigent.factory.role_launch import role_requires_approval

        approval_required = parent_conv is not None and role_requires_approval(parent_conv.labels)
        factory_agent_create = not approval_required and agent_scope_enabled(request)
        if factory_agent_create:
            approval_required = await asyncio.to_thread(
                agent_creator_requires_role_approval, request, parent_conv
            ) and await asyncio.to_thread(
                agent_home_factory_active, request, project_resolution.project
            )
            factory_agent_create = not approval_required
        if approval_required:
            from omnigent.factory.agent_rules import role_spec_launch_args

            role_spec_launch_args(
                spec,
                parsed_metadata.labels,
                parsed_metadata.terminal_launch_args,
                "This role's child",
            )
            from omnigent.stores.conversation_store import ROLE_APPROVAL_REQUIRED_LABEL_KEY

            parsed_metadata.labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] = "1"
        elif factory_agent_create:
            try:
                launch_args = (
                    parsed_metadata.terminal_launch_args
                    if parsed_metadata.terminal_launch_args is not None
                    else _derive_terminal_launch_args_from_spec(spec, headless_defaults=False)
                )
            except ValueError as exc:
                raise OmnigentError(
                    f"invalid terminal_launch_args in bundled spec: {exc}",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
            # Child defaults are applied later; keep this early rewrite out of metadata
            # so it cannot become an explicit choice that suppresses those defaults.
            await asyncio.to_thread(
                require_agent_create_keeps_approval,
                spec,
                parsed_metadata.labels,
                launch_args,
                permission_mode=(
                    spec.executor.config.get("permission_mode")
                    if parsed_metadata.terminal_launch_args is None
                    or not _spec_harness(spec).endswith("-native")
                    else None
                ),
                factory_active=lambda: agent_home_factory_active(
                    request, project_resolution.project
                ),
            )

        # Caller-supplied external host: validate the workspace against
        # the uploaded spec's os_env boundary BEFORE creating the row
        # (mirroring the JSON path — a bad workspace never produces a
        # session) and persist the canonical path the host returned.
        if parsed_metadata.host_id is not None:
            from omnigent.server.routes._session_create_validation import (
                validate_uploaded_bundle_host_workspace,
            )

            os_env = getattr(spec, "os_env", None)
            canonical_workspace = await validate_uploaded_bundle_host_workspace(
                user_id=user_id,
                host_id=parsed_metadata.host_id,
                workspace=parsed_metadata.workspace,
                spec_cwd=getattr(os_env, "cwd", None) if os_env is not None else None,
                host_store=getattr(request.app.state, "host_store", None),
                host_registry=getattr(request.app.state, "host_registry", None),
            )
            parsed_metadata = parsed_metadata.model_copy(update={"workspace": canonical_workspace})

        from omnigent.server.runtime_compatibility import (
            registry_services,
            require_runtime_support,
            uses_tcp_egress,
        )

        services = registry_services(spec)
        tcp_egress_required = uses_tcp_egress(spec)
        runtime_host_id = parsed_metadata.host_id
        if (
            runtime_host_id is None
            and inherited_runner_id
            and parent_conv is not None
            and (tcp_egress_required or services)
        ):
            from omnigent.runner.routing import routing_host_id

            runtime_host_id = await asyncio.to_thread(
                routing_host_id, parent_conv, conversation_store
            )
        await asyncio.to_thread(
            require_runtime_support,
            services,
            tcp_egress_required=tcp_egress_required,
            host_id=runtime_host_id,
            runner_id=inherited_runner_id,
            host_registry=getattr(request.app.state, "host_registry", None),
            tunnel_registry=getattr(request.app.state, "tunnel_registry", None),
            runner_router=runner_router,
        )

        from omnigent.server.routes.sandbox_inference import prepare_create_inference

        # Join the agent row to the inference read. Spec I/O waits for the live Factory gate.
        inference_parent = None
        parent_agent = None
        if (
            parent_conv is not None
            and _factory_parent_harness_match(parent_conv, _spec_harness(spec)) == "needs-spec"
            and parsed_metadata.terminal_launch_args is None
            and _spec_leaves_permission_mode_open(spec)
            and factory is not None
            and factory.may_be_enabled()
        ):
            inference_parent, parent_agent = await asyncio.to_thread(
                conversation_store.get_parent_launch_context, parent_conv
            )

        inference_snapshot, inference_model = await prepare_create_inference(
            request,
            parsed_metadata,
            spec,
            user_id,
            conversation_store,
            parent=inference_parent,
            model_override=parsed_metadata.model_override,
        )
        from omnigent.models.model_catalog import spec_harness
        from omnigent.server.routes._session_harness_readiness import (
            require_codex_plan_launch_support,
            validate_create_harness_readiness,
            validate_sandbox_profile_harness,
        )

        validate_sandbox_profile_harness(
            harness=spec_harness(spec), sandbox_profile=sandbox_profile
        )
        await validate_create_harness_readiness(
            harness=spec_harness(spec),
            host_id=parsed_metadata.host_id,
            parent_session_id=parsed_metadata.parent_session_id,
            inherited_runner_id=inherited_runner_id,
            user_id=user_id,
            conversation_store=conversation_store,
            host_store=getattr(request.app.state, "host_store", None),
            parent=parent_conv,
        )
        require_codex_plan_launch_support(
            harness=spec_harness(spec),
            host_id=parsed_metadata.host_id,
            labels=parsed_metadata.labels,
            host_registry=getattr(request.app.state, "host_registry", None),
        )
        git_options = parsed_metadata.git
        if git_options is not None and git_options.existing_worktree:
            from omnigent.host.git_worktree import WorktreeError, validate_branch_name

            try:
                validate_branch_name(git_options.branch_name)
            except WorktreeError as exc:
                raise OmnigentError(exc.message, code=ErrorCode.INVALID_INPUT) from exc
        if parent_conv is not None and await asyncio.to_thread(
            tree_tracked, parent_conv, conversation_store
        ):
            # As on the JSON path: a child by anyone but the tree's owner (a reader may
            # upload one) reaches the tree through its title and results, so it marks it.
            if foreign := await foreign_child_labels(
                parent_conv,
                user_id,
                {},
                multi_user=permission_store is not None,
                conversation_store=conversation_store,
                permission_store=permission_store,
            ):
                parsed_metadata.labels = {**(parsed_metadata.labels or {}), **foreign}

        async def create(parsed_metadata: SessionCreateMetadata) -> CreatedSessionResponse:
            git_branch: str | None = None
            created_worktree_path: str | None = None
            if git_options is not None:
                if git_options.existing_worktree:
                    git_branch = git_options.branch_name
                else:
                    created_worktree = await _create_session_worktree(
                        host_id=parsed_metadata.host_id,
                        source_repo=parsed_metadata.workspace,
                        git=git_options,
                        request=request,
                    )
                    created_worktree_path = created_worktree.worktree_path
                    git_branch = created_worktree.branch
                    from omnigent.server.routes._host_worktree import (
                        WORKTREE_ROOT_LABEL_KEY,
                        worktree_root_fingerprint,
                    )

                    parsed_metadata = parsed_metadata.model_copy(
                        update={
                            "workspace": created_worktree.workspace
                            or created_worktree.worktree_path,
                            "labels": {
                                **parsed_metadata.labels,
                                WORKTREE_ROOT_LABEL_KEY: worktree_root_fingerprint(
                                    created_worktree.worktree_path
                                ),
                            },
                        }
                    )

            async def remove_created_worktree() -> None:
                if (
                    created_worktree_path is not None
                    and parsed_metadata.host_id is not None
                    and git_branch is not None
                ):
                    await _remove_session_worktree_best_effort(
                        host_id=parsed_metadata.host_id,
                        worktree_path=created_worktree_path,
                        branch=git_branch,
                        delete_branch=git_options is None or not git_options.existing_branch,
                        host_registry=getattr(request.app.state, "host_registry", None),
                        reason="create-rollback",
                    )

            # A create that stops before it is seeded leaves nothing it made behind;
            # only a child create stops with its request.
            async with _create_undone_on_failure(
                undo_cancelled=parsed_metadata.parent_session_id is not None
            ) as unreturned:
                unreturned.remove_worktree = remove_created_worktree
                insert = asyncio.ensure_future(
                    asyncio.to_thread(
                        _create_session_from_bundle,
                        conversation_store,
                        artifact_store,
                        parsed_metadata,
                        bundle_bytes,
                        inherited_runner_id,
                        spec,
                        inference_snapshot,
                        inference_model,
                        git_branch=git_branch,
                        created_by=user_id,
                        agent_store=agent_store,
                        parent=parent_conv,
                        parent_agent=parent_agent,
                        agent_cache=agent_cache,
                        request=request,
                        project=project_resolution.project,
                        approval_required=approval_required,
                        factory_agent_create=factory_agent_create,
                    )
                )
                try:
                    with creation_stage("create_persistence_ms"):
                        result = await asyncio.shield(insert)
                finally:
                    if not insert.done():
                        # A cancelled await leaves the insert's thread running; the undo
                        # needs the session it stores.
                        with contextlib.suppress(Exception):
                            await await_cleanup_task(insert)
                    if not insert.cancelled() and insert.exception() is None:
                        stored = insert.result()
                        unreturned.persisted(
                            stored.session_id,
                            # A bundled child runs on the runner it inherits from its parent.
                            (
                                dataclasses.replace(parent_conv, id=stored.session_id)
                                if inherited_runner_id is not None and parent_conv is not None
                                else None
                            ),
                            remove_created_worktree,
                        )
                if parsed_metadata.sibling_source_id is not None:
                    from omnigent.server.session_families import complete_sibling_creation

                    await complete_sibling_creation(
                        conversation_store,
                        parsed_metadata.sibling_source_id,
                        result.session_id,
                        user_id=user_id,
                        **project_fence_options(
                            getattr(request.app.state, "factory", None), user_id
                        ),
                    )
                await record_profile(
                    request, result.session_id, sandbox_profile, conversation_store
                )
                session_created(
                    result.session_id,
                    inherited_runner_id,
                    parent_session_id=parsed_metadata.parent_session_id,
                    agent_id=result.agent_id,
                    harness=spec_harness(spec),
                )
                # Top-level creates (no inherited runner) skip the notify —
                # their runner registers itself later.
                if inherited_runner_id is not None:
                    await _notify_runner_of_bundled_child(
                        result.session_id,
                        result.agent_id,
                        runner_router,
                        conversation_store=conversation_store,
                        initializer=getattr(request.app.state, "runner_session_initializer", None),
                    )
                # Grant the creator ownership BEFORE scheduling the managed
                # launch, mirroring the JSON path: a managed-guard failure
                # (misconfigured server, unconfigured provider) must not leave
                # the just-persisted session unowned and thus invisible to the
                # caller. Push to the caller's other open tabs, too.
                if permission_store is not None and user_id is not None:
                    # Joined, so a create undone after a cancellation deletes the grant too.
                    with creation_stage("create_identity_ms"):
                        await to_thread_joined(permission_store.ensure_user, user_id)
                    with creation_stage("create_acl_ms"):
                        await to_thread_joined(
                            permission_store.grant, user_id, result.session_id, LEVEL_OWNER
                        )
                await _accept_initial_input(
                    request,
                    result.session_id,
                    parsed_metadata.initial_input,
                    user_id,
                    user_authored=True,
                )
            activity.session_id, activity.result = result.session_id, result
            _announce_session_added(user_id, result.session_id)
            session_triggers.notify("session.created", result.session_id, occurrence="created")
            # Managed bundle create: provision a sandbox host for the
            # just-uploaded session-scoped agent (same background launch as
            # the JSON path). The managed runner fetches the uploaded bundle
            # over its tunnel like any session-scoped agent, so no separate
            # bundle delivery is needed. A sub-agent child (inherited runner)
            # is never itself managed — it co-locates on the parent's runner.
            if parsed_metadata.host_type == "managed" and inherited_runner_id is None:
                await _schedule_managed_launch(
                    request,
                    session_id=result.session_id,
                    agent_id=result.agent_id,
                    user_id=user_id,
                    sandbox_provider=parsed_metadata.sandbox_provider,
                    workspaces=parsed_metadata.managed_repo_workspaces(),
                    requested_host_id=parsed_metadata.requested_host_id,
                    # The row was just written in this project, unarchived: the only two
                    # fields cleanup's guard reads. The other fields only fill the type.
                    launch_read=Conversation(
                        id=result.session_id,
                        created_at=0,
                        updated_at=0,
                        root_conversation_id=result.session_id,
                        project_id=parsed_metadata.project_id,
                        archived=False,
                    ),
                )
            # Caller-supplied external host: bind + launch a runner on it,
            # exactly like the JSON create form (same authorization, atomic
            # bind, and lenient launch-failure semantics — the ownership
            # grant above is what resolve_host_launch's session-owner check
            # sees). A sub-agent child (inherited runner) is never launched
            # here — it co-locates on the parent's runner.
            if parsed_metadata.host_id is not None and inherited_runner_id is None:
                from omnigent.harness_aliases import canonicalize_harness

                raw_harness = spec_harness(spec)
                with creation_stage("create_host_launch_ms"):
                    launched = await _bind_and_launch_on_caller_host(
                        request,
                        user_id=user_id,
                        session_id=result.session_id,
                        host_id=parsed_metadata.host_id,
                        workspace=parsed_metadata.workspace,
                        harness=canonicalize_harness(raw_harness) or raw_harness,
                    )
                if (
                    launched is not None
                    and launched[2]
                    and created_worktree_path is not None
                    and git_branch is not None
                ):
                    await await_joined(
                        _remove_worktree_of_refused_launch(
                            request,
                            session_id=result.session_id,
                            host_id=parsed_metadata.host_id,
                            runner_id=launched[0],
                            worktree_path=created_worktree_path,
                            branch=git_branch,
                            delete_branch=git_options is None or not git_options.existing_branch,
                        )
                    )
            # Default-public grant only after the launch steps were accepted (see the
            # JSON path). Sub-agent children follow their parent's grants, whether or
            # not they inherited its runner.
            if (
                user_id is not None
                and parsed_metadata.parent_session_id is None
                and parsed_metadata.sibling_source_id is None
            ):
                await _grant_default_public(
                    request.app.state,
                    permission_store,
                    result.session_id,
                    managed=parsed_metadata.host_type == "managed",
                    workspace=parsed_metadata.workspace,
                    host_id=parsed_metadata.host_id,
                )
            return result

        if parsed_metadata.parent_session_id is not None:
            # Like JSON creates, children stay cancellable: finishing one after a
            # timeout could duplicate it if the caller retries.
            return await create(parsed_metadata)
        # Bundle and worktree writes can't be stopped by a cancelled await,
        # so finish everything from the first write on.
        return await _finish_despite_cancellation(
            create(parsed_metadata), name="create-bundled-session"
        )

    # ── GET /sessions/projects ────────────────────────────────────
    #
    # MUST be registered before ``GET /sessions/{session_id}``: FastAPI
    # matches routes in registration order, so a literal ``/sessions/projects``
    # would otherwise be captured by the ``{session_id}`` path param and 404
    # as a missing conversation.

    @router.get("/sessions/projects")
    async def list_session_projects(
        request: Request,
    ) -> list[SessionProjectSummary]:
        """
        Return the caller's project summaries in their preferred display order.

        Only first-class projects owned by the caller appear, including empty
        projects. Shared projects do not appear as the caller's own folders.

        :returns: Project summaries in custom order, or alphabetical order by default.
        """
        user_id = _require_user(request, auth_provider)

        def _list_projects() -> list[SessionProjectSummary]:
            source = (
                request.app.state.agent_session_scope.source(request)
                if agent_scope_enabled(request)
                else None
            )
            summaries: list[SessionProjectSummary] = []
            if project_store is not None:
                if source is None:
                    projects = project_store.list(user_id=user_id)
                else:
                    projects = project_store.get_many(
                        [project_id for _, project_id in source.sessions if project_id],
                        user_id=user_id,
                    )
                for proj in projects:
                    icon = proj.config.get("icon")
                    summaries.append(
                        SessionProjectSummary(
                            id=proj.id,
                            name=proj.name,
                            icon=icon if isinstance(icon, str) else None,
                            muted=proj.config.get("muted") is True,
                            factory_enabled=factory_config_enabled(proj.config),
                            sessions_follow_project_acl=project_uses_factory(proj),
                        )
                    )
            from omnigent.stores.project_store import apply_project_order

            order = project_store.get_order(user_id=user_id) if project_store is not None else None
            return apply_project_order(
                summaries,
                order,
                project_id=lambda p: p.id,
                project_name=lambda p: p.name,
            )

        return await asyncio.to_thread(_list_projects)

    # ── PUT /sessions/{session_id}/read-state ─────────────────────
    #
    # The per-user read-state *write* path. The *read* path is the
    # per-viewer ``viewer_last_seen`` / ``viewer_unread`` fields embedded in
    # the ``GET /v1/sessions`` list items — no separate read endpoint.

    @router.put(
        "/sessions/{session_id}/read-state",
        status_code=204,
        responses={
            204: {
                "headers": {
                    "X-Omnigent-Read-State-Revision": {
                        "description": "Revision of this write, also reported as viewer_read_state_revision in session lists.",
                        "schema": {"type": "integer", "format": "int64"},
                    }
                }
            }
        },
    )
    async def put_read_state(
        request: Request,
        session_id: str,
        body: ReadStatePutRequest,
    ) -> Response:
        """
        Set the calling user's read-state for one session.

        Requires ``LEVEL_READ`` on the session in multi-user mode — you can
        only track read-state for sessions you can see. Stores the values
        verbatim (the client enforces the baseline's monotonicity and the
        unread semantics); the server does not interpret them against
        session status. The client already has the optimistic state; the
        revision response header lets it ignore list values older than this write.

        :param request: The incoming FastAPI request (for auth).
        :param session_id: Session/conversation identifier.
        :param body: The validated :class:`ReadStatePutRequest`.
        :returns: An empty 204 response with the write's revision in a CORS-exposed header.
        :raises OmnigentError: 403 if the caller lacks read access.
        """
        user_id = _require_user(request, auth_provider)
        await _require_access_and_level(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        revision = _set_read_state(user_id, session_id, body.last_seen, body.unread)
        return Response(
            status_code=204,
            headers={
                "X-Omnigent-Read-State-Revision": str(revision),
                "Access-Control-Expose-Headers": "X-Omnigent-Read-State-Revision",
            },
        )

    # ── GET /sessions/{session_id} ───────────────────────────────

    @router.get(
        "/sessions/{session_id}",
        # See create_session for the response_model=None rationale. We keep
        # response_model=None (no response re-validation/serialization) but
        # still advertise the body schema for docs/SDK tooling via responses=.
        response_model=None,
        responses={200: {"model": SessionResponse}},
    )
    async def get_session(
        request: Request,
        response: Response,
        session_id: str,
        include_items: bool = Query(default=True),
        include_liveness: bool = Query(default=True),
        include_live_status: bool = Query(default=True),
        refresh_state: bool = Query(default=False),
        include_usage: bool = Query(default=True),
    ) -> SessionResponse:
        """
        Return a session snapshot: identity, status, and committed
        items.

        :param request: The incoming FastAPI request (for auth).
        :param response: The FastAPI response (for cache headers).
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param include_items: When ``False``, skip the committed-items
            read and return ``items=[]``. The web chat surface passes
            ``False`` because it hydrates the transcript via the
            paginated ``GET /sessions/{id}/items`` endpoint in parallel
            and never reads the snapshot's copy; the items read is the
            single most expensive step of the snapshot build.
        :param include_liveness: When ``False``, skip the runner/host
            liveness lookup and return ``runner_online``/``host_online``
            as ``None``. The web chat surface passes ``False`` because
            it sources liveness from the ``/health`` poll and the WS
            stream, not the snapshot.
        :param include_live_status: When ``False``, skip the live-status
            probe of the session's bound runner on a status-cache miss
            and report ``status`` from the cached or persisted value.
            Runner-owned reads pass ``False`` because the probe targets
            the very runner waiting on this response.
        :param include_usage: When ``False``, skip the subtree usage read and
            return null usage fields with ``usage_included=False``. Display
            clients can independently request this route with
            ``include_usage=true``, ``include_items=false``,
            ``include_liveness=false``, and ``refresh_state=false``.
        :param refresh_state: When ``True``, refresh runner-derived
            snapshot overlays from the live session instead of serving
            stale AP-process caches. Browser reload/bind requests use
            this to recover from fixed bugs without restarting the AP
            server.
        :returns: The matching :class:`SessionResponse`.
        :raises OmnigentError: 404 if no session exists.
        """
        response.headers["Cache-Control"] = "no-store"
        user_id = _get_user_id(request, auth_provider)

        # One read burst over a single pool checkout: authorization, the
        # conversation row, the bound agent row and the side-chat owner
        # grant, each reused by the snapshot instead of re-read.
        def _read_inputs() -> tuple[SessionAccess, Conversation, Agent | None, bool]:
            with shared_read_scope():
                access, conv, agent = _read_session_snapshot_inputs(
                    user_id,
                    session_id,
                    permission_store,
                    conversation_store,
                    agent_store,
                )
                return access, conv, agent, _side_chat_allowed_sync(user_id, conv)

        access, conv, agent, side_chat_ok = await asyncio.to_thread(_read_inputs)
        snapshot = await _get_session_snapshot(
            conversation_store,
            session_id,
            access.level,
            agent_store,
            agent_cache,
            conversation=conv,
            agent=agent,
            liveness_lookup=liveness_lookup if include_liveness else None,
            include_items=include_items,
            include_live_status=include_live_status,
            include_usage=include_usage,
            runner_exit_reports=runner_exit_reports,
            refresh_state=refresh_state,
            host_store=getattr(request.app.state, "host_store", None),
            sandbox_config=getattr(request.app.state, "sandbox_config", None),
            viewer_id=user_id,
            request=request,
        )
        snapshot.side_chat_allowed = side_chat_ok
        from omnigent.factory.role_launch import (
            ROLE_CONTINUATION_SOURCE_LABEL_KEY,
            role_requires_approval,
        )

        if role_requires_approval(conv.labels) or has_level_cap(conv.labels):
            # Installed native clients copy snapshot labels when rotating on /clear.
            snapshot.labels[ROLE_CONTINUATION_SOURCE_LABEL_KEY] = conv.id
        # The session list also reads the stored pending count, which stays stale
        # when a prompt is resolved on a replica that never recorded it.
        tunnel_registry = getattr(request.app.state, "tunnel_registry", None)
        if bound_runner_connection(tunnel_registry, conv.runner_id) is not None and (
            pending_elicitations.count_for(conv.id) != (conv.pending_elicitation_count or 0)
        ):
            session_live_state.reconcile_pending_count(
                conv.id, conv.pending_elicitation_count, runner_id=conv.runner_id
            )
        return snapshot

    @router.get(
        "/sessions/{session_id}/labels",
        response_model=SessionLabelsResponse,
    )
    async def get_session_labels(
        request: Request,
        response: Response,
        session_id: str,
        key: Annotated[list[str] | None, Query()] = None,
    ) -> SessionLabelsResponse:
        """
        Return only the labels for a session.

        Native runner bridge setup needs labels during harness spawn,
        but the full session snapshot also loads history, skills,
        runner status, and agent metadata. This endpoint keeps that
        spawn-time dependency to one authorized conversation read.

        :param request: The incoming FastAPI request (for auth).
        :param response: The FastAPI response (for cache headers).
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param key: Exact label keys to read, e.g. ``["omnigent.browser_agent_tools"]``;
            only those are read and returned. Omitted, every label is.
        :returns: The session id and labels.
        :raises OmnigentError: 404 if no session exists; ``INVALID_INPUT`` for more
            than :data:`_MAX_LABEL_KEYS` keys.
        """
        response.headers["Cache-Control"] = "no-store"
        keys = tuple(dict.fromkeys(key)) if key else None
        if keys is not None and len(keys) > _MAX_LABEL_KEYS:
            raise OmnigentError(
                f"at most {_MAX_LABEL_KEYS} label keys can be read at once",
                code=ErrorCode.INVALID_INPUT,
            )
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store, label_keys=keys
        )
        conv = access.conversation
        if conv is None:
            read = (
                conversation_store.get_conversation
                if keys is None
                else functools.partial(conversation_store.get_conversation, label_keys=keys)
            )
            conv = await asyncio.to_thread(read, session_id)
        if conv is None:
            raise _session_not_found()
        # Collapse per-user pin keys for this caller (never leak another
        # user's pin key to a native harness bridge).
        labels = labels_with_closed_status(
            _labels_for_viewer(conv.labels, user_id), conv.title, conversation_id=conv.id
        )
        if keys is not None:
            labels = {name: value for name, value in labels.items() if name in keys}
        return SessionLabelsResponse(id=conv.id, labels=labels)

    # ── GET /sessions ───────────────────────────────────────────

    def _session_agents(conversations: Sequence[Conversation]) -> dict[str, Agent]:
        """Read the agents bound to *conversations* in one batched store call."""
        return agent_store.get_many(
            list({conv.agent_id for conv in conversations if conv.agent_id is not None})
        )

    def _session_agent_metadata(
        conversations: Sequence[Conversation],
        agents: dict[str, Agent] | None = None,
    ) -> tuple[dict[str, str], dict[str, str | None]]:
        """Resolve list metadata off the event loop with one batched agent read.

        Pass already-read *agents* to skip the store read; spec loads for the
        harness may still fetch bundles, so keep this outside a read scope.
        """
        if agents is None:
            agents = _session_agents(conversations)
        harnesses_by_id: dict[str, str | None] = {}
        for conv in conversations:
            try:
                harnesses_by_id[conv.id] = _resolve_harness(
                    conv, agent_cache=agent_cache, agents_by_id=agents
                )
            except Exception as error:
                # Optional artifact metadata must not hide an otherwise readable session.
                harnesses_by_id[conv.id] = None
                _logger.warning(
                    "Could not resolve list harness for session %s (%s)",
                    conv.id,
                    type(error).__name__,
                )
        return (
            {agent.id: agent.name for agent in agents.values()},
            harnesses_by_id,
        )

    @router.get(
        "/sessions",
        response_model=None,
        responses={200: {"model": SessionList}, **STALE_CURSOR_RESPONSE},
    )
    async def list_sessions(
        request: Request,
        limit: int = Query(default=20, ge=1, le=1000),
        after: str | None = Query(default=None),
        before: str | None = Query(default=None),
        agent_id: str | None = Query(default=None),
        agent_name: str | None = Query(default=None),
        order: str = Query(default="desc", pattern="^(asc|desc)$"),
        sort_by: str = Query(default="created_at", pattern="^(created_at|updated_at)$"),
        search_query: str | None = Query(default=None),
        search_scope: str = Query(default="all", pattern="^(all|title|content)$"),
        include_archived: bool = Query(default=False),
        kind: str = Query(default="default", pattern="^(default|sub_agent|any)$"),
        project: str | None = Query(default=None),
        pinned: bool = Query(default=False),
        expand_families: bool = Query(default=False),
        visibility: str = Query(default="all", pattern="^(all|mine|shared|archived)$"),
    ) -> Response:
        """
        List sessions with cursor-based pagination.

        Sessions are conversations with a non-``None`` ``agent_id``
        — i.e. those created via ``POST /v1/sessions``.
        Conversations without an agent binding are excluded.

        :param limit: Maximum number of sessions to return
            (1-1000, default 20).
        :param after: Forward cursor, from a prior page's ``last_id``.
        :param before: Backward cursor, from a prior page's ``first_id``.
            Cursors may be opaque and expire; restart when one is stale.
            After Factory is disabled, previously issued private cursors get
            unmarked stale errors and require a cursor-free restart.
            Pages may be empty while ``has_more`` is true. For a private
            ``before`` cursor, ``has_more`` means more pages further back.
            Raw ``before`` cursors keep prefix semantics: return the start
            of the matching prefix, with ``has_more`` for a longer prefix.
        :param agent_id: When set, only return sessions bound
            to this agent, e.g. ``"ag_abc123"``. ``None``
            returns sessions across all agents.
        :param agent_name: When set, only return sessions whose
            bound agent row has this name. This intentionally
            includes session-scoped agents that share a name but
            have distinct bundles. ``None`` disables the filter.
        :param order: Sort direction, ``"desc"`` (newest-first)
            or ``"asc"`` (oldest-first).
        :param sort_by: Column to sort on, ``"created_at"`` or
            ``"updated_at"``.
        :param search_query: Case-insensitive substring filter on
            the session title or conversation content. ``None``
            or empty string disables the filter. A session
            matches if its title contains the query or any of
            its conversation items' text does. Powers the
            sidebar's session search.
        :param search_scope: Which ``search_query`` matches to return.
            ``"all"`` (default) returns title or content matches.
            ``"title"`` returns only title matches. ``"content"``
            returns content matches whose title does not match;
            ``title`` and ``content`` never overlap. Ignored without
            a ``search_query``.
        :param include_archived: When ``False`` (default), archived
            sessions are omitted. When ``True``, archived sessions
            are returned alongside active ones (the sidebar groups
            them into an "Archived" section). Powers the sidebar's
            "Show archived" toggle.
        :param kind: Conversation kind to return. ``"default"``
            (the default) returns only top-level user-initiated
            sessions — the sidebar's view. ``"sub_agent"`` returns
            only sub-agent child sessions. ``"any"`` returns both;
            this lets the new-session agent picker discover agents
            that are only bound to sub-agent sessions (e.g. ones
            uploaded via ``sys_session_create``).
        :param pinned: When ``True``, return only sessions the user
            has pinned (the ``omnigent.pinned`` label). Lets the
            sidebar enumerate pinned sessions that fall outside the
            loaded pagination window. ``False`` (default) disables it.
        :param expand_families: Add owned family context to matching rows,
            including members outside the agent, pin, and page filters.
            Ownership and archive filters still apply; search disables expansion.
            Pagination cursors refer to the original filtered page.
        :param visibility: Ownership/archive filter for the sidebar tabs.
            ``"mine"`` returns only sessions the caller owns (owner-level
            grant). ``"shared"`` returns only sessions accessible but not
            owned. ``"archived"`` returns only archived sessions; with
            ``project``, only owned sessions are returned so first-class
            project names resolve within the caller's projects.
            ``"all"`` (default) returns all accessible non-archived
            sessions, matching the legacy behaviour. ``include_archived``
            adds archived rows to ``"mine"``, ``"shared"`` and ``"all"``.
        :returns: A :class:`PaginatedList` of
            :class:`SessionListItem`.
        """
        # Empty-string normalization — the UI sends
        # ``?search_query=`` when the search box is cleared and
        # that should behave identically to the param being
        # absent. Keeping the store's contract crisp: ``None``
        # means "no filter", anything else means "search".
        #
        # require_user, not get_user_id: ``accessible_by=None`` below
        # means "no ACL filter", so an unauthenticated request slipping
        # through as None would list EVERY user's sessions. Fail closed
        # with 401 instead (user_id stays None only when auth is
        # disabled entirely — no auth_provider).
        user_id = _require_user(request, auth_provider)
        # An empty cursor (``?after=``) means the same as omitting it.
        after = after or None
        before = before or None
        normalized_query = search_query if search_query else None
        cursor_query: str | None = None
        cursor_store = getattr(request.app.state, "user_settings_store", None)
        private_cursors: dict[str, str] = {}
        # Map the visibility filter to store-level ACL params.
        # "mine": only sessions the caller owns — no accessible_by needed
        #   because owner-level implies access.
        # "shared": sessions accessible but not owned — shared_only=True
        #   computes the set difference (accessible − owned).
        # "all": all accessible sessions (legacy default). A project folder
        #   additionally gates on owned_by so a shared session with a
        #   like-named project stays out of the viewer's own folder.
        # mine/shared require an identity anchor (owned_by / accessible_by).
        # Passing None into the store's shared_only path raises ValueError.
        # "archived" is owner-scoped with a project (name resolution needs owned_by);
        # without a project it includes accessible archives. Preserve it in no-auth.
        effective_visibility = visibility
        if user_id is None and visibility in ("mine", "shared"):
            effective_visibility = "all"
        if effective_visibility == "mine":
            accessible_by_param: str | None = None
            owned_by_param: str | None = user_id
            shared_only_param = False
            # The sidebar tabs never send include_archived; agents listing their
            # own sessions (sys_session_list) do, to find archived workers.
            include_archived_param = include_archived
            archived_only_param = False
        elif effective_visibility == "shared":
            accessible_by_param = user_id
            owned_by_param = None
            shared_only_param = True
            include_archived_param = include_archived
            archived_only_param = False
        elif effective_visibility == "archived":
            accessible_by_param = user_id
            owned_by_param = user_id if project else None
            shared_only_param = False
            # archived_only=True implies include_archived=True — the store
            # filters to archived=True regardless of include_archived.
            include_archived_param = True
            archived_only_param = True
        else:  # "all"
            accessible_by_param = user_id
            # A specific project folder ("My sessions"-only) must show only the
            # viewer's own sessions — a session shared with them but filed under a
            # like-named project belongs on "Shared with me", not in this folder.
            # The store resolves the project name to the caller's own project id.
            # The flat list (project=None) and Unfiled (project="") stay unscoped so
            # shared sessions still surface for the "Shared with me" tab.
            owned_by_param = user_id if project else None
            shared_only_param = False
            include_archived_param = include_archived
            archived_only_param = False

        factory = getattr(request.app.state, "factory", None)
        # The caller's own flag turns on every live project-ACL check, cursors included.
        follow_project_acl = (
            permission_store is not None
            and user_id is not None
            and factory_session_policy_enabled_for(user_id)
        )
        # Otherwise a live project's ACL can still hide rows that shared grants reach.
        policy_may_hide = (
            permission_store is not None
            and user_id is not None
            and factory_session_policy_enabled()
        )
        scope_can_filter = (
            (
                (agent_scope_enabled(request) and factory_enabled(request.app.state.feature_flags))
                or follow_project_acl
            )
            and factory is not None
            and cursor_store is not None
        )
        policy_can_filter = False
        backwards = False

        def _cursor_fingerprint() -> str:
            nonlocal cursor_query
            if policy_can_filter and cursor_query is None:
                cursor_query = hashlib.sha256(
                    json.dumps(
                        [
                            _cursor_filter_digest(agent_id),
                            _cursor_filter_digest(agent_name),
                            order,
                            sort_by,
                            _cursor_filter_digest(normalized_query),
                            search_scope,
                            include_archived,
                            kind,
                            _cursor_filter_digest(project),
                            pinned,
                            expand_families,
                            visibility,
                        ],
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest()
            return cursor_query or ""

        raw_pages: list[list[Conversation]] = []
        raw_rows: dict[str, Conversation] = {}
        owners: dict[str, BoundedSessionOwner] = {}
        cursor_positions: dict[str, SessionListCursor] = {}
        live_boundary_ids: set[str] = set()

        def _cached_root_grants(session_ids: Sequence[str]) -> dict[str, list[SessionPermission]]:
            return {
                session_id: list(owner.grants)
                for session_id in session_ids
                if (owner := owners.get(session_id)) is not None
                and owner.complete
                and owner.grants is not None
            }

        def _owner_policy_enabled(row: Conversation | SessionListCursor) -> bool:
            if not scope_can_filter:
                return False
            if permission_store is None:
                return factory.enabled_for(None)
            root_id = row.root_conversation_id
            if root_id not in owners:
                owners[root_id] = conversation_store.get_session_owner_bounded(
                    root_id, include_grants=True, cursor_viewer=user_id
                )
            owner = owners[root_id]
            return (
                not owner.complete or owner.user_id is None or factory.enabled_for(owner.user_id)
            )

        acl_reads = _ProjectAclReads()

        def _project_acl_hides(row: SessionListCursor) -> bool:
            # A live project's ACL hides rows whatever their own owner's flag says.
            if not policy_may_hide or permission_store is None:
                return False
            if (root_id := row.root_conversation_id) not in acl_reads.loaded:
                acl_reads.loaded[root_id] = conversation_store.get_conversation(
                    root_id, label_keys=()
                )
            root = acl_reads.loaded[root_id]
            with project_policy_read_scope(reads=acl_reads.projects):
                return bool(
                    root is not None
                    and root.project_id
                    and permission_store.factory_projects([root.project_id])
                )

        def _private_cursor_query(position: str) -> str | None:
            nonlocal policy_can_filter
            row = conversation_store.get_session_list_cursor(position)
            if row is None or not (_owner_policy_enabled(row) or _project_acl_hides(row)):
                return None
            cursor_positions[position] = row
            policy_can_filter = True
            return _cursor_fingerprint()

        def _list_store_page(page_limit: int) -> PagedList[Conversation]:
            cursor_options: _SessionListCursorOptions = {}
            if scope_can_filter:
                cursor_options["cursor_positions"] = cursor_positions
                for cursor_id in (after, before):
                    if cursor_id is not None and cursor_id not in owners:
                        owners[cursor_id] = conversation_store.get_session_owner_bounded(
                            cursor_id, include_grants=True, cursor_viewer=user_id
                        )
                cursor_options["cursor_grants"] = owners
            page = conversation_store.list_conversations(
                limit=page_limit,
                after=before if backwards else after,
                before=None if backwards else before,
                agent_id=agent_id,
                agent_name=agent_name,
                accessible_by=accessible_by_param,
                owned_by=owned_by_param,
                shared_only=shared_only_param,
                has_agent_id=True,
                # The store treats ``None`` as "no kind filter"; the API
                # spells that ``kind=any`` to keep the param required-ish
                # and pattern-validated.
                kind=None if kind == "any" else kind,
                order=("asc" if order == "desc" else "desc") if backwards else order,
                sort_by=sort_by,
                search_query=normalized_query,
                search_scope=search_scope,
                include_archived=include_archived_param,
                archived_only=archived_only_param,
                project=project,
                pinned=pinned,
                # Pins are per-user: filter to the caller's own pin key.
                pinned_owner=user_id,
                **cursor_options,
            )
            if backwards:
                page.data.reverse()
                page.first_id, page.last_id = page.last_id, page.first_id
            if scope_can_filter or policy_may_hide:
                raw_pages.append(page.data)
            return page

        def _read_page() -> _SessionPageReads:
            nonlocal policy_can_filter
            # One read-only burst over a single pool checkout per engine: the
            # page query, family projection and every per-row enrichment read
            # they feed. Nothing here waits on a runner or host.
            with shared_read_scope(), project_policy_read_scope(reads=acl_reads.projects):
                raw_pages.clear()
                page = _list_page_without_side_chats(
                    _list_store_page, limit, allow_reread=before is None
                )
                live_boundary_ids.clear()
                if scope_can_filter:
                    boundary_ids = {page.first_id, page.last_id}
                    if page.data:
                        boundary_ids.add(page.data[-1].id)
                    boundary_rows = {
                        row.id: row
                        for raw_page in raw_pages
                        for row in raw_page
                        if row.id in boundary_ids
                    }
                    live_boundary_ids.update(
                        row.id for row in boundary_rows.values() if _owner_policy_enabled(row)
                    )
                    policy_can_filter = bool(live_boundary_ids)
                    if policy_can_filter:
                        raw_rows.update(boundary_rows)
                elif policy_may_hide:
                    raw_rows.update(
                        (row.id, row)
                        for raw_page in raw_pages
                        for row in raw_page
                        if row.id in (page.first_id, page.last_id)
                    )
                # Presentation-hidden side chats need a cursor only if policy denies them.
                side_boundaries = [
                    raw_rows[row_id]
                    for row_id in {page.first_id, page.last_id}
                    if (row_id in live_boundary_ids or policy_may_hide)
                    and row_id in raw_rows
                    and SIDE_CHAT_LABEL_KEY in (raw_rows[row_id].labels or {})
                ]
                boundary_row = page.data[-1] if page.data else None
                page_boundary = (
                    {
                        "id": boundary_row.id,
                        "created_at": boundary_row.created_at,
                        "updated_at": boundary_row.updated_at,
                    }
                    if boundary_row
                    else None
                )
                from omnigent.server.session_families import project_families

                page.data, family_info = project_families(
                    conversation_store,
                    permission_store,
                    page.data,
                    user_id,
                    expand=expand_families and not normalized_query,
                    include_archived=include_archived_param,
                    archived_only=archived_only_param,
                )
                user_is_admin = (
                    permission_store.is_admin(user_id)
                    if (page.data or side_boundaries)
                    and permission_store is not None
                    and user_id is not None
                    else False
                )
                denied_side_boundaries: set[str] = set()
                policy_hidden: set[str] = set()

                def _acl_levels(
                    rows: Sequence[Conversation], grants: dict[str, list[SessionPermission]]
                ) -> tuple[set[str], dict[str, int]]:
                    if permission_store is None:
                        return set(), {}
                    acl_reads.snapshots.update(_cached_root_grants(list(owners)))
                    return _project_acl_levels(
                        user_id,
                        rows,
                        grants,
                        user_is_admin,
                        permission_store,
                        conversation_store,
                        follow_project_acl=follow_project_acl,
                        reads=acl_reads,
                    )

                if (
                    side_boundaries
                    and permission_store is not None
                    and (policy_can_filter or policy_may_hide)
                ):
                    boundary_grants = _cached_root_grants(
                        [row.id for row in side_boundaries if row.id == row.root_conversation_id]
                    )
                    uncached_boundaries = [
                        row for row in side_boundaries if row.id not in boundary_grants
                    ]
                    boundary_ids = [row.id for row in uncached_boundaries]
                    grantees = {user_id, RESERVED_USER_PUBLIC}
                    for row in uncached_boundaries:
                        owner = owners.get(row.root_conversation_id)
                        if owner is not None and owner.complete and owner.user_id is not None:
                            grantees.add(owner.user_id)
                    boundary_grants.update({row_id: [] for row_id in boundary_ids})
                    if boundary_ids:
                        for grantee in grantees - {None}:
                            for row_id, grants in permission_store.list_for_sessions(
                                boundary_ids, user_id=grantee
                            ).items():
                                boundary_grants[row_id].extend(grants)
                    _, levels = _acl_levels(side_boundaries, boundary_grants)
                    denied_side_boundaries = {
                        row.id
                        for row in side_boundaries
                        if row.id not in levels
                        and _permission_level_from_grants(
                            user_id, boundary_grants.get(row.id, []), user_is_admin
                        )
                        is None
                    }
                    policy_hidden.update(denied_side_boundaries)
                batches: list[_SessionBatchReads] = []
                # Expanded families can contain many more rows than the source page.
                for list_batch in batched(page.data, _SESSION_LIST_BATCH_SIZE):
                    # list_conversations may return rows with agent_id=None for
                    # legacy conversations; skip them before building the batch IDs.
                    conv_ids = [conv.id for conv in list_batch if conv.agent_id is not None]
                    if not conv_ids:
                        continue
                    perms_by_conv: dict[str, list[SessionPermission]] = {}
                    if permission_store is not None:
                        if scope_can_filter:
                            perms_by_conv = _cached_root_grants(conv_ids)
                            partial_owners = {
                                row_id: owner
                                for row_id in conv_ids
                                if row_id not in perms_by_conv
                                and (owner := owners.get(row_id)) is not None
                                and owner.grants
                            }
                            uncached_ids = [
                                row_id for row_id in conv_ids if row_id not in perms_by_conv
                            ]
                            for permission_batch in batched(
                                uncached_ids, _SESSION_GRANT_BATCH_SIZE
                            ):
                                permission_ids = set(permission_batch)
                                perms_by_conv.update(
                                    permission_store.list_for_sessions(
                                        list(permission_batch),
                                        after_user_ids={
                                            row_id: owner.grants[-1].user_id
                                            for row_id, owner in partial_owners.items()
                                            if row_id in permission_ids and owner.grants
                                        },
                                    )
                                )
                            for row_id, owner in partial_owners.items():
                                perms_by_conv[row_id].extend(owner.grants or ())
                        else:
                            perms_by_conv = permission_store.list_for_sessions(conv_ids)
                    restricted, project_levels = _acl_levels(list_batch, perms_by_conv)
                    visible_batch = [
                        conv
                        for conv in list_batch
                        if conv.id not in restricted
                        or conv.id in project_levels
                        or _permission_level_from_grants(
                            user_id, perms_by_conv.get(conv.id, []), user_is_admin
                        )
                        is not None
                    ]
                    policy_hidden.update(
                        conv.id for conv in list_batch if conv not in visible_batch
                    )
                    batches.append(
                        _SessionBatchReads(
                            conversations=visible_batch,
                            conv_ids=conv_ids,
                            perms_by_conv=perms_by_conv,
                            project_levels=project_levels,
                            agents_by_id=_session_agents(list_batch),
                            child_ids_by_parent=(
                                conversation_store.list_child_conversation_ids_by_parent(conv_ids)
                            ),
                            comments_fingerprints=_comments_fingerprints_sync(conv_ids),
                            pull_request_summaries=_pull_request_summaries_sync(conv_ids),
                        )
                    )
                # A boundary row policy hid or denied gets a private cursor bound to this query.
                boundary_id = page_boundary["id"] if page_boundary else None
                if hidden_boundaries := policy_hidden & {page.first_id, page.last_id, boundary_id}:
                    live_boundary_ids.update(hidden_boundaries)
                    policy_can_filter = True
            # Harness resolution may load agent bundles, so it runs after the
            # scope closes, still in this worker hop.
            for index, batch in enumerate(batches):
                names, harnesses = _session_agent_metadata(batch.conversations, batch.agents_by_id)
                batches[index] = dataclasses.replace(
                    batch, agent_names_by_id=names, harnesses_by_id=harnesses
                )
            return _SessionPageReads(
                page=page,
                page_boundary=page_boundary,
                family_info=family_info,
                user_is_admin=user_is_admin,
                batches=batches,
                side_boundaries=side_boundaries,
                denied_side_boundaries=denied_side_boundaries,
            )

        while True:
            try:
                reads = await asyncio.to_thread(_read_page)
                break
            except StaleCursorError as error:
                if error.cursor_id in private_cursors:
                    private_error = StaleCursorError(private_cursors[error.cursor_id])
                    private_error.details = {"private_cursor": True}
                    raise private_error from None
                direction = "after" if error.cursor_id == after else "before"
                looks_private = is_private_session_list_cursor(error.cursor_id)
                if (
                    not (scope_can_filter or (policy_may_hide and looks_private))
                    or cursor_store is None
                    or error.cursor_id not in (after, before)
                ):
                    raise
                # With only the project ACL filtering, stale cursors keep main's plain error.
                private_cursor_matched = looks_private and scope_can_filter

                def _mark_private_cursor() -> None:
                    nonlocal private_cursor_matched
                    private_cursor_matched = scope_can_filter

                position = await asyncio.to_thread(
                    cursor_store.resolve_session_list_cursor,
                    error.cursor_id,
                    user_id=user_id,
                    query=_private_cursor_query,
                    direction=direction,
                    on_match=_mark_private_cursor,
                )
                if position is None:
                    if private_cursor_matched:
                        error.details = {"private_cursor": True}
                    raise
                private_cursors[position] = error.cursor_id
                if direction == "after":
                    after = position
                else:
                    before = position
                    backwards = after is None
        page = reads.page
        family_info = reads.family_info
        user_is_admin = reads.user_is_admin
        items: list[SessionListItem] = []
        for batch in reads.batches:
            list_batch = batch.conversations
            conv_ids = batch.conv_ids
            perms_by_conv = batch.perms_by_conv
            child_ids_by_parent = batch.child_ids_by_parent
            comments_fingerprints = batch.comments_fingerprints
            # In-memory lookup — no I/O, so batching avoids re-acquiring
            # the index's lock per row but otherwise has no DB cost.
            pending_counts, pending_revisions = pending_elicitations.counts_and_revisions_for(
                conv_ids
            )
            _refresh_pull_requests(batch.pull_request_summaries, batch.conversations)
            # Settle orphaned running/waiting rows only after stale heartbeats
            # and a missing local cache entry justify a cross-replica probe.
            await _settle_orphaned_running_rows(
                list_batch,
                conversation_store=conversation_store,
                request=request,
                liveness_lookup=liveness_lookup,
                host_store=getattr(request.app.state, "host_store", None),
                host_session_recoverer=getattr(request.app.state, "host_session_recoverer", None),
                # Only an owner's read may settle a row.
                may_settle=lambda conv, perms=perms_by_conv: (
                    permission_store is None
                    or _permission_level_from_grants(
                        user_id, perms.get(conv.id, []), user_is_admin
                    )
                    == LEVEL_OWNER
                ),
            )
            # Build items after reconciliation so each settled row reads its new
            # status straight from the (now-updated) cache.
            items.extend(
                [
                    _build_session_list_item(
                        conv,
                        agent_names_by_id=batch.agent_names_by_id,
                        harness=batch.harnesses_by_id.get(conv.id),
                        grants=perms_by_conv.get(conv.id, []),
                        user_id=user_id,
                        user_is_admin=user_is_admin,
                        permissions_enabled=permission_store is not None,
                        pending_count=pending_counts.get(conv.id, 0),
                        pending_revision=pending_revisions.get(conv.id, 0),
                        child_session_ids=child_ids_by_parent[conv.id],
                        comments_fingerprint=comments_fingerprints.get(conv.id),
                        pull_requests=batch.pull_request_summaries.get(conv.id),
                        project_level=batch.project_levels.get(conv.id),
                    )
                    for conv in list_batch
                    if conv.agent_id is not None
                ]
            )
        for item in items:
            item.family = family_info.get(item.id)
            if item.family and item.family.pinned and item.family.representative_id == item.id:
                item.labels[PINNED_LABEL_KEY] = item.family.pinned_at or "1"
        # Skip per-item liveness (runner_online / host_online) to keep connectivity
        # and host queries off GET /v1/sessions; web clients get liveness from WS
        # /v1/sessions/updates (preserved across HTTP refreshes) and /health.
        hidden: set[str] = set()
        if agent_scope_enabled(request):
            # An agent lists only its own project's sessions, ones it started, and unfiled ones.
            listed = [
                conv for batch in reads.batches for conv in batch.conversations
            ] + reads.side_boundaries
            hidden = await asyncio.to_thread(
                request.app.state.agent_session_scope.hidden_ids, request, listed
            )
            items = [item for item in items if item.id not in hidden]
        visible_ids = {item.id for item in items}
        side_ids = {row.id for row in reads.side_boundaries}
        denied_ids = reads.denied_side_boundaries | hidden

        def boundary_is_hidden(row_id: str | None) -> bool:
            return bool(
                row_id
                and row_id in live_boundary_ids
                and (
                    row_id in denied_ids or (row_id not in side_ids and row_id not in visible_ids)
                )
            )

        hidden_first = page.first_id if boundary_is_hidden(page.first_id) else None
        hidden_last = page.last_id if boundary_is_hidden(page.last_id) else None
        first_id, last_id = page.first_id, page.last_id
        if hidden_first is not None or hidden_last is not None:

            def _save_private_cursors() -> tuple[str | None, str | None]:
                # Without a cursor store, a hidden boundary ends paging rather than leak.
                if cursor_store is None:
                    return None, None
                return cursor_store.save_session_list_cursors(
                    user_id=user_id,
                    query=_cursor_fingerprint(),
                    before=hidden_first,
                    after=hidden_last,
                )

            private_first, private_last = await asyncio.to_thread(_save_private_cursors)
            first_id = private_first if hidden_first is not None else first_id
            last_id = private_last if hidden_last is not None else last_id
        page_boundary = reads.page_boundary
        if (
            page_boundary
            and page_boundary["id"] in live_boundary_ids
            and page_boundary["id"] not in visible_ids
        ):
            page_boundary = None
        result = PaginatedList(
            # Preserve FastAPI's SQLAlchemy-prefix label filtering without
            # recursively re-encoding every field of these JSON-ready rows.
            data=[
                item.model_dump(
                    exclude_none=True,
                    exclude={"labels": {key for key in item.labels if key.startswith("_sa")}},
                )
                for item in items
            ],
            first_id=first_id,
            last_id=last_id,
            has_more=page.has_more,
        ).model_dump()
        result["page_boundary"] = page_boundary
        return JSONResponse(content=result)

    def _comments_fingerprints_sync(
        conv_ids: list[str],
    ) -> dict[str, CommentsFingerprint]:
        """
        Batch-fetch comment change fingerprints for the given sessions.

        Shared by the ``GET /v1/sessions`` page builder (inside its read
        burst) and ``WS /v1/sessions/updates`` so both emit the same
        ``comments_count`` / ``comments_updated_at`` values and the
        stream's diff fires when a comment is added, edited, addressed,
        or deleted.

        :param conv_ids: Session ids to summarize,
            e.g. ``["conv_abc123"]``.
        :returns: Map from session id to its
            :class:`CommentsFingerprint`; empty when no comment store
            is wired. Sessions without comments are absent.
        """
        if comment_store is None or not conv_ids:
            return {}
        return comment_store.get_comments_fingerprints(conv_ids)

    pull_request_store = server_prs.open_store(conversation_store)

    def _pull_request_summaries_sync(conv_ids: list[str]) -> dict[str, SessionSummary]:
        """
        Read each session's linked pull request summary in one query.

        Safe inside :func:`shared_read_scope`: a failed read rolls the shared
        session back so the enclosing burst's later reads still run.

        :param conv_ids: Session ids to summarize, e.g. ``["conv_abc123"]``.
        :returns: Raw store summaries; empty without PR storage or on failure.
        """
        if pull_request_store is None or not conv_ids:
            return {}
        try:
            return pull_request_store.summaries(conv_ids)
        except Exception:  # The list must load even if PR storage fails.
            rollback_shared_reads()
            _logger.warning("Could not load session pull requests", exc_info=True)
            return {}

    def _refresh_pull_requests(
        summaries: dict[str, SessionSummary],
        conversations: Sequence[Conversation],
    ) -> None:
        """Request refreshes of stale PR summaries.

        A refresh only reads from the session's runner or host, so one is
        requested only when this replica holds that tunnel. Otherwise the
        refresh would read the session and return, once per listed row.

        :param summaries: Output of :func:`_pull_request_summaries_sync`.
        :param conversations: The sessions the summaries describe.
        """
        now = time.time()
        if pull_request_refresher is not None:
            for conv in conversations:
                summary = summaries.get(conv.id)
                if (
                    summary is not None
                    and server_prs.needs_refresh(summary, now=now)
                    and tunnel_is_local(conv, host_registry)
                ):
                    pull_request_refresher.request(conv.id)

    # ── WS /sessions/updates ────────────────────────────────────

    async def _fetch_watched_items(
        watched: list[str],
        user_id: str | None,
        connection: HTTPConnection | None = None,
    ) -> list[dict[str, Any]]:
        """
        Build current list-item payloads for the watched ids.

        Reads exactly the same sources as ``GET /v1/sessions`` (the
        relay-fed status cache plus the conversation store) and enforces
        per-session read access: ids the user cannot access, that don't
        exist, or that aren't sessions (no ``agent_id``) are silently
        omitted. This is the pull the session-updates stream diffs each
        interval — it is a drop-in for the client's former list poll, not
        a new event source, so it carries no new cross-replica semantics.

        When ``liveness_lookup`` is wired, each payload also carries
        ``runner_online`` and ``host_online`` (the same values
        ``GET /health`` and ``GET /v1/sessions`` return), so the client
        can drop its per-session ``/health`` poll for watched sessions.

        :param watched: Conversation ids the client is currently
            displaying, e.g. ``["conv_abc", "conv_def"]``. Already
            deduplicated and length-capped by the caller.
        :param user_id: The authenticated requesting user, or ``None``
            when permissions are disabled, e.g. ``"alice@example.com"``.
        :param connection: The stream's connection. It limits an agent's watched
            sessions the same way as its session list.
        :returns: One JSON-ready dict per accessible, existing watched
            session, in no particular order.
        """
        if not watched:
            return []

        def _read_watched() -> tuple[
            list[Conversation],
            dict[str, list[SessionPermission]],
            bool,
            dict[str, int],
            dict[str, SessionFamily],
            _WatchedRowReads | None,
        ]:
            # Keep the serial store reads on one thread and one checkout per engine.
            with shared_read_scope():
                if permission_store is not None:
                    perms_by_conv = permission_store.list_for_sessions(watched)
                    user_is_admin = (
                        permission_store.is_admin(user_id) if user_id is not None else False
                    )
                else:
                    perms_by_conv = {}
                    user_is_admin = False
                by_id = conversation_store.get_conversations(watched)
                convs = [
                    conv
                    for cid in watched
                    if (conv := by_id.get(cid)) is not None and conv.agent_id is not None
                ]
                _, project_levels = (
                    _project_acl_levels(
                        user_id,
                        convs,
                        perms_by_conv,
                        user_is_admin,
                        permission_store,
                        conversation_store,
                        follow_project_acl=user_id is not None
                        and factory_session_policy_enabled_for(user_id),
                    )
                    if permission_store is not None
                    else (set(), {})
                )
                if permission_store is not None:
                    convs = [
                        conv
                        for conv in convs
                        if conv.id in project_levels
                        or _permission_level_from_grants(
                            user_id, perms_by_conv.get(conv.id, []), user_is_admin
                        )
                        is not None
                    ]
                if connection is not None and agent_scope_enabled(connection):
                    hidden = connection.app.state.agent_session_scope.hidden_ids(connection, convs)
                    convs = [conv for conv in convs if conv.id not in hidden]
                from omnigent.server.session_families import project_families

                convs, family_info = (
                    project_families(conversation_store, permission_store, convs, user_id)
                    if convs
                    else ([], {})
                )
                if not convs:
                    return convs, perms_by_conv, user_is_admin, project_levels, family_info, None
                # Reuse the scoped connections for per-row enrichment.
                conv_ids = [c.id for c in convs]
                rows = _WatchedRowReads(
                    agents_by_id=_session_agents(convs),
                    child_ids_by_parent=conversation_store.list_child_conversation_ids_by_parent(
                        conv_ids
                    ),
                    comments_fingerprints=_comments_fingerprints_sync(conv_ids),
                    pull_request_summaries=_pull_request_summaries_sync(conv_ids),
                )
                return convs, perms_by_conv, user_is_admin, project_levels, family_info, rows

        (
            convs,
            perms_by_conv,
            user_is_admin,
            project_levels,
            family_info,
            rows,
        ) = await asyncio.to_thread(_read_watched)
        if not convs or rows is None:
            return []
        # Harness resolution may load agent bundles, so it runs after the scope closes.
        agent_names_by_id, harnesses_by_id = await asyncio.to_thread(
            _session_agent_metadata, convs, rows.agents_by_id
        )
        child_ids_by_parent = rows.child_ids_by_parent
        comments_fingerprints = rows.comments_fingerprints
        _refresh_pull_requests(rows.pull_request_summaries, convs)
        conv_ids = [c.id for c in convs]
        pending_counts, pending_revisions = pending_elicitations.counts_and_revisions_for(conv_ids)
        items = [
            _build_session_list_item(
                conv,
                agent_names_by_id=agent_names_by_id,
                harness=harnesses_by_id.get(conv.id),
                grants=perms_by_conv.get(conv.id, []),
                user_id=user_id,
                user_is_admin=user_is_admin,
                permissions_enabled=permission_store is not None,
                project_level=project_levels.get(conv.id),
                pending_count=pending_counts.get(conv.id, 0),
                pending_revision=pending_revisions.get(conv.id, 0),
                child_session_ids=child_ids_by_parent[conv.id],
                comments_fingerprint=comments_fingerprints.get(conv.id),
                pull_requests=rows.pull_request_summaries.get(conv.id),
            )
            for conv in convs
        ]
        for item in items:
            item.family = family_info.get(item.id)
            if item.family and item.family.pinned and item.family.representative_id == item.id:
                item.labels[PINNED_LABEL_KEY] = item.family.pinned_at or "1"
        await _apply_liveness_to_items(items, liveness_lookup)
        # Full-row dumps (every field, nulls included) — NOT exclude_none. The
        # stream is a diff source: the client overlays these onto its cached
        # rows, so a field that cleared to null must arrive as an explicit null
        # (an absent key would leave the stale value in the cache). The client
        # converts null → undefined on apply, so a cleared field lands in the
        # same shape GET /v1/sessions produces (absent), and the
        # ``permission_level === null`` full-access sentinel in the web sidebar
        # is never tripped by a streamed null. The GET list endpoint keeps
        # exclude_none — it replaces whole pages, so it has nothing to clear.
        #
        # search_snippet is excluded: it is search-only (populated just by
        # GET /v1/sessions?search_query=), so this no-query path always has it
        # None. Dumping it as an explicit null would overwrite a snippet the
        # search response put in the client cache, making the palette's match
        # preview flicker away on the next stream tick. Omitting the key leaves
        # the cached snippet untouched.
        return [item.model_dump(exclude={"search_snippet"}) for item in items]

    @router.websocket("/sessions/updates")
    async def session_updates(websocket: WebSocket) -> None:
        """
        Push session-list changes for a client-supplied watch-set.

        Replaces the web app's 4 s HTTP poll of ``GET /v1/sessions``
        with one persistent connection. Protocol (JSON text frames):

        - **client → server**:
          ``{"type": "watch", "session_ids": [...]}`` — the ids the
          client is currently displaying. Sent on connect and re-sent
          whenever the visible set changes (scroll / filter /
          pagination); it fully replaces the prior watch-set. Unknown
          message shapes are ignored for forward compatibility.
        - **server → client**:
          ``{"type": "snapshot", "items": [SessionListItem, ...]}`` once
          per ``watch`` (full state for the new set), then
          ``{"type": "changed", "items": [...]}`` /
          ``{"type": "removed", "ids": [...]}`` deltas as watched
          sessions change, ``{"type": "access_changed", "ids": [...]}``
          when a watched session is newly shared with the user (its row
          may be unchanged, so list membership must be re-read), and
          ``{"type": "heartbeat"}`` when idle.

        Watched-row freshness is pull-based — each interval the server
        re-reads the watched ids (the same read ``GET /v1/sessions`` does)
        and emits only what changed. *Discovery* of sessions the client
        isn't watching yet (created / forked / shared elsewhere) is instead
        push-based: a ``session_added`` event on this user's
        :mod:`user_session_stream` channel makes the server push the new
        session as a ``changed`` frame, which the client reconciles into the
        sidebar. Together these mean an idle list makes zero HTTP polls yet a
        new session still appears within a tick of being created.

        :param websocket: The incoming FastAPI :class:`WebSocket`.
        """
        user_id = auth_provider.get_user_id(websocket) if auth_provider is not None else None
        # When permissions are enabled, an unauthenticated socket can see
        # nothing useful and must not be allowed to probe ids; reject the
        # handshake (mirrors the terminal-attach authorization gate).
        if permission_store is not None and user_id is None:
            raise WebSocketException(
                code=status.WS_1008_POLICY_VIOLATION,
                reason="authentication required",
            )
        # WebSockets bypass the HTTP middleware that attributes debug-log rows
        # to the request's user; this handler task is per-connection, so the
        # binding cannot leak across sockets.
        set_current_user_id(user_id)
        await websocket.accept()
        _logger.info(
            "session-updates stream connected",
            extra=debug_event("session_updates", phase="connected"),
        )

        watched: list[str] = []
        # Last SessionListItem dump sent per id, used to diff. Keyed only
        # by currently-watched ids; pruned when the watch-set narrows.
        last_sent: dict[str, dict[str, Any]] = {}
        last_send_monotonic = time.monotonic()
        # Serializes the read-diff-send-update critical section between the
        # reader (snapshot on watch) and the ticker (interval deltas) so
        # they never interleave updates to ``last_sent``.
        emit_lock = asyncio.Lock()

        async def _send(frame: dict[str, Any]) -> None:
            """
            Serialize and send one frame, stamping the last-send time so
            the heartbeat timer measures idleness from the last real send.

            :param frame: The outgoing frame, e.g.
                ``{"type": "changed", "items": [...]}``. Sent as JSON text.
            """
            nonlocal last_send_monotonic
            # Stamp the active trace context into the frame so a client
            # with browser-side propagation can correlate sidebar updates
            # to the trace that produced them. No-op when no span is
            # active (idle heartbeats/snapshots), keeping the frame
            # wire-identical in the common case.
            from omnigent.runtime import telemetry

            telemetry.record_message_payload(frame)
            telemetry.inject_trace_context(frame)
            await websocket.send_text(json.dumps(frame))
            last_send_monotonic = time.monotonic()

        from omnigent.server.session_updates_extensions import SessionUpdatesExtension

        extension_factory = getattr(websocket.app.state, "session_updates_extension", None)
        extension: SessionUpdatesExtension | None = None
        extension_ready = asyncio.Event()

        async def _emit_extension(*, snapshot: bool = False) -> None:
            if extension is None:
                return
            try:
                async with contextlib.aclosing(extension.frames(snapshot=snapshot)) as frames:
                    async for frame in frames:
                        await _send(frame)
            except WebSocketDisconnect:
                raise
            except Exception:
                _logger.warning("session-updates extension read failed; retrying", exc_info=True)

        async def _extension_wakes() -> None:
            await extension_ready.wait()
            assert extension is not None
            while True:
                try:
                    await extension.wait()
                    async with emit_lock:
                        await _emit_extension()
                except WebSocketDisconnect:
                    raise
                except Exception:
                    _logger.warning(
                        "session-updates extension wake failed; retrying", exc_info=True
                    )
                    await asyncio.sleep(1)

        async def _emit_snapshot() -> None:
            """Send a full snapshot for the current watch-set and reset the
            diff baseline to it."""
            items = await _fetch_watched_items(watched, user_id, websocket)
            dumps = {item["id"]: item for item in items}
            last_sent.clear()
            last_sent.update(dumps)
            await _send({"type": "snapshot", "items": list(dumps.values())})

        async def _emit_deltas() -> None:
            """Diff the watched ids against the last frame and send only the
            changes; emit a heartbeat when nothing changed but the link has
            been idle."""
            nonlocal last_send_monotonic
            if watched:
                items = await _fetch_watched_items(watched, user_id, websocket)
                current = {item["id"]: item for item in items}
                changed = [dump for cid, dump in current.items() if last_sent.get(cid) != dump]
                # Removed = a still-watched id that no longer resolves (lost
                # access or deleted). De-watched ids are pruned silently
                # below, not reported as removed.
                removed = [cid for cid in watched if cid not in current and cid in last_sent]
                last_sent.clear()
                last_sent.update(current)
                if changed:
                    await _send({"type": "changed", "items": changed})
                if removed:
                    await _send({"type": "removed", "ids": removed})
            from omnigent.server.routes import sessions as _sf

            if time.monotonic() - last_send_monotonic >= _sf._SESSION_UPDATES_HEARTBEAT_INTERVAL_S:
                await _send({"type": "heartbeat"})

        async def _reader() -> None:
            """Apply incoming watch-set updates and snapshot each one."""
            nonlocal watched, extension
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict) or msg.get("type") != "watch":
                    # Forward-compatible: ignore frames we don't understand.
                    continue
                ids = msg.get("session_ids")
                if not isinstance(ids, list):
                    continue
                # Dedupe preserving order, keep only strings. Dedupe fully
                # first, then cap — so the truncation count below is the real
                # number of distinct ids dropped, not skewed by duplicates that
                # happen to sit past the cap.
                deduped: list[str] = []
                unique: set[str] = set()
                for cid in ids:
                    if isinstance(cid, str) and cid not in unique:
                        unique.add(cid)
                        deduped.append(cid)
                from omnigent.server.routes import sessions as _sf

                if len(deduped) > _sf._SESSION_UPDATES_MAX_WATCHED:
                    # Ids past the cap get no push updates and are never reported
                    # "removed" (they aren't watched). The client's low-rate list
                    # reconciliation still covers them, but log the silent drop so
                    # an oversized watch-set is diagnosable rather than invisible.
                    _logger.warning(
                        "session-updates watch-set truncated to %d of %d distinct ids "
                        "for user %r; ids beyond the cap rely on list-poll reconciliation",
                        _sf._SESSION_UPDATES_MAX_WATCHED,
                        len(deduped),
                        user_id,
                    )
                    deduped = deduped[: _sf._SESSION_UPDATES_MAX_WATCHED]
                # The watched set after capping — used to prune baselines for ids
                # the client no longer watches (including any just truncated).
                watched_set = set(deduped)
                # Handle the watch under a span parented on any trace
                # context the browser stamped into the frame, so the
                # snapshot read (and its DB spans) nest under the
                # client-originated trace.
                from omnigent.runtime import telemetry

                with telemetry.consume_frame_span("session_updates.watch", msg):
                    async with emit_lock:
                        watched = deduped
                        # Drop baselines for ids no longer watched so they
                        # can't surface as spurious "removed" later.
                        for stale in [cid for cid in last_sent if cid not in watched_set]:
                            del last_sent[stale]
                        await _emit_snapshot()
                        if extension is None and extension_factory is not None:
                            try:
                                extension = extension_factory(websocket, user_id, msg)
                                if extension is not None:
                                    extension_ready.set()
                            except Exception:
                                _logger.warning(
                                    "session-updates extension unavailable", exc_info=True
                                )
                        if extension is not None and extension.watch(msg):
                            await _emit_extension(snapshot=True)

        async def _ticker() -> None:
            """Emit deltas / heartbeats each rescan interval.

            A rescan slower than the heartbeat interval also wakes when an idle
            stream's heartbeat falls due before it, a heartbeat interval after the
            last frame, and sends that heartbeat without reading any session, so a
            client's liveness check doesn't drop the socket.
            """
            from omnigent.server.routes import sessions as _sf

            while True:
                wait_s = _session_updates_rescan_interval_s(websocket.app.state)
                heartbeat_s = _sf._SESSION_UPDATES_HEARTBEAT_INTERVAL_S
                if wait_s > heartbeat_s:
                    rescan_at = time.monotonic() + wait_s
                    while last_send_monotonic + heartbeat_s < rescan_at:
                        await asyncio.sleep(
                            max(last_send_monotonic + heartbeat_s - time.monotonic(), 0)
                        )
                        async with emit_lock:
                            if time.monotonic() - last_send_monotonic >= heartbeat_s:
                                await _send({"type": "heartbeat"})
                    wait_s = max(rescan_at - time.monotonic(), 0)
                await asyncio.sleep(wait_s)
                async with emit_lock:
                    try:
                        await _emit_deltas()
                    except WebSocketDisconnect:
                        # The client went away mid-send — the normal terminal
                        # condition. Propagate so the stream tears down and the
                        # reader/ticker pair is cancelled.
                        raise
                    except Exception:
                        # A transient store/DB read failure must not kill a live
                        # stream and force every watcher to reconnect +
                        # re-snapshot. Log it and try again next interval; the
                        # diff is recomputed from scratch each tick, so a skipped
                        # tick costs at most one delayed delta. (CancelledError
                        # is not an Exception subclass, so cancellation still
                        # propagates.)
                        _logger.warning(
                            "session-updates delta tick failed; retrying next interval",
                            exc_info=True,
                        )
                    await _emit_extension()

        async def _discovery() -> None:
            """Push sessions newly made accessible to this user — created,
            forked, or shared from elsewhere — so they enter the sidebar
            without a list poll.

            Such ids are NOT in the client's watch-set (the client doesn't
            know about them yet), so the per-interval diff can't surface them.
            This reacts to the create/grant event instead: it fetches the one
            announced id (access-checked, same as the watch path) and pushes
            it. The client reconciles the unknown id into its cache, then
            re-sends its watch-set including it, after which it is tracked
            like any normal watched row. Idle users with no new sessions
            receive nothing — so the zero-traffic property holds."""
            async for evt in user_session_stream.subscribe(_discovery_key(user_id)):
                if not isinstance(evt, dict):
                    continue
                evt_type = evt.get("type")
                if evt_type == "session_added":
                    sid = evt.get("session_id")
                    if not isinstance(sid, str):
                        continue
                    async with emit_lock:
                        try:
                            items = await _fetch_watched_items([sid], user_id, websocket)
                            if items and sid in watched:
                                # The interval diff covers the row, but a grant
                                # that leaves the row unchanged (e.g. a direct
                                # read share of a session already readable by
                                # link) emits no delta. Tell the client its access
                                # changed so it re-reads list membership.
                                await _send({"type": "access_changed", "ids": [sid]})
                            elif items:
                                await _send({"type": "changed", "items": items})
                        except WebSocketDisconnect:
                            # Client gone mid-send — propagate to tear the stream down.
                            raise
                        except Exception:
                            # A transient read/send failure for one announcement
                            # must not drop the whole stream; the session is still
                            # discoverable on the client's next list reconcile.
                            _logger.warning(
                                "session-updates discovery push failed for %r; "
                                "falling back to list reconcile",
                                sid,
                                exc_info=True,
                            )
                elif evt_type == "hosts_changed":
                    async with emit_lock:
                        try:
                            await _send({"type": "hosts_changed"})
                        except WebSocketDisconnect:
                            raise
                        except Exception:
                            _logger.warning(
                                "hosts-changed push failed; client will rely on fallback poll",
                                exc_info=True,
                            )
                elif evt_type == "projects_changed":
                    async with emit_lock:
                        try:
                            await _send({"type": "projects_changed"})
                        except WebSocketDisconnect:
                            raise
                        except Exception:
                            _logger.warning(
                                "projects-changed push failed; client converges on next load",
                                exc_info=True,
                            )

        reader_task = asyncio.create_task(_reader(), name="session-updates-reader")
        ticker_task = asyncio.create_task(_ticker(), name="session-updates-ticker")
        discovery_task = asyncio.create_task(_discovery(), name="session-updates-discovery")
        extension_task = asyncio.create_task(_extension_wakes(), name="session-updates-extension")
        tasks = {reader_task, ticker_task, discovery_task, extension_task}
        try:
            done, pending = await asyncio.wait(
                tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            for task in done:
                exc = task.exception()
                # A client disconnect is the normal terminal condition; any
                # other exception is a real bug worth surfacing in logs.
                if exc is not None and not isinstance(exc, WebSocketDisconnect):
                    _logger.warning(
                        "session-updates stream task crashed: %r",
                        exc,
                        extra=debug_event("session_updates", phase="error"),
                    )
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if extension is not None:
                extension.close()
            _logger.info(
                "session-updates stream disconnected",
                extra=debug_event("session_updates", phase="disconnected"),
            )
            # A close to a client that already left has no receiver. When the
            # client drops before uvicorn's legacy websockets protocol finishes
            # its handshake, close() raises AttributeError on the missing
            # transfer_data_task; that is teardown noise, not a failed stream.
            if (
                websocket.client_state != WebSocketState.DISCONNECTED
                and websocket.application_state != WebSocketState.DISCONNECTED
            ):
                with contextlib.suppress(RuntimeError, AttributeError):
                    await websocket.close()

    # ── Codex-native goal controls ───────────────────────────────

    from omnigent.server.routes.codex.sessions import register_codex_session_routes

    register_codex_session_routes(
        router,
        conversation_store=conversation_store,
        runner_router=runner_router,
        auth_provider=auth_provider,
        permission_store=permission_store,
        runner_exit_reports=runner_exit_reports,
    )

    # ── PATCH /sessions/{session_id} ────────────────────────────

    @router.post(
        "/sessions/{session_id}/agent-title",
        response_model=AutomaticSessionRenameResponse,
    )
    async def rename_session_from_agent(
        request: Request,
        session_id: str,
        body: AutomaticSessionRenameRequest,
    ) -> AutomaticSessionRenameResponse:
        """Apply title requirements to an agent proposal before a guarded rename."""
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        if conv.parent_conversation_id is not None:
            return AutomaticSessionRenameResponse(renamed=False, reason="not_top_level")

        title = " ".join(body.title.split())
        if "\n" in body.title or "\r" in body.title or len(title) < 2:
            raise OmnigentError(
                "title must be a single non-empty line",
                code=ErrorCode.INVALID_INPUT,
            )
        if background_title_coordinator is not None:
            title = await background_title_coordinator.format_agent_title(
                BackgroundTitleRequest(
                    session_id=session_id,
                    prompt=title,
                    agent_id=conv.agent_id,
                    harness_override=conv.harness_override,
                    model_override=conv.model_override,
                    sub_agent_name=conv.sub_agent_name,
                )
            )
            if title is None:
                return AutomaticSessionRenameResponse(renamed=False, reason="generation_failed")
        updated = await asyncio.to_thread(
            conversation_store.rename_conversation_if_title_matches,
            session_id,
            conv.title or "",
            title,
        )
        if updated is None:
            return AutomaticSessionRenameResponse(renamed=False, reason="title_changed")
        session_triggers.notify("session.renamed", session_id, conversation=updated)
        return AutomaticSessionRenameResponse(renamed=True, title=updated.title)

    @router.post(
        "/sessions/{session_id}/auto-title",
        response_model=AutomaticSessionRenameResponse,
    )
    async def automatically_rename_session(
        request: Request,
        session_id: str,
        body: AutomaticSessionRenameRequest,
    ) -> AutomaticSessionRenameResponse:
        """Replace the deterministic first-message title when still current."""
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id,
            session_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
        )
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)
        if conv.parent_conversation_id is not None:
            return AutomaticSessionRenameResponse(renamed=False, reason="not_top_level")

        title = " ".join(body.title.split())
        if "\n" in body.title or "\r" in body.title or len(title) < 2:
            raise OmnigentError(
                "title must be a single non-empty line",
                code=ErrorCode.INVALID_INPUT,
            )

        page = await asyncio.to_thread(
            conversation_store.list_items,
            session_id,
            100,
            None,
            None,
            "asc",
            None,
        )
        seed_title: str | None = None
        for item in page.data:
            seed_title = synthesize_conversation_title(_title_content_from_item(item))
            if seed_title is not None:
                break
        if seed_title is None:
            return AutomaticSessionRenameResponse(renamed=False, reason="no_seed")
        if conv.title != seed_title:
            return AutomaticSessionRenameResponse(renamed=False, reason="title_changed")
        # A run's workflow name isn't a seed, even when its first message reads the same.
        if await asyncio.to_thread(
            titled_for_workflow_run, conversation_store, session_id, conv.title
        ):
            return AutomaticSessionRenameResponse(renamed=False, reason="title_changed")
        updated = await asyncio.to_thread(
            conversation_store.rename_conversation_if_title_matches,
            session_id,
            seed_title,
            title,
        )
        if updated is None:
            return AutomaticSessionRenameResponse(renamed=False, reason="title_changed")
        session_triggers.notify("session.renamed", session_id, conversation=updated)
        return AutomaticSessionRenameResponse(renamed=True, title=updated.title)

    @router.post(
        "/sessions/{session_id}/model-override/reset",
        response_model=ResetSessionModelOverrideResponse,
    )
    async def reset_session_model_override(
        request: Request,
        session_id: str,
        body: ResetSessionModelOverrideRequest,
    ) -> ResetSessionModelOverrideResponse:
        """Retire a rejected pick after fallback without replacing a newer selection."""
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None or conv.agent_id is None:
            raise _session_not_found()
        try:
            validate_model_override(body.expected_model_override)
        except ValueError as exc:
            raise OmnigentError(
                f"invalid expected_model_override: {exc}", code=ErrorCode.INVALID_INPUT
            ) from exc
        # The terminal already launched its fallback. This only retires metadata;
        # forwarding another model change could undo a concurrent live selection.
        reset = await asyncio.to_thread(
            conversation_store.clear_model_override_if_matches,
            session_id,
            body.expected_model_override,
        )
        return ResetSessionModelOverrideResponse(reset=reset)

    @router.patch(
        "/sessions/{session_id}",
        response_model=None,
        responses={200: {"model": SessionResponse}},
    )
    async def update_session(
        request: Request,
        session_id: str,
        body: UpdateSessionRequest,
        include_usage: bool = Query(default=True),
    ) -> SessionResponse:
        """
        Update a session's mutable fields. When ``runner_id`` is
        provided, this is the mutable affinity primitive for the Alpha
        runner-state pivot: create-bind, resume-bind, and recover-bind
        all send the currently registered runner id, and the server
        atomically replaces ``conversations.runner_id`` with that
        value using last-write-wins semantics. Title, labels, and
        reasoning-effort updates remain supported for existing
        sessions clients.

        :param request: The incoming FastAPI request (for auth).
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param body: The validated :class:`UpdateSessionRequest`.
        :param include_usage: When ``False``, skip usage aggregation in the
            response. Metadata writes during native launch do not need it.
        :returns: The updated :class:`SessionResponse` snapshot, with
            ``items`` always empty — PATCH callers use only scalar
            fields, and transcripts are served by
            ``GET /sessions/{id}/items``.
        :raises OmnigentError: 400 if the runner is not
            registered; 404 if no session exists.
        """
        with activity_log(
            "session.updated",
            session_id=session_id,
            http_status=200,
            request=request,
            body=body,
        ) as activity:
            # A live effort/model change must read the settings its predecessor confirmed
            # or restored; otherwise a refusal can restore a value Codex never applied.
            if not body.silent and {"reasoning_effort", "model_override"} & body.model_fields_set:
                live_change = _live_settings_change(session_id)
                async with live_change.lock:
                    activity.result = await _update_session(
                        request, session_id, body, include_usage, live_change, activity=activity
                    )
            else:
                activity.result = await _update_session(
                    request, session_id, body, include_usage, activity=activity
                )
        return activity.result

    async def _set_session_archived(
        request: Request,
        session_id: str,
        archived: bool,
        *,
        delete_worktree: bool = False,
        expected_runner: Conversation | None = None,
        expected_identity: tuple[str, str] | None = None,
        stopped_by: str | None = None,
        withdraw_startup: bool = False,
    ) -> bool:
        """Persist archive state and schedule teardown only after a successful write."""
        if expected_runner is not None:
            archive_options: dict[str, Any] = (
                {"expected_identity": expected_identity, "stopped_by": stopped_by}
                if expected_identity is not None
                else {}
            )
            if withdraw_startup:
                archive_options["withdraw_startup"] = True
            updated = await asyncio.to_thread(
                conversation_store.archive_conversation_if_runner,
                session_id,
                expected_runner=expected_runner,
                **archive_options,
            )
            if updated is None:
                return False
        else:
            updated = await asyncio.to_thread(
                conversation_store.update_conversation, session_id, archived=archived
            )
        # Archiving hides the session from the default view (and its unread
        # dot), so drop its per-user read-state to bound in-memory growth.
        # Only on archive→true; unarchiving leaves it pruned (reads as seen).
        if archived is True:
            from omnigent.server.startup_inputs import forget_factory_idle

            forget_factory_idle(normalize_uuid(session_id) or session_id)
            _prune_session_read_state(session_id)
            # Stop asynchronously after the archive commits and Undo grace elapses.
            # The deferred archived-flag check keeps an undone session's runner alive.
            # A session that archives itself is still mid-turn, so its teardown also
            # waits for that turn to end. The canonical id keys the pending stop and
            # the store and status reads, whatever spelling the path used.
            lifecycle_id = normalize_uuid(session_id) or session_id
            _spawn_archive_stop(
                lifecycle_id,
                conversation_store,
                runner_router,
                getattr(request.app.state, "host_registry", None),
                delete_worktree=delete_worktree,
                host_store=getattr(request.app.state, "host_store", None),
                sandbox_config=getattr(request.app.state, "sandbox_config", None),
                host_session_recoverer=getattr(request.app.state, "host_session_recoverer", None),
                after_turn=normalize_uuid(request.headers.get(ORCHESTRATION_SOURCE_HEADER))
                == lifecycle_id,
            )
        elif archived is False:
            # Cancel local teardown immediately; the deferred flag check handles
            # Undo arriving on another replica.
            _cancel_pending_archive_stop(normalize_uuid(session_id) or session_id)

        return True

    async def archive_session_for_person(
        request: Request,
        user_id: str,
        session_id: str,
        *,
        expected_runner: Conversation | None = None,
        expected_identity: tuple[str, str] | None = None,
        stopped_by: str | None = None,
        withdraw_startup: bool = False,
    ) -> bool:
        """Archive a session for a verified owner through the normal lifecycle path."""
        await _require_access(
            user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
        )
        await _require_archive_teardown_replica(request, session_id, conversation_store)
        if not await _set_session_archived(
            request,
            session_id,
            True,
            expected_runner=expected_runner,
            expected_identity=expected_identity,
            stopped_by=stopped_by,
            withdraw_startup=withdraw_startup,
        ):
            return False
        await asyncio.to_thread(
            conversation_store.delete_label, session_id, pinned_label_key(user_id)
        )
        session_triggers.notify("session.archived", session_id)
        return True

    if register_session_archive is not None:
        register_session_archive(archive_session_for_person)

    async def _repair_missing_history(
        request: Request, session_id: str, body: UpdateSessionRequest, user_id: str | None
    ) -> SessionResponse | None:
        """Repair only an owner's stopped, missing-history Factory session family."""
        factory = getattr(request.app.state, "factory", None)
        if (
            body.model_fields_set - {"labels"} != {"archived", "project_id"}
            or body.archived is not True
            or body.project_id != ""
            or factory is None
            or not factory.may_be_enabled()
            or not factory.enabled_for(user_id)
            or permission_store is None
            or project_store is None
        ):
            return None
        if user_id is None:
            return None
        level = await _get_permission_level(user_id, session_id, permission_store)
        if level is None:
            return None
        if await asyncio.to_thread(conversation_store.get_conversation, session_id) is not None:
            return None

        def refuse(code: str) -> NoReturn:
            raise OmnigentError(f"Session repair refused: {code}", code=ErrorCode.CONFLICT)

        if is_agent_connection(request):
            refuse("person_required")
        if not level_satisfies(level, LEVEL_OWNER):
            refuse("session_not_owner")
        members = await asyncio.to_thread(
            conversation_store.get_session_repair_members, session_id
        )
        canonical_id = normalize_uuid(session_id) or session_id
        source = next((member for member in members if member.id == canonical_id), None)
        if source is None or source.project_id is None:
            return None
        project = await asyncio.to_thread(project_store.get, source.project_id, user_id=user_id)
        if project is None:
            refuse("project_not_owner")
        if not project_requires_session_cleanup(project, factory):
            return None
        for member in members:
            member_level = await _get_permission_level(user_id, member.id, permission_store)
            if not level_satisfies(member_level, LEVEL_OWNER):
                refuse("session_not_owner")
        if any(member.project_id != source.project_id for member in members):
            refuse("family_spans_projects")
        if source.archived is not None or any(member.archived is False for member in members):
            refuse("family_not_archived")
        labels = dict(body.labels or {})
        _reject_server_reserved_label_seed(labels)
        _reject_reserved_cost_control_label_seed(labels)
        stored = (
            await asyncio.to_thread(conversation_store.get_labels, session_id, tuple(labels))
            if labels
            else {}
        )
        _reject_server_reserved_label_seed(stored)
        await asyncio.to_thread(
            _validate_session_approval_edit,
            None,
            body,
            agent_scoped=False,
            agent_store=agent_store,
            agent_cache=agent_cache,
        )
        labels.pop(PINNED_LABEL_KEY, None)
        labels.pop(pinned_label_key(user_id), None)
        labels.pop(RETIRED_PROJECT_LABEL_KEY, None)
        if MUTED_LABEL_KEY in labels:
            labels[muted_label_key(user_id)] = labels.pop(MUTED_LABEL_KEY)
        host_store = getattr(request.app.state, "host_store", None)
        registry = getattr(request.app.state, "host_registry", None)
        host_ids = {member.host_id for member in members if member.host_id}
        for host_id in host_ids:
            if (
                _deployment_is_sharded()
                and (registry is None or registry.get(host_id) is None)
                and runner_router is not None
                and await asyncio.to_thread(runner_router.host_is_on_another_replica, host_id)
            ):
                if len(host_ids) > 1:
                    refuse("family_spans_replicas")
                raise WrongReplicaError("session host is on another replica", host_id=host_id)
        semaphore = asyncio.Semaphore(4)

        async def verify(member: SessionRepairMember) -> None:
            async with semaphore:
                # The owner permits repair without a stop query when both bindings are empty.
                if not member.runner_id and not member.host_id:
                    return
                if host_store is None:
                    raise SessionStopVerificationError("host_store_unavailable")
                await verify_session_stopped(
                    registry,
                    host_store,
                    member.id,
                    member.runner_id,
                    member.host_id,
                    user_id=user_id,
                )

        results = await asyncio.gather(
            *(verify(member) for member in members), return_exceptions=True
        )
        for result in results:
            if isinstance(result, SessionStopVerificationError):
                refuse(result.code)
            if isinstance(result, BaseException):
                raise result
        if not await asyncio.to_thread(
            conversation_store.repair_missing_session, session_id, members, labels
        ):
            refuse("session_changed")
        return _build_session_response(
            Conversation(
                id=canonical_id,
                root_conversation_id=canonical_id,
                created_at=0,
                updated_at=0,
                agent_id="",
                archived=True,
            ),
            [],
            "idle",
            permission_level=level,
            harness=None,
            viewer_id=user_id,
        )

    async def _update_session(
        request: Request,
        session_id: str,
        body: UpdateSessionRequest,
        include_usage: bool,
        live_change: _LiveSettingsChange | None = None,
        *,
        suppress_recovery_turn: bool = False,
        acting_user_id: str | None = None,
        activity: ActivityLog | None = None,
    ) -> SessionResponse:
        """Apply the PATCH that :func:`update_session` documents."""
        began = live_change.position() if live_change is not None else 0
        user_id = acting_user_id or _get_user_id(request, auth_provider)
        if body.delete_worktree and body.archived is not True:
            raise OmnigentError(
                "delete_worktree is only valid with archived=true",
                code=ErrorCode.INVALID_INPUT,
            )
        # This PATCH gates at the least level the request actually needs, in
        # three tiers matching the if/elif/else below:
        #
        # * READ — a pin-only PATCH. Pinning is a personal, per-viewer
        #   preference (stored as the caller's own ``omnigent.pinned.<user>``
        #   label), not an edit to the session, so anyone who can SEE the
        #   session may pin it — including a read-only collaborator on a session
        #   shared with them. Only when the pinned label is the request's ONLY
        #   mutation.
        # * OWNER — launch arguments and permission mode control host execution.
        #   Archiving/unarchiving and filing into a project are also
        #   owner-only: projects are owner-private (an editor must not move a
        #   session between them), and archive pairs with a client-driven,
        #   owner-gated stop (an editor must not hide/stop a session they can't
        #   issue that stop for). Presence is the signal for project (``""``
        #   unfiles), so gate on model_fields_set, not a non-None value.
        # * MANAGE — exposing the workspace to view-level collaborators
        #   (``share_workspace_files``). It is a sharing decision, so it sits
        #   with the same tier that already controls who is granted access
        #   (grant/revoke, public toggle) — the share dialog is manage-gated.
        #   Presence is the signal (the flag's own True/False is the value).
        # * EDIT — every other field.
        #
        # A higher tier implies the lower ones, so a single check at the
        # resolved (strictest requested) level gates them all with no redundant
        # second permission-store read.
        set_project = "project_id" in body.model_fields_set
        set_nest = "nest_source_id" in body.model_fields_set
        if set_nest and body.model_fields_set != {"nest_source_id"}:
            raise OmnigentError(
                "Move a session separately from other updates", code=ErrorCode.INVALID_INPUT
            )
        # Bound the label input before any per-key check runs: a key count, then the key column.
        if body.labels and len(body.labels) > _MAX_UPDATE_LABEL_KEYS:
            raise OmnigentError(
                f"one update sets at most {_MAX_UPDATE_LABEL_KEYS} labels",
                code=ErrorCode.INVALID_INPUT,
            )
        if body.labels and any(len(key) > LABEL_KEY_MAX_LEN for key in body.labels):
            raise OmnigentError(
                f"label keys are at most {LABEL_KEY_MAX_LEN} characters",
                code=ErrorCode.INVALID_INPUT,
            )
        set_launch_args = (
            body.terminal_launch_args is not None
            or body.permission_mode is not None
            or body.approval_mode is not None
            or any(_label_key_needs_owner(key) for key in (body.labels or {}))
        )
        set_share_workspace = "share_workspace_files" in body.model_fields_set
        # Mute is a per-viewer preference like a pin, so it needs only READ too.
        viewer_preference_only = (
            body.model_fields_set == {"labels"}
            and bool(body.labels)
            and set(body.labels) <= {PINNED_LABEL_KEY, MUTED_LABEL_KEY}
        )
        if viewer_preference_only:
            required_level = LEVEL_READ
        elif body.archived is not None or set_project or set_nest or set_launch_args:
            required_level = LEVEL_OWNER
        elif set_share_workspace:
            required_level = LEVEL_MANAGE
        else:
            required_level = LEVEL_EDIT
        # The access check's read of the session serves every check below: nothing is
        # written before them. The check still reads the caller's grants live.
        try:
            pre_write_conv = await _require_access(
                user_id,
                session_id,
                required_level,
                permission_store,
                conversation_store,
                read_conversation=True,
            )
        except OmnigentError as error:
            if error.code == ErrorCode.NOT_FOUND:
                repaired = await _repair_missing_history(request, session_id, body, user_id)
                if repaired is not None:
                    return repaired
            raise
        if pre_write_conv is None:  # Without permissions the check reads nothing.
            pre_write_conv = await asyncio.to_thread(
                conversation_store.get_conversation, session_id
            )
            if pre_write_conv is None:
                repaired = await _repair_missing_history(request, session_id, body, user_id)
                if repaired is not None:
                    return repaired
        # Bound the launch args before any check scans them.
        try:
            _validate_terminal_launch_args(body.terminal_launch_args)
        except ValueError as exc:
            raise OmnigentError(
                f"invalid terminal_launch_args: {exc}", code=ErrorCode.INVALID_INPUT
            ) from exc
        # The home project controls refusals and approval-asking rewrites of agents' Pi args.
        if set_launch_args:
            agent_scoped = agent_scope_enabled(request)
            skips_approval = await asyncio.to_thread(
                _validate_session_approval_edit,
                pre_write_conv,
                body,
                agent_scoped=agent_scoped,
                agent_store=agent_store,
                agent_cache=agent_cache,
                request=request,
            )
            if (
                agent_scoped
                and skips_approval
                and await asyncio.to_thread(agent_home_factory_active, request)
            ):
                _require_exact_update_permission_modes(body, harness="claude-native")
                raise OmnigentError(
                    "An agent can't switch a session to a mode that skips approval; "
                    "use an approval-asking mode such as ask or default.",
                    code=ErrorCode.INVALID_INPUT,
                )
        # Agent tools refile, rename, pin or archive only from a calling session the
        # caller owns, on its bound runner; sharing that session doesn't block them.
        # Only those tools name a calling session, so other PATCHes are unaffected.
        await asyncio.to_thread(
            require_named_source_private,
            request,
            user_id,
            conversation_store,
            permission_store,
        )
        if body.archived is True:
            await asyncio.to_thread(
                require_archive_outside_source_lineage, request, session_id, conversation_store
            )
        if body.archived is True:
            await _require_archive_spares_source_runner(request, session_id, conversation_store)
            await _require_archive_teardown_replica(
                request, session_id, conversation_store, pre_write_conv
            )
        if body.runner_id is not None and permission_store is not None:
            if not await asyncio.to_thread(
                check_session_access,
                user_id,
                session_id,
                LEVEL_OWNER,
                permission_store,
                conversation_store,
            ):
                raise OmnigentError(
                    f"Only the session owner can attach a runner to session {session_id!r}. "
                    f"To fork this session instead, run: omnigent run --fork {session_id}",
                    code=ErrorCode.FORBIDDEN,
                )
        if body.labels:
            _reject_server_reserved_label_seed(body.labels)
            # Stored spellings use the key column's collation, including MySQL aliases.
            stored_labels = await asyncio.to_thread(
                conversation_store.get_labels, session_id, tuple(body.labels)
            )
            _reject_server_reserved_label_seed(stored_labels)
            # Backstop for stored spellings the fold misses; stored keys are column spellings.
            if (
                permission_store is not None
                and required_level < LEVEL_OWNER
                and any(
                    _fold_label_key(key) in _OWNER_ONLY_PERMISSION_LABEL_KEYS
                    for key in stored_labels
                )
            ):
                raise OmnigentError(
                    f"{user_id!r} needs owner permission on session {session_id!r}",
                    code=ErrorCode.FORBIDDEN,
                )
            # Advisor-owned cost_control.* labels are written only by the
            # session's bound runner; gate them on runner proof BEFORE any
            # store mutation so a rejected request leaves the session untouched.
            _reserved_labels = reserved_cost_control_keys(body.labels)
            if _reserved_labels:
                _conv_for_reserved = pre_write_conv
                _require_cost_control_label_authority(
                    reserved_keys=_reserved_labels,
                    tunnel_token=request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER),
                    bound_runner_id=(
                        _conv_for_reserved.runner_id if _conv_for_reserved is not None else None
                    ),
                    allowed_tunnel_tokens=runner_tunnel_tokens,
                    multi_user=permission_store is not None,
                )
        collaboration_mode_requested = "collaboration_mode" in body.model_fields_set
        requested_codex_collaboration_mode: str | None = None
        conv_for_collaboration_mode: Conversation | None = None
        if collaboration_mode_requested:
            if body.collaboration_mode is None:
                raise OmnigentError(
                    "collaboration_mode must be a non-empty string",
                    code=ErrorCode.INVALID_INPUT,
                )
            if body.collaboration_mode not in _CODEX_NATIVE_COLLABORATION_MODES:
                raise OmnigentError(
                    "collaboration_mode must be one of "
                    f"{sorted(_CODEX_NATIVE_COLLABORATION_MODES)}",
                    code=ErrorCode.INVALID_INPUT,
                )
            conv_for_collaboration_mode = pre_write_conv
            if conv_for_collaboration_mode is None:
                raise _session_not_found()
            if (
                conv_for_collaboration_mode.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
                != _CODEX_NATIVE_WRAPPER_LABEL_VALUE
            ):
                raise OmnigentError(
                    "collaboration_mode is only supported for codex-native sessions",
                    code=ErrorCode.INVALID_INPUT,
                )
            requested_codex_collaboration_mode = body.collaboration_mode
        permission_mode_requested = "permission_mode" in body.model_fields_set
        requested_permission_mode: str | None = None
        if permission_mode_requested:
            if body.permission_mode is None:
                raise OmnigentError(
                    "permission_mode must be a non-empty string",
                    code=ErrorCode.INVALID_INPUT,
                )
            conv_for_permission_mode = pre_write_conv
            if conv_for_permission_mode is None:
                raise _session_not_found()
            # The mode lives in the harness's own TUI, so both the eligible wrapper
            # and the vocabulary are per harness — Devin's rungs are not Claude's,
            # and validating one against the other would reject a valid switch.
            wrapper_for_permission_mode = conv_for_permission_mode.labels.get(
                _CLAUDE_NATIVE_WRAPPER_LABEL_KEY
            )
            if wrapper_for_permission_mode == _CLAUDE_NATIVE_WRAPPER_LABEL_VALUE:
                allowed_permission_modes: tuple[str, ...] = tuple(_CLAUDE_NATIVE_PERMISSION_MODES)
            elif wrapper_for_permission_mode == _DEVIN_NATIVE_WRAPPER_LABEL_VALUE:
                from omnigent.harnesses.devin_native.bridge import DEVIN_PERMISSION_MODES

                allowed_permission_modes = DEVIN_PERMISSION_MODES
            else:
                raise OmnigentError(
                    "permission_mode is only supported for claude-native and "
                    "devin-native sessions",
                    code=ErrorCode.INVALID_INPUT,
                )
            if body.permission_mode not in allowed_permission_modes:
                raise OmnigentError(
                    f"permission_mode must be one of {sorted(allowed_permission_modes)}",
                    code=ErrorCode.INVALID_INPUT,
                )
            requested_permission_mode = body.permission_mode
        approval_mode_requested = "approval_mode" in body.model_fields_set
        requested_codex_approval_mode: str | None = None
        if approval_mode_requested:
            if body.approval_mode is None:
                raise OmnigentError(
                    "approval_mode must be a non-empty string",
                    code=ErrorCode.INVALID_INPUT,
                )
            if body.approval_mode not in CODEX_NATIVE_PERMISSION_VALUES:
                raise OmnigentError(
                    f"approval_mode must be one of {sorted(CODEX_NATIVE_PERMISSION_VALUES)}",
                    code=ErrorCode.INVALID_INPUT,
                )
            conv_for_approval_mode = pre_write_conv
            if conv_for_approval_mode is None:
                raise _session_not_found()
            if (
                conv_for_approval_mode.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
                != _CODEX_NATIVE_WRAPPER_LABEL_VALUE
            ):
                raise OmnigentError(
                    "approval_mode is only supported for codex-native sessions",
                    code=ErrorCode.INVALID_INPUT,
                )
            requested_codex_approval_mode = body.approval_mode
        family_pin_value: str | None = None
        if body.family_pinned is not None:
            from omnigent.server.session_orchestration import require_owned_session

            if user_id is None or permission_store is None:
                raise OmnigentError("Family pins require ownership", code=ErrorCode.FORBIDDEN)
            await asyncio.to_thread(
                require_owned_session, session_id, user_id, conversation_store, permission_store
            )
            family_pin_value = str(int(time.time() * 1000)) if body.family_pinned else ""
        labels_to_set = dict(body.labels or {})
        if PINNED_LABEL_KEY in labels_to_set:
            pin_source = pre_write_conv
            owner_grant = (
                await asyncio.to_thread(permission_store.get, user_id, session_id)
                if permission_store is not None and user_id is not None
                else None
            )
            if (
                pin_source is not None
                and pin_source.family_id is not None
                and (
                    permission_store is None
                    or (
                        user_id is not None
                        and owner_grant is not None
                        and owner_grant.level == LEVEL_OWNER
                    )
                )
            ):
                members = await asyncio.to_thread(
                    conversation_store.get_session_family, session_id
                )
                if members and _heads_family(members, session_id):
                    family_pin_value = labels_to_set.pop(PINNED_LABEL_KEY)
                    if not family_pin_value:
                        labels_to_set[pinned_label_key(user_id)] = ""
        # Pins are per-user. The client writes the canonical ``omnigent.pinned``
        # key; rewrite it to the caller's per-user key so one user's pin doesn't
        # pin the session for everyone with access. Empty value (unpin) carries
        # through to the delete-clear loop below under the per-user key.
        if PINNED_LABEL_KEY in labels_to_set:
            labels_to_set[pinned_label_key(user_id)] = labels_to_set.pop(PINNED_LABEL_KEY)
        if MUTED_LABEL_KEY in labels_to_set:
            labels_to_set[muted_label_key(user_id)] = labels_to_set.pop(MUTED_LABEL_KEY)
        if requested_codex_collaboration_mode is not None:
            labels_to_set[_CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY] = (
                requested_codex_collaboration_mode
            )
        effort = body.reasoning_effort
        clear_effort = effort in EFFORT_CLEAR_VALUES
        if effort is not None and not clear_effort:
            try:
                effort = validate_effort(
                    effort,
                    "session metadata",
                    EFFORT_VALUES,
                )
            except ValueError as exc:
                raise OmnigentError(
                    f"invalid reasoning_effort: {exc}",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc

        # Empty / whitespace strings are rejected loud — the only
        # clear path is the explicit ``default | off | reset`` alias.
        model_override = body.model_override
        clear_model = (
            isinstance(model_override, str)
            and model_override.strip().lower() in EFFORT_CLEAR_VALUES
        )
        if model_override is not None and not clear_model:
            # Mirror the create path: the persisted value reaches a native
            # CLI as a ``--model`` argv element and the Codex provider
            # ``config.toml`` as a ``model="..."`` field, so it must pass the
            # conservative model-id charset before it is stored. A bare
            # strip()/non-empty check here let shell-/TOML-shaped values
            # through, enabling host RCE via the Codex ``auth.command``.
            if not isinstance(model_override, str):
                raise OmnigentError(
                    "invalid model_override: must be a non-empty string",
                    code=ErrorCode.INVALID_INPUT,
                )
            try:
                model_override = validate_model_override(model_override)
            except ValueError as exc:
                raise OmnigentError(
                    f"invalid model_override: {exc}",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
        if model_override is not None:
            conv_for_model = pre_write_conv
            if conv_for_model is None:
                raise _session_not_found()
            from omnigent.server.routes.sandbox_inference import (
                configured_snapshot,
                validate_saved_selection,
            )

            if configured_snapshot(conv_for_model.inference_snapshot):
                model_override = await validate_saved_selection(
                    request, conv_for_model, None if clear_model else model_override
                )
                clear_model = False
            else:
                await asyncio.to_thread(
                    _validate_session_model_selection,
                    conv_for_model,
                    None if clear_model else model_override,
                    agent_store,
                )

        # Cost-control switch: ``"off"`` is a real stored value here,
        # so the clear signal is an explicit JSON null (field present,
        # value None) rather than a clear alias; an omitted field
        # leaves the stored value unchanged.
        clear_cost_control = (
            "cost_control_mode_override" in body.model_fields_set
            and body.cost_control_mode_override is None
        )
        cost_control_mode_override = _validated_cost_control_mode_override(
            body.cost_control_mode_override
        )

        # Same presence-is-the-clear-signal rule for the subagent-routing
        # switch: an explicit null returns the session to inheriting its
        # main routing state.
        clear_subagent_routing = (
            "subagent_routing_override" in body.model_fields_set
            and body.subagent_routing_override is None
        )
        subagent_routing_override = _validated_subagent_routing_override(
            body.subagent_routing_override
        )

        # Native-terminal pass-through args: ``None`` leaves them
        # unchanged; a provided list (including ``[]``) replaces the
        # stored value wholesale (resume is last-write-wins, never an
        # append). Bounds are validated here so a malformed list fails
        # loud at the route rather than at the DB.
        try:
            terminal_launch_args = _validate_terminal_launch_args(body.terminal_launch_args)
        except ValueError as exc:
            raise OmnigentError(
                f"invalid terminal_launch_args: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc

        # An explicit launch-args write is the owner's own mode choice. Refresh the
        # remembered launch-only mode from the new args: set when they pin one,
        # cleared when they pin none. Omitted launch args leave it untouched.
        # Pane observations never write this label.
        launch_memory_mode: str | None = None
        if terminal_launch_args is not None:
            launch_memory_mode = _claude_native_owner_mode_from_args(terminal_launch_args) or ""

        conv = pre_write_conv
        if conv is None:
            raise _session_not_found()
        if (
            terminal_launch_args is not None
            and PROJECT_IDENTITY_LABEL_KEY in conv.labels
            and conv.parent_conversation_id is None
        ):
            from omnigent.factory.role_launch import ROLE_PERMISSION_MODE_LABEL_KEY
            from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS

            selected_mode = next(
                (
                    mode
                    for modes in PERMISSION_LAUNCH_ARGS.values()
                    for mode, args in modes.items()
                    if args == terminal_launch_args
                ),
                None,
            )
            if selected_mode is not None:
                labels_to_set[ROLE_PERMISSION_MODE_LABEL_KEY] = selected_mode
        # Compared after the update, to report renames and archive transitions.
        title_before, archived_before = conv.title, conv.archived
        confirmation = request.scope.get("agent_runner_confirmation")
        if confirmation is not None:
            if confirmation != (session_id, conv.runner_id):
                raise OmnigentError(
                    "The session's runner changed. Reload and try again.", code=ErrorCode.CONFLICT
                )
            # A runner confirms inherited placement; it never writes or initializes it.
            access = await _require_access_and_level(
                user_id, session_id, LEVEL_READ, permission_store, conversation_store
            )
            snapshot = await _get_session_snapshot(
                conversation_store,
                session_id,
                access.level,
                agent_store,
                agent_cache,
                conversation=access.conversation,
                liveness_lookup=liveness_lookup,
                include_items=False,
                include_live_status=False,
                include_usage=include_usage,
                runner_exit_reports=runner_exit_reports,
                viewer_id=user_id,
                request=request,
            )
            snapshot.side_chat_allowed = await side_chat_allowed(user_id, session_id)
            return snapshot
        # Last check before the first write, so the validations above reject first.
        role_checked_family = (
            await _refuse_role_project_move(
                request,
                session_id,
                body,
                user_id=user_id,
                conversation_store=conversation_store,
                permission_store=permission_store,
                project_store=project_store,
            )
            if set_project
            else None
        )
        previous_runner_id = conv.runner_id
        previous_runner_binding = conv
        profile_catalog = getattr(request.app.state, "sandbox_profiles", None)
        if body.runner_id is not None:
            add_audit_attrs(
                previous_runner_id=previous_runner_id,
                previous_host_id=conv.host_id,
                requested_runner_id=body.runner_id
                if len(body.runner_id) <= 256
                and body.runner_id.isascii()
                and (body.runner_id == "" or body.runner_id.isprintable())
                else None,
                binding_action="clear" if body.runner_id == "" else "bind",
            )
            from omnigent.server.managed_hosts import is_move_claim, move_claim_is_live

            if move_claim_is_live(conv.runner_id):
                # Only the move releases its claim, so its cleanup can't land on
                # a host that took the session meanwhile.
                raise OmnigentError(
                    "The session is moving to a new sandbox. Try again once the move finishes.",
                    code=ErrorCode.CONFLICT,
                )
            if is_move_claim(conv.runner_id):
                conv = await _recover_lapsed_move(request, conv)
                previous_runner_id = conv.runner_id
                previous_runner_binding = conv
            # Empty string is the clear sentinel (None = leave unchanged);
            # used by /clear and /switch to move the runner between sessions.
            # Each write below requires the runner read above, so a move that
            # claims the session meanwhile keeps its claim.
            if body.runner_id == "":
                try:
                    recoverer = getattr(request.app.state, "host_session_recoverer", None)
                    if recoverer is not None:
                        await asyncio.to_thread(recoverer.stop_recovery, conv, only_pending=True)
                    if profile_catalog is not None:
                        await asyncio.to_thread(
                            profile_catalog.reassign_runner,
                            conv,
                            None,
                            conversation_store=conversation_store,
                            host_store=getattr(request.app.state, "host_store", None),
                            user_id=user_id,
                        )
                    else:
                        await asyncio.to_thread(
                            conversation_store.clear_runner_id, session_id, expected_runner=conv
                        )
                except ConversationNotFoundError as exc:
                    raise _session_not_found() from exc
                except ValueError as exc:
                    raise OmnigentError(
                        "The session's runner changed. Reload and try again.",
                        code=ErrorCode.CONFLICT,
                    ) from exc
                _logger.info(
                    "Session unbound from runner",
                    extra=debug_event(
                        "session_runner_unbound",
                        session_id=session_id,
                        previous_runner_id=previous_runner_id,
                        previous_host_id=conv.host_id,
                    ),
                )
            else:
                from omnigent.server.routes import sessions as _sf

                if (
                    runner_router is not None
                    and conv.host_id is None
                    and conv.kind == "default"
                    and conv.labels.get(SIDE_CHAT_LABEL_KEY) == "1"
                    and not runner_router.runner_is_online(body.runner_id.strip())
                ):
                    host_id = await asyncio.to_thread(
                        routing_host_id,
                        dataclasses.replace(conv, runner_id=body.runner_id.strip()),
                        conversation_store,
                    )
                    if host_id is not None and await asyncio.to_thread(
                        runner_router.host_is_on_another_replica, host_id
                    ):
                        raise WrongReplicaError(
                            "side chat runner is connected to another server replica",
                            host_id=host_id,
                        )
                runner_id = _sf._registered_runner_id(
                    runner_router, body.runner_id, user_id=user_id
                )
                if runner_router is not None:
                    await asyncio.to_thread(
                        runner_router.require_runtime_support,
                        dataclasses.replace(conv, runner_id=runner_id),
                    )
                await _check_session_placement(request, conv, runner_id)
                try:
                    if (
                        conv.family_id is not None
                        and runner_id != conv.runner_id
                        and request.app.state.feature_flags.enabled(Feature.SIBLING_SESSIONS)
                    ):
                        from omnigent.server.session_families import require_sibling_destination

                        runner_hosts = await asyncio.to_thread(
                            conversation_store.get_runner_host_ids, runner_id
                        )
                        await asyncio.to_thread(
                            require_sibling_destination,
                            request,
                            conv.host_id,
                            host_id=runner_hosts[0] if len(runner_hosts) == 1 else None,
                            host_type="external",
                        )
                    recoverer = getattr(request.app.state, "host_session_recoverer", None)
                    if recoverer is not None and runner_id != conv.runner_id:
                        await asyncio.to_thread(recoverer.stop_recovery, conv, only_pending=True)
                    handled = profile_catalog is not None and await asyncio.to_thread(
                        profile_catalog.reassign_runner,
                        conv,
                        runner_id,
                        conversation_store=conversation_store,
                        host_store=getattr(request.app.state, "host_store", None),
                        user_id=user_id,
                    )
                    if not handled:
                        if profile_catalog is None:
                            try:
                                await asyncio.to_thread(
                                    conversation_store.replace_runner_id,
                                    session_id,
                                    runner_id,
                                    expected_runner=conv,
                                )
                            except ValueError as exc:
                                raise OmnigentError(
                                    "The session's runner changed. Reload and try again.",
                                    code=ErrorCode.CONFLICT,
                                ) from exc
                        else:
                            await asyncio.to_thread(
                                conversation_store.replace_runner_id,
                                session_id,
                                runner_id,
                                expected_binding=conv,
                            )
                except ConversationNotFoundError as exc:
                    raise _session_not_found() from exc
                except ValueError as exc:
                    raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
                set_current_runner_id(runner_id)
                _logger.info(
                    "Session bound to runner",
                    extra=debug_event(
                        "session_runner_bound",
                        session_id=session_id,
                        runner_id=runner_id,
                        previous_runner_id=previous_runner_id,
                        previous_host_id=conv.host_id,
                        operation="bind",
                        stage="runner_launch",
                    ),
                )
                _runner_client = await _get_runner_client(
                    session_id,
                    runner_router,
                )
                # Notify the runner about the session so it can
                # resolve the spec and cache it before the first turn.
                # This is the design doc's "Server POST /v1/sessions
                # (to runner)" step from §7 Flow: session creation.
                conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
                parent_initialized = False
                if _runner_client is not None and conv is not None and conv.agent_id is not None:
                    # The versioned snapshot keeps harness_override on rebind.
                    # Recovery runs the pending kickoff, except a side chat's copied turn.
                    try:
                        init_body, instructions_read = await read_session_init_payload(
                            build_runner_session_init_payload(
                                conv,
                                server_version=VERSION,
                                suppress_recovery_turn=(
                                    suppress_recovery_turn
                                    or conv.labels.get(SIDE_CHAT_LABEL_KEY) == "1"
                                ),
                            ),
                            conv,
                        )
                        runner_init_resp = await complete_session_init(
                            conv.id,
                            _runner_client.post(
                                "/v1/sessions",
                                json=await with_execution_source(init_body, conv),
                                timeout=10.0,
                            ),
                            instructions_read,
                            getattr(request.app.state, "runner_session_initializer", None),
                        )
                    except (httpx.HTTPError, ConnectionError):
                        # ConnectionError covers a tunnel close mid-POST
                        # (same source as the relay's except clause).
                        _logger.warning(
                            "Failed to notify runner about session %s",
                            session_id,
                            exc_info=True,
                        )
                    else:
                        from omnigent.server.runner_session_init import runner_inference_verified

                        parent_initialized = (
                            runner_init_resp.status_code < 400
                            and runner_inference_verified(conv, runner_init_resp)
                        )
                if (
                    conv is not None
                    and conv.inference_snapshot is not None
                    and not parent_initialized
                ):
                    if handled:
                        restored = await asyncio.to_thread(
                            conversation_store.rollback_runner_reassignment,
                            previous_runner_binding,
                            expected_runner_id=runner_id,
                            expected_host_id=conv.host_id,
                        )
                        if not restored:
                            _logger.info(
                                "Retaining a newer binding or the last runner/host association"
                            )
                    elif profile_catalog is None:
                        if previous_runner_id is None:
                            await asyncio.to_thread(conversation_store.clear_runner_id, session_id)
                        else:
                            await asyncio.to_thread(
                                conversation_store.replace_runner_id,
                                session_id,
                                previous_runner_id,
                            )
                    else:
                        rollback_binding = dataclasses.replace(
                            previous_runner_binding, runner_id=runner_id
                        )
                        try:
                            if previous_runner_id is None:
                                await asyncio.to_thread(
                                    conversation_store.clear_runner_id,
                                    session_id,
                                    expected_binding=rollback_binding,
                                )
                            else:
                                await asyncio.to_thread(
                                    conversation_store.replace_runner_id,
                                    session_id,
                                    previous_runner_id,
                                    expected_binding=rollback_binding,
                                )
                        except ValueError:
                            _logger.info("Retaining a newer runner/host binding")
                    raise OmnigentError(
                        "The runner did not accept this session's saved inference configuration",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                if _runner_client is None:
                    # Runner deregistered between validation and
                    # lookup; PATCH still returns 200 but no
                    # relay starts, so log the silent-skip case.
                    _logger.warning(
                        "PATCH rebind to %s on session %s: no runner "
                        "client resolved; relay not restarted.",
                        runner_id,
                        session_id,
                    )
                # Restart the relay for the new runner; replaces
                # any relay still pointing at the prior runner.
                await _ensure_runner_relay_ready(
                    session_id,
                    runner_id,
                    _runner_client,
                    conversation_store,
                    conversation=conv,
                )
                if _runner_client is not None and request.app.state.feature_flags.enabled(
                    Feature.SAVED_MESSAGE_DELIVERY
                ):
                    from omnigent.server.startup_inputs import session_inputs

                    try:
                        if (inputs := session_inputs(request.app)) is not None:
                            await inputs.deliver_pending(request.app, session_id)
                    except Exception:
                        _logger.exception(
                            "Unable to wake saved inputs for bound session %s", session_id
                        )
                if parent_initialized:
                    assert conv is not None and _runner_client is not None
                    await _publish_runner_recovered_status(session_id, conversation_store)
                    from omnigent.server.child_session_recovery import restore_active_children

                    await restore_active_children(
                        conv,
                        _runner_client,
                        conversation_store,
                        request.app.state.runner_session_initializer,
                    )
        else:
            if conv.agent_id is None:
                raise OmnigentError(
                    "Not a session (no agent binding)",
                    code=ErrorCode.NOT_FOUND,
                )

        from omnigent.server.routes.sandbox_inference import configured_snapshot

        if (
            conv is not None
            and configured_snapshot(conv.inference_snapshot)
            and (cost_control_mode_override == "on" or subagent_routing_override == "on")
        ):
            raise OmnigentError(
                "Automatic provider routing is unavailable for a bound inference profile",
                code=ErrorCode.INVALID_INPUT,
            )

        # Ephemeral side threads have no terminal; apply their saved picks on the next turn.
        defer_side_settings = (
            conv is not None
            and _is_codex_native_subagent(conv)
            and is_side_chat_child(conv.labels)
        )
        if defer_side_settings and clear_model:
            raise OmnigentError(
                "Choose a specific model for this side chat; resetting its model is not supported.",
                code=ErrorCode.INVALID_INPUT,
            )
        if (
            defer_side_settings
            and not body.silent
            and (model_override is not None or clear_model or effort is not None or clear_effort)
        ):
            assert conv is not None
            registry = getattr(request.app.state, "tunnel_registry", None)
            parent = (
                await asyncio.to_thread(
                    conversation_store.get_conversation, conv.parent_conversation_id
                )
                if registry is not None and conv.parent_conversation_id
                else None
            )
            if not _runner_supports_side_chat_settings(parent, registry):
                raise OmnigentError(
                    "This runner cannot apply side-chat settings. Update the host and restart the session.",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
        live_model_change = (
            not body.silent
            and not defer_side_settings
            and (model_override is not None or clear_model)
        )
        native_terminal = _NativeTerminalCheck()
        wake_for_model_change = (
            live_model_change
            and conv is not None
            and conv.host_id is not None
            and await native_terminal(conv)
        )
        if wake_for_model_change:
            assert conv is not None
            conv = await _wake_runner_for_model_change(
                request, conv, conversation_store, runner_router
            )

        if set_project or family_pin_value is not None:
            members = (
                role_checked_family
                if role_checked_family is not None
                else await asyncio.to_thread(conversation_store.get_session_family, session_id)
            )
            if family_pin_value is not None and (conv is None or conv.family_id is None):
                raise OmnigentError("Session has no family", code=ErrorCode.INVALID_INPUT)
            if not _heads_family(members, session_id):
                raise OmnigentError(
                    "Only the family representative can move or pin the family",
                    code=ErrorCode.CONFLICT,
                )
            if set_project:
                # The role check already confirmed the caller owns every member it read.
                for member in members if role_checked_family is None else []:
                    await _require_access(
                        user_id, member.id, LEVEL_OWNER, permission_store, conversation_store
                    )
                if body.project_id is None:
                    raise OmnigentError(
                        'project_id must be a project id or "" to unfile; '
                        "omit the field to leave membership unchanged",
                        code=ErrorCode.INVALID_INPUT,
                    )
                if body.project_id:
                    if project_store is None:
                        raise OmnigentError(
                            "Filing a session into a project is not supported by this server",
                            code=ErrorCode.INVALID_INPUT,
                        )
                    owned = await asyncio.to_thread(
                        project_store.get, body.project_id, user_id=user_id
                    )
                    if owned is None:
                        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        if set_nest:
            from omnigent.server.session_orchestration import require_owned_session

            if user_id is None or permission_store is None:
                raise OmnigentError("Moving sessions requires an owner", code=ErrorCode.FORBIDDEN)
            if body.nest_source_id is not None and not request.app.state.feature_flags.enabled(
                Feature.SIBLING_SESSIONS
            ):
                raise OmnigentError("Nested agents are disabled", code=ErrorCode.FORBIDDEN)
            nest_rows: dict[str, Conversation] = {}
            for participant_id in dict.fromkeys([session_id, body.nest_source_id]):
                if participant_id is None:
                    continue
                nest_rows[participant_id] = await asyncio.to_thread(
                    require_owned_session,
                    participant_id,
                    user_id,
                    conversation_store,
                    permission_store,
                )
            factory = getattr(request.app.state, "factory", None)
            nest_source = nest_rows.get(body.nest_source_id) if body.nest_source_id else None
            if (
                nest_source is not None
                and body.nest_source_id != session_id
                and factory is not None
                and factory.may_be_enabled()
            ):
                # Joining a nest copies the source's project onto the joining session.
                await _require_role_sessions_stay(
                    factory, project_store, [nest_rows[session_id]], nest_source.project_id
                )
            await asyncio.to_thread(
                conversation_store.set_session_nest,
                session_id,
                body.nest_source_id,
                user_id=user_id,
                **project_fence_options(getattr(request.app.state, "factory", None), user_id),
            )
        # Revoke first; an incomplete metadata write cannot grant a launch mode.
        if launch_memory_mode is not None:
            await asyncio.to_thread(
                conversation_store.set_labels,
                session_id,
                {_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY: ""},
            )
        update_result = await asyncio.to_thread(
            conversation_store.update_conversation_with_changes,
            session_id,
            title=body.title,
            reasoning_effort=None if clear_effort else effort,
            _unset_reasoning_effort=clear_effort,
            model_override=None if clear_model else model_override,
            _unset_model_override=clear_model,
            cost_control_mode_override=None if clear_cost_control else cost_control_mode_override,
            _unset_cost_control_mode_override=clear_cost_control,
            subagent_routing_override=(
                None if clear_subagent_routing else subagent_routing_override
            ),
            _unset_subagent_routing_override=clear_subagent_routing,
            # Owner opt-in for workspace-file browsing. Presence is the signal:
            # an omitted field leaves it unchanged; True/False set or clear it.
            share_workspace_files=(body.share_workspace_files if set_share_workspace else None),
            terminal_launch_args=terminal_launch_args,
            label_updates=(
                {EFFORT_RESET_LABEL: "true" if clear_effort else "false"}
                if defer_side_settings and (clear_effort or effort is not None)
                else None
            ),
        )
        if update_result is None:
            raise _session_not_found()
        updated = update_result.conversation
        if launch_memory_mode:
            await asyncio.to_thread(
                conversation_store.set_labels,
                session_id,
                {_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY: launch_memory_mode},
            )
            updated.labels.update(
                {_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY: launch_memory_mode}
            )
        if body.title is not None and updated.title != title_before:
            session_triggers.notify("session.renamed", session_id, conversation=updated)
        effort_changed = update_result.reasoning_effort_changed
        saved = live_change.position() if live_change is not None else 0
        if body.silent:
            # An active live change orders this write against its own when refused.
            _note_settings_write(
                session_id,
                {
                    key: getattr(updated, key)
                    for key in ("reasoning_effort", "model_override")
                    if key in body.model_fields_set
                },
            )
        # The runner applies native settings live. Silent startup metadata
        # writes skip both recovery and forwarding to avoid recursive launches.
        live_forward = not body.silent and not defer_side_settings
        codex_native = (
            updated.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
            == _CODEX_NATIVE_WRAPPER_LABEL_VALUE
        )
        # This server rolls back Codex refusals and keeps unconfirmed changes, so the
        # runner neither saves a refusal nor waits out this server's forward timeout.
        negotiation: dict[str, object] = (
            {"rollback_on_refusal": True, "cold_start_settings": True} if codex_native else {}
        )
        settings_forward_timeout = (
            _CODEX_SETTINGS_FORWARD_TIMEOUT_S if codex_native else _TUI_INJECT_FORWARD_TIMEOUT_S
        )
        combined_model_forward = False
        _model_forward = None
        if (
            live_forward
            and (effort is not None or clear_effort)
            and (effort_changed or (live_model_change and codex_native))
        ):
            effort_event: dict[str, object] = {
                "type": "effort_change",
                "effort": updated.reasoning_effort,
                **negotiation,
            }
            combined_model_forward = bool(
                live_model_change and updated.model_override and codex_native
            )
            event = (
                {
                    "type": "model_change",
                    "model": updated.model_override,
                    "effort": updated.reasoning_effort,
                    **negotiation,
                }
                if combined_model_forward
                else effort_event
            )
            effort_forward = await _forward_session_change_to_runner(
                session_id,
                runner_router,
                event,
                timeout_s=settings_forward_timeout,
            )
            model_applied = bool(
                combined_model_forward
                and effort_forward is not None
                and 200 <= effort_forward.status_code < 300
            )
            if combined_model_forward:
                _model_forward = effort_forward
            if model_applied and effort_forward is not None:
                if _runner_reply_field(effort_forward.body, "codex_settings_applied") is not True:
                    # Older runners apply only the model; reset against that
                    # model after its update has completed.
                    effort_forward = await _forward_session_change_to_runner(
                        session_id,
                        runner_router,
                        effort_event,
                        timeout_s=settings_forward_timeout,
                    )
            if codex_native and (
                (effort_forward is None and model_applied)
                or (
                    effort_forward is not None
                    and not 200 <= effort_forward.status_code < 300
                    and not _codex_update_unconfirmed(effort_forward)
                    and (
                        (combined_model_forward and not model_applied)
                        or _runner_reply_field(effort_forward.body, "rollback_on_refusal") is True
                    )
                )
            ):
                # A live refusal must not leave the picker claiming unapplied settings.
                # Older runners keep a refused effort themselves, so roll back only
                # when the runner confirms it did not, or after a lost fallback reply.
                restore_model = live_model_change and not model_applied
                if conv is None:
                    raise OmnigentError(
                        "The terminal did not apply the settings change.",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                await _restore_refused_settings(
                    conversation_store,
                    session_id,
                    previous=conv,
                    attempted=updated,
                    restore_model=restore_model,
                    live_change=live_change,
                    began=began,
                    saved=saved,
                )
                raise OmnigentError(
                    _CODEX_SETTINGS_RESTORED_MESSAGE
                    if restore_model
                    else "The terminal did not apply the reasoning effort change. Please try again.",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
        if live_model_change:
            if not combined_model_forward:
                _model_forward = await _forward_session_change_to_runner(
                    session_id,
                    runner_router,
                    {"type": "model_change", "model": updated.model_override, **negotiation},
                    timeout_s=settings_forward_timeout,
                )
            # Append a durable [System: model changed to X] note for sessions
            # whose history Omnigent writes. Gate on the wrapper label (NOT
            # omnigent.ui, which chat-first SDK terminal-view sessions like
            # polly/debby also carry) — see _persist_model_change_note for the
            # full rationale. live_forward (== not silent) already excludes
            # bind-time auto-applies, so only an explicit /model lands a note.
            if await native_terminal(updated):
                # Neither a lost request nor a refusal confirms a model switch, but an
                # unconfirmed Codex update may still apply; the next turn re-applies it.
                unconfirmed = _model_forward is not None and _codex_update_unconfirmed(
                    _model_forward
                )
                # A model the terminal can't select is a bad request, not a failed session.
                unsupported = _unsupported_model_detail(_model_forward)
                forward_failed = (
                    unsupported is None
                    and not unconfirmed
                    and await _surface_model_change_forward_failure(
                        session_id,
                        updated.model_override,
                        _model_forward,
                        conversation_store,
                    )
                )
                if conv is not None and (
                    unsupported is not None
                    or (wake_for_model_change and (_model_forward is None or forward_failed))
                    or (forward_failed and configured_snapshot(conv.inference_snapshot))
                ):
                    if combined_model_forward:
                        # The lost request also carried the effort, so restore both.
                        await _restore_refused_settings(
                            conversation_store,
                            session_id,
                            previous=conv,
                            attempted=updated,
                            restore_model=True,
                            live_change=live_change,
                            began=began,
                            saved=saved,
                        )
                        raise OmnigentError(
                            _CODEX_SETTINGS_RESTORED_MESSAGE, code=ErrorCode.RUNNER_UNAVAILABLE
                        )
                    await _restore_refused_settings(
                        conversation_store,
                        session_id,
                        previous=conv,
                        attempted=updated,
                        restore_model=True,
                        restore_effort=False,
                        live_change=live_change,
                        began=began,
                        saved=saved,
                    )
                    if unsupported is not None:
                        raise OmnigentError(unsupported, code=ErrorCode.INVALID_INPUT)
                    raise OmnigentError(
                        "The terminal did not apply the model change. "
                        "Please check the current selection and try again.",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
            else:
                await _persist_model_change_note(
                    session_id,
                    updated.model_override,
                    conversation_store,
                )
        if activity is not None and (model_override is not None or clear_model):
            # The model change stands. ``conv`` is the session as it was before.
            activity.conversation = conv
            activity.attributes.update(
                model=None if clear_model else updated.model_override,
                clear_model=clear_model,
                deferred=defer_side_settings,
            )
        if requested_codex_collaboration_mode is not None and live_forward:
            _codex_plan_enabled = _codex_plan_mode_enabled(requested_codex_collaboration_mode)
            _runner_result = await _forward_session_change_to_runner(
                session_id,
                runner_router,
                {
                    "type": "plan_mode_change",
                    "enabled": _codex_plan_enabled,
                },
            )
            _require_collaboration_mode_forward(
                session_id,
                _codex_plan_enabled,
                _runner_result,
            )
        if requested_permission_mode is not None and live_forward:
            if await _session_change_runner_resolvable(session_id, runner_router):
                mode_event: dict[str, object] = {
                    "type": "permission_mode_change",
                    "permission_mode": requested_permission_mode,
                }
                mode_forward_options: dict[str, float] = {}
                if (
                    updated.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
                    == _CLAUDE_NATIVE_WRAPPER_LABEL_VALUE
                ):
                    # Claude's paste hint can hide the mode for longer than the
                    # default forward timeout. Tell the runner it has time to wait.
                    mode_event["extended_tui_timeout"] = True
                    mode_forward_options["timeout_s"] = _TUI_INJECT_FORWARD_TIMEOUT_S
                _mode_result = await _forward_session_change_to_runner(
                    session_id, runner_router, mode_event, **mode_forward_options
                )
                # Raises unless the runner confirms the switch, so the label can
                # never claim a mode Claude isn't in. Stores the mode it reached.
                _confirmed_permission_mode = _require_permission_mode_forward(
                    session_id,
                    requested_permission_mode,
                    _mode_result,
                )
            else:
                # No runner bound yet (sandbox still starting): no pane is
                # running, and the spawn reads the mode pinned into launch args below.
                _confirmed_permission_mode = requested_permission_mode
            labels_to_set[_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY] = _confirmed_permission_mode
            if (
                PROJECT_IDENTITY_LABEL_KEY in updated.labels
                and updated.parent_conversation_id is None
            ):
                from omnigent.factory.role_launch import ROLE_PERMISSION_MODE_LABEL_KEY

                labels_to_set[ROLE_PERMISSION_MODE_LABEL_KEY] = _confirmed_permission_mode
            labels_to_set[_CLAUDE_NATIVE_PERMISSION_MODE_REVISION_LABEL_KEY] = secrets.token_hex(
                16
            )
            # The launcher restores the mode from terminal_launch_args, not the
            # label above, so pin the confirmed mode there too — otherwise a
            # relaunch reopens in the launch mode, which is Claude's default
            # (manual) for a session created without --permission-mode. Merge
            # against ``updated`` (the post-write row), not the pre-update
            # snapshot, so a combined PATCH that also set terminal_launch_args
            # keeps those.
            _merged_permission_args = _pin_claude_permission_launch_args(
                updated.terminal_launch_args,
                _confirmed_permission_mode,
            )
            # Keep the grant clear until the confirmed args are durable.
            _memory_change = _claude_launch_memory_labels_for_mode(
                updated, _confirmed_permission_mode
            )
            if (
                updated.terminal_launch_args != _merged_permission_args
                or _memory_change is not None
            ):
                await asyncio.to_thread(
                    conversation_store.set_labels,
                    session_id,
                    {_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY: ""},
                )
                if updated.terminal_launch_args != _merged_permission_args:
                    await asyncio.to_thread(
                        conversation_store.update_conversation_with_changes,
                        session_id,
                        terminal_launch_args=_merged_permission_args,
                    )
                _owner_mode = _claude_native_owner_mode_from_args(_merged_permission_args)
                if _owner_mode is not None:
                    await asyncio.to_thread(
                        conversation_store.set_labels,
                        session_id,
                        {_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY: _owner_mode},
                    )
        if requested_codex_approval_mode is not None and live_forward:
            _approval_result = await _forward_session_change_to_runner(
                session_id,
                runner_router,
                {
                    "type": "codex_approval_mode_change",
                    "approval_mode": requested_codex_approval_mode,
                },
                # The runner drives Codex's /permissions popup — reading the rows,
                # pressing the preset's digit, then confirming the echo — which
                # outlasts the default forward budget.
                timeout_s=_TUI_INJECT_FORWARD_TIMEOUT_S,
            )
            # Raises unless the runner drove the /permissions popup, so the label
            # can never claim a preset the Codex TUI wasn't switched to. Ordinary
            # sessions rely on Codex's durable config; roles also pin launch args.
            _require_codex_approval_mode_forward(
                session_id,
                requested_codex_approval_mode,
                _approval_result,
            )
            labels_to_set[_CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY] = requested_codex_approval_mode
            if (
                PROJECT_IDENTITY_LABEL_KEY in updated.labels
                and updated.parent_conversation_id is None
            ):
                from omnigent.factory.role_launch import (
                    ROLE_PERMISSION_MODE_LABEL_KEY,
                    role_permission_args,
                )

                labels_to_set[ROLE_PERMISSION_MODE_LABEL_KEY] = requested_codex_approval_mode
                await asyncio.to_thread(
                    conversation_store.update_conversation_with_changes,
                    session_id,
                    terminal_launch_args=role_permission_args(
                        "codex-native", requested_codex_approval_mode
                    ),
                )
        if family_pin_value is not None:
            await asyncio.to_thread(
                conversation_store.set_family_pin, session_id, family_pin_value, user_id=user_id
            )
        if set_project:
            filed = await asyncio.to_thread(
                conversation_store.set_conversation_project,
                session_id,
                body.project_id or None,
                **project_fence_options(getattr(request.app.state, "factory", None), user_id),
            )
            if not filed:
                raise _session_not_found()
        if body.archived is not None:
            await _set_session_archived(
                request, session_id, body.archived, delete_worktree=body.delete_worktree
            )
            if body.archived is True and not archived_before:
                session_triggers.notify("session.archived", session_id)
            elif body.archived is False and archived_before:
                session_triggers.notify("session.unarchived", session_id)
        # Empty values delete pins, mutes and the retired project label. Web clients and
        # 0.27–0.28 runners still send ""; in 0.29.0, remove those sends, the store's
        # family clears and this delete together.
        for _clear_key in (
            RETIRED_PROJECT_LABEL_KEY,
            pinned_label_key(user_id),
            muted_label_key(user_id),
        ):
            if labels_to_set.get(_clear_key) == "":
                labels_to_set = {k: v for k, v in labels_to_set.items() if k != _clear_key}
                await asyncio.to_thread(conversation_store.delete_label, session_id, _clear_key)
        if labels_to_set:
            await asyncio.to_thread(conversation_store.set_labels, session_id, labels_to_set)
        # Only when the switch was forwarded: a silent PATCH writes no label,
        # and an unconfirmed mode must not reach the picker.
        if _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY in labels_to_set:
            _publish_permission_mode(
                session_id,
                labels_to_set[_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY],
            )
        if _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY in labels_to_set:
            _publish_codex_approval_mode(
                session_id,
                labels_to_set[_CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY],
            )
        # Archiving means "get this out of my way", which contradicts a pin
        # ("keep it at the top"), so drop the archiver's own pin — otherwise the
        # session lingers as a pinned row if later unarchived. Runs after the
        # label upsert so a same-request {archived, pin} can't re-add the pin,
        # and after _spawn_archive_stop so a raise here can't leave the session
        # archived-but-not-stopped. Per-user key only; delete_label no-ops when
        # the session wasn't pinned.
        if body.archived is True:
            await asyncio.to_thread(
                conversation_store.delete_label, session_id, pinned_label_key(user_id)
            )
        if requested_codex_collaboration_mode is not None:
            _publish_collaboration_mode(
                session_id,
                requested_codex_collaboration_mode,
            )
        if body.external_session_id is not None:
            try:
                await asyncio.to_thread(
                    conversation_store.set_external_session_id,
                    session_id,
                    body.external_session_id,
                )
            except ConversationNotFoundError as exc:
                # Race: row vanished between the update above and this
                # write. Reuse the NOT_FOUND code for consistency.
                raise _session_not_found() from exc
            except ValueError as exc:
                # Store raises ValueError on attempted overwrite of an
                # already-set external_session_id — surface as
                # invalid_input so the caller (a wrapper bridge) sees a
                # 400 with the conflict explained.
                raise OmnigentError(
                    str(exc),
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        # PATCH callers consume only the snapshot's scalar fields (clients
        # hydrate transcripts via GET /sessions/{id}/items), so skip the
        # items read — it dominated this response's size and build time.
        snapshot = await _get_session_snapshot(
            conversation_store,
            session_id,
            access.level,
            agent_store,
            agent_cache,
            conversation=access.conversation,
            liveness_lookup=liveness_lookup,
            include_items=False,
            include_usage=include_usage,
            runner_exit_reports=runner_exit_reports,
            viewer_id=user_id,
            request=request,
        )
        snapshot.side_chat_allowed = await side_chat_allowed(
            user_id, session_id, access.conversation
        )
        return snapshot

    # ── POST /sessions/{source_id}/fork ─────────────────────────

    @router.post(
        "/sessions/{source_id}/fork",
        status_code=201,
        # response_model=None keeps FastAPI from re-validating/serializing
        # the handler's SessionResponse; responses= still advertises the
        # body schema to docs/SDK tooling.
        response_model=None,
        responses={201: {"model": SessionResponse}},
    )
    async def fork_session(
        request: Request,
        source_id: str,
        body: SessionForkRequest,
    ) -> SessionResponse:
        """
        Fork an existing session into a new session.

        Deep-copies the source session's conversation items and
        clones the agent into a new session. When ``body.agent_id``
        is set, the fork binds that agent instead of the
        source's — switching harness (e.g. Claude-SDK → Claude Code,
        or Claude → Codex). The source's model settings carry over
        only within the same provider family; a same-family native
        target also carries conversation history (the runner rebuilds
        its transcript). The REPL/CLI binds the fork to its runner via
        ``PATCH /v1/sessions/{id}`` after creation.

        When ``body.up_to_response_id`` is set, only history up to and
        including that response is copied into the fork (a "fork from
        this response"); a native target then rebuilds its transcript
        from the truncated items instead of resuming the source's full
        native transcript.

        The dialog's run-config picks (``body.model_override``,
        ``body.reasoning_effort``, ``body.terminal_launch_args`` — the
        permission-/approval-mode selector) override what the fork would
        otherwise inherit. Each is opt-in: a field omitted from the request
        keeps the inherited value (model/effort within the same provider
        family; launch args on a same-agent fork), while a field present
        wins — a clear alias (``"default"``) resets to the bound agent's
        default, and an explicit launch-args list also drops the source's
        copied permission-mode / codex-bypass labels so they can't shadow
        the freshly chosen mode.

        A sub-agent source is allowed, which is how a sub-agent is
        promoted to a session of its own: the fork is always a fresh
        top-level conversation (no parent, its own spawn-tree root, its
        own owner grant), so it appears in the sidebar and outlives the
        parent. The source keeps running under its parent untouched,
        and the fork does not adopt the source's own children.

        ``body.host_type: "managed"`` gives the fork its own
        server-provisioned sandbox instead of leaving it unbound for the
        caller to bind a host to. It schedules the same background launch
        a managed create does — this POST returns before the sandbox
        exists — and the sandbox is registered to the FORKING caller, not
        to the source session's owner. The fork's workspace is the
        repository named by ``body.workspace``, or the one the source
        recorded when that field is omitted. ``body.host_id`` names the
        fork's new sandbox host, as on a managed create.

        :param request: The incoming FastAPI request (for auth).
        :param source_id: Session/conversation identifier of the
            source session to fork, e.g. ``"conv_abc123"``.
        :param body: The validated :class:`SessionForkRequest`.
        :returns: A :class:`SessionResponse` describing the newly
            created fork (status ``"idle"``).
        :raises OmnigentError: 404 if *source_id* does not exist or
            ``body.agent_id`` names no agent; 403/404 if the caller
            lacks read access on the source, or on the session that
            owns a session-scoped ``body.agent_id``; 403 for a side chat
            unless the caller owns the source's root session; 400 if the source
            has no agent binding, ``body.up_to_response_id`` names
            no response in the source session, or a managed fork asks
            for a sandbox this server has not configured; 409 if
            ``body.host_id`` is already in use; 410 if the
            source's agent was removed or a required bundle copy finds
            its source missing.
        """
        with activity_log(
            "session.forked",
            http_status=201,
            request=request,
            body=body,
        ) as activity:
            fork = await _fork_session(request, source_id, body)
            assert fork is not None
            activity.session_id, activity.result = fork.id, fork
        return fork

    async def _fork_session(
        request: Request,
        source_id: str,
        body: SessionForkRequest,
        *,
        before_item_id: str | None = None,
        keep_sandbox_labels: bool = False,
        copy_history: bool = True,
        continue_source: bool = False,
        continuation_identity_id: str | None = None,
        fork_id: str | None = None,
        validate_only: bool = False,
        copied_files: dict[str, str] | None = None,
        kept_title: str | None = None,
        acting_user_id: str | None = None,
        source_agent: Agent | None = None,
    ) -> SessionResponse | None:
        """Fork *source_id* as :func:`fork_session` documents.

        :param before_item_id: Internal cutoff for rewind and clear: copy only
            the items before this one, e.g. ``"msg_abc123"``.
        :param keep_sandbox_labels: Copy the source's managed-sandbox labels,
            for a fork that stays in the source's sandbox.
        :param copy_history: ``False`` copies none of the source's items or
            files, whatever it holds when the fork commits.
        :param continue_source: Create the fork on the source's host and
            workspace, with its routing switches, as a same-owner continuation;
            it gets no creation-default sharing nor owner grant (the caller sets
            its grants), is not announced here, and the response carries no
            items or permission.
        :param continuation_identity_id: Validated live identity to transfer to a continuation.
            Deleted identities leave the continuation detached, with approval provenance kept.
        :param fork_id: Id to create the fork under, e.g. so a caller can
            remove it by id even if this call fails part-way.
        :param validate_only: Run every check that could refuse the fork, then
            return ``None`` without creating anything.
        :param copied_files: Filled with each source file id and the id of the
            fork's copy, e.g. ``{"file_src": "file_fork"}``.
        :param kept_title: An already-stored title the fork keeps as is, in
            place of ``body.title``, which a caller writes and is size-limited;
            ``""`` leaves the fork untitled.
        """
        if body.continuation and not request.app.state.feature_flags.enabled(
            Feature.TERMINAL_REWIND_CONTINUATION
        ):
            # The one gate in front of the continuation's grant and history work.
            raise OmnigentError(
                "Continuation forks are not enabled on this server", code=ErrorCode.INVALID_INPUT
            )
        user_id = acting_user_id or _get_user_id(request, auth_provider)
        # A continuation is shared as the source is, so only the source's owner may ask.
        access = await _require_access_and_level(
            user_id,
            source_id,
            LEVEL_OWNER if body.continuation else LEVEL_READ,
            permission_store,
            conversation_store,
        )
        source = access.conversation
        if source is None:
            source = await asyncio.to_thread(conversation_store.get_conversation, source_id)
            if source is None:
                raise OmnigentError(
                    f"Session not found: {source_id!r}",
                    code=ErrorCode.NOT_FOUND,
                )
        if body.side_chat and not await asyncio.to_thread(
            _is_session_owner,
            user_id,
            source,
            auth_provider=auth_provider,
            permission_store=permission_store,
        ):
            raise OmnigentError(
                "Only the session's owner can start a side chat", code=ErrorCode.FORBIDDEN
            )
        if body.continuation and body.side_chat:
            raise OmnigentError(
                "A continuation fork cannot be a side chat", code=ErrorCode.INVALID_INPUT
            )
        if body.empty:
            copy_history = False
        continuation_grants: dict[str, int] | None = None
        if body.continuation and permission_store is not None:
            # Read, bounded and checked before the fork exists, so a refusal leaves nothing.
            continuation_grants = await _read_continuation_grants(
                source_id, source.workspace, request.app.state
            )
        if source.agent_id is None:
            raise OmnigentError(
                "Source session has no agent binding — cannot fork.",
                code=ErrorCode.INVALID_INPUT,
            )
        continuation_cap = continuation_level_cap(source) if continue_source else None

        deployment = getattr(request.app.state, "sandbox_config", None)
        factory_admission = getattr(deployment, "factory_allowed_providers", None) is not None
        sandbox_profile = None
        if not factory_admission:
            sandbox_profile = await prepare_profile(
                request, body, user_id=user_id, inherited_session_id=source_id
            )
            if sandbox_profile is not None and body.host_type == "managed":
                body = body.model_copy(update={"sandbox_provider": sandbox_profile["provider"]})
        from omnigent.server.routes.sandbox_inference import (
            actual_harness,
            configured_snapshot,
            validate_saved_selection,
        )

        source_configured = configured_snapshot(source.inference_snapshot)
        if source.inference_snapshot is not None:
            from omnigent.server.auth import RESERVED_USER_LOCAL

            assert source.inference_snapshot is not None
            if source.inference_snapshot["owner_id"] != (user_id or RESERVED_USER_LOCAL):
                raise OmnigentError(
                    "This session's inference configuration belongs to another user. "
                    "Start a new session to use your own provider connection.",
                    code=ErrorCode.INVALID_INPUT,
                )

        # The fork keeps the source's agent unless the body names another, so
        # check the agent the fork would actually bind.
        reject_proactive_agent_id(body.agent_id if body.agent_id is not None else source.agent_id)
        reuse_source_agent = (
            validate_only and source_agent is not None and source_agent.id == source.agent_id
        )
        if source_agent is None or source_agent.id != source.agent_id:
            source_agent = await asyncio.to_thread(agent_store.get, source.agent_id)
        target_agent_id = body.agent_id
        switching_agent = target_agent_id is not None and target_agent_id != source.agent_id
        if source_agent is None and not switching_agent:
            # The agent was removed: forking into another agent still works.
            raise agent_removed()

        # By default the fork uses the source's agent (same harness). When
        # ``body.agent_id`` names a different agent, the fork SWITCHES to it
        # (e.g. fork a Claude-SDK session into Claude Code). A target another
        # session uses is bindable if the caller can read that session.
        base_agent = source_agent
        if target_agent_id is not None and switching_agent:
            from omnigent.server.routes._session_create_validation import (
                validate_session_agent,
            )

            base_agent = await validate_session_agent(
                user_id=user_id,
                agent_id=target_agent_id,
                agent_store=agent_store,
                permission_store=permission_store,
                conversation_store=conversation_store,
            )
        assert base_agent is not None
        from omnigent.factory.role_launch import (
            require_role_labels,
            require_role_launch_flags,
            role_permission_args,
            role_relaunch_args,
            role_requires_approval,
        )

        approval_required = role_requires_approval(source.labels)
        role_target_spec = None
        if approval_required:
            require_role_launch_flags(body.terminal_launch_args)
            require_role_labels(source.labels)
            if body.codex_bypass_sandbox:
                raise OmnigentError(
                    "A Factory role's fork can't skip approval", code=ErrorCode.INVALID_INPUT
                )
            from omnigent.factory.agent_rules import require_cached_agent_keeps_approval
            from omnigent.runtime import get_agent_cache

            role_target_spec = await asyncio.to_thread(
                require_cached_agent_keeps_approval,
                agent_cache or get_agent_cache(),
                base_agent,
                "This role's fork",
                sub_agent_name=source.sub_agent_name if continue_source else None,
            )

        if source.inference_snapshot is not None and switching_agent:
            from omnigent.harness_aliases import canonicalize_harness
            from omnigent.inference_config import resolve_bound_provider
            from omnigent.runtime import get_agent_cache

            assert source.inference_snapshot is not None
            cache = agent_cache or get_agent_cache()
            try:
                target_spec = (
                    await asyncio.to_thread(
                        cache.load,
                        base_agent.id,
                        base_agent.bundle_location,
                        expand_env=base_agent.operator_authored,
                    )
                ).spec
            except (KeyError, AttributeError, ValueError, ImportError, OSError) as exc:
                raise OmnigentError(
                    "Cannot load the target agent to validate its saved inference configuration",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
            source_harness = source.inference_snapshot["harness"]
            target_harness = actual_harness(target_spec)
            same_harness = (
                source_harness == target_harness
                if source_harness.startswith("acp:") or target_harness.startswith("acp:")
                else canonicalize_harness(source_harness) == canonicalize_harness(target_harness)
            )
            if not same_harness:
                raise OmnigentError(
                    "A configured session can only fork into the same harness. "
                    "Start a new session to choose another harness and provider.",
                    code=ErrorCode.INVALID_INPUT,
                )
            bound_provider = resolve_bound_provider(
                source.inference_snapshot["runtime_config"],
                source_harness,
                target_spec.executor.auth,
            )
            if bound_provider is not None and target_spec.executor.profile:
                raise OmnigentError(
                    "The target agent's Databricks profile conflicts with the saved provider. "
                    "Start a new session to use that agent.",
                    code=ErrorCode.INVALID_INPUT,
                )

        # A continuation keeps running the source's effective harness, which a
        # per-session override or a native wrapper label can make native while
        # the agent declares otherwise.
        continuation_harness: str | None = None
        if continue_source:
            continuation_harness = await asyncio.to_thread(
                resolve_continuation_harness,
                source,
                agent=source_agent if reuse_source_agent else None,
                agent_store=agent_store,
                agent_cache=agent_cache,
            )
        # A fork that keeps no history has no attachments to replay.
        if copy_history:
            await asyncio.to_thread(
                _require_attachment_compatible_history,
                source_id,
                base_agent,
                conversation_store,
                file_store,
                up_to_response_id=body.up_to_response_id,
                before_item_id=before_item_id,
                target_harness=continuation_harness,
            )

        # Cross-user forks copy the agent (bundle under the copy's id) so its owner
        # can never change code in the caller's sessions; same-user forks share it.
        # A fork by a caller without EDIT on the source gets a redacted copy, since
        # the bundle can carry its author's credentials.
        redacted_fork = (
            not switching_agent
            and permission_store is not None
            and not await asyncio.to_thread(
                check_session_access,
                user_id,
                source_id,
                LEVEL_EDIT,
                permission_store,
                conversation_store,
                conversation=source,
            )
        )
        cross_user = agent_needs_own_copy(base_agent, user_id)
        if not redacted_fork:
            await asyncio.to_thread(validate_cross_user_agent, base_agent, user_id, artifact_store)
        needs_own_copy = redacted_fork or cross_user
        if needs_own_copy and artifact_store is None:
            raise OmnigentError("artifact store is not configured", code=ErrorCode.INTERNAL_ERROR)

        # A model id is provider-bound, so the source's model_override /
        # reasoning_effort only carry over when the switch stays in the same
        # provider family. A cross-family switch (or an undeterminable
        # family) resets them; same-agent forks always copy.
        copy_model_settings = True
        if switching_agent:
            copy_model_settings = source_agent is not None and await asyncio.to_thread(
                _same_provider_family, source_agent, base_agent
            )

        if role_target_spec is not None and copy_model_settings:
            from omnigent.factory.agent_rules import require_spec_keeps_approval

            require_spec_keeps_approval(
                role_target_spec, "This role's fork", harness_override=source.harness_override
            )

        # Explicit run-config overrides from the fork dialog. Each field is
        # opt-in: a field the client OMITS (not in model_fields_set) inherits
        # the source per the copy rules above; a field the client SENDS wins,
        # overriding the inheritance (a clear alias like "default" resets to
        # the bound agent's default). Validated before any row exists — the
        # persisted values reach a native CLI as --model / --effort argv at
        # terminal launch, so a bad value must never create an orphan fork.
        fields_set = body.model_fields_set
        model_override_set = "model_override" in fields_set
        effort_set = "reasoning_effort" in fields_set
        launch_args_set = "terminal_launch_args" in fields_set
        workspace_set = "workspace" in fields_set

        override_model: str | None = None
        clear_override_model = False
        if model_override_set:
            raw_model = body.model_override
            if isinstance(raw_model, str) and raw_model.strip().lower() in EFFORT_CLEAR_VALUES:
                clear_override_model = True
            elif raw_model is not None:
                try:
                    override_model = validate_model_override(raw_model)
                except ValueError as exc:
                    raise OmnigentError(
                        f"invalid model_override: {exc}",
                        code=ErrorCode.INVALID_INPUT,
                    ) from exc
            else:
                # Explicit JSON null clears the override (matches the clear
                # aliases), so the fork falls back to the bound agent default.
                clear_override_model = True

        if source_configured:
            selected_model = (
                (None if clear_override_model else override_model)
                if model_override_set
                else source.model_override
            )
            override_model = await validate_saved_selection(request, source, selected_model)
            clear_override_model = False
            model_override_set = True

        override_effort: str | None = None
        clear_override_effort = False
        if effort_set:
            raw_effort = body.reasoning_effort
            if raw_effort is None or raw_effort in EFFORT_CLEAR_VALUES:
                clear_override_effort = True
            else:
                try:
                    override_effort = validate_effort(raw_effort, "fork", EFFORT_VALUES)
                except ValueError as exc:
                    raise OmnigentError(
                        f"invalid reasoning_effort: {exc}",
                        code=ErrorCode.INVALID_INPUT,
                    ) from exc

        override_launch_args: list[str] | None = None
        if launch_args_set:
            try:
                override_launch_args = _validate_terminal_launch_args(body.terminal_launch_args)
            except ValueError as exc:
                raise OmnigentError(
                    f"invalid terminal_launch_args: {exc}",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc

        launch_args_owner_selected = launch_args_set
        # Permission mode lives BOTH in launch args (``--permission-mode``) and as a
        # copied label, and the label wins when both are present. An explicit pick
        # drops the copied mode labels so they cannot shadow the choice. Without a
        # pick, the display label carries over; the launch-only memory carries into
        # a continuation only while the retained args still match it.
        dropped_label_keys_set: set[str] = (
            {_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY}
            if _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY in source.labels
            else set()
        )
        from omnigent.stores.conversation_store import (
            FACTORY_STARTED_BY_LABEL_KEY,
            FACTORY_STOPPED_BY_LABEL_KEY,
        )

        dropped_label_keys_set |= {FACTORY_STARTED_BY_LABEL_KEY, FACTORY_STOPPED_BY_LABEL_KEY}
        # A send time belongs to the source's submitted input, which the new session lacks.
        from omnigent.server.startup_inputs import SENT_AT_LABEL

        dropped_label_keys_set.add(SENT_AT_LABEL)
        if launch_args_set:
            dropped_label_keys_set |= {
                _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
                _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY,
                _CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
            }
        # The claude-native permission-mode label is Claude-specific; on an
        # agent switch (which already drops the source's launch args) it would
        # otherwise ride along as stale metadata that could hydrate a wrong mode
        # in generic native-wrapper UI state. Drop it whenever the agent changes.
        if switching_agent:
            from omnigent.mcp_selection import MCP_SELECTION_PREFIX

            dropped_label_keys_set.add(_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY)
            dropped_label_keys_set.add(_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY)
            dropped_label_keys_set.update(
                key for key in source.labels if key.startswith(MCP_SELECTION_PREFIX)
            )
        # An independent fork takes its browser-tool labels from the forking
        # app's request; a continuation of the source (a clear) keeps them.
        from omnigent.tools.browser_agent_tools import (
            BROWSER_AGENT_TOOLS_CREATION_LABEL_KEYS,
            browser_agent_tools_creation_labels,
        )

        if not continue_source:
            dropped_label_keys_set |= (
                BROWSER_AGENT_TOOLS_CREATION_LABEL_KEYS & source.labels.keys()
            )
        dropped_label_keys: frozenset[str] = frozenset(dropped_label_keys_set)

        # DANGEROUS codex full-bypass. The source's bypass label is always
        # dropped above (instance-scoped), so a bypass-armed source never
        # silently re-arms its clone. The ONLY way a fork enables bypass is an
        # explicit, banner-gated opt-in from the dialog — and only when the
        # bound target is actually codex-native (the label is inert elsewhere,
        # so refuse to stamp it on a non-Codex fork). Stamped via extra_labels,
        # which the store applies AFTER the drop so the opt-in wins.
        # Internal forks (TUI /fork, codex bypass) keep the source's surface.
        extra_labels: dict[str, str] = {
            CLIENT_SURFACE_LABEL_KEY: resolve_session_surface(
                request.headers, source_labels=source.labels
            )
        }
        # As on a create (applied after the drop above); a continuation keeps the source's.
        if not continue_source:
            extra_labels.update(browser_agent_tools_creation_labels(request.headers))
        if body.codex_bypass_sandbox:
            target_native = await asyncio.to_thread(_native_coding_agent_for_agent, base_agent)
            if target_native is None or target_native.harness != "codex-native":
                raise OmnigentError(
                    "codex_bypass_sandbox is only valid for a codex-native fork target",
                    code=ErrorCode.INVALID_INPUT,
                )
            extra_labels[_CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY] = "1"
        # The dialog's Claude mode pick becomes the fork's recorded mode, so a
        # later bind to another host, which keeps only that mode, keeps the pick.
        if (
            override_launch_args is not None
            and len(override_launch_args) == 2
            and override_launch_args[0] == "--permission-mode"
            and override_launch_args[1] in _CLAUDE_NATIVE_PERMISSION_MODES
        ):
            extra_labels[_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY] = override_launch_args[1]

        # A continuation is a new session, so it can't reuse the explicit Claude
        # ``--session-id`` its source launched with, nor replay a legacy startup
        # prompt the source already ran; the other launch args carry over.
        if continue_source and not launch_args_set and source.terminal_launch_args:
            fresh_launch_args = without_claude_session_id_arg(source.terminal_launch_args)
            legacy_prompt = claude_legacy_launch_prompt(fresh_launch_args)
            if legacy_prompt is not None and await asyncio.to_thread(
                _user_prompt_in_history, source.id, legacy_prompt
            ):
                fresh_launch_args = fresh_launch_args[1:]
            if fresh_launch_args != source.terminal_launch_args:
                override_launch_args, launch_args_set = fresh_launch_args, True

        if approval_required:
            from omnigent.stores.conversation_store import ROLE_APPROVAL_REQUIRED_LABEL_KEY

            effective_target = dataclasses.replace(
                source,
                agent_id=base_agent.id,
                sub_agent_name=source.sub_agent_name if continue_source else None,
                harness_override=source.harness_override if copy_model_settings else None,
            )
            harness = continuation_harness or await asyncio.to_thread(
                _resolve_harness,
                effective_target,
                agent_store=agent_store,
                agent_cache=agent_cache,
            )
            if switching_agent:
                assert role_target_spec is not None
                override_launch_args = role_permission_args(
                    harness, role_target_spec.executor.config.get("permission_mode")
                )
            else:
                override_launch_args = role_relaunch_args(
                    harness or "", source.labels, source.terminal_launch_args
                )
                mode = source.labels.get(_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY)
                # An unreadable pane (``unknown``) keeps the validated stored args.
                if harness == "claude-native" and mode not in (None, "unknown"):
                    override_launch_args = role_permission_args(harness, mode)
            launch_args_set = True
            extra_labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] = "1"
            if continue_source and continuation_identity_id is not None:
                extra_labels[PROJECT_IDENTITY_LABEL_KEY] = continuation_identity_id
                extra_labels[PROJECT_IDENTITY_PENDING_LABEL_KEY] = "1"

        if launch_args_owner_selected:
            fork_launch_mode = _claude_native_owner_mode_from_args(override_launch_args)
        elif continue_source or (
            # The owner's own fork keeps the owner's remembered choice, as a continuation does.
            not switching_agent
            and (
                permission_store is None
                or await asyncio.to_thread(
                    session_owner_id, conversation_store, permission_store, source
                )
                == user_id
            )
        ):
            fork_launch_mode = _remembered_claude_continuation_mode(
                source.labels,
                override_launch_args if launch_args_set else source.terminal_launch_args,
            )
        else:
            fork_launch_mode = None
        if fork_launch_mode is not None:
            extra_labels[_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY] = fork_launch_mode
        # Written after the drop rules, so the continuation keeps its cap whatever they drop.
        if continuation_cap is not None:
            extra_labels[_TURN_LEVEL_CAP_LABEL] = str(continuation_cap)

        # Side chats use the source for shared-runner routing and stay hidden
        # from the sidebar while appearing in the Workspace rail.
        if body.side_chat:
            extra_labels[SIDE_CHAT_LABEL_KEY] = "1"
            extra_labels[SIDE_CHAT_SOURCE_LABEL_KEY] = source_id
            # The anchor for the parent's "N side chats" link, recorded only when the
            # caller names a response. An unknown `up_to_response_id` is rejected by
            # the fork itself, so it is recorded as given.
            if body.up_to_response_id is not None:
                extra_labels[SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY] = body.up_to_response_id

        # A managed fork's chosen sandbox host id is born with the row, as on a
        # create: the caller routes the fork by it until its host binds, so no
        # read of the row may miss it. The source's own id was dropped above.
        if body.host_type == "managed" and body.host_id is not None:
            from omnigent.server.managed_hosts import REQUESTED_HOST_ID_LABEL_KEY

            extra_labels[REQUESTED_HOST_ID_LABEL_KEY] = body.host_id
        # A fork staying in the source's sandbox keeps what its relaunch
        # re-clones (repositories) and how its host routes.
        if keep_sandbox_labels:
            from omnigent.server.managed_hosts import MANAGED_SANDBOX_LABEL_NAMESPACE

            extra_labels.update(
                (key, value)
                for key, value in source.labels.items()
                if key.startswith(MANAGED_SANDBOX_LABEL_NAMESPACE)
            )

        # When the fork binds a NATIVE target, the native CLI won't replay
        # the copied Omnigent transcript on its own — mark the fork so the
        # runner carries history into the native harness. Same-family: clone
        # the source's native transcript when present, else rebuild from the
        # copied Omnigent items. Cross-family: the source's native transcript
        # is the wrong format, so ALWAYS rebuild from the copied Omnigent
        # items (the converters consume Omnigent's normalized item shape, so
        # the source harness doesn't matter). SDK targets replay the
        # transcript as context regardless, so the marker is inert for them.
        # claude/codex/pi native rebuild the transcript (each rebuilds its
        # resumable session file from the copied items, so all three sit in
        # _FORK_HISTORY_NATIVE_HARNESSES); cursor native instead replays prior
        # turns as a text preamble (its conversation is server-backed, so a
        # local store can't be seeded — fork-only, see
        # _agent_carries_cursor_fork_history). The single FORK_CARRY_HISTORY
        # label drives both; the runner branches on harness.
        target_is_cursor = await asyncio.to_thread(_agent_carries_cursor_fork_history, base_agent)
        target_forks_opencode = await asyncio.to_thread(
            _agent_forks_opencode_native_session, base_agent
        )
        carry_history_into_native = target_is_cursor or await asyncio.to_thread(
            _agent_carries_native_fork_history, base_agent
        )
        if continue_source and not carry_history_into_native:
            carry_history_into_native = continuation_harness in _FORK_HISTORY_NATIVE_HARNESSES
        # The source's native session id is only resumable by a target in the
        # SAME provider family — a Claude target can't clone a Codex rollout.
        # Cross-family, the store must skip the fork-source directive so the
        # runner takes the rebuild path instead of a doomed clone attempt
        # (a failed clone launches fresh, losing history). cursor never clones a
        # native session (server-backed; it carries history via the preamble),
        # so it skips the source directive; opencode keeps it to fork the
        # source session natively. A managed fork gets its OWN fresh sandbox,
        # whose filesystem has no copy of the source's local native rollout,
        # so the clone is likewise doomed — skip the directive so the runner
        # rebuilds from the copied Omnigent items instead.
        resume_source_native_session = (
            (not switching_agent or copy_model_settings)
            and (not target_is_cursor or target_forks_opencode)
            and body.host_type != "managed"
        )

        # On an agent switch, recompute the Web UI presentation labels for
        # the TARGET harness so the clone isn't left in the source's UI mode
        # (e.g. a claude-native source's terminal-first labels would put an
        # SDK clone in terminal mode with a stale interactive terminal).
        # A sub-agent source needs the same recompute even without a switch:
        # its wrapper label marks it as a child with no terminal of its own
        # (the parent owns the tmux pane), which would strand the top-level
        # fork in a child's UI mode. A same-agent fork of a top-level source
        # leaves the copied labels untouched (None).
        presentation_labels = (
            await asyncio.to_thread(_presentation_labels_for_agent, base_agent)
            if switching_agent or source.kind == "sub_agent"
            else None
        )

        # Keep the fork filed in the source's first-class project, but route
        # that inherited (not caller-requested) decision through the same
        # ownership/default chokepoint as a direct create. Forks do not inherit
        # workspace or worktree settings, so explicit nulls preserve those fork
        # semantics. A shared source's foreign project retains the historical
        # terminal behavior: silently leave the fork unfiled.
        fork_project_id = None
        fork_project = None
        from omnigent.server.routes._session_create_validation import (
            resolve_project_session_create,
        )

        source_project_id = source.project_id
        scoped_fork = agent_scope_enabled(request) and not await asyncio.to_thread(
            request.app.state.agent_session_scope.ordinary_fork, request, source
        )
        if scoped_fork:
            source_project_id = await asyncio.to_thread(
                request.app.state.agent_session_scope.project_for_create,
                request,
                source.id,
                None,
                False,
            )

        fork_create_body = (
            ProjectSessionCreateRequest(
                project_id=source_project_id,
                agent_id=base_agent.id,
                workspace=None,
                git=None,
            )
            if source_project_id is not None
            else SessionCreateRequest(
                agent_id=base_agent.id,
                workspace=None,
                git=None,
            )
        )

        try:
            fork_resolution = await resolve_project_session_create(
                body=fork_create_body,
                user_id=user_id,
                project_store=project_store,
            )
        except OmnigentError as exc:
            if scoped_fork or source_project_id is None or exc.code != ErrorCode.NOT_FOUND:
                raise
        else:
            fork_project_id = fork_resolution.project_id
            fork_project = fork_resolution.project

        from omnigent.server.managed_hosts import read_managed_repo_workspaces

        # Explicit workspaces, else workspace, else every repository recorded on the source.
        fork_workspaces: list[str] = []
        if body.host_type == "managed":
            if "workspaces" in fields_set:
                fork_workspaces = list(body.workspaces or [])
            elif workspace_set:
                fork_workspaces = [body.workspace] if body.workspace is not None else []
            else:
                fork_workspaces = read_managed_repo_workspaces(source.labels)

        if factory_admission:
            sandbox_profile = await prepare_profile(
                request,
                body,
                user_id=user_id,
                inherited_session_id=source_id,
                project=fork_project,
                workspaces=fork_workspaces,
            )
            if sandbox_profile is not None and body.host_type == "managed":
                body = body.model_copy(update={"sandbox_provider": sandbox_profile["provider"]})

        # The deep-copied items reference the source's session-scoped file
        # resources by raw file_id (attachment blocks are persisted
        # pre-resolution), but a fork owns none of those rows — its own file
        # endpoints would 404, so the web transcript shows broken
        # attachments and a native transcript rebuild receives the file_id
        # unresolved. Pre-allocate a fork-owned id per source file; the store
        # rewrites the copied items to those ids, and a fork-owned row per id
        # is created right after the fork commits. Each row points at the
        # SOURCE's blob (blob_key), so the fork shares the bytes and copies
        # nothing — reference-counted deletion keeps that blob alive until
        # every referencing row is gone.
        #
        # This is pure metadata: we deliberately do NOT probe the artifact
        # store for each blob (an S3 HEAD / Volumes stat per file is real
        # per-fork latency). A file whose blob happens to be gone yields a
        # fork row that 404s on read — exactly how the source itself already
        # degrades — so a probe would only trade latency for the same outcome.
        fork_file_id_map: dict[str, str] = {}
        fork_source_files: list[StoredFile] = []
        if copy_history and file_store is not None and artifact_store is not None:
            files_after: str | None = None
            while True:
                files_page = await asyncio.to_thread(
                    file_store.list,
                    source_id,
                    limit=min(1000, FORK_CONTINUATION_MAX_FILES + 1)
                    if body.continuation
                    else 1000,
                    after=files_after,
                    order="asc",
                )
                for stored_file in files_page.data:
                    fork_source_files.append(stored_file)
                    fork_file_id_map[stored_file.id] = generate_file_id()
                if body.continuation and len(fork_source_files) > FORK_CONTINUATION_MAX_FILES:
                    # Refused before the fork exists, like the item and grant budgets.
                    raise OmnigentError(
                        f"This session has more than {FORK_CONTINUATION_MAX_FILES} files, "
                        "too many to copy onto a continuation.",
                        code=ErrorCode.INVALID_INPUT,
                    )
                if not files_page.has_more or not files_page.data:
                    break
                files_after = files_page.last_id
            if copied_files is not None:
                copied_files.update(fork_file_id_map)

            from omnigent.inner.native_attachments import uses_filesystem_delivery

            filesystem_sources = [
                stored
                for stored in fork_source_files
                if uses_filesystem_delivery(stored.filename, stored.source_metadata)
            ]
            if filesystem_sources:
                await asyncio.to_thread(
                    _enforce_filesystem_attachment_policy,
                    [stored.filename or "" for stored in filesystem_sources],
                    session_id=None,
                    file_store=file_store,
                    sizes=[stored.bytes for stored in filesystem_sources],
                )

        if body.host_id is not None:
            await _check_requested_host_id(request, body.host_id, user_id)

        if validate_only:
            return None
        # Copied last, after every validation above; the copy row itself is
        # inserted inside fork_conversation's transaction.
        fork_agent_id = base_agent.id
        clone_location: str | None = None
        if needs_own_copy:
            assert artifact_store is not None
            fork_agent_id = generate_agent_id()
            clone_location = await asyncio.to_thread(
                copy_agent_bundle,
                artifact_store,
                base_agent.bundle_location,
                fork_agent_id,
                redacted_name=base_agent.name if redacted_fork else None,
                operator_authored=base_agent.operator_authored,
                cross_user=cross_user,
            )

        async def drop_unused_copy() -> None:
            if clone_location is not None and artifact_store is not None:
                await asyncio.to_thread(
                    _delete_stored_session_bundle_after_failure, artifact_store, clone_location
                )

        # Mac Chrome provenance, read only for a tracked source tree, whatever
        # ``chrome_browser`` reads for this request: a fork by anyone but the source tree's
        # owner holds another person's input.
        forked_by_owner: bool | None = None
        if await asyncio.to_thread(tree_tracked, source, conversation_store):
            forked_by_owner = await asyncio.to_thread(
                _is_session_owner,
                user_id,
                source,
                auth_provider=auth_provider,
                permission_store=permission_store,
            )
        # Passed only for a continuation, so a store that predates it is not asked.
        copy_cap: dict[str, Any] = (
            {"max_copied_items": FORK_CONTINUATION_MAX_ITEMS} if body.continuation else {}
        )
        try:
            new_conv = await asyncio.to_thread(
                conversation_store.fork_conversation,
                source_id,
                title=body.title if kept_title is None else kept_title,
                agent_id=fork_agent_id,
                cloned_agent_name=base_agent.name if clone_location else None,
                cloned_agent_bundle_location=clone_location,
                cloned_agent_description=base_agent.description if clone_location else None,
                copy_model_settings=copy_model_settings,
                # Explicit run-config picks from the fork dialog. Each rides a
                # (value, set-flag) pair so the store can tell "override to
                # None / clear" from "not chosen — inherit". When unset, the
                # store falls back to copy_model_settings / copy_terminal_launch_args.
                override_model_override=None if clear_override_model else override_model,
                override_model_override_set=model_override_set,
                override_reasoning_effort=None if clear_override_effort else override_effort,
                override_reasoning_effort_set=effort_set,
                override_terminal_launch_args=override_launch_args,
                override_terminal_launch_args_set=launch_args_set,
                dropped_label_keys=dropped_label_keys,
                extra_labels=extra_labels,
                # Launch flags are CLI-specific. On an agent switch the fork may
                # bind a different CLI (e.g. claude-code → pi), whose flag set
                # differs — Claude Code's ``--permission-mode`` makes pi exit at
                # launch (unknown option → ``required_terminal_exited``). Only
                # carry the source's launch args on a same-agent fork. An
                # explicit override above supersedes this.
                copy_terminal_launch_args=not switching_agent,
                carry_history_into_native=carry_history_into_native,
                resume_source_native_session=resume_source_native_session,
                presentation_labels=presentation_labels,
                up_to_response_id=body.up_to_response_id,
                before_item_id=before_item_id,
                copy_items=copy_history,
                continue_source=continue_source,
                conversation_id=fork_id,
                project_id=fork_project_id,
                **project_fence_options(getattr(request.app.state, "factory", None), user_id),
                file_id_map=fork_file_id_map,
                created_by=user_id,
                side_chat_parent_id=source.id if body.side_chat else None,
                forked_by_owner=forked_by_owner,
                **copy_cap,
            )
        except LookupError as exc:
            await drop_unused_copy()
            raise OmnigentError(
                f"Session not found: {source_id!r}",
                code=ErrorCode.NOT_FOUND,
            ) from exc
        except ValueError as exc:
            await drop_unused_copy()
            # Store raises ValueError when up_to_response_id names no
            # response in the source conversation (stale client state).
            raise OmnigentError(
                str(exc),
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        except Exception:
            await drop_unused_copy()
            raise

        try:
            await record_profile(request, new_conv.id, sandbox_profile, conversation_store)
        except Exception:
            if clone_location is not None:
                await _delete_unreturned_agent_copy(new_conv.id, fork_agent_id, clone_location)
            raise

        # Create the fork-owned rows the rewritten items now reference —
        # before the fork is announced or returned, so no reader sees the ids
        # dangling. Each row points at the SOURCE's blob (blob_key), so no
        # bytes move: the fork shares the source's artifact and both sessions
        # resolve the same content independently, and the source's
        # source_metadata (e.g. an image's pre-downscale dimensions) is
        # carried so the fork's copy is not left less descriptive than the
        # original. Row creation is best-effort and touches no artifact store:
        # a failed create is logged and skipped — nothing to roll back since
        # no blob was written — so forking never fails on a deleted file, and
        # a source file whose blob is already gone just yields a row that
        # 404s on read, exactly as the source already does.
        #
        # Accepted residual race (not closed here): a source-file/session
        # delete that runs fully concurrently with this fork can pass its
        # own orphan check before the row below is inserted, then delete the
        # shared blob after the fork completes, 404-ing the fork's attachment.
        # Forking a session while deleting its attachments is unlikely enough
        # that we accept it rather than add cross-operation locking or
        # deferred blob GC; the copy-bytes alternative is the fallback if it
        # ever proves to matter.
        if file_store is not None and artifact_store is not None:
            for stored_file in fork_source_files:
                copied_file_id = fork_file_id_map[stored_file.id]
                try:
                    await asyncio.to_thread(
                        file_store.create,
                        filename=stored_file.filename,
                        bytes=stored_file.bytes,
                        content_type=stored_file.content_type,
                        session_id=new_conv.id,
                        file_id=copied_file_id,
                        blob_key=stored_file.blob_key or stored_file.id,
                        source_metadata=stored_file.source_metadata,
                    )
                except Exception:
                    _logger.warning(
                        "failed to create fork file row %s in fork %s of session %s",
                        copied_file_id,
                        new_conv.id,
                        source_id,
                        exc_info=True,
                    )

        # Grant ownership BEFORE scheduling the managed launch, mirroring
        # both create paths: a managed-guard failure (misconfigured server,
        # unconfigured provider) must not leave the just-forked session
        # unowned and thus invisible to the caller.
        if permission_store is not None and user_id is not None and not continue_source:
            await asyncio.to_thread(permission_store.ensure_user, user_id)
            await asyncio.to_thread(permission_store.grant, user_id, new_conv.id, LEVEL_OWNER)
        if continuation_grants is not None:
            # The fork has no grants but the caller's until here, so nobody else can
            # open it before it is shared as the source is.
            await asyncio.to_thread(
                _grant_continuation, permission_store, new_conv.id, continuation_grants
            )
        # Provision in the background with the caller's credentials.
        try:
            if body.host_type == "managed":
                await _schedule_managed_launch(
                    request,
                    session_id=new_conv.id,
                    agent_id=new_conv.agent_id,
                    user_id=user_id,
                    sandbox_provider=body.sandbox_provider,
                    workspaces=fork_workspaces,
                    requested_host_id=body.host_id,
                    launch_read=new_conv,
                )
        finally:
            # Push the forked session to this user's other open tabs — but NOT a
            # side chat: it surfaces only as a Workspace-rail tab, never a sidebar
            # row, so announcing it would leak it into every open sidebar (the
            # real-time path bypasses the list-endpoint's side-chat filter).
            # Pushed once its managed labels are written, as on a create.
            # A continuation is announced once placed, with the source's sharing.
            if not body.side_chat and not continue_source:
                _announce_session_added(user_id, new_conv.id)
            # A side chat is still a session its owner's automations hear of.
            if not continue_source:
                session_triggers.notify("session.created", new_conv.id, occurrence="created")
        # Default-public grant only after the managed launch was accepted (see
        # the create paths). A side chat is a private scratch fork of the
        # caller's own view; a continuation takes its source's sharing instead.
        if (
            user_id is not None
            and not body.side_chat
            and not continue_source
            and not body.continuation
        ):
            await _grant_default_public(
                request.app.state,
                permission_store,
                new_conv.id,
                managed=body.host_type == "managed",
                workspace=new_conv.workspace,
                host_id=new_conv.host_id,
            )

        # The response names the fork's harness, which reads the agent store.
        fork_harness = await asyncio.to_thread(_resolve_harness, new_conv)
        # Bound the response like the GET-session snapshot: newest item page,
        # chronological. Clients navigate by the fork's id and hydrate the
        # transcript via the paged items endpoint, so returning the whole
        # copied history only made the user-blocked response scale with
        # source size.
        if continue_source:
            # The continuation reads only the new session's metadata.
            return _build_session_response(
                new_conv, [], "idle", agent_name=base_agent.name, harness=fork_harness
            )
        fork_items = await asyncio.to_thread(
            conversation_store.list_items,
            new_conv.id,
            limit=100,
            order="desc",
        )
        level = await _get_permission_level(user_id, new_conv.id, permission_store)
        response = _build_session_response(
            new_conv,
            list(reversed(fork_items.data)),
            "idle",
            permission_level=level,
            last_task_error=None,
            agent_name=base_agent.name,
            harness=fork_harness,
        )
        response.side_chat_allowed = await side_chat_allowed(user_id, new_conv.id, new_conv)
        return response

    # ── POST /sessions/{session_id}/managed-host ────────────────

    @router.post(
        "/sessions/{session_id}/managed-host",
        status_code=202,
        # Same snapshot shape as PATCH; responses= advertises it to tooling.
        response_model=None,
        responses={202: {"model": SessionResponse}},
    )
    async def move_session_to_managed_host(
        request: Request,
        session_id: str,
        body: SessionManagedHostRequest,
    ) -> SessionResponse:
        """
        Move an existing session onto a new server-provisioned sandbox.

        The sandbox counterpart of ``POST /v1/hosts/{host_id}/runners``: the
        caller first releases the session's runner (``PATCH`` with
        ``runner_id: ""``), then this claims the session's runner, registers
        the background launch a managed create does, and only then drops the
        old host binding. It returns before the sandbox exists. Until the new
        host binds, the claim keeps any other host from taking the session and
        a message sent meanwhile waits for the launch rather than relaunching
        on the old host.

        A session with no host and no runner (an import, or one a failed move
        left unbound) has nothing to move from, so the same request attaches a
        sandbox instead: no old host is read or detached, and a failed launch
        leaves the session without a host. Only an attach may choose a sandbox
        profile, and only for a session with none saved.

        :param request: The incoming FastAPI request (for auth).
        :param session_id: Session to move, e.g. ``"conv_abc123"``.
        :param body: The validated :class:`SessionManagedHostRequest`.
        :returns: The session snapshot, with ``host_id`` and ``workspace``
            null and ``sandbox_status`` reporting the launch.
        :raises OmnigentError: 403/404 unless the caller owns the session;
            400 for a sub-agent or side chat, a session with no agent, one
            already on a sandbox, a sandbox this server has not configured, or
            a sandbox profile the session can't take;
            409 while a runner is bound, while a sandbox is already starting
            for a session with no host, if the binding changed during the
            move, or if ``body.host_id`` is taken.
        """
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
        )
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        if conv.kind == "sub_agent" or conv.labels.get(SIDE_CHAT_LABEL_KEY) == "1":
            raise OmnigentError(
                "Sub-agents and side chats run on their parent's runner; "
                "move the parent session instead.",
                code=ErrorCode.INVALID_INPUT,
            )
        if conv.agent_id is None:
            raise OmnigentError(
                "Session has no agent binding — cannot start it in a sandbox.",
                code=ErrorCode.INVALID_INPUT,
            )
        if conv.runner_id is not None:
            raise OmnigentError(
                "Session still has a runner bound. Release it first with "
                'PATCH /v1/sessions/{session_id} and {"runner_id": ""}.',
                code=ErrorCode.CONFLICT,
            )
        # With no host or runner there is nothing to move from, so the request
        # attaches a sandbox. A mid-move session also has no host but holds a
        # runner claim, which the check above already refuses.
        attach = conv.host_id is None
        if not attach and conv.workspace is None:
            raise OmnigentError(
                "This session has no host to move from: it is already moving to a "
                "sandbox, or it needs resuming on a machine.",
                code=ErrorCode.CONFLICT,
            )
        if not attach and body.sandbox_profile_id is not None:
            raise OmnigentError(
                "A sandbox profile can only be chosen for a session with no host.",
                code=ErrorCode.INVALID_INPUT,
            )
        previous_host_id, previous_workspace = conv.host_id, conv.workspace
        host_store = getattr(request.app.state, "host_store", None)
        managed_launches = getattr(request.app.state, "managed_launches", None)
        if attach:
            in_flight = managed_launches.get(session_id) if managed_launches is not None else None
            # Best effort: the tracker is per process, the claim below is the guard.
            if in_flight is not None and not in_flight.settled.is_set():
                raise OmnigentError(
                    "A sandbox is already starting for this session.",
                    code=ErrorCode.CONFLICT,
                )
        elif host_store is not None and previous_host_id is not None:
            current_host = await asyncio.to_thread(host_store.get_host, previous_host_id)
            # Nothing would tear the old sandbox down once the session leaves it.
            if current_host is not None and current_host.sandbox_provider is not None:
                raise OmnigentError(
                    "This session already runs in a sandbox; "
                    "moving it to another sandbox is not supported.",
                    code=ErrorCode.INVALID_INPUT,
                )
        sandbox_config = getattr(request.app.state, "sandbox_config", None)
        if (
            not attach
            and sandbox_config is not None
            and sandbox_config.factory_allowed_providers is not None
        ):
            from omnigent.server.auth import RESERVED_USER_LOCAL

            body.sandbox_provider, _ = await asyncio.to_thread(
                sandbox_config.factory_provider,
                body.sandbox_provider,
                user_id or RESERVED_USER_LOCAL,
                conv.project_id,
                moving=True,
            )
        requested_profile = None
        if attach:
            # The launch resolves the provider's default profile for a session
            # with none; a saved profile is immutable, so the provider must match it.
            profile_catalog = getattr(request.app.state, "sandbox_profiles", None)
            saved_profile = (
                await asyncio.to_thread(profile_catalog.get_session_snapshot, session_id)
                if profile_catalog is not None
                else None
            )
            factory_active = None
            if sandbox_config is not None and sandbox_config.factory_allowed_providers is not None:
                factory_active = sandbox_config.factory_project_enabled is not None and (
                    await asyncio.to_thread(
                        sandbox_config.factory_project_enabled, conv.project_id
                    )
                )
            if body.sandbox_provider is None and saved_profile is not None and factory_active:
                body.sandbox_provider = saved_profile["provider"]
            requested_provider = body.sandbox_provider or (
                sandbox_config.default.provider if sandbox_config is not None else None
            )
            if saved_profile is not None and saved_profile["provider"] != requested_provider:
                raise OmnigentError(
                    f"This session already has a sandbox profile for "
                    f"'{saved_profile['provider']}'; attach a sandbox from that provider.",
                    code=ErrorCode.INVALID_INPUT,
                )
            if (
                saved_profile is not None
                and body.sandbox_profile_id is not None
                and body.sandbox_profile_id != saved_profile["id"]
            ):
                raise OmnigentError(
                    f"This session already has the sandbox profile '{saved_profile['id']}', "
                    "which can't be changed.",
                    code=ErrorCode.INVALID_INPUT,
                )
            if (
                saved_profile is not None
                and body.sandbox_profile_id is not None
                and body.sandbox_profile_revision is not None
                and body.sandbox_profile_revision != saved_profile["revision"]
            ):
                # Same answer the catalog gives a stale revision for an unsaved choice.
                raise HTTPException(
                    status_code=409, detail="Sandbox profile changed. Choose a profile again."
                )
            choose_profile = saved_profile is None and body.sandbox_profile_id is not None
            if sandbox_config is not None and factory_active is not None:
                from omnigent.server.auth import RESERVED_USER_LOCAL

                body.sandbox_provider, factory_profile = await asyncio.to_thread(
                    sandbox_config.factory_provider,
                    body.sandbox_provider,
                    user_id or RESERVED_USER_LOCAL,
                    conv.project_id,
                    factory_active=factory_active,
                    catalog=profile_catalog,
                    profile_id=body.sandbox_profile_id if choose_profile else None,
                    profile_revision=body.sandbox_profile_revision if choose_profile else None,
                )
                if choose_profile:
                    requested_profile = factory_profile
            if choose_profile and requested_profile is None:
                if profile_catalog is None:
                    raise OmnigentError(
                        "Sandbox profiles are unavailable", code=ErrorCode.INVALID_INPUT
                    )
                requested_profile = await asyncio.to_thread(
                    profile_catalog.resolve,
                    body.sandbox_profile_id,
                    expected_revision=body.sandbox_profile_revision,
                    provider=body.sandbox_provider,
                    user_id=user_id,
                )
        elif (
            sandbox_config is not None
            and (target_config := sandbox_config.for_provider(body.sandbox_provider)) is not None
            and target_config.manages_profiles
        ):
            # A profiled sandbox binds its profile at session create, which
            # a move doesn't have; refuse before the session is touched.
            raise OmnigentError(
                "This sandbox provider uses sandbox profiles, so a session can't be "
                "moved onto it. Fork the session onto it instead.",
                code=ErrorCode.INVALID_INPUT,
            )
        if conv.family_id is not None and request.app.state.feature_flags.enabled(
            Feature.SIBLING_SESSIONS
        ):
            from omnigent.server.session_families import require_sibling_destination

            await asyncio.to_thread(
                require_sibling_destination,
                request,
                conv.host_id,
                host_id=body.host_id,
                host_type="managed",
            )
        if body.host_id is not None:
            await _check_requested_host_id(request, body.host_id, user_id)

        # The session is claimed with a runner id no runner holds, until the
        # sandbox's runner replaces it. Message handling holds messages for the
        # sandbox while the claim stands.
        from omnigent.server.managed_hosts import new_move_claim

        claim = new_move_claim()
        # The labels this attempt removed, once it has read them; ``None`` until
        # then, so a rollback before that leaves the session's labels alone.
        stale_labels: dict[str, str] | None = None

        async def detach_old_host() -> None:
            # Runs once the launch is visible to message handling, so a message
            # sent from now on waits for the sandbox instead of being dropped.
            cleared = await _settled_write(
                session_id,
                conversation_store.clear_host_binding,
                session_id,
                expected_host_id=previous_host_id,
                expected_runner_id=claim,
                keep_runner=True,
            )
            if cleared.host_id is not None or cleared.runner_id != claim:
                raise OmnigentError(
                    "The session's host or runner changed while moving it. Reload and try again.",
                    code=ErrorCode.CONFLICT,
                )

        registered_launch = None
        if managed_launches is not None:
            in_flight = managed_launches.get(session_id)
            if in_flight is not None and not in_flight.settled.is_set():
                raise OmnigentError(
                    "A sandbox is already starting for this session.", code=ErrorCode.CONFLICT
                )
            managed_launches.begin(session_id)
            registered_launch = managed_launches.get(session_id)
        try:
            # Against the binding the checks above read, so a runner bound or a
            # host changed since, or a concurrent move, makes it fail.
            try:
                held = await _settled_write(
                    session_id,
                    conversation_store.replace_runner_id,
                    session_id,
                    claim,
                    expected_binding=conv,
                )
            except ValueError as exc:
                raise OmnigentError(
                    "The session's host or runner changed while moving it. Reload and try again.",
                    code=ErrorCode.CONFLICT,
                ) from exc
            if getattr(request.app.state, "startup_inputs", None) is not None:
                # Stamp ownership on reset so even a delayed initial failure
                # cannot settle this move while its launch is pending.
                await _settled_write(
                    session_id,
                    conversation_store.set_labels,
                    session_id,
                    {STARTUP_LABEL: "pending", STARTUP_SETTLED_BY_LABEL: claim},
                )
            # An earlier sandbox's repositories and host id would steer this
            # launch's relaunches and routing, so they leave with the old binding.
            stale_labels = {
                key: value for key, value in held.labels.items() if _is_sandbox_launch_label(key)
            }
            for key in stale_labels:
                await _settled_write(session_id, conversation_store.delete_label, session_id, key)
            before_start = None if attach else detach_old_host
            if requested_profile is not None:
                chosen_profile = requested_profile

                async def save_chosen_profile() -> None:
                    # Saved like a create-time selection, so the launch and later
                    # wakes use it. Saved last, because the rollback can't unsave an
                    # immutable profile. A request cancelled here can still leave it
                    # saved without a launch; the rollback frees the session, and a
                    # retry launches on the saved profile.
                    await _settled_write(
                        session_id,
                        request.app.state.sandbox_profiles.bind_session,
                        session_id,
                        chosen_profile,
                    )

                before_start = save_chosen_profile
            await _schedule_managed_launch(
                request,
                session_id=session_id,
                agent_id=conv.agent_id,
                user_id=user_id,
                sandbox_provider=requested_profile["provider"]
                if requested_profile is not None
                else body.sandbox_provider,
                workspaces=[body.workspace] if body.workspace is not None else [],
                requested_host_id=body.host_id,
                held_runner_id=claim,
                before_start=before_start,
                launch_read=conv,
            )
        except BaseException as exc:

            async def roll_back() -> None:
                await _join_move_writes(session_id)
                try:
                    await _roll_back_sandbox_move(
                        request,
                        session_id,
                        host_id=previous_host_id,
                        workspace=previous_workspace,
                        git_branch=conv.git_branch,
                        labels=stale_labels,
                        previous_failure=conv.labels
                        if conv.labels.get(STARTUP_LABEL) == "failed"
                        else None,
                        claim=claim,
                    )
                finally:
                    if (
                        managed_launches is not None
                        and registered_launch is not None
                        and managed_launches.get(session_id) is registered_launch
                    ):
                        managed_launches.finish(session_id)

            if isinstance(exc, asyncio.CancelledError):
                # A cancelled request can't await its own cleanup, so it runs on.
                rollback = asyncio.ensure_future(roll_back())
                _detached_rollbacks.add(rollback)
                rollback.add_done_callback(_detached_rollbacks.discard)
                raise
            await roll_back()
            if isinstance(exc, ConversationNotFoundError):
                raise _session_not_found() from exc
            raise
        _logger.info(
            "Session moving to a managed sandbox",
            extra=debug_event(
                "session_managed_host_requested",
                session_id=session_id,
                previous_host_id=conv.host_id,
                provider=body.sandbox_provider,
            ),
        )
        level = await _get_permission_level(user_id, session_id, permission_store)
        return await _get_session_snapshot(
            conversation_store,
            session_id,
            level,
            agent_store,
            agent_cache,
            liveness_lookup=liveness_lookup,
            include_items=False,
            include_usage=False,
            runner_exit_reports=runner_exit_reports,
            viewer_id=user_id,
            request=request,
        )

    # ── POST /sessions/{session_id}/switch-agent (reserved) ──────
    # Placeholder: in-place agent switching was retired and will return with a
    # new request shape in a future release, so the path stays reserved.
    @router.post("/sessions/{session_id}/switch-agent", include_in_schema=False)
    async def switch_session_agent(session_id: str) -> None:
        """Always 410: switching a session's agent in place is not available."""
        del session_id
        raise HTTPException(
            status_code=410,
            detail=(
                "Switching a session's agent in place is not available. "
                "Fork the session into another agent instead."
            ),
        )

    # ── Continuing a session's work in another session ──────────

    async def _continue_session_in_fork(
        request: Request,
        source: Conversation,
        *,
        before_item_id: str | None,
        command: str,
        title: str,
        notice: Callable[[str], str],
        reason: SupersessionReason,
        prepare: Callable[[], Awaitable[None]] | None = None,
        copy_history: bool = True,
        copied_files: dict[str, str] | None = None,
        acting_user_id: str | None = None,
        prepare_stops_source: bool = False,
        model_override: str | None = None,
        source_agent: Agent | None = None,
    ) -> str:
        """
        Continue *source* in a fork on the same placement, superseding it.

        The fork keeps the source's agent, labels (managed-sandbox ones
        included) and run settings and only the history before
        *before_item_id*. It is bound to the source's host and workspace and
        to its live runner, and the source gets a notice linking to it plus a
        ``session.superseded`` redirect for live viewers. A fork that cannot
        be placed is deleted again. Messages to *source* are refused until
        the redirect is published.

        :param request: The incoming request, whose caller must own *source*.
        :param source: Session to supersede.
        :param before_item_id: First item the fork drops, e.g. ``"msg_abc"``;
            ``None`` keeps the whole history.
        :param command: The slash command being run, e.g. ``"/clear"``, for errors.
        :param title: The fork's title; ``""`` lets its first message name it.
        :param notice: Builds the source's notice from the fork's id.
        :param reason: ``session.superseded`` reason, e.g. ``"clear"``.
        :param prepare: Runs once the request is known to be allowed, before
            the fork exists, e.g. to free the source's live client.
        :param copy_history: ``False`` starts the fork empty, with none of the
            source's items or files; *before_item_id* must then be ``None``.
        :param copied_files: Filled with each source file id and the id of
            the fork's copy.
        :param prepare_stops_source: Allow an active source only when *prepare*
            confirms its runner accepted a Stop before the fork is created.
        :param model_override: Current role model; ``None`` inherits the source.
        :returns: The fork's session id.
        :raises OmnigentError: When the caller does not own *source*, it is a
            sub-agent, a side chat or running a turn, or no runner or host can take the fork;
            ``WRONG_REPLICA`` when its runner is live on another replica.
        """
        user_id = acting_user_id or _get_user_id(request, auth_provider)
        await _require_access_and_level(
            user_id, source.id, LEVEL_OWNER, permission_store, conversation_store
        )
        factory = getattr(request.app.state, "factory", None)
        identity_id = source.labels.get(PROJECT_IDENTITY_LABEL_KEY)
        if identity_id is not None:
            identity = (
                await asyncio.to_thread(
                    factory.identities.get_identity, source.project_id, identity_id
                )
                if factory is not None
                and factory.may_be_enabled()
                and source.project_id is not None
                else None
            )
            if (
                (identity is not None and identity.active_session_id != source.id)
                or (factory is None and source.project_id is not None)
                or PROJECT_IDENTITY_PENDING_LABEL_KEY in source.labels
            ):
                raise OmnigentError(
                    "Role continuation source is no longer active", code=ErrorCode.CONFLICT
                )
            if identity is None:
                identity_id = None
        if reason == "role_restart" and identity_id is None:
            raise OmnigentError(
                "Role continuation source is no longer active", code=ErrorCode.CONFLICT
            )
        if source.kind == "sub_agent":
            raise OmnigentError(
                f"{command} is only available in a top-level session.",
                code=ErrorCode.INVALID_INPUT,
            )
        # A side chat rides its source's runner with no host of its own, so a
        # fork (which drops the side-chat labels) would have no placement.
        if source.labels.get(SIDE_CHAT_LABEL_KEY) == "1":
            raise OmnigentError(
                f"{command} isn't available in a side chat.",
                code=ErrorCode.INVALID_INPUT,
            )
        if _session_is_moving(source.id):
            raise OmnigentError(
                f"This chat is already moving to a new session; wait before running {command}.",
                code=ErrorCode.CONFLICT,
            )
        # An input still reaching its runner counts as a running turn, whatever
        # status the session shows (a failed one can be recovering).
        status = _session_status_from_cache(source.id, source.live_status)
        if _session_is_starting(source.id) or (
            status == "running" and not (prepare is not None and prepare_stops_source)
        ):
            raise OmnigentError(
                f"Stop the current turn before running {command}.",
                code=ErrorCode.INVALID_INPUT,
            )
        # Held, with no await since the checks above, until viewers are
        # redirected: messages arriving meanwhile are refused, not run here.
        moving = contextlib.ExitStack()
        moving.enter_context(_mark_session_moving(source.id))

        async def move() -> str:
            with moving:
                from omnigent.server.routes.sessions.routes_events import (
                    _raise_if_runner_on_another_replica,
                )

                # A saved startup input still to be delivered is a turn waiting to
                # start. Checked once moving, so no new one can be saved meanwhile.
                from omnigent.server.startup_inputs import session_inputs

                startup = session_inputs(request.app)
                if startup is not None and await startup.has_undelivered(source.id):
                    raise OmnigentError(
                        f"Wait for this session's first message to start before running {command}.",
                        code=ErrorCode.INVALID_INPUT,
                    )
                runner_online = (
                    source.runner_id is not None
                    and runner_router is not None
                    and runner_router.runner_is_online(source.runner_id)
                )
                if not runner_online and source.runner_id is not None:
                    # A runner live on another replica is not offline: re-address there
                    # rather than continue without it.
                    await _raise_if_runner_on_another_replica(
                        source, request.app.state, conversation_store
                    )
                host_bound = source.host_id is not None and source.workspace is not None
                runner_offline = OmnigentError(
                    f"Can't run {command} while this session's runner is offline. "
                    "Reconnect the session (send a message to wake it), then try again.",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
                if not runner_online and not host_bound:
                    raise runner_offline
                fork_request = (
                    SessionForkRequest(model_override=model_override)
                    if model_override is not None
                    else SessionForkRequest()
                )
                fork_options: dict[str, Any] = {
                    "kept_title": title,
                    "before_item_id": before_item_id,
                    "keep_sandbox_labels": True,
                    "copy_history": copy_history,
                    "continue_source": True,
                    "continuation_identity_id": identity_id,
                    "acting_user_id": acting_user_id,
                }
                if prepare is not None:
                    # Refuse before the source's live client is freed, so a clear
                    # that can't continue leaves it untouched.
                    # A restart's prepared agent replaces this first load only.
                    await _fork_session(
                        request,
                        source.id,
                        fork_request,
                        validate_only=True,
                        source_agent=source_agent,
                        **fork_options,
                    )
                profile_catalog = getattr(request.app.state, "sandbox_profiles", None)
                if host_bound and profile_catalog is not None:
                    await asyncio.to_thread(
                        profile_catalog.require_session_host,
                        source.id,
                        source.host_id,
                        bind=False,
                    )
                if prepare is not None:
                    await prepare()

                # Chosen up front so a failure anywhere after the fork is
                # written, inside the fork call included, can remove it by id.
                fork_id = generate_conversation_id()
                runner_bound = runner_online
                runner_initialized = False
                # Set once the fork is sent to the runner, which may set it up
                # (or still be doing so) even when the bind then fails.
                runner_dispatched = False
                try:
                    fork = await _fork_session(
                        request,
                        source.id,
                        fork_request,
                        fork_id=fork_id,
                        copied_files=copied_files,
                        **fork_options,
                    )
                    assert fork is not None
                    if reason == "role_restart" and (
                        fork.project_id != source.project_id
                        or fork.labels.get(PROJECT_IDENTITY_LABEL_KEY) != identity_id
                    ):
                        raise OmnigentError(
                            "Role continuation lost its identity", code=ErrorCode.CONFLICT
                        )
                    if identity_id is not None:
                        assert factory is not None
                        bound = await asyncio.to_thread(
                            factory.identities.set_active_session,
                            source.project_id,
                            identity_id,
                            fork.id,
                            expected=source.id,
                        )
                        if not bound:
                            raise OmnigentError(
                                "Role continuation source is no longer active",
                                code=ErrorCode.CONFLICT,
                            )
                    # The same conversation continues there, and every live viewer
                    # of the source is redirected to it, so it shares as the source
                    # does (no creation default was applied), less any grant the
                    # sharing policy now refuses.
                    await _copy_session_grants(
                        source.id, fork.id, request.app.state, fork.workspace
                    )
                    # Created with no grants of its own, the fork is the caller's
                    # only through the copy: a source deleted meanwhile had none.
                    try:
                        await _require_access_and_level(
                            user_id, fork.id, LEVEL_OWNER, permission_store, conversation_store
                        )
                    except OmnigentError as exc:
                        raise OmnigentError(
                            f"This session was deleted or changed hands during {command}.",
                            code=ErrorCode.CONFLICT,
                        ) from exc
                    if host_bound:
                        assert source.host_id is not None
                        # The fork was born on the host under its row lock, so a
                        # delete of the source from here on keeps it; a host torn
                        # down first was not copied and leaves the fork unplaced.
                        if fork.host_id != source.host_id:
                            raise OmnigentError(
                                f"This session's host went away during {command}; try again.",
                                code=ErrorCode.CONFLICT,
                            )
                        if profile_catalog is not None:
                            # Adopt and reauthorize the sandbox's accepted profile
                            # now, so the fork can wake it even with no runner.
                            await asyncio.to_thread(
                                profile_catalog.require_session_host, fork.id, source.host_id
                            )
                    if runner_online:
                        assert source.runner_id is not None and runner_router is not None
                        runner_dispatched = True
                        try:
                            await _update_session(
                                request,
                                fork.id,
                                UpdateSessionRequest(runner_id=source.runner_id),
                                include_usage=False,
                                # Copied history is context, even when its last item
                                # looks like an interrupted turn to crash recovery.
                                suppress_recovery_turn=True,
                                acting_user_id=acting_user_id,
                            )
                        except Exception:
                            if runner_router.runner_is_online(source.runner_id):
                                raise
                            runner_bound = False
                        else:
                            runner_initialized = True
                            # The bind tolerates a runner gone before its client
                            # lookup, so confirm the placement it reports.
                            runner_bound = runner_router.runner_is_online(source.runner_id)
                        if not runner_bound:
                            # The runner left after the check. One now on another
                            # replica is re-addressed; a host-bound fork otherwise
                            # relaunches on its host, as with an offline runner.
                            await _raise_if_runner_on_another_replica(
                                source, request.app.state, conversation_store
                            )
                            if not host_bound:
                                raise runner_offline
                            if runner_initialized:
                                # Drop the binding to the vanished runner, so the
                                # fork relaunches on its host like an offline one.
                                await asyncio.to_thread(
                                    conversation_store.clear_runner_id, fork.id
                                )
                    if runner_bound and host_bound:
                        # As native /clear does: the fork now holds the runner, so
                        # stopping or archiving the source must not stop it. The
                        # source keeps its host and resumes on a relaunched runner.
                        try:
                            await _update_session(
                                request,
                                source.id,
                                UpdateSessionRequest(runner_id=""),
                                include_usage=False,
                                acting_user_id=acting_user_id,
                            )
                        except OmnigentError as exc:
                            # A source deleted meanwhile has nothing left to detach.
                            if exc.code != ErrorCode.NOT_FOUND:
                                raise
                    if identity_id is not None:
                        assert factory is not None
                        await asyncio.to_thread(factory.finish_identity_session_start, fork.id)
                        if reason == "role_restart":
                            current_identity = await asyncio.to_thread(
                                factory.identities.get_identity, source.project_id, identity_id
                            )
                            current_project = await asyncio.to_thread(
                                factory.project, source.project_id, refresh_gate=False
                            )
                            successor = (
                                await asyncio.to_thread(
                                    factory.live_identity_session,
                                    current_project,
                                    current_identity,
                                    read_only=True,
                                )
                                if current_project is not None and current_identity is not None
                                else None
                            )
                            if (
                                successor is None
                                or successor.id != fork.id
                                or (
                                    host_bound
                                    and (successor.host_id, successor.workspace)
                                    != (source.host_id, source.workspace)
                                )
                                or (runner_bound and successor.runner_id != source.runner_id)
                            ):
                                raise OmnigentError(
                                    "Role continuation is no longer active",
                                    code=ErrorCode.CONFLICT,
                                )
                except Exception:
                    if identity_id is not None:
                        assert factory is not None
                        try:
                            await asyncio.to_thread(
                                factory.identities.set_active_session,
                                source.project_id,
                                identity_id,
                                source.id,
                                expected=fork_id,
                            )
                        except Exception:
                            _logger.warning(
                                "Failed to restore the role after continuation", exc_info=True
                            )
                    # Leave no fork for a retry to duplicate, nor its runner session.
                    if runner_dispatched:
                        await _release_unreturned_runner_session(
                            fork_id, dataclasses.replace(source, id=fork_id)
                        )
                    agent_copy = await _unreturned_fork_agent_copy(fork_id, source.agent_id)
                    await _delete_unreturned_session(fork_id)
                    if agent_copy is not None:
                        await _delete_unreturned_agent_copy(
                            fork_id, agent_copy.id, agent_copy.bundle_location
                        )
                    await _release_unreturned_fork_host(
                        request, source.host_id if host_bound else None
                    )
                    raise
                await _stop_superseded_loops(source.id, conversation_store)
                # Placed and shared as the source is: now the owner's tabs list it.
                _announce_session_added(user_id, fork.id)
                session_triggers.notify("session.created", fork.id, occurrence="created")

                # Best-effort, as for native supersession: the fork already holds the
                # work, so a lost notice must not strand it unreturned.
                try:
                    await _persist_external_conversation_item(
                        source.id,
                        source,
                        SessionEventInput(
                            type=_EXTERNAL_CONVERSATION_ITEM_TYPE,
                            data={
                                "item_type": "message",
                                "item_data": {
                                    "role": "assistant",
                                    "agent": fork.agent_name or "assistant",
                                    "content": [{"type": "output_text", "text": notice(fork.id)}],
                                },
                            },
                        ),
                        conversation_store,
                    )
                except Exception:
                    _logger.warning(
                        "Failed to persist the %s supersession notice; old_session=%s new_session=%s",
                        command,
                        source.id,
                        fork.id,
                        exc_info=True,
                        extra={"session_id": source.id},
                    )
                _publish_session_superseded(source.id, fork.id, reason=reason)
                _logger.info(
                    "Session superseded by %s",
                    command,
                    extra=debug_event(
                        "session_superseded",
                        session_id=source.id,
                        target_session_id=fork.id,
                        command=command,
                        runner_bound=runner_bound,
                    ),
                )
                return fork.id

        # Shielded: once allowed, the move runs to its end (placed, or rolled
        # back) even if the request is cancelled, e.g. by a client disconnect,
        # so a cancellation never strands a half-made successor; meanwhile the
        # move guard refuses a retry.
        return await _finish_despite_cancellation(
            move(), name=f"continue-{source.id}", store=conversation_store
        )

    async def _join_source_family(fork_id: str, source_id: str, user_id: str) -> None:
        """Seat a role's replacement in its source's family, beside the role's workers."""
        try:
            await asyncio.to_thread(
                conversation_store.set_session_nest, fork_id, source_id, user_id=user_id
            )
        except Exception:
            # The replacement already holds the work; it then lists on its own.
            _logger.warning(
                "Replacement role session did not join its source's family",
                exc_info=True,
                extra={"session_id": source_id, "replacement_session_id": fork_id},
            )

    async def replace_role_session(
        request: Request,
        source: Conversation,
        user_id: str,
        claim: Callable[[], Awaitable[bool]],
        revalidate: Callable[[], Awaitable[Conversation]],
        release: Callable[[], Awaitable[None]],
        resolve_launch: Callable[[Conversation], Awaitable[tuple[str | None, Agent | None]]],
    ) -> tuple[str, bool]:
        """Stop a role session, continue it in a fork, then archive the source."""

        async def stop_source() -> None:
            stop = getattr(request.app.state, "role_session_stop", None)
            if stop is None:
                raise OmnigentError(
                    "Restart isn't available without the in-process session lifecycle",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            await stop(request, source.id, user_id)

        async def replace() -> tuple[str, bool]:
            claimed = False
            try:
                # A role restart has no response of its own.
                with activity_log(
                    "session.continued", request=request, reason="role_restart"
                ) as activity:
                    if not await claim():
                        raise OmnigentError(
                            "The role session changed; retry", code=ErrorCode.CONFLICT
                        )
                    claimed = True
                    source = await revalidate()
                    activity.conversation = source
                    model_override, source_agent = await resolve_launch(source)

                    async def stop_and_revalidate() -> None:
                        await revalidate()
                        await stop_source()
                        await revalidate()

                    fork_id = await _continue_session_in_fork(
                        request,
                        source,
                        before_item_id=None,
                        command="restart",
                        title=source.title or "",
                        notice=supersession_notice_text,
                        reason="role_restart",
                        prepare=stop_and_revalidate,
                        copy_history=True,
                        acting_user_id=user_id,
                        prepare_stops_source=True,
                        model_override=model_override,
                        source_agent=source_agent,
                    )
                    activity.session_id = fork_id
                    if source.family_id is not None:
                        await _join_source_family(fork_id, source.id, user_id)
                    try:
                        archived = await archive_session_for_person(request, user_id, source.id)
                    except Exception:
                        archived = False
                        _logger.warning(
                            "Replacement role session is ready but its source was not archived",
                            exc_info=True,
                            extra={"session_id": source.id, "replacement_session_id": fork_id},
                        )
                return fork_id, archived
            finally:
                if claimed:
                    await release()

        return await _finish_despite_cancellation(replace(), name=f"replace-role-{source.id}")

    if register_role_session_replace is not None:
        register_role_session_replace(replace_role_session)

    async def clear_session_into_fresh_session(
        request: Request,
        source: Conversation,
        release_source: Callable[[], Awaitable[None]],
    ) -> str:
        """
        Continue *source* in a fresh session on the same placement.

        Used for claude-sdk ``/clear``: the SDK replays the Omnigent
        transcript whenever its client restarts, so clearing in place would
        bring the old context back.

        :param request: The incoming request, whose caller must own *source*.
        :param source: Session being cleared.
        :param release_source: Frees the source's live client; runs only once
            the clear is allowed.
        :returns: The new session's id.
        """
        return await _continue_session_in_fork(
            request,
            source,
            before_item_id=None,
            command="/clear",
            # Untitled, so the first message names it like any new chat.
            title="",
            notice=supersession_notice_text,
            reason="clear",
            prepare=release_source,
            # Decided as the fork commits, so items a concurrent write adds
            # meanwhile stay behind too.
            copy_history=False,
        )

    # ── POST /sessions/{session_id}/rewind ──────────────────────

    @router.post("/sessions/{session_id}/rewind", response_model=SessionRewindResponse)
    async def rewind_session(
        request: Request,
        session_id: str,
        body: SessionRewindRequest,
    ) -> SessionRewindResponse:
        """
        Rewind a Claude session to just before one of its prompts.

        Forks the session with the history before ``body.item_id`` onto the
        same host, workspace and runner, links the source to the fork, and
        redirects live viewers there. The source keeps its full history. A
        claude-native fork rebuilds Claude's transcript from the kept items.
        Advertised by ``GET /v1/info`` ``session_rewind``.

        :param request: The incoming FastAPI request (for auth).
        :param session_id: Session to rewind, e.g. ``"conv_abc123"``.
        :param body: The prompt to rewind to.
        :returns: The new session id and the chosen prompt's text.
        :raises OmnigentError: 400 for a harness without ``/rewind``, an item
            that is not one of the session's prompts, a sub-agent, or a
            running turn; 403/404 when the caller does not own the session;
            503 when neither its runner nor its host can take the fork.
        """
        with activity_log(
            "session.continued",
            http_status=200,
            request=request,
            body=body,
            reason="rewind",
        ) as activity:
            user_id = _get_user_id(request, auth_provider)
            access = await _require_access_and_level(
                user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
            )
            conv = access.conversation or await asyncio.to_thread(
                conversation_store.get_conversation, session_id
            )
            if conv is None:
                raise _session_not_found()
            activity.conversation = conv
            harness = await asyncio.to_thread(
                _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
            )
            native = _native_coding_agent_for_session(conv)
            if harness not in _REWIND_HARNESSES and (
                native is None or native.harness not in _REWIND_HARNESSES
            ):
                raise OmnigentError(
                    "/rewind is not available for this session type.",
                    code=ErrorCode.INVALID_INPUT,
                )
            prompt = await asyncio.to_thread(_rewind_prompt, conv.id, body.item_id)
            copied_files: dict[str, str] = {}
            new_session_id = await _continue_session_in_fork(
                request,
                conv,
                before_item_id=body.item_id,
                command="/rewind",
                title=conv.title or "",
                notice=lambda new_id: supersession_notice_text(
                    new_id, outcome=REWIND_OUTCOME, link_text=REWIND_LINK_TEXT
                ),
                reason="rewind",
                copied_files=copied_files,
            )
            activity.session_id = new_session_id
            # The rewound session already exists, so a failed lookup costs only
            # the attachments the composer would have restored.
            try:
                attachments = await asyncio.to_thread(
                    _rewind_attachments, new_session_id, copied_files, prompt.content
                )
            except Exception:
                _logger.warning(
                    "Failed to look up the rewound prompt's attachments; "
                    "old_session=%s new_session=%s",
                    conv.id,
                    new_session_id,
                    exc_info=True,
                    extra={"session_id": conv.id},
                )
                attachments = []
            activity.result = SessionRewindResponse(
                session_id=new_session_id,
                prompt="\n".join(
                    part["text"]
                    for part in prompt.content
                    if part.get("type") == "input_text" and isinstance(part.get("text"), str)
                ),
                attachments=attachments,
                attachments_incomplete=len(attachments)
                < sum(
                    part.get("type") in ("input_file", "input_image") for part in prompt.content
                ),
            )
        return activity.result

    def _user_prompt_in_history(session_id: str, prompt: str) -> bool:
        """
        Report whether *prompt* is the exact text of a user message in *session_id*.

        :param session_id: Session to search, e.g. ``"conv_abc"``.
        :param prompt: Text to find, e.g. ``"Fix the parser"``.
        :returns: Whether any user message carries that text block.
        """
        after: str | None = None
        while True:
            page = conversation_store.list_items(
                session_id, limit=1000, after=after, order="asc", type="message"
            )
            for item in page.data:
                if (
                    isinstance(item.data, MessageData)
                    and item.data.role == "user"
                    and any(part.get("text") == prompt for part in item.data.content)
                ):
                    return True
            if not page.has_more or page.last_id is None:
                return False
            after = page.last_id

    def _rewind_prompt(session_id: str, item_id: str) -> MessageData:
        """
        Return *session_id*'s user prompt *item_id*.

        :raises OmnigentError: 400 when the item is not a user prompt there.
        """
        not_a_prompt = OmnigentError(
            "/rewind needs one of this session's prompts.",
            code=ErrorCode.INVALID_INPUT,
        )
        try:
            uuid_to_bytes(item_id)
        except ValueError as exc:
            raise not_a_prompt from exc
        item = conversation_store.get_item(session_id, item_id)
        # Hidden context (``is_meta``), e.g. a loaded skill's body, isn't a
        # prompt the user wrote, so the picker doesn't list it either.
        if (
            item is None
            or not isinstance(item.data, MessageData)
            or item.data.role != "user"
            or item.data.is_meta
        ):
            raise not_a_prompt
        return item.data

    def _rewind_attachments(
        fork_id: str, copied_files: Mapping[str, str], content: list[dict[str, Any]]
    ) -> list[SessionRewindAttachment]:
        """
        Return the files *content* attached, as the fork's copies of them.

        An image or document carried inline as a ``data:`` URI, with no
        stored file, comes back as that URI for the client to upload on send.
        Attachments whose file the fork holds no copy of are left out.

        :param fork_id: The fork continuing the rewound session.
        :param copied_files: Each source file id and the id of the fork's copy.
        :param content: The prompt's content blocks.
        """
        attachments: list[SessionRewindAttachment] = []
        for part in content:
            block_type, file_id = part.get("type"), part.get("file_id")
            if block_type not in ("input_file", "input_image"):
                continue
            if not isinstance(file_id, str):
                is_image = block_type == "input_image"
                inline = part.get("image_url" if is_image else "file_data")
                pattern = _INLINE_IMAGE_URL if is_image else _INLINE_FILE_DATA
                filename = part.get("filename")
                if isinstance(inline, str) and pattern.match(inline):
                    attachments.append(
                        SessionRewindAttachment(
                            type=block_type,
                            image_url=inline if is_image else None,
                            file_data=None if is_image else inline,
                            filename=filename
                            if isinstance(filename, str)
                            else ("image" if is_image else "document"),
                        )
                    )
                continue
            copy_id = copied_files.get(file_id)
            if file_store is None or copy_id is None:
                continue
            copy = file_store.get(copy_id, session_id=fork_id)
            if copy is None:
                continue
            attachments.append(
                SessionRewindAttachment(type=block_type, file_id=copy.id, filename=copy.filename)
            )
        return attachments

    return clear_session_into_fresh_session
