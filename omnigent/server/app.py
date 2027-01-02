"""FastAPI application — main entry point for the omnigent server."""

import asyncio
import contextlib
import contextvars
import gc
import gzip
import hashlib
import json
import logging
import math
import mimetypes
import os
import posixpath
import re
import tarfile
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractContextManager, asynccontextmanager, suppress
from dataclasses import dataclass
from functools import cache, partial
from importlib import import_module
from itertools import batched, groupby
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import httpx
import yaml
from fastapi import Depends, FastAPI, Query, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy.exc import StatementError
from starlette._utils import get_route_path
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import Response
from starlette.routing import Match, Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from omnigent._platform import resolve_repo_symlink
from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.db.account_authority import account_authority_scope
from omnigent.db.envelope import EnvelopeCipherUnavailableError, EnvelopeDecodeError
from omnigent.db.utils import shared_read_scope
from omnigent.debug_logging import (
    add_audit_attrs,
    audit_event_logger,
    current_request_audit_attrs,
    debug_event,
    debug_sink_enabled,
    reset_request_audit_attrs,
    runner_log_scope,
    set_current_request_id,
    set_current_runner_id,
    set_current_session_id,
    set_current_user_id,
)
from omnigent.errors import (
    ErrorCategory,
    ErrorCode,
    ErrorImpact,
    ErrorPhase,
    OmnigentError,
    RateLimitedError,
    WrongReplicaError,
)
from omnigent.extensions import ExtensionPluginState
from omnigent.extensions.assets import (
    ResolvedBundle,
    build_asset_index,
    parse_dev_bundle_overrides,
)
from omnigent.extensions.registry import plugin_state as load_extension_plugin_state
from omnigent.factory import module as factory_module
from omnigent.factory.access import FactoryAccess
from omnigent.factory.background import OwnedProjects
from omnigent.factory.board_scan import BoardScanDelivery
from omnigent.factory.home_router import home_space_router_session
from omnigent.factory.instructions import FactoryInstructionsProvider
from omnigent.factory.notifications import FactoryNotifications, TurnActor
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.session_ids import UUID_SESSION_IDS
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.sharing_policy import SharingPolicyProvider
from omnigent.factory.ticket_activity_forward import TicketActivityForwarder
from omnigent.factory.tools import FactoryTools
from omnigent.harness_plugins import (
    NativeHarnessProvider,
    native_provider_for_key,
)
from omnigent.host.launch_audit import request_client_audit_attributes
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.planes.home_spaces import HomeSpaceReads
from omnigent.planes.routes import iter_effective_routes
from omnigent.resources import examples as _examples_resources
from omnigent.resources import proactive as _proactive_resources
from omnigent.runner.chrome_browser_profile import (
    ChromeBrowserProfileSetup,
    configured_profile_setup,
)
from omnigent.runtime import (
    get_terminal_registry,
    pending_elicitations,
    set_harness_process_manager,
    set_runner_direct_attach_resolver,
    set_runner_router,
    set_runner_ws_factory,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
from omnigent.server import (
    github_pr_status,
    managed_host_keepalive,
    session_journal,
    session_live_state,
    session_pull_requests,
    shutdown_state,
    spaces,
    workflows,
)
from omnigent.server.activity_logging import (
    ServerActivityObserver,
    install_server_activity_observer,
)
from omnigent.server.auth import (
    HTTP_REQUEST_IDENTITY_KEY,
    RESERVED_USER_LOCAL,
    AdminViewMiddleware,
    AuthProvider,
    HttpRequestIdentity,
    SharingMode,
    UnifiedAuthProvider,
    auth_mode,
    authenticate_connection,
    authentication_requires_identity,
    end_http_identity_share,
    env_var_is_truthy,
)
from omnigent.server.background_session_titles import (
    BackgroundSessionTitleCoordinator,
    RunnerBackgroundTitleGenerator,
)
from omnigent.server.background_session_titles import (
    install_coordinator as install_background_title_coordinator,
)
from omnigent.server.client_capabilities import ClientCapabilitiesMiddleware
from omnigent.server.disconnect_evidence import (
    DisconnectEvidence,
    drop_attributes,
    drop_fields,
    note_runner_continued_elsewhere,
    recent_runner_drop,
    record_runner_connection,
    remember_runner_drop,
)
from omnigent.server.feature_flags import (
    DeploymentGate,
    Feature,
    FeatureFlags,
    deployment_gate_enabled,
    factory_enabled,
    factory_ticket_activity_forward_enabled,
    harness_install_enabled,
    resolve_feature_flags,
    serve_feature_flags,
)
from omnigent.server.fork_environment_instructions import ForkEnvironmentInstructionsProvider
from omnigent.server.health_liveness_cache import HealthLivenessReads
from omnigent.server.known_errors import known_exception_error
from omnigent.server.managed_hosts import ManagedSandboxDeployment
from omnigent.server.managed_sandbox_reaper import ManagedSandboxReaper
from omnigent.server.mcp_gateway import McpGatewayBackend
from omnigent.server.mcp_pool import ServerMcpPool
from omnigent.server.openapi_request_bodies import (
    SESSION_CREATE_BODY_MODELS,
    register_component_models,
)
from omnigent.server.openapi_stream_events import install_stream_event_schemas
from omnigent.server.owner_system_prompt import OwnerSystemPromptProvider
from omnigent.server.performance_metrics import (
    ServerMetricsOtelPublisher,
    ServerPerformanceMetrics,
    publish_server_metrics_periodically,
    set_request_duration_for_access_log,
    set_request_id_for_access_log,
    set_request_session_id_for_access_log,
    set_request_user_agent_for_access_log,
)
from omnigent.server.permissions import ProjectSessionAccessMiddleware, session_owner_id
from omnigent.server.preference_requests import DEFAULT_PREFERENCE_POLICY, PreferencePolicy
from omnigent.server.proactive_agent import PROACTIVE_AGENT_NAME, ProactiveProvisioner
from omnigent.server.project_session_cleanup import runner_binding_project
from omnigent.server.routes._host_launch import configure_host_liveness_ttl, routed_slice_key
from omnigent.server.routes._sessions.helpers import runner_tunnel_is_up
from omnigent.server.routes.builtin_agents import create_builtin_agents_router
from omnigent.server.routes.chrome_browser_attach import create_chrome_browser_attach_router
from omnigent.server.routes.chrome_browser_desktop import create_chrome_browser_desktop_router
from omnigent.server.routes.chrome_browser_setup import create_chrome_browser_setup_router
from omnigent.server.routes.comments import create_comments_router
from omnigent.server.routes.default_policies import create_default_policies_router
from omnigent.server.routes.dictation import create_dictation_router
from omnigent.server.routes.extension_assets import create_extension_assets_router
from omnigent.server.routes.extensions import create_extensions_router
from omnigent.server.routes.harnesses import create_harnesses_router
from omnigent.server.routes.imports import create_imports_router
from omnigent.server.routes.inbox_items import create_inbox_items_router
from omnigent.server.routes.main_session import create_main_session_router
from omnigent.server.routes.memory import create_memory_router
from omnigent.server.routes.policy_registry import create_policy_registry_router
from omnigent.server.routes.preferences import create_preferences_router
from omnigent.server.routes.proactive_agent_admin import create_proactive_agent_admin_router
from omnigent.server.routes.proactive_agent_settings import (
    create_proactive_agent_settings_router,
)
from omnigent.server.routes.projects import create_projects_router
from omnigent.server.routes.runner_tunnel import create_runner_tunnel_router
from omnigent.server.routes.scheduled_task_permissions import scheduled_task_sharing_supported
from omnigent.server.routes.scheduled_tasks import create_scheduled_tasks_router
from omnigent.server.routes.session_mcp_servers import create_session_mcp_servers_router
from omnigent.server.routes.session_policies import create_session_policies_router
from omnigent.server.routes.sessions import (
    CLIENT_SESSION_EVENT_TYPES,
    SessionLiveness,
    announce_hosts_changed,
    announce_projects_changed,
    create_sessions_router,
    set_relay_host_offline_probe,
    set_server_host_registry,
    set_server_runner_router,
)
from omnigent.server.routes.sharing import create_sharing_router, sharing_settings_editable
from omnigent.server.routes.space_permissions import stores_space_grants
from omnigent.server.routes.terminal_attach import create_terminal_attach_router
from omnigent.server.routes.usage import create_usage_router
from omnigent.server.routes.user_settings import create_user_settings_router
from omnigent.server.routes.workflow_permissions import stores_workflow_grants
from omnigent.server.runner_session_init import (
    TRANSIENT_REJECTION_STATUSES,
    RunnerSessionInitializer,
    is_session_agent_removed,
    runner_response_error_body,
)
from omnigent.server.scheduled import ScheduledTaskScheduler, session_triggers
from omnigent.server.scheduled.config import ScheduledTaskSchedulerConfig
from omnigent.server.scheduled.dispatch_scheduler import (
    PersistentTaskScheduler,
    ScheduledTaskDispatchHooks,
)
from omnigent.server.seeded_agents import (
    SEEDED_AGENTS_ENV,
    seeded_agent_allowed,
    seeded_agent_allowlist,
)
from omnigent.server.server_config import (
    RESTRICT_TO_AGENT_NAMES_KEY,
    PickerCuration,
)
from omnigent.server.session_instructions import register_session_instructions_provider
from omnigent.server.ws_origin import WebSocketOriginMiddleware
from omnigent.spaces.access import PermissionStoreSpaceAccess, SpaceAccess
from omnigent.spaces.accounts import DeletedAccountSpaces
from omnigent.spaces.ownership import SpaceOwnership
from omnigent.stores import (
    AgentStore,
    ArtifactStore,
    ConversationStore,
    FileStore,
)
from omnigent.stores.comment_store import CommentStore
from omnigent.stores.conversation_store import (
    ConversationNotFoundError,
    SessionActivity,
    SessionConnectivity,
)
from omnigent.stores.host_store import HostStore
from omnigent.stores.inbox_item_store import InboxItemStore
from omnigent.stores.memory_store import MemoryStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.policy_store import PolicyStore
from omnigent.stores.preference_store import PreferenceStore
from omnigent.stores.proactive_agent_settings_store import ProactiveAgentSettingsStore
from omnigent.stores.project_store import ProjectStore
from omnigent.stores.project_store.access import (
    DefaultProjectAccessProvider,
    ProjectAccessProvider,
)
from omnigent.stores.scheduled_task_store import ScheduledTaskStore
from omnigent.stores.scheduled_task_store.dispatch import ScheduledTaskDispatchStore
from omnigent.stores.space_store import SpaceStore
from omnigent.stores.user_settings_store import (
    open_user_settings_store,
    session_owner_title_instructions,
)
from omnigent.tools.builtins.session_message import SESSION_MESSAGE_MAX_CHARS
from omnigent.util.event_loop_watchdog import monitor_event_loop
from omnigent.util.uuid import nonsecret_uuid4_hex

if TYPE_CHECKING:
    from omnigent.db.utils import SchemaOptions
    from omnigent.entities import Agent, Conversation
    from omnigent.inner.native_attachments import FilesystemAttachmentPolicy
    from omnigent.onboarding.acp_auth import AcpAgentEntry
    from omnigent.planes.api import (
        RoleSessions,
        SessionEvents,
        TicketActivityPeer,
        TicketWrites,
        TurnDelivery,
    )

_logger = logging.getLogger(__name__)

_RECONNECT_BINDING_BATCH_SIZE = 128
_HOST_HOLD_SNAPSHOT_BATCH_SIZE = 128
# The ``Retry-After`` a ``RATE_LIMITED`` error sends when the limit gave no hint, and
# the most it sends: 60 s, matching its "try again in a minute".
_RATE_LIMITED_RETRY_AFTER_S = 60


def _rate_limited_retry_after_s(exc: OmnigentError) -> int:
    """
    Return the ``Retry-After`` a ``RATE_LIMITED`` error sends.

    The limit's own hint, rounded up and kept to 1-60 s, so a caller like the CLI's
    retry transport waits out a short limit instead of reporting it.

    :param exc: The ``RATE_LIMITED`` error.
    :returns: Whole seconds, e.g. ``2`` for a 1.2 s hint; 60 when it gave none.
    """
    hint = exc.retry_after_s if isinstance(exc, RateLimitedError) else None
    if hint is None:
        return _RATE_LIMITED_RETRY_AFTER_S
    return max(1, min(_RATE_LIMITED_RETRY_AFTER_S, math.ceil(hint)))


@dataclass(frozen=True)
class _HostOfflineHold:
    """The outcome and turn ownership captured across one host-offline wait."""

    outcome: str
    mid_turn_sessions: frozenset[str]
    session_owners: dict[str, tuple[object, int, str | None, str | None]]


class SmartRoutingSourcesInfo(BaseModel):
    external: bool
    oss: bool


class BrandingLogosInfo(BaseModel):
    main: str | None
    loading: str | None
    favicon: str | None


class BrandingInfo(BaseModel):
    app_name: str | None
    heading: str | None
    logos: BrandingLogosInfo
    powered_by: bool


class PickerInfo(BaseModel):
    """How a deployment curates what the New Chat picker shows.

    Display only: it narrows the picker, never what exists. Every agent stays
    seeded, forkable and reachable through the API.

    :param restrict_to_agent_names: Names the picker may offer; empty means
        the full roster.
    :param default_agent_name: Name a fresh New Chat starts on, or ``None``.
        A user's remembered pick wins over it.
    """

    restrict_to_agent_names: list[str] = []
    default_agent_name: str | None = None


class FilesystemAttachmentsInfo(BaseModel):
    """Which uploads native sessions receive as files, for client-side checks."""

    extensions: list[str]
    all_types: bool


class ServerInfoResponse(BaseModel):
    factory_available: bool = False
    factory_ticket_cleanup: bool = True
    accounts_enabled: bool
    single_user: bool
    login_url: str | None
    needs_setup: bool
    databricks_features: bool
    managed_sandboxes_enabled: bool
    factory_ticket_events_newest_first: bool = False
    durable_initial_input: bool = False
    # Whether this server mounts its built-in user directory (``GET /auth/users``
    # and the routes beside it), which the web app's Members page reads.
    user_directory_available: bool
    # Whether an admin can change any setting on the web app's Sharing page:
    # false when the deployment sets every one of them itself.
    sharing_settings_editable: bool
    ticket_activity_push: bool = False
    factory_project_updates: bool = False
    # Whether the per-project updates socket pushes ``settings_changed`` for ``changes``.
    factory_project_settings_changes: bool = False
    sandbox_provider: str | None
    sandbox_providers: list[str]
    # UI-relevant capability flags per launchable provider, e.g.
    # ``{"agent_sandbox": {"multi_repo": true}}``. The web branches on these
    # (multi-repo picker vs single). Providers absent from the map default off.
    sandbox_provider_capabilities: dict[str, dict[str, bool]] = {}
    # What each launchable provider's unattended runs need from their owner, e.g.
    # ``{"agent_sandbox": "Keep your laptop signed in."}``. The automation form
    # shows the run target's notice. Providers without one are absent.
    sandbox_provider_automation_notices: dict[str, str] = {}
    enabled_connections: list[str]
    sharing_mode: Literal["on", "read_only", "restricted_read_only", "off"]
    public_sharing_enabled: bool
    public_sharing_max_level: Literal["read", "edit"] = "read"
    comment_sharing_enabled: bool
    # Whether a grantee may leave a session shared with them (revoke their own grant).
    session_leave_enabled: bool
    sibling_session_destinations: Literal[
        "current_host", "current_host_or_new_sandbox", "any_host"
    ] = "any_host"
    server_version: str
    smart_routing_enabled: bool
    smart_routing_sources: SmartRoutingSourcesInfo
    features: dict[str, bool]
    harness_install_enabled: bool
    installable_harnesses: list[str]
    # Whether the scheduled-tasks routes are mounted and enabled for this caller.
    automations_enabled: bool = False
    # Whether agents can post to this caller's Inbox (``/v1/inbox/items``).
    inbox_items_available: bool = False
    # Whether ``POST /v1/inbox/items/mark-read`` marks unread items read in bounded
    # batches; a caller repeats it with the returned cursor until that is null.
    inbox_mark_all_read: bool = False
    # Whether the same batch call takes ``dismiss: true`` and closes open
    # (unread or read) items with the ``not_now`` resolution, atomically
    # open-only.
    inbox_dismiss_all: bool = False
    # Whether the deployment offers the proactive agent to this caller; each
    # user's own on/off state is at ``GET /v1/proactive-agent/settings``.
    proactive_agent_available: bool = False
    dictation_available: bool
    # Scheduled tasks accept the optional random-worktree base ref.
    scheduled_task_worktrees: bool = True
    # Scheduled tasks accept ``notifications``; older servers reject the field.
    scheduled_task_notifications: bool = True
    # The archive PATCH accepts ``delete_worktree``; older servers reject it.
    archive_worktree_cleanup: bool = True
    # GET /v1/sessions accepts ``search_scope``; older servers ignore it.
    session_search_scope: bool = True
    # PATCH stores the ``omnigent.muted`` label per viewer; older servers would
    # store it as an ordinary label every collaborator sees.
    session_mute: bool = True
    # POST /v1/sessions stores an ``omnigent.muted`` label the same way; older
    # servers would create the session unmuted, with a stray label.
    session_create_mute: bool = True
    # GET /v1/sessions/projects reports ``config.muted``; older servers drop it,
    # so a saved project mute would never read back.
    project_mute: bool = True
    # Project create accepts Factory intent and validates its runtime target.
    factory_project_runtime_validation: bool = True
    # Factory roles without their own agent or harness inherit the project mode.
    factory_project_permission_modes: bool = True
    # GET /v1/sessions applies ``include_archived`` to ``visibility=mine`` and
    # ``shared``; older servers drop archived rows there.
    session_list_scoped_archives: bool = True
    # Scheduled tasks accept ``session_mode`` and ``session_id``; older servers
    # reject them.
    scheduled_task_session_modes: bool = True
    # Explicit null timezone requests the owner's recorded default; omission stays UTC.
    scheduled_task_default_timezone: bool = True
    # Scheduled tasks accept ``source_session_id``: each run starts from a copy
    # of a session. Older servers reject it.
    scheduled_task_source_sessions: bool = True
    # Scheduled tasks accept ``mcp_services``; older servers reject it.
    scheduled_task_mcp_services: bool = True
    # Scheduled tasks accept ``workflow_id`` and ``workflow_details`` and write the prompt
    # that runs the saved workflow; older servers reject them.
    scheduled_task_workflow_id: bool = True
    # Connected hosts and continued sandbox sessions accept ten-minute schedules.
    scheduled_task_subhour: bool = True
    # A sandbox that starts a new session each run also accepts ten-minute schedules;
    # older servers require an hour.
    scheduled_task_subhour_new_sandbox: bool = True
    # Scheduled tasks accept an explicit ``COUNT=1`` rule that fires once, such as
    # a reminder, and ``first_run_at``. Needs the database scheduler and the
    # ``one_time_automations`` release feature; absent on older servers.
    scheduled_task_one_time: bool = False
    # Scheduled-task runs drop a trigger prompt's ``<!-- omnigent-trigger ... -->`` header
    # before dispatch; older servers would send it to the model.
    scheduled_task_trigger_headers: bool = True
    # ``POST /v1/sessions/{id}/timers`` saves sys_timer_set timers as scheduled tasks,
    # which needs the database scheduler; absent on older servers.
    session_timers: bool = False
    # A ``/loop`` timer replaces the running loop in its session and
    # ``DELETE /v1/sessions/{id}/timers?origin=loop`` stops it; absent on older servers.
    session_loops: bool = False
    session_loop_creation: bool = False
    automation_trigger_poll_minutes: int = 10
    # Longest session message this server delivers; older servers omit it and
    # deliver at most 8,000 characters.
    session_message_max_chars: int = SESSION_MESSAGE_MAX_CHARS
    # Scheduled permissions use the selected native harness's vocabulary.
    scheduled_task_harness_settings: bool = True
    # Session creates accept ``permission_mode``; older servers ignore it.
    session_create_permission_modes: bool = True
    # Session creates accept ``workflow_id``; older servers ignore it.
    session_create_workflow_id: bool = True
    scripted_sessions: bool = False
    # Scheduled tasks accept explicit modes that skip approval; servers that omit
    # this may reject them, so clients hide those modes.
    scheduled_task_approval_skipping_modes: bool = True
    scheduled_task_sandbox_workspaces: bool = True
    # Owner-private families and reuse of the source session's sandbox.
    sibling_sessions: bool = False
    session_nest_moves: bool = False
    # Uploaded-agent sessions accept repository lists and worktree options.
    session_bundle_workspaces: bool = True
    # A managed create or fork accepts ``host_id`` naming its new sandbox host;
    # older servers reject it.
    request_managed_sandbox_host_id: bool = True
    # A managed fork accepts ``workspaces``; older servers reject the field.
    session_fork_workspaces: bool = True
    # A multipart create's metadata accepts ``model_override``; older servers
    # reject it.
    session_bundle_model_override: bool = True
    # POST /v1/sessions/{id}/managed-host moves a session onto a new sandbox;
    # absent on older servers, which clients treat as unsupported.
    move_to_managed_sandbox: bool = False
    # POST /v1/sessions/{id}/managed-host accepts ``sandbox_profile_id`` for a
    # session with no host; older servers reject the field.
    managed_host_sandbox_profile: bool = False
    # User agents (`omnigent agent add`, GET /v1/agents?scope=user); absent on
    # older servers, which clients treat as unsupported.
    agent_install: bool = False
    # GET /v1/agents/{id}; absent on older servers, which clients treat as unsupported.
    agent_detail: bool = False
    # Owner configuration reads and conditional PATCH updates.
    agent_config_edit: bool = False
    # Client event types POST /v1/sessions/{id}/events accepts; empty on older servers.
    session_event_types: list[str] = []
    # A claude-sdk ``clear`` continues in a new session; older servers only clear native
    # sessions, so clients treat absent as unsupported.
    session_claude_sdk_clear: bool = False
    # Declining a non-blocking Codex question card leaves the turn running; older
    # servers interrupt Codex, so the forwarder keeps those questions in the terminal.
    codex_nonblocking_decline: bool = False
    # POST /v1/sessions/{id}/rewind and GET .../items?type=; absent on older servers,
    # which clients treat as unsupported.
    session_rewind: bool = False
    # POST /v1/sessions/{id}/fork accepts ``continuation``; absent or false means a runner
    # must not send it, so a terminal rewind leaves the chat where it is.
    session_fork_continuation: bool = False
    # GET/DELETE /v1/sessions/{id}/pull-requests and SessionListItem.pull_request;
    # absent on older servers, which clients treat as unsupported.
    session_pull_requests: bool = False
    # GET/POST /v1/sessions/{id}/journal and session.journal.appended; absent on
    # older servers, which clients treat as unsupported.
    session_journal: bool = False
    # /v1/workflows, the caller's saved workflows; absent on older servers, which
    # clients treat as unsupported.
    workflows: bool = False
    # Workflows can be shared through ``/v1/workflows/{id}/permissions``, and
    # ``GET /v1/workflows/shared`` lists those shared with the caller: needs
    # ``workflows`` and a store that keeps workflow grants.
    workflow_sharing: bool = False
    # /v1/spaces, with the ``spaces`` feature and a space store; absent on older
    # servers, which clients treat as unsupported.
    spaces: bool = False
    # Spaces can be shared through ``/v1/spaces/{id}/permissions``: needs ``spaces``, the
    # ``space_sharing`` feature and a store that keeps space grants.
    space_sharing: bool = False
    # POST /v1/spaces/{id}/copy makes a copy; needs ``spaces``. Absent on older servers,
    # which clients treat as unsupported.
    space_copy: bool = False
    # The caller's templates and templates shared with them, under New space
    # (/v1/spaces/templates). Needs ``spaces``; sharing a template needs ``space_sharing``.
    # Absent on older servers, which clients treat as unsupported.
    space_templates: bool = False
    # Template pages and their use (/v1/spaces/templates/{id}, .../use). Needs the
    # ``space_sharing`` feature; with it off the routes still serve existing grants and the
    # owner's own templates, but clients offer no template links. Absent on older servers,
    # which offer neither.
    space_template_links: bool = False
    # ``sample_data`` on template use (/v1/spaces/templates/{id}/use). Absent on older
    # servers, which always start a space from a template's sample data.
    space_template_sample_data: bool = False
    # The server can list the spaces shared with a viewer; without it, "Shared with you"
    # holds the spaces the viewer has opened. Absent on older servers (clients treat it as
    # listing).
    space_shared_listing: bool = True
    # The server keeps a space's build description and reports unbuilt spaces as drafts
    # (``draft`` on a space). Absent on older servers, where a client keeps its old cleanup.
    space_drafts: bool = False
    # The server can have spaces shared with the caller at all (Shared with you); absent on
    # older servers, where space_sharing says it.
    space_shared_list: bool = False
    # Space requests carry a routing key (and wrong_replica refusals name one) when the
    # owner cache is on. Absent on older servers, where clients send no key.
    space_routing_key: bool = False
    # GET/PUT /v1/settings/session-title-instructions; absent on older servers,
    # which clients treat as unsupported.
    session_title_instructions: bool = False
    # Smart Routing creates start in automatic review, and the create field
    # ``automatic_approval`` opts one out; absent on older servers, which ignore it.
    smart_routing_automatic_approval: bool = True
    admin_view: bool = False
    # Session comments accept and preserve immutable PR coordinates.
    comment_anchor_metadata: bool = True
    # Absent on older servers, which clients treat as the default extensions.
    filesystem_attachments: FilesystemAttachmentsInfo | None = None
    # Scheduled tasks accept ``project_id``; older servers reject it.
    scheduled_task_projects: bool = False
    # Bounded latest-failure feed for the Inbox.
    scheduled_task_inbox: bool = False
    # Scheduled tasks accept an ``omnigent`` ``trigger_config`` that runs them on
    # Omnigent session/project events (``session_triggers``); older servers reject it.
    scheduled_task_session_triggers: bool = False
    # Grants can be added through ``/v1/scheduled-tasks/{id}/permissions``: needs
    # ``automations_v2`` and a store that keeps them. Listing and removing need only the
    # store, through the API; the automation pages need the flag.
    scheduled_task_sharing: bool = False
    # ``GET /v1/scheduled-tasks/shared`` lists the automations shared with the caller,
    # under the same conditions as ``scheduled_task_sharing``. Older servers that
    # advertise sharing lack the route.
    scheduled_task_shared_with_me: bool = False
    # ``GET /v1/scheduled-tasks/{id}/run-pull-requests``, the PRs of each run, served
    # beside ``session_pull_requests``. Older servers that store session PRs lack it.
    scheduled_task_run_pull_requests: bool = False
    # The Chrome browser tab's profile setup and reset routes, served with the
    # ``chrome_browser`` flag. Older servers lack them.
    chrome_browser_profile_setup: bool = False
    # ``POST /v1/scheduled-tasks/{id}/clone`` copies an automation under a new ID, on
    # the database scheduler (``automations_v2``) only; absent on older servers.
    scheduled_task_clone: bool = False
    # Scheduled tasks accept ``max_retries`` above 0. Needs the database scheduler and
    # the ``automation_retries`` release feature; absent on older servers.
    scheduled_task_retries: bool = False
    # Scheduled tasks accept ``policies``. Needs a policy store and the
    # ``automation_policies`` release feature; absent on older servers.
    scheduled_task_policies: bool = False
    # The ``overlap_mode`` values scheduled tasks accept; more than ``allow`` needs the
    # ``automation_overlap_mode`` release feature. Empty on older servers.
    scheduled_task_overlap_modes: list[str] = Field(default_factory=list)
    # Session PATCH and project create check the agent tool's calling session;
    # absent on older servers, where moves must not run.
    session_move_source_checks: bool = False
    # Every other agent-tool organizing write checks it too: session title, pin
    # and archive, and project rename, icon and delete.
    session_organize_source_checks: bool = False
    # Sub-agent archives check runner ownership and route through inherited hosts;
    # runner tools require this capability before archiving a sub-agent.
    session_archive_runner_checks: bool = False
    # An agent's create that names a project other than its source's project makes a
    # standalone session; older servers refuse it while sibling sessions are on.
    sibling_other_project_standalone: bool = False
    # ``/v1/memory`` is mounted and enabled; the runner offers the memory_* tools only then.
    memory: bool = False
    memory_search: bool = False
    branding: BrandingInfo
    picker: PickerInfo = PickerInfo()


def _resolve_extension_state(
    provided: ExtensionPluginState | None,
) -> ExtensionPluginState:
    """Resolve extensions without allowing catalog discovery to stop the server."""
    if provided is not None:
        return provided
    try:
        return load_extension_plugin_state()
    # Distribution metadata is an external installation boundary. Preserve the
    # rest of the server if global discovery itself fails before per-plugin
    # failure isolation can apply.
    except Exception as exc:
        _logger.warning("could not discover installed extensions (%s)", exc, exc_info=True)
        return ExtensionPluginState(manifests=(), load_errors={"registry": str(exc)})


def _resolve_extension_assets(
    state: ExtensionPluginState,
) -> tuple[dict[str, ResolvedBundle], dict[str, str]]:
    """Resolve bundle snapshots without allowing asset failures to stop the server."""
    try:
        overrides = None
        raw_overrides = os.environ.get("OMNIGENT_EXTENSION_DEV_BUNDLES", "").strip()
        if raw_overrides:
            overrides = parse_dev_bundle_overrides(raw_overrides)
            _logger.warning(
                "using development extension bundle overrides for: %s",
                ", ".join(sorted(overrides)),
            )
        return build_asset_index(state, overrides=overrides)
    except Exception as exc:
        _logger.warning("could not build extension asset index (%s)", exc, exc_info=True)
        return {}, {"registry": str(exc)}


def _server_version() -> str:
    """Return the server version exposed to clients.

    Reads :data:`omnigent.version.VERSION`, the single source of truth shared
    with the CLI and the host/runner hello frames.
    """
    from omnigent.version import VERSION

    return VERSION


def _register_web_mimetypes() -> None:
    """Pin Content-Type for web UI assets regardless of the OS MIME registry.

    Starlette's ``StaticFiles`` derives ``Content-Type`` from
    ``mimetypes.guess_type``. On Windows that consults the registry, where
    ``.js`` is frequently mapped to ``text/plain`` — so the browser refuses to
    execute the SPA's ES modules ("Loading module … was blocked because of a
    disallowed MIME type"). Registering the web types explicitly makes the
    bundled UI serve correctly on every platform and removes the dependency on
    a machine's registry configuration.
    """
    for ext, ctype in (
        (".js", "text/javascript"),
        (".mjs", "text/javascript"),
        (".css", "text/css"),
        (".json", "application/json"),
        (".map", "application/json"),
        (".wasm", "application/wasm"),
        (".svg", "image/svg+xml"),
    ):
        mimetypes.add_type(ctype, ext)


_register_web_mimetypes()

# Default: the SPA bundled into the installed wheel's package data. A deploy
# that ships the SPA outside the wheel (e.g. as loose files in the app source
# tree, to keep the wheel under a per-file size cap) can point here instead via
# OMNIGENT_WEB_UI_DIST, without rebuilding or repackaging.
_WEB_UI_DIST = Path(
    os.environ.get("OMNIGENT_WEB_UI_DIST") or (Path(__file__).parent / "static" / "web-ui")
)
# Static explainer served at "/" when no web UI bundle is present (an API-only
# build, or an install that skipped the web UI). Kept as a file rather than an
# inline string so it doesn't clutter the app definition; it's pure static
# markup with no interpolation. Shipped via package-data in pyproject.toml.
_API_ONLY_LANDING_HTML = Path(__file__).parent / "static" / "api_only_landing.html"
_WEB_UI_HTML_CACHE_CONTROL = "no-cache"
# Who may frame the web UI shell. Extra sources come from OMNIGENT_FRAME_ANCESTORS;
# ``*`` or ``off`` drops the header (CSP ``*`` skips file:// and sandboxed embedders).
_WEB_UI_DEFAULT_FRAME_ANCESTORS = ("'self'", "vscode-webview:", "vscode-file:")
_WEB_UI_FRAME_ANCESTORS_ENV = "OMNIGENT_FRAME_ANCESTORS"
_WEB_UI_FRAME_ANCESTORS_OFF = frozenset({"*", "off"})
_WEB_UI_ASSET_CACHE_CONTROL = "public, max-age=31536000, immutable"
_WEB_UI_STATIC_CACHE_CONTROL = "public, max-age=3600"
# First-segment namespaces that must keep resolving at the origin root: the JSON
# API (`api`, `v1`), auth flows (`auth`, `oauth`), health, `.well-known`,
# FastAPI's built-in docs endpoints (`docs`, `redoc`, `openapi.json`), and the
# SPA's own static-asset mount (`assets`) — a base path of `/assets` would be
# indistinguishable from an already-destripped `/assets/<file>` request under a
# prefix-stripping proxy, double-stripping it into a 404. Doubles as the
# SPA-fallback allowlist and the base-path collision check (see
# `_normalize_base_path` / `_is_web_ui_api_fallback_path`).
_WEB_UI_API_FALLBACK_PREFIXES = frozenset(
    {
        "api",
        "assets",
        "auth",
        "docs",
        "health",
        "oauth",
        "openapi.json",
        "redoc",
        "v1",
        ".well-known",
    }
)

# First segments of the SPA's own top-level routes (web/src/App.tsx). A base
# path colliding with one of these is ambiguous for the frontend's
# `withBasePath` (web/src/lib/basePath.ts): it treats a path already starting
# with the configured base as "already prefixed" to avoid double-prefixing a
# redirect target that genuinely is one (e.g. an already-absolute return_to
# read back from `window.location`). With `--base-path /c`, a share link for
# session `<id>` — the unprefixed app path `/c/<id>` — is misread as already
# under the `/c` base and left unprefixed, producing a dead link instead of
# `/c/c/<id>`. Rejected here rather than made "smarter" client-side: the
# ambiguity is unresolvable in general (a base of `/login` has the same
# problem for the post-login redirect). NOT folded into
# `_WEB_UI_API_FALLBACK_PREFIXES`: unlike that set, these ARE legitimate SPA
# routes that must still fall back to `index.html` when unmatched by a
# static file, just never as a base-path prefix.
_WEB_UI_ROUTE_PREFIXES = frozenset(
    {
        "approve",
        "c",
        "canvas",
        "extensions",
        "inbox",
        "login",
        "members",
        "policies",
        "register",
        "settings",
        "tasks",
        "usage",
    }
)


# RFC 3986 unreserved + path separator. Percent is deliberately excluded:
# BasePathMiddleware matches the configured prefix against ASGI's already
# percent-decoded request path, so an encoded prefix would never match and
# routing would break silently. Reject it at config time instead.
_BASE_PATH_ALLOWED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~/"
)


def _normalize_base_path(value: str | None) -> str:
    """Normalize ``OMNIGENT_WEB_BASE_PATH`` to a leading-slash, no-trailing-slash string.

    ``None``, ``""`` and ``"/"`` all map to ``""`` (root deployment, today's
    behavior). Mirrors the frontend's ``getBasePath`` (``web/src/lib/basePath.ts``)
    so the two agree on the prefix.

    :param value: Raw base path, e.g. ``"/proxy/6767/"`` or ``"proxy/6767"``.
    :returns: Normalized path (``"/proxy/6767"``) or ``""``.
    :raises ValueError: If the path starts with ``//`` (protocol-relative, a
        cross-origin asset/redirect risk) or contains characters outside
        ``_BASE_PATH_ALLOWED`` — quotes, angle brackets, spaces, backslashes,
        percent, etc. The value is spliced into ``index.html`` unescaped, and
        percent-encoding would also fail the decoded-path match in
        ``BasePathMiddleware``.
    """
    if not value:
        return ""
    trimmed = value.strip()
    if trimmed in ("", "/"):
        return ""
    if not trimmed.startswith("/"):
        trimmed = f"/{trimmed}"
    if trimmed.startswith("//"):
        # Protocol-relative (`//evil.example`) spliced into an asset ref would
        # point at another origin; a slash-only value (`//`, `///`) would rstrip
        # to empty and hit an IndexError at `segments[1]` below. Reject both here,
        # before the trailing-slash strip, so misconfiguration fails loud.
        raise ValueError(f"Invalid base path {value!r}: must not start with '//'.")
    trimmed = trimmed.rstrip("/")
    invalid = set(trimmed) - _BASE_PATH_ALLOWED
    if invalid:
        raise ValueError(
            f"Invalid base path {value!r}: only URL path characters "
            f"(letters, digits, '-._~/') are allowed, got {sorted(invalid)!r}."
        )
    segments = trimmed.split("/")
    if "." in segments or ".." in segments:
        # A `.`/`..` segment (`/proxy/../app`) is normalized away by the browser,
        # so the sent path would disagree with the literal prefix the middleware
        # strips. Reject it.
        raise ValueError(f"Invalid base path {value!r}: '.'/'..' segments are not allowed.")
    if segments[1] in _WEB_UI_API_FALLBACK_PREFIXES:
        # A base path whose first segment is a reserved API namespace (`/v1`,
        # `/v1/sessions`, `/auth/...`) makes the strip middleware eat canonical
        # `/{seg}/...` requests, breaking the root-API compatibility guarantee.
        raise ValueError(
            f"Invalid base path {value!r}: first segment {segments[1]!r} collides "
            "with a reserved API route namespace; choose a path outside it."
        )
    if segments[1] in _WEB_UI_ROUTE_PREFIXES:
        # A base path whose first segment names one of the SPA's own routes
        # (`/c`, `/login`, ...) is ambiguous for withBasePath's "already
        # prefixed?" check on the frontend (web/src/lib/basePath.ts): an
        # unprefixed app path like `/c/<id>` (a share link) is
        # indistinguishable from an already-prefixed one under base `/c`, so
        # it is left unprefixed instead of becoming `/c/c/<id>`.
        raise ValueError(
            f"Invalid base path {value!r}: first segment {segments[1]!r} collides "
            "with a top-level app route; choose a path outside it."
        )
    return trimmed


def _rewrite_web_ui_index(html: str, base_path: str) -> str:
    """Rebase the built ``index.html`` for the configured deployment base path.

    The standalone build emits relative asset references (``./assets/...``,
    ``./favicon.svg``) so dynamic code-split chunks resolve via
    ``import.meta.url`` under any path prefix. Relative references break on a
    deep-link refresh, so they are rewritten here to absolute
    ``{base}/assets/...``. With an empty base this yields root-absolute
    ``/assets/...`` — byte-identical in spirit to a non-prefixed deployment.

    When a base path is configured, a small inline script publishes it as
    ``window.__OMNIGENT_BASE_PATH__`` ahead of the entry module so the SPA can
    prefix its own API/WebSocket/navigation URLs (see ``basePath.ts``).

    :param html: Raw built ``index.html`` contents.
    :param base_path: Normalized base path (``""`` or ``"/proxy/6767"``).
    :returns: Rewritten HTML.
    """
    rewritten = html.replace('="./', f'="{base_path}/')
    # Drop the ``<base href="/">`` fallback whenever we rewrite. The asset refs
    # are absolute now, so it is redundant, and keeping it would resolve fragment
    # refs (inline SVG ``url(#id)``, footnote/heading anchors) against the origin
    # root instead of the current document. At root this restores the exact
    # pre-rewrite markup; the source tag stays as a safety net for an older
    # server that serves index.html without this rewrite (version skew).
    rewritten = re.sub(r"<base\b[^>]*>", "", rewritten)
    if base_path:
        # JSON-encode and neutralize any ``</`` so a hostile base path can't
        # break out of the inline script element.
        literal = json.dumps(base_path).replace("</", "<\\/")
        injection = f"<script>window.__OMNIGENT_BASE_PATH__ = {literal};</script>"
        rewritten = rewritten.replace("<head>", f"<head>{injection}", 1)
    return rewritten


def _scope_with_base_path(scope: Scope, base_path: str) -> Scope:
    """Apply the public deployment prefix before Starlette resolves its route path."""
    if base_path and scope["type"] in ("http", "websocket"):
        path = scope.get("path", "")
        if path == base_path or path.startswith(f"{base_path}/"):
            scope = dict(scope)
            scope["path"] = path[len(base_path) :] or "/"
            raw_path = scope.get("raw_path")
            if isinstance(raw_path, (bytes, bytearray)):
                prefix = base_path.encode()
                if raw_path.startswith(prefix):
                    scope["raw_path"] = raw_path[len(prefix) :] or b"/"
            scope["root_path"] = base_path
    return scope


# The desktop sets this on its agent browser views' requests to loopback names
# (``browserViewRegistry.js``). A single-user server treats a credential-less
# request as the local user, so a page an agent drives must not reach it, even
# through another local port such as a dev proxy.
_AGENT_BROWSER_MARKER_HEADER = b"x-omnigent-agent-browser"


class _RejectAgentBrowserMiddleware:
    """Refuse requests from the desktop's agent browser views on a single-user server.

    A server is single-user when it has no auth provider (every request is the
    one user) or runs as the explicit single-user local runtime.
    """

    def __init__(self, app: ASGIApp, *, without_auth_provider: bool) -> None:
        self.app = app
        self.without_auth_provider = without_auth_provider

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket") and any(
            name.lower() == _AGENT_BROWSER_MARKER_HEADER for name, _ in scope.get("headers", ())
        ):
            from omnigent.server.auth import local_single_user_enabled

            if self.without_auth_provider or local_single_user_enabled():
                if scope["type"] == "http":
                    response = JSONResponse(
                        {"detail": "Agent browser requests are refused on this server"},
                        status_code=403,
                    )
                    await response(scope, receive, send)
                else:
                    await send({"type": "websocket.close", "code": 1008})
                return
        await self.app(scope, receive, send)


class _RejectInternalPathsMiddleware:
    """Keep the separate service API out of public routing and static fallback."""

    def __init__(self, app: ASGIApp, base_path: str) -> None:
        self.app = app
        self.base_path = base_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        canonical = posixpath.normpath("/" + path.lstrip("/"))
        private = False
        # Match the base middleware and router in order, without rewriting their scope.
        # Also check normalized input so dot segments cannot hide the private namespace.
        for candidate in (path, canonical):
            candidate_scope = dict(scope, path=candidate)
            routed = _scope_with_base_path(candidate_scope, self.base_path)
            route_paths = [get_route_path(routed)]
            if routed is not candidate_scope:
                # Inner middleware also sees the base-stripped path before routing.
                route_paths.append(routed["path"])
            for route_path in route_paths:
                route_path = posixpath.normpath("/" + route_path.lstrip("/"))
                private |= route_path == "/internal" or route_path.startswith("/internal/")
        if private:
            if scope["type"] == "http":
                response = JSONResponse({"detail": "Not Found"}, status_code=404)
                await response(scope, receive, send)
                return
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
        await self.app(scope, receive, send)


class BasePathMiddleware:
    """Strip a configured public base path prefix from incoming request paths.

    Lets one server work whether the reverse proxy forwards the prefix
    (code-server ``/absproxy/<port>/``, a plain nginx/Traefik subpath) or
    strips it (code-server ``/proxy/<port>/``): when the prefix is present it
    is removed so routing matches the canonical ``/v1/...`` paths, and
    ``root_path`` is set so server-generated URLs stay under the mount. A
    no-op when no base path is configured, or for a request that does not
    carry the prefix (the stripping-proxy case).

    :param app: The wrapped ASGI application.
    :param base_path: Normalized base path (``""`` disables the middleware).
    """

    def __init__(self, app: ASGIApp, base_path: str) -> None:
        self.app = app
        self.base_path = base_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope = _scope_with_base_path(scope, self.base_path)
        await self.app(scope, receive, send)


# Envelope version of GET /.well-known/omnigent.json (see the route for the
# full contract). Bump ONLY for a change a client cannot absorb by ignoring
# what it doesn't recognize: a removed/renamed field, or a changed meaning for
# an existing one. Adding a new field is invisible to older clients and must
# NOT bump this — they read the fields they know and skip the rest.
#
# Clients gate on `>=`, never `==`: a newer server must keep working with an
# older desktop shell.
WELL_KNOWN_MANIFEST_VERSION = 1
_WEB_UI_GZIP_MINIMUM_SIZE = 1024
_DEBBY_AGENT_NAME = "debby"
_POLLY_AGENT_NAME = "polly"
_UNMATCHED_ROUTE_TEMPLATE = "<unmatched>"
_SESSION_PATH_RE = re.compile(r"/v1/sessions/([^/]+)")
# Start rows are skipped for Space RPC calls and action progress polls; failures still log.
_POLLED_ROUTE_TEMPLATES = frozenset(
    {"/v1/spaces/{app_id}/rpc", "/v1/spaces/{app_id}/actions/progress"}
)
# Nginx's nonstandard "client closed request" status: the request was torn
# down before a response could be sent.
_HTTP_CLIENT_CLOSED_REQUEST = 499


def _session_id_from_request(request: Request) -> str | None:
    """Best-effort session id parsed from a ``/v1/sessions/<id>/…`` request path.

    Threaded into exception-handler logs so a 500 on a session route carries its
    conversation id in the debug-logs table. Parsed from the path here (rather
    than the matched route param) because a handler may raise before the id is
    otherwise in scope; the ambient request-scoped session ContextVar bound by
    the middleware (:func:`omnigent.debug_logging.set_current_session_id`) covers
    the non-exception records.
    """
    match = _SESSION_PATH_RE.search(request.url.path)
    return match.group(1) if match else None


# A 422 audit row names each rejected field by its location and pydantic's built-in
# error type, not by the rejected value. Integer indices become "*" and any part that
# isn't identifier-shaped "?"; an identifier-shaped dictionary key is kept as sent.
_VALIDATION_AUDIT_MAX_ERRORS = 8
_VALIDATION_AUDIT_MAX_DEPTH = 12
_VALIDATION_AUDIT_PART_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


def _validation_audit_part(part: object) -> str:
    if isinstance(part, int):
        return "*"
    if isinstance(part, str) and _VALIDATION_AUDIT_PART_RE.fullmatch(part):
        return part
    return "?"


def _validation_audit_errors(errors: Sequence[Any]) -> str:
    """``loc.path:error_type`` for the first few validation errors, ``;``-joined."""
    entries = []
    for error in errors[:_VALIDATION_AUDIT_MAX_ERRORS]:
        if not isinstance(error, Mapping):
            continue
        loc = error.get("loc")
        parts = tuple(loc)[:_VALIDATION_AUDIT_MAX_DEPTH] if isinstance(loc, (list, tuple)) else ()
        path = ".".join(_validation_audit_part(part) for part in parts) or "?"
        entries.append(f"{path}:{_validation_audit_part(error.get('type'))}")
    return ";".join(entries)


def _error_audit_extra(
    request: Request,
    *,
    phase: str = "error",
    **attributes: str,
) -> dict[str, object]:
    """Build the ``extra=`` for an exception-handler log: operation + session id.

    Routing has already happened by the time an exception handler runs, so the
    matched route's name (the handler function, e.g. ``get_session``) is the
    operation. The record keeps its message and stack trace (via ``exc_info``)
    while gaining a queryable ``event_name`` + ``session_id``, correlating it to
    the middleware's ``error`` envelope row.
    """
    route = request.scope.get("route")
    operation = getattr(route, "name", None) or "unmatched"
    attributes.setdefault("method", request.method)
    # Include prefixes are missing from scope["route"].path on fastapi 0.162
    # (see _matched_route_path); the audit row keeps the full template.
    attributes.setdefault("route", _matched_route_path(request) or "<unmatched>")
    request_id = getattr(request.state, "audit_request_id", None)
    if isinstance(request_id, str):
        attributes.setdefault("request_id", request_id)
    return debug_event(
        operation,
        session_id=_session_id_from_request(request),
        phase=phase,
        **attributes,
    )


def _wrong_replica_error_body(request: Request, exc: WrongReplicaError) -> dict[str, Any]:
    """Name the slice key that reaches the replica holding the host's tunnel.

    A request not keyed to the host must resend keyed to it. A request already
    keyed to it missed because the tunnel dialed the default route, so it must
    resend without the key in either form, as first-party clients do.

    :param request: The rejected request; its slice-key header, or the query
        parameter ingress falls back to when the header is empty, is compared
        with the host.
    :param exc: The wrong-replica error naming the host.
    :returns: The ``error`` object: code, message ending in the remedy,
        ``slice_key_header``, and ``slice_key`` to resend with (``None`` to
        resend without the header).
    """
    if routed_slice_key(request) == exc.host_id:
        resend_slice_key = None
        remedy = (
            f"resend without the {OMNIGENT_SLICE_KEY_HEADER} header "
            "or omnigent_slice_key query parameter"
        )
    else:
        resend_slice_key = exc.host_id
        remedy = f"resend with header {OMNIGENT_SLICE_KEY_HEADER}: {exc.host_id}"
    return {
        "code": exc.code,
        "message": f"{exc.message}; {remedy}",
        "slice_key_header": OMNIGENT_SLICE_KEY_HEADER,
        "slice_key": resend_slice_key,
        **({"replay_safe": True} if exc.replay_safe else {}),
    }


# polly's and debby's multi-file bundles are packaged under
# omnigent.resources.examples (see pyproject package-data), so they resolve
# in both a repo checkout and an installed wheel. The presence check in each
# seeder is a safety net.
# resolve_repo_symlink dereferences the packaged symlink on a no-symlink
# Windows checkout (where Git leaves it as a stub text file); a no-op elsewhere.
_DEBBY_BUNDLE_SOURCE = resolve_repo_symlink(Path(_examples_resources.__file__).parent / "debby")
_POLLY_BUNDLE_SOURCE = resolve_repo_symlink(Path(_examples_resources.__file__).parent / "polly")
# Kept out of the package directory so __init__.py and bytecode never enter the bundle hash.
_PROACTIVE_BUNDLE_SOURCE = Path(_proactive_resources.__file__).parent / "bundle"


class _WebSocketMetricsMiddleware:
    """
    ASGI middleware that tracks accepted WebSocket connections.

    :param app: Downstream ASGI app.
    :param metrics: Process-local server metrics tracker.
    """

    def __init__(self, app: ASGIApp, metrics: ServerPerformanceMetrics) -> None:
        """
        Initialize the middleware.

        :param app: Downstream ASGI app.
        :param metrics: Process-local server metrics tracker.
        """
        self._app = app
        self._metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """
        Track an accepted WebSocket for the lifetime of its ASGI scope.

        :param scope: ASGI connection scope, e.g. type ``"websocket"``.
        :param receive: ASGI receive callable.
        :param send: ASGI send callable.
        """
        if scope["type"] != "websocket":
            await self._app(scope, receive, send)
            return

        counted = False

        async def send_with_metrics(message: Message) -> None:
            """
            Count the connection when the route accepts the handshake.

            :param message: ASGI message emitted by the downstream app,
                e.g. ``{"type": "websocket.accept"}``.
            """
            nonlocal counted
            if not counted and message["type"] == "websocket.accept":
                self._metrics.websocket_connected()
                counted = True
            await send(message)

        try:
            await self._app(scope, receive, send_with_metrics)
        finally:
            if counted:
                self._metrics.websocket_disconnected()


class _HttpMetricsMiddleware:
    """
    ASGI middleware that counts each HTTP request and enriches access logs.

    Runs the app inline, so streamed body chunks go straight to ``send``,
    and records completion when the app returns. The access-log line, which
    the server writes at response start, gets the time to response start.
    Completion covers the whole body: request durations, and the in-flight
    count, include the time a stream stays open. The handler runs in this
    middleware's context, so a ContextVar it sets is visible when the end
    event is emitted.

    :param app: Downstream ASGI app.
    :param metrics: Process-local server metrics tracker.
    :param otel: OTel publisher for the request-duration histogram.
    :param auth_provider: Auth provider consulted (best-effort) for the
        request's user id, or ``None`` for unauthenticated servers.
    """

    def __init__(
        self,
        app: ASGIApp,
        metrics: ServerPerformanceMetrics,
        otel: ServerMetricsOtelPublisher,
        auth_provider: AuthProvider | None,
    ) -> None:
        """
        Initialize the middleware.

        :param app: Downstream ASGI app.
        :param metrics: Process-local server metrics tracker.
        :param otel: OTel publisher for the request-duration histogram.
        :param auth_provider: Auth provider consulted (best-effort) for the
            request's user id, or ``None`` for unauthenticated servers.
        """
        self._app = app
        self._metrics = metrics
        self._otel = otel
        self._auth_provider = auth_provider

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """
        Track an HTTP request for the lifetime of its ASGI scope.

        :param scope: ASGI connection scope, e.g. type ``"http"``.
        :param receive: ASGI receive callable.
        :param send: ASGI send callable.
        """
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        await self._record_request_metrics(scope, receive, send)

    async def _record_request_metrics(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        """
        Count one HTTP request and enrich access logs.

        Generates a per-request correlation ID, captures the
        ``User-Agent`` header and session ID from the URL path, and
        stores them in context variables for the Uvicorn access
        formatter. A light :class:`Request` over the live scope supplies
        ``request.state`` (shared with the downstream handler through
        ``scope["state"]``), headers, and the app router that audit-route
        resolution reads; it never pulls ``receive``, so no body bytes
        are consumed here.

        :param scope: ASGI connection scope, e.g. ``GET /health``.
        :param receive: ASGI receive callable.
        :param send: ASGI send callable.
        """
        request = Request(scope, receive)
        request_id = nonsecret_uuid4_hex()
        request.state.audit_request_id = request_id
        set_request_id_for_access_log(request_id)
        set_current_request_id(request_id)
        set_current_runner_id(None)
        set_request_user_agent_for_access_log(
            request.headers.get("user-agent"),
        )
        session_match = _SESSION_PATH_RE.search(request.url.path)
        set_request_session_id_for_access_log(
            session_match.group(1) if session_match else None,
        )
        # Bind the request's authenticated user so debug-log records emitted
        # while handling it are attributed. Request-scoped: each request runs in
        # its own task/context, so concurrent users never see each other's id.
        # Best-effort — attribution must never fail a request. The raw identity
        # (incl. the "local" single-user sentinel) is kept; it is a meaningful
        # queryable value in the debug table.
        try:
            provider = self._auth_provider
            if isinstance(provider, UnifiedAuthProvider) and provider._source == "oidc":
                if provider.cookie_lookup_needs_thread(request):
                    from omnigent.db.account_authority import clear_account_authority

                    clear_account_authority()
                    identity = await asyncio.to_thread(authenticate_connection, provider, request)
                else:
                    identity = authenticate_connection(provider, request)
                scope[HTTP_REQUEST_IDENTITY_KEY] = HttpRequestIdentity(identity, request.url.path)
                # Restore worker context changes on the serving task without another read.
                user_id = provider.get_user_id(request)
            else:
                user_id = provider.get_user_id(request) if provider is not None else None
            set_current_user_id(user_id)
        except Exception:  # noqa: BLE001 — attribution is best-effort
            end_http_identity_share(scope)
            set_current_user_id(None)

        # Resolve the operation + session id from the matched route up front so
        # the audit ``start`` event is named and records emitted while handling a
        # session-scoped request inherit the session id (ambient, from the route
        # ``{session_id}`` param — set to None for non-session routes so no stale
        # value leaks and no non-session route is mis-attributed).
        operation, audit_route, audit_session_id, audit_project_id = _resolve_audit_route(request)
        set_current_session_id(audit_session_id)
        reset_request_audit_attrs()
        client_audit = request_client_audit_attributes(request.headers)
        add_audit_attrs(**client_audit)
        add_audit_attrs(project_id=audit_project_id)
        if operation == "create_session":
            _logger.info(
                "Session creation requested",
                extra=debug_event("session_creation_started", operation="create"),
            )
        # ``post_event`` is hit per streamed chunk (the harness echoes its own
        # output back), so a per-call ``start`` row is pure noise — emit only the
        # end row for it (and the handler suppresses even that for transient
        # types). The Space routes in ``_POLLED_ROUTE_TEMPLATES`` skip it too. Every
        # other operation keeps its real-time ``start``.
        if operation != "post_event" and audit_route not in _POLLED_ROUTE_TEMPLATES:
            _emit_audit_event(
                operation,
                "start",
                session_id=audit_session_id,
                route=audit_route,
                method=request.method,
                request_id=request_id,
                **client_audit,
            )

        failed = False
        status_code: int | None = None
        response_started = False
        started_at = self._metrics.request_started()

        async def send_with_request_id(message: Message) -> None:
            """
            Stamp ``X-Request-Id`` and capture the status on response start.

            :param message: ASGI message emitted by the downstream app,
                e.g. ``{"type": "http.response.start", "status": 200, ...}``.
            """
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                end_http_identity_share(scope)
                status_code = message["status"]
                response_started = True
                # The server formats the access-log line when it receives the
                # response start, so its duration (time to response start, as
                # before) must be set first. ``started_at`` is on the tracker's
                # default ``time.monotonic`` clock.
                set_request_duration_for_access_log(time.monotonic() - started_at)
                # Same stamp the old middleware set on the returned Response's
                # headers, applied to the start message itself. Any downstream
                # value is replaced (the unhandled-exception handler echoes the
                # same request id it read off request.state, so they agree).
                message["headers"] = [
                    (name, value)
                    for name, value in message.get("headers") or []
                    if name.lower() != b"x-request-id"
                ] + [(b"x-request-id", request_id.encode("ascii"))]
            await send(message)

        async def answer_client_closed() -> None:
            """
            Book and answer a request the app ended without a response.

            The downstream app was cancelled mid-flight, or stopped because
            its caller disconnected, before sending anything: a client-gone
            teardown, not a server fault. Book a benign 499 (``failed`` stays
            False) and answer it with a 499, as the former
            ``BaseHTTPMiddleware`` "No response returned." arm did, instead of
            letting the catch-all log it as an unhandled 500.
            """
            nonlocal status_code
            status_code = _HTTP_CLIENT_CLOSED_REQUEST
            _logger.info(
                "Request cancelled before a response was sent "
                "(client disconnect / request teardown): %s %s",
                request.method,
                request.url.path,
            )
            response = Response(
                status_code=_HTTP_CLIENT_CLOSED_REQUEST,
                headers={"X-Request-Id": request_id},
            )
            # The connection may have died mid-answer.
            with contextlib.suppress(Exception):
                await response(scope, receive, send_with_request_id)

        try:
            await self._app(scope, receive, send_with_request_id)
            if status_code is None:
                # E.g. a single-flight poll whose caller left returns unanswered.
                await answer_client_closed()
        except asyncio.CancelledError:
            # A cancellation after the response started keeps the status it
            # captured and propagates. So does a pending cancel request on this
            # task (the server tearing the request down): the connection is
            # gone, and the cancellation propagated through the former
            # middleware untouched too. A bare CancelledError that escaped a
            # handler (an inner task it awaited was cancelled) leaves the
            # caller connected: answer it, without re-raising.
            task = asyncio.current_task()
            if status_code is not None or (task is not None and task.cancelling()):
                raise
            await answer_client_closed()
        except Exception:
            # Only a failure before any response started counts the request
            # as failed. An exception after ``http.response.start`` — a client
            # disconnect mid-stream, a uvicorn send error, a generator or
            # background-task failure — has a committed status, so marking it
            # failed would book a failed request on a 2xx (metrics, the audit
            # END row, session-creation logs). Accounting for those finished at
            # response start, exactly like the old BaseHTTPMiddleware arm.
            if status_code is None:
                failed = True
            raise
        finally:
            end_http_identity_share(scope)
            request_failed = failed or (status_code is not None and status_code >= 500)
            duration_seconds = self._metrics.request_finished(
                started_at=started_at,
                failed=request_failed,
            )
            if not response_started:
                # No response went out yet, e.g. an error the outer error
                # middleware answers after this unwinds.
                set_request_duration_for_access_log(duration_seconds)
            route = request_route_template_for_metrics(request)
            # Handler-attached attributes ride the end event. A handler that
            # learns the session id mid-request (create_session, launch_runner —
            # routes with no {session_id} path param) puts it in the bag, a
            # shared dict (and, running on the same task as the handler, its
            # ContextVar values are visible here too). The bag's session_id
            # becomes the row's column (not an attribute). Other reserved keys
            # are dropped so a handler can never shadow an envelope field or
            # collide with an _emit_audit_event argument (session_id / phase
            # would raise TypeError).
            _bag = current_request_audit_attrs()
            if operation == "create_session":
                creation_failed = failed or status_code is None or status_code >= 400
                # Client rejections are warnings; ERROR tracks server faults.
                creation_server_fault = failed or status_code is None or status_code >= 500
                creation_log = (
                    _logger.error
                    if creation_server_fault
                    else _logger.warning
                    if creation_failed
                    else _logger.info
                )
                creation_log(
                    "Session creation request finished",
                    extra=debug_event(
                        "session_creation_failed"
                        if creation_failed
                        else "session_creation_accepted",
                        session_id=_bag.get("session_id"),
                        runner_id=_bag.get("runner_id"),
                        operation="create",
                        creation_kind=_bag.get("creation_kind", "unknown"),
                        host_type=_bag.get("host_type", "unknown"),
                        create_persistence_ms=_bag.get("create_persistence_ms"),
                        create_identity_ms=_bag.get("create_identity_ms"),
                        create_acl_ms=_bag.get("create_acl_ms"),
                        create_host_launch_ms=_bag.get("create_host_launch_ms"),
                        stage="create_request",
                        status_code=status_code,
                        error_code=(
                            _bag.get("code")
                            or (f"http_{status_code}" if status_code else "request_interrupted")
                        )
                        if creation_failed
                        else None,
                    ),
                )
            # A handler can suppress the whole envelope for this request (e.g. a
            # transient POST /events echo). An error still logs — a failure is
            # never noise, and the exception handler carries the detail.
            if _bag.get("_suppress") and not request_failed:
                pass
            else:
                end_session_id = _bag.get("session_id") or audit_session_id
                _reserved = {
                    "_suppress",
                    "session_id",
                    "phase",
                    "route",
                    "method",
                    "request_id",
                    "status",
                    "duration_ms",
                }
                end_attributes = {k: v for k, v in _bag.items() if k not in _reserved}
                end_attributes.update(
                    route=audit_route,
                    method=request.method,
                    request_id=request_id,
                    status=str(status_code) if status_code is not None else "none",
                    duration_ms=str(round(duration_seconds * 1000)),
                )
                _emit_audit_event(
                    operation,
                    "error" if request_failed else "ok",
                    session_id=end_session_id,
                    **end_attributes,
                )
            # Per-route tally (low-cardinality template key) for offline
            # request-breakdown analysis, e.g. the benchmark harness's
            # per-journey network appendix. Cheap; independent of the OTel path.
            self._metrics.record_route(request.method, route)
            metrics_status_code = _request_status_code_for_metrics(
                status_code,
                failed=failed,
            )
            self._otel.record_request_duration(
                duration_seconds=duration_seconds,
                failed=request_failed,
                method=request.method,
                route=route,
                status_code=metrics_status_code,
            )


def _matched_route_path(request: Request) -> str | None:
    """The matched route's path template, include prefixes applied, or ``None``.

    fastapi 0.162 serves included routers through their original route objects,
    so for those ``scope["route"].path`` lacks the ``include_router(prefix=...)``
    prefix; the prefix-applied view rides the request as the effective route
    context (``scope["fastapi"]["effective_route_context"]``, set by fastapi's
    ``_IncludedRouter._handle_selected``). Older fastapi flattened includes, so
    there ``scope["route"].path`` already carries the prefix. Any route exposing
    a path template counts — websocket routes included — so error audits name
    them rather than ``<unmatched>``.
    """
    route = request.scope.get("route")
    route_path = getattr(route, "path", None)
    if not isinstance(route_path, str):
        return None
    fastapi_scope = request.scope.get("fastapi")
    effective = (
        fastapi_scope.get("effective_route_context") if isinstance(fastapi_scope, dict) else None
    )
    if getattr(effective, "original_route", None) is route:
        # Trust the prefix-applied view only when it describes this very route;
        # read its ``path`` — the template with converters intact, e.g.
        # ``{relative_path:path}``, so pre-routing audit rows, post-routing
        # rows and metric labels agree — from the context's starlette copy
        # first (plain routes and mounts under an include carry their template
        # only there), then the context's own field.
        return (
            getattr(getattr(effective, "starlette_route", None), "path", None)
            or getattr(effective, "path", None)
            or route_path
        )
    return route_path


def request_route_template_for_metrics(request: Request) -> str:
    """
    Return the low-cardinality route template for metrics attributes.

    Prefer the matched Starlette/FastAPI route template over the raw
    URL path so request IDs embedded in paths do not become metric
    label values.

    :param request: Incoming FastAPI request, e.g. ``GET /health``.
    :returns: Route template such as ``"/v1/sessions/{session_id}"``,
        or ``"<unmatched>"`` if no matched route is available.
    """
    return _matched_route_path(request) or _UNMATCHED_ROUTE_TEMPLATE


def _effective_route_views(app: FastAPI) -> Sequence[Any]:
    """The app's routes flattened to prefix-applied views, cached between mutations.

    fastapi 0.162 hides included routes behind markers, so the audit
    middleware needs the flattened view, and rebuilding it per request is
    too costly — hence the cache on ``app.state``. The key is an epoch plus
    the route-list length: the length catches fastapi-native appends
    (``add_api_route``, ``include_router``, ``mount``) with an O(1) check;
    the epoch is the explicit invalidation every non-append route edit
    must bump — production edits routes only inside ``create_app``, which
    ends with a bump, and the plane filter bumps at its direct list edits.
    On older fastapi the route list already is the effective view, so the
    live list is returned uncached.
    """
    router = app.router
    if not hasattr(router, "_get_routes_version"):
        return router.routes
    key = (getattr(app.state, "_route_views_epoch", 0), len(router.routes))
    cached = getattr(app.state, "_effective_route_views", None)
    if cached is not None and cached[0] == key:
        return cached[1]
    views = tuple(iter_effective_routes(router.routes))
    app.state._effective_route_views = (key, views)
    return views


def _bump_route_views_epoch(app: FastAPI) -> None:
    """Invalidate the cached effective-route views after a route change.

    Called after direct ``routes`` list edits, and once at the end of
    ``create_app``; code that changes a served app's routes beyond a plain
    append must call it too, or the audit middleware keeps matching the
    old view.
    """
    app.state._route_views_epoch = getattr(app.state, "_route_views_epoch", 0) + 1


def _resolve_audit_route(request: Request) -> tuple[str, str, str | None, str | None]:
    """Resolve ``(operation, route_template, session_id, project_id)`` before routing.

    ``request.scope["route"]`` is only populated *after* routing (inside
    ``call_next``), so to name the pre-call ``start`` audit event and bind the
    ambient session id we match the request against the app's routes here. The
    operation is the matched route's name (its handler function name, e.g.
    ``create_session``); the session id comes from the matched route's
    ``{session_id}`` path param — never the loose path regex — so a non-session
    route (or ``/v1/sessions`` list) resolves to a null session id. The project
    id likewise comes from the matched route's ``{project_id}`` path param.
    Returns ``("unmatched", "<unmatched>", None, None)`` when nothing matches.
    """
    route_path = get_route_path(request.scope)
    standard_route_types = (Route, APIRoute)
    for route in _effective_route_views(request.app):
        try:
            # Standard misses need neither a child scope nor another routed-path read.
            # Custom route types retain their own matching behavior. Included
            # routes arrive as prefix-applied views (see iter_effective_routes)
            # whose wrapped type is the original route's.
            if (
                type(getattr(route, "route", route)) in standard_route_types
                and route.path_regex.match(route_path) is None
            ):
                continue
            match, child_scope = route.matches(request.scope)
        except Exception:  # noqa: BLE001 — route matching must never fail a request
            continue
        if match is Match.FULL:
            name = getattr(route, "name", None) or "unmatched"
            template = getattr(route, "path", _UNMATCHED_ROUTE_TEMPLATE)
            path_params = child_scope.get("path_params", {})
            return name, template, path_params.get("session_id"), path_params.get("project_id")
    return "unmatched", _UNMATCHED_ROUTE_TEMPLATE, None, None


def _emit_audit_event(
    operation: str,
    phase: str,
    *,
    session_id: str | None,
    **attributes: str,
) -> None:
    """Emit one server audit row (table-only, gated on the debug sink).

    A no-op when the debug-log sink is off, so it costs nothing for OSS / users
    who never enabled it. ``event_name`` is the operation (handler name) and
    ``phase`` / ``route`` / ``status`` / ``duration_ms`` ride as attributes so a
    reader groups by operation and filters by phase.
    """
    if not debug_sink_enabled():
        return
    # Audit logging must never fail a request.
    with suppress(Exception):
        audit_event_logger().info(
            "%s %s",
            operation,
            phase,
            extra=debug_event(operation, session_id=session_id, phase=phase, **attributes),
        )


def _request_status_code_for_metrics(
    status_code: int | None,
    *,
    failed: bool,
) -> int | None:
    """
    Return the HTTP status code to attach to request duration metrics.

    :param status_code: Response status code observed from
        ``call_next``.
    :param failed: Whether the request raised before returning a
        response.
    :returns: The observed status code, ``500`` for an exception
        before response creation, or ``None`` if unavailable.
    """
    if status_code is not None:
        return status_code
    if failed:
        return 500
    return None


def _load_debug_routers(
    module_paths: list[str] | None,
) -> list[tuple[Any, str, list[str]]]:
    """Import each dotted module and collect its ``DEBUG_ROUTERS`` entries.

    Mirrors the ``policy_modules`` load-by-name pattern: a module that fails to
    import (e.g. an out-of-tree ``dev/`` module absent from a production
    install) or lacks a ``DEBUG_ROUTERS`` list is logged and skipped, never
    raised — a stray config key must not take the server down.

    :param module_paths: Dotted module paths naming modules that expose a
        ``DEBUG_ROUTERS`` list of ``(router, prefix, tags)`` tuples. ``None``
        or empty yields no routers.
    :returns: The flattened ``(router, prefix, tags)`` tuples to mount.
    """
    routers: list[tuple[Any, str, list[str]]] = []
    for module_path in module_paths or []:
        try:
            mod = import_module(module_path)
        except ImportError:
            _logger.warning(
                "Failed to import debug router module %s; skipping",
                module_path,
                exc_info=True,
            )
            continue
        entries = getattr(mod, "DEBUG_ROUTERS", None)
        if not isinstance(entries, list):
            _logger.warning(
                "Module %s has no DEBUG_ROUTERS list; skipping",
                module_path,
            )
            continue
        routers.extend(entries)
    return routers


# MCP startup warming moved to runner; see designs/RUNNER_MCP.md.


def _normalize_tarinfo(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo:
    """
    Strip nondeterministic metadata from a tar member header.

    The built-in bundle builders tar a materialized directory whose
    files carry install-time metadata — a fresh wheel install on each
    deploy stamps new mtimes (and may differ in mode bits) even when
    the spec content is identical. Zeroing mtime/ownership and pinning
    a canonical mode makes the tarball a pure function of file paths +
    content, so the bundle's SHA-256 only moves when the spec actually
    changes. That is what lets the seeder skip no-op refreshes across
    redeploys instead of bumping the version every boot. Mode is safe
    to canonicalize because extraction uses ``set_attrs=False`` (see
    ``omnigent.spec.tar_utils.extract_safe``), so on-disk permissions
    don't depend on it.

    :param tarinfo: The tar member header to normalize.
    :returns: The same header with mtime, ownership, and mode pinned.
    """
    tarinfo.mtime = 0
    tarinfo.uid = 0
    tarinfo.gid = 0
    tarinfo.uname = ""
    tarinfo.gname = ""
    tarinfo.mode = 0o755 if tarinfo.isdir() else 0o644
    return tarinfo


def _tar_gz_dir(bundle_dir: Path) -> bytes:
    """
    Pack *bundle_dir* into a deterministic gzipped tarball.

    Identical directory content always yields identical bytes (gzip
    mtime pinned to 0, tar member metadata normalized via
    :func:`_normalize_tarinfo`), so the result is safe to
    content-address.

    :param bundle_dir: Materialized bundle directory to archive,
        e.g. a temp dir containing ``config.yaml``.
    :returns: Reproducible gzipped tarball bytes suitable for the
        artifact store.
    """
    import gzip
    import io

    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tf,
    ):
        # tarfile.add recurses in sorted(os.listdir) order, so member order
        # is stable across machines; _normalize_tarinfo zeroes the metadata.
        tf.add(str(bundle_dir), arcname=".", filter=_normalize_tarinfo)
    return buf.getvalue()


def _ensure_builtin_agent(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
    *,
    name: str,
    bundle_bytes: bytes,
) -> None:
    """
    Register or refresh a built-in template agent from its bundle.

    Content-aware and idempotent. The agent row is keyed by *name*;
    its ``bundle_location`` is content-addressed
    (``"{agent_id}/{sha256}"``):

    - **No existing row** → create it.
    - **Row exists, content hash differs** → store the new bundle and
      update the row in place (keeps the ``agent_id`` stable so task
      history isn't cascade-deleted; bumps ``version`` so the runner's
      version-keyed spec cache re-fetches), then warm-swap the cache.
    - **Row exists, content hash matches** → re-``put`` the bundle if
      the artifact store is missing the blob (self-heals a lost
      bundle), evict the local cache so the next load re-fetches from
      ``bundle_location``, then return.

    The evict on the matching-hash path is a cheap reset of this
    process's entry; :meth:`AgentCache.load` itself rebuilds any entry
    built from another ``bundle_location`` (a lagging replica's cache, or
    a prior boot whose ``replace`` failed after ``update`` succeeded).

    This replaces the old seed-once behavior, which skipped on row
    existence and so served a stale spec after the wheel shipped a new
    one. Mirrors the upsert in :func:`omnigent.cli._register_yaml_bundle`.

    :param agent_store: Store for agent metadata.
    :param artifact_store: Store for agent bundles.
    :param agent_cache: Cache for loaded agent specs; exposes
        ``replace`` and ``evict``.
    :param name: Built-in agent's unique name, e.g. ``"polly"``.
    :param bundle_bytes: Freshly built gzipped tarball of the spec.
    """
    import hashlib

    from omnigent.db.utils import builtin_agent_id

    bundle_hash = hashlib.sha256(bundle_bytes).hexdigest()
    existing = agent_store.get_by_name(name)
    if existing is not None:
        new_loc = f"{existing.id}/{bundle_hash}"
        # Sha-segment compare: legacy rows keep an ``ag_``-prefixed left
        # segment (physical artifact key); only the sha encodes content.
        if existing.bundle_location.rsplit("/", 1)[-1] == bundle_hash:
            # Blob can vanish while the row survives (pruned artifacts, DB
            # restored without the store); re-put so boot self-heals. Keyed on
            # the row's location, not ``new_loc``: this path never rewrites the
            # row, so a legacy ``ag_``-prefixed value is what the loader reads.
            if not artifact_store.exists(existing.bundle_location):
                artifact_store.put(existing.bundle_location, bundle_bytes)
            # Evict so a lagging replica's stale cache reloads the bundle.
            agent_cache.evict(existing.id)
            return
        artifact_store.put(new_loc, bundle_bytes)
        agent_store.update(existing.id, new_loc)
        # Warm-swap, not evict: a bare evict leaves the stale on-disk cache tier.
        # Built-ins are operator-authored template agents, so ${VAR} may expand
        # against the server env.
        agent_cache.replace(existing.id, new_loc, bundle_bytes, expand_env=True)
        _logger.info(
            "Refreshed built-in %s agent %s to bundle %s",
            name,
            existing.id,
            bundle_hash[:12],
        )
        return

    # Name-derived (not random) so it survives a per-pod reseed; see builtin_agent_id.
    agent_id = builtin_agent_id(name)
    bundle_key = f"{agent_id}/{bundle_hash}"
    artifact_store.put(bundle_key, bundle_bytes)
    agent_store.create(agent_id, name, bundle_key)
    agent_cache.evict(agent_id)
    _logger.info("Registered built-in %s agent as %s", name, agent_id)


def _warn_on_empty_picker_restriction(
    agent_store: AgentStore,
    curation: PickerCuration,
    suppressed_agent_names: frozenset[str] = frozenset(),
) -> None:
    """Say so at startup when ``restrict_to_agent_names`` names an agent New Chat cannot offer.

    The restriction is display-only, so a mistyped name, or one
    ``OMNIGENT_SEEDED_AGENTS`` leaves out, fails quietly: the picker simply has
    less in it, or nothing at all. Each name is looked up directly, so the
    check holds however many agents the server has.

    :param agent_store: Store the picker's roster is read from.
    :param curation: The configured curation; checked only when it restricts.
    :param suppressed_agent_names: Packaged agents ``OMNIGENT_SEEDED_AGENTS``
        leaves out; seeded, but never offered.
    """
    if not curation.restricted:
        return
    names = curation.restrict_to_agent_names
    try:
        missing = [name for name in names if agent_store.get_by_name(name) is None]
    except Exception:  # noqa: BLE001 — a store hiccup must not stop startup
        _logger.warning("could not check %s against the agent roster", RESTRICT_TO_AGENT_NAMES_KEY)
        return
    suppressed = [name for name in names if name in suppressed_agent_names and name not in missing]
    if suppressed:
        # The env var wins: it decides what the server offers at all.
        _logger.warning(
            "server config %s names %d agent(s) that %s leaves out, so New Chat will not "
            "offer them: %s",
            RESTRICT_TO_AGENT_NAMES_KEY,
            len(suppressed),
            SEEDED_AGENTS_ENV,
            ", ".join(suppressed),
        )
    if len(missing) + len(suppressed) == len(names):
        _logger.warning(
            "server config %s matches no agent this server offers (%s); only a user's own "
            "agent with one of these names will show in New Chat",
            RESTRICT_TO_AGENT_NAMES_KEY,
            ", ".join(names),
        )
        return
    if missing:
        _logger.warning(
            "server config %s has %d name(s) matching no server agent: %s",
            RESTRICT_TO_AGENT_NAMES_KEY,
            len(missing),
            ", ".join(missing),
        )


def _retired_builtin_agent_names(
    agent_store: AgentStore, agent_cache: Any, owned: frozenset[str]
) -> frozenset[str]:
    """
    Name the built-in rows an earlier version seeded that no current seeding owns.

    A built-in row has a server-scope id derived from its name
    (:func:`~omnigent.db.utils.builtin_agent_id`), which no other agent gets.
    An operator's ``acp:`` agent is never one, even while its config can't be
    read, and neither is a row whose bundle can't be read.

    :param agent_store: Store for agent metadata.
    :param agent_cache: Cache for loaded agent specs.
    :param owned: Names this boot's seeding owns, e.g. ``{"polly", "devin-acp"}``.
    :returns: The retired names, e.g. ``{"devin"}``.
    """
    from omnigent.db.utils import builtin_agent_id

    retired: set[str] = set()
    after: str | None = None
    while True:
        page = agent_store.list(limit=100, after=after, order="asc")
        retired.update(
            agent.name
            for agent in page.data
            if agent.session_id is None
            and agent.id == builtin_agent_id(agent.name)
            and agent.name not in owned
            and not _may_be_operator_acp_agent(agent, agent_cache)
        )
        if not page.has_more or page.last_id is None:
            return frozenset(retired)
        after = page.last_id


def _may_be_operator_acp_agent(agent: "Agent", agent_cache: Any) -> bool:
    """
    Whether a stored built-in row is an operator's ``acp:<slug>`` agent, or might be.

    Packaged ACP rows run on their catalog id (e.g. ``devin``); configured ones
    run on ``acp:<slug>``. A bundle that can't be read can't be told apart.

    :param agent: The stored row.
    :param agent_cache: Cache for loaded agent specs.
    :returns: ``True`` unless its bundle loads and runs on another harness.
    """
    try:
        loaded = agent_cache.load(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
    except Exception:
        _logger.debug("could not read the bundle of built-in row %r", agent.name, exc_info=True)
        return True
    return loaded.spec.executor.harness_kind.startswith("acp:")


def _ensure_default_agents(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
) -> frozenset[str]:
    """
    Register all built-in agents that should always be available.

    Called during server startup. Each helper is
    content-aware via :func:`_ensure_builtin_agent`: it creates the
    agent if missing and refreshes it in place when the packaged
    bundle changed, so a redeploy picks up a new spec instead of
    serving the row seeded on first boot.

    ``OMNIGENT_SEEDED_AGENTS`` trims the packaged roster. Each helper
    returns the packaged names it owns (seeded or not), so whatever the
    allowlist leaves out is returned here and hidden from ``GET /v1/agents``
    by the caller that stores it. A built-in row an earlier version seeded,
    which no helper or configured ACP agent owns any more, counts as packaged
    too. A row seeded by an earlier boot is suppressed rather than deleted:
    sessions look their agent up by
    ``conversations.agent_id``, so dropping the row would leave them without one.

    Extras from ``OMNIGENT_BUILTIN_AGENT_DIRS`` are deliberately outside
    the allowlist — trimming the packaged roster exists to make room for
    them, so gating them too would empty the picker.

    :param agent_store: Store for agent metadata.
    :param artifact_store: Store for agent bundles.
    :param agent_cache: Cache for loaded agent specs.
    :returns: Packaged built-in names to hide from ``GET /v1/agents``.
    """
    allowlist = seeded_agent_allowlist()
    packaged = (
        _ensure_default_native_agents(agent_store, artifact_store, agent_cache)
        | _ensure_default_acp_agents(agent_store, artifact_store, agent_cache, allowlist)
        | _ensure_default_debby_agent(agent_store, artifact_store, agent_cache, allowlist)
        | _ensure_default_polly_agent(agent_store, artifact_store, agent_cache, allowlist)
        | _ensure_default_genie_agent(agent_store, artifact_store, agent_cache, allowlist)
    )
    extras = _ensure_extra_builtin_agents(agent_store, artifact_store, agent_cache)
    # Outside the allowlist: only hidden tasks run it, and GET /v1/agents never lists it.
    _ensure_default_proactive_agent(agent_store, artifact_store, agent_cache)
    if allowlist is None:
        return frozenset()
    # Configured ACP agents and listed extras use built-in IDs but remain
    # operator-owned, even when an extra fails to seed.
    operator_owned = frozenset(agent.slug for agent in _configured_acp_agents()[0])
    operator_owned |= _listed_extra_builtin_agent_names()
    # The proactive agent's row is this boot's too; it is just never offered.
    owned = packaged | extras | operator_owned | {PROACTIVE_AGENT_NAME}
    packaged |= _retired_builtin_agent_names(agent_store, agent_cache, owned)
    unknown = allowlist - packaged
    if unknown:
        _logger.warning(
            "%s names no packaged built-in: %s (packaged: %s)",
            SEEDED_AGENTS_ENV,
            ", ".join(sorted(unknown)),
            ", ".join(sorted(packaged)),
        )
    # An extra that overrides a packaged name by design is the operator's own
    # roster, never a suppressed row.
    suppressed = (packaged - allowlist) - extras
    if suppressed:
        _logger.info(
            "Suppressing %d packaged built-in agent(s) from the picker (%s): %s",
            len(suppressed),
            SEEDED_AGENTS_ENV,
            ", ".join(sorted(suppressed)),
        )
    return suppressed


# Env var listing extra built-in agent specs to seed at startup, in addition
# to the packaged claude-native-ui / codex-native-ui / polly set. Each
# ``os.pathsep``-separated entry is a path to an agent spec (single-file
# YAML or a bundle dir); it is registered as a built-in (``session_id NULL``)
# under the spec path's stem (file) or directory name. Lets a deployment —
# or an e2e fixture — ship custom always-available agents (e.g. a plain
# claude-sdk chat agent that a fork can switch into).
_EXTRA_BUILTIN_AGENTS_ENV = "OMNIGENT_BUILTIN_AGENT_DIRS"


def _listed_extra_builtin_agent_names() -> frozenset[str]:
    """
    Name every agent :data:`_EXTRA_BUILTIN_AGENTS_ENV` lists, seeded or not.

    A path that is missing this boot may still name a row an earlier boot
    seeded, as its stem (``house.yaml`` → ``house``) or directory name.

    :returns: Candidate names, e.g. ``{"house", "house.yaml"}``.
    """
    raw = os.environ.get(_EXTRA_BUILTIN_AGENTS_ENV, "")
    entries = [Path(entry.strip()) for entry in raw.split(os.pathsep) if entry.strip()]
    return frozenset({entry.stem for entry in entries} | {entry.name for entry in entries})


def _ensure_extra_builtin_agents(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
) -> frozenset[str]:
    """
    Seed extra built-in agents named by :data:`_EXTRA_BUILTIN_AGENTS_ENV`.

    No-op when the env var is unset. Each entry is materialized into a
    bundle, tarballed, and registered via :func:`_ensure_builtin_agent`
    (content-aware / idempotent), so a redeploy refreshes a changed spec.
    The built-in's name is the entry path's stem (single-file spec) or
    directory name (bundle dir).

    Unlike the packaged ``_ensure_default_*`` helpers, this reads
    operator-supplied paths that may be wrong in a deployment (typo, stale
    mount). A bad entry is logged and skipped — one misconfigured extra
    agent must never block server startup (the packaged built-ins still
    seed). Mirrors the best-effort spec-load in :func:`_to_agent_object`.

    :param agent_store: Store for agent metadata.
    :param artifact_store: Store for agent bundles.
    :param agent_cache: Cache for loaded agent specs.
    :returns: The names this helper seeded, so a same-named packaged row
        the allowlist drops is not suppressed out from under the override.
    """
    import tempfile

    from omnigent.spec import materialize_bundle

    seeded: set[str] = set()
    raw = os.environ.get(_EXTRA_BUILTIN_AGENTS_ENV, "").strip()
    if not raw:
        return frozenset()
    for entry in raw.split(os.pathsep):
        entry = entry.strip()
        if not entry:
            continue
        source = Path(entry)
        try:
            name = source.stem if source.is_file() else source.name
            if name == PROACTIVE_AGENT_NAME:
                # Its name-derived id is the built-in proactive agent's, which
                # only framework-owned hidden tasks run.
                _logger.warning(
                    "Skipping extra built-in agent %r from %s: the name is reserved. Check %s.",
                    name,
                    source,
                    _EXTRA_BUILTIN_AGENTS_ENV,
                )
                continue
            with tempfile.TemporaryDirectory() as tmpdir:
                bundle_dir = materialize_bundle(source, Path(tmpdir) / "bundle")
                bundle_bytes = _tar_gz_dir(bundle_dir)
            _ensure_builtin_agent(
                agent_store,
                artifact_store,
                agent_cache,
                name=name,
                bundle_bytes=bundle_bytes,
            )
            seeded.add(name)
        except Exception:  # a bad operator path must not block server startup
            _logger.exception(
                "Failed to register extra built-in agent from %r (%s); skipping. Check %s.",
                str(source),
                "does not exist" if not source.exists() else "invalid spec/bundle",
                _EXTRA_BUILTIN_AGENTS_ENV,
            )
            continue
        _logger.info("Registered extra built-in agent %r from %s", name, source)
    return frozenset(seeded)


def _build_native_bundle(provider: NativeHarnessProvider) -> bytes:
    """
    Materialize a built-in native agent's spec and tar it (registry-driven).

    Replaces the 11 hand-written ``_build_<x>_native_bundle`` functions: resolves
    the provider's ``materialize_agent_spec`` hook (``_materialize_<key>_agent_spec``)
    and runs the same materialize -> bundle -> tar dance they all shared. The
    per-harness ``model`` variance (codex/kiro/opencode take a keyword-only
    ``model``; the rest take just ``tmpdir``) is bridged by signature inspection,
    so the produced bytes are byte-identical to the pre-loop builders (which all
    passed ``model=None`` where accepted).

    :param provider: The native harness provider row.
    :returns: Gzipped tarball bytes suitable for the artifact store.
    """
    import inspect
    import tempfile

    from omnigent.native.native_dispatch import resolve_hook
    from omnigent.spec import materialize_bundle

    materialize = resolve_hook(provider, "materialize_agent_spec")
    if materialize is None:
        raise OmnigentError(f"native provider {provider.key!r} has no materialize_agent_spec hook")
    with tempfile.TemporaryDirectory() as tmpdir:
        # The bridge understands only the ``model`` axis: pass ``model=None`` iff
        # the materializer declares that parameter, else call it bare. A future
        # harness whose materializer needs a *different* required kwarg will fail
        # loud here (missing-argument TypeError at seed time) rather than route —
        # add that axis explicitly if/when it appears.
        kwargs = {"model": None} if "model" in inspect.signature(materialize).parameters else {}
        spec_path = materialize(Path(tmpdir), **kwargs)
        bundle_dir = materialize_bundle(spec_path, Path(tmpdir) / "bundle")
        return _tar_gz_dir(bundle_dir)


def _ensure_default_native_agents(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
) -> frozenset[str]:
    """
    Register or refresh every built-in native-CLI agent (claude/codex/pi/...).

    Iterates :data:`NATIVE_CODING_AGENTS` (each carries both ``key`` and
    ``agent_name``), resolves the matching provider, and seeds it content-aware
    via :func:`_ensure_builtin_agent`. The agent name is unchanged
    (``NativeCodingAgent.agent_name``), so :func:`builtin_agent_id` — a pure hash
    of the name — stays byte-identical and a redeploy does not orphan persisted
    ``conversation.agent_id`` rows.

    These rows are seeded even when ``OMNIGENT_SEEDED_AGENTS`` leaves them
    out: transcript imports and smart routing bind sessions to them by
    ``builtin_agent_id``, so a trimmed deployment only hides them from
    discovery (the caller suppresses the names this returns).

    :param agent_store: Store for agent metadata.
    :param artifact_store: Store for agent bundles.
    :param agent_cache: Cache for loaded agent specs.
    :returns: Every native agent name this helper owns.
    """
    from omnigent.native.native_coding_agents import NATIVE_CODING_AGENTS

    for agent in NATIVE_CODING_AGENTS:
        provider = native_provider_for_key(agent.key)
        if provider is None:
            raise OmnigentError(
                f"native coding agent {agent.key!r} has no provider row to seed from"
            )
        _ensure_builtin_agent(
            agent_store,
            artifact_store,
            agent_cache,
            name=agent.agent_name,
            bundle_bytes=_build_native_bundle(provider),
        )
    return frozenset(agent.agent_name for agent in NATIVE_CODING_AGENTS)


# Light framing for a seeded ACP picker agent. ACP agents run their own tool
# loop, so the vendor CLI supplies the real behavior; this is just enough to
# name the role.
_ACP_AGENT_PROMPT = (
    "You are a coding agent running inside Omnigent through the Agent Client "
    "Protocol. Help the user with software engineering tasks in their workspace: "
    "read and edit files, run commands, investigate, and implement changes. Work "
    "within the current repository, explain what you are doing, and when you finish "
    "a task tell the user how to verify it."
)


def _build_acp_bundle(*, harness: str, name: str) -> bytes:
    """
    Materialize a one-file ACP picker agent and tar it.

    ACP agents have no provider row (unlike :func:`_build_native_bundle`), so the
    spec is a generated single YAML on the debby-style directory path: just the
    ``acp:<slug>`` (or builtin ACP CLI) harness id. The launch command is resolved
    from the host's own ``acp:`` config (user agents) or PATH (builtin CLI rows)
    at spawn time, so nothing host-specific is baked into the bundle.

    :param harness: The harness id, e.g. ``"acp:devin"`` or ``"grok"``.
    :param name: The agent name / stable-id seed — a valid ``[a-zA-Z0-9_-]+``
        slug (e.g. ``"devin"``, ``"grok"``), never a display label with spaces.
    :returns: Gzipped tarball bytes suitable for the artifact store.
    """
    import tempfile

    import yaml

    from omnigent.spec import materialize_bundle

    raw = {
        "spec_version": 1,
        "name": name,
        "prompt": _ACP_AGENT_PROMPT,
        "executor": {"type": "omnigent", "config": {"harness": harness}},
        "os_env": {"type": "caller_process", "cwd": ".", "sandbox": {"type": "none"}},
    }
    with tempfile.TemporaryDirectory() as tmpdir:
        source = Path(tmpdir) / "src"
        source.mkdir()
        (source / "config.yaml").write_text(yaml.safe_dump(raw, sort_keys=False))
        bundle_dir = materialize_bundle(source, Path(tmpdir) / "bundle")
        return _tar_gz_dir(bundle_dir)


def _configured_acp_agents() -> tuple[list["AcpAgentEntry"], frozenset[str]]:
    """
    Read the operator's ``acp:`` agents and the builtin ACP rows they shadow.

    :returns: The configured agents, and the builtin ACP row keys they claim,
        e.g. ``([AcpAgentEntry(slug="devin", ...)], {"devin"})``; empty when
        the ``acp:`` block is unreadable, which must never break startup.
    """
    try:
        from omnigent.onboarding.acp_auth import acp_agents, shadowed_builtin_acp_rows

        configured = list(acp_agents())
        return configured, shadowed_builtin_acp_rows(configured)
    except Exception:
        _logger.debug("acp agent seeding skipped (config unreadable)", exc_info=True)
        return [], frozenset()


def _ensure_default_acp_agents(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
    allowlist: frozenset[str] | None = None,
) -> frozenset[str]:
    """
    Seed a picker agent per builtin ACP CLI row and per configured ``acp:`` agent.

    Native harnesses seed a fixed ``<harness>-ui`` agent each
    (:func:`_ensure_default_native_agents`), hidden but still seeded when the
    allowlist drops them; the picker additionally hides a row the selected host
    cannot launch, reading that host's ``configured_harnesses``
    readiness map. Builtin ACP CLI harnesses follow the same model, because the
    vendor CLI runs on the *executing* host (the attached runner) rather than on the
    server: gating the row on the server's own PATH left Devin and Grok missing from
    the picker on every remote server, even when the runner had them installed.

    User-configured ``acp:<slug>`` agents are always seeded and never suppressed:
    they are the operator's roster, which is what trimming the packaged one makes
    room for. Their launch command is
    resolved from the *host's* own ``acp:`` block at spawn time, so a row naming a
    slug the executing host does not define could never launch; surfacing those on a
    remote server first needs the host to advertise its configured slugs.

    When both sources name the same harness, the configured agent wins (see
    :func:`shadowed_builtin_acp_rows`).

    Purely additive: it only adds picker rows and never touches native seeding.
    A malformed ``acp:`` block is logged and skipped, never fatal to startup
    (mirrors the dynamic ``acp:*`` catalog rows in ``harness_plugins``).

    Note: a seeded row is keyed by the agent's display name, so renaming a
    configured ACP agent leaves the old picker row behind until the store is
    reseeded — acceptable since native names are fixed and never rename.

    :param agent_store: Store for agent metadata.
    :param artifact_store: Store for agent bundles.
    :param agent_cache: Cache for loaded agent specs.
    :param allowlist: Packaged names to seed, or ``None`` to seed all.
    :returns: Every ACP picker name this helper owns, seeded or skipped.
    """
    from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES

    owned: set[str] = set()

    # (1) User-configured acp:<slug> agents — "set up" == present in config.
    configured, shadowed = _configured_acp_agents()
    for agent in configured:
        # Key the built-in by the slug, not the display label: agent names must be
        # ``[a-zA-Z0-9_-]+`` (the spec validator rejects spaces/dots), and a label
        # like "Gemini CLI" would fail to load. The web picker capitalizes the slug
        # for display (e.g. ``devin`` -> "Devin").
        # Configured ACP agents are operator-owned and bypass packaged allowlisting.
        _ensure_builtin_agent(
            agent_store,
            artifact_store,
            agent_cache,
            name=agent.slug,
            bundle_bytes=_build_acp_bundle(harness=f"acp:{agent.slug}", name=agent.slug),
        )

    # (2) Builtin ACP CLI harnesses — one row each, seeded like the natives because
    # the vendor CLI runs on the executing host, not here. Keyed by the catalog id
    # (already a valid slug), not the display label. A row a configured agent already
    # claims is skipped: both seed the same ``builtin_agent_id``.
    for key in ACP_CLI_HARNESSES:
        if key in shadowed:
            continue
        owned.add(key)
        if not seeded_agent_allowed(key, allowlist):
            continue
        _ensure_builtin_agent(
            agent_store,
            artifact_store,
            agent_cache,
            name=key,
            bundle_bytes=_build_acp_bundle(harness=key, name=key),
        )
    return frozenset(owned)


def _build_debby_bundle() -> bytes:
    """
    Build a gzipped tarball of the ``examples/debby`` agent bundle.

    debby is a multi-file image (``config.yaml`` plus ``agents/`` and
    ``skills/`` subdirectories), so the source is the directory itself
    rather than a generated single YAML.

    :returns: Gzipped tarball bytes suitable for the artifact store.
    """
    import tempfile

    from omnigent.spec import materialize_bundle

    with tempfile.TemporaryDirectory() as tmpdir:
        bundle_dir = materialize_bundle(_DEBBY_BUNDLE_SOURCE, Path(tmpdir) / "bundle")
        return _tar_gz_dir(bundle_dir)


def _ensure_default_debby_agent(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
    allowlist: frozenset[str] | None = None,
) -> frozenset[str]:
    """
    Register the debby brainstorming agent if its bundle ships here.

    Called during server lifespan startup so the Web UI's new-session
    picker can offer debby as a host-launchable card next to Claude
    Code, Codex, and polly. When the bundle is absent (generic
    deployment that didn't package it), seeding is skipped so no card
    is offered for an agent that can't be launched here — same pattern
    as :func:`_ensure_default_polly_agent`. Content-aware via
    :func:`_ensure_builtin_agent`: when a new wheel ships a changed
    debby spec, the existing row is refreshed in place instead of
    being ignored.

    The name is owned whether or not the bundle ships here, so a deployment
    that drops debby from the allowlist also hides a row an earlier,
    bundle-carrying release seeded.

    :param agent_store: Store for agent metadata.
    :param artifact_store: Store for agent bundles.
    :param agent_cache: Cache for loaded agent specs.
    :param allowlist: Packaged names to seed, or ``None`` to seed all.
    :returns: ``{"debby"}`` — the packaged name this helper owns.
    """
    owned = frozenset({_DEBBY_AGENT_NAME})
    if not seeded_agent_allowed(_DEBBY_AGENT_NAME, allowlist):
        return owned
    if not (_DEBBY_BUNDLE_SOURCE / "config.yaml").is_file():
        _logger.debug(
            "debby bundle not found at %s; skipping seed",
            _DEBBY_BUNDLE_SOURCE,
        )
        return owned

    _ensure_builtin_agent(
        agent_store,
        artifact_store,
        agent_cache,
        name=_DEBBY_AGENT_NAME,
        bundle_bytes=_build_debby_bundle(),
    )
    return owned


def _ensure_default_proactive_agent(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
    *,
    prompt_override: str | None = None,
) -> None:
    """Register the built-in proactive agent, which only hidden scheduled tasks run.

    Always seeded, so a task created while the agent was enabled still finds
    it; always hidden from the picker (see :func:`_ensure_default_agents`).
    An operator agent that already uses the name is left as it is, and the
    feature stays off: tasks, hiding, and provisioning all use the built-in id.

    :param prompt_override: An admin's replacement for the bundled prompt. It
        becomes a new bundle version, which the agent's next runs load.
    """
    import tempfile

    from omnigent.server.proactive_agent import PROACTIVE_AGENT_ID
    from omnigent.spec import materialize_bundle

    existing = agent_store.get_by_name(PROACTIVE_AGENT_NAME)
    if existing is not None and existing.id != PROACTIVE_AGENT_ID:
        _logger.warning(
            "Not seeding the built-in proactive agent: agent %s already uses the name %r",
            existing.id,
            PROACTIVE_AGENT_NAME,
        )
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        bundle_dir = materialize_bundle(_PROACTIVE_BUNDLE_SOURCE, Path(tmpdir) / "bundle")
        if prompt_override is not None:
            config_path = bundle_dir / "config.yaml"
            config = yaml.safe_load(config_path.read_text())
            config["prompt"] = prompt_override
            config_path.write_text(yaml.safe_dump(config, sort_keys=False))
        bundle_bytes = _tar_gz_dir(bundle_dir)
    _ensure_builtin_agent(
        agent_store,
        artifact_store,
        agent_cache,
        name=PROACTIVE_AGENT_NAME,
        bundle_bytes=bundle_bytes,
    )


def proactive_agent_default_prompt() -> str:
    """The proactive agent's bundled prompt, before any admin override."""
    config = yaml.safe_load((_PROACTIVE_BUNDLE_SOURCE / "config.yaml").read_text())
    return str(config["prompt"])


def _build_polly_bundle() -> bytes:
    """
    Build a gzipped tarball of the ``examples/polly`` agent bundle.

    polly is a multi-file image (``config.yaml`` plus ``agents/`` and
    ``skills/`` subdirectories), so the source is the directory itself
    rather than a generated single YAML.

    :returns: Gzipped tarball bytes suitable for the artifact store.
    """
    import tempfile

    from omnigent.spec import materialize_bundle

    with tempfile.TemporaryDirectory() as tmpdir:
        bundle_dir = materialize_bundle(_POLLY_BUNDLE_SOURCE, Path(tmpdir) / "bundle")
        return _tar_gz_dir(bundle_dir)


def _ensure_default_polly_agent(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
    allowlist: frozenset[str] | None = None,
) -> frozenset[str]:
    """
    Register the polly orchestrator agent if its bundle ships here.

    polly is the multi-agent coding orchestrator (successor to the
    deleted nessie example); seeding it lets the Web UI's new-session
    picker offer it as a host-launchable card next to Claude Code and
    Codex. When the bundle is absent (generic deployment that didn't
    package it), seeding is skipped so no card is offered for an agent
    that can't be launched here — mirroring the ``_WEB_UI_DIST``
    "asset present → enable feature" pattern. Content-aware via
    :func:`_ensure_builtin_agent`: when a new wheel ships a changed
    polly spec, the existing row is refreshed in place instead of
    being ignored.

    The name is owned whether or not the bundle ships here, so a deployment
    that drops polly from the allowlist also hides a row an earlier,
    bundle-carrying release seeded.

    :param agent_store: Store for agent metadata.
    :param artifact_store: Store for agent bundles.
    :param agent_cache: Cache for loaded agent specs.
    :param allowlist: Packaged names to seed, or ``None`` to seed all.
    :returns: ``{"polly"}`` — the packaged name this helper owns.
    """
    owned = frozenset({_POLLY_AGENT_NAME})
    if not seeded_agent_allowed(_POLLY_AGENT_NAME, allowlist):
        return owned
    if not (_POLLY_BUNDLE_SOURCE / "config.yaml").is_file():
        _logger.debug(
            "polly bundle not found at %s; skipping seed",
            _POLLY_BUNDLE_SOURCE,
        )
        return owned

    _ensure_builtin_agent(
        agent_store,
        artifact_store,
        agent_cache,
        name=_POLLY_AGENT_NAME,
        bundle_bytes=_build_polly_bundle(),
    )
    return owned


_SERVER_GC_FREEZE_ENV = "OMNIGENT_SERVER_GC_FREEZE"


def _freeze_startup_heap() -> bool:
    """Collect and freeze the startup heap so later full collections skip it.

    Imports, routes, schemas, stores and caches built at startup live as long as the
    server, yet every full (generation-2) collection would walk them again. The runner
    freezes its own startup heap the same way. Runtime garbage is collected as before;
    frozen objects are still freed by reference counting.

    ``OMNIGENT_SERVER_GC_FREEZE=0`` skips both this and shutdown's process-wide
    ``gc.unfreeze()``, for a deployment that manages GC freezing itself.

    :returns: Whether it froze, and so whether shutdown calls ``gc.unfreeze()``.
    """
    if not env_var_is_truthy(_SERVER_GC_FREEZE_ENV, default=True):
        return False
    gc.collect()
    gc.freeze()
    return True


def _ensure_default_genie_agent(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
    allowlist: frozenset[str] | None = None,
) -> frozenset[str]:
    """
    Register the headless Genie agent.

    Genie is the headless Databricks Genie Code CLI harness.
    Seeding it lets the Web UI's new-session picker offer Genie as a
    host-launchable card next to Claude Code and Codex. Unlike polly and debby,
    Genie's spec is materialized on-the-fly since it's a built-in harness with
    no external bundle.

    :param agent_store: Store for agent metadata.
    :param artifact_store: Store for agent bundles.
    :param agent_cache: Cache for loaded agent specs.
    :param allowlist: Packaged names to seed, or ``None`` to seed all.
    :returns: ``{"genie"}`` — the packaged name this helper owns.
    """
    import tempfile

    from omnigent.inner.genie_harness import _materialize_genie_agent_spec

    owned = frozenset({"genie"})
    if not seeded_agent_allowed("genie", allowlist):
        return owned
    from omnigent.spec import materialize_bundle

    with tempfile.TemporaryDirectory() as tmpdir:
        spec_path = _materialize_genie_agent_spec(Path(tmpdir))
        bundle_dir = materialize_bundle(spec_path, Path(tmpdir) / "bundle")
        bundle_bytes = _tar_gz_dir(bundle_dir)

    _ensure_builtin_agent(
        agent_store,
        artifact_store,
        agent_cache,
        name="genie",
        bundle_bytes=bundle_bytes,
    )
    return owned


def _runner_owner_from_bound_sessions(conversation_store: Any, runner_id: str) -> str | None:
    """Return the owner of the session that launched the runner, if known."""
    for conv in conversation_store.list_conversations_by_runner_id(runner_id):
        is_child = conv.parent_conversation_id is not None
        if is_child:
            # A co-located child is not the runner's launch session.
            parent = conversation_store.get_conversation(conv.parent_conversation_id)
            if parent is not None and parent.runner_id == runner_id:
                continue
        owner = conversation_store.get_session_owner(conv.id, owner_only=is_child)
        if owner is not None:
            return owner
    return None


def _forward_ticket_activity(app_inst: FastAPI) -> Callable[[], None] | None:
    """Forward this server's ticket activity to its wired peer; returns the remover, if any."""
    peer = app_inst.state.ticket_activity_peer
    if peer is None or app_inst.state.factory is None:
        return None
    return app_inst.state.factory.forward_ticket_activity(
        TicketActivityForwarder(
            peer, enabled=lambda: app_inst.state.factory_ticket_activity_forward_gate()
        )
    )


def create_app(
    agent_store: AgentStore,
    file_store: FileStore,
    conversation_store: ConversationStore,
    artifact_store: ArtifactStore,
    agent_cache: AgentCache,
    runner_tunnel_tokens: frozenset[str] | None = None,
    comment_store: CommentStore | None = None,
    policy_store: PolicyStore | None = None,
    permission_store: PermissionStore | None = None,
    scheduled_task_store: ScheduledTaskStore | None = None,
    project_store: ProjectStore | None = None,
    auth_provider: AuthProvider | None = None,
    host_store: HostStore | None = None,
    account_store: Any | None = None,  # SqlAlchemyAccountStore — accounts mode only
    extra_routers: list[tuple[Any, str, list[str]]] | None = None,
    policy_modules: list[str] | None = None,
    debug_router_modules: list[str] | None = None,
    admins: list[str] | None = None,
    allowed_domains: list[str] | None = None,
    sandbox_config: ManagedSandboxDeployment | None = None,
    github_config: Any | None = None,  # GitHubAppConfig — GitHub App integration
    github_store: Any | None = None,  # GithubConnectionStore — GitHub App integration
    databricks_config: Any | None = None,  # DatabricksConfig — Databricks Connect
    databricks_store: Any | None = None,  # DatabricksConnectionStore — Databricks Connect
    mcp_registry: Any | None = None,
    mcp_gateway_backend: McpGatewayBackend | None = None,
    sharing_mode: SharingMode | Callable[[], SharingMode] | None = None,
    public_sharing: bool | Callable[[], bool] | None = None,
    public_sharing_max_level: str | Callable[[], str] | None = None,
    default_public_sessions: str | Callable[[], str] | None = None,
    filesystem_attachment_allowed_extensions: (
        str | list[str] | Callable[[], str | list[str] | None] | None
    ) = None,
    harness_install: bool | Callable[[], bool] | None = None,
    mcp_disabled_servers: bool | Callable[[], bool] | None = None,
    comment_sharing: bool | Callable[[], bool] | None = None,
    peer_session_messaging: bool | Callable[[], bool] | None = None,
    sibling_session_destinations: str | Callable[[], str] | None = None,
    server_config: dict[str, Any] | None = None,
    feature_flags: FeatureFlags | None = None,
    extension_state: ExtensionPluginState | None = None,
    base_path: str | None = None,
    host_sharded: bool = False,
    *,
    plane: str = "all",
    automations: bool | Callable[[], bool] | None = None,
    default_agents_seeded: bool = False,
    suppressed_agent_names: frozenset[str] = frozenset(),
    preference_store: PreferenceStore | None = None,
    preference_policy: PreferencePolicy = DEFAULT_PREFERENCE_POLICY,
    scheduled_task_dispatch: ScheduledTaskDispatchHooks | None = None,
    scheduled_task_scheduler_config: ScheduledTaskSchedulerConfig | None = None,
    inbox_item_store: InboxItemStore | None = None,
    sidebar_owner_filter_all_default: DeploymentGate | None = None,
    user_inbox: DeploymentGate | None = None,
    proactive_agent: DeploymentGate | None = None,
    main_session: DeploymentGate | None = None,
    host_session_recovery: DeploymentGate = False,
    runner_inputs_recovery: bool = True,
    host_liveness_ttl_s: float | Callable[[], float] | None = None,
    proactive_agent_settings_store: ProactiveAgentSettingsStore | None = None,
    memory_store: MemoryStore | None = None,
    space_store: SpaceStore | None = None,
    space_access: SpaceAccess | None = None,
    space_ownership: SpaceOwnership | None = None,
    owner_cache_single_process: bool = False,
    project_access_provider: ProjectAccessProvider | None = None,
    factory_sharing_allowed: Callable[[str | None], bool] | None = None,
    factory_owner_scope: Callable[[str | None], AbstractContextManager[object]] | None = None,
    factory_owned_projects: OwnedProjects | None = None,
    factory_board_scan_delivery: BoardScanDelivery | None = None,
    turn_delivery: "TurnDelivery | None" = None,
    session_events: "SessionEvents | None" = None,
    ticket_activity_peer: "TicketActivityPeer | None" = None,
    role_sessions: "RoleSessions | None" = None,
    ticket_writes: "TicketWrites | None" = None,
    ticket_writes_enabled: DeploymentGate = False,
    chrome_browser_profile_setup: ChromeBrowserProfileSetup | None = None,
    chrome_browser_profile_setup_enabled: DeploymentGate = True,
    mount_factory_gateway: bool = False,
    import_save_concurrency: int | Callable[[], int] | None = None,
    activity_observer: ServerActivityObserver | None = None,
    session_leave: DeploymentGate = True,
) -> FastAPI:
    """
    Build and return the FastAPI application with all routes mounted.

    Stores and cache are injected here and passed to route factories.
    Each dependency is forwarded to the router factories that need it;
    the app itself only wires them together.

    :param agent_store: Store for agent CRUD operations.
    :param file_store: Store for uploaded-file metadata.
    :param conversation_store: Store for conversation and
        conversation-item persistence.
    :param artifact_store: Store for binary blobs (agent bundles,
        file content).
    :param agent_cache: Cache for loaded agent specs and working
        directories.
    :param default_agents_seeded: The CLI already refreshed built-ins before
        registering explicit agent bundles; skip a second refresh at startup.
    :param suppressed_agent_names: With ``default_agents_seeded``, the packaged
        built-ins the CLI's refresh suppressed; startup computes its own otherwise.
    :param runner_tunnel_tokens: Optional allow-list of binding
        tokens accepted by the runner WebSocket tunnel route, e.g.
        ``frozenset({"uA6Zz..."})``. ``None`` accepts any
        token-bound runner id, which is the shared remote-server
        behavior.
    :param comment_store: Store for per-conversation review comments.
    :param inbox_item_store: Store for agent-posted Inbox items; ``None`` leaves
        the Inbox item routes unmounted.
    :param policy_store: Store for server-persisted policies
        (session-scoped and server-wide defaults). ``None``
        disables both the session policy and default policy
        CRUD endpoints.
    :param permission_store: Store for session-level access grants.
        ``None`` disables permission checks (all access allowed).
    :param scheduled_task_store: Store backing the recurring-task
        scheduler. When provided, the FastAPI lifespan starts the database
        scheduler (:class:`PersistentTaskScheduler`), or with automations_v2 off,
        a :class:`ScheduledTaskScheduler` that arms a timer per active task.
        ``None`` disables the scheduler entirely, in either mode. The
        ``automations`` release feature disables both schedulers and all
        automation access without deleting saved tasks.
    :param preference_store: Optional shared-preference API; no launcher adoption.
    :param memory_store: Optional long-term memory backend; mounts ``/v1/memory`` when set.
    :param space_store: Where spaces are kept; mounts ``/v1/spaces`` when set. The
        routes and the ``sys_space_*`` tools also need the ``spaces`` release feature.
    :param space_ownership: Which spaces this process owns, for the owner cache and
        ``wrong_replica`` refusals; ``None`` owns every space (one process).
    :param owner_cache_single_process: With ``space_ownership`` left ``None``, attests that this
        is the only process with access to the space storage. The owner cache serves reads only
        under such an attestation, or under a provider's own. The flag also enables push.
        Custom providers must explicitly attest publication with writers_publish().
    :param space_access: Who may do what with a space; ``None`` gives the owner
        everything and everyone else their space grants in ``permission_store``.
    :param project_access_provider: Project access beyond ownership (levels, shares and
        project-derived session access), consulted only while ``factory`` is on for the
        caller. ``None`` uses the ``project_shares`` table with a ``project_store``,
        and otherwise the default, which gives the owner MANAGE and shares nothing.
        Either is capped by the sharing mode (``factory_sharing_mode`` on
        ``app.state`` when set, else ``sharing_mode``). Read-only modes cap project
        levels too, unless a deployment sets ``factory_cap_project_levels`` on
        ``app.state`` to ``False``, read on each call. Project deletion also uses
        the provider's grant cleanup, even while Factory access is off.
    :param factory_sharing_allowed: Whether a project's owner may create Editor/Manager
        shares and Slack channel links. Called with the owner's id on each create and when
        listing a project's shares to report Editor/Manager grantability, so it must be cheap.
        ``None`` allows every owner. A call that raises or doesn't return ``True`` refuses.
        Existing access and links are not revalidated.
    :param factory_owner_scope: Owner context for Factory work; ``None`` uses account authority.
        Entered for each project on every notification page and at other per-call sites,
        so it must be cheap, work without a workspace request and accept a ``None`` owner.
        Revocation depends on the generation it binds: bind the owner's live saved
        generation, never a cached one or ``None``, and supply it on every replica.
    :param factory_owned_projects: Async batch ownership lookup for the Factory outbox,
        board scan and deleted-project sweep. It must resolve deleted ids too. Each replica
        polls its outbox and boards every minute and sweeps its projects every ten minutes.
        Without it all projects are eligible and the usual election and local wakes apply.
    :param factory_board_scan_delivery: Resolve live sessions and deliver reserved board
        reminders. Without it the scanner and outbox use local sessions and digests.
    :param chrome_browser_profile_setup: Which pages mean a host's Chrome profile
        needs a managed sign-in, sent to capable hosts while the ``chrome_browser``
        feature is on. ``None`` reads ``OMNIGENT_CHROME_BROWSER_PROFILE_SETUP``
        (JSON); unset or invalid sends nothing, so hosts use their own variable.
    :param ticket_writes: Optional project-plane writer for agent ticket actions.
    :param ticket_writes_enabled: Live deployment gate; off keeps the existing local actions.
    :param chrome_browser_profile_setup_enabled: Static or callable deployment gate.
        A callable runs in a worker thread per request and per capable host connection.
        It must be thread-safe and holds a shared worker thread while it runs.
        Errors disable the deployment setting. GET/PUT use the current gate, while
        connected hosts retain their connection's setting until
        reconnecting; after a flip, the reported deployment setting and save restriction
        can differ from what a host applies.
    :param import_save_concurrency: Saves one local-session import runs at once, a value or
        a callable read per request (clamped to 1..32). Takes effect only while the
        ``import_concurrent_saves`` release feature is on; otherwise imports save one at a
        time. ``None`` keeps them serial.
    :param mount_factory_gateway: Mount the Factory MCP gateway (``/v1/factory/mcp``)
        whenever Factory exists, even if Factory reads off when the app is built. For a
        deployment that turns Factory on per request, where nothing is known at build
        time; each call is still refused unless Factory is on for its project's owner.
    :param automations: Whether this request's caller can use automations. A static
        bool or a zero-arg callable resolved per request; ``None`` enables them.
        When off, the ``/v1/scheduled-tasks`` routes return 404 and ``GET /v1/info``
        reports ``automations_enabled`` false. The gate changes no task's state, but
        while it is off for a task's owner, the built-in executors record a run that
        gets as far as the check as ``skipped`` (``automations_disabled``). A
        one-time task's claim still completes it, and the skipped occurrence is not
        replayed. The database scheduler calls a callable as the owner, inside
        ``fire_identity`` when one is given; the legacy scheduler calls it in the
        owner's account and host scope, with at most a copy of the request that set
        up the run. It must work there too. Timers, proactive tasks and Factory
        managers are not checked, and a custom ``on_fire`` must check the gate
        itself.
    :param user_inbox: Whether agents can post items to this request's caller's
        Inbox. A static bool or a zero-arg callable resolved per request;
        ``None`` follows the ``user_inbox`` release feature (on by default).
        When off, ``/v1/inbox/items`` returns 404, runners drop the Inbox tools,
        the proactive agent is off too, and ``GET /v1/info`` reports
        ``inbox_items_available`` false.
    :param host_session_recovery: Live permission for explicitly opted-in hosts
        to continue interrupted tasks. Embedded deployments default to disabled.
    :param runner_inputs_recovery: Whether a runner that connects starts a paged
        scan of its sessions for saved inputs to deliver. ``False`` skips the scan,
        and its store reads, on every runner connection. Defaults to on.
    :param proactive_agent: Whether the deployment offers the proactive agent to
        this request's caller. A static bool or a zero-arg callable resolved per
        request; ``None`` follows the ``proactive_agent`` release feature (off by
        default). When off, ``/v1/proactive-agent/settings`` returns 404 and
        ``GET /v1/info`` reports ``proactive_agent_available`` false.
    :param main_session: Whether the deployment offers each user a Main session.
        A static bool or a zero-arg callable resolved per request; ``None``
        follows the ``main_session`` release feature (off by default). When
        off, ``/v1/main-session`` returns 404 and ``GET /v1/info`` reports the
        ``main_session`` feature false.
    :param proactive_agent_settings_store: The workspace and per-user on/off
        settings. Where the deployment offers the agent, a user gets it only when
        both are on, evaluated in the user's request when ``POST /v1/sessions``
        creates their proactive task and as the task owner when a run starts.
        ``None`` leaves the settings routes unmounted and turns the agent off,
        whatever ``proactive_agent`` says.
    :param scheduled_task_dispatch: Overrides for automations_v2: host ownership,
        the owner identity fires act under, or a replacement executor. ``None``
        uses the built-in executor with every host owned by this replica.
    :param scheduled_task_scheduler_config: Overrides the server config's
        scheduled_task_scheduler section. With automations_v2 off, only
        startup_retry_seconds applies. Changes require restarting the app.
    :param project_store: Store for first-class projects (owner-private
        containers that group sessions). ``None`` disables the
        ``/v1/projects`` CRUD endpoints.
    :param auth_provider: Pre-constructed auth provider for
        identity resolution. ``None`` disables auth (anonymous
        access). **Required** when ``permission_store`` is
        provided — raises ``ValueError`` otherwise. Callers
        construct the provider via ``create_auth_provider()``
        or a custom implementation.
    :param host_store: Store for host registrations. ``None``
        disables host connectivity features (list hosts, launch
        runners on remote hosts).
    :param policy_modules: Additional dotted module paths to
        scan for ``POLICY_REGISTRY`` lists at startup, e.g.
        ``["myorg.policies.safety"]``. Sourced from the server
        config's ``policy_modules`` key. ``None`` scans only
        the built-in modules.
    :param debug_router_modules: Dotted module paths to import and
        scan for a ``DEBUG_ROUTERS`` list of ``(router, prefix,
        tags)`` tuples, mounted alongside ``extra_routers``. Sourced
        from the server config's ``debug_router_modules`` key. Exists
        for out-of-tree diagnostic routers (e.g. the benchmark
        harness's request-counter endpoint under ``dev/``); a module
        that fails to import is logged and skipped, so a config key
        naming an absent module is a no-op. Production config leaves
        this unset. ``None`` mounts no debug routers.
    :param admins: Admin identities from the server config's
        ``admins:`` key, e.g. ``["alice@example.com"]``. Union'd with
        the runtime-editable ``<data_dir>/admins`` file; a matching
        identity is promoted to admin on login.
    :param allowed_domains: Allowed email domains from the server
        config's ``allowed_domains:`` key (OIDC), e.g. ``["example.com"]``.
        Union'd with ``OMNIGENT_OIDC_ALLOWED_DOMAINS`` and the
        runtime-editable domains file.
    :param sandbox_config: Parsed ``sandbox:`` section of the server
        config — which provider to provision managed hosts
        (``host_type="managed"`` sessions) from and the URL they dial
        back to. ``None`` disables managed hosts (a
        ``host_type="managed"`` create fails with a clear error).
        Managed-host credentials live on the ``hosts`` table, so no
        extra store is wired.
    :param github_config: Parsed GitHub App configuration
        (:class:`omnigent.server.github_app.GitHubAppConfig`) enabling
        the per-user "Connect GitHub" flow. ``None`` disables the
        integration (the connect UI is hidden and the routes stay
        unmounted).
    :param github_store: Persistence for per-user GitHub connections
        (:class:`omnigent.connections.github.GithubConnectionStore`).
        Required alongside ``github_config`` to enable the integration;
        wired together by ``create_app``'s caller.
    :param sharing_mode: Server policy for creating new session
        permission grants (see :class:`SharingMode`): ``ON`` allows
        grants at any level plus public/workspace read, ``READ_ONLY``
        caps grants at read (edit/manage rejected with 403),
        ``RESTRICTED_READ_ONLY`` additionally blocks sharing a session
        whose working directory is a home or root directory, and ``OFF``
        rejects all new grants (403). Only *new* grants are gated —
        revoke/list, self-ownership grants, and existing grants are
        unaffected in every mode. Accepts a static :class:`SharingMode`,
        a zero-arg callable resolved per request (for deployments that
        flip the policy at runtime), or ``None`` — which defaults from
        the ``OMNIGENT_SHARING_MODE`` env var
        (``on``/``read_only``/``restricted_read_only``/``off``), failing
        open to ``ON`` when unset or unrecognized. Reported by
        ``GET /v1/info`` as ``sharing_mode`` so the web app can gate its
        Share controls to match.
    :param sidebar_owner_filter_all_default: Optional override for the sidebar owner
        default. A callable is evaluated on each /v1/info request. If omitted, use
        the frontend feature value from the current feature provider.
    :param feature_flags: Optional immutable release-feature snapshot.
        When omitted, resolves the comma-separated ``OMNIGENT_FEATURES``
        enabled set once at application construction.
    :param extension_state: Optional pre-resolved installed-extension registry.
        When omitted, entry points are discovered once at application
        construction and the process-cached state is reused thereafter.
    :param public_sharing: Whether public (anyone-with-the-link) read
        access may be granted — i.e. whether the ``__public__`` grant is
        allowed. Orthogonal to ``sharing_mode``: a server can keep normal
        user-to-user sharing on while disabling public links. When
        disabled, granting ``__public__`` is rejected (403) and the Share
        modal hides the "Public access" toggle; existing public grants
        are unaffected. Accepts a static bool, a zero-arg callable
        resolved per request, or ``None`` — which defaults from the
        ``OMNIGENT_PUBLIC_SHARING`` env var (enabled unless explicitly
        falsy — ``0``/``false``/``no``/``off``), failing open to enabled
        when unset. Reported by ``GET /v1/info`` as
        ``public_sharing_enabled``.
    :param public_sharing_max_level: Maximum effective ``__public__`` permission,
        ``"read"`` (default) or ``"edit"``. Edit requires authenticated multi-user
        access, including accounts, OIDC and trusted-header deployments.
        ``None`` uses ``OMNIGENT_PUBLIC_SHARING_MAX_LEVEL`` with a file-backed
        admin override. A static value or callable is deployment-managed.
        The live ceiling also limits stored grants, without upgrading Read.
    :param default_public_sessions: Which new sessions start with a public
        read grant: ``"off"`` (all private), ``"sandbox"`` (managed cloud
        sandbox sessions only) or ``"all"``. Same shape as ``public_sharing``:
        ``None`` reads ``OMNIGENT_DEFAULT_PUBLIC_SESSIONS`` (default ``off``)
        with an admin-editable file override; a static value or callable is
        authoritative. Never grants past ``sharing_mode``/``public_sharing``.
    :param filesystem_attachment_allowed_extensions: Which uploads native
        Claude Code and Codex sessions receive as files: a list of extensions,
        ``[]`` for none, or ``"*"`` for everything that can't be inlined (see
        :func:`~omnigent.server.server_config.parse_filesystem_attachment_policy`).
        A callable is evaluated per request. ``None`` uses the server config
        key of the same name, read at startup.
    :param comment_sharing: Whether comment-only (level 5) grants may be
        created. When disabled, such grants are rejected (403) and the Share
        modal hides the Comment option; existing comment grants keep working.
        Accepts a static bool, a zero-arg callable resolved per request, or
        ``None`` — which follows the ``comment_sharing`` release feature in
        ``OMNIGENT_FEATURES``. Reported by ``GET /v1/info`` as
        ``comment_sharing_enabled``.
        Rollback order: see the ``3fd1939f09ed`` migration docstring. An older
        build treats level 5 as owner access.
    :param peer_session_messaging: Whether sessions may message other sessions,
        within the ``session_orchestration`` and ``peer_session_messaging``
        features. ``None`` uses the admin-editable file setting (default on); a
        static bool or a zero-arg callable resolved per request is authoritative,
        so ``GET /v1/sharing`` reports it as not editable and ``PUT`` rejects it.
    :param sibling_session_destinations: Where nested agents may run:
        ``"current_host"``, ``"current_host_or_new_sandbox"`` or ``"any_host"``.
        Same shape as ``peer_session_messaging``: ``None`` uses the admin-editable
        file setting (default ``any_host``); a static value or callable is
        authoritative. An unknown value limits nested agents to the current host.
    :param server_config: Resolved non-secret server settings. The optional
        ``session_title_instructions`` string augments the isolated automatic
        title prompt. ``None`` loads the standard server config.
    :param host_liveness_ttl_s: Freshness window (seconds) within which a stored
        ``online`` host counts as live, for three readers only: the host list
        and detail status, the offline-versus-wrong-replica answer for a host
        that isn't on this replica, and the session-import offline message. A
        float freezes it at boot; a zero-arg ``Callable`` is evaluated on each
        use. ``None`` (default) keeps the module default
        (:data:`~omnigent.stores.host_store.HOST_LIVENESS_TTL_S`), as does a
        callable that raises or returns a value that isn't positive after
        ``int()``: each reader logs a warning and uses the default. Every other
        host liveness check, managed-host recovery included, keeps the fixed
        ``HOST_LIVENESS_TTL_S``. The host tunnel writes a connected host's
        heartbeat with every ping, and pings at most half this window and at most
        that fixed window less one default interval apart
        (:func:`~omnigent.server.routes.host_tunnel.host_ping_interval_s`), so
        those checks stay correct at any ping cadence and any value here.
    :param base_path: Public URL prefix the server is served under by a
        reverse proxy, e.g. ``"/proxy/6767"`` (code-server port proxy).
        ``None`` reads ``OMNIGENT_WEB_BASE_PATH``; empty/``"/"`` is a normal
        root deployment.
    :param plane: Route and worker ownership: all (default), session or project.
    :param session_events: Optional receiver for batches sent by the session plane.
    :param ticket_activity_peer: Optional peer that receives this server's ticket activity
        hints while the forwarding gate is open. ``None`` forwards nothing.
    :param host_sharded: Whether replicas sit behind a router that keys host
        and runner tunnels by host_id. When ``True``, a host-scoped request
        for a live host whose tunnel is on another replica returns 400
        ``wrong_replica``; otherwise it returns 409 "host is offline". The
        400 names the slice key to resend with, or says to resend without it
        when the request was already keyed to the host.
    :param activity_observer: Receives a log of each operation
        :mod:`omnigent.server.activity_logging` lists. ``None`` logs nothing.
    :param session_leave: Whether a grantee may leave a session shared with
        them by revoking their own grant. Turn it off where grants come from an
        access list outside this server, which a self-revoke can't change: the
        route then refuses a self-revoke (403) and the web app offers no Leave.
        A static bool or a zero-arg callable resolved per request; a callable
        that raises counts as off. Reported by ``GET /v1/info`` as
        ``session_leave_enabled``.
    :returns: A fully configured :class:`FastAPI` application.
    :raises ValueError: If ``permission_store`` is provided
        without an ``auth_provider``.
    """
    if plane not in ("all", "session", "project"):
        raise ValueError("plane must be session, project or all")
    from omnigent.planes.guards import CONVERSATION_READS, guard_store

    conversation_store.saved_message_delivery_enabled = lambda: deployment_gate_enabled(
        lambda: app.state.feature_flags.enabled(Feature.SAVED_MESSAGE_DELIVERY),
        "saved_message_delivery",
    )
    conversation_store.runner_binding_project = lambda conversation, read_project: (
        runner_binding_project(
            getattr(app.state, "factory", None),
            conversation,
            refuse_missing=True,
            read_project=read_project,
        )
    )
    conversation_store = guard_store(
        conversation_store, name="conversation", plane=plane, reads=CONVERSATION_READS
    )
    schema_kwargs: SchemaOptions = {"schema_policy": "verify"} if plane != "all" else {}
    if permission_store is not None and auth_provider is None:
        raise ValueError("auth_provider is required when permission_store is provided")

    # Public base path for serving behind a subpath reverse proxy (issue
    # #1031). Falls back to OMNIGENT_WEB_BASE_PATH so Docker/PaaS entrypoints
    # pick it up without threading a kwarg. Empty → root deployment (default).
    resolved_base_path = _normalize_base_path(
        base_path if base_path is not None else os.environ.get("OMNIGENT_WEB_BASE_PATH")
    )

    from omnigent.server.server_config import (
        automation_trigger_poll_minutes,
        load_branding_snapshot,
        load_picker_curation,
        load_server_config,
        read_only_code_hosts,
        session_title_instructions,
    )

    resolved_server_config = load_server_config() if server_config is None else server_config
    branding_snapshot = load_branding_snapshot(resolved_server_config)
    picker_curation = load_picker_curation(resolved_server_config)
    title_instructions = session_title_instructions(resolved_server_config)
    trigger_poll_minutes = automation_trigger_poll_minutes(resolved_server_config)
    read_only_hosts = read_only_code_hosts(resolved_server_config)
    resolved_feature_flags = feature_flags or resolve_feature_flags()
    if harness_install is None:
        app_harness_install: bool | Callable[[], bool] = resolved_feature_flags.enabled(
            Feature.HARNESS_INSTALL
        )
    else:
        app_harness_install = harness_install
    app_mcp_disabled_servers = (
        resolved_feature_flags.enabled(Feature.MCP_DISABLED_SERVERS)
        if mcp_disabled_servers is None
        else mcp_disabled_servers
    )
    automations_enabled = resolved_feature_flags.enabled(Feature.AUTOMATIONS)
    automations_v2_enabled = resolved_feature_flags.enabled(Feature.AUTOMATIONS_V2)
    # Only the database scheduler claims event runs. A server without this code runs an
    # event-triggered task on its placeholder rule and can claim its event runs, so the
    # flag goes on only once every server on the database has this code.
    session_triggers_enabled = (
        automations_enabled
        and automations_v2_enabled
        and scheduled_task_store is not None
        and resolved_feature_flags.enabled(Feature.SESSION_TRIGGERS)
    )
    # Without a store there are no automations, so neither mode starts a scheduler.
    if automations_enabled and automations_v2_enabled and scheduled_task_store is not None:
        if not isinstance(scheduled_task_store, ScheduledTaskDispatchStore):
            raise TypeError(
                "The configured scheduled task store does not implement the operations needed "
                "to claim runs and manage startup leases. Use a store that implements "
                "ScheduledTaskDispatchStore, or disable automations_v2 to use the "
                "existing scheduler."
            )
        scheduled_task_store.check_dispatch_support()
    scheduler_settings = resolved_server_config.get("scheduled_task_scheduler")
    if not automations_v2_enabled:
        scheduler_settings = (
            {
                key: value
                for key, value in scheduler_settings.items()
                if key in {"startup_retry_seconds", "host_reconnect_grace_seconds"}
            }
            if isinstance(scheduler_settings, dict)
            else {}
        )
    dispatch_config = (
        scheduled_task_scheduler_config
        if scheduled_task_scheduler_config is not None
        else ScheduledTaskSchedulerConfig.model_validate(
            {} if scheduler_settings is None else scheduler_settings
        )
    )
    if isinstance(scheduled_task_store, ScheduledTaskDispatchStore):
        scheduled_task_store.configure_dispatch(automations_v2_enabled)
    resolved_extension_state = _resolve_extension_state(extension_state)
    extension_bundles, extension_asset_errors = _resolve_extension_assets(resolved_extension_state)

    # First-boot admin bootstrap for the accounts auth provider.
    # Runs before any route is mounted so the login page is never
    # served against an empty user table (avoids the Immich-style
    # land-grab race — see designs/oss-cuj/01-research-summary.md
    # §2.2.1). Guarded on (a) accounts source active, (b)
    # auth_provider wired in, and (c) account_store passed in.
    #
    # account_store is an EXPLICIT parameter (not constructed in
    # here) so a hosted deployment can opt out of accounts
    # persistence entirely by passing None — even when it happens
    # to deploy with the accounts code on disk. Without this gate
    # the create_app factory would force every consumer to carry
    # an AccountStore, defeating the whole "accounts is opt-in"
    # framing.
    _bootstrap_result = None  # populated below for the lifespan hook
    if plane != "project" and auth_provider is not None and account_store is not None:
        from omnigent.server.auth import UnifiedAuthProvider

        if isinstance(auth_provider, UnifiedAuthProvider) and auth_provider._source == "accounts":
            from omnigent.server.accounts_bootstrap import bootstrap_admin

            _accounts_cfg = auth_provider._accounts_config
            if _accounts_cfg is None:
                raise ValueError("accounts auth provider requires accounts_config")
            _bootstrap_result = bootstrap_admin(
                account_store,
                init_admin_password=_accounts_cfg.init_admin_password,
                base_url=_accounts_cfg.base_url,
                session_ttl_hours=_accounts_cfg.session_ttl_hours,
                cookie_secret=_accounts_cfg.cookie_secret,
            )

    from omnigent.runner.routing import RunnerRouter
    from omnigent.runner.transports.ws_tunnel.frames import RUNNER_IDLE_SHUTDOWN_CLOSE_REASON
    from omnigent.runner.transports.ws_tunnel.registry import RunnerSession, TunnelRegistry
    from omnigent.server.host_registry import HostRegistry, RunnerExitReports
    from omnigent.server.routes._host_launch import configure_host_sharding

    configure_host_sharding(host_sharded)
    # A tunnel this replica retires on purpose is a handoff, not a lost runner.
    tunnel_registry = TunnelRegistry(
        on_retire=shutdown_state.note_runner_tunnel_retired,
        on_work_dispatched=managed_host_keepalive.record_work_dispatched,
    )
    host_registry = HostRegistry(
        mcp_disabled_servers=app_mcp_disabled_servers, feature_flags=resolved_feature_flags
    )
    runner_router = RunnerRouter(
        registry=tunnel_registry,
        conversation_store=conversation_store,
        # host_registry answers "is the host on this replica"; host_store adds
        # the "is it alive anywhere" gate. Together they classify a wrong-replica
        # miss (re-addressable WRONG_REPLICA) apart from a genuinely offline
        # runner (RUNNER_UNAVAILABLE) — a host reaped locally but dead everywhere
        # is the latter, not a false wrong-replica.
        host_registry=host_registry,
        host_store=host_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
    )
    runner_session_initializer = RunnerSessionInitializer(
        tunnel_registry,
        server_version=_server_version(),
        conversation_store=conversation_store,
        file_store=file_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
    )
    user_settings_store = open_user_settings_store(conversation_store)
    background_title_coordinator = BackgroundSessionTitleCoordinator(
        conversation_store,
        RunnerBackgroundTitleGenerator(runner_router),
        additional_instructions=title_instructions,
        user_instructions=(
            None
            if user_settings_store is None
            else session_owner_title_instructions(
                user_settings_store, conversation_store, single_user=auth_provider is None
            )
        ),
    )
    pull_request_refresher = session_pull_requests.PullRequestRefresher()
    # Shared between the host tunnel (which records ``host.runner_exited``
    # reports from daemons) and the runner status endpoint (which surfaces
    # them to clients waiting for a launched runner to connect).
    runner_exit_reports = RunnerExitReports()
    # AP-server-side MCP proxy pool. Manages connections to agents'
    # external MCP servers on behalf of the
    # ``POST /v1/sessions/{id}/mcp`` endpoint. Created here (before the
    # lifespan and before the sessions router is registered) so the same
    # object is closed by the lifespan and held by the router closure.
    # ``ServerMcpPool.__init__`` is synchronous and safe to call outside
    # a running event loop.
    _mcp_pool = ServerMcpPool()
    server_metrics = ServerPerformanceMetrics()
    server_metrics_otel = ServerMetricsOtelPublisher()
    install_server_activity_observer(activity_observer)

    def factory_background_open() -> bool:
        """Read live at each pass; the Factory loops of every plane do no work while it is off."""
        return deployment_gate_enabled(
            app.state.factory_background_gate, "factory_background_gate"
        )

    def project_background_open() -> bool:
        """The project plane's loops read this gate; absent counts as closed."""
        gate = getattr(app.state, "factory_project_background_gate", None)
        return gate is not None and deployment_gate_enabled(
            gate, "factory_project_background_gate"
        )

    def start_factory_retention(
        *,
        stop_when_closed: bool = False,
        context: contextvars.Context | None = None,
        project_plane: bool = False,
    ) -> asyncio.Task[None] | None:
        """The retention loop; each tick checks its plane's background gate before any work."""
        if app.state.factory is None:
            return None
        return app.state.factory.start_beta_retention(
            enabled=project_background_open if project_plane else factory_background_open,
            owned_projects=factory_owned_projects,
            stop_when_closed=stop_when_closed,
            context=context,
        )

    async def stop_factory_retention() -> None:
        task = app.state.factory_retention_task
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def start_project_factory_loops_after_write() -> None:
        """A project-plane push starts the loops only while the project gate is open."""
        if await asyncio.to_thread(project_background_open):
            ensure_project_factory_loops()

    def ensure_project_factory_loops() -> None:
        """Project plane: start the outbox and retention loops unless running. No gate read.

        Callers check the project gate first, off the event loop. Each loop runs in its own
        copy of the startup context, so ContextVars one loop sets stay private to it. A call
        with the gate open marks each loop, so one that read the gate closed keeps running.
        """
        outbox = getattr(app.state, "project_factory_notifications", None)
        if outbox is None:
            return
        app.state.factory.request_project_loop_restart()
        startup_context = app.state.project_loop_context
        if not outbox.running:
            outbox.start(
                turn_end_enabled=project_background_open,
                stop_when_closed=True,
                context=startup_context.copy(),
            )
        retention = app.state.factory_retention_task
        if retention is None or retention.done():
            app.state.factory_retention_task = start_factory_retention(
                stop_when_closed=True, context=startup_context.copy(), project_plane=True
            )

    def undelivered_notices_enabled() -> bool:
        return deployment_gate_enabled(
            lambda: app.state.feature_flags.enabled(Feature.FACTORY_UNDELIVERED_NOTICES),
            "factory_undelivered_notices",
        )

    def build_factory_notifications(*, project_plane: bool = False) -> FactoryNotifications | None:
        """The Factory outbox worker for this plane's owned projects; None without Factory.

        A project plane's conversation store is read-only, so it does not count expired digests.
        """
        if app.state.factory is None:
            return None
        return FactoryNotifications(
            app.state.factory,
            deliver_factory_turn,
            owner_scope=factory_owner_scope,
            default_owner_scope=default_factory_owner_scope,
            owned_projects=factory_owned_projects,
            counts_expired=not project_plane,
            board_scan_delivery=factory_board_scan_delivery,
            elect_scanner=lambda: (
                host_sharded
                and deployment_gate_enabled(
                    lambda: app.state.feature_flags.enabled(Feature.FACTORY_OUTBOX_ELECTION),
                    "factory_outbox_election",
                )
            ),
            batch_writes_enabled=lambda: deployment_gate_enabled(
                lambda: app.state.feature_flags.enabled(Feature.FACTORY_DIGEST_WRITES),
                "factory_digest_writes",
            ),
            undelivered_notices_enabled=undelivered_notices_enabled,
            agent_role_mentions_enabled=lambda: deployment_gate_enabled(
                lambda: app.state.feature_flags.enabled(Feature.FACTORY_AGENT_ROLE_MENTIONS),
                "factory_agent_role_mentions",
            ),
            # Merge checks read GitHub as the project owner's connected account.
            github_credential=lambda user_id: github_pr_status.viewer_credential(
                app.state, user_id
            ),
            # A deployment whose background work can't read sessions looks them up through
            # its own lookup; without one, the outbox reads sessions as it always has.
            resolve_sessions=getattr(app.state, "factory_resolve_sessions", None),
        )

    @asynccontextmanager
    async def _lifespan(
        app_inst: FastAPI,
    ) -> AsyncIterator[None]:
        """FastAPI lifespan: start/stop the harness process manager
        and tear down the tmux terminal registry on shutdown.

        On startup: construct + start the
        :class:`HarnessProcessManager` and stash it on
        ``app.state.harness_process_manager`` for workflow
        dispatch to use when routing through the harness contract
        (see ``designs/SERVER_HARNESS_CONTRACT.md`` §Process
        management).

        On shutdown: shut down the harness process manager (which
        terminates every per-conversation runner subprocess and
        cleans up the per-AP-instance dir) and close every live
        tmux terminal in the :class:`TerminalRegistry`. Terminal
        cleanup is best-effort with per-instance timeouts; see
        ``designs/OMNIGENT_TERMINAL_BRIDGE.md`` §4.4.

        :param app_inst: The FastAPI app, used to attach
            per-AP state via ``app_inst.state.*``.
        """
        # Limit FastAPI sync work independently of asyncio's default executor.
        from anyio import to_thread as _to_thread

        from omnigent.server.child_questions import (
            start_child_question_registrations,
            stop_child_question_registrations,
        )

        start_child_question_registrations()
        _to_thread.current_default_thread_limiter().total_tokens = 200

        # Warn about dropped framing sources and log the effective policy once at startup.
        _web_ui_frame_ancestors_policy(os.environ.get(_WEB_UI_FRAME_ANCESTORS_ENV, ""))

        if plane != "all":
            logging.getLogger(__name__).info("Starting server plane: %s", plane)

        # Initialise usage telemetry (fire-and-forget; no-op when disabled).
        from omnigent.telemetry import init_client as _init_telemetry

        _init_telemetry(config=server_config)

        # Apply OMNIGENT_LOG_LEVEL to the omnigent namespace after
        # uvicorn's dictConfig runs (dictConfig resets existing handlers,
        # making a pre-run basicConfig call ineffective).
        import os as _os

        _log_level_name = _os.environ.get("OMNIGENT_LOG_LEVEL", "INFO").upper()
        logging.getLogger("omnigent").setLevel(getattr(logging, _log_level_name, logging.INFO))

        if plane == "project":
            # This read-only plane shares a database with the process owning workers.
            metrics_publish_task = asyncio.create_task(
                publish_server_metrics_periodically(
                    server_metrics, otel_publisher=server_metrics_otel
                )
            )
            # Ticket writes here record automation occurrences from their own request tasks, so
            # the project plane configures triggers without a ticket listener or worker thread.
            # A project plane without Factory has nothing to record.
            factory = app_inst.state.factory
            if factory is not None:
                session_triggers.configure(
                    scheduled_task_store
                    if automations_enabled and automations_v2_enabled
                    else None,
                    # The factory holds the plane-guarded conversation store.
                    factory.conversation_store,
                    permission_store,
                    factory_runtime=factory,
                    is_enabled=lambda: app_inst.state.feature_flags.enabled(
                        Feature.SESSION_TRIGGERS
                    ),
                    listen_for_tickets=False,
                    # The session scheduler's own derivation, so both planes size the cap alike.
                    groups_events=(
                        scheduled_task_dispatch or ScheduledTaskDispatchHooks()
                    ).groups_events,
                )
            # The outbox and retention loops run only while the background gate is open. They
            # start here when it is open, and again on a ticket push once it opens.
            app_inst.state.project_factory_notifications = build_factory_notifications(
                project_plane=True
            )
            app_inst.state.factory_retention_task = None
            # The loops outlive the request that may start them, so they keep this context.
            app_inst.state.project_loop_context = contextvars.copy_context()
            remove_ticket_activity_forwarder = _forward_ticket_activity(app_inst)
            try:
                if await asyncio.to_thread(project_background_open):
                    ensure_project_factory_loops()
                with monitor_event_loop():
                    yield
            finally:
                if remove_ticket_activity_forwarder is not None:
                    await asyncio.to_thread(remove_ticket_activity_forwarder)
                session_triggers.configure(None)
                metrics_publish_task.cancel()
                with suppress(asyncio.CancelledError):
                    await metrics_publish_task
                # Cleared first, so a push arriving during shutdown cannot start a loop.
                outbox = app_inst.state.project_factory_notifications
                app_inst.state.project_factory_notifications = None
                if outbox is not None:
                    await outbox.stop()
                await stop_factory_retention()
                if app_inst.state.factory is not None:
                    await app_inst.state.factory.stop_role_starts()
                await app_inst.state.role_session_create.aclose()
                if app_inst.state.factory is not None:
                    app_inst.state.factory.close()
                await pull_request_refresher.aclose()
                await background_title_coordinator.shutdown()
                await runner_router.aclose()
                await _mcp_pool.shutdown_all()
            return

        def seed_agents() -> frozenset[str]:
            suppressed = (
                suppressed_agent_names
                if default_agents_seeded
                else _ensure_default_agents(agent_store, artifact_store, agent_cache)
            )
            # Restore the admin's prompt in the same worker that writes the bundled prompt.
            try:
                app_inst.state.reseed_proactive_agent(only_if_overridden=True)
            except Exception:
                _logger.exception("Could not apply the proactive agent's prompt override")
            _warn_on_empty_picker_restriction(agent_store, picker_curation, suppressed)
            return suppressed

        harness_pm = HarnessProcessManager()
        await harness_pm.start()
        # Native bundles can block on account lookup. Finish seeding before publishing globals.
        try:
            app_inst.state.suppressed_agent_names = await to_thread_joined(seed_agents)
        except BaseException:
            await harness_pm.shutdown()
            raise

        # Store on both ``app.state`` (canonical, accessible from
        # routes) AND a runtime-module global (workflows access it
        # via ``get_harness_process_manager()`` because workflows
        # can't easily receive non-serializable args).
        app_inst.state.harness_process_manager = harness_pm
        set_harness_process_manager(harness_pm)

        set_runner_router(runner_router)

        # Wake a blocked sub-agent's immediate parent: hooks
        # ``pending_elicitations.record_publish`` to post a ``[System: …]``
        # notice to the parent's ``/events``. Uninstalled at teardown so a
        # fresh app instance doesn't inherit a prior run's observer (matters
        # for multi-app test setups).
        from omnigent.server.routes.sessions import (
            configure_subagent_block_notifier,
        )

        _uninstall_subagent_block_notifier = configure_subagent_block_notifier(
            conversation_store,
            runner_router,
            agent_store=agent_store,
        )

        from omnigent.runner.resource_registry import (
            SessionResourceRegistry,
        )
        from omnigent.runtime import set_resource_registry

        resource_reg = SessionResourceRegistry(
            terminal_registry=get_terminal_registry(),
        )
        set_resource_registry(resource_reg)

        # Install the tunnel-backed WS factory so browser terminal
        # attach can proxy frames over the same persistent WebSocket
        # the runner already uses for HTTP.
        from omnigent.server._runner_ws_tunnel import (
            make_direct_attach_resolver,
            make_tunnel_ws_factory,
        )

        set_runner_ws_factory(make_tunnel_ws_factory(runner_router, tunnel_registry))
        # Companion resolver: lets the terminals API surface a runner's
        # advertised loopback attach endpoint so a browser on the same
        # machine can skip the relay entirely.
        set_runner_direct_attach_resolver(
            make_direct_attach_resolver(runner_router, tunnel_registry)
        )

        # MCP execution moved to the runner (designs/RUNNER_MCP.md);
        # SessionFilesystemRegistry moved to the runner. Both
        # warmup blocks deleted here.

        # Populate the policy registry (builtins + user-configured
        # modules) so GET /v1/policy-registry serves the catalog.
        from omnigent.policies.registry import load_registry

        load_registry(extra_modules=policy_modules)

        # Accounts first-run: open the browser after uvicorn has bound
        # the port. bootstrap_admin sets open_url to the loopback base
        # URL on a needs-setup boot so the browser lands on the
        # Create-admin form. Gated on (a) bootstrap asked for an open,
        # and (b) the auto-open env var is truthy (default ON; CLI
        # passes OMNIGENT_ACCOUNTS_AUTO_OPEN=0 for --no-open). Broad
        # try so a missing display / browser never blocks startup.
        if _bootstrap_result is not None and _bootstrap_result.open_url:
            from omnigent.server.auth import env_var_is_truthy

            if env_var_is_truthy("OMNIGENT_ACCOUNTS_AUTO_OPEN", default=True):
                import webbrowser

                try:
                    webbrowser.open(_bootstrap_result.open_url)
                except Exception as exc:  # noqa: BLE001
                    _logger.warning(
                        "accounts: auto-open browser failed (%s) — open the "
                        "server URL in a browser instead",
                        exc,
                    )

        metrics_publish_task = asyncio.create_task(
            publish_server_metrics_periodically(
                server_metrics,
                otel_publisher=server_metrics_otel,
            )
        )
        # A deleted account's space cleanup noted while spaces were off goes on once they
        # are on, without waiting for the next account deletion or registration.
        deleted_account_spaces = getattr(app_inst.state, "deleted_account_spaces", None)
        if deleted_account_spaces is not None and app_inst.state.spaces_available():
            try:
                await asyncio.to_thread(deleted_account_spaces.resume)
            except Exception:
                _logger.exception("Space cleanup of deleted accounts deferred at startup")

        # Beta hooks always join; each event passes its own scoped gate. The retention
        # loop always starts; each ten-minute tick does nothing unless its gate is open.
        if app.state.factory is not None:
            if plane == "session" and session_events is not None:
                app.state.factory.start_session_events(session_events)
            app.state.factory.start_beta_hooks()
            if factory_inputs is not None:
                factory_inputs.start_factory_idle_drain(app_inst)
        app.state.factory_retention_task = start_factory_retention()
        # Runner ``runner_last_seen`` is refreshed per-tunnel from each
        # runner tunnel's ping loop (``runner_tunnel._ping_loop``), inside
        # that handler's ``workspace_scope`` — not from a lifespan sweep,
        # which would run context-free (default workspace) over a
        # workspace-blind registry and never stamp a multi-tenant row.

        # The release flag selects one scheduler for the lifetime of this server.
        scheduler_start_retry: asyncio.Task[None] | None = None
        scheduled_task_scheduler: ScheduledTaskScheduler | PersistentTaskScheduler | None = None
        session_triggers.configure(
            scheduled_task_store if automations_enabled and automations_v2_enabled else None,
            conversation_store,
            permission_store,
            factory_runtime=app_inst.state.factory,
            is_enabled=lambda: app_inst.state.feature_flags.enabled(Feature.SESSION_TRIGGERS),
        )
        if automations_enabled and scheduled_task_store is not None:
            from omnigent.server.scheduled.fire import (
                ClaimedRunExecutor,
                FireDeps,
                build_busy_until,
                build_on_fire,
                build_on_missed,
                build_run_now,
                build_session_awaits_answer,
                build_session_busy,
                cleanup_deleted_watcher,
            )

            fire_deps = FireDeps(
                scheduled_task_store=scheduled_task_store,
                agent_store=agent_store,
                conversation_store=conversation_store,
                permission_store=permission_store,
                policy_store=policy_store,
                host_store=host_store,
                host_registry=host_registry,
                agent_cache=agent_cache,
                runner_router=runner_router,
                tunnel_registry=tunnel_registry,
                liveness_lookup=_bulk_session_liveness,
                file_store=file_store,
                artifact_store=artifact_store,
                # Managed-sandbox execution target: provision a fresh sandbox per
                # fire. ``managed_launches`` is created during app construction
                # (before this lifespan runs), so it is already on state here.
                sandbox_config=sandbox_config,
                managed_launches=app_inst.state.managed_launches,
                startup_inputs=app_inst.state.startup_inputs,
                app_state=app_inst.state,
                project_store=project_store,
                single_user_owner=RESERVED_USER_LOCAL if auth_provider is not None else None,
                host_reconnect_grace_s=dispatch_config.host_reconnect_grace_seconds,
            )
            if not automations_v2_enabled:
                # Legacy Run now uses this fire path, including for paused tasks.
                # The database scheduler handles Run now itself.
                app_inst.state.scheduled_task_run_now = build_run_now(fire_deps)
                scheduled_task_scheduler = ScheduledTaskScheduler(
                    store=scheduled_task_store,
                    on_fire=build_on_fire(fire_deps),
                    on_missed=build_on_missed(fire_deps),
                )
            else:
                assert isinstance(scheduled_task_store, ScheduledTaskDispatchStore)
                dispatch_hooks = scheduled_task_dispatch or ScheduledTaskDispatchHooks()
                executor = ClaimedRunExecutor(
                    fire_deps, fire_identity=dispatch_hooks.fire_identity
                )

                scheduled_task_scheduler = PersistentTaskScheduler(
                    store=scheduled_task_store,
                    on_fire=dispatch_hooks.on_fire or executor.fire,
                    on_expired=dispatch_hooks.on_expired or executor.recover,
                    on_purge=partial(cleanup_deleted_watcher, fire_deps),
                    owned_hosts=dispatch_hooks.owned_hosts,
                    dispatch_enabled=dispatch_hooks.dispatch_enabled,
                    poll_interval=dispatch_hooks.poll_interval,
                    fire_stagger=dispatch_hooks.fire_stagger,
                    trigger_poll_policy=dispatch_hooks.trigger_poll_policy,
                    # Skipping assumes the built-in executor's continued-session delivery.
                    busy_until=(
                        build_busy_until(fire_deps) if dispatch_hooks.on_fire is None else None
                    ),
                    session_busy=build_session_busy(fire_deps),
                    session_awaits_answer=build_session_awaits_answer(fire_deps),
                    groups_events=dispatch_hooks.groups_events,
                    poll_seconds=dispatch_config.poll_seconds,
                    renewal_seconds=dispatch_config.renewal_seconds,
                    lease_seconds=dispatch_config.lease_seconds,
                    batch_size=dispatch_config.batch_size,
                    max_startups=dispatch_config.max_startups,
                    recovery_seconds=dispatch_config.recovery_seconds,
                    failure_backoff=lambda: app_inst.state.feature_flags.enabled(
                        Feature.AUTOMATION_FAILURE_BACKOFF
                    ),
                )
                # Events recorded, or a continued session gone idle, start a poll at once.
                session_triggers.install_scheduler_wake(
                    scheduled_task_scheduler.wake, groups_events=dispatch_hooks.groups_events
                )
            app_inst.state.scheduled_task_scheduler = None

            async def start_scheduled_tasks() -> None:
                assert scheduled_task_scheduler is not None
                try:
                    if not automations_v2_enabled and isinstance(
                        scheduled_task_store, ScheduledTaskDispatchStore
                    ):
                        reset = asyncio.create_task(
                            asyncio.to_thread(scheduled_task_store.reset_dispatch_cursors),
                            name="scheduled-task-cursor-reset",
                        )
                        try:
                            await asyncio.shield(reset)
                        except asyncio.CancelledError:
                            # A cancelled waiter cannot stop database writes already in progress.
                            try:
                                await reset
                            except Exception:
                                _logger.exception("Scheduling cursor reset failed during shutdown")
                            raise
                    if isinstance(scheduled_task_scheduler, ScheduledTaskScheduler):
                        app_inst.state.scheduled_task_scheduler = scheduled_task_scheduler
                    await scheduled_task_scheduler.start()
                except Exception:
                    if isinstance(scheduled_task_scheduler, ScheduledTaskScheduler):
                        scheduled_task_scheduler.stop()
                        app_inst.state.scheduled_task_scheduler = None
                    raise
                app_inst.state.scheduled_task_scheduler = scheduled_task_scheduler

            async def retry_scheduler_start() -> None:
                while True:
                    await asyncio.sleep(dispatch_config.startup_retry_seconds)
                    try:
                        await start_scheduled_tasks()
                    except Exception:
                        _logger.exception("Scheduled tasks are not ready; startup will retry")
                    else:
                        return

            try:
                await start_scheduled_tasks()
            except Exception:
                _logger.exception(
                    "Scheduled tasks could not start; retrying every %s seconds",
                    dispatch_config.startup_retry_seconds,
                )
                scheduler_start_retry = asyncio.create_task(
                    retry_scheduler_start(), name="scheduled-task-startup-retry"
                )

            # Turn completion is event-driven, with a lazy-on-read stale-running
            # backstop. Persistent scheduling separately recovers expired startups.

        managed_sandbox_reaper: ManagedSandboxReaper | None = None
        if sandbox_config is not None:
            if host_store is None:
                _logger.warning(
                    "No host store is configured; managed sandbox cleanup will not run"
                )
            else:
                managed_sandbox_reaper = ManagedSandboxReaper(
                    host_store=host_store,
                    sandbox_config=sandbox_config,
                    reap_offline=sandbox_config.reaper.enabled,
                )
                app_inst.state.managed_sandbox_reaper = managed_sandbox_reaper
                await managed_sandbox_reaper.start()

        session_pull_requests.install_refresher(pull_request_refresher)
        install_background_title_coordinator(background_title_coordinator)
        # Reads only for forks, so other sessions' inits need no worker thread.
        unregister_fork_environment_instructions = register_session_instructions_provider(
            ForkEnvironmentInstructionsProvider(conversation_store)
        )
        # Saved prompts exist only where user settings do; the flag is read per session.
        unregister_owner_system_prompt = (
            register_session_instructions_provider(
                OwnerSystemPromptProvider(
                    user_settings_store,
                    conversation_store,
                    project_store,
                    single_user=auth_provider is None,
                    feature_flags=lambda: app_inst.state.feature_flags,
                )
            )
            if user_settings_store is not None
            else None
        )
        # Gated per project inside the provider; it reads nothing with the flag off.
        unregister_factory_instructions = (
            register_session_instructions_provider(
                FactoryInstructionsProvider(
                    app.state.factory, spaces_on=lambda: app.state.spaces_available()
                )
            )
            if app.state.factory is not None
            else None
        )
        # Offered only to Factory sessions; the gateway asks the gate on every call.
        unregister_factory_tools = (
            app.state.factory.register_tool_provider(FactoryTools(app.state.factory))
            if app.state.factory is not None
            else None
        )
        # Recover pending events across replicas, with every scan gated on Factory.
        factory_notifications = build_factory_notifications()
        if factory_notifications is not None:
            factory_notifications.start(turn_end_enabled=factory_background_open)
        from omnigent.factory.stuck_tool_calls import StuckToolCallCheck
        from omnigent.server.routes._sessions.common import running_session_ids

        stuck_tool_calls = (
            StuckToolCallCheck(
                app.state.factory,
                conversation_store,
                app.state.turn_delivery,
                owner_scope=resolved_factory_owner_scope,
                running_sessions=running_session_ids,
            )
            if (
                app.state.factory is not None
                and conversation_store is not None
                and app.state.factory.may_be_enabled()
            )
            else None
        )
        if stuck_tool_calls is not None and conversation_store is not None:
            conversation_store.stuck_tool_call_cleanup_enabled = factory_background_open
            stuck_tool_calls.start()
        # Startup is done; uvicorn starts serving once this lifespan yields.
        froze_startup_heap = _freeze_startup_heap()
        # The session plane serves no ticket writes, so it has nothing to forward.
        remove_ticket_activity_forwarder = (
            _forward_ticket_activity(app) if plane != "session" else None
        )
        try:
            with monitor_event_loop():
                yield
        finally:
            if remove_ticket_activity_forwarder is not None:
                await asyncio.to_thread(remove_ticket_activity_forwarder)
            await stop_child_question_registrations()
            if froze_startup_heap:
                # Lets a process that outlives this server (tests, embedders) collect it.
                gc.unfreeze()
            if stuck_tool_calls is not None:
                if conversation_store is not None:
                    conversation_store.stuck_tool_call_cleanup_enabled = None
                await stuck_tool_calls.stop()
            if factory_notifications is not None:
                await factory_notifications.stop()
            if unregister_factory_instructions is not None:
                unregister_factory_instructions()
            unregister_fork_environment_instructions()
            if unregister_owner_system_prompt is not None:
                unregister_owner_system_prompt()
            if unregister_factory_tools is not None:
                unregister_factory_tools()
            install_background_title_coordinator(None)
            session_pull_requests.install_refresher(None)
            # Record the events the trigger worker still holds, briefly; then another app
            # in this process must not record into this one's stores.
            await asyncio.to_thread(session_triggers.flush)
            session_triggers.configure(None)
            await pull_request_refresher.aclose()
            await stop_factory_retention()
            await runner_session_initializer.shutdown()
            if app.state.factory is not None:
                await app.state.factory.stop_role_starts()
            await app.state.role_session_create.aclose()
            if app.state.factory is not None:
                await app.state.factory.stop_session_events()
                app.state.factory.close()
            if scheduler_start_retry is not None:
                scheduler_start_retry.cancel()
                with suppress(asyncio.CancelledError):
                    await scheduler_start_retry
            # DB dispatch owns startup tasks/heartbeats; legacy scheduling owns timers.
            if isinstance(scheduled_task_scheduler, PersistentTaskScheduler):
                await scheduled_task_scheduler.stop()
            elif scheduled_task_scheduler is not None:
                scheduled_task_scheduler.stop()
            if managed_sandbox_reaper is not None:
                await managed_sandbox_reaper.shutdown()
            metrics_publish_task.cancel()
            with suppress(asyncio.CancelledError):
                await metrics_publish_task
            # Stop in-flight background managed-sandbox launches so a
            # slow provision doesn't outlive the ASGI shutdown, after giving
            # unbound ones the deployment's drain to bind their host (see the
            # hook's docstring).
            from omnigent.server.routes.sessions import cancel_managed_launch_tasks

            await cancel_managed_launch_tasks(
                drain_s=sandbox_config.shutdown_drain_s if sandbox_config is not None else 0.0
            )
            if startup_inputs is not None:
                await startup_inputs.shutdown()
            if factory_inputs is not None and factory_inputs is not startup_inputs:
                await factory_inputs.shutdown()
            if host_session_recoverer is not None:
                await host_session_recoverer.shutdown()
            await background_title_coordinator.shutdown()
            _uninstall_subagent_block_notifier()
            set_resource_registry(None)
            set_runner_ws_factory(None)
            set_runner_direct_attach_resolver(None)
            set_runner_router(None)
            await runner_router.aclose()

            set_harness_process_manager(None)
            await harness_pm.shutdown()
            await get_terminal_registry().shutdown()
            # Shut down all AP-side MCP connections opened by the proxy
            # endpoint. Best-effort — individual close failures are logged
            # inside shutdown_all().
            await _mcp_pool.shutdown_all()
            if space_store is not None:
                # Off the loop: closing can join threads and close database connections.
                try:
                    await asyncio.to_thread(space_store.close)
                except Exception:
                    _logger.exception("Space store failed to close at shutdown")

    from omnigent.server.auth import AccountAuthorityMiddleware, UnifiedAuthProvider

    runner_account_store = (
        account_store
        if isinstance(auth_provider, UnifiedAuthProvider) and auth_provider._source == "accounts"
        else None
    )

    from omnigent.server.agent_session_scope import AgentSessionScope

    agent_scope = AgentSessionScope(
        conversation_store,
        permission_store=permission_store,
        auth_provider=auth_provider,
        project_store=project_store,
    )
    # Apply Factory isolation to every route that names a session.
    app = FastAPI(
        title="Omnigent Server",
        lifespan=_lifespan,
        dependencies=[Depends(agent_scope.dependency())],
    )
    app.state.agent_session_scope = agent_scope
    from omnigent.runtime import telemetry

    telemetry.instrument_fastapi_app(app)
    # Expose the registry on app.state so integration tests and
    # diagnostics can verify that the production app wires the route
    # and WSTunnelTransport to the same session registry.
    app.state.tunnel_registry = tunnel_registry
    app.state.runner_router = runner_router
    app.state.runner_session_initializer = runner_session_initializer
    app.state.background_title_coordinator = background_title_coordinator
    app.state.host_registry = host_registry
    app.state.host_sharded = host_sharded
    app.state.user_settings_store = user_settings_store
    from omnigent.db.db_models import current_workspace_id
    from omnigent.planes.api import TurnDelivery, TurnDeliveryRequest, delivery_keeps_level_cap
    from omnigent.planes.inprocess import InProcessSessionEvents, InProcessTurnDelivery
    from omnigent.server.startup_inputs import ManagedStartupInputs

    # Only managed creates accept a durable first input, and only managed hosts
    # need their startup recovered on the replica holding the tunnel.
    startup_inputs = (
        ManagedStartupInputs(
            conversation_store, host_registry, runner_recovery_enabled=runner_inputs_recovery
        )
        if sandbox_config is not None and sandbox_config.managed_launch_supported
        else None
    )
    app.state.startup_inputs = startup_inputs
    # Factory hands ticket activity to sessions through the same saved inputs; without
    # managed launches it gets a queue of its own, which only Factory deliveries fill.
    factory_inputs = (
        startup_inputs
        if startup_inputs is not None or project_store is None
        else ManagedStartupInputs(
            conversation_store, host_registry, runner_recovery_enabled=runner_inputs_recovery
        )
    )

    app.state.session_inputs = factory_inputs
    # Deployments can replace this session-side boundary before workers start.
    app.state.turn_delivery = (
        turn_delivery if turn_delivery is not None else InProcessTurnDelivery(app, factory_inputs)
    )

    async def deliver_factory_turn(
        session: "Conversation",
        text: str,
        *,
        actor: TurnActor,
        stable_id: str,
        automatic: str | None,
        connection_delivery: dict[str, str] | None = None,
    ) -> bool | None:
        """Save a Factory turn that acts as *actor*, kept at the actor's cap until it ends."""
        if factory_inputs is None or session.project_id is None:
            return False
        delivery: TurnDelivery = app.state.turn_delivery
        if actor.level_cap is not None and not delivery_keeps_level_cap(delivery):
            # A delivery that can't keep the cap would run the turn at its user's own level.
            _logger.warning("Not delivering a capped Factory turn to session %s", session.id)
            return False
        return await delivery.deliver(
            session.id,
            TurnDeliveryRequest(
                workspace_id=current_workspace_id(),
                text=text,
                user_id=actor.user_id,
                stable_id=stable_id,
                automatic=automatic,
                project_id=session.project_id,
                connection_delivery=connection_delivery,
                level_cap=actor.level_cap,
            ),
        )

    # A connection's receipts reach its router through the same turn path.
    app.state.deliver_factory_turn = deliver_factory_turn

    def default_factory_owner_scope(owner_id: str | None) -> AbstractContextManager[object]:
        """A project owner's account scope, at their account's current generation."""
        account = (
            permission_store.get_user(owner_id)
            if permission_store is not None and owner_id
            else None
        )
        generation = account.account_generation if account is not None else None
        return account_authority_scope(owner_id, generation)

    resolved_factory_owner_scope = (
        default_factory_owner_scope if factory_owner_scope is None else factory_owner_scope
    )
    app.state.permission_store = permission_store
    app.state.factory_owner_scope = resolved_factory_owner_scope
    app.state.host_store = host_store
    app.state.scheduled_task_store = scheduled_task_store
    app.state.mcp_gateway_backend = mcp_gateway_backend
    app.state.mcp_registry = mcp_registry
    app.state.mcp_registry_auth = auth_provider
    app.state.runner_tunnel_tokens = runner_tunnel_tokens

    def _admit_host_launch(
        host_id: str,
        session_id: str,
        owner: str | None,
        generation: str | None,
        allow_unbound: bool,
        transfer_from_host_id: str | None,
    ) -> None:
        """Authorize the launch and validate its host against the saved agent."""
        if host_store is not None:
            host_store.admit_launch(
                host_id,
                session_id,
                owner,
                generation,
                allow_unbound,
                transfer_from_host_id,
                require_account_owner=runner_account_store is not None,
            )
        from omnigent.server.runtime_compatibility import require_session_runtime_support

        connection = host_registry.get(host_id)
        if connection is not None:
            conv = conversation_store.get_conversation(session_id)
            if conv is not None:
                require_session_runtime_support(
                    conv,
                    connection.hello.capabilities,
                    component="host",
                    agent_store=agent_store,
                    agent_cache=agent_cache,
                )

    host_registry.launch_authorizer = _admit_host_launch
    app.state.agent_store = agent_store
    app.state.sandbox_config = sandbox_config
    app.state.branding_snapshot = branding_snapshot
    app.state.picker_curation = picker_curation
    app.state.feature_flags = resolved_feature_flags
    serve_feature_flags(lambda: app.state.feature_flags)
    if project_access_provider is None:
        # Only consulted under the Factory gate, which also needs a project store.
        project_access_provider = (
            SqlProjectShareProvider(project_store.storage_location)
            if project_store is not None
            else DefaultProjectAccessProvider()
        )
    app.state.factory_sharing_allowed = factory_sharing_allowed
    # The one place the sharing mode caps project access, for every caller.
    app.state.project_access_provider = SharingPolicyProvider(
        project_access_provider,
        state=app.state,
        conversations=conversation_store,
        # A deployment setting, read on each call so it can be set after create_app.
        cap_project_levels=lambda: getattr(app.state, "factory_cap_project_levels", True),
    )
    if project_store is not None:
        project_store.set_access_provider(app.state.project_access_provider)
    app.state.harness_install = app_harness_install
    # Read by the import route per request.
    app.state.import_save_concurrency = import_save_concurrency
    app.state.sidebar_owner_filter_all_default = sidebar_owner_filter_all_default
    app.state.mcp_disabled_servers = app_mcp_disabled_servers
    app.state.automations = True if automations is None else automations
    app.state.policy_modules = list(policy_modules or [])

    def automations_available() -> bool:
        return (
            automations_enabled
            and scheduled_task_store is not None
            and deployment_gate_enabled(app.state.automations, "automations")
        )

    app.state.automations_available = automations_available

    def session_triggers_available() -> bool:
        """Whether event triggers are on now: automations, the database scheduler, the flag."""
        return (
            automations_available()
            and automations_v2_enabled
            and app.state.feature_flags.enabled(Feature.SESSION_TRIGGERS)
        )

    app.state.session_triggers_available = session_triggers_available
    user_inbox_gate: DeploymentGate = (
        resolved_feature_flags.enabled(Feature.USER_INBOX) if user_inbox is None else user_inbox
    )
    proactive_agent_gate: DeploymentGate = (
        resolved_feature_flags.enabled(Feature.PROACTIVE_AGENT)
        if proactive_agent is None
        else proactive_agent
    )

    main_session_gate: DeploymentGate = (
        (lambda: app.state.feature_flags.enabled(Feature.MAIN_SESSION))
        if main_session is None
        else main_session
    )

    def main_session_available() -> bool:
        """Whether the deployment offers this request's caller a Main session."""
        return user_settings_store is not None and deployment_gate_enabled(
            main_session_gate, "main_session"
        )

    def inbox_items_available() -> bool:
        """Whether agents can post to this request's caller's Inbox."""
        return inbox_item_store is not None and deployment_gate_enabled(
            user_inbox_gate, "user_inbox"
        )

    def inbox_items_enabled_for(_user_id: str) -> bool:
        """Whether a user's sessions get the Inbox tools and their Inbox serves items.

        There is no per-user setting: evaluate it in that user's request or
        identity scope, since the deployment gate may read the current user.
        """
        return inbox_items_available()

    def proactive_agent_available() -> bool:
        """Whether the deployment offers the proactive agent to this request's caller.

        The agent posts to the Inbox, so it needs agent Inbox items too, and
        its settings routes, which the web client reads before showing its tab.
        """
        return (
            inbox_items_available()
            and proactive_agent_settings_store is not None
            and deployment_gate_enabled(proactive_agent_gate, "proactive_agent")
        )

    def proactive_agent_enabled_for(user_id: str) -> bool:
        """Whether the proactive agent runs for *user_id*: the deployment gate and both settings.

        Other agents' Inbox items do not depend on it. Evaluated in that user's
        request or identity scope, since the deployment gate may read the current user.
        """
        if not proactive_agent_available() or proactive_agent_settings_store is None:
            return False
        return all(proactive_agent_settings_store.read(user_id))

    def factory_enabled_for(owner_id: str | None) -> bool:
        """Resolve the owner's Factory flag without inheriting the caller's identity."""
        return deployment_gate_enabled(
            lambda: app.state.feature_flags.enabled_for(Feature.FACTORY, owner_id), "factory"
        )

    app.state.inbox_items_available = inbox_items_available
    app.state.inbox_items_enabled_for = inbox_items_enabled_for
    app.state.factory_enabled_for = factory_enabled_for
    # The forwarded cap switch is read with no user, neither a named owner nor the current
    # request's, so saving, enforcing and clearing a cap all get the same switch answer.
    # Factory's own opt-in is still checked per owner. A failed read raises: requests are
    # refused and a clear keeps the cap, since reading it as off would drop a saved cap.
    app.state.factory_forwarded_caps_enabled = lambda: app.state.feature_flags.enabled_for(
        Feature.FACTORY_FORWARDED_TURN_CAPS, None
    )
    # The personal agent listing filters project agents out in SQL, but only
    # while Factory is on for the owner whose agents it reads: resolved live
    # and per owner, the same gate Factory's own runtime reads — never a
    # "might be enabled" answer, which would run the listing's orphan
    # recovery for owners Factory is off for. Recovery rides the same gate,
    # since only a filtered listing can hide an agent whose project is
    # already gone.
    agent_store.set_factory_available(factory_enabled_for)
    # Factory's stores open lazily, only once a gated path asks for them.
    app.state.factory = (
        FactoryRuntime(
            project_store.storage_location,
            enabled_for=factory_enabled_for,
            may_be_enabled=lambda: app.state.feature_flags.may_be_enabled(Feature.FACTORY),
            background_enabled=lambda: deployment_gate_enabled(
                app.state.factory_background_gate, "factory_background_gate"
            ),
            access_provider=app.state.project_access_provider,
            conversation_store=conversation_store,
            session_owner=partial(session_owner_id, conversation_store, permission_store),
            permission_store=permission_store,
            register_session_delete_hook=plane != "project",
            ticket_writes=ticket_writes,
            ticket_writes_enabled=ticket_writes_enabled,
            authenticated=auth_provider is not None,
            project_store=project_store,
            session_ids=lambda: (
                getattr(app.state, "factory_session_ids", None) or UUID_SESSION_IDS
            ),
            factory_tables_ready=project_store.factory_tables_ready,
            sql_grants_ready=project_store.sql_grants_ready,
            ticket_numbers_ready=project_store.ticket_numbers_ready,
            owner_handoffs_enabled=lambda: deployment_gate_enabled(
                lambda: app.state.feature_flags.enabled(Feature.FACTORY_OWNER_HANDOFFS),
                "factory_owner_handoffs",
            ),
            agent_store=agent_store,
            agent_cache=agent_cache,
            scheduled_task_store=scheduled_task_store,
            artifact_store=artifact_store,
            file_store=file_store,
            comment_store=comment_store,
            beta_ready=lambda: deployment_gate_enabled(
                app.state.factory_beta_ready, "factory_beta_ready"
            ),
        )
        if project_store is not None
        else None
    )
    if app.state.factory is not None:
        app.state.factory.configure_slack_managers(app.state)
    app.state.session_events = (
        session_events
        if session_events is not None
        else InProcessSessionEvents(app.state.factory)
        if app.state.factory is not None
        else None
    )
    # Saved inputs are delivered with the session access projects confer, as requests are.
    from omnigent.planes.inprocess import InProcessRoleSessions

    app.state.role_session_create = InProcessRoleSessions(app, conversation_store)
    app.state.role_sessions = (
        role_sessions
        if role_sessions is not None
        else None
        if plane == "project"
        else app.state.role_session_create
    )
    # Wherever ticket writes are served: plans a write's events right after commit, with the
    # outbox's settings, so a turn goes through turn_delivery without waiting for the outbox.
    # Deployments whose outbox can't read a project's events outside a request rely on this,
    # and in `all` the outbox settles anything the push leaves.
    app.state.factory_push = (
        FactoryNotifications(
            app.state.factory,
            deliver_factory_turn,
            owner_scope=factory_owner_scope,
            default_owner_scope=default_factory_owner_scope,
            batch_writes_enabled=lambda: deployment_gate_enabled(
                lambda: app.state.feature_flags.enabled(Feature.FACTORY_DIGEST_WRITES),
                "factory_digest_writes",
            ),
            undelivered_notices_enabled=undelivered_notices_enabled,
            agent_role_mentions_enabled=lambda: deployment_gate_enabled(
                lambda: app.state.feature_flags.enabled(Feature.FACTORY_AGENT_ROLE_MENTIONS),
                "factory_agent_role_mentions",
            ),
            background_enabled=lambda: deployment_gate_enabled(
                app.state.factory_background_gate, "factory_background_gate"
            ),
            # Only the project plane's push starts its loops, once a write opens the gate.
            counts_expired=plane != "project",
            on_write=start_project_factory_loops_after_write if plane == "project" else None,
        )
        if plane != "session" and app.state.factory is not None
        else None
    )

    queues = (startup_inputs, factory_inputs)
    for inputs in {id(queue): queue for queue in queues if queue is not None}.values():
        inputs.session_access = app.state.factory
    app.state.proactive_agent_available = proactive_agent_available
    app.state.main_session_available = main_session_available
    app.state.proactive_agent_enabled_for = proactive_agent_enabled_for

    # Read by the Lead's home_space_set tool to check a Space before linking it.
    app.state.space_store = space_store
    app.state.spaces_available = lambda: (
        space_store is not None and app.state.feature_flags.enabled(Feature.SPACES)
    )
    # Off refuses new grants and template links; existing grants keep working.
    app.state.space_sharing_available = lambda: (
        app.state.spaces_available() and app.state.feature_flags.enabled(Feature.SPACE_SHARING)
    )
    # Optional async ``space_sharing_available`` for /v1/info, for a gate that blocks to read.
    app.state.space_sharing_info = None
    app.state.memory_available = lambda: (
        memory_store is not None and app.state.feature_flags.enabled(Feature.MEMORY)
    )
    app.state.memory_search_available = lambda: (
        app.state.memory_available() and memory_store is not None and memory_store.supports_search
    )
    app.state.scheduled_task_dispatch_enabled = automations_v2_enabled
    app.state.scheduled_task_session_triggers_enabled = session_triggers_enabled
    # Agent timers are scheduled tasks only the database scheduler fires. Creating them
    # waits for the release feature, until every server on the database reads them.
    app.state.session_timers_enabled = (
        automations_enabled
        and automations_v2_enabled
        and scheduled_task_store is not None
        and resolved_feature_flags.enabled(Feature.SESSION_TIMERS)
    )
    # Separate from dispatch: schedulers accept one-time rules from this release on,
    # and creating them waits until every scheduler on the database does.
    app.state.one_time_automations_enabled = automations_v2_enabled and (
        resolved_feature_flags.enabled(Feature.ONE_TIME_AUTOMATIONS)
    )
    # Saving retries waits until every scheduler on the database applies the retry rules.
    app.state.automation_retries_enabled = automations_v2_enabled and (
        resolved_feature_flags.enabled(Feature.AUTOMATION_RETRIES)
    )
    # Saving an overlap mode waits until every scheduler on the database follows it.
    app.state.automation_overlap_mode_enabled = automations_v2_enabled and (
        resolved_feature_flags.enabled(Feature.AUTOMATION_OVERLAP_MODE)
    )
    # Queuing waits, in turn, until every one of them holds a queued run back.
    app.state.automation_overlap_queue_enabled = app.state.automation_overlap_mode_enabled and (
        resolved_feature_flags.enabled(Feature.AUTOMATION_OVERLAP_QUEUE)
    )

    app.state.scheduled_task_store = scheduled_task_store
    # Read when a run's session launches another, which gets the automation's policies.
    app.state.policy_store = policy_store
    app.state.proactive_provisioner = ProactiveProvisioner()

    def reseed_proactive_agent(*, only_if_overridden: bool = False) -> None:
        """Rebuild the proactive agent's bundle with the workspace's prompt override.

        :param only_if_overridden: Skip the rebuild when there is no override,
            as at startup, where seeding already wrote the bundled prompt.
        """
        override = (
            proactive_agent_settings_store.read_prompt_override()
            if proactive_agent_settings_store is not None
            else None
        )
        if override is None and only_if_overridden:
            return
        _ensure_default_proactive_agent(
            agent_store, artifact_store, agent_cache, prompt_override=override
        )

    app.state.reseed_proactive_agent = reseed_proactive_agent
    # Deployment base path (e.g. "/proxy/6767"), so route handlers that build
    # a full-page redirect (not covered by BasePathMiddleware's inbound-only
    # strip) can prefix it themselves. "" for a root deployment.
    app.state.base_path = resolved_base_path
    # GitHub App integration: enabled only when both the config and the
    # connection store are wired. The client is stateless (holds config),
    # built once and reused for the connect flow.
    # Per-user connection providers (GitHub, ...). One registry entry per
    # provider (connections_registry) drives uniform wiring: each gets
    # ``app.state.<name>_{config,store,client}``, populated only when both its
    # config and its store are present, else None. The info endpoint's
    # enabled_connections list and the router mounting below both read these.
    from omnigent.server.connections_registry import connection_providers

    _connection_inputs = {
        "github": (github_config, github_store),
        "databricks": (databricks_config, databricks_store),
    }
    for _provider in connection_providers():
        _cfg, _store = _connection_inputs.get(_provider.name, (None, None))
        _on = _cfg is not None and _store is not None
        setattr(app.state, f"{_provider.name}_config", _cfg if _on else None)
        setattr(app.state, f"{_provider.name}_store", _store if _on else None)
        setattr(
            app.state,
            f"{_provider.name}_client",
            _provider.client_factory(_cfg) if _on else None,
        )
    # Managed-sandbox owner identity: a launcher that acts as the host's owner
    # (e.g. the `databricks` provider) resolves that user's
    # connected credential through these, keyed by connection provider.
    if sandbox_config is not None:
        from dataclasses import replace as _dc_replace

        from omnigent.server.connections_registry import blocking_owner_resolver

        _owner_credentials = {
            _provider.name: blocking_owner_resolver(
                _provider.owner_identity_resolver,
                store=getattr(app.state, f"{_provider.name}_store"),
                client=getattr(app.state, f"{_provider.name}_client"),
            )
            for _provider in connection_providers()
            if _provider.owner_identity_resolver is not None
            and getattr(app.state, f"{_provider.name}_store", None) is not None
        }

        def factory_project_enabled(project_id: str | None) -> bool:
            factory = app.state.factory
            if factory is None or project_id is None or not factory.may_be_enabled():
                return False
            project = factory.project(project_id, refresh_gate=False)
            return project is not None and factory.project_active(project)

        if app.state.factory is not None:
            sandbox_config = _dc_replace(
                sandbox_config, factory_project_enabled=factory_project_enabled
            )
        if _owner_credentials:
            sandbox_config = _dc_replace(sandbox_config, owner_credentials=_owner_credentials)
        app.state.sandbox_config = sandbox_config
    from omnigent.server.host_session_recovery import HostSessionRecoverer

    host_session_recoverer = (
        HostSessionRecoverer(
            conversation_store,
            host_registry,
            host_store,
            runner_router,
            runner_session_initializer,
            sandbox_config=sandbox_config,
            deployment_gate=host_session_recovery,
            recovery_prompt=(server_config or {}).get("recovery_prompt"),
            startup_inputs=factory_inputs,
            app=app,
        )
        if host_store is not None and host_session_recovery is not False
        else None
    )
    app.state.host_session_recoverer = host_session_recoverer

    from omnigent.server.sandbox_profiles import SandboxProfileCatalog

    sandbox_profiles = (
        SandboxProfileCatalog(conversation_store, sandbox_config, host_store)
        if host_store is not None and resolved_feature_flags.enabled(Feature.SANDBOX_PROFILES)
        else None
    )
    app.state.sandbox_profiles = sandbox_profiles
    if host_store is not None and sandbox_profiles is not None:

        def admit_profiled_launch(
            host_id: str,
            session_id: str,
            owner: str | None,
            generation: str | None,
            allow_unbound: bool = False,
            transfer_from_host_id: str | None = None,
        ) -> None:
            _admit_host_launch(
                host_id,
                session_id,
                owner,
                generation,
                allow_unbound,
                transfer_from_host_id,
            )
            host = host_store.get_host(host_id)
            sandbox_profiles.require_session_host(
                session_id,
                host_id,
                bind=not allow_unbound and transfer_from_host_id is None,
                sandbox_provider=host.sandbox_provider if host is not None else None,
                user_id=host.user_id if host is not None else None,
                host=host,
            )

        host_registry.launch_authorizer = admit_profiled_launch
    # Admin roster: the config ``admins:`` list (canonical) union'd with the
    # runtime-editable ``<data_dir>/admins`` file. Built once here so BOTH the
    # admin-gated auth routes AND ``/v1/me``'s is_admin computation consult the
    # same source — otherwise an identity listed in the file but not yet
    # promoted (``promote_if_listed`` runs at login) would be authorized by the
    # routes yet see no admin chrome. The file portion lazily reloads on mtime
    # change (no restart).
    from omnigent.server.admin_list import load_admin_list, promote_if_listed

    admin_list = load_admin_list(extra=frozenset(admins or ()))
    # Session-sharing policy, normalized to a per-request callable, plus a
    # ``sharing_mode_writable`` flag gating the admin ``PUT /v1/sharing``
    # endpoint.
    #
    # ``None`` (the OSS default): ``OMNIGENT_SHARING_MODE`` sets the boot
    # default, but an admin-set override file (``<data_dir>/sharing_mode``,
    # written from Settings → Sharing) takes precedence when present — read per
    # request so a change applies without a restart. Editable here.
    #
    # A static value or a callable (managed/embedded deploys, e.g. a Databricks
    # SAFE flag) is authoritative and NOT editable via the admin endpoint.
    if sharing_mode is None:
        from omnigent.server.sharing_settings import read_sharing_mode_override

        _sharing_env_default = SharingMode.coerce(os.environ.get("OMNIGENT_SHARING_MODE"))

        def _resolve_sharing_mode() -> SharingMode:
            override = read_sharing_mode_override()
            return override if override is not None else _sharing_env_default

        app.state.sharing_mode = _resolve_sharing_mode
        app.state.sharing_mode_writable = True
    elif callable(sharing_mode):
        _sharing_callable = sharing_mode
        app.state.sharing_mode = lambda: SharingMode.coerce(_sharing_callable())
        app.state.sharing_mode_writable = False
    else:
        _sharing_static = SharingMode.coerce(sharing_mode)
        app.state.sharing_mode = lambda: _sharing_static
        app.state.sharing_mode_writable = False
    # Public (anyone-with-the-link) access policy, same shape as sharing_mode
    # above and independent of it. ``None`` reads ``OMNIGENT_PUBLIC_SHARING``
    # (default enabled) with a ``<data_dir>/public_sharing`` file override,
    # editable from the admin panel; a static bool or callable is authoritative
    # and not editable there.
    if public_sharing is None:
        from omnigent.server.sharing_settings import (
            public_sharing_env_default,
            read_public_sharing_override,
        )

        _public_env_default = public_sharing_env_default()

        def _resolve_public_sharing() -> bool:
            override = read_public_sharing_override()
            return override if override is not None else _public_env_default

        app.state.public_sharing = _resolve_public_sharing
        app.state.public_sharing_writable = True
    elif callable(public_sharing):
        _public_callable = public_sharing
        app.state.public_sharing = lambda: bool(_public_callable())
        app.state.public_sharing_writable = False
    else:
        _public_static = bool(public_sharing)
        app.state.public_sharing = lambda: _public_static
        app.state.public_sharing_writable = False
    from omnigent.server.sharing_settings import (
        DefaultPublicSessions,
        PublicSharingMaxLevel,
        PublicSharingPolicyMiddleware,
        public_sharing_max_level_env_default,
        read_public_sharing_max_level_override,
    )

    app.state.public_edit_available = (
        authentication_requires_identity(auth_provider) and permission_store is not None
    )
    _public_max_env = public_sharing_max_level_env_default()

    def _resolve_public_sharing_max_level() -> PublicSharingMaxLevel:
        from omnigent.server.auth import local_single_user_enabled

        if not app.state.public_edit_available or local_single_user_enabled():
            return PublicSharingMaxLevel.READ
        if public_sharing_max_level is None:
            override = read_public_sharing_max_level_override()
            return override if override is not None else _public_max_env
        value = (
            public_sharing_max_level()
            if callable(public_sharing_max_level)
            else public_sharing_max_level
        )
        return PublicSharingMaxLevel.coerce(value)

    app.state.public_sharing_max_level = _resolve_public_sharing_max_level
    app.state.public_sharing_max_level_writable = public_sharing_max_level is None
    # Default-public policy for NEW sessions, same shape as public_sharing.

    if default_public_sessions is None:
        from omnigent.server.sharing_settings import (
            default_public_sessions_env_default,
            read_default_public_sessions_override,
        )

        _default_public_env = default_public_sessions_env_default()

        def _resolve_default_public_sessions() -> DefaultPublicSessions:
            override = read_default_public_sessions_override()
            return override if override is not None else _default_public_env

        app.state.default_public_sessions = _resolve_default_public_sessions
        app.state.default_public_sessions_writable = True
    elif callable(default_public_sessions):
        _default_public_callable = default_public_sessions
        app.state.default_public_sessions = lambda: DefaultPublicSessions.coerce(
            _default_public_callable()
        )
        app.state.default_public_sessions_writable = False
    else:
        _default_public_static = DefaultPublicSessions.coerce(default_public_sessions)
        app.state.default_public_sessions = lambda: _default_public_static
        app.state.default_public_sessions_writable = False
    from omnigent.server.sharing_settings import (
        SiblingSessionDestinations,
        read_sibling_session_destinations_override,
    )

    if sibling_session_destinations is None:

        def _resolve_sibling_session_destinations() -> SiblingSessionDestinations:
            override = read_sibling_session_destinations_override()
            return override or SiblingSessionDestinations.ANY_HOST

        app.state.sibling_session_destinations = _resolve_sibling_session_destinations
    elif callable(sibling_session_destinations):
        _sibling_callable = sibling_session_destinations
        app.state.sibling_session_destinations = lambda: SiblingSessionDestinations.coerce(
            _sibling_callable()
        )
    else:
        _sibling_static = SiblingSessionDestinations.coerce(sibling_session_destinations)
        app.state.sibling_session_destinations = lambda: _sibling_static
    app.state.sibling_session_destinations_writable = sibling_session_destinations is None
    from omnigent.server.sharing_settings import (
        peer_session_messaging_available,
        peer_session_messaging_enabled,
    )

    # Deployment limits still apply under a pinned setting.
    if peer_session_messaging is None:
        app.state.peer_session_messaging = lambda: peer_session_messaging_enabled(
            app.state.feature_flags
        )
    elif callable(peer_session_messaging):
        _peer_callable = peer_session_messaging
        app.state.peer_session_messaging = lambda: (
            peer_session_messaging_available(app.state.feature_flags) and bool(_peer_callable())
        )
    else:
        _peer_static = bool(peer_session_messaging)
        app.state.peer_session_messaging = lambda: (
            peer_session_messaging_available(app.state.feature_flags) and _peer_static
        )
    app.state.peer_session_messaging_writable = peer_session_messaging is None
    from omnigent.server.server_config import parse_filesystem_attachment_policy

    if callable(filesystem_attachment_allowed_extensions):
        _allowed_extensions = filesystem_attachment_allowed_extensions

        def _resolve_filesystem_attachment_policy() -> "FilesystemAttachmentPolicy":
            return parse_filesystem_attachment_policy(_allowed_extensions())

        app.state.filesystem_attachment_policy = _resolve_filesystem_attachment_policy
    else:
        # A static setting is parsed once; /v1/info serves it without file reads.
        _static_policy = parse_filesystem_attachment_policy(
            resolved_server_config.get("filesystem_attachment_allowed_extensions")
            if filesystem_attachment_allowed_extensions is None
            else filesystem_attachment_allowed_extensions
        )
        app.state.filesystem_attachment_policy = lambda: _static_policy
    if comment_sharing is None:
        # The feature provider is resolved at each use, unlike OMNIGENT_FEATURES,
        # which is read at startup, so an embedded deployment can answer live.
        app.state.comment_sharing = lambda: app.state.feature_flags.enabled(
            Feature.COMMENT_SHARING
        )
    elif callable(comment_sharing):
        _comment_callable = comment_sharing
        app.state.comment_sharing = lambda: bool(_comment_callable())
    else:
        _comment_static = bool(comment_sharing)
        app.state.comment_sharing = lambda: _comment_static
    app.state.session_leave = lambda: deployment_gate_enabled(session_leave, "session_leave")
    # Tracks in-flight background managed-host launches (POST
    # /v1/sessions returns before the sandbox exists) so a message
    # racing the provision can rendezvous instead of failing with
    # "no runner bound". Always wired — cheap, and post_event probes
    # it regardless of whether managed hosts are configured.
    from omnigent.server.managed_hosts import ManagedLaunchTracker

    app.state.managed_launches = ManagedLaunchTracker()
    app.state.server_metrics = server_metrics
    app.state.server_metrics_otel = server_metrics_otel
    # Optional deployment-configured host liveness window. A zero-arg callable is
    # evaluated on each use, so a change applies without a restart; a scalar
    # freezes it at boot. Left unset when None so readers fall back to the module
    # default.
    if host_liveness_ttl_s is not None:
        app.state.host_liveness_ttl_s = (
            host_liveness_ttl_s
            if callable(host_liveness_ttl_s)
            else (lambda _v=float(host_liveness_ttl_s): _v)
        )
    # The "host not on this replica" classifier has no request to read app.state
    # from, so register the same window there; reset when unset so an app built
    # without it doesn't inherit a previous app's TTL.
    configure_host_liveness_ttl(getattr(app.state, "host_liveness_ttl_s", None))

    from omnigent.server.single_flight import PollSingleFlightMiddleware, single_flight_enabled

    app.add_middleware(
        PollSingleFlightMiddleware,
        enabled=lambda: (
            app.state.feature_flags.enabled(Feature.SERVING_CAPACITY) and single_flight_enabled()
        ),
    )
    app.add_middleware(_WebSocketMetricsMiddleware, metrics=server_metrics)
    # Lets session responses show the comment level only to clients that
    # advertise it (older bundles would read 5 as edit/owner).
    app.add_middleware(ClientCapabilitiesMiddleware)
    # CSWSH guard: reject cross-origin WebSocket handshakes before any
    # route accepts them. Added after the metrics middleware so it is the
    # outermost WS middleware — a forbidden origin is closed without even
    # reaching the metrics counter (which only counts on accept anyway).
    app.add_middleware(WebSocketOriginMiddleware)
    admin_view_supported = (
        authentication_requires_identity(auth_provider) and permission_store is not None
    )
    if admin_view_supported:
        app.add_middleware(AdminViewMiddleware)
    # Give the tool-policy ASK gate (which forwards the native-terminal
    # approval popup from a parked-gate background task, off any
    # request/route closure) the runner router so it can reach the bound
    # runner.
    set_server_runner_router(runner_router)
    # Same pattern for the host registry: asleep claude-native sessions
    # refill their model catalog from the session's host, from background
    # tasks with no request in scope.
    set_server_host_registry(host_registry)
    # Mirror per-session live state (turn status, pending-approval count,
    # runner liveness) onto the conversations row so replicas that don't
    # hold a session's runner tunnel serve the same sidebar fields. The
    # scheduled-task store additionally enables the event-driven
    # run-completion hook (persist_scheduled_run_completion) fired from
    # _publish_status when a fired conversation's turn reaches terminal.
    session_live_state.configure(
        conversation_store, scheduled_task_store, host_session_recoverer=host_session_recoverer
    )
    # Extend a managed sandbox while its runner tunnel is live (the managed-path
    # caller for SandboxHostLauncher.keep_alive); no-op without a sandbox config.
    managed_host_keepalive.configure(conversation_store, host_store, sandbox_config)
    pending_elicitations.set_count_persist_hook(session_live_state.persist_pending_count)

    # Pure ASGI, so a streamed response's chunks go straight to the client
    # (see ``_HttpMetricsMiddleware``). ``add_middleware`` at this same position
    # keeps the middleware-stack ordering the former decorator had.
    app.add_middleware(
        _HttpMetricsMiddleware,
        metrics=server_metrics,
        otel=server_metrics_otel,
        auth_provider=auth_provider,
    )

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(
        request: Request,
        exc: OmnigentError,
    ) -> JSONResponse:
        """
        Convert application errors to structured JSON responses.

        :param request: The incoming request; its path supplies the session id
            threaded into the error log.
        :param exc: The application error.
        :returns: A JSON response with the error code and message.
        """
        # Stamp attribution onto the per-request audit-envelope row (table-only,
        # one per request) for EVERY code, so the 4xx we deliberately don't log
        # to the ERROR stream are still queryable by owner/impact/phase. The
        # dedicated ERROR/WARN logs below stay reserved for the 5xx and the
        # offline-runner state, keeping the ERROR stream low-noise (see #6242).
        add_audit_attrs(
            code=str(exc.code),
            http_status=str(exc.http_status),
            error_category=exc.category.value,
            error_impact=exc.impact.value,
            error_phase=exc.phase.value,
        )
        # An import rejected before its stream starts (host offline, unreachable, ...)
        # is a 4xx whose only specific signal is the import code in the body; record it
        # too.
        import_code = exc.fields.get("import_code")
        if isinstance(import_code, str):
            add_audit_attrs(import_code=import_code)
        if exc.code in {ErrorCode.RUNNER_UNAVAILABLE, ErrorCode.SANDBOX_STARTING}:
            # A session state, not a fault: the user's machine is asleep, the
            # host disconnected or the sandbox is still starting, and clients
            # render it as a reconnect or hold affordance. Through the 5xx arm
            # every poll of an offline session (or held resend) added an
            # "Internal error" plus a stack, which is what buried the real 500s.
            _logger.warning(
                "Runner unavailable: %s",
                exc.message,
                extra=_error_audit_extra(
                    request,
                    phase="unavailable",
                    code=str(exc.code),
                    http_status="503",
                    error_category=exc.category.value,
                    error_impact=exc.impact.value,
                    error_phase=exc.phase.value,
                ),
            )
        elif exc.code == ErrorCode.HOST_OFFLINE:
            # Same reasoning as RUNNER_UNAVAILABLE: the user's own host is
            # offline and the client holds the message until it reconnects.
            _logger.warning(
                "Host offline: %s",
                exc.message,
                extra=_error_audit_extra(
                    request,
                    phase="unavailable",
                    code=str(exc.code),
                    http_status=str(exc.http_status),
                    error_category=exc.category.value,
                    error_impact=exc.impact.value,
                    error_phase=exc.phase.value,
                ),
            )
        elif exc.http_status >= 500:
            _logger.error(
                "Internal error: %s",
                exc.message,
                exc_info=exc,
                extra=_error_audit_extra(
                    request,
                    code=str(exc.code),
                    http_status=str(exc.http_status),
                    error_category=exc.category.value,
                    error_impact=exc.impact.value,
                    error_phase=exc.phase.value,
                ),
            )
        elif exc.http_status == 400 and request.url.path.endswith("/policies/evaluate"):
            _logger.warning(
                "Policy evaluate rejected 400 on %s: %s",
                request.url.path,
                exc.message,
                extra=_error_audit_extra(
                    request,
                    phase="rejected",
                    code=str(exc.code),
                    http_status="400",
                    error_category=exc.category.value,
                    error_impact=exc.impact.value,
                    error_phase=exc.phase.value,
                ),
            )
        # ``fields`` only add to the error object: ``code``/``message`` keep the
        # shape every existing client parses.
        error: dict[str, Any] = (
            {**exc.fields, **_wrong_replica_error_body(request, exc)}
            if isinstance(exc, WrongReplicaError)
            else {**exc.fields, "code": exc.code, "message": exc.message}
        )
        if getattr(exc, "details", None):
            error["details"] = exc.details
        # Relay a rate limit's hint without claiming a server budget. Parent answers
        # use a short retry delay while their delivery attempt finishes.
        headers = (
            {"Retry-After": str(_rate_limited_retry_after_s(exc))}
            if exc.code == ErrorCode.RATE_LIMITED
            else {"Retry-After": "2"}
            if exc.code == ErrorCode.PARENT_ANSWER_IN_FLIGHT
            else None
        )
        return JSONResponse(status_code=exc.http_status, content={"error": error}, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        """Attribute schema-validation rejections, then return the stock 422 body.

        A schema/transport-invalid request is caller-side input (category=user),
        and it rejects one request without harming the session (impact=benign).
        Attribution rides the per-request audit row rather than a dedicated
        ERROR/WARN line; the response is delegated to FastAPI's default handler
        so the 422 shape is unchanged.
        """
        # Attribute on the per-request audit row, not the ERROR stream: a schema
        # rejection is expected, low-signal caller input, so it should be
        # queryable without adding noise where the 500s must stand out.
        add_audit_attrs(
            code=str(ErrorCode.INVALID_INPUT),
            http_status="422",
            error_category=ErrorCategory.USER.value,
            error_impact=ErrorImpact.BENIGN.value,
            error_phase=ErrorPhase.REQUEST.value,
        )
        errors = exc.errors()
        add_audit_attrs(
            validation_error_count=str(len(errors)),
            validation_errors=_validation_audit_errors(errors),
        )
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(ConversationNotFoundError)
    async def _handle_conversation_not_found(
        request: Request,
        exc: ConversationNotFoundError,
    ) -> JSONResponse:
        """
        Map a missing conversation row to 404 rather than an unhandled 500.

        Stores raise this when absence is not a benign no-op — creating a child
        under a parent that is gone, for example. With no handler it reached the
        catch-all and was booked as ``internal_error``, so a caller referencing
        a deleted conversation read as a server fault and counted against the
        mid-session error rate.

        :param request: The incoming request; its path supplies the session id
            threaded into the error log.
        :param exc: The store's not-found error.
        :returns: A 404 JSON response with the ``not_found`` code.
        """
        not_found = known_exception_error(exc, request.url.path)
        assert not_found is not None  # a missing conversation is always mapped
        add_audit_attrs(
            code=str(not_found.code),
            http_status=str(not_found.http_status),
            error_category=not_found.category.value,
            error_impact=not_found.impact.value,
            error_phase=not_found.phase.value,
        )
        # Keep a trace: usually a caller referencing a deleted row, but this
        # branch would otherwise mask a server-side id-threading defect. The
        # audit extra carries the operation and session id, so a 404 that is
        # really our bug stays queryable.
        _logger.info(
            "Conversation not found, mapped to 404: %s",
            exc,
            extra=_error_audit_extra(
                request,
                phase="not_found",
                code=str(not_found.code),
                http_status=str(not_found.http_status),
            ),
        )
        return JSONResponse(
            status_code=not_found.http_status,
            content={"error": {"code": not_found.code, "message": not_found.message}},
        )

    @app.exception_handler(EnvelopeCipherUnavailableError)
    @app.exception_handler(EnvelopeDecodeError)
    async def _handle_envelope_error(
        request: Request, exc: EnvelopeCipherUnavailableError | EnvelopeDecodeError
    ) -> JSONResponse:
        error = known_exception_error(exc, request.url.path)
        assert error is not None  # every envelope failure is mapped
        response = await _handle_omnigent_error(request, error)
        if error.code == ErrorCode.STORAGE_UNAVAILABLE:
            response.headers["Retry-After"] = "1"
        return response

    @app.exception_handler(StatementError)
    async def _handle_statement_error(
        request: Request,
        exc: StatementError,
    ) -> JSONResponse:
        """
        Map a malformed-id bind failure to 404; everything else stays a 500.

        A ``Uuid16`` column rejects an id that is not a 32-char hex uuid (after
        stripping any legacy prefix), raising :class:`InvalidUuidError` wrapped
        in ``StatementError``. Such an id cannot address any row, so — like the
        pre-binary varchar behaviour, where it simply didn't match — treat it as
        not-found instead of an internal error. Any other statement error (real
        DB failure) falls through to the standard 500 shape.

        :param request: The incoming request; its path supplies the session id
            threaded into the error log.
        :param exc: The SQLAlchemy statement error.
        :returns: 404 for a malformed id, otherwise a 500 JSON response.
        """
        if isinstance(exc.orig, EnvelopeCipherUnavailableError | EnvelopeDecodeError):
            return await _handle_envelope_error(request, exc.orig)
        malformed_id = known_exception_error(exc, request.url.path)
        if malformed_id is not None:
            # A malformed id is caller-side input (a value no row can ever
            # address), not a human referencing a real-but-gone one.
            add_audit_attrs(
                code=str(malformed_id.code),
                http_status=str(malformed_id.http_status),
                error_category=malformed_id.category.value,
                error_impact=malformed_id.impact.value,
                error_phase=malformed_id.phase.value,
            )
            # Keep a trace: a malformed id is usually a client bug, but this
            # branch would otherwise mask a server-side id-generation defect
            # as a routine 404.
            _logger.debug("Malformed id mapped to 404: %s", exc.orig)
            return JSONResponse(
                status_code=malformed_id.http_status,
                content={"error": {"code": malformed_id.code, "message": malformed_id.message}},
            )
        _logger.error(
            "Database error: %s",
            exc,
            exc_info=exc,
            extra=_error_audit_extra(
                request,
                code=str(ErrorCode.INTERNAL_ERROR),
                http_status="500",
                error_category=ErrorCategory.SERVER.value,
                error_impact=ErrorImpact.BLOCKING.value,
                error_phase=ErrorPhase.UNKNOWN.value,
            ),
        )
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": ErrorCode.INTERNAL_ERROR,
                    "message": "An internal error occurred.",
                },
            },
        )

    async def _handle_unhandled_exception(
        request: Request,
        exc: Exception,
    ) -> JSONResponse:
        """
        Catch-all for unhandled exceptions (e.g. database
        OperationalError). Returns the standard JSON error schema
        so clients always get a consistent response format.

        :param request: The incoming request; its path supplies the session id
            threaded into the error log.
        :param exc: The unhandled exception.
        :returns: A 500 JSON response with ``internal_error`` code.
        """
        known = known_exception_error(exc, request.url.path)
        if known is not None and known.code == ErrorCode.UPSTREAM_CANCELLED:
            # A peer-cancelled backing call (upstream teardown/restart) is an
            # expected, retryable condition, not a fault: attribute it as
            # transient upstream at WARNING — keeping the ERROR stream for real
            # 500s — and answer with the coded 499 via the standard handler.
            cancelled = known
            _logger.warning(
                "Upstream call cancelled by its peer: %s",
                exc,
                exc_info=exc,
                extra=_error_audit_extra(
                    request,
                    phase="cancelled",
                    code=str(cancelled.code),
                    http_status=str(cancelled.http_status),
                    error_category=cancelled.category.value,
                    error_impact=cancelled.impact.value,
                    error_phase=cancelled.phase.value,
                    error_type=type(exc).__name__,
                ),
            )
            return await _handle_omnigent_error(request, cancelled)
        if known is not None and known.code == ErrorCode.UPSTREAM_PERMISSION_DENIED:
            # An upstream PERMISSION_DENIED (e.g. a proxied workspace-hierarchy
            # 403) is an access outcome, not a fault: answer the coded 403 naming
            # the resource instead of an unhandled 500 on every client retry.
            denied = known
            _logger.warning(
                "Upstream call denied by a backing service: %s",
                exc,
                exc_info=exc,
                extra=_error_audit_extra(
                    request,
                    phase="denied",
                    code=str(denied.code),
                    http_status=str(denied.http_status),
                    error_category=denied.category.value,
                    error_impact=denied.impact.value,
                    error_phase=denied.phase.value,
                    error_type=type(exc).__name__,
                ),
            )
            return await _handle_omnigent_error(request, denied)
        # UNKNOWN, not SERVER: an uncaught exception has no code that confirms the
        # fault is ours. Booking it as server would inflate our fault rate; the
        # exception type is logged as a signature to rank for promotion to a real
        # category. The client still gets internal_error / 500.
        _logger.error(
            "Unhandled exception: %s",
            exc,
            exc_info=exc,
            extra=_error_audit_extra(
                request,
                code=str(ErrorCode.INTERNAL_ERROR),
                http_status="500",
                error_category=ErrorCategory.UNKNOWN.value,
                error_impact=ErrorImpact.BLOCKING.value,
                error_phase=ErrorPhase.UNKNOWN.value,
                error_type=type(exc).__name__,
            ),
        )
        request_id = getattr(request.state, "audit_request_id", None)
        return JSONResponse(
            status_code=500,
            headers={"X-Request-Id": request_id} if isinstance(request_id, str) else None,
            content={
                "error": {
                    "code": ErrorCode.INTERNAL_ERROR,
                    "message": "An internal error occurred.",
                },
            },
        )

    @app.exception_handler(Exception)
    async def _answer_unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
        """
        Answer an unhandled exception and close its connection.

        The framework re-raises the exception after this response and the server
        then closes the socket, so say so: a keep-alive client or proxy must not
        send its next request on a connection that is about to close.

        :param request: The incoming request.
        :param exc: The unhandled exception.
        :returns: The catch-all's response, marked ``Connection: close``.
        """
        response = await _handle_unhandled_exception(request, exc)
        response.headers["Connection"] = "close"
        return response

    def _host_is_online(host_id: str) -> bool:
        """
        Return whether ``host_id`` is currently online, cross-replica.

        Reads from the ``hosts`` DB table (the cross-replica source of
        truth, written by the tunnel endpoint on connect/disconnect)
        rather than the per-replica :class:`HostRegistry`. If the host
        is connected to replica B and the request lands on replica A,
        A's registry won't know about it — the DB will. Mirrors the
        same change made in ``routes/hosts.py`` for ``GET /v1/hosts``.

        When ``host_store`` was not supplied (host support not wired),
        fall back to the local registry: in that configuration no row
        is ever written so the DB would return ``None``.

        A persisted ``"online"`` status is not trusted on its own: a
        host that crashed without a graceful disconnect never runs
        ``set_offline`` and stays ``"online"`` forever. ``is_online``
        also requires the host's last-seen to be fresh
        (``HOST_LIVENESS_TTL_S``), so a stale row reads as offline.

        :param host_id: Host identifier from the session row.
        :returns: ``True`` when the host is online and was seen
            recently.
        """
        if host_store is None:
            return host_registry.get(host_id) is not None
        return host_store.is_online(host_id)

    def _bulk_hosts_online(host_ids: list[str]) -> set[str]:
        """
        Return the subset of ``host_ids`` that are currently online.

        Bulk variant of :func:`_host_is_online` for the sidebar
        online-dot batch path: one ``SELECT ... IN (...)`` over the
        hosts table instead of a per-host query. Same cross-replica
        DB-backed liveness gate; falls back to the per-replica
        registry when ``host_store`` is not wired.

        :param host_ids: Host identifiers to check, e.g.
            ``["host_abc123", "host_def456"]``. Empty input returns
            an empty set.
        :returns: The set of ids whose host is online and fresh.
        """
        if not host_ids:
            return set()
        if host_store is None:
            return {h for h in host_ids if host_registry.get(h) is not None}
        return host_store.online_host_ids(host_ids)

    def _bulk_host_versions(host_ids: list[str]) -> dict[str, str]:
        """
        Map each requested host_id to the version from its live hello frame.

        Resolved from the in-memory host registry only: the host version
        isn't persisted to the hosts table, so a host connected to another
        replica (multi-replica ``host_store`` deploys) is absent here and
        the caller reports ``host_version=None`` for that session — the info
        popover then simply omits the host version. Single-server /
        single-replica deploys (the common case) resolve it fully. The
        registry lookup is an in-memory dict read, so this stays off the
        DB hot path the surrounding bulk liveness query optimizes.

        :param host_ids: Bound host identifiers to resolve, e.g.
            ``["host_abc123"]``. Empty input returns an empty map.
        :returns: ``{host_id: version}`` for every id with a live local
            tunnel; ids without one are absent.
        """
        versions: dict[str, str] = {}
        for host_id in set(host_ids):
            host_conn = host_registry.get(host_id)
            if host_conn is not None:
                versions[host_id] = host_conn.hello.version
        return versions

    def _session_liveness(sid: str) -> SessionLiveness:
        """
        Resolve strict runner + host liveness for one session.

        Single-id wrapper around :func:`_bulk_session_liveness`. See
        that function for the full liveness semantics.

        :param sid: Session/conversation id, e.g. ``"conv_abc123"``.
        :returns: The :class:`SessionLiveness` pair for ``sid``. An id
            with no conversation row resolves to
            ``runner_online=True`` (no runner ⇒ reachable) and
            ``host_online=None`` (no host binding).
        """
        return _bulk_session_liveness([sid]).get(
            sid, SessionLiveness(runner_online=True, host_online=None)
        )

    @shared_read_scope()
    def _bulk_session_liveness(
        ids: list[str],
        *,
        read_connectivity: Callable[[list[str]], dict[str, SessionConnectivity]] | None = None,
        read_hosts_online: Callable[[list[str]], set[str]] | None = None,
    ) -> dict[str, SessionLiveness]:
        """
        Bulk strict-liveness check with a fixed, small number of SQL
        queries.

        Resolves every session's connectivity in two batch reads —
        one over the conversations table (runner/host binding, via
        :meth:`ConversationStore.get_session_connectivity`) and one
        over the hosts table (:meth:`HostStore.online_host_ids`) —
        rather than the per-session ``get_conversation`` + per-host
        ``is_online`` fan-out the sidebar poll used to drive. That
        fan-out was ``O(n)`` synchronous Lakebase round-trips per
        ``/health`` call (~3 per offline session); for the sidebar's
        20-session batch it serialized ~60 queries on the request,
        and because ``/health`` ran them on the event loop it blocked
        every other in-flight request. See :func:`_session_liveness`
        for the single-id wrapper.

        ``runner_online`` is **strict**: ``True`` iff a runner tunnel
        is currently registered for the session — on THIS replica's
        registry, or (when another replica holds the tunnel) per the
        fresh ``runner_last_seen`` stamp that replica persists on the
        row (:func:`_runner_up`). It deliberately does **not** fold in
        host-relaunch optimism — a dead runner on a live host reads
        ``runner_online=False`` here, paired with ``host_online=True``
        so the open-session view can offer "send a message to wake
        the runner" without misreporting reachability. ``host_online``
        is populated from the same online-hosts batch: ``True`` when
        the session's ``host_id`` is online and fresh, ``False`` when
        a ``host_id`` is set but offline/stale, and ``None`` when the
        session has no ``host_id`` (CLI / local). Liveness is purely
        "is the tunnel up / is the host fresh" — there is no longer a
        deliberate-stop marker that forces a session offline (Stop is
        non-sticky: it drops the runner tunnel, which is reflected here
        as ``runner_online=False``, and the next message relaunches on
        a live host).

        :param ids: Session/conversation ids to check, e.g.
            ``["conv_abc123", "conv_def456"]``.
        :param read_connectivity: Optional connectivity read for the polled health route.
        :param read_hosts_online: Optional host status read for the polled health route.
        :returns: Mapping ``session_id -> SessionLiveness``. Ids with
            no conversation row default to
            ``SessionLiveness(runner_online=True, host_online=None)``
            (mirrors the legacy single-session path, which treated a
            missing row as reachable).
        """
        connectivity = (read_connectivity or conversation_store.get_session_connectivity)(ids)
        # One consistent clock for the whole batch's freshness checks.
        liveness_now = int(time.time())

        def _runner_up(conn: SessionConnectivity) -> bool:
            """A bound runner whose tunnel is registered here or fresh on the row."""
            return runner_tunnel_is_up(
                conn.runner_id, conn.runner_last_seen, tunnel_registry, now=liveness_now
            )

        # Resolve host liveness for every bound host in one query, so
        # ``host_online`` can be reported even when the runner tunnel is
        # up (the open-session view shows host state regardless).
        host_ids_to_check = {
            conn.host_id for conn in connectivity.values() if conn.host_id is not None
        }
        online_hosts = (read_hosts_online or _bulk_hosts_online)(list(host_ids_to_check))
        host_versions = _bulk_host_versions(list(host_ids_to_check))
        result: dict[str, SessionLiveness] = {}
        for sid in ids:
            conn = connectivity.get(sid)
            if conn is None:
                # No conversation row — treat as reachable with no host
                # binding, matching the legacy single-session behavior.
                result[sid] = SessionLiveness(runner_online=True, host_online=None)
                continue
            if conn.host_id is None:
                host_online: bool | None = None
                host_version: str | None = None
            else:
                host_online = conn.host_id in online_hosts
                host_version = host_versions.get(conn.host_id)
            if conn.runner_id is None:
                # No runner binding: an in-process executor (or a session
                # not yet dispatched) is reachable — EXCEPT sessions that have
                # no executor to reach and must launch a runner on a host
                # first: an unbound fork (needs a workspace) or an imported
                # transcript (no live executor anywhere). Reporting those
                # offline routes the first message into the resume picker
                # instead of dropping it against a runner that can't start.
                runner_online = not (conn.needs_workspace or conn.imported)
            else:
                # Strict: reachable only if the runner tunnel is up. No
                # host-relaunch optimism — host state lives in host_online.
                runner_online = _runner_up(conn)
            result[sid] = SessionLiveness(
                runner_online=runner_online,
                host_online=host_online,
                host_version=host_version,
            )
        return result

    health_liveness_reads = HealthLivenessReads()

    @app.get("/health")
    async def health(
        session_id: str | None = Query(default=None),
        session_ids: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """
        Liveness check with optional session-scoped runner status.

        Without session params, returns ``{"status": "ok"}`` (bare
        liveness). With ``session_id``, adds a single ``session``
        object. With ``session_ids`` (comma-separated), adds a
        ``sessions`` dict keyed by id — used by the sidebar to
        batch-check all visible sessions in one request. The batch
        path runs a single SQL ``IN`` query, not N per-id round-trips.

        Each per-session object carries both ``runner_online`` (strict
        runner reachability) and ``host_online`` (host tunnel live, or
        ``None`` when the session has no host binding) — see
        :class:`~omnigent.server.routes.sessions.SessionLiveness`.

        :param session_id: Optional single session id, e.g.
            ``"conv_abc123"``.
        :param session_ids: Optional comma-separated session ids
            for batch lookup, e.g.
            ``"conv_abc,conv_def,conv_ghi"``.
        :returns: ``{"status": "ok"}`` with optional ``session``
            and/or ``sessions`` fields. Each session object has shape
            ``{"runner_online": bool, "host_online": bool | None,
            "host_version": str | None}`` (the single ``session``
            object also includes its ``id``). ``host_version`` is the
            bound host's reported version, or ``None`` when there's no
            host binding / the version isn't resolvable on this replica.
        """
        result: dict[str, Any] = {"status": "ok"}
        batch_ids = [s.strip() for s in session_ids.split(",") if s.strip()] if session_ids else []
        # Resolve every requested id (single + batch) in ONE lookup. The
        # online-dot lookups hit the database (conversations + hosts
        # tables) and MUST run in a worker thread, not inline on the
        # event loop: the sidebar polls this endpoint every 1-2s with
        # every visible session id, and a single-worker uvicorn deploy
        # shares one event loop across all requests. Running the blocking
        # psycopg calls inline serialized every concurrent request behind
        # them (a trivial conversation load queued for seconds). See
        # ``_bulk_session_liveness`` for the query-count reduction.
        all_ids = ([session_id] if session_id is not None else []) + batch_ids
        liveness = (
            await asyncio.to_thread(
                _bulk_session_liveness,
                all_ids,
                read_connectivity=partial(
                    health_liveness_reads.connectivity,
                    read=conversation_store.get_session_connectivity,
                ),
                read_hosts_online=partial(
                    health_liveness_reads.hosts_online, read=_bulk_hosts_online
                ),
            )
            if all_ids
            else {}
        )
        # Missing ids default to reachable / no-host, matching the bulk
        # lookup's own missing-row terminal.
        _missing = SessionLiveness(runner_online=True, host_online=None)

        def _liveness_or_missing(sid: str) -> SessionLiveness:
            found = liveness.get(sid)
            return found if found is not None else _missing

        if session_id is not None:
            single = _liveness_or_missing(session_id)
            result["session"] = {
                "id": session_id,
                "runner_online": single.runner_online,
                "host_online": single.host_online,
                "host_version": single.host_version,
            }
        if session_ids is not None:
            result["sessions"] = {
                sid: {
                    "runner_online": (sl := _liveness_or_missing(sid)).runner_online,
                    "host_online": sl.host_online,
                    "host_version": sl.host_version,
                }
                for sid in batch_ids
            }
        return result

    @app.get("/api/version")
    async def version() -> dict[str, str]:
        """
        Return the installed omnigent package version.

        Used by the web UI to include version info in bug reports.

        :returns: ``{"version": "<semver string>"}``,
            e.g. ``{"version": "0.1.0"}``.
        """
        return {"version": _server_version()}

    @app.get("/.well-known/omnigent.json")
    async def well_known_manifest() -> dict[str, object]:
        """Version manifest for NON-BROWSER clients — chiefly the desktop shell.

        The desktop shell ships and updates on its own cadence, so any
        installed build can meet any server version. The shell is the side
        that must adapt (the user may not update it for months), and to adapt
        it first has to know what it is talking to. This endpoint is that
        answer, fetched BEFORE the SPA loads — unlike ``/v1/info``, which the
        SPA reads after boot and which is therefore useless to the shell when
        deciding how to open a window in the first place.

        Contract, in the order a client should apply it:

        1. ``manifest_version`` (int) versions this ENVELOPE. Clients gate on
           ``>=``, never ``==``, so a newer server keeps working with an older
           shell. See :data:`WELL_KNOWN_MANIFEST_VERSION` for when it bumps —
           adding a field never does.
        2. ``server_version`` (str) is the installed omnigent package version,
           the same value as ``/api/version`` and ``/v1/info.server_version``.
           Informational: for display and bug reports, NOT for gating. Gate on
           the fields below, which state capability directly rather than making
           every client hardcode "which release added X".
        3. ``min_desktop_version`` (str | null) is the oldest desktop build this
           server still supports. Null means no floor — the overwhelmingly
           common case, and what every shipped shell must treat as "fine".
           A server sets it only to signal a genuinely breaking change.
        4. Everything else is additive detail an older client may ignore
           wholesale. ``ui`` describes where server-driven chrome lives, so a
           shell can place its own window furniture without guessing from the
           version number: ``server_picker`` is ``"sidebar"`` on builds that
           dock the picker at the sidebar's bottom (it was ``"titlebar"``,
           centered in the macOS title-bar strip, before this).
        5. ``auth`` tells a native client how this server signs users in,
           before it loads anything. ``mode`` is ``"oidc"``, ``"accounts"``,
           ``"header"``, ``"custom"`` (an embedding app's own provider), or
           ``"none"``. ``"oidc"`` also promises the native loopback sign-in
           (``/auth/login`` native parameters + ``POST /auth/native-token``).
           ``session_cookie`` names the session cookie for ``oidc`` and
           ``accounts`` and is ``null`` otherwise. ``native_redirect_uris``
           lists the private-use-scheme redirects (the iOS and Android apps'
           ``ai.omnigent.ios:/oauth/callback`` and
           ``ai.omnigent.android:/oauth/callback``) the native sign-in accepts
           besides loopback, sorted, for ``oidc``; ``null`` otherwise. Each
           app gates on its own URI being listed, because servers that don't
           accept it answer that redirect with 400. A missing
           ``auth`` (older servers) means "sign in as before".
        6. ``server_name`` (str | null) is the operator's display name for
           this deployment (``branding.server_name``), for clients that list
           several servers. Self-asserted by the server, so clients show it
           for display only and keep the host in any trust decision. Null
           when unset; it never falls back to ``branding.app_name``.

        Unknown fields MUST be ignored, and a missing manifest (404 — every
        server older than this route) MUST be treated as the pre-manifest
        baseline, not an error: the shell falls back to its current behavior.
        That is what makes an old shell + new server and a new shell + old
        server both work.

        Authentication: intentionally UNAUTHED, like ``/v1/info``. A client
        must be able to read this before it holds a session cookie — the whole
        point is to consult it before loading the app. It exposes only the
        version already public via ``/api/version``, coarse UI-shape
        strings, and the sign-in mode and cookie name any visitor already
        learns from ``/v1/info`` and the login redirect, so there is
        nothing here to leak.

        Served under ``/.well-known/`` (RFC 8615) so it sits at a fixed,
        guessable path that never collides with an SPA client route.

        :returns: The manifest described above.
        """
        mode = auth_mode(auth_provider)
        native_redirect_uris: list[str] | None = None
        if mode == "oidc":
            from omnigent.server.routes.auth import NATIVE_APP_REDIRECT_URIS

            native_redirect_uris = sorted(NATIVE_APP_REDIRECT_URIS)
        return {
            "manifest_version": WELL_KNOWN_MANIFEST_VERSION,
            "server_version": _server_version(),
            # No floor today: every desktop build in the wild works against
            # this server. Kept present-but-null so clients can rely on the
            # key existing and exercise the "no floor" path from day one.
            "min_desktop_version": None,
            "ui": {"server_picker": "sidebar"},
            "auth": {
                "mode": mode,
                "session_cookie": getattr(auth_provider, "session_cookie_name", None),
                "native_redirect_uris": native_redirect_uris,
            },
            "server_name": branding_snapshot.server_name,
        }

    @app.get("/v1/info", response_model=ServerInfoResponse)
    async def info() -> ServerInfoResponse:
        """Runtime capabilities probe for the SPA + CLI.

        Returned at app boot by the frontend (and by ``omnigent
        login`` when it needs to choose between flows). Drives
        conditional route registration and chrome on the SPA side
        — when ``accounts_enabled`` is false, the SPA never
        registers ``/login``, ``/register``, ``/members`` and
        never renders the AccountMenu, so the bundle behaves
        identically to a build without accounts for header / OIDC
        deploys (in particular, hosted deployments).

        Authentication: this endpoint is intentionally UNAUTHED
        so the SPA can probe it before holding a session cookie.
        It exposes no sensitive state — only the active auth
        source, the login URL, whether first-run admin setup is
        still pending (``needs_setup``), coarse capability
        booleans (``databricks_features``,
        ``managed_sandboxes_enabled``, ``dictation_available``,
        ``single_user``), the short sandbox provider name
        (``sandbox_provider``) the web UI labels the new-session
        sandbox option with, and the installed
        ``server_version`` (already public via ``/api/version``).
        """
        from omnigent.server.auth import local_single_user_enabled

        # Same helper as the manifest's auth.mode, so the two never disagree.
        accounts_enabled = auth_mode(auth_provider) == "accounts"
        login_url = getattr(auth_provider, "login_url", None)
        # single_user marks the explicit single-user local runtime
        # (OMNIGENT_LOCAL_SINGLE_USER=1, set by the managed local spawn paths).
        # This is the ONLY signal that distinguishes a genuine one-user server
        # from a multi-user header-auth deploy (e.g. an SSO proxy injecting
        # X-Forwarded-Email) — both report accounts_enabled=false / login_url
        # null. The SPA uses it to hide account/sharing chrome that has no
        # meaning without other users.
        single_user = local_single_user_enabled()
        # needs_setup drives the SPA's first-run "Create admin" form:
        # true only in accounts mode while no password-having account
        # exists yet. Same predicate bootstrap_admin uses, computed
        # live so it flips to false the instant /auth/setup (or any
        # login) creates the first admin. Exposing it is safe — it's a
        # boolean about whether setup is pending, not a secret.
        needs_setup = False
        if accounts_enabled and account_store is not None:
            users = await asyncio.to_thread(account_store.list_users)
            needs_setup = not any(u.has_password for u in users)
        # A deployment whose gate reads over the network supplies an async reader for it.
        space_sharing_info = app.state.space_sharing_info
        space_sharing_available = (
            await space_sharing_info()
            if space_sharing_info is not None
            else app.state.space_sharing_available()
        )
        # databricks_features gates the Databricks-only UI hints (the
        # "Databricks Lakebox" connect tab). True only when the lakebox launcher
        # module is present; otherwise the SPA shows the provider-agnostic hints.
        # find_spec is side-effect-free (no import).
        import importlib.util

        databricks_features = (
            importlib.util.find_spec("omnigent.onboarding.sandboxes.lakebox") is not None
        )
        # managed_sandboxes_enabled gates the web UI's sandbox
        # option on the new-session screen: true only when a `sandbox:`
        # config is wired AND its provider can actually serve a managed
        # launch (staged providers parse but reject at launch — they
        # must not advertise the option).
        # sandbox_provider names the backing provider (e.g. "modal",
        # "islo") so the web UI can label the option per provider
        # ("Modal Sandbox" / "Islo Sandbox") instead of the
        # generic "New Sandbox". Only surfaced when the option is
        # actually offered; None when no provider is named (embedding
        # configs may leave it unset) so the UI keeps the generic label.
        # sandbox_providers lists every launch-capable provider (one picker
        # row each); sandbox_provider keeps naming the first, so a bundle
        # cached before this field existed still shows its single option.
        managed_sandboxes_enabled = False
        sandbox_provider = None
        sandbox_providers: list[str] = []
        sandbox_provider_capabilities: dict[str, dict[str, bool]] = {}
        sandbox_provider_automation_notices: dict[str, str] = {}
        if sandbox_config is not None and sandbox_config.managed_launch_supported:
            managed_sandboxes_enabled = True
            sandbox_provider = sandbox_config.default.provider
            sandbox_providers = list(sandbox_config.launchable_providers())
            sandbox_provider_capabilities = sandbox_config.provider_ui_capabilities()
            sandbox_provider_automation_notices = sandbox_config.provider_automation_notices()
        # enabled_connections lists the connection providers this deploy has
        # wired (config + store present), in a stable order. The web UI shows
        # the Sandbox Integrations nav when the list is non-empty and renders
        # one panel per provider. A provider appears only when both its config
        # and its connection store are present.
        enabled_connections = [
            provider
            for provider in ("github", "databricks")
            if getattr(app.state, f"{provider}_config", None) is not None
            and getattr(app.state, f"{provider}_store", None) is not None
        ]
        if mcp_registry is not None:
            enabled_connections.append("mcp")
        # sharing_mode is the server's session-sharing policy
        # (on/read_only/off), surfaced so the web app can hide the Share
        # control (off) or restrict it to read-only (read_only) in lockstep
        # with the server-side grant gate.
        sharing_mode = app.state.sharing_mode()
        # public_sharing_enabled: whether the __public__ (anyone-with-the-link)
        # grant is allowed. Independent of sharing_mode — drives whether the
        # Share modal shows the "Public access" toggle.
        public_sharing_enabled = app.state.public_sharing()
        # comment_sharing_enabled: whether comment-only grants may be created —
        # drives whether the Share modal offers the Comment level.
        comment_sharing_enabled = app.state.comment_sharing()
        # session_leave_enabled: whether a grantee may leave a shared session —
        # drives whether the web app offers Leave.
        session_leave_enabled = app.state.session_leave()
        # server_version is the installed omnigent package version (same
        # source as /api/version), surfaced so the web UI can show it in the
        # session info popover alongside the per-session host version.
        # smart_routing_enabled: true when the server can route from ANY source
        # — a configured RoutingClient (a server llm: block, routing.provider=
        # external, or an explicit routing_backends pair) or a managed
        # deployment's policy_llm_connection_factory.
        # smart_routing_sources names WHICH router can answer: "external" is the
        # workspace AI-Gateway task_v1 client, "oss" the built-in judge. A
        # harness whose inference is not gateway-backed can only be served by
        # the built-in one, so the SPA and the CLI read this to pick a source
        # instead of hiding the surface.
        # Both come from one helper, so the flag can never claim routing is off
        # for a deployment whose sources say a router would answer.
        try:
            from omnigent.runtime._globals import _caps
            from omnigent.server.routing_backend import routing_available, routing_sources

            smart_routing_enabled = routing_available(_caps)
            smart_routing_sources = routing_sources(_caps)
        except ImportError:
            smart_routing_enabled = False
            smart_routing_sources = {"external": False, "oss": False}
        # Resolve the gate per request with the same resolver used by route enforcement.
        current_harness_install_enabled = harness_install_enabled(app.state.harness_install)
        frontend_features = app.state.feature_flags.frontend_dict()
        frontend_features[Feature.HARNESS_INSTALL.value] = current_harness_install_enabled
        owner_gate = app.state.sidebar_owner_filter_all_default
        if owner_gate is not None:
            owner_feature = Feature.SIDEBAR_OWNER_FILTER_ALL_DEFAULT.value
            frontend_features[owner_feature] = deployment_gate_enabled(owner_gate, owner_feature)
        # The flag alone doesn't mount the space routes; the web reads this to show spaces.
        frontend_features[Feature.SPACES.value] = app.state.spaces_available()
        frontend_features[Feature.MAIN_SESSION.value] = app.state.main_session_available()
        # installable_harnesses: the exact harness ids the install route accepts
        # (bare ids + native spellings resolving to an npm-installable family),
        # so the SPA offers setup only where it will succeed and never has to
        # duplicate the server's allowlist. Empty when the feature is off, so a
        # disabled flag also blanks the set the UI keys off of.
        from omnigent.onboarding.harness_install import ui_installable_harnesses

        installable_harnesses = (
            sorted(ui_installable_harnesses()) if current_harness_install_enabled else []
        )
        # dictation_available gates the composer mic button's server
        # speech-to-text fallback (designs/server-dictation.md). Checks
        # config presence only (extra installed + models on disk) — no
        # model is loaded here. The probe looks up the extra's module and
        # stats the model files on every call, so it runs in a worker thread:
        # a slow disk must not stall the event loop.
        from omnigent.server.dictation import engine_availability

        dictation_available, _ = await asyncio.to_thread(engine_availability)
        filesystem_attachment_policy = app.state.filesystem_attachment_policy()
        automations_enabled = app.state.automations_available()
        # Runners read this to offer the orchestrator skill.
        session_triggers_on = app.state.session_triggers_available()
        frontend_features[Feature.SESSION_TRIGGERS.value] = session_triggers_on
        automation_sharing = automations_enabled and scheduled_task_sharing_supported(
            app.state, permission_store
        )
        workflows_available = (
            frontend_features[Feature.WORKFLOWS.value]
            and workflows.open_store(conversation_store) is not None
        )
        return ServerInfoResponse.model_validate(
            {
                "factory_available": (
                    app.state.factory is not None and app.state.factory.may_be_enabled()
                ),
                "accounts_enabled": accounts_enabled,
                "single_user": single_user,
                "login_url": login_url,
                "needs_setup": needs_setup,
                "databricks_features": databricks_features,
                "managed_sandboxes_enabled": managed_sandboxes_enabled,
                # Implementation support also applies to shared-project grantees.
                "factory_ticket_events_newest_first": app.state.factory is not None
                and app.state.feature_flags.may_be_enabled(Feature.FACTORY),
                "durable_initial_input": startup_inputs is not None,
                "user_directory_available": app.state.user_directory_available,
                "sharing_settings_editable": sharing_settings_editable(app.state),
                "ticket_activity_push": (
                    app.state.factory is not None and app.state.factory.may_be_enabled()
                ),
                "factory_project_updates": (
                    app.state.factory is not None and app.state.factory.may_be_enabled()
                ),
                "factory_project_settings_changes": (
                    app.state.factory is not None and app.state.factory.may_be_enabled()
                ),
                "sandbox_provider": sandbox_provider,
                "sandbox_providers": sandbox_providers,
                "sandbox_provider_capabilities": sandbox_provider_capabilities,
                "sandbox_provider_automation_notices": sandbox_provider_automation_notices,
                "enabled_connections": enabled_connections,
                "sharing_mode": sharing_mode.value,
                "public_sharing_enabled": public_sharing_enabled,
                "public_sharing_max_level": app.state.public_sharing_max_level().value,
                "comment_sharing_enabled": comment_sharing_enabled,
                "session_leave_enabled": session_leave_enabled,
                "sibling_session_destinations": app.state.sibling_session_destinations().value,
                "server_version": _server_version(),
                "smart_routing_enabled": smart_routing_enabled,
                "smart_routing_sources": smart_routing_sources,
                "features": frontend_features,
                "harness_install_enabled": current_harness_install_enabled,
                "installable_harnesses": installable_harnesses,
                "dictation_available": dictation_available,
                "scheduled_task_worktrees": True,
                "scheduled_task_notifications": True,
                "archive_worktree_cleanup": True,
                "session_search_scope": True,
                "session_mute": True,
                "session_create_mute": True,
                "project_mute": True,
                "factory_project_runtime_validation": True,
                "factory_project_permission_modes": True,
                "session_list_scoped_archives": True,
                "scripted_sessions": app.state.feature_flags.enabled(Feature.SCRIPTED_SESSIONS),
                "sibling_sessions": frontend_features[Feature.SIBLING_SESSIONS.value],
                "session_nest_moves": True,
                "request_managed_sandbox_host_id": True,
                "session_fork_workspaces": True,
                "session_bundle_model_override": True,
                "move_to_managed_sandbox": True,
                "managed_host_sandbox_profile": True,
                "agent_install": agent_store.supports_user_agents,
                "agent_detail": True,
                "agent_config_edit": agent_store.supports_config_edit
                and artifact_store is not None,
                "session_event_types": sorted(CLIENT_SESSION_EVENT_TYPES),
                "session_claude_sdk_clear": True,
                "codex_nonblocking_decline": True,
                "session_rewind": True,
                "session_fork_continuation": app.state.feature_flags.enabled(
                    Feature.TERMINAL_REWIND_CONTINUATION
                ),
                "chrome_browser_profile_setup": frontend_features[Feature.CHROME_BROWSER.value],
                "session_pull_requests": session_pull_requests.open_store(conversation_store)
                is not None,
                "scheduled_task_run_pull_requests": session_pull_requests.open_store(
                    conversation_store
                )
                is not None,
                "session_journal": frontend_features[Feature.WORKFLOWS.value]
                and session_journal.open_store(conversation_store) is not None,
                "workflows": workflows_available,
                "workflow_sharing": workflows_available
                and stores_workflow_grants(permission_store),
                "spaces": app.state.spaces_available(),
                "space_sharing": space_sharing_available and stores_space_grants(permission_store),
                "space_copy": app.state.spaces_available(),
                # Templates are the owner's without sharing, so they need only spaces.
                "space_templates": app.state.spaces_available(),
                # Template pages and their use (/v1/spaces/templates/{id}, .../use). Off with
                # space sharing, so clients offer no template links.
                "space_template_links": space_sharing_available,
                "space_template_sample_data": app.state.spaces_available(),
                "space_shared_listing": getattr(app.state, "space_access", None) is None
                or app.state.space_access.lists_shared,
                "space_drafts": bool(app.state.spaces_available()),
                "space_routing_key": app.state.spaces_available()
                and app.state.feature_flags.enabled(Feature.SPACE_OWNER_CACHE),
                # Something can reach the viewer as shared: grants in the permission store, or
                # a deployment's own access rules.
                "space_shared_list": app.state.spaces_available()
                and (
                    stores_space_grants(permission_store)
                    or not isinstance(
                        getattr(app.state, "space_access", None), PermissionStoreSpaceAccess
                    )
                ),
                "session_title_instructions": user_settings_store is not None,
                "admin_view": admin_view_supported,
                "filesystem_attachments": {
                    "extensions": sorted(filesystem_attachment_policy.extensions),
                    "all_types": filesystem_attachment_policy.all_types,
                },
                "scheduled_task_projects": automations_enabled and project_store is not None,
                "scheduled_task_inbox": automations_enabled,
                "scheduled_task_session_triggers": session_triggers_on,
                "scheduled_task_one_time": automations_enabled
                and bool(app.state.one_time_automations_enabled),
                "scheduled_task_sharing": automation_sharing,
                "scheduled_task_shared_with_me": automation_sharing,
                "scheduled_task_clone": automations_enabled
                and bool(app.state.scheduled_task_dispatch_enabled),
                "scheduled_task_retries": automations_enabled
                and bool(app.state.automation_retries_enabled),
                "scheduled_task_policies": automations_enabled
                and policy_store is not None
                and resolved_feature_flags.enabled(Feature.AUTOMATION_POLICIES),
                "scheduled_task_overlap_modes": [
                    mode
                    for mode, enabled in (
                        ("allow", True),
                        ("skip", app.state.automation_overlap_mode_enabled),
                        ("queue", app.state.automation_overlap_queue_enabled),
                    )
                    if enabled and (automations_enabled or mode == "allow")
                ],
                "session_timers": bool(app.state.session_timers_enabled),
                "session_loops": scheduled_task_store is not None,
                "session_loop_creation": bool(app.state.session_timers_enabled)
                and app.state.feature_flags.enabled(Feature.SESSION_LOOPS),
                "session_move_source_checks": True,
                "session_organize_source_checks": True,
                "session_archive_runner_checks": True,
                "sibling_other_project_standalone": True,
                "memory": app.state.memory_available(),
                "memory_search": app.state.memory_search_available(),
                "automations_enabled": automations_enabled,
                "inbox_items_available": app.state.inbox_items_available(),
                "inbox_mark_all_read": app.state.inbox_items_available(),
                "inbox_dismiss_all": app.state.inbox_items_available(),
                "proactive_agent_available": app.state.proactive_agent_available(),
                "automation_trigger_poll_minutes": trigger_poll_minutes,
                "branding": branding_snapshot.config(),
                "picker": picker_curation.config(),
            }
        )

    @app.get(
        "/v1/branding/logo/{variant}",
        response_class=Response,
        responses={
            200: {
                "description": "Validated raster branding image",
                "content": {
                    media_type: {"schema": {"type": "string", "format": "binary"}}
                    for media_type in (
                        "image/gif",
                        "image/jpeg",
                        "image/png",
                        "image/webp",
                        "image/x-icon",
                    )
                },
            },
            404: {"description": "Branding image not configured or invalid"},
        },
    )
    async def branding_logo(variant: str) -> Response:
        """Serve a validated public branding asset, or 404 when unset."""
        asset = branding_snapshot.logo_asset(variant)
        if asset is None:
            raise StarletteHTTPException(status_code=404, detail="Branding logo not found")
        return Response(
            content=asset.content,
            media_type=asset.media_type,
            headers={"X-Content-Type-Options": "nosniff"},
        )

    @app.get("/v1/me", response_model=None)  # Union return type (dict | JSONResponse)
    async def me(request: Request) -> dict[str, str | bool | None] | JSONResponse:
        """Return the current user's identity.

        Reads the user from the auth provider (same logic that
        session routes use). The frontend calls this on load to
        discover who it is.

        Also returns ``is_admin`` — the mode-agnostic admin signal
        (the shared ``users.is_admin`` column, set by the admin-list
        promotion at login). The SPA gates admin chrome on it in
        EVERY mode, including OIDC/SSO where the accounts-only
        ``/auth/me`` endpoint does not exist.

        An identity the admin list names but the database doesn't yet
        flag is promoted here, as login does for OIDC and accounts.
        Header auth has no login step, so without this a listed admin
        would see admin chrome that every admin-gated route refuses.

        When OIDC is active and the user is unauthenticated,
        returns 401 with a ``login_url`` so the frontend knows
        where to redirect.

        :param request: The incoming FastAPI request.
        :returns: ``{"user_id": "alice@example.com", "is_admin": true}``,
            ``{"user_id": null, "is_admin": false}`` if unauthenticated
            in header mode, or 401 with ``login_url`` in OIDC mode.
        """
        user_id: str | None = None
        if auth_provider is not None:
            user_id = auth_provider.get_user_id(request)
        login_url = getattr(auth_provider, "login_url", None)
        if user_id is None and login_url is not None:
            return JSONResponse(
                status_code=401,
                content={"user_id": None, "login_url": login_url},
            )
        if user_id is None:
            return {"user_id": None, "is_admin": False}
        listed = admin_list.is_admin(user_id)
        flagged = permission_store is not None and await asyncio.to_thread(
            permission_store.is_admin, user_id
        )
        if listed and not flagged and permission_store is not None:
            # Same promotion OIDC runs at login (see routes/auth.py). Best-effort:
            # a failed write must not break identity resolution.
            try:
                await asyncio.to_thread(permission_store.ensure_user, user_id)
                await asyncio.to_thread(promote_if_listed, admin_list, permission_store, user_id)
            except Exception:
                _logger.warning("Could not promote listed admin %s", user_id, exc_info=True)
        # Still report the list, so admin chrome shows even if promotion failed.
        return {"user_id": user_id, "is_admin": flagged or listed}

    app.include_router(
        create_sessions_router(
            conversation_store,
            agent_store,
            read_only_code_hosts=read_only_hosts,
            file_store=file_store,
            artifact_store=artifact_store,
            runner_router=runner_router,
            auth_provider=auth_provider,
            permission_store=permission_store,
            agent_cache=agent_cache,
            mcp_pool=_mcp_pool,
            # Lets WS /v1/sessions/updates fold runner + host liveness into
            # its pushes so the web app can drop its GET /health poll.
            liveness_lookup=_bulk_session_liveness,
            # Lets GET /sessions and WS /sessions/updates carry the
            # per-session comments fingerprint so the web app refreshes
            # its comment list on external mutations.
            comment_store=comment_store,
            # Same allow-list the tunnel router gets: authorizes runner
            # writes to the policy-owned cost_control.* session labels.
            runner_tunnel_tokens=runner_tunnel_tokens,
            # Lets the session snapshot surface a crashed runner's cause
            # (host.runner_exited) as last_task_error so a reload still
            # renders the error banner after the live push is gone.
            runner_exit_reports=runner_exit_reports,
            # Lets the filesystem endpoints fall back to reading the
            # workspace over the host tunnel when the runner is offline
            # (the file panel stays live without waking the agent).
            host_registry=host_registry,
            # Validates target-project ownership when PATCH /v1/sessions/{id}
            # files a session into a project (owner-private membership).
            project_store=project_store,
            background_title_coordinator=background_title_coordinator,
            pull_request_refresher=pull_request_refresher,
            register_startup_dispatch=lambda handler: (
                setattr(factory_inputs, "dispatch", handler)
                if factory_inputs is not None
                else None
            ),
            register_initial_file_upload=lambda handler: setattr(
                app.state, "initial_file_upload", handler
            ),
            register_runner_ingest=lambda handler: setattr(
                app.state, "runner_event_ingest", handler
            ),
            register_session_create=lambda handler: setattr(app.state, "session_create", handler),
            register_session_archive=lambda handler: setattr(
                app.state, "session_archive", handler
            ),
            register_role_session_replace=(
                lambda handler: setattr(app.state, "role_session_replace", handler)
            )
            if plane == "all"
            else None,
            # The session plane serves the identity-session routes on a split deployment.
            register_role_session_stop=(
                lambda handler: setattr(app.state, "role_session_stop", handler)
            )
            if plane != "project"
            else None,
            register_session_interrupt=(
                lambda handler: setattr(app.state, "session_interrupt", handler)
            )
            if plane == "all"
            else None,
        ),
        prefix="/v1",
        tags=["sessions"],
    )
    from omnigent.server.mcp_policy_adapter import McpPolicyAdapter
    from omnigent.server.routes.mcp_gateway import create_mcp_gateway_router

    app.include_router(
        create_mcp_gateway_router(
            McpPolicyAdapter(conversation_store, agent_store, auth_provider, permission_store),
            factory_enabled=app.state.factory is not None
            and (mount_factory_gateway or app.state.factory.may_be_enabled()),
        ),
        prefix="/v1",
        tags=["mcp_gateway"],
    )
    app.include_router(
        create_imports_router(
            conversation_store,
            agent_store,
            auth_provider=auth_provider,
            permission_store=permission_store,
            project_store=project_store,
            host_registry=host_registry,
            host_store=host_store,
        ),
        prefix="/v1",
        tags=["imports"],
    )
    # Per-user LLM cost report (omni usage). User-scoped, not session-scoped,
    # so it gets its own router rather than living under /sessions.
    app.include_router(
        create_usage_router(
            conversation_store,
            auth_provider=auth_provider,
            permission_store=permission_store,
            feature_flags=resolved_feature_flags,
        ),
        prefix="/v1",
        tags=["usage"],
    )
    # Server agent discovery for the new-session picker
    # (designs/BUILTIN_AGENTS.md), plus user agents (``omnigent agent add``).
    app.include_router(
        create_builtin_agents_router(
            agent_store,
            agent_cache,
            artifact_store=artifact_store,
            conversation_store=conversation_store,
            auth_provider=auth_provider,
        ),
        prefix="/v1",
        tags=["agents"],
    )
    app.include_router(
        create_harnesses_router(auth_provider=auth_provider),
        prefix="/v1",
        tags=["harnesses"],
    )
    app.include_router(
        create_extensions_router(
            resolved_extension_state,
            bundles=extension_bundles,
            asset_errors=extension_asset_errors,
            auth_provider=auth_provider,
            permission_store=permission_store,
        ),
        prefix="/v1",
        tags=["extensions"],
    )
    app.include_router(
        create_extension_assets_router(
            extension_bundles,
            auth_provider=auth_provider,
        ),
        prefix="/v1",
        tags=["extensions"],
    )
    from omnigent.server.routes.sandbox_inference import create_sandbox_inference_router
    from omnigent.server.routes.sandbox_profiles import create_sandbox_profiles_router

    app.include_router(
        create_sandbox_profiles_router(auth_provider=auth_provider),
        prefix="/v1",
        tags=["sandbox profiles"],
    )

    app.include_router(
        create_sandbox_inference_router(
            agent_store=agent_store,
            agent_cache=agent_cache,
            conversation_store=conversation_store,
            permission_store=permission_store,
            auth_provider=auth_provider,
        ),
        prefix="/v1",
        tags=["sandbox inference"],
    )
    # Server-side speech-to-text behind the composer mic button
    # (designs/server-dictation.md). Availability is probed lazily, so
    # registering unconditionally is free for servers without the extra.
    app.include_router(
        create_dictation_router(auth_provider=auth_provider),
        prefix="/v1",
        tags=["dictation"],
    )
    app.include_router(
        create_terminal_attach_router(
            auth_provider=auth_provider,
            permission_store=permission_store,
            conversation_store=conversation_store,
        ),
        prefix="/v1",
        tags=["terminals"],
    )
    # Always mounted: its routes check the flag on each request, so a live flag provider
    # can turn them off, and the web can tell "turned off" from "a server without them".
    app.include_router(
        create_chrome_browser_setup_router(
            host_registry=host_registry,
            conversation_store=conversation_store,
            host_store=host_store,
            auth_provider=auth_provider,
            permission_store=permission_store,
            deployment_profile_setup=chrome_browser_profile_setup or configured_profile_setup(),
            chrome_browser_profile_setup_enabled=chrome_browser_profile_setup_enabled,
        ),
        prefix="/v1",
        tags=["chrome-browser"],
    )
    app.include_router(
        create_chrome_browser_desktop_router(
            conversation_store=conversation_store,
            auth_provider=auth_provider,
            permission_store=permission_store,
        ),
        prefix="/v1",
        tags=["chrome-browser"],
    )
    # Inside the auth and project middlewares added later, so identity and project
    # shares are in place; inert while chrome_browser is off.
    from omnigent.server.routes._mac_chrome_input import ForeignSessionWriteMiddleware

    app.add_middleware(
        ForeignSessionWriteMiddleware,
        auth_provider=auth_provider,
        conversation_store=conversation_store,
        permission_store=permission_store,
    )
    if resolved_feature_flags.enabled(Feature.CHROME_BROWSER):
        app.include_router(
            create_chrome_browser_attach_router(
                auth_provider=auth_provider,
                permission_store=permission_store,
                conversation_store=conversation_store,
            ),
            prefix="/v1",
            tags=["chrome-browser"],
        )
    app.include_router(
        create_session_mcp_servers_router(
            conversation_store,
            agent_store,
            artifact_store,
            agent_cache,
            runner_router=runner_router,
            auth_provider=auth_provider,
            permission_store=permission_store,
        ),
        prefix="/v1",
        tags=["session_mcp_servers"],
    )
    app.include_router(
        session_journal.create_session_journal_router(
            conversation_store,
            auth_provider=auth_provider,
            permission_store=permission_store,
        ),
        prefix="/v1",
        tags=["session_journal"],
    )
    app.include_router(
        workflows.create_workflows_router(
            conversation_store,
            auth_provider=auth_provider,
            permission_store=permission_store,
            scheduled_task_store=scheduled_task_store,
        ),
        prefix="/v1",
        tags=["workflows"],
    )
    if inbox_item_store is not None:
        app.include_router(
            create_inbox_items_router(
                inbox_item_store,
                enabled=inbox_items_enabled_for,
                conversation_store=conversation_store,
                agent_store=agent_store,
                agent_cache=agent_cache,
                permission_store=permission_store,
                auth_provider=auth_provider,
            ),
            prefix="/v1",
            tags=["inbox_items"],
        )
        if proactive_agent_settings_store is not None:
            app.include_router(
                create_proactive_agent_settings_router(
                    proactive_agent_settings_store,
                    offered=proactive_agent_available,
                    auth_provider=auth_provider,
                    permission_store=permission_store,
                ),
                prefix="/v1",
                tags=["proactive_agent"],
            )
            app.include_router(
                create_proactive_agent_admin_router(
                    proactive_agent_settings_store,
                    offered=proactive_agent_available,
                    default_prompt=proactive_agent_default_prompt,
                    auth_provider=auth_provider,
                    permission_store=permission_store,
                ),
                prefix="/v1",
                tags=["proactive_agent"],
            )
    if comment_store is not None:
        app.include_router(
            create_comments_router(
                comment_store,
                auth_provider=auth_provider,
                permission_store=permission_store,
                conversation_store=conversation_store,
            ),
            prefix="/v1",
            tags=["comments"],
        )
    if policy_store is not None:
        app.include_router(
            create_session_policies_router(
                policy_store,
                conversation_store,
                auth_provider=auth_provider,
                permission_store=permission_store,
            ),
            prefix="/v1",
            tags=["session_policies"],
        )
        app.include_router(
            create_default_policies_router(
                policy_store,
                auth_provider=auth_provider,
                permission_store=permission_store,
            ),
            prefix="/v1",
            tags=["default_policies"],
        )
    app.include_router(
        create_policy_registry_router(auth_provider=auth_provider),
        prefix="/v1",
        tags=["policy_registry"],
    )
    if scheduled_task_store is not None:
        app.include_router(
            create_scheduled_tasks_router(
                scheduled_task_store,
                agent_store=agent_store,
                conversation_store=conversation_store,
                permission_store=permission_store,
                agent_cache=agent_cache,
                auth_provider=auth_provider,
                artifact_store=artifact_store,
                file_store=file_store,
                project_store=project_store,
                policy_store=policy_store,
                automations=app.state.automations_available,
                liveness_lookup=_bulk_session_liveness,
            ),
            prefix="/v1",
            tags=["scheduled_tasks"],
        )
    # Closed by the account routes when a user's sessions end; the spaces router adds to it.
    app.state.space_socket_invalidations = []
    if space_store is not None:
        resolved_space_access = space_access or PermissionStoreSpaceAccess(
            space_store, permission_store
        )
        app.state.space_access = resolved_space_access
        # Deleting an account deletes its spaces, which live outside the database.
        if account_store is not None and hasattr(account_store, "attach_spaces"):
            app.state.deleted_account_spaces = DeletedAccountSpaces(
                space_store, resolved_space_access, enabled=app.state.spaces_available
            )
            account_store.attach_spaces(app.state.deleted_account_spaces)

        def _home_router(
            space_id: str,
            project_id: str | None,
            viewer_id: str,
            session_id: str | None,
            reads: HomeSpaceReads,
        ) -> Any:
            # Read at each lookup: the Factory runtime and the Spaces flag are set up around here.
            factory_runtime = getattr(app.state, "factory", None)
            if (
                factory_runtime is None
                or not app.state.spaces_available()
                or not factory_runtime.enabled_for(viewer_id)
            ):
                return None
            conversation = None
            if project_id is None:
                if session_id is None:
                    return None
                conversation = reads.conversation(conversation_store, session_id)
                if conversation is None or conversation.project_id is None:
                    return None
                project_id = conversation.project_id
            return home_space_router_session(
                factory_runtime,
                project_id,
                space_id,
                viewer_id,
                conversation=conversation,
                reads=reads,
            )

        app.include_router(
            spaces.create_spaces_router(
                space_store,
                resolved_space_access,
                conversation_store=conversation_store,
                auth_provider=auth_provider,
                permission_store=permission_store,
                space_ownership=space_ownership,
                user_invalidations=app.state.space_socket_invalidations,
                owner_cache_single_process=owner_cache_single_process,
                home_router=_home_router,
            ),
            prefix="/v1",
            tags=["spaces"],
        )
    if memory_store is not None:
        app.include_router(
            create_memory_router(
                memory_store,
                auth_provider=auth_provider,
                conversation_store=conversation_store,
                permission_store=permission_store,
                user_settings_store=user_settings_store,
            ),
            prefix="/v1",
            tags=["memory"],
        )
    # Admin control for the server-wide sharing settings. Always mounted (the
    # handlers self-gate on admin); PUT is a no-op-reject unless this server
    # resolves the setting from the editable file-backed default.
    app.include_router(
        create_sharing_router(
            auth_provider=auth_provider,
            permission_store=permission_store,
        ),
        prefix="/v1",
        tags=["sharing"],
    )
    # First-class projects (owner-private session containers). Mounted only
    # when a project store is wired; the endpoints self-scope to the caller.
    if project_store is not None:
        app.include_router(
            create_projects_router(
                project_store=project_store,
                auth_provider=auth_provider,
                conversation_store=conversation_store,
                permission_store=permission_store,
            ),
            prefix="/v1",
            tags=["projects"],
        )
    # Mounted on every server; each Factory route answers 404 while Factory is gated off.
    factory_module.register(
        app,
        FactoryAccess(
            auth_provider=auth_provider,
            conversation_store=conversation_store,
            permission_store=permission_store,
            announce_projects_changed=announce_projects_changed,
        ),
    )
    # Each beta route answers 404 while Factory is off for the caller or the project.
    if app.state.factory is not None:
        app.state.factory.mount_beta(app, auth_provider=auth_provider)
    # Beta retention (the purge and the deleted-project sweep) has no caller to scope a
    # flag read to, so it asks this zero-argument gate instead. It defaults to the
    # deployment-wide factory setting; deployments can replace it.
    app.state.factory_background_gate = lambda: factory_enabled(app.state.feature_flags)
    # The project plane's loops follow this gate. Absent or closed, it starts none.
    app.state.factory_project_background_gate = lambda: False
    # Whether local ticket activity hints go to the ticket_activity_peer, read per hint.
    app.state.factory_ticket_activity_forward_gate = factory_ticket_activity_forward_enabled
    # Set by the deployment's plane wiring (see planes/listeners.py), or injected by tests.
    app.state.ticket_activity_peer = ticket_activity_peer
    # Whether beta storage is ready, asked by every beta path on top of the caller's flag
    # and the project's opt-in. Always, by default; deployments can replace it, for
    # example while their beta tables roll out.
    app.state.factory_beta_ready = lambda: True

    if user_settings_store is not None:
        app.include_router(
            create_user_settings_router(
                user_settings_store,
                auth_provider,
                conversation_store=conversation_store,
                permission_store=permission_store,
            ),
            prefix="/v1",
            tags=["settings"],
        )
        app.include_router(
            create_main_session_router(
                user_settings_store,
                conversation_store,
                offered=main_session_available,
                auth_provider=auth_provider,
                permission_store=permission_store,
            ),
            prefix="/v1",
            tags=["main_session"],
        )

    if preference_store is not None:
        app.include_router(
            create_preferences_router(preference_store, auth_provider, policy=preference_policy),
            prefix="/v1",
            tags=["preferences"],
        )

    # ── Tunnel lifecycle callbacks (Step 8.5 crash recovery) ───

    # Pending per-runner grace timers: a disconnect schedules the
    # failed-marking after RUNNER_DISCONNECT_GRACE_S instead of doing it
    # immediately, so transient tunnel drops (ingress recycles,
    # sleep-wake reconnects) that re-register within the grace never
    # flap their sessions to failed.
    _disconnect_grace_tasks: dict[str, asyncio.Task[None]] = {}

    def _cancel_disconnect_grace(runner_id: str) -> None:
        """Cancel and forget the pending disconnect-grace timer, if any."""
        pending = _disconnect_grace_tasks.pop(runner_id, None)
        if pending is not None and not pending.done():
            pending.cancel()

    def _held_session_owner(session_id: str) -> tuple[object, int, str | None, str | None]:
        """Identify the local turn and relay observed when its host went offline."""
        from omnigent.server.routes._sessions.common import (
            _runner_relay_tasks,
            _session_active_response_cache,
            _session_status_cache,
        )

        relay = _runner_relay_tasks.get(session_id)
        return (
            relay,
            relay.running_event_count if relay is not None else 0,
            _session_status_cache.get(session_id),
            _session_active_response_cache.get(session_id),
        )

    def _held_session_owner_changed(
        session_id: str, owner: tuple[object, int, str | None, str | None]
    ) -> bool:
        """Preserve newer local work; ordinary relay teardown does not establish it."""
        old_relay, old_count, old_status, old_response = owner
        relay, count, status, response = _held_session_owner(session_id)
        return (status, response) != (old_status, old_response) or (
            relay is not None and (relay is not old_relay or count != old_count)
        )

    async def _mark_disconnected_runner_failed(
        runner_id: str,
        reference_stamp: int | None,
        *,
        idle_shutdown: bool = False,
        evidence: DisconnectEvidence | None = None,
    ) -> None:
        """Reconcile a dropped runner's sessions once the liveness lease expires.

        Waits for the runner to re-register on this replica, event-driven,
        for the whole liveness lease (:data:`RUNNER_DISCONNECT_GRACE_S`,
        sized to :data:`RUNNER_LIVENESS_TTL_S`). A reconnect resolves the
        wait at once and makes this a no-op, so a Wi-Fi roam, VPN stall,
        ingress recycle, or sleep/resume that comes back within the lease
        never flaps its sessions to failed. A runner still absent when the
        lease expires hands its bound sessions to
        :func:`_mark_runner_sessions_offline`, which fails only the
        interrupted turns and stamps the disconnect cause.

        This is the transport-drop path only. A runner that actually
        crashed is reported by its daemon on the host tunnel and handled by
        :func:`_on_runner_exited`, which fails fast and cancels this timer,
        so waiting out the lease here costs nothing on real death.

        A server that is itself shutting down skips the marking too: it
        closed the tunnel, and the runner cannot re-register with a
        process that stopped listening — the replacement server re-adopts
        it on reconnect (:mod:`omnigent.server.shutdown_state`).

        A runner confirmed live on another replica (via
        :func:`_runner_live_on_another_replica_from_conversations`) skips it too: that
        replica's tunnel is authoritative now, and this one's registry
        only ever knew about its own connections.

        :param runner_id: The disconnected runner's id.
        :param reference_stamp: This replica's own last liveness stamp for
            *runner_id*, captured in :func:`_on_runner_disconnect` before
            the clear — the reference the cross-replica check compares
            against.
        :param idle_shutdown: Whether the runner closed with
            ``RUNNER_IDLE_SHUTDOWN_CLOSE_REASON``. Its idle watchdog found no
            active work, so a stale mid-turn status is settled like a Stop.
        """
        from omnigent.server.routes.sessions import (
            HOST_OFFLINE_HOLD_S,
            RUNNER_DISCONNECT_GRACE_S,
            _mark_runner_sessions_offline,
            _note_runner_idle_shutdown,
            _relinquish_session_live_state,
            _runner_live_on_another_replica_from_conversations,
        )
        from omnigent.server.schemas import ErrorDetail

        # Event-driven: `register` resolves the wait the instant the runner
        # reconnects here. A non-positive grace collapses to an immediate
        # registry check, matching the sleep(0) behavior tests pin.
        interrupted_at = reference_stamp if reference_stamp is not None else int(time.time())
        reconnected = await tunnel_registry.wait_for_runner(
            runner_id, timeout_s=RUNNER_DISCONNECT_GRACE_S
        )
        if shutdown_state.server_shutting_down():
            _logger.info(
                "Runner %s dropped because this server is shutting down; skipping offline-marking",
                runner_id,
            )
            return
        # The same holds for one runner this replica handed to another replica.
        handoff_reason = shutdown_state.runner_handoff_reason(runner_id)
        if handoff_reason is not None:
            _logger.info(
                "Runner %s dropped because this server handed it off (%s); "
                "skipping offline-marking",
                runner_id,
                handoff_reason,
            )
            return
        if reconnected is not None:
            _logger.info(
                "Runner %s reconnected within the liveness lease; skipping offline-marking",
                runner_id,
            )
            return
        # Direct by-runner lookup: read-after-write consistent (the
        # listing path may be served from an eventually-consistent
        # search index in alternate store backends) and
        # O(sessions-on-this-runner) instead of a 500-row scan.
        # Archived sessions are included by construction — an archived
        # session can still be runner-bound, and skipping it here would
        # leave it stuck "running" forever.
        affected = await asyncio.to_thread(
            conversation_store.list_conversations_by_runner_id, runner_id
        )
        # The runner may reconnect while the store returns an older snapshot.
        if tunnel_registry.get(runner_id) is not None:
            _logger.info(
                "Runner %s reconnected during offline lookup; skipping offline-marking",
                runner_id,
            )
            return
        if _runner_live_on_another_replica_from_conversations(
            affected, runner_id, reference_stamp
        ):
            note_runner_continued_elsewhere(runner_id)
            for conv in affected:
                _relinquish_session_live_state(conv.id)
            _logger.info(
                "Runner %s is live on another replica; skipping offline-marking",
                runner_id,
            )
            return
        error = ErrorDetail(
            code="runner_disconnected",
            message="Runner disconnected unexpectedly.",
        )
        hold_started = time.monotonic()
        held = None if idle_shutdown else await _hold_for_offline_host(runner_id, affected)
        hold = held.outcome if held is not None else None
        hold_s = None if hold is None else time.monotonic() - hold_started
        relaunch_host_id: str | None = None
        if hold in ("runner_reconnected", "server_shutdown"):
            return
        if held is not None:
            # Sessions may have moved, stopped, or gone live elsewhere meanwhile.
            affected = await asyncio.to_thread(
                conversation_store.list_conversations_by_runner_id, runner_id
            )
            if tunnel_registry.get(runner_id) is not None:
                return
            if _runner_live_on_another_replica_from_conversations(
                affected, runner_id, reference_stamp
            ):
                note_runner_continued_elsewhere(runner_id)
                for conv in affected:
                    _relinquish_session_live_state(conv.id)
                return
            from omnigent.server.routes._sessions.orchestration import (
                _clear_departed_runner_background_work,
            )

            unsettled = []
            for conv in affected:
                owner = held.session_owners.get(conv.id)
                if owner is not None and _held_session_owner_changed(conv.id, owner):
                    continue
                if (
                    conv.id in held.mid_turn_sessions
                    and conv.runner_id == runner_id
                    and conv.live_status in ("idle", "failed")
                ):
                    # Another replica settled this turn while this replica kept its old cache.
                    note_runner_continued_elsewhere(runner_id)
                    _relinquish_session_live_state(conv.id)
                    _clear_departed_runner_background_work(conv, int(time.time()))
                    continue
                unsettled.append(conv)
            affected = unsettled
            if hold == "expired":
                error = ErrorDetail(
                    code="runner_disconnected",
                    message=(
                        "The host for this session went offline and did not come back "
                        f"within {HOST_OFFLINE_HOLD_S / 3600:g} hours."
                    ),
                )
            elif hold == "host_back_without_runner":
                host_id = await _routing_host_id(affected)
                if host_id is not None and host_registry.get(host_id) is not None:
                    relaunch_host_id = host_id
                    # Keep interruption evidence across the replacement's passive reconnect.
                    error = ErrorDetail(
                        code="runner_interrupted",
                        message=(
                            "The host restarted during this turn, so the turn was interrupted. "
                            "Send a new message to continue."
                        ),
                    )
                else:
                    error = ErrorDetail(
                        code="runner_disconnected",
                        message=(
                            "The host for this session came back without the runner that was "
                            "running this turn, so the turn was lost. "
                            "Send the message again to retry."
                        ),
                    )
        if idle_shutdown:
            # The sweep's stop path settles these to idle instead of failing them.
            _note_runner_idle_shutdown(runner_id, affected)
            _logger.info(
                "Runner %s shut down with no active work; settling %d bound session(s)",
                runner_id,
                len(affected),
                extra=debug_event(
                    "runner_idle_shutdown",
                    runner_id=runner_id,
                    session_count=len(affected),
                ),
            )
        else:
            _logger.warning(
                "Runner %s disconnected; reconciling %d bound session(s)",
                runner_id,
                len(affected),
            )
        await _mark_runner_sessions_offline(
            affected,
            error,
            conversation_store,
            disconnect_evidence=drop_attributes(evidence, hold_s=hold_s, hold_outcome=hold),
            host_session_recoverer=host_session_recoverer,
            interrupted_at=interrupted_at,
        )
        if relaunch_host_id is not None:
            # Settlement must still own the old binding before a launch rotates it.
            await _relaunch_held_sessions(affected, relaunch_host_id)

    async def _routing_host_id(convs: "list[Conversation]") -> str | None:
        """Return the host *convs*' shared runner runs on, or ``None`` when unknown."""
        from omnigent.runner.routing import routing_host_id

        own = next((conv.host_id for conv in convs if conv.host_id is not None), None)
        if own is not None or not convs:
            return own
        try:
            return await asyncio.to_thread(routing_host_id, convs[0], conversation_store)
        except Exception:  # an unreadable ancestor leaves the host unknown
            _logger.warning("Host lookup failed for session=%s", convs[0].id, exc_info=True)
            return None

    async def _host_offline(host_id: str | None) -> bool | None:
        """Whether a user-run host is gone from every replica; ``None`` when unreadable."""
        from omnigent.server.routes.sessions import _host_row_offline

        if host_id is None or host_registry.get(host_id) is not None:
            return False
        return await _host_row_offline(host_store, host_id)

    async def _relaunch_held_sessions(held: "list[Conversation]", host_id: str) -> None:
        """Restore settled root sessions on a host that returned without its runner.

        The interrupted input may already have executed, so only the user's next
        message starts new work. Stop and newer bindings retain ownership.
        """
        from omnigent.server.routes.sessions import (
            _intentional_stop_sessions,
            _last_task_error_from_labels,
            _launch_runner_on_host,
            _session_status_cache,
        )

        host_conn = host_registry.get(host_id)
        roots = [conv for conv in held if conv.kind != "sub_agent"]
        if host_conn is None or not roots:
            return
        for conv in roots:
            try:
                if (
                    host_session_recoverer is not None
                    and await asyncio.to_thread(host_session_recoverer.enabled, host_id)
                    and host_conn.hello.recover_interrupted_sessions
                ):
                    continue
                fresh = await asyncio.to_thread(conversation_store.get_conversation, conv.id)
                last_error = _last_task_error_from_labels(fresh.labels) if fresh else None
                if (
                    fresh is None
                    or fresh.runner_id is None
                    or fresh.runner_id != conv.runner_id
                    or fresh.host_id != host_id
                    or conv.id in _intentional_stop_sessions
                    or _session_status_cache.get(conv.id, fresh.live_status) != "failed"
                    or last_error is None
                    or last_error["code"] != "runner_interrupted"
                    or tunnel_registry.get(fresh.runner_id) is not None
                ):
                    continue
                await _launch_runner_on_host(conv, conversation_store, host_registry, host_conn)
            except Exception:  # a failed relaunch keeps the interruption visible
                _logger.warning(
                    "Relaunch after host return failed for session=%s", conv.id, exc_info=True
                )

    async def _hold_for_offline_host(
        runner_id: str, affected: "list[Conversation]"
    ) -> _HostOfflineHold | None:
        """Wait for a runner whose user-run host dropped with it mid-turn.

        A laptop that sleeps or loses Wi-Fi takes its runner along and usually
        resumes the turn when it wakes, so the turn waits for it instead of
        failing. A host that comes back without its runner gets one more grace,
        then the caller settles the turn before relaunching its runner.
        A crash report cancels this task and fails the turn as before.

        :returns: ``None`` when nothing was held, else its status snapshots and outcome:
            ``"runner_reconnected"``, ``"server_shutdown"``, ``"expired"``,
            or ``"host_back_without_runner"`` (the host returned without its runner).
        """
        from omnigent.server.routes.sessions import (
            _MID_TURN_STATUSES,
            HOST_OFFLINE_HOLD_S,
            HOST_OFFLINE_RECHECK_S,
            RUNNER_DISCONNECT_GRACE_S,
            _intentional_stop_sessions,
            _session_status_cache,
        )

        held = [
            conv
            for conv in affected
            if conv.id not in _intentional_stop_sessions
            and _session_status_cache.get(conv.id, conv.live_status) in _MID_TURN_STATUSES
        ]
        host_id = await _routing_host_id(held)
        if not held or await _host_offline(host_id) is not True:
            return None
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + HOST_OFFLINE_HOLD_S
        owners = {conv.id: _held_session_owner(conv.id) for conv in held}
        # Order the snapshot after local status writes so a later terminal row
        # cannot merely be persistence lag behind this replica's running edge.
        saved: dict[str, SessionActivity] = {}
        for batch in batched(owners, _HOST_HOLD_SNAPSHOT_BATCH_SIZE):
            snapshot = await asyncio.wrap_future(
                session_live_state.submit(
                    "runner_host_hold_snapshot",
                    conversation_store.get_session_activity,
                    list(batch),
                )
            )
            saved.update(snapshot or {})
        mid_turn_sessions = frozenset(
            session_id
            for session_id, activity in saved.items()
            if activity.runner_id == runner_id
            and activity.live_status in _MID_TURN_STATUSES
            and session_id in owners
            and not _held_session_owner_changed(session_id, owners[session_id])
        )
        host_back_deadline: float | None = None
        outcome = "cancelled"
        for conv in held:
            _logger.info(
                "Runner %s: host offline, holding session=%s",
                runner_id,
                conv.id,
                extra=debug_event(
                    "runner_disconnect_held_host_offline",
                    session_id=conv.id,
                    runner_id=runner_id,
                    host_id=host_id,
                    hold_s=HOST_OFFLINE_HOLD_S,
                ),
            )
        try:
            while True:
                now = loop.time()
                remaining = deadline - now
                if remaining <= 0:
                    outcome = "expired"
                    break
                if host_back_deadline is not None:
                    remaining = min(remaining, max(0.0, host_back_deadline - now))
                if (
                    await tunnel_registry.wait_for_runner(
                        runner_id, timeout_s=min(HOST_OFFLINE_RECHECK_S, remaining)
                    )
                    is not None
                ):
                    outcome = "runner_reconnected"
                    break
                if shutdown_state.server_shutting_down():
                    outcome = "server_shutdown"
                    break
                # An unreadable host row keeps holding; only a live one ends it early.
                if await _host_offline(host_id) is False:
                    now = loop.time()
                    if host_back_deadline is None:
                        host_back_deadline = min(deadline, now + RUNNER_DISCONNECT_GRACE_S)
                    if now >= host_back_deadline:
                        outcome = "host_back_without_runner"
                        break
                else:
                    # A brief host return cannot end a sleeping host's absolute hold.
                    host_back_deadline = None
        finally:
            for conv in held:
                _logger.info(
                    "Runner %s: host-offline hold ended (%s) for session=%s",
                    runner_id,
                    outcome,
                    conv.id,
                    extra=debug_event(
                        "runner_disconnect_hold_ended",
                        session_id=conv.id,
                        runner_id=runner_id,
                        outcome=outcome,
                        held_s=round(loop.time() - started, 3),
                    ),
                )
        return _HostOfflineHold(outcome, mid_turn_sessions, owners)

    async def _relay_turn_held_for_host(runner_id: str, session_id: str) -> bool:
        """Whether host recovery owns the lost relay's outcome."""
        from omnigent.server.routes._sessions.orchestration import _host_recovery_owns_turn

        task = _disconnect_grace_tasks.get(runner_id)
        if (task is None or task.done()) and host_session_recoverer is None:
            return False
        try:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if (
                conv is not None
                and host_session_recoverer is not None
                and await asyncio.to_thread(host_session_recoverer.enabled, conv.host_id)
            ):
                recovery = await asyncio.to_thread(
                    conversation_store.get_session_recovery, session_id
                )
                if _host_recovery_owns_turn(recovery, conv):
                    return True
        except Exception:  # noqa: BLE001 — unreadable: the relay fails the turn as before
            return False
        if task is None or task.done():
            return False
        return conv is not None and await _host_offline(await _routing_host_id([conv])) is True

    set_relay_host_offline_probe(_relay_turn_held_for_host)

    from omnigent.server.routes._sessions.orchestration import set_relay_input_terminal_hook

    async def finish_forwarded_input(
        session_id: str, event: Mapping[str, Any], store: ConversationStore, runner_id: str | None
    ) -> None:
        from omnigent.server.factory_turn_cap import enabled, terminal_input

        if app.state.factory is None or not app.state.factory.may_be_enabled():
            return
        if (
            event.get("type") == "response.completed"
            and event.get("framework_context_injected") is True
        ):
            for attempt_id in event.get("framework_context_ids") or ():
                if isinstance(attempt_id, str):
                    app.state.factory.backlog.confirmed(session_id, attempt_id)
        owner = runner_router.runner_owner(runner_id) if runner_router and runner_id else None
        if enabled(app, owner):
            from omnigent.server.routes._sessions.helpers import _resolve_harness
            from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL

            labels = await asyncio.to_thread(
                store.get_labels, session_id, (FORWARDED_INPUT_CAP_LABEL,)
            )
            if FORWARDED_INPUT_CAP_LABEL not in labels:
                return
            conv = await asyncio.to_thread(store.get_conversation, session_id, label_keys=())
            harness = await asyncio.to_thread(
                _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
            )
            native_end = event.get("type") in {
                "input.native_turn_ended",
                "input.native_turn_candidate",
            }
            # Native response completion acknowledges injection, not the real end.
            if native_end and harness not in {"codex-native", "claude-native"}:
                return
            if not native_end and harness not in {
                "omnigent",
                "claude-sdk",
                "codex",
                "openai-agents",
            }:
                return
            await terminal_input(app, store, session_id, event, owner)

    set_relay_input_terminal_hook(finish_forwarded_input)

    async def _on_runner_disconnect(runner_id: str, connection: RunnerSession) -> None:
        """Schedule offline-marking for the turns *this* runner interrupted.

        Filters by ``runner_id`` against ``conversation_store`` so a
        disconnect on one runner does not flip every cached session
        (e.g. sessions owned by other runners on the same server, or
        sessions left in the module-level cache by earlier tests on
        the same xdist worker) to ``"failed"``.
        :func:`_mark_runner_sessions_offline` then narrows that set to
        the sessions actually mid-turn and stamps the disconnect cause
        on them, so idle sub-agents keep their finished state and the
        interrupted ones read as a recoverable disconnect.

        The user-visible failed flip waits out a reconnect grace
        (``RUNNER_DISCONNECT_GRACE_S``): transient drops re-register
        well inside it and the timer's live-tunnel re-check turns them
        into no-ops, so routine recycles never flap sessions to failed.
        Runner invalidation and liveness clearing stay immediate so
        reconnect re-initialization still happens.

        :param runner_id: The disconnected runner's id.
        :param connection: The closed tunnel whose generation scopes
            initialization cleanup.
        """
        cancelled = runner_session_initializer.invalidate_runner(
            runner_id, generation=connection.generation
        )
        await asyncio.gather(*cancelled, return_exceptions=True)
        # Replaced tunnels still release their own initializers, but cannot
        # cancel a newer outage or apply an old idle attestation to new work.
        # The replacement may itself be gone before this cleanup finishes.
        if connection.superseded or tunnel_registry.get(runner_id) is not None:
            _logger.info(
                "Runner %s disconnect superseded by a newer tunnel; skipping offline-marking",
                runner_id,
            )
            return
        from omnigent.server.routes.sessions import _note_runner_idle_shutdown

        idle_shutdown = connection.peer_close_reason == RUNNER_IDLE_SHUTDOWN_CLOSE_REASON
        evidence = DisconnectEvidence.from_session(connection)
        # The runner is alive and re-tunnels elsewhere on our shutdown or a handoff.
        handed_off = (
            shutdown_state.server_shutting_down()
            or shutdown_state.runner_handoff_reason(runner_id) is not None
        )
        # A relay or reconnect that fails the turn later reads this drop back.
        remember_runner_drop(runner_id, evidence, handed_off=handed_off)
        _logger.info(
            "Runner disconnected",
            extra=debug_event(
                "runner_disconnected",
                runner_id=runner_id,
                peer_close_reason=connection.peer_close_reason,
                idle_shutdown=idle_shutdown,
                **shutdown_state.disconnect_attributes(runner_id),
            ),
        )
        if idle_shutdown:
            # Relays decide at the same deadline as the grace timer below and
            # would fail a stale mid-turn status first; mark them now.
            _note_runner_idle_shutdown(runner_id)
        # Capture this replica's own last stamp before clearing, so the grace
        # timer can tell a fresher stamp another replica writes later from
        # one we wrote ourselves (the clear itself never erases this record).
        reference_stamp = session_live_state.last_liveness_stamp(runner_id)
        # Graceful disconnect: clear the persisted liveness stamp so other replicas
        # flip offline at once. Not on our own shutdown or a handoff: the runner is
        # alive and re-tunnels elsewhere, which must not settle its turns to idle.
        if handed_off:
            session_live_state.touch_runner_liveness([runner_id])
        else:
            session_live_state.clear_runner_liveness(runner_id)

        # Replace any pending timer so a rapid drop-reconnect-drop gives
        # each outage a full grace window.
        _cancel_disconnect_grace(runner_id)
        task = asyncio.create_task(
            _mark_disconnected_runner_failed(
                runner_id,
                reference_stamp,
                idle_shutdown=idle_shutdown,
                evidence=evidence,
            ),
            name=f"runner-disconnect-grace-{runner_id}",
        )
        _disconnect_grace_tasks[runner_id] = task

        def _clear_grace_slot(t: asyncio.Task[None]) -> None:
            if _disconnect_grace_tasks.get(runner_id) is t:
                _disconnect_grace_tasks.pop(runner_id, None)

        task.add_done_callback(_clear_grace_slot)

    async def _on_runner_exited(host_id: str, runner_id: str, error: str) -> None:
        """Mark a crashed runner's session(s) failed and push the cause.

        Fired by the host tunnel when a daemon reports
        ``host.runner_exited`` — the only failure signal for a runner
        that died before connecting its tunnel (so ``_on_runner_disconnect``
        never fires for it). Mirrors that callback's by-runner lookup,
        but carries the daemon-composed error onto the ``session.status:
        failed`` event so the open view surfaces the cause immediately
        instead of spinning on "starting" until a timeout. Only a runner
        that never connected fails an idle top-level session for that
        reason: when the host dies after the runner ran, an idle session
        lost no work and stays idle (offline via liveness). An idle
        sub-agent is not failed either way, since its work finished on a
        runner that was already live.

        :param host_id: The reporting host's id.
        :param runner_id: The crashed runner's id.
        :param error: Human-readable cause from the daemon (exit code +
            log tail), e.g. ``"runner process exited with code 1 ..."``.
        """
        from omnigent.runner.launch_failure import RUNNER_PROCESS_CRASH
        from omnigent.server.routes.host_tunnel import log_runner_exited
        from omnigent.server.routes.sessions import _mark_runner_sessions_offline
        from omnigent.server.schemas import ErrorDetail

        # The crash report is authoritative and carries the richer cause;
        # cancel any pending disconnect-grace timer so it can't re-run the
        # disconnect reconciliation on top of it.
        _cancel_disconnect_grace(runner_id)
        # Host connection evidence survives tunnel moves between replicas. Older
        # hosts fall back to this replica's observed liveness.
        runner_ran = (
            runner_exit_reports.was_connected(runner_id)
            or session_live_state.last_liveness_stamp(runner_id) is not None
        )
        # Only a runner that never connected failed to start; one that ran and died is a crash.
        failure_code = RUNNER_PROCESS_CRASH if runner_ran else "runner_failed_to_start"
        try:
            affected = await asyncio.to_thread(
                conversation_store.list_conversations_by_runner_id, runner_id
            )
        except Exception:
            # Never lose the crash event to a failed session lookup.
            log_runner_exited(host_id, runner_id, error)
            raise
        # One row per bound session so every crash is attributable; a runner
        # with no bound session still gets a session-less row.
        for session_id in [conv.id for conv in affected] or [None]:
            log_runner_exited(host_id, runner_id, error, session_id=session_id)
        await _mark_runner_sessions_offline(
            affected,
            ErrorDetail(code=failure_code, message=error),
            conversation_store,
            fail_idle_top_level=not runner_ran,
            host_session_recoverer=host_session_recoverer,
            interrupted_at=int(time.time()),
        )

    def _runner_runs_no_turn(response: httpx.Response) -> bool:
        """Whether a session-init reply says a fresh runtime has no turn running for it.

        Only runners that report ``turn_running`` count; an older one's ``status``
        misses a turn typed into the native terminal. A runner that already had the
        session (``runtime_restarted`` false) reports its own turn's outcome.
        """
        try:
            reply = response.json()
            return reply.get("turn_running") is False and reply.get("runtime_restarted") is True
        except (ValueError, AttributeError):
            return False

    async def _on_runner_connect(runner_id: str, connection: RunnerSession) -> None:
        """Attach bound streams, then recover independent session trees concurrently."""
        from omnigent.entities import Conversation
        from omnigent.harnesses.codex_native.side_chat import is_side_chat_child
        from omnigent.server.child_session_recovery import (
            RECOVERY_STORE_CONCURRENCY,
            _interrupted,
            _restorable,
            is_parent_owned_subagent,
            restore_active_children,
        )
        from omnigent.server.routes._sessions.common import (
            _next_status_intake,
            _session_sandbox_status_cache,
            _session_status_cache,
        )
        from omnigent.server.routes._sessions.helpers import _last_task_error_from_labels
        from omnigent.server.routes._sessions.orchestration import (
            RUNNER_DISCONNECT_GRACE_S,
            _host_recovery_owns_turn,
            _publish_turn_lost_with_runner,
            _record_turn_lost_with_runner,
        )
        from omnigent.server.routes.sessions import (
            _ensure_runner_relay,
            _publish_runner_recovered_status,
            _publish_sandbox_status,
            prefetch_session_routing_catalogs,
        )

        if tunnel_registry.get(runner_id) is not connection:
            return
        # Status edges applied after this point come from work on this connection.
        connect_intake = _next_status_intake()
        # A turn this reconnect finds lost was ended by the previous connection's drop,
        # however long a host hold kept it; fall back to the grace when that is unknown.
        # Skip a drop the runner continued on another replica after; the turn may have run there.
        previous_connected_at = record_runner_connection(runner_id, connection.connected_at)
        lost_turn_drop = drop_fields(
            recent_runner_drop(
                runner_id,
                since=(
                    connection.connected_at - RUNNER_DISCONNECT_GRACE_S
                    if previous_connected_at is None
                    else previous_connected_at
                ),
                include_handoffs=False,
            )
        )
        _logger.info(
            "Runner connected",
            extra=debug_event("runner_connected", runner_id=runner_id),
        )
        from omnigent.server.startup_inputs import session_inputs

        if inputs := session_inputs(app):
            inputs.runner_changed(app, runner_id)
        # A runner back on this replica is this replica's to reconcile again.
        shutdown_state.clear_runner_handoff(runner_id)
        # Other replicas must see the runner online before the first liveness sweep.
        session_live_state.touch_runner_liveness([runner_id])
        # The by-runner lookup is read-after-write consistent and includes archived
        # sessions, whose streams still need to be attached after a reconnect.
        convs = await asyncio.to_thread(
            conversation_store.list_conversations_by_runner_id, runner_id
        )
        bound_ids = {conv.id for conv in convs}

        def is_independent(conv: Conversation) -> bool:
            return not (
                is_parent_owned_subagent(conv)
                or (conv.parent_conversation_id in bound_ids and conv.host_id is None)
            )

        def needs_eager_recovery(conv: Conversation) -> bool:
            if conv.archived:
                return False
            # Idle runtimes are recreated on their next interaction. Unknown,
            # in-flight, failed, and approval-blocked sessions recover now.
            status = _session_status_cache.get(conv.id, conv.live_status)
            pending = max(
                conv.pending_elicitation_count or 0,
                pending_elicitations.count_for(conv.id),
            )
            return (
                status != "idle"
                or pending > 0
                or _last_task_error_from_labels(conv.labels) is not None
            )

        by_id = {conv.id: conv for conv in convs}

        def independent_root_id(conv: Conversation) -> str | None:
            seen: set[str] = set()
            while not is_independent(conv):
                if conv.id in seen or conv.parent_conversation_id is None:
                    return None
                seen.add(conv.id)
                parent = by_id.get(conv.parent_conversation_id)
                if parent is None:
                    return None
                conv = parent
            return conv.id

        eager_root_ids: set[str] = set()
        for conv in convs:
            if not needs_eager_recovery(conv):
                continue
            root_id = independent_root_id(conv)
            if root_id is not None and not by_id[root_id].archived:
                eager_root_ids.add(root_id)

        # Attach independent roots first; their recovery restores dependent sessions.
        convs.sort(key=lambda conv: not is_independent(conv))
        _logger.info("_on_runner_connect: runner=%s, %d bound session(s)", runner_id, len(convs))
        roots: list[tuple[Conversation, httpx.AsyncClient]] = []
        store_slots = asyncio.Semaphore(RECOVERY_STORE_CONCURRENCY)
        for _, candidates in groupby(convs, key=is_independent):
            # Awaited reads let attachment yield between batches, even for native mirrors.
            for batch in batched(candidates, _RECONNECT_BINDING_BATCH_SIZE):
                try:
                    async with store_slots:
                        current = await asyncio.to_thread(
                            conversation_store.get_conversations, [conv.id for conv in batch]
                        )
                except Exception:
                    # A failed lookup must not strand the remaining batches.
                    _logger.exception(
                        "Failed to refresh session bindings for runner %s on reconnect", runner_id
                    )
                    continue
                if tunnel_registry.get(runner_id) is not connection:
                    return
                for snapshot in batch:
                    conv = current.get(snapshot.id)
                    if conv is None or conv.runner_id != runner_id:
                        continue
                    with runner_log_scope(conv.id, runner_id):
                        _logger.info(
                            "_on_runner_connect: matched %s (agent=%s)", conv.id, conv.agent_id
                        )
                        try:
                            routed = await asyncio.to_thread(
                                runner_router.client_for_session_resources,
                                conv.id,
                                conversation=conv,
                            )
                        except OmnigentError as exc:
                            if exc.code in (ErrorCode.RUNNER_UNAVAILABLE, ErrorCode.WRONG_REPLICA):
                                # The runner dropped again before we reached this session.
                                _logger.warning(
                                    "Runner %s went offline before session %s was re-attached",
                                    runner_id,
                                    conv.id,
                                    extra=debug_event(
                                        "runner_reconnect_client_offline",
                                        runner_id=runner_id,
                                        error_code=exc.code,
                                    ),
                                )
                            else:
                                _logger.exception(
                                    "Failed to resolve runner client for session %s on reconnect",
                                    conv.id,
                                )
                            continue
                        if routed.runner_id != runner_id:
                            continue
                        _ensure_runner_relay(
                            conv.id,
                            runner_id,
                            routed.client,
                            conversation_store,
                            conversation=conv,
                        )
                        if is_independent(conv):
                            roots.append((conv, routed.client))
                        else:
                            prefetch_session_routing_catalogs(conv.id, conv, routed.client)
                        # A crash can leave a persisted count absent from the live index.
                        session_live_state.reconcile_pending_count(
                            conv.id, conv.pending_elicitation_count, runner_id=runner_id
                        )
                        cached_sandbox = _session_sandbox_status_cache.get(conv.id)
                        # A reconnect proves readiness only for a launch already marked failed.
                        if cached_sandbox is not None and cached_sandbox.stage == "failed":
                            _publish_sandbox_status(conv.id, "ready")

        # Descendants on an offline runner are absent from the bound-session lookup.
        # Scan attached idle trees in bounded pages before recovering their roots.
        frontier = {
            conv.id: conv.id
            for conv, _ in roots
            if conv.agent_id is not None and _restorable(conv) and conv.id not in eager_root_ids
        }
        idle_root_ids = set(frontier.values())
        try:
            while frontier:
                next_frontier: dict[str, str] = {}
                for parent_id, root_id in frontier.items():
                    if root_id in eager_root_ids:
                        continue
                    cursor: tuple[int, str] | None = None
                    while True:
                        async with store_slots:
                            pairs = await asyncio.to_thread(
                                conversation_store.list_child_conversation_ids_page,
                                parent_id,
                                after=cursor,
                                limit=_RECONNECT_BINDING_BATCH_SIZE,
                            )
                        if not pairs:
                            break
                        child_id, created_at = pairs[-1]
                        cursor = (created_at, child_id)
                        async with store_slots:
                            rows = await asyncio.to_thread(
                                conversation_store.get_conversations,
                                [child_id for child_id, _ in pairs],
                            )
                        for child_id, _ in pairs:
                            row = rows.get(child_id)
                            if (
                                row is None
                                or row.host_id is not None
                                or row.runner_id is None
                                or not _restorable(row)
                                or is_side_chat_child(row.labels)
                            ):
                                continue
                            if row.runner_id != runner_id and runner_router.runner_is_online(
                                row.runner_id
                            ):
                                continue
                            if row.runner_id != runner_id and _interrupted(row):
                                eager_root_ids.add(root_id)
                                break
                            next_frontier[row.id] = root_id
                        if root_id in eager_root_ids or len(pairs) < _RECONNECT_BINDING_BATCH_SIZE:
                            break
                frontier = next_frontier
        except Exception:
            # A failed classification must not prevent eager recovery.
            _logger.exception("Failed to classify child recovery for runner %s", runner_id)
            eager_root_ids.update(idle_root_ids)

        async def recover_root(
            conv: Conversation, client: httpx.AsyncClient, *, refresh_binding: bool = False
        ) -> None:
            with runner_log_scope(conv.id, runner_id):
                try:
                    # Runtime initialization still needs its last-moment binding check.
                    if refresh_binding or (
                        conv.agent_id is not None
                        and not conv.archived
                        and (conv.id in eager_root_ids or needs_eager_recovery(conv))
                    ):
                        async with store_slots:
                            fresh = await asyncio.to_thread(
                                conversation_store.get_conversation, conv.id
                            )
                        if fresh is None or fresh.runner_id != runner_id:
                            return
                        conv = fresh
                    runner_session_initializer.require_generation(
                        runner_id, client, connection.generation
                    )
                    initialize_runtime = (
                        conv.agent_id is not None
                        and not conv.archived
                        and (conv.id in eager_root_ids or needs_eager_recovery(conv))
                    )
                    if conv.agent_id is None:
                        reason = "no_agent"
                    elif conv.archived:
                        reason = "archived"
                    else:
                        reason = "recovery_required" if initialize_runtime else "idle"
                    runner_session_initializer.log_decision(
                        conv,
                        generation=connection.generation,
                        trigger="runner_connect",
                        decision="initialize_now" if initialize_runtime else "defer",
                        reason=reason,
                        eager_recovery=conv.id in eager_root_ids,
                        live_status=_session_status_cache.get(conv.id, conv.live_status),
                        pending_elicitation_count=max(
                            conv.pending_elicitation_count or 0,
                            pending_elicitations.count_for(conv.id),
                        ),
                        has_last_task_error=_last_task_error_from_labels(conv.labels) is not None,
                    )
                    # Idle trees reinitialize on demand; active trees recover now.
                    if not initialize_runtime:
                        _logger.info(
                            "Deferred runner session init until first use: session=%s reason=%s",
                            conv.id,
                            reason,
                            extra=debug_event(
                                "runner_session_init_deferred",
                                reason=reason,
                                runner_generation=connection.generation,
                                init_trigger="runner_connect",
                            ),
                        )
                    if initialize_runtime:
                        recovery = (
                            await asyncio.to_thread(
                                conversation_store.get_session_recovery, conv.id
                            )
                            if host_session_recoverer is not None
                            and await asyncio.to_thread(
                                host_session_recoverer.enabled, conv.host_id
                            )
                            else None
                        )
                        response = await runner_session_initializer.initialize(
                            conv,
                            client,
                            timeout=10.0,
                            generation=connection.generation,
                            store_slots=store_slots,
                            trigger="runner_connect",
                            suppress_recovery_turn=recovery is not None,
                        )
                        # A removed agent was already logged as expected.
                        if is_session_agent_removed(response):
                            return
                        response.raise_for_status()
                        # A fresh runner under the same id doesn't run the dead one's turn,
                        # unless host recovery is resuming it. The publish skips an edge
                        # newer than the connect.
                        owner = None
                        if _runner_runs_no_turn(response) and not _host_recovery_owns_turn(
                            recovery, conv
                        ):
                            # The session may have moved to another runner during the init.
                            async with store_slots:
                                owner = await asyncio.to_thread(
                                    conversation_store.get_conversation, conv.id
                                )
                        # No await from here to the publish.
                        failure = (
                            _publish_turn_lost_with_runner(
                                conv.id,
                                status_intake=connect_intake,
                                disconnect_evidence=lost_turn_drop,
                            )
                            if owner is not None
                            and owner.runner_id == runner_id
                            and owner.host_id == conv.host_id
                            and _session_status_cache.get(conv.id, conv.live_status) == "running"
                            else None
                        )
                        if failure is not None:
                            async with store_slots:
                                await _record_turn_lost_with_runner(
                                    conv.id,
                                    conversation_store,
                                    runner_id,
                                    failure,
                                    conversation=conv,
                                )
                    prefetch_session_routing_catalogs(conv.id, conv, client)
                    # Clear only a root's disconnect failure, after successful init.
                    # Children retain interruption evidence until continuation runs.
                    async with store_slots:
                        await _publish_runner_recovered_status(
                            conv.id,
                            conversation_store,
                            require_disconnect_code=True,
                            status_intake=connect_intake,
                        )
                    if initialize_runtime:
                        await restore_active_children(
                            conv,
                            client,
                            conversation_store,
                            runner_session_initializer,
                            generation=connection.generation,
                            store_slots=store_slots,
                        )
                except Exception as exc:
                    if tunnel_registry.get(runner_id) is not connection:
                        _logger.info(
                            "Stopped recovering session %s: runner tunnel changed", conv.id
                        )
                    elif isinstance(exc, (ConnectionError, httpx.TransportError)):
                        # Tunnel dropped mid-request; the next reconnect retries.
                        _logger.warning(
                            "Lost runner tunnel re-assigning session %s on reconnect (%s: %s)",
                            conv.id,
                            type(exc).__name__,
                            exc,
                            extra=debug_event(
                                "runner_reconnect_reassign_lost_tunnel",
                                exc_type=type(exc).__name__,
                            ),
                        )
                    elif isinstance(exc, httpx.HTTPStatusError):
                        body = runner_response_error_body(exc.response)
                        status = exc.response.status_code
                        log = (
                            _logger.warning
                            if status in TRANSIENT_REJECTION_STATUSES
                            else _logger.error
                        )
                        log(
                            "Failed to re-assign session %s on reconnect: HTTP %d: %s",
                            conv.id,
                            status,
                            body,
                            extra=debug_event(
                                "runner_reconnect_reassign_rejected",
                                status_code=status,
                                response_body=body,
                            ),
                        )
                    else:
                        _logger.exception("Failed to re-assign session %s on reconnect", conv.id)

        # A hung initialization delays only its own tree. All tasks are joined and
        # cancelled with this connection; no detached recovery or shared deadline.
        async with asyncio.TaskGroup() as recoveries:
            for batch in batched(roots, _RECONNECT_BINDING_BATCH_SIZE):
                try:
                    async with store_slots:
                        current = await asyncio.to_thread(
                            conversation_store.get_conversations, [conv.id for conv, _ in batch]
                        )
                except Exception:
                    _logger.exception(
                        "Failed to refresh recovery bindings for runner %s; "
                        "reading roots separately",
                        runner_id,
                    )
                    for conv, client in batch:
                        recoveries.create_task(
                            recover_root(conv, client, refresh_binding=True),
                            name=f"recover-root-{conv.id}",
                        )
                    continue
                for snapshot, client in batch:
                    conv = current.get(snapshot.id)
                    if conv is None or conv.runner_id != runner_id:
                        continue
                    recoveries.create_task(
                        recover_root(conv, client), name=f"recover-root-{conv.id}"
                    )

    def _mint_managed_runner_token(runner_id: str, ttl_seconds: int) -> str | None:
        assert runner_account_store is not None and auth_provider is not None
        return runner_account_store.with_runner_authority(
            runner_id, lambda owner: auth_provider.mint_runner_token(owner, ttl_seconds)
        )

    def _resolve_managed_runner_owner(runner_id: str) -> str | None:
        """Owner for a delegated runner, by its bound session.

        Host-launched and managed-sandbox runners authenticate with a binding
        token instead of inheriting the host user's credential. The server
        wrote ``runner_id`` onto the session row before launch, so the bound
        conversation's owner is authoritative.

        :param runner_id: Token-bound runner id from the tunnel handshake.
        :returns: The session owner's user id, or ``None`` when no session
            is bound to this runner (the handshake is then refused).
        """
        if runner_account_store is not None:
            try:
                return runner_account_store.with_runner_authority(runner_id, lambda owner: owner)
            except OmnigentError:
                return None
        return _runner_owner_from_bound_sessions(conversation_store, runner_id)

    # WS tunnel endpoint for runners (RUNNER.md §2-3).
    app.include_router(
        create_runner_tunnel_router(
            tunnel_registry,
            allowed_tunnel_tokens=runner_tunnel_tokens,
            on_runner_disconnect=_on_runner_disconnect,
            on_runner_connect=_on_runner_connect,
            auth_provider=auth_provider,
            runner_exit_reports=runner_exit_reports,
            resolve_managed_runner_owner=_resolve_managed_runner_owner,
            admit_managed_runner=(
                sandbox_profiles.admit_runner_connection if sandbox_profiles is not None else None
            ),
            mint_managed_runner_token=(
                _mint_managed_runner_token if runner_account_store is not None else None
            ),
        ),
        prefix="/v1",
        tags=["runners"],
    )

    # Host tunnel + REST endpoints (DAEMON_API.md). Mounted only when a
    # host_store is configured: the routers call host_store on every
    # request, so mounting them with host_store=None would fail each
    # connection with an AttributeError swallowed by the tunnel's broad
    # except (a hidden failure). No host_store = host support is simply
    # not enabled (host connects get 404), rather than silently broken.
    if host_store is not None:
        from omnigent.server.routes.harness_startup import create_harness_startup_router
        from omnigent.server.routes.host_tunnel import create_host_tunnel_router
        from omnigent.server.routes.hosts import create_hosts_router
        from omnigent.server.routes.mcp_servers import create_mcp_servers_router
        from omnigent.server.routes.mcp_tools import create_mcp_tools_router
        from omnigent.server.routes.plugins import create_plugins_router
        from omnigent.server.routes.skill_content import create_skill_content_router
        from omnigent.server.routes.skills import create_skills_router

        async def _on_hosts_changed(_host_id: str, owner: str | None) -> None:
            announce_hosts_changed(owner)
            if factory_inputs is not None:
                factory_inputs.host_changed(app, _host_id)

        async def _on_host_connected(host_id: str, owner: str | None) -> None:
            await _on_hosts_changed(host_id, owner)
            connection = host_registry.get(host_id)
            if connection is not None and host_session_recoverer is not None:
                host_session_recoverer.schedule_retirement(connection)

        app.include_router(
            create_host_tunnel_router(
                host_registry,
                host_store,
                auth_provider=auth_provider,
                runner_exit_reports=runner_exit_reports,
                on_runner_exited=_on_runner_exited,
                on_session_recovery=(
                    host_session_recoverer.recover if host_session_recoverer is not None else None
                ),
                on_host_connect=_on_host_connected,
                on_host_disconnect=_on_hosts_changed,
                on_host_update=_on_hosts_changed,
                harness_install=app.state.harness_install,
                sandbox_config=sandbox_config,
                chrome_profile_setup=(
                    (chrome_browser_profile_setup or configured_profile_setup())
                    if resolved_feature_flags.enabled(Feature.CHROME_BROWSER)
                    else None
                ),
                chrome_browser_profile_setup_enabled=chrome_browser_profile_setup_enabled,
            ),
            prefix="/v1",
            tags=["hosts"],
        )
        app.include_router(
            create_hosts_router(
                host_registry,
                host_store,
                conversation_store,
                auth_provider=auth_provider,
                permission_store=permission_store,
                agent_store=agent_store,
                agent_cache=agent_cache,
                feature_flags=resolved_feature_flags,
                harness_install=app.state.harness_install,
            ),
            prefix="/v1",
            tags=["hosts"],
        )
        app.include_router(
            create_skills_router(
                host_registry,
                host_store,
                conversation_store,
                agent_store=agent_store,
                agent_cache=agent_cache,
                auth_provider=auth_provider,
                permission_store=permission_store,
            ),
            prefix="/v1",
            tags=["skills"],
        )
        app.include_router(
            create_harness_startup_router(host_registry, host_store, auth_provider=auth_provider),
            prefix="/v1",
            tags=["hosts"],
        )
        app.include_router(
            create_plugins_router(host_registry, host_store, auth_provider=auth_provider),
            prefix="/v1",
            tags=["hosts"],
        )
        app.include_router(
            create_skill_content_router(host_registry, host_store, auth_provider=auth_provider),
            prefix="/v1",
            tags=["hosts"],
        )
        app.include_router(
            create_mcp_tools_router(host_registry, host_store, auth_provider=auth_provider),
            prefix="/v1",
            tags=["hosts"],
        )
        app.include_router(
            create_mcp_servers_router(
                host_registry,
                host_store,
                auth_provider=auth_provider,
                mcp_disabled_servers=app_mcp_disabled_servers,
                feature_flags=resolved_feature_flags,
            ),
            prefix="/v1",
            tags=["hosts"],
        )
        # Host-facing credential vending: a sandbox fetches its owner's
        # per-provider credential over the launch-token-authenticated channel
        # instead of having it injected. One generic route serves every provider
        # that registered a credential_resolver (app.state set by the
        # connection-provider wiring above); it 404s for a provider not
        # configured on this server, so mounting it unconditionally is safe.
        #
        # Registered AFTER create_hosts_router on purpose: its ``{provider}`` path
        # param would otherwise shadow that router's literal
        # ``/hosts/{host_id}/credentials/detected`` (Starlette matches in
        # registration order with no literal-over-parameter priority).
        from omnigent.server.routes.host_credentials import create_host_credentials_router

        app.include_router(
            create_host_credentials_router(host_store),
            prefix="/v1",
            tags=["hosts"],
        )

    if mcp_registry is not None:
        from omnigent.server.routes.mcp_registry import create_mcp_registry_router

        app.include_router(
            create_mcp_registry_router(mcp_registry, auth_provider),
            prefix="/v1",
            tags=["mcp_registry"],
        )

    # Per-user connection routes (/v1/connections/{provider}/*): connect /
    # callback / status / disconnect. One registry entry per provider; each is
    # mounted only when configured (config + store present), so an unconfigured
    # provider's surface stays absent exactly like a build without the feature.
    for _provider in connection_providers():
        _cfg = getattr(app.state, f"{_provider.name}_config", None)
        _store = getattr(app.state, f"{_provider.name}_store", None)
        if _cfg is None or _store is None:
            continue
        app.include_router(
            _provider.router_factory(
                _cfg,
                _store,
                auth_provider=auth_provider,
                client=getattr(app.state, f"{_provider.name}_client", None),
            ),
            prefix="/v1",
            tags=["integrations"],
        )

    # Whether the built-in user directory is mounted below. ``GET /v1/info``
    # reports it, so the web app offers Members only where the page can load:
    # not in header mode, and not for a custom provider, which gets no /auth routes.
    app.state.user_directory_available = False

    # Mount the auth router that matches the active provider. OIDC and
    # accounts share the /auth prefix but expose different endpoints
    # under it (OIDC: /login, /callback, /logout, /cli-login, /cli-poll;
    # accounts: /login POST, /logout, /me, /invite, /register, /magic,
    # /magic/redeem, /users, /users/{id}/reset, /users/me/password).
    # Must be registered BEFORE the SPA static mount because the SPA's
    # HTML5-history fallback catches all unmatched extensionless paths.
    if auth_provider is not None and getattr(auth_provider, "login_url", None):
        from omnigent.server.auth import UnifiedAuthProvider

        # ``admin_list`` is built once near app creation (see above) so the
        # auth routes and ``/v1/me`` share one roster. Consulted on each login
        # to promote listed identities — the only admin path for OIDC, and an
        # additive convenience for accounts.
        # Login-issued refresh grants: both server-mintable providers
        # (accounts, oidc) get a grant store so `omnigent login` can hand
        # the CLI refresh material — without it, an unattended host dies
        # permanently at session-JWT expiry (default 8 h). The store also
        # backs the opt-in RFC 8628 device flow below.
        device_grant_store = None
        if (
            isinstance(auth_provider, UnifiedAuthProvider)
            and auth_provider._source in ("accounts", "oidc")
            and permission_store is not None
        ):
            from omnigent.server.device_grant_store import DeviceGrantStore

            device_grant_store = DeviceGrantStore(
                permission_store.storage_location, **schema_kwargs
            )
            auth_provider.set_grant_revocation_check(device_grant_store.is_revoked)

        if (
            isinstance(auth_provider, UnifiedAuthProvider)
            and auth_provider._source == "accounts"
            and account_store is not None
        ):
            from omnigent.server.auth import AccountAuthenticationMiddleware
            from omnigent.server.routes.accounts_auth import (
                create_accounts_auth_router,
            )

            # A deleted account's still-signed session JWTs must stop
            # authenticating; every request checks the generation and tombstone.
            auth_provider.set_account_check(account_store.accepts_generation)
            app.add_middleware(AccountAuthenticationMiddleware, auth_provider=auth_provider)
            app.include_router(
                create_accounts_auth_router(
                    auth_provider,
                    account_store,
                    admin_list,
                    permission_store,
                    device_grant_store,
                    scheduled_task_store,
                ),
                prefix="/auth",
                tags=["auth"],
            )
            app.state.user_directory_available = True
        elif isinstance(auth_provider, UnifiedAuthProvider):
            from omnigent.server.routes.auth import create_auth_router

            # OIDC invites are opt-in (OMNIGENT_OIDC_ALLOW_INVITES) and
            # need the token/invited-email store. Construct one on the
            # shared DB when enabled and the caller didn't pass one —
            # OIDC deploys don't otherwise wire an account store.
            oidc_account_store = account_store
            _oidc_cfg = getattr(auth_provider, "_oidc_config", None)
            if (
                oidc_account_store is None
                and _oidc_cfg is not None
                and getattr(_oidc_cfg, "allow_invites", False)
                and permission_store is not None
            ):
                from omnigent.server.accounts_store import SqlAlchemyAccountStore

                oidc_account_store = SqlAlchemyAccountStore(
                    permission_store.storage_location, **schema_kwargs
                )

            app.include_router(
                create_auth_router(
                    auth_provider,
                    permission_store,
                    admin_list,
                    oidc_account_store,
                    allowed_domains=frozenset(allowed_domains or ()) or None,
                    device_grant_store=device_grant_store,
                ),
                prefix="/auth",
                tags=["auth"],
            )
            app.state.user_directory_available = True
        else:
            _logger.debug(
                "Skipping built-in auth routes for custom provider %s",
                type(auth_provider).__name__,
            )

        # Client-credentials grant (RFC 6749 §4.4): a machine client mints a
        # delegated, path-scoped token with no browser in the loop. It is a
        # grant_type BRANCH of the one /oauth/token mounted below, never a
        # second router on that path — FastAPI resolves first-match-wins, so a
        # duplicate route would be shadowed with no warning. Opt-in and
        # default-off: the factory returns None unless a machine client is
        # configured and its principal passes the admin vetting.
        # See designs/CLIENT_CREDENTIALS.md.
        handle_client_credentials = None
        if isinstance(auth_provider, UnifiedAuthProvider) and auth_provider._source in (
            "oidc",
            "accounts",
        ):
            from omnigent.server.routes.client_credentials import (
                MachineClientConfig,
                create_client_credentials_handler,
            )

            if device_grant_store is None:
                # Both /oauth/token mounts below need the grant store, so there
                # is no endpoint to carry this branch. Parse the config anyway:
                # from_env raises on a malformed one, so an operator error still
                # surfaces at startup, and a machine client that cannot take
                # effect is reported rather than silently dropped. Decided here
                # rather than after building the handler, so the factory never
                # logs the grant as enabled when nothing can answer it.
                if MachineClientConfig.from_env() is not None:
                    _logger.warning(
                        "client-credentials: a machine client is configured, but no "
                        "device-grant store was built (this deploy has no permission "
                        "store), so /oauth/token is not mounted and the grant cannot "
                        "answer. Configure a permission store."
                    )
            else:
                handle_client_credentials = create_client_credentials_handler(
                    auth_provider, permission_store
                )

        # Device Authorization Grant (RFC 8628): opt-in, default-off via
        # OMNIGENT_DEVICE_GRANT_ENABLED. Supported in accounts and oidc
        # modes (both own a server-minted session cookie). Header mode has
        # no server-mintable identity and is excluded. See
        # designs/DEVICE_AUTH.md.
        from omnigent.server.auth import env_var_is_truthy

        _is_github_oidc = (
            isinstance(auth_provider, UnifiedAuthProvider)
            and auth_provider._source == "oidc"
            and auth_provider._oidc_config is not None
            and getattr(auth_provider._oidc_config, "provider_type", None) == "github"
        )
        if (
            env_var_is_truthy("OMNIGENT_DEVICE_GRANT_ENABLED", default=False)
            and isinstance(auth_provider, UnifiedAuthProvider)
            and auth_provider._source in ("accounts", "oidc")
            and not _is_github_oidc
            and device_grant_store is not None
        ):
            from omnigent.server.routes.device_auth import create_device_auth_router

            app.include_router(
                create_device_auth_router(
                    auth_provider,
                    device_grant_store,
                    handle_client_credentials=handle_client_credentials,
                ),
                tags=["oauth"],
            )
            _logger.info("device-grant: /oauth/* routes enabled")
            # Multi-user server with a PUBLIC device-authorize endpoint: without
            # the shared client secret, anyone who can reach the server can
            # initiate a device flow, so the only phishing defense is the
            # consent-page warning + short TTL. Warn loudly so an operator opts
            # into OMNIGENT_DEVICE_CLIENT_SECRET (which closes initiation to
            # unauthorized callers) rather than leaving it off unknowingly. See
            # designs/DEVICE_AUTH.md § "Device-code phishing".
            if not os.environ.get("OMNIGENT_DEVICE_CLIENT_SECRET", "").strip():
                _logger.warning(
                    "device-grant: OMNIGENT_DEVICE_CLIENT_SECRET is not set — the "
                    "/oauth/device/authorize endpoint is PUBLIC (any caller may "
                    "initiate a login flow). Set OMNIGENT_DEVICE_CLIENT_SECRET on "
                    "the server and its trusted client(s) to restrict initiation "
                    "to authorized clients. See designs/DEVICE_AUTH.md.",
                )
        elif isinstance(auth_provider, UnifiedAuthProvider) and device_grant_store is not None:
            # No device flow, but login-issued refresh grants still need
            # their token/revoke endpoints — in OIDC mode and in accounts
            # mode without the flag alike.
            if _is_github_oidc and env_var_is_truthy(
                "OMNIGENT_DEVICE_GRANT_ENABLED", default=False
            ):
                _logger.warning(
                    "device-grant: GitHub OAuth does not support prompt=login / "
                    "max_age, so the anti-phishing re-auth gate cannot be enforced. "
                    "Device-grant flow skipped for this deployment; only "
                    "/oauth/token + /oauth/revoke are mounted."
                )
            from omnigent.server.routes.device_auth import create_oauth_token_router

            app.include_router(
                create_oauth_token_router(
                    auth_provider,
                    device_grant_store,
                    handle_client_credentials=handle_client_credentials,
                ),
                tags=["oauth"],
            )
            _logger.info("login-grant: /oauth/token + /oauth/revoke enabled")

    # Mount the built web SPA at "/" if a build is present. The SPA is
    # built into ``omnigent/server/static/web-ui/`` by ``web/``'s Vite
    # build (see ``web/vite.config.ts`` ``build.outDir``). The mount stays
    # at the domain root regardless of `resolved_base_path` — a configured
    # base path is instead handled by rebasing the served HTML/asset refs
    # (see `_rewrite_web_ui_index`) and by `BasePathMiddleware` stripping the
    # prefix from incoming requests, which is what lets one server work
    # whether the fronting proxy forwards the prefix or strips it. The mount
    # is registered AFTER all API routers so router routes win on overlap.
    # Skipping the mount when no build is present keeps API-only
    # deployments working (and ``/`` 404s cleanly instead of exploding at
    # startup).
    #
    # `_SPAStaticFiles` adds an HTML5-history fallback: any path that
    # doesn't match a real file falls through to ``index.html``, which
    # lets client-side routes like ``/c/<conversation_id>`` survive a
    # browser refresh. Plain ``StaticFiles(html=True)`` only serves
    # ``index.html`` for the literal root and directory paths, so a
    # refresh on ``/c/abc`` would 404.
    # Extra routers injected by callers (e.g. test fixtures that
    # mount legacy routes) plus any debug routers loaded by dotted
    # module path from config. Registered BEFORE the SPA static-files
    # mount so FastAPI resolves them before the catch-all fallback.
    all_extra_routers = list(extra_routers or [])
    all_extra_routers.extend(_load_debug_routers(debug_router_modules))
    for router, prefix, tags in all_extra_routers:
        app.include_router(router, prefix=prefix, tags=[*tags])

    web_ui_dist = _WEB_UI_DIST
    web_ui_present = web_ui_dist.is_dir() and (web_ui_dist / "index.html").is_file()
    if web_ui_present:
        app.mount(
            "/",
            _RangeAwareGZipMiddleware(
                _SPAStaticFiles(directory=web_ui_dist, html=True, base_path=resolved_base_path),
                minimum_size=_WEB_UI_GZIP_MINIMUM_SIZE,
            ),
            name="web-ui",
        )
    else:
        # No SPA bundle (API-only build, or an install that skipped the web
        # UI). The "/" route isn't used for anything else, so just always serve
        # a short HTML explainer there with a 200 — no content negotiation. A
        # normal install bundles the UI and the static mount above owns "/", so
        # this only applies to API-only servers.

        @app.get("/", include_in_schema=False)
        async def root() -> FileResponse:
            """Serve the API-only landing page (no web UI bundle present)."""
            return FileResponse(_API_ONLY_LANDING_HTML, media_type="text/html")

    app.add_middleware(AccountAuthorityMiddleware, auth_provider=auth_provider)
    app.add_middleware(PublicSharingPolicyMiddleware, max_level=app.state.public_sharing_max_level)
    if app.state.factory is not None:
        app.add_middleware(ProjectSessionAccessMiddleware, access=app.state.factory)
    if resolved_base_path:
        # Added last → outermost ASGI layer, so the prefix is stripped before
        # routing and every other middleware sees canonical `/v1/...` paths.
        # Only wired when a base path is configured: a root deployment pays
        # no per-request cost.
        app.add_middleware(BasePathMiddleware, base_path=resolved_base_path)

    app.add_middleware(_RejectInternalPathsMiddleware, base_path=resolved_base_path)
    # Outermost: an agent browser request reaches no route or other middleware.
    app.add_middleware(_RejectAgentBrowserMiddleware, without_auth_provider=auth_provider is None)

    if plane != "all":
        from omnigent.planes.routes import (
            FACTORY_SETTINGS_ROUTE,
            PROJECT_SERVED_NOW,
            SHARED_ROUTES,
            iter_effective_routes,
            retain_routes,
            route_identity,
        )

        # The session plane forwards project-plane requests by matching them
        # against this inventory, so record it before this plane's own routes
        # are narrowed (the forwarder must keep matching dropped routes).
        app.state.project_served_routes = tuple(
            route
            for route in iter_effective_routes(app.routes)
            if route_identity(route) in PROJECT_SERVED_NOW
        )
        # Retain the existing endpoints and dependencies; only their ownership
        # changes. Route identity is used instead of path+method: fastapi 0.162
        # serves included routers through their original (unprefixed) routes, so
        # paths read at this level no longer carry the include prefix.
        if plane == "project":
            retain_routes(
                app.router.routes,
                lambda route: (
                    route_identity(route) in PROJECT_SERVED_NOW
                    or route_identity(route) in SHARED_ROUTES
                ),
            )
        else:
            retain_routes(
                app.router.routes,
                lambda route: route_identity(route) != FACTORY_SETTINGS_ROUTE,
            )
        # The direct route edits above bump no fastapi routes-version (and
        # pruning can even leave the nested version sums unchanged), so the
        # audit middleware's cached route views are invalidated explicitly.
        _bump_route_views_epoch(app)

    if plane == "session":

        async def project_plane_only() -> None:
            raise StarletteHTTPException(status_code=404, detail="Not Found")

        # Keep this ahead of PUT and the optional SPA fallback on the same path.
        app.router.routes.insert(
            0,
            APIRoute(
                "/v1/projects/{project_id}/factory",
                project_plane_only,
                methods=["GET"],
                include_in_schema=False,
            ),
        )
        # Another direct list edit the audit route cache must not miss.
        _bump_route_views_epoch(app)

    install_stream_event_schemas(app)
    register_component_models(app, SESSION_CREATE_BODY_MODELS)
    # The last route change in create_app (mounts included): the audit
    # middleware's route-view cache is valid from here on.
    _bump_route_views_epoch(app)
    return app


class _SPAStaticFiles(StaticFiles):
    """``StaticFiles`` with an SPA history fallback.

    React Router's client-side routes (e.g. ``/c/abc123``) need to
    survive a browser refresh — landing on them directly should return
    the SPA shell, which then boots and resolves the route on the
    client. Plain ``StaticFiles(html=True)`` only serves ``index.html``
    for the literal root and directory paths, so a refresh on
    ``/c/abc`` would 404.

    The fallback is gated by an API-prefix and extension check: unmatched
    ``/v1`` / ``/api`` / ``/auth`` / ``/health`` paths return a JSON 404,
    and a path with a file extension (``.js``, ``.css``, ``.png``,
    ``.woff2``, …) returns the static 404 verbatim. Other extensionless
    paths fall back to ``index.html``.

    The HTML shell is rebased for the deployment ``base_path`` once at
    startup (see :func:`_rewrite_web_ui_index`) and served from memory with
    a content ``etag`` so ``If-None-Match`` revalidation still yields ``304``.
    """

    def __init__(self, *args: Any, base_path: str = "", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._index_html: bytes | None = None
        self._index_html_gzip: bytes | None = None
        self._index_etag: str | None = None
        # Gzipped file bodies keyed by physical file (st_dev, st_ino), so
        # path spellings that resolve to one file (e.g. case variants on a
        # case-insensitive filesystem) share an entry, tagged with the
        # (mtime_ns, size) they were compressed from so an edited file is
        # recompressed. Bounded by the files in the build directory.
        self._gzip_cache: dict[tuple[int, int], tuple[int, int, bytes]] = {}
        self._gzip_inflight: dict[tuple[int, int, int, int], asyncio.Future[bytes]] = {}
        index_file = Path(self.directory) / "index.html"  # type: ignore[arg-type]
        if index_file.is_file():
            html = _rewrite_web_ui_index(index_file.read_text(encoding="utf-8"), base_path)
            self._index_html = html.encode("utf-8")
            self._index_etag = f'"{hashlib.sha256(self._index_html).hexdigest()}"'
            if len(self._index_html) >= _WEB_UI_GZIP_MINIMUM_SIZE:
                self._index_html_gzip = _gzip_web_ui_bytes(self._index_html)

    def _shell_response(self, scope: Scope) -> Response:
        """Serve the rebased HTML shell from memory, honoring ``If-None-Match``."""
        assert self._index_html is not None
        if_none_match = next(
            (v.decode("latin-1") for k, v in scope.get("headers", []) if k == b"if-none-match"),
            None,
        )
        if self._index_etag is not None and if_none_match == self._index_etag:
            return Response(status_code=304, headers={"etag": self._index_etag})
        headers = {"etag": self._index_etag} if self._index_etag else {}
        if self._index_html_gzip is not None and _accepts_gzip(scope) and not _has_range(scope):
            headers.update(_GZIP_HEADERS)
            return Response(self._index_html_gzip, media_type="text/html", headers=headers)
        return Response(self._index_html, media_type="text/html", headers=headers)

    async def _gzipped_file_response(self, response: Response, scope: Scope) -> Response:
        """
        Swap a full static-file response for its cached gzip encoding.

        Starlette's ``GZipMiddleware`` compresses the body on the event loop
        for every request, which for a cold page load of the bundled UI (a
        few hundred files) costs more loop time than serving it. Files are
        compressed once, in a worker thread, and the bytes are reused. The
        wrapping middleware passes a response that already carries
        ``Content-Encoding`` through untouched, and ranged requests are left
        to ``FileResponse`` unencoded.

        :param response: Response from ``StaticFiles.get_response``.
        :param scope: ASGI request scope.
        :returns: A gzip-encoded response, or ``response`` unchanged when it
            isn't a full ``GET`` of a large enough file from a client that
            accepts gzip.
        """
        stat_result = getattr(response, "stat_result", None)
        if (
            not isinstance(response, FileResponse)
            or stat_result is None
            or response.status_code != 200
            or scope.get("method") != "GET"
            or stat_result.st_size < _WEB_UI_GZIP_MINIMUM_SIZE
            or not _accepts_gzip(scope)
            or _has_range(scope)
        ):
            return response
        body = await self._gzip_file(str(response.path), stat_result)
        gzipped = Response(body, status_code=200)
        headers = MutableHeaders(
            raw=[(k, v) for k, v in response.raw_headers if k != b"content-length"]
        )
        headers.update(_GZIP_HEADERS)
        headers["content-length"] = str(len(body))
        gzipped.raw_headers = headers.raw
        return gzipped

    async def _gzip_file(self, path: str, stat_result: os.stat_result) -> bytes:
        """
        Return ``path``'s gzip bytes, compressing it in a worker thread once.

        Concurrent cold loads wait on a single compression per file instead
        of each compressing it.

        :param path: Absolute path of the file being served.
        :param stat_result: The file's ``stat``, which identifies the file
            and its version.
        :returns: The gzip-encoded file contents.
        """
        file_id = (stat_result.st_dev, stat_result.st_ino)
        mtime_ns, size = stat_result.st_mtime_ns, stat_result.st_size
        cached = self._gzip_cache.get(file_id)
        if cached is not None and cached[:2] == (mtime_ns, size):
            return cached[2]
        # Keyed by version too, so a request never awaits bytes compressed
        # from a different version of the file than the one it stat'ed.
        key = (*file_id, mtime_ns, size)
        task = self._gzip_inflight.get(key)
        if task is None:
            # A task of its own, so a cancelled request doesn't cancel the
            # compression other requests for the same file are waiting on.
            task = asyncio.ensure_future(asyncio.to_thread(_gzip_web_ui_file, path))
            self._gzip_inflight[key] = task

            def _finish(done: asyncio.Future[bytes]) -> None:
                self._gzip_inflight.pop(key, None)
                if not done.cancelled() and done.exception() is None:
                    self._gzip_cache[file_id] = (mtime_ns, size, done.result())

            task.add_done_callback(_finish)
        return await asyncio.shield(task)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # The mount is at "/" so it catches *every* unmatched path —
        # including WebSocket upgrades, which Starlette's StaticFiles
        # asserts against (raises ``AssertionError`` mid-handshake). A
        # WS request landing here means no router matched it (e.g. a
        # client targeting an endpoint that doesn't exist on this build
        # of the server). Reject cleanly with code 1011 instead of
        # crashing the ASGI worker.
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1011, "reason": "no such endpoint"})
            return
        await super().__call__(scope, receive, send)

    async def get_response(self, path: str, scope: Scope) -> Response:
        served_path = path
        # The HTML shell (root, directory, or SPA history fallback) is served
        # from the rebased in-memory copy rather than the file on disk, so
        # asset refs and the injected base-path global reflect `base_path`.
        if self._index_html is not None and path in ("", ".", "index.html"):
            return _apply_web_ui_cache_headers(self._shell_response(scope), "index.html")
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            # StaticFiles only serves GET/HEAD, so it answers every other
            # method with 405, which reads as "this endpoint exists, wrong
            # method" and sends a client pointed at the wrong base URL
            # hunting a server bug instead. Nothing reaching this catch-all
            # exists, and a non-GET is never an SPA navigation, so answer
            # 404 whatever the path looks like.
            if exc.status_code == 405 or (
                exc.status_code == 404 and _is_web_ui_api_fallback_path(path)
            ):
                return JSONResponse(
                    status_code=404,
                    content={
                        "error": {
                            "code": ErrorCode.NOT_FOUND,
                            "message": "Not found",
                        }
                    },
                )
            if exc.status_code == 404 and "." not in path.rsplit("/", 1)[-1]:
                served_path = "index.html"
                response = (
                    self._shell_response(scope)
                    if self._index_html is not None
                    else await super().get_response("index.html", scope)
                )
            else:
                raise
        response = await self._gzipped_file_response(response, scope)
        return _apply_web_ui_cache_headers(response, served_path)


def _is_web_ui_api_fallback_path(path: str) -> bool:
    """
    Return whether an unmatched static path belongs to the API namespace.

    The web UI is mounted at ``/`` and receives every unmatched request after
    the routers. Without this guard, an unknown API route such as
    ``/v1/sessions/x/codex_goal`` is served the SPA shell as ``200 text/html``,
    which makes browser clients fail with a JSON parse error instead of a
    route-level 404.

    :param path: Static mount-relative path, e.g. ``"v1/sessions/x"``.
    :returns: True for paths that should never fall back to ``index.html``.
    """
    first_segment = path.lstrip("/").split("/", 1)[0]
    return first_segment in _WEB_UI_API_FALLBACK_PREFIXES


_GZIP_HEADERS = {"content-encoding": "gzip", "vary": "Accept-Encoding"}


def _accepts_gzip(scope: Scope) -> bool:
    """Return whether the request accepts gzip, matching ``GZipMiddleware``'s check."""
    accept_encoding = next(
        (v for k, v in scope.get("headers", []) if k.lower() == b"accept-encoding"),
        b"",
    )
    return b"gzip" in accept_encoding


def _has_range(scope: Scope) -> bool:
    """Return whether the request carries a ``Range`` header, which is served unencoded."""
    return any(k.lower() == b"range" for k, _v in scope.get("headers", []))


def _gzip_web_ui_bytes(body: bytes) -> bytes:
    """Gzip a web UI body at the level ``GZipMiddleware`` uses."""
    return gzip.compress(body, compresslevel=9, mtime=0)


def _gzip_web_ui_file(path: str) -> bytes:
    """Read and gzip one web UI file; runs in a worker thread."""
    with open(path, "rb") as file:
        return _gzip_web_ui_bytes(file.read())


class _RangeAwareGZipMiddleware(GZipMiddleware):
    """
    Gzip middleware that leaves ranged static-file responses unencoded.

    HTTP range metadata is defined over the selected representation. If
    Starlette's generic gzip middleware compresses a ``206`` response,
    the ``Content-Range`` header still describes the unencoded file
    while the body bytes are gzip-encoded. The web UI only needs gzip
    for normal full-file static asset fetches, so requests carrying a
    ``Range`` header bypass compression entirely.

    :param app: Static-file ASGI app to wrap.
    :param minimum_size: Minimum response body size to compress, e.g.
        ``1024``.
    :param compresslevel: gzip compression level to pass through to
        Starlette.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """
        Compress ordinary static responses and pass range requests through.

        :param scope: ASGI request scope, e.g. type ``"http"``.
        :param receive: ASGI receive callable.
        :param send: ASGI send callable.
        :returns: None.
        """
        if scope["type"] == "http" and any(
            key.lower() == b"range" for key, _value in scope["headers"]
        ):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


@cache
def _web_ui_frame_ancestors_policy(raw: str) -> str | None:
    """
    Build the ``Content-Security-Policy`` value that limits who may frame the web UI.

    Cached per raw setting, so each dropped entry is warned about once.

    :param raw: Value of ``OMNIGENT_FRAME_ANCESTORS``, e.g. ``"https://embed.example.com"``.
    :returns: A ``frame-ancestors`` directive, or ``None`` when the setting
        contains ``*`` or ``off`` and no header should be sent.
    """
    tokens = raw.replace(",", " ").split()
    if any(token.lower() in _WEB_UI_FRAME_ANCESTORS_OFF for token in tokens):
        _logger.info("Web UI framing restriction is off (%s=%r)", _WEB_UI_FRAME_ANCESTORS_ENV, raw)
        return None
    sources = list(_WEB_UI_DEFAULT_FRAME_ANCESTORS)
    for token in tokens:
        quoted = token.startswith("'") and token.endswith("'") and len(token) > 1
        if (
            ";" in token
            or any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in token)
            or ("'" in token and not quoted)
        ):
            _logger.warning(
                "Ignoring %s entry %r: it is not a plain frame-ancestors source",
                _WEB_UI_FRAME_ANCESTORS_ENV,
                token,
            )
            continue
        if token not in sources:
            sources.append(token)
    policy = "frame-ancestors " + " ".join(sources)
    _logger.info("Web UI frame-ancestors policy: %s", policy)
    return policy


def _apply_web_ui_cache_headers(response: Response, path: str) -> Response:
    """
    Apply browser cache policy for the bundled web UI static mount.

    The SPA shell must be revalidated so a deployment can point clients
    at new chunk names, while Vite emits content-hashed files under
    ``assets/`` that are safe to cache immutably. Other static files
    get a modest cache lifetime because they may not be fingerprinted.
    HTML responses also get a ``frame-ancestors`` policy.

    :param response: Response produced by Starlette's static-file
        handler.
    :param path: Static mount-relative path that was served, e.g.
        ``"assets/index-AbCd1234.js"`` or ``"index.html"`` for an
        SPA history fallback.
    :returns: The same response with ``Cache-Control`` set, and on HTML
        responses a ``Content-Security-Policy`` framing policy.
    """
    content_type = response.headers.get("content-type")
    media_type = content_type.partition(";")[0].lower() if content_type is not None else None
    # A 304 revalidation has no Content-Type, so the path must also mark HTML.
    if (
        media_type == "text/html"
        or path.lower().endswith(".html")
        or path in {"", ".", "index.html"}
    ):
        policy = _web_ui_frame_ancestors_policy(os.environ.get(_WEB_UI_FRAME_ANCESTORS_ENV, ""))
        if policy is not None:
            response.headers["Content-Security-Policy"] = policy
    if path.startswith("assets/"):
        response.headers["Cache-Control"] = _WEB_UI_ASSET_CACHE_CONTROL
    elif path == "sw.js":
        # Keep this exemption even after the tombstone worker is deleted in
        # 0.11.0: a cached ``sw.js`` must never shadow a service worker served at
        # this path later, or the stale script would win for up to an hour.
        response.headers["Cache-Control"] = _WEB_UI_HTML_CACHE_CONTROL
    elif media_type == "text/html" or path in {"", ".", "index.html"}:
        response.headers["Cache-Control"] = _WEB_UI_HTML_CACHE_CONTROL
    else:
        response.headers["Cache-Control"] = _WEB_UI_STATIC_CACHE_CONTROL
    return response
