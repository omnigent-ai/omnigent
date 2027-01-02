"""Deployment-wide release feature management.

Release feature defaults can be overridden by comma-separated names in
``OMNIGENT_FEATURES``; prefix a name with ``-`` to disable it. Values are
returned as immutable snapshots. Application and registry instances may retain
one, while launch-time gates resolve a fresh snapshot for each launch.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType

_logger = logging.getLogger(__name__)

FEATURES_ENV_VAR = "OMNIGENT_FEATURES"
_REMOVED_HARNESS_INSTALL_ENV_VAR = "OMNIGENT_HARNESS_INSTALL_ENABLED"
# Retired features; leftover names or ``-name`` kill switches are ignored with a warning.
# ``gadgets`` was renamed to ``spaces``; the old name never enables anything. Panes always have
# sharp corners, so ``floating_panes`` no longer does anything. Daytona v2 images never go
# inactive, so ``daytona_snapshot_reactivation`` has nothing left to reactivate.
_RETIRED_FEATURES = frozenset(
    {
        "custom_agents_settings_ui",
        "daytona_snapshot_reactivation",
        "floating_panes",
        "gadgets",
        "sidebar_saved_views",
    }
)


class Feature(StrEnum):
    """Canonical release-feature keys accepted by ``OMNIGENT_FEATURES``."""

    SANDBOX_PROFILES = "sandbox_profiles"
    SESSION_ORCHESTRATION = "session_orchestration"
    CHILD_QUESTIONS_TO_PARENT = "child_questions_to_parent"
    SCRIPTED_SESSIONS = "scripted_sessions"
    SIBLING_SESSIONS = "sibling_sessions"
    SIBLING_ROOM_PRECHECK = "sibling_room_precheck"
    PEER_SESSION_MESSAGING = "peer_session_messaging"
    CODEX_PLAN_AT_LAUNCH = "codex_plan_at_launch"
    USAGE_PAGE = "usage_page"
    HARNESS_INSTALL = "harness_install"
    MCP_DISABLED_SERVERS = "mcp_disabled_servers"
    MCP_DISABLED_SERVERS_CLAUDE = "mcp_disabled_servers_claude"
    MCP_DISABLED_SERVERS_CODEX = "mcp_disabled_servers_codex"
    CANVAS = "canvas"
    IMPORT_REVIEW = "import_review"
    SIDEBAR_GROUPING_UI = "sidebar_grouping_ui"
    CLAUDE_OSC_STATUS = "claude_osc_status"
    CLAUDE_EMPTY_STDIN_SHELL = "claude_empty_stdin_shell"
    WORKSPACE_CONTENT_SEARCH = "workspace_content_search"
    GRID_SESSIONS_DISPLAY_UI = "grid_sessions_display_ui"
    AUTOMATIONS = "automations"
    AUTOMATIONS_V2 = "automations_v2"
    SESSION_TRIGGERS = "session_triggers"
    ONE_TIME_AUTOMATIONS = "one_time_automations"
    AUTOMATION_RETRIES = "automation_retries"
    AUTOMATION_DEFERRED_STARTS = "automation_deferred_starts"
    AUTOMATION_OVERLAP_MODE = "automation_overlap_mode"
    AUTOMATION_OVERLAP_QUEUE = "automation_overlap_queue"
    AUTOMATION_POLICIES = "automation_policies"
    AUTOMATION_RUN_HISTORY_CHART = "automation_run_history_chart"
    AUTOMATION_RANDOM_MINUTE = "automation_random_minute"
    AUTOMATION_FAILURE_BACKOFF = "automation_failure_backoff"
    SESSION_TIMERS = "session_timers"
    TIMER_WAKE_FAILURE_PAUSE = "timer_wake_failure_pause"
    TIMER_IDENTITY_RETRIES = "timer_identity_retries"
    TIMER_HOST_RETRIES = "timer_host_retries"
    SESSION_LOOPS = "session_loops"
    SPLITTABLE_TERMINAL_VIEW_UI = "splittable_terminal_view_ui"
    SIDEBAR_WINDOWED_ROWS = "sidebar_windowed_rows"
    SIDEBAR_OWNER_FILTER_ALL_DEFAULT = "sidebar_owner_filter_all_default"
    CHAT_COMPOSER_CODEMIRROR = "chat_composer_codemirror"
    WORKFLOWS = "workflows"
    SESSION_OVERVIEW = "session_overview"
    SIDE_CHAT_ANCHORS = "side_chat_anchors"
    PROJECT_KANBAN = "project_kanban"
    VEGA_LITE_CHARTS = "vega_lite_charts"
    PROJECT_REPOSITORY_CREATION = "project_repository_creation"
    WORKSPACE_DIRECT_ACCESS = "workspace_direct_access"
    WORKSPACE_API_SERVER_ACCESS = "workspace_api_server_access"
    PROACTIVE_AGENT = "proactive_agent"
    MAIN_SESSION = "main_session"
    USER_INBOX = "user_inbox"
    PI_CLAUDE_PLUGINS = "pi_claude_plugins"
    MEMORY = "memory"
    ISOLATE_HOST_TOOL_PROCESSES = "isolate_host_tool_processes"
    OWNER_ONLY_EXECUTABLE_CONFIG_WRITES = "owner_only_executable_config_writes"
    QUICK_PICK_PALETTE = "quick_pick_palette"
    FLOATING_COMPOSER = "floating_composer"
    WORKSPACE_SIDEBAR_V2 = "workspace_sidebar_v2"
    CHROME_BROWSER = "chrome_browser"
    CHROME_BROWSER_AGENT_TOOLS = "chrome_browser_agent_tools"
    SPACES = "spaces"
    SPACE_SHARING = "space_sharing"
    SPACE_OWNER_CACHE = "space_owner_cache"
    SPACE_OPERATION_HISTORY = "space_operation_history"
    SHARED_SESSION_UPDATES_SOCKET = "shared_session_updates_socket"
    REDUCED_UI_POLLING = "reduced_ui_polling"
    PULL_REQUESTS_V2 = "pull_requests_v2"
    PULL_REQUEST_OPEN_IN_OMNIGENT = "pull_request_open_in_omnigent"
    PULL_REQUEST_METADATA_SDK = "pull_request_metadata_sdk"
    FACTORY = "factory"
    FACTORY_DIGEST_WRITES = "factory_digest_writes"
    FACTORY_AGENT_ROLE_MENTIONS = "factory_agent_role_mentions"
    FACTORY_UNDELIVERED_NOTICES = "factory_undelivered_notices"
    FACTORY_OUTBOX_ELECTION = "factory_outbox_election"
    FACTORY_FORWARDED_TURN_CAPS = "factory_forwarded_turn_caps"
    FACTORY_TICKET_ACTIVITY_FORWARD = "factory_ticket_activity_forward"
    FACTORY_OWNER_HANDOFFS = "factory_owner_handoffs"
    FACTORY_HOME_IDEAS = "factory_home_ideas"
    TERMINAL_THEME_COLORS = "terminal_theme_colors"
    TERMINAL_FILE_UPLOAD = "terminal_file_upload"
    WORKING_COPY_SNAPSHOT = "working_copy_snapshot"
    COMPARISON_PATCH_DIFFS = "comparison_patch_diffs"
    GITHUB_READ_BUDGET = "github_read_budget"
    GITHUB_ETAG_READS = "github_etag_reads"
    HOST_SAVED_INPUT_SCAN = "host_saved_input_scan"
    SERVING_CAPACITY = "serving_capacity"
    SAVED_MESSAGE_DELIVERY = "saved_message_delivery"
    TRANSIENT_ERROR_RETRIES = "transient_error_retries"
    SCHEDULED_RUN_SANDBOX_CLEANUP = "scheduled_run_sandbox_cleanup"
    INBOX_SUBAGENT_READ_ONLY = "inbox_subagent_read_only"
    IMPORT_PROGRESS = "import_progress"
    IMPORT_CONCURRENT_SAVES = "import_concurrent_saves"
    IMPORT_SKIP_KNOWN = "import_skip_known"
    KMS_ENVELOPE_WRITES = "kms_envelope_writes"
    BOUNDED_STORE_READS = "bounded_store_reads"
    BOUNDED_STORE_READS_P1 = "bounded_store_reads_p1"
    BOUNDED_STORE_READS_P2 = "bounded_store_reads_p2"
    COMMENT_SHARING = "comment_sharing"
    TERMINAL_REWIND_CONTINUATION = "terminal_rewind_continuation"
    MANAGED_RESUME_SINGLE_FLIGHT = "managed_resume_single_flight"
    ROTATION_MOVES_SCHEDULED_TASKS = "rotation_moves_scheduled_tasks"
    WORKER_TASK_CHAIN_REVIEW = "worker_task_chain_review"
    DEFAULT_SYSTEM_PROMPT = "default_system_prompt"


class FeatureIntent(StrEnum):
    """What a deployment asked for one feature in ``OMNIGENT_FEATURES``."""

    AUTOMATIC = "automatic"
    ON = "on"
    OFF = "off"


@dataclass(frozen=True)
class FeatureDefinition:
    """Lifecycle metadata for one temporary release feature."""

    feature: Feature
    description: str
    owner: str
    review_by_release: str
    frontend_visible: bool = True
    default_enabled: bool = False
    # On Automatic the feature takes this feature's resolved value instead of its own default.
    follows: Feature | None = None


FEATURE_DEFINITIONS: tuple[FeatureDefinition, ...] = (
    FeatureDefinition(
        feature=Feature.ISOLATE_HOST_TOOL_PROCESSES,
        description=(
            "Start stdio MCP servers and uv-launched local Python tools for sandboxed agents "
            "outside the agent-writable workspace, in a runner-private directory with no "
            "workspace project or config discovery; a server may declare a cwd outside the "
            "workspace; the runner must enable it"
        ),
        owner="runner",
        review_by_release="0.27.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.CHILD_QUESTIONS_TO_PARENT,
        description="Offer informational child questions to their parent agent for 60 seconds",
        owner="server",
        review_by_release="0.34.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.KMS_ENVELOPE_WRITES,
        description="Store credentials over 4096 serialized bytes with a KMS data key",
        owner="server",
        review_by_release="0.32.0",
        frontend_visible=False,
        default_enabled=False,
    ),
    FeatureDefinition(
        feature=Feature.HOST_SAVED_INPUT_SCAN,
        description=(
            "Turning this off pauses saved-input delivery through the host path, "
            "including newly saved inputs, until it is turned back on"
        ),
        owner="server",
        review_by_release="0.32.0",
        frontend_visible=False,
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.SERVING_CAPACITY,
        description=(
            "Share identical in-flight polling reads and let automations wait "
            "for a reconnecting host"
        ),
        owner="server",
        review_by_release="0.32.0",
        frontend_visible=False,
        default_enabled=False,
    ),
    FeatureDefinition(
        feature=Feature.SAVED_MESSAGE_DELIVERY,
        description=(
            "Use the newer saved-message delivery: bounded recovery, receipts, retries "
            "and session-status handling"
        ),
        owner="server",
        review_by_release="0.32.0",
        frontend_visible=False,
        default_enabled=False,
    ),
    FeatureDefinition(
        feature=Feature.CODEX_PLAN_AT_LAUNCH,
        description="Start Codex in Plan mode with host compatibility checks",
        owner="server",
        review_by_release="0.22.0",
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.SANDBOX_PROFILES,
        description="Sandbox profile discovery, configuration and launch selection",
        owner="server",
        review_by_release="0.22.0",
    ),
    FeatureDefinition(
        feature=Feature.SESSION_ORCHESTRATION,
        description="Private-owner session messaging and independent worker creation",
        owner="server",
        review_by_release="0.22.0",
        # The Automations page offers trigger templates only when managers can
        # start workers.
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.SCRIPTED_SESSIONS,
        description="Explicit host placement and PR linking for scripted sessions",
        owner="server",
        review_by_release="0.24.0",
        frontend_visible=False,
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.SIBLING_SESSIONS,
        description="Create nested agents on shared or separate compute",
        owner="server",
        review_by_release="0.24.0",
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.SIBLING_ROOM_PRECHECK,
        description=(
            "Refuse a create into a full session family before storing the session, with "
            "the error the family join gives"
        ),
        owner="server",
        review_by_release="0.32.0",
        frontend_visible=False,
        follows=Feature.SERVING_CAPACITY,
    ),
    FeatureDefinition(
        feature=Feature.PEER_SESSION_MESSAGING,
        description=(
            "sys_session_message to non-child sessions; both the server and the runner "
            "must leave it enabled"
        ),
        owner="server",
        review_by_release="0.24.0",
        frontend_visible=False,
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.AUTOMATIONS,
        description="Automations across the API, UI, agent tools and background schedulers",
        owner="server",
        review_by_release="0.27.0",
        frontend_visible=False,
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.AUTOMATIONS_V2,
        description=(
            "Automation improvements across scheduling, run management, execution targets and UI"
        ),
        owner="server",
        review_by_release="0.20.0",
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.ONE_TIME_AUTOMATIONS,
        description=(
            "Create one-time (COUNT=1) automations, including sys_reminder_set reminders. "
            "Every database scheduler sharing the database must already accept them; "
            "an older one pauses them as invalid"
        ),
        owner="server",
        review_by_release="0.24.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.AUTOMATION_RETRIES,
        description=(
            "Save max_retries above 0 on automations, so a run whose startup failed before "
            "its prompt was sent starts again, and give a new automation that leaves it "
            "out a default above 0, unless it is a trigger or a reminder. Enable it only "
            "once every database scheduler sharing the database runs a release with "
            "retries; an older one starts a waiting retry even once the next occurrence "
            "is due. Turning it off stops new retry settings, not saved ones"
        ),
        owner="server",
        review_by_release="0.27.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.AUTOMATION_DEFERRED_STARTS,
        description=(
            "Defer an automation run whose runner a rate limit kept from connecting while "
            "its host reported it alive: it starts again after a growing, jittered wait, "
            "for up to 30 minutes, with or without retries. Safe beside older database "
            "schedulers: one that claims a deferred run cancels it past max_retries or "
            "starts it at once, as it does any retry, and never runs it twice"
        ),
        owner="server",
        review_by_release="0.32.0",
        frontend_visible=False,
        follows=Feature.SERVING_CAPACITY,
    ),
    FeatureDefinition(
        feature=Feature.AUTOMATION_FAILURE_BACKOFF,
        description=(
            "Put off an automation's next run, by up to 4 hours, once three scheduled runs in "
            "a row fail to start, and pause it after five over at least an hour when only a "
            "person can clear the cause, such as an archived session or a missing host. Off, "
            "every run keeps its usual time"
        ),
        owner="server",
        review_by_release="0.34.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.AUTOMATION_OVERLAP_MODE,
        description=(
            "Save an overlap_mode other than allow on automations, so a scheduled run is "
            "skipped while the previous one is still going. Enable it only once every "
            "database scheduler sharing the database runs a release with overlap modes; "
            "an older one starts every occurrence. Turning it off stops new settings, not "
            "saved ones"
        ),
        owner="server",
        review_by_release="0.27.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.AUTOMATION_OVERLAP_QUEUE,
        description=(
            "Save the queue overlap_mode on automations, so a scheduled run waits for the "
            "previous one and then starts. Needs automation_overlap_mode. Enable it only "
            "once every database scheduler sharing the database runs a release with "
            "queuing; an older one starts a queued run at once. Turning it off stops new "
            "settings, not saved ones"
        ),
        owner="server",
        review_by_release="0.27.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.AUTOMATION_POLICIES,
        description=(
            "Save policies on automations, which every session a run starts is given "
            "before its prompt is sent. Servers that have it are safe in any on/off mix: "
            "off, they do no policy reads or writes at run start or launch, an automation "
            "that has policies "
            "fails its runs, and its sessions cannot launch others, until it is back on "
            "or the policies are removed. A process from before it starts those sessions "
            "without the policies, so turn it on once a rolling upgrade has replaced "
            "every older process"
        ),
        owner="server",
        review_by_release="0.33.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.AUTOMATION_RUN_HISTORY_CHART,
        description=(
            "Chart of an automation's runs per day by outcome, with its success rate, "
            "above the run list on the automation's page"
        ),
        owner="web",
        review_by_release="0.27.0",
    ),
    FeatureDefinition(
        feature=Feature.AUTOMATION_RANDOM_MINUTE,
        description=(
            "A new automation's default schedule runs at a random minute past 9:00, drawn "
            "once per draft, so automations left at the default don't all start at once; "
            "off, it runs at 9:00"
        ),
        owner="web",
        review_by_release="0.34.0",
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.SESSION_LOOPS,
        description="Create repeating composer prompts after all schedulers support loop timers",
        owner="server",
        review_by_release="0.26.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.SESSION_TIMERS,
        description=(
            "Save sys_timer_set timers on the server as scheduled tasks of kind 3. Enable it "
            "only once every server sharing the database runs a release that reads them; an "
            "older one fails to decode the rows. Turning it off stops new timers, not "
            "existing ones"
        ),
        owner="server",
        review_by_release="0.26.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.TIMER_WAKE_FAILURE_PAUSE,
        description=(
            "Pause a repeating timer once five of its wakes in a row, spanning at least an "
            "hour, reach no runner, and record why on its run. Off, it keeps firing and "
            "failing. Turn it on once every server sharing the database has it: an older one "
            "doesn't clear the count after a delivered wake"
        ),
        owner="server",
        review_by_release="0.34.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.TIMER_IDENTITY_RETRIES,
        description=(
            "Fire a one-time timer again after a jittered, growing wait, for up to 30 minutes "
            "after it was due, when the database scheduler couldn't act as its owner for a "
            "reason other than revocation. Off, such a firing fails as before. Safe beside "
            "older database schedulers: one fires a waiting retry as it does any due timer"
        ),
        owner="server",
        review_by_release="0.34.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.TIMER_HOST_RETRIES,
        description=(
            "Fire a timer again after a jittered, growing wait when its wake was refused, "
            "before anything was sent, because the session's host is connected to another "
            "replica: for up to 30 minutes after it was due, and for a repeating timer only "
            "before its next firing. Off, such a firing fails as before. Safe beside older "
            "database schedulers: one fires a waiting retry as it does any due timer"
        ),
        owner="server",
        # On by default; remove the flag and its off path in 0.34.0.
        review_by_release="0.34.0",
        default_enabled=True,
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.SESSION_TRIGGERS,
        description=(
            "Automations that run on Omnigent session and project events; needs "
            "automations_v2. Turn it on only once every server on the database runs a "
            "release with it, and off, with the event automations paused, before a rollback"
        ),
        owner="server",
        review_by_release="0.26.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.GRID_SESSIONS_DISPLAY_UI,
        description="Local session grids with up to four live conversations",
        owner="web",
        # On by default; remove the flag and its off path in 0.25.0.
        review_by_release="0.25.0",
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.SPLITTABLE_TERMINAL_VIEW_UI,
        description="Split the main terminal view into several shell panes",
        owner="web",
        review_by_release="0.22.0",
    ),
    FeatureDefinition(
        feature=Feature.MEMORY,
        description="Long-term memory: the memory_* tools and the /v1/memory routes",
        owner="server",
        review_by_release="0.24.0",
        frontend_visible=False,
        default_enabled=False,
    ),
    FeatureDefinition(
        feature=Feature.OWNER_ONLY_EXECUTABLE_CONFIG_WRITES,
        description=(
            "Require OWNER to write, edit or delete harness configuration (.claude, .mcp.json, "
            ".codex, .git, ...) inside a session workspace through the file API; collaborators "
            "keep EDIT for every other path"
        ),
        owner="server",
        review_by_release="0.27.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.USAGE_PAGE,
        description="Web Usage page with cost timeline and breakdowns",
        owner="web",
        review_by_release="0.11.0",
    ),
    FeatureDefinition(
        feature=Feature.HARNESS_INSTALL,
        description="Install and configure missing harnesses from the web UI",
        owner="onboarding",
        review_by_release="0.11.0",
    ),
    FeatureDefinition(
        feature=Feature.MCP_DISABLED_SERVERS,
        frontend_visible=False,
        description="Per-harness MCP enablement in Omnigent sessions",
        owner="server",
        review_by_release="0.24.0",
    ),
    FeatureDefinition(
        feature=Feature.MCP_DISABLED_SERVERS_CLAUDE,
        frontend_visible=False,
        description="Claude MCP enablement at launch",
        owner="server",
        review_by_release="0.24.0",
    ),
    FeatureDefinition(
        feature=Feature.MCP_DISABLED_SERVERS_CODEX,
        frontend_visible=False,
        description="Codex MCP enablement at launch",
        owner="server",
        review_by_release="0.24.0",
    ),
    FeatureDefinition(
        feature=Feature.CANVAS,
        description="Web Canvas page: sessions as draggable cards grouped by project",
        owner="web",
        review_by_release="0.15.0",
    ),
    FeatureDefinition(
        feature=Feature.IMPORT_REVIEW,
        description="Auto-opening import review modal for a newly connected host's context",
        owner="onboarding",
        review_by_release="0.18.0",
    ),
    FeatureDefinition(
        feature=Feature.SIDEBAR_GROUPING_UI,
        description="Sidebar grouping, ordering and row metadata options, Shared section",
        owner="web",
        # On by default; remove the flag and its off path in 0.23.0.
        review_by_release="0.23.0",
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.CLAUDE_OSC_STATUS,
        description="Claude-native working status from OSC 7501 terminal reports",
        owner="runner",
        review_by_release="0.20.0",
        frontend_visible=False,
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.CLAUDE_EMPTY_STDIN_SHELL,
        description=(
            "Run Claude's Bash commands through a packaged wrapper with empty stdin, "
            "so a command that reads input ends at once"
        ),
        owner="runner",
        review_by_release="0.33.0",
        frontend_visible=False,
        default_enabled=False,
    ),
    FeatureDefinition(
        feature=Feature.WORKSPACE_CONTENT_SEARCH,
        description="Search workspace file contents through the session runner",
        owner="web",
        # On by default; remove the flag and its off path in 0.25.0.
        review_by_release="0.25.0",
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.SIDEBAR_WINDOWED_ROWS,
        description="Mount only the sidebar session rows near the viewport",
        owner="web",
        # On by default; remove the flag and its off path in 0.29.0.
        review_by_release="0.29.0",
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.SIDEBAR_OWNER_FILTER_ALL_DEFAULT,
        description="Default the sidebar owner filter to All when no choice is saved",
        owner="web",
        review_by_release="0.33.0",
    ),
    FeatureDefinition(
        feature=Feature.CHAT_COMPOSER_CODEMIRROR,
        description="Write chat messages in a CodeMirror editor instead of the plain text box",
        owner="web",
        review_by_release="0.25.0",
    ),
    FeatureDefinition(
        feature=Feature.WORKFLOWS,
        description="Workflows and session journals across the API, UI and agent tools",
        owner="server",
        review_by_release="0.25.0",
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.SESSION_OVERVIEW,
        description="Session cost sidebar beside chat, toggled from a header cost chip",
        owner="web",
        review_by_release="0.25.0",
    ),
    FeatureDefinition(
        feature=Feature.SIDE_CHAT_ANCHORS,
        description="Side chat from here on responses and a link under each to its side chats",
        owner="web",
        review_by_release="0.29.0",
    ),
    FeatureDefinition(
        feature=Feature.PROJECT_KANBAN,
        description="Project home page opened from a project row: composer above a sessions board",
        owner="web",
        review_by_release="0.27.0",
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.VEGA_LITE_CHARTS,
        description="Draw Vega-Lite specs from agents as interactive charts in chat and files",
        owner="web",
        review_by_release="0.27.0",
    ),
    FeatureDefinition(
        feature=Feature.PROJECT_REPOSITORY_CREATION,
        description="New project repository linking: clone on a host or save for sandboxes",
        owner="web",
        review_by_release="0.25.0",
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.WORKSPACE_DIRECT_ACCESS,
        description=(
            "Owners read a session's workspace straight from its host's socket, "
            "with a short-lived token this server issues"
        ),
        owner="server",
        review_by_release="0.27.0",
        frontend_visible=True,
    ),
    FeatureDefinition(
        feature=Feature.WORKSPACE_API_SERVER_ACCESS,
        description="Serve the workspace API through the server, answered by the session's host",
        owner="server",
        review_by_release="0.27.0",
        frontend_visible=True,
    ),
    FeatureDefinition(
        feature=Feature.PROACTIVE_AGENT,
        description="The proactive agent (Omni Advisor), which posts suggestions to the Inbox",
        owner="server",
        review_by_release="0.25.0",
        # Clients probe proactive_agent_available in GET /v1/info; the settings
        # decide whether it is enabled. It needs user_inbox to post.
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.MAIN_SESSION,
        description="A Main session per user, pinned in the sidebar and created from a setup page",
        owner="server",
        review_by_release="0.30.0",
        # GET /v1/info reports the deployment's gate under this name.
        frontend_visible=True,
    ),
    FeatureDefinition(
        feature=Feature.USER_INBOX,
        description="Agents post items to their owner's Inbox",
        owner="server",
        review_by_release="0.26.0",
        # Clients probe inbox_items_available in GET /v1/info.
        frontend_visible=False,
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.PI_CLAUDE_PLUGINS,
        description="Expose enabled Claude Code plugins to managed Pi sessions",
        owner="runner",
        review_by_release="0.24.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.SPACES,
        description="Spaces: agent-built web apps beside sessions, their routes and agent tools",
        owner="server",
        review_by_release="0.27.0",
    ),
    FeatureDefinition(
        feature=Feature.SPACE_OWNER_CACHE,
        description=(
            "Owner-side space cache: the process that owns a space serves its data from memory, "
            "requests carry a space routing key, and a non-owner refuses with wrong_replica. "
            'Off keeps every space request on the uncached path. Read "Before enabling" in '
            "omnigent/spaces/ownership.py first"
        ),
        owner="server",
        review_by_release="0.27.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.SPACE_OPERATION_HISTORY,
        description=(
            "Each new Space document revision lists the operations of the revisions before it, "
            "so a write checks for a retry from the newest revision alone. Turn on only once "
            "every server reads that list"
        ),
        owner="server",
        review_by_release="0.36.0",
        frontend_visible=False,
        default_enabled=False,
    ),
    FeatureDefinition(
        feature=Feature.SPACE_SHARING,
        description=(
            "Sharing spaces and their templates with people and groups. Off refuses new grants "
            "and hides template links; existing grants, listing and revoking still work"
        ),
        owner="server",
        review_by_release="0.33.0",
        frontend_visible=False,
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.QUICK_PICK_PALETTE,
        description="Run the ⌘K command palette on the fuzzy-matching QuickPick list",
        owner="web",
        review_by_release="0.24.0",
    ),
    FeatureDefinition(
        feature=Feature.FACTORY_HOME_IDEAS,
        description="Show Agent Factory starter cards on the New session homepage",
        owner="web",
        review_by_release="0.29.0",
    ),
    FeatureDefinition(
        feature=Feature.FLOATING_COMPOSER,
        description="The desktop app's floating New Agent panel, opened with Shift+Cmd+Space",
        owner="web",
        review_by_release="0.27.0",
    ),
    FeatureDefinition(
        feature=Feature.WORKSPACE_SIDEBAR_V2,
        description="Show the workspace sidebar as tabs: Files, Changes and pull request pages",
        owner="web",
        review_by_release="0.26.0",
    ),
    # Sessions created while chrome_browser is on are stamped, and only they can use Mac
    # Chrome. Others' input to a stamped tree is marked whether or not the flag is on, so it
    # can be turned off and on again; sessions from before it was on use the embedded browser.
    # The tracked stamp is a .v2 label key, so stamps forged under the first key, which older
    # servers let clients write, don't count; only the mixed-fleet rollout window remains.
    FeatureDefinition(
        feature=Feature.CHROME_BROWSER,
        description="Show a Chrome running on the session's host live in the workspace",
        owner="server",
        review_by_release="0.28.0",
    ),
    FeatureDefinition(
        feature=Feature.CHROME_BROWSER_AGENT_TOOLS,
        description=(
            "With chrome_browser on, agents' browser tools drive the session host's own "
            "Chrome instead of the desktop app's embedded browser"
        ),
        owner="server",
        review_by_release="0.30.0",
    ),
    FeatureDefinition(
        feature=Feature.REDUCED_UI_POLLING,
        description="Pause hidden-tab polls and slow healthy sidebar polling during live updates",
        owner="web",
        review_by_release="0.32.0",
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.SHARED_SESSION_UPDATES_SOCKET,
        description="Share one session-updates WebSocket between a browser's tabs",
        owner="web",
        review_by_release="0.28.0",
    ),
    FeatureDefinition(
        feature=Feature.PULL_REQUESTS_V2,
        description="Show pull requests on the new page and list in the tabs sidebar",
        owner="web",
        review_by_release="0.29.0",
    ),
    FeatureDefinition(
        feature=Feature.PULL_REQUEST_OPEN_IN_OMNIGENT,
        description="Open a pull request link in the chat's workspace sidebar on a plain click",
        owner="web",
        review_by_release="0.29.0",
        follows=Feature.PULL_REQUESTS_V2,
    ),
    FeatureDefinition(
        feature=Feature.PULL_REQUEST_METADATA_SDK,
        description=(
            "Keep pull request list fields in one catalog per browser, revalidated with "
            "GitHub's ETags through hosts that support it"
        ),
        owner="web",
        review_by_release="0.36.0",
    ),
    FeatureDefinition(
        feature=Feature.FACTORY_DIGEST_WRITES,
        description=(
            "Reserve ticket digests by default when Factory is enabled. Opt out while any "
            "reader sharing the database predates the compatible reader floor"
        ),
        owner="server",
        review_by_release="0.30.0",
        frontend_visible=False,
        follows=Feature.FACTORY,
    ),
    FeatureDefinition(
        feature=Feature.FACTORY_AGENT_ROLE_MENTIONS,
        description="Relay ticket comments from agents to the project roles they mention",
        owner="server",
        review_by_release="0.30.0",
        frontend_visible=False,
        follows=Feature.FACTORY,
    ),
    FeatureDefinition(
        feature=Feature.FACTORY_UNDELIVERED_NOTICES,
        description="Show confirmed missed role notifications on tickets and in router digests",
        owner="server",
        review_by_release="0.30.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.FACTORY_OUTBOX_ELECTION,
        description="Elect a timed notification scanner where replicas can save remote turns",
        owner="server",
        review_by_release="0.30.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.FACTORY_OWNER_HANDOFFS,
        description=(
            "Allow ticket ownership handoffs only after every writer sharing the database "
            "preserves independent owners; retain that writer floor during rollback"
        ),
        owner="server",
        review_by_release="0.30.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.FACTORY_FORWARDED_TURN_CAPS,
        description=(
            "Cap Slack-forwarded Factory turns at Editor until their own end events. "
            "Read for the whole deployment, with no user"
        ),
        owner="server",
        review_by_release="0.30.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.FACTORY_TICKET_ACTIVITY_FORWARD,
        description=(
            "Forward local ticket activity hints to the other servers that hold open board "
            "sockets, so their sockets update without a rescan"
        ),
        owner="server",
        review_by_release="0.30.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.FACTORY,
        description="Factory projects (beta): ticket boards, sharing and the project Lead",
        owner="server",
        review_by_release="0.30.0",
    ),
    FeatureDefinition(
        feature=Feature.TERMINAL_THEME_COLORS,
        description="Color terminal panes from the active theme, including custom themes",
        owner="web",
        review_by_release="0.30.0",
    ),
    FeatureDefinition(
        feature=Feature.TERMINAL_FILE_UPLOAD,
        description="Take files pasted or dropped on a terminal instead of losing them",
        owner="web",
        review_by_release="0.30.0",
    ),
    FeatureDefinition(
        feature=Feature.WORKING_COPY_SNAPSHOT,
        description=(
            "Capture each checkout's uncommitted work as a commit in a host-private Git store, "
            "and serve the Diffs page's working-copy comparisons from it"
        ),
        owner="server",
        review_by_release="0.32.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.SCHEDULED_RUN_SANDBOX_CLEANUP,
        description=(
            "Before a new-session managed scheduled run provisions its sandbox, tear down the "
            "sandboxes of the task's earlier idle runs, within a bounded per-fire budget"
        ),
        owner="server",
        review_by_release="0.28.0",
        frontend_visible=False,
        default_enabled=False,
    ),
    FeatureDefinition(
        feature=Feature.TRANSIENT_ERROR_RETRIES,
        description=(
            "In the CLI's and host's SDK client, also ride out 502, 503, 504, a reset or a read "
            "timeout on reads and idempotent writes, within the 429 retry budget"
        ),
        owner="server",
        review_by_release="0.32.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.COMPARISON_PATCH_DIFFS,
        description=(
            "Show the Changes review's diffs from the host's patch of the comparison, "
            "reading whole files only to expand them"
        ),
        owner="web",
        review_by_release="0.33.0",
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.GITHUB_READ_BUDGET,
        description=(
            "Spend less of the host's GitHub API budget: slower pull request polls, fewer "
            "repeat reads, and a pause until GitHub's rate limit resets"
        ),
        owner="server",
        review_by_release="0.33.0",
        default_enabled=True,
    ),
    FeatureDefinition(
        feature=Feature.GITHUB_ETAG_READS,
        description=(
            "Before reading a pull request with GraphQL, ask GitHub's REST API with ETags "
            "whether it changed, and reuse the last read while it hasn't"
        ),
        owner="server",
        review_by_release="0.34.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.INBOX_SUBAGENT_READ_ONLY,
        description=(
            "Read each mirrored sub-agent's session in the Inbox, so its approvals can't be "
            "answered there while the sub-agent is read-only"
        ),
        owner="web",
        review_by_release="0.33.0",
    ),
    FeatureDefinition(
        feature=Feature.IMPORT_PROGRESS,
        description=(
            "Local session imports ask their host for progress frames and a heartbeat every "
            "10 s, and the server streams them as progress lines"
        ),
        owner="server",
        review_by_release="0.34.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.IMPORT_CONCURRENT_SAVES,
        description=(
            "Local session imports save several sessions at once, up to the deployment's "
            "import_save_concurrency"
        ),
        owner="server",
        review_by_release="0.34.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.IMPORT_SKIP_KNOWN,
        description=(
            "A re-run of an interrupted local import probes the sessions it remembers and has "
            "the host skip those the store still has"
        ),
        owner="server",
        review_by_release="0.34.0",
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.BOUNDED_STORE_READS,
        description=(
            "Use bounded, index-ordered SQL statements for conversation-store reads so each "
            "statement scans O(limit) rows"
        ),
        owner="server",
        review_by_release="0.34.0",
        frontend_visible=False,
        default_enabled=False,
    ),
    FeatureDefinition(
        feature=Feature.BOUNDED_STORE_READS_P1,
        description=(
            "Use bounded, index-ordered SQL statements for P1 store queries so each "
            "statement scans O(limit) rows"
        ),
        owner="server",
        review_by_release="0.34.0",
        frontend_visible=False,
        default_enabled=False,
    ),
    FeatureDefinition(
        feature=Feature.BOUNDED_STORE_READS_P2,
        description=(
            "Use bounded, index-ordered SQL statements for P2 store queries so each "
            "statement scans O(limit) rows"
        ),
        owner="server",
        review_by_release="0.34.0",
        frontend_visible=False,
        default_enabled=False,
    ),
    FeatureDefinition(
        feature=Feature.COMMENT_SHARING,
        description="Comment-only session sharing level",
        owner="sharing",
        review_by_release="0.28.0",
        # Surfaced as /v1/info comment_sharing_enabled instead, which also
        # reflects a per-request override passed to create_app.
        frontend_visible=False,
    ),
    FeatureDefinition(
        feature=Feature.TERMINAL_REWIND_CONTINUATION,
        description=(
            "Let Claude Code's own /rewind in a native terminal move the session to a fork "
            "that continues it: the fork copies the source's grants (at most 100) and at "
            "most 10000 history items; the runner asks /v1/info before it forks"
        ),
        owner="server",
        review_by_release="0.34.0",
        frontend_visible=False,
        default_enabled=False,
    ),
    FeatureDefinition(
        feature=Feature.MANAGED_RESUME_SINGLE_FLIGHT,
        description=(
            "Resume a dormant managed host once across server replicas: each resume claims "
            "a shared lease and compatible same-session wakes share a task. Automatic "
            "wakes with provider status for that sandbox leave running sandboxes alone and defer "
            "when status is unknown or lookup fails; only confirmed stopped status "
            "permits restart. Sandboxes without a status hook resume as before. Automatic "
            "wakes do not repair a dead host process in a running sandbox; explicit "
            "repair and host-preserving resumes keep their existing behavior"
        ),
        owner="server",
        review_by_release="0.34.0",
        frontend_visible=False,
        default_enabled=False,
    ),
    FeatureDefinition(
        feature=Feature.ROTATION_MOVES_SCHEDULED_TASKS,
        description=(
            "When a host reconnects under a new host id, move up to 10,000 scheduled tasks "
            "pinned to its old id onto the new one, and refuse a pin that would put more "
            "than 10,000 tasks on one host"
        ),
        owner="server",
        review_by_release="0.34.0",
        frontend_visible=False,
        default_enabled=False,
    ),
    FeatureDefinition(
        feature=Feature.WORKER_TASK_CHAIN_REVIEW,
        description=(
            "Give a scheduled-task create or update from a worker another agent started "
            "the strictest review in its session chain, instead of always asking"
        ),
        owner="server",
        review_by_release="0.34.0",
        frontend_visible=False,
        default_enabled=False,
    ),
    FeatureDefinition(
        feature=Feature.DEFAULT_SYSTEM_PROMPT,
        description=(
            "Add a person's saved default system prompt, and the one saved on a project they "
            "own, to the instructions of their sessions when each session starts on a runner. "
            "Off, the saved text is kept but no session is sent it"
        ),
        owner="server",
        review_by_release="0.34.0",
    ),
)


@dataclass(frozen=True)
class FeatureFlags:
    """Immutable feature values for one server or runner process."""

    enabled_features: frozenset[Feature] = frozenset()
    # What the deployment asked for; a feature it didn't name is on Automatic.
    intents: Mapping[Feature, FeatureIntent] = field(
        default_factory=lambda: MappingProxyType({}), hash=False
    )

    def enabled(self, feature: Feature) -> bool:
        """Return whether *feature* is enabled in this snapshot."""
        return feature in self.enabled_features

    def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
        """Resolve a flag for an explicit identity, independent of the current request.

        Providers overriding ``enabled`` must also implement this method; an
        ambient-only provider cannot safely evaluate another user's flag.
        """
        del user_id  # Static snapshots apply to every identity.
        if type(self).enabled is not FeatureFlags.enabled:
            return False
        return self.enabled(feature)

    def may_be_enabled(self, feature: Feature) -> bool:
        """Whether an unknown identity might enable a feature, without resolving it."""
        if (
            type(self).enabled is not FeatureFlags.enabled
            or type(self).enabled_for is not FeatureFlags.enabled_for
        ):
            return True
        return self.enabled(feature)

    def intent(self, feature: Feature) -> FeatureIntent:
        """Return what the deployment asked for *feature*, apart from its resolved value."""
        return self.intents.get(feature, FeatureIntent.AUTOMATIC)

    def frontend_dict(self) -> dict[str, bool]:
        """Return every frontend-visible feature and its resolved value."""
        return {
            definition.feature.value: self.enabled(definition.feature)
            for definition in FEATURE_DEFINITIONS
            if definition.frontend_visible
        }

    def enabled_names(self) -> tuple[str, ...]:
        """Return enabled canonical names in stable order."""
        return tuple(sorted(feature.value for feature in self.enabled_features))


# A deployment's per-request gate: a static bool, or a callable read on each request.
DeploymentGate = bool | Callable[[], bool]
HarnessInstallGate = DeploymentGate
McpDisabledServersGate = DeploymentGate


CHROME_BROWSER_PROFILE_SETUP_GATE = "chrome_browser_profile_setup"


# The flags this process serves with, read live, so what it sends runners can carry
# its current answers; unset outside a server.
_serving_feature_flags: Callable[[], FeatureFlags] | None = None


def serve_feature_flags(current: Callable[[], FeatureFlags]) -> None:
    """Record where this server's flags are read, for :func:`host_chrome_agent_tools_stamp`."""
    global _serving_feature_flags
    _serving_feature_flags = current


def host_chrome_agent_tools_stamp() -> bool | None:
    """
    Whether agents' browser tools may drive the session host's Chrome, right now.

    Stamped on what a server sends a runner, so a connected runner hears the feature
    turned on without asking. ``None`` outside a server; a failing provider is off.
    """
    current = _serving_feature_flags
    if current is None:
        return None
    try:
        flags = current()
        return flags.enabled(Feature.CHROME_BROWSER) and flags.enabled(
            Feature.CHROME_BROWSER_AGENT_TOOLS
        )
    except Exception:  # a live provider fails closed
        _logger.warning("Couldn't read the host Chrome agent flags; stamping off", exc_info=True)
        return False


def chrome_browser_stamp() -> bool | None:
    """
    Whether ``chrome_browser`` is on right now, stamped beside the host-Chrome answer.

    A runner marks desktop browser actions for the owner's Mac Chrome only while it is,
    so a connected runner hears a live flip at its next message, with no polling.
    ``None`` outside a server; a failing provider stamps off, the flag's default.
    """
    current = _serving_feature_flags
    if current is None:
        return None
    try:
        return current().enabled(Feature.CHROME_BROWSER)
    except Exception:  # off is the safe side: it only withholds a stamp
        _logger.warning("Couldn't read chrome_browser; stamping off", exc_info=True)
        return False


def github_read_budget_stamp() -> bool | None:
    """
    Whether ``github_read_budget`` is on right now, stamped on the GitHub reads a server
    forwards to a runner or host. ``None`` outside a server; a failing provider answers the
    flag's default, on.
    """
    current = _serving_feature_flags
    if current is None:
        return None
    try:
        return current().enabled(Feature.GITHUB_READ_BUDGET)
    except Exception:  # the default is the safe side: it only removes reads
        _logger.warning("Couldn't read github_read_budget; stamping on", exc_info=True)
        return True


def github_etag_reads_stamp() -> bool | None:
    """
    Whether ``github_etag_reads`` is on right now, stamped beside ``github_read_budget``.
    ``None`` outside a server; a failing provider stamps off, the flag's default.
    """
    current = _serving_feature_flags
    if current is None:
        return None
    try:
        return current().enabled(Feature.GITHUB_ETAG_READS)
    except Exception:  # off is the safe side: it adds no calls
        _logger.warning("Couldn't read github_etag_reads; stamping off", exc_info=True)
        return False


def working_copy_snapshot_stamp() -> bool | None:
    """
    Whether ``working_copy_snapshot`` is on right now, stamped on the workspace calls that
    read snapshots. ``None`` outside a server; a failing provider stamps off, the default.
    """
    current = _serving_feature_flags
    if current is None:
        return None
    try:
        return current().enabled(Feature.WORKING_COPY_SNAPSHOT)
    except Exception:  # off is the safe side: the host then keeps its own flag
        _logger.warning("Couldn't read working_copy_snapshot; stamping off", exc_info=True)
        return False


def _serving_feature_enabled(feature: Feature) -> bool:
    """Read a live opt-in gate; off outside a server or when the provider fails."""
    current = _serving_feature_flags
    if current is None:
        return False
    try:
        return current().enabled(feature)
    except Exception:
        _logger.warning("Couldn't read %s; treating it as off", feature.value, exc_info=True)
        return False


def child_questions_to_parent_stamp() -> bool | None:
    """The server's live child-question answer; absent outside a serving process."""
    if _serving_feature_flags is None:
        return None
    return _serving_feature_enabled(Feature.CHILD_QUESTIONS_TO_PARENT)


def kms_envelope_writes_enabled() -> bool:
    """Whether an oversized credential write may request a new KMS data key."""
    return _serving_feature_enabled(Feature.KMS_ENVELOPE_WRITES)


def import_progress_enabled() -> bool:
    """
    Whether a local import asks its host for progress frames and heartbeats, right now.

    Read on each import request, and again as the host's frames arrive, so turning it
    off stops the heartbeats of imports already running.
    """
    return _serving_feature_enabled(Feature.IMPORT_PROGRESS)


def import_concurrent_saves_enabled() -> bool:
    """
    Whether a local import may save several sessions at once, right now.

    Read per request and at each admission of a concurrent save, so turning it off admits
    no new overlap while the saves already running finish.
    """
    return _serving_feature_enabled(Feature.IMPORT_CONCURRENT_SAVES)


def import_skip_known_enabled() -> bool:
    """
    Whether a re-run of an interrupted local import probes its remembered sessions and has
    the host skip the ones the store still has. Read before any probe, so off costs no reads.
    """
    return _serving_feature_enabled(Feature.IMPORT_SKIP_KNOWN)


def bounded_store_reads_enabled() -> bool:
    """
    Whether conversation-store reads use the bounded, index-ordered query paths.

    Read at the point of use so flipping the flag takes effect live; off keeps the
    existing SQL statements unchanged.
    """
    return _serving_feature_enabled(Feature.BOUNDED_STORE_READS)


def bounded_store_reads_p1_enabled() -> bool:
    """
    Whether P1 store queries use the bounded, index-ordered query paths.

    Read at the point of use so flipping the flag takes effect live; off keeps the
    existing SQL statements unchanged.
    """
    return _serving_feature_enabled(Feature.BOUNDED_STORE_READS_P1)


def bounded_store_reads_p2_enabled() -> bool:
    """
    Whether P2 store queries use the bounded, index-ordered query paths.

    Read at the point of use so flipping the flag takes effect live; off keeps the
    existing SQL statements unchanged.
    """
    return _serving_feature_enabled(Feature.BOUNDED_STORE_READS_P2)


def space_operation_history_enabled() -> bool:
    """
    Whether a new Space document revision lists the operations of the revisions before it.

    Read on each revision write; off, revisions are written exactly as before.
    """
    return _serving_feature_enabled(Feature.SPACE_OPERATION_HISTORY)


def managed_resume_single_flight_enabled() -> bool:
    """
    Whether a managed-host resume coordinates with other replicas, right now.

    Read at each resume before any provider status call or lease write, so off adds
    neither and resumes exactly as before.
    """
    return _serving_feature_enabled(Feature.MANAGED_RESUME_SINGLE_FLIGHT)


def rotation_moves_scheduled_tasks_enabled() -> bool:
    """
    Whether a host-id rotation moves its pinned scheduled tasks, and pins are capped per host.

    Read at each rotation and pin write before any scheduled-task query, so off adds none.
    """
    return _serving_feature_enabled(Feature.ROTATION_MOVES_SCHEDULED_TASKS)


def worker_task_chain_review_enabled() -> bool:
    """
    Whether a worker's scheduled-task change is reviewed against its session chain.

    Read at each such change before any chain query, so off asks as before and adds none.
    """
    return _serving_feature_enabled(Feature.WORKER_TASK_CHAIN_REVIEW)


def factory_ticket_activity_forward_enabled() -> bool:
    """
    Whether local ticket activity hints are forwarded to other servers, right now.

    Read per hint before anything is queued, so off costs one in-memory read per local write.
    """
    return _serving_feature_enabled(Feature.FACTORY_TICKET_ACTIVITY_FORWARD)


def deployment_gate_enabled(gate: DeploymentGate, name: str) -> bool:
    """Resolve a deployment gate for the current request; a failing gate is off."""
    try:
        return bool(gate() if callable(gate) else gate)
    except Exception:  # deployment gates fail closed
        _logger.warning("%s gate failed; disabling it", name, exc_info=True)
        return False


def factory_enabled(features: FeatureFlags) -> bool:
    """Whether Factory is on in the current request or identity scope, failing closed.

    Embedded deployments may override :meth:`FeatureFlags.enabled` with a per-user
    read, so call this inside the scope of the user it is for.
    """
    return deployment_gate_enabled(lambda: features.enabled(Feature.FACTORY), "factory")


def factory_may_be_enabled(features: FeatureFlags) -> bool:
    """Whether Factory could be on for any identity in this deployment, failing closed."""
    return deployment_gate_enabled(lambda: features.may_be_enabled(Feature.FACTORY), "factory")


def harness_install_enabled(gate: HarnessInstallGate) -> bool:
    """Resolve the harness-install gate for the current request."""
    return deployment_gate_enabled(gate, "harness_install")


def mcp_disabled_servers_enabled(gate: McpDisabledServersGate) -> bool:
    """Resolve the MCP deployment gate for the current request, failing closed."""
    return deployment_gate_enabled(gate, "mcp_disabled_servers")


MCP_DISABLED_SERVERS_HARNESS_FEATURES = {
    "claude": Feature.MCP_DISABLED_SERVERS_CLAUDE,
    "codex": Feature.MCP_DISABLED_SERVERS_CODEX,
}


def active_harnesses(master: McpDisabledServersGate, features: FeatureFlags) -> list[str]:
    """Harnesses with complete launch hooks and both release gates enabled."""
    from omnigent.mcp_disabled_servers import HARNESS_EXECUTORS

    if not mcp_disabled_servers_enabled(master):
        return []
    return [
        harness
        for harness in HARNESS_EXECUTORS
        if features.enabled(MCP_DISABLED_SERVERS_HARNESS_FEATURES[harness])
    ]


def resolve_feature_flags(environ: Mapping[str, str] | None = None) -> FeatureFlags:
    """Resolve ``OMNIGENT_FEATURES`` into an immutable feature snapshot.

    Comma-separated names enable features; ``-name`` disables them, for example
    ``usage_page,-claude_osc_status``. Unset or empty uses feature defaults.
    Explicit disables win regardless of order. A feature that isn't named and
    ``follows`` another takes that feature's value. Retired names are ignored
    with a warning; other unknown names fail startup.

    :param environ: Environment mapping; defaults to :data:`os.environ`.
    :returns: Resolved immutable feature values.
    :raises ValueError: If an override contains an unknown feature name.
    """
    source = os.environ if environ is None else environ
    legacy_harness_install = source.get(_REMOVED_HARNESS_INSTALL_ENV_VAR, "").strip().lower()
    if legacy_harness_install not in {"", "0", "false", "no", "off"}:
        raise ValueError(
            f"{_REMOVED_HARNESS_INSTALL_ENV_VAR} is no longer supported; "
            f"enable harness installation with {FEATURES_ENV_VAR}=harness_install"
        )

    raw = source.get(FEATURES_ENV_VAR, "")
    names = [name.strip() for name in raw.split(",") if name.strip()]

    intents: dict[Feature, FeatureIntent] = {}
    unknown: list[str] = []
    for name in names:
        if name.removeprefix("-") in _RETIRED_FEATURES:
            _logger.warning("%s: %s has been retired; ignoring it", FEATURES_ENV_VAR, name)
            continue
        try:
            feature = Feature(name.removeprefix("-"))
        except ValueError:
            unknown.append(name)
            continue
        # An explicit disable wins regardless of order.
        if name.startswith("-"):
            intents[feature] = FeatureIntent.OFF
        elif intents.get(feature) is not FeatureIntent.OFF:
            intents[feature] = FeatureIntent.ON

    if unknown:
        known = ", ".join(feature.value for feature in Feature)
        invalid = ", ".join(sorted(set(unknown)))
        raise ValueError(
            f"unknown feature(s) in {FEATURES_ENV_VAR}: {invalid}; known features: {known}"
        )

    return FeatureFlags(
        resolve_effective_features(FEATURE_DEFINITIONS, intents), MappingProxyType(intents)
    )


def host_tool_isolation_enabled() -> bool:
    """Whether the isolate_host_tool_processes feature is enabled for this process.

    Defined here, not in ``omnigent.tools.local``: the runner entry point imports it at module
    load, and importing the tools package pulls in the client SDK.

    :raises ValueError: If ``OMNIGENT_FEATURES`` is malformed. Isolation must not turn off
        silently.
    """
    return resolve_feature_flags().enabled(Feature.ISOLATE_HOST_TOOL_PROCESSES)


def host_tools_isolated_for_spec(spec: object) -> bool:
    """Whether host-side tool processes for the agent *spec* start outside its workspace.

    Only an agent its root runs explicitly sandboxed needs it: an ``os_env`` whose sandbox type
    is one that confines the agent's writes (``linux_bwrap``, ``darwin_seatbelt``). A root agent
    without ``os_env`` has no OS tools, and ``sandbox: none`` or ``windows_jobobject`` runs
    unconfined, so those keep the workspace. A sub-agent follows its root, whose ``os_env``
    AgentSpec stamps onto every nested sub-agent.

    :raises ValueError: If ``OMNIGENT_FEATURES`` is malformed.
    """
    if not host_tool_isolation_enabled():
        return False
    if getattr(spec, "host_tools_sub_agent", False):
        os_env = getattr(spec, "host_tools_root_os_env", None)
    else:
        os_env = getattr(spec, "os_env", None)
    return _os_env_confines_writes(os_env)


def _os_env_confines_writes(os_env: object | None) -> bool:
    if os_env is None:
        return False
    # Imported here: the sandbox module is large and only needed with the feature on.
    from omnigent.inner.sandbox import (  # noqa: FlagLocalImports
        _SPAWN_WRAP_BACKENDS,
        _default_sandbox_for_platform,
    )

    sandbox = getattr(os_env, "sandbox", None) or _default_sandbox_for_platform()
    return getattr(sandbox, "type", None) in _SPAWN_WRAP_BACKENDS


def resolve_effective_features(
    definitions: tuple[FeatureDefinition, ...], intents: Mapping[Feature, FeatureIntent]
) -> frozenset[Feature]:
    """Return the enabled features: an explicit intent, else the feature's automatic policy.

    A feature on Automatic takes the resolved value of the feature it ``follows``, else its
    ``default_enabled``.

    :raises ValueError: If a feature on Automatic follows one without a definition, or its follows
        form a cycle. A feature with an explicit intent doesn't read what it follows.
    """
    by_feature = {definition.feature: definition for definition in definitions}
    resolved: dict[Feature, bool] = {}

    def effective(feature: Feature, chain: tuple[Feature, ...]) -> bool:
        if feature in resolved:
            return resolved[feature]
        if feature in chain:
            raise ValueError(f"feature {feature.value} follows itself through {chain}")
        definition = by_feature.get(feature)
        if definition is None:
            raise ValueError(f"{chain[-1].value} follows {feature.value}, which has no definition")
        intent = intents.get(feature, FeatureIntent.AUTOMATIC)
        if intent is not FeatureIntent.AUTOMATIC:
            value = intent is FeatureIntent.ON
        elif definition.follows is not None:
            value = effective(definition.follows, (*chain, feature))
        else:
            value = definition.default_enabled
        resolved[feature] = value
        return value

    return frozenset(feature for feature in by_feature if effective(feature, ()))
