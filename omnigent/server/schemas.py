"""Pydantic models for the API layer — request/response shapes AND
SSE stream events.

This module is split into two sections, separated by a clearly marked
delineator further down:

1. Request and response body schemas for the JSON endpoints.
2. SSE event payload models — the discriminated union that every
   event the server emits over its SSE endpoints validates against.
   The public models live in :mod:`omnigent_client.wire` and are
   re-exported here; runner-internal events stay in this module.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self, get_args
from urllib.parse import urlsplit

from omnigent_client.wire import (  # noqa: F401 -- re-exported wire schemas
    BackgroundTaskInfo,
    BrowserActionRequestEvent,
    CancelledEvent,
    ClientTaskCancelEvent,
    CompactionCompletedEvent,
    CompactionFailedEvent,
    CompactionInProgressEvent,
    CompletedEvent,
    ConversationRef,
    CreatedEvent,
    DailyCost,
    ElicitationRequestEvent,
    ElicitationRequestParams,
    ElicitationResolvedEvent,
    ErrorDetail,
    ErrorEvent,
    FailedEvent,
    FailedResponseObject,
    HeartbeatEvent,
    IncompleteDetails,
    IncompleteEvent,
    InProgressEvent,
    JournalEntryKind,
    McpServerStartup,
    ModelUsage,
    OutputFileDoneEvent,
    OutputItemDoneEvent,
    OutputTextDeltaEvent,
    PolicyDeniedEvent,
    PresenceViewer,
    QueuedEvent,
    ReasoningStartedEvent,
    ReasoningSummaryTextDeltaEvent,
    ReasoningTextDeltaEvent,
    ResponseObject,
    RetryErrorDetail,
    RetryEvent,
    SandboxLaunchStage,
    ServerStreamEvent,
    SessionAgentChangedEvent,
    SessionBackgroundTasksEvent,
    SessionBtwSidechatEvent,
    SessionChangedFilesInvalidatedEvent,
    SessionChildSessionUpdatedEvent,
    SessionCodexApprovalModeEvent,
    SessionCollaborationModeEvent,
    SessionCreatedEvent,
    SessionHeartbeatEvent,
    SessionInputConsumedEvent,
    SessionInputConsumedPayload,
    SessionInterruptedEvent,
    SessionInterruptedPayload,
    SessionJournalAppendedEvent,
    SessionJournalAuthor,
    SessionJournalEntry,
    SessionMcpStartupEvent,
    SessionModelEvent,
    SessionModelOptionsEvent,
    SessionPermissionModeEvent,
    SessionPresenceEvent,
    SessionReasoningEffortEvent,
    SessionResourceCreatedEvent,
    SessionResourceDeletedEvent,
    SessionSandboxStatusEvent,
    SessionStatusEvent,
    SessionSupersededEvent,
    SessionTerminalActivityEvent,
    SessionTerminalPendingEvent,
    SessionTitleEvent,
    SessionTodosEvent,
    SessionUsage,
    SessionUsageEvent,
    SupersessionReason,
    ToolOutputDeltaEvent,
    TurnCancelledEvent,
    TurnCompletedEvent,
    TurnFailedEvent,
    TurnStartedEvent,
    UiOpenFileEvent,
    Usage,
    UsageDetails,
    UsageReport,
    _SSEEventBase,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    SerializerFunctionWrapHandler,
    Strict,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from omnigent.entities import (
    DEFAULT_GENERATED_TITLE_MAX_CHARS,
    USER_SESSION_TITLE_MAX_CHARS,
    CompactionData,
    ConversationItem,
    ErrorData,
    FunctionCallData,
    FunctionCallOutputData,
    NativeToolData,
    ResourceEventData,
    RoutingDecisionData,
    SlashCommandData,
    TerminalCommandData,
)
from omnigent.entities.conversation import StartupInputOptions
from omnigent.inner.native_attachments import reject_authored_framework_notices
from omnigent.onboarding.sandboxes.profiles import SandboxProfileSummary

# ── Shared ──────────────────────────────────────────────────────

MCP_REGISTRY_SERVICE_ID_PATTERN = r"^[a-z][a-z0-9_-]{0,39}$"
# Most registry services one session (or automation) can select.
MAX_MCP_REGISTRY_SERVICES = 40
McpRegistryServiceId = Annotated[str, Field(pattern=MCP_REGISTRY_SERVICE_ID_PATTERN)]


class PaginatedList(BaseModel):
    """
    A paginated list response following cursor-based pagination.

    :param object: Fixed resource type, always ``"list"``.
    :param data: Page of results. Items are heterogeneous
        (``ResponseObject``, ``ConversationObject``, ``FileObject``,
        or dicts) and list is invariant, so no single concrete type
        satisfies all callers.
    :param first_id: ID of the first item in the page, or ``None``
        if the page is empty, e.g. ``"resp_abc123"``.
    :param last_id: ID of the last item in the page, or ``None``
        if the page is empty, e.g. ``"resp_xyz789"``.
    :param has_more: Whether more items exist beyond this page.
    """

    object: str = "list"
    # Any: items are heterogeneous (ResponseObject, ConversationObject,
    # FileObject, or dicts) and list is invariant, so no single concrete
    # type satisfies all callers.
    data: list[Any] = Field(default_factory=list)
    first_id: str | None = None
    last_id: str | None = None
    has_more: bool = False


# ── Agents ──────────────────────────────────────────────────


class MCPServerSummary(BaseModel):
    """
    Safe subset of an MCP server's configuration for API exposure.

    Header values are redacted (``"[REDACTED]"``) so callers can see
    which headers are configured without leaking the actual secrets.
    ``env`` is still fully excluded. Build it with :func:`mcp_server_summary`,
    which also reduces ``url`` to its origin and empties ``args`` for callers
    who can't edit the agent.

    :param name: Server name as declared in the agent spec,
        e.g. ``"github"``.
    :param transport: Transport type — ``"stdio"`` or ``"http"``.
    :param description: Optional free-text description from the
        spec, e.g. ``"GitHub MCP server"``. ``None`` when unset.
    :param url: HTTP(S) endpoint URL for ``transport="http"``
        servers, e.g. ``"https://mcp.example.com/sse"``. ``None``
        for stdio servers.
    :param headers: HTTP headers for ``transport="http"`` servers.
        Values are always ``"[REDACTED]"``; only the key names are
        exposed.
    :param command: Executable path for ``transport="stdio"``
        servers, e.g. ``"uvx"``. ``None`` for http servers.
    :param args: Command-line arguments for ``transport="stdio"``
        servers, e.g. ``["mcp-server-github"]``. Empty list
        when unset.
    """

    name: str
    transport: str
    description: str | None = None
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    command: str | None = None
    args: list[str] = Field(default_factory=list)


if TYPE_CHECKING:
    from omnigent.spec.types import MCPServerConfig


def _mcp_url_origin(url: str | None) -> str | None:
    """
    Reduce an MCP server URL to ``scheme://host[:port]``.

    Credentials ride in the userinfo, path or query (``?api_key=...``), and the
    server expands ``${VAR}`` in operator agents before this runs.

    :param url: Configured URL, e.g. ``"https://u:p@mcp.example.com/v1?key=k"``.
    :returns: The origin, e.g. ``"https://mcp.example.com"``, or ``None``.
    """
    if not url:
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if not parts.scheme or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")


def _hidden_mcp_url(server: MCPServerConfig) -> str | None:
    """
    The URL shown to a caller who may not see the endpoint.

    An origin taken from an operator ``${VAR}`` is server configuration, so it is
    not shown at all. Other URLs show their origin.

    :param server: Parsed MCP server config.
    :returns: The URL origin, or ``None``.
    """
    if server.url_host_from_env:
        return None
    return _mcp_url_origin(server.url)


def mcp_server_summary(server: MCPServerConfig, *, reveal_endpoint: bool) -> MCPServerSummary:
    """
    Build the API summary of one MCP server.

    Header values are always masked and ``env`` is never included. The URL and
    ``args`` can carry credentials, or operator ``${VAR}`` values the server
    expanded, so only callers who may edit this agent's MCP configuration see
    them; everyone else gets the URL origin (none when the host came from the
    server environment) and no args.

    :param server: Parsed MCP server config.
    :param reveal_endpoint: Whether the caller may see the full URL and args.
    :returns: The summary for the API response.
    """
    return MCPServerSummary(
        name=server.name,
        transport=server.transport,
        description=server.description,
        url=server.url if reveal_endpoint else _hidden_mcp_url(server),
        headers=dict.fromkeys(server.headers, "[REDACTED]") if server.headers else {},
        command=server.command,
        args=list(server.args or []) if reveal_endpoint else [],
    )


_MCP_SERVER_NAME_RE = r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}$"


class UpsertMCPServerRequest(BaseModel):
    """
    Request body for creating or updating a session agent MCP server.

    ``env`` is still excluded. ``headers`` is accepted for HTTP servers;
    when omitted, existing headers in the bundle are preserved unchanged.
    """

    name: str = Field(min_length=1, max_length=128, pattern=_MCP_SERVER_NAME_RE)
    transport: Literal["http", "stdio", "registry"]
    description: str | None = Field(default=None, max_length=512)
    url: str | None = None
    headers: dict[str, str] | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list, max_length=64)

    @field_validator("name")
    @classmethod
    def _reject_dot_names(cls, value: str) -> str:
        """Reject names that would make unsafe or confusing YAML filenames."""
        if value in {".", ".."}:
            raise ValueError("name cannot be '.' or '..'")
        return value

    @field_validator("args")
    @classmethod
    def _string_args_only(cls, value: list[str]) -> list[str]:
        """Keep args as a small list of strings."""
        return [str(item) for item in value]

    @model_validator(mode="after")
    def _validate_transport_fields(self) -> UpsertMCPServerRequest:
        """Enforce the same transport shape as the agent spec parser."""
        if self.transport == "registry":
            if self.url or self.headers or self.command or self.args:
                raise ValueError("Registry services cannot override server connection settings")
            return self
        if self.transport == "http":
            if not self.url:
                raise ValueError("url is required when transport is 'http'")
            if not (self.url.startswith("http://") or self.url.startswith("https://")):
                raise ValueError("url must start with http:// or https://")
            if self.command:
                raise ValueError("command is not allowed when transport is 'http'")
            if self.args:
                raise ValueError("args are not allowed when transport is 'http'")
        if self.transport == "stdio":
            if not self.command:
                raise ValueError("command is required when transport is 'stdio'")
            if self.url:
                raise ValueError("url is not allowed when transport is 'stdio'")
        return self


class LiveMCPServerStatus(BaseModel):
    """
    One MCP server's connection inside a session's running harness.

    :param name: Server name as the harness reports it, e.g. ``"docs"`` or
        ``"plugin:tools:docs"``.
    :param status: ``"connected"``, ``"failed"``, ``"needs-auth"``,
        ``"pending"``, ``"disabled"``, or ``"enabled"`` (on, connection unknown);
        other harness values pass through.
    :param error: The harness's reason for a failed connection, or ``None``.
    :param scope: Where the harness loaded the server from, e.g. ``"user"``.
    """

    name: str
    status: str
    error: str | None = None
    scope: str | None = None


class SessionLiveMCPServers(BaseModel):
    """
    The MCP connections a session's running harness reports.

    :param live: ``True`` when the harness answered; ``servers`` is then current.
    :param reason: Why there is no live answer: ``"not_running"`` (no harness
        process yet; it starts with the next message), ``"unsupported"`` (the
        harness cannot report MCP status), or ``"unavailable"`` (the harness did
        not answer). ``None`` when ``live`` is true.
    :param detail: Readable explanation for ``"unavailable"``, or ``None``.
    :param servers: The harness's servers; empty unless ``live``.
    :param partial: ``True`` when ``servers`` lists only some servers, e.g.
        claude-native's disabled ones and those it has already seen enabled; an
        omitted server is then enabled with no known connection state, not unloaded.
    :param can_toggle: ``True`` when the harness can enable and disable servers
        in place.
    :param reconnect_error: On a reconnect response, the harness's reason the
        reconnect failed, or ``None`` when it succeeded.
    """

    live: bool
    reason: Literal["not_running", "unsupported", "unavailable"] | None = None
    detail: str | None = None
    servers: list[LiveMCPServerStatus] = Field(default_factory=list)
    partial: bool = False
    can_toggle: bool = False
    reconnect_error: str | None = None


class ReconnectLiveMCPServerRequest(BaseModel):
    """Body for reconnecting one MCP server in a session's running harness."""

    model_config = ConfigDict(extra="forbid")

    # A blank name can never match a server, so reject it before asking the runner.
    name: str = Field(min_length=1, max_length=256, pattern=r"\S")


class SetLiveMCPServerEnabledRequest(BaseModel):
    """Body for enabling or disabling one MCP server in a session's running harness."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=256, pattern=r"\S")
    enabled: bool


class MCPServerPatch(BaseModel):
    """Partial MCP declaration; omitted fields and credential keys are preserved."""

    model_config = ConfigDict(extra="forbid", strict=True)

    transport: Literal["http", "stdio"] | None = None
    description: str | None = Field(default=None, max_length=512)
    url: str | None = None
    command: str | None = None
    args: list[str] | None = Field(default=None, max_length=64)
    headers: dict[str, str | None] | None = None
    env: dict[str, str | None] | None = None

    @model_validator(mode="after")
    def validate_patch(self) -> Self:
        for key in ("transport", "url", "command", "args"):
            if key in self.model_fields_set and getattr(self, key) is None:
                raise ValueError(f"{key} cannot be null")
        for values in (self.headers, self.env):
            if values and "[REDACTED]" in values.values():
                raise ValueError("Omit unchanged credentials instead of sending placeholders")
        return self


class AgentConfigPatch(BaseModel):
    """Merge-style update of an owned agent, with immutable identity."""

    model_config = ConfigDict(extra="forbid", strict=True)

    description: str | None = Field(default=None, max_length=4096)
    instructions: str | None = None
    model: str | None = Field(default=None, min_length=1)
    harness: str | None = Field(default=None, min_length=1)
    mcp_servers: (
        dict[Annotated[str, Field(pattern=_MCP_SERVER_NAME_RE)], MCPServerPatch | None] | None
    ) = None

    @model_validator(mode="after")
    def validate_patch(self) -> Self:
        for key in ("model", "harness", "mcp_servers"):
            if key in self.model_fields_set and getattr(self, key) is None:
                raise ValueError(f"{key} cannot be null")
        for value in (self.model, self.harness):
            if value is not None and not value.strip():
                raise ValueError("Model and harness must be nonempty")
        return self


class AgentMCPConfig(BaseModel):
    """Editable MCP projection without credential values."""

    transport: str
    description: str | None = None
    url: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    configured_header_names: list[str] = Field(default_factory=list)
    configured_env_names: list[str] = Field(default_factory=list)
    editable: bool = True


class AgentConfigObject(BaseModel):
    """Owner-only configuration read and PATCH result."""

    id: str
    name: str
    version: int
    description: str | None = None
    harness: str | None = None
    model: str | None = None
    instructions: str | None = None
    mcp_servers: dict[str, AgentMCPConfig] = Field(default_factory=dict)


class SkillSummary(BaseModel):
    """
    Safe subset of a discovered skill for API exposure.

    Surfaces the skill name and one-line description so clients
    (e.g. the web composer's slash-command menu) can list which
    skills the session has access to. The full skill ``content``
    is intentionally omitted — it's only loaded server-side when
    the harness invokes the skill, and it can be large.

    :param name: Invocation identifier (the skill's directory name),
        e.g. ``"triage-issues"``, typed as ``/triage-issues``.
    :param description: One-line summary from the SKILL.md
        frontmatter, e.g. ``"Triage open GitHub issues in the
        repo."``.
    :param display_name: Human-facing label from the SKILL.md
        frontmatter ``name``, e.g. ``"Triage Issues"``. ``None`` when
        it equals ``name`` or the source has no label.
    """

    name: str
    description: str
    display_name: str | None = None


class NativeReasoningEffortOption(BaseModel):
    """Reasoning-effort metadata advertised by a native model catalog."""

    model_config = ConfigDict(extra="allow")

    reasoningEffort: str
    description: str | None = None


class NativeModelOption(BaseModel):
    """One runner-owned native model-picker row."""

    model_config = ConfigDict(extra="allow")

    id: str
    model: str | None = None
    # Optional: Codex model/list and OpenCode /api/model rows are
    # provider-supplied and may omit it; the UI falls back to ``id``.
    displayName: str | None = None
    defaultReasoningEffort: str | None = None
    supportedReasoningEfforts: list[NativeReasoningEffortOption] = Field(default_factory=list)
    isDefault: bool | None = None


class PolicySummary(BaseModel):
    """
    Safe subset of a policy's spec for API exposure.

    Exposes the policy name, type, and phases so the UI can
    display which guardrails are active on an agent. The full
    policy body (prompt text, callable path, label conditions)
    is intentionally excluded — this is a summary for display,
    not a full spec.

    :param name: Policy name as declared in the agent spec,
        e.g. ``"block_long_sleep"``.
    :param type: Policy type discriminator — ``"function"``
        or ``"prompt"``.
    :param on: List of phase selectors the policy fires on,
        e.g. ``["tool_call"]`` or ``["request", "response"]``.
    :param description: Short detail string about the policy
        implementation. For function policies: the callable
        dotted path. For prompt policies: the first line of
        the prompt. ``None`` when not available.
    """

    name: str
    type: str
    on: list[str]
    description: str | None = None


class AgentObject(BaseModel):
    """
    API representation of a registered agent.

    :param id: Unique agent identifier, e.g. ``"ag_abc123"``.
    :param object: Fixed resource type, always ``"agent"``.
    :param name: Human-readable agent name,
        e.g. ``"research-agent"``.
    :param version: Monotonic version counter. Starts at 1,
        incremented on each update.
    :param description: Optional free-text description of the
        agent's purpose.
    :param created_at: Unix epoch timestamp of creation.
    :param updated_at: Unix epoch timestamp of the last update,
        or ``None`` if never updated.
    :param harness: The agent's harness/kind, e.g. ``"codex"``,
        ``"codex-native"``, or ``"claude-native"`` for
        ``executor.type: omnigent`` agents, otherwise the executor
        type (``"claude_sdk"``, ``"agents_sdk"``). ``None`` when the
        bundle cannot be loaded. Lets the Web UI Add Agent picker
        recognise an agent's kind (Codex vs Claude) without
        hardcoding by name slug.
    :param mcp_servers: MCP servers the agent is connected to
        (secret fields omitted). Empty list when the spec
        declares no MCP servers or when the bundle cannot be
        loaded.
    :param mcp_servers_editable: Whether the MCP list can be edited
        through the session UI by the authenticated caller. This requires
        ownership of both the effective session and its session-scoped agent;
        built-in template and native agents are read-only.
    :param mcp_registry_editable: Whether this caller owns the session and can
        select managed MCP services independently of agent ownership.
    :param loads_user_settings: Whether a claude-sdk session for this agent loads
        the user's Claude settings and user-scope MCP servers. ``False`` when the
        spec's ``skills: none`` runs the CLI with no setting sources; ``True``
        when the bundle cannot be loaded.
    :param policies: Guardrails policies declared on the agent.
        Each entry summarises the policy name, type, and
        phases. Empty list when the spec declares no policies
        or when the bundle cannot be loaded.
    :param skills: Skills bundled in the agent spec
        (``skills/<dir>/SKILL.md``). Lets the Web UI's
        new-session composer offer a slash-command menu before a
        session exists. ``GET /skills`` discovers host skills and,
        when given ``session_id``, merges the session's bundled skills.
        Empty list when the spec
        bundles no skills or when the bundle cannot be loaded.
    :param terminals: Terminal names declared in the spec's
        ``terminals:`` block, in declaration order, e.g.
        ``["shell"]``. The Web UI gates its "new terminal"
        affordance on this list (creation is only offered for
        agents with terminal access) and offers these names as
        the launchable choices. Empty list when the spec
        declares no terminals or when the bundle cannot be
        loaded.
    :param builtin: Whether this is a server-*seeded* built-in
        agent (deterministic, name-derived id) as opposed to an
        operator/user-registered template (random id, e.g. via
        ``omnigent server --agent``) or a session-scoped upload.
        The Web UI's new-session picker uses this to decide
        whether a same-named ``omnigent run`` upload may shadow
        the catalog entry: seeded built-ins are protected, while
        a user-registered template is superseded by a newer
        same-named upload. Always ``False`` for session-scoped
        agents.
    """

    id: str
    object: str = "agent"
    name: str
    version: int = 1
    description: str | None = None
    created_at: int
    updated_at: int | None = None
    harness: str | None = None
    mcp_servers: list[MCPServerSummary] = Field(default_factory=list)
    mcp_servers_editable: bool = False
    loads_user_settings: bool = True
    mcp_registry_editable: bool = False
    policies: list[PolicySummary] = Field(default_factory=list)
    skills: list[SkillSummary] = Field(default_factory=list)
    terminals: list[str] = Field(default_factory=list)
    builtin: bool = False


class AgentDetailObject(AgentObject):
    """Agent summary with caller ownership for management actions."""

    user_owned: bool


class AgentList(BaseModel):
    """
    Paginated list of agents; ``data`` is a page of ``AgentObject``.

    :param suppressed_agent_names: Packaged built-ins ``OMNIGENT_SEEDED_AGENTS``
        trimmed from ``data``. The web picker also discovers agents from a
        user's recent sessions, so it needs these names to keep a hidden
        built-in with prior sessions from resurfacing as a custom agent.
    """

    object: Literal["list"] = "list"
    data: list[AgentObject] = Field(default_factory=list)
    first_id: str | None = None
    last_id: str | None = None
    has_more: bool = False
    suppressed_agent_names: list[str] = Field(default_factory=list)


# ── Session Policies ───────────────────────────────────────────


class SessionPolicyObject(BaseModel):
    """
    API representation of a session-scoped policy.

    Returned by all CRUD endpoints under
    ``/v1/sessions/{session_id}/policies``.

    :param id: Opaque policy identifier, e.g. ``"spol_abc123"``.
        ``None`` for spec-declared policies that are not
        store-persisted.
    :param object: Fixed resource type, always
        ``"session.policy"``.
    :param name: Human-readable policy name,
        e.g. ``"block_non_feature_branch_push"``.
    :param type: Handler discriminator: ``"python"`` or
        ``"url"``.
    :param handler: Dotted import path (python) or HTTP URL
        (url), e.g. ``"github_mcp_policy.block_push"`` or
        ``"https://example.com/policies/eval"``.
    :param factory_params: Dict of kwargs passed to the handler
        when it is a factory function. ``None`` for direct
        callables and ``type="url"`` handlers.
    :param enabled: Whether the engine consults this policy.
    :param source: Origin of the policy: ``"session"`` for
        CRUD-created policies, ``"spec"`` for policies
        declared in the agent YAML. Spec policies cannot be
        patched or deleted.
    :param created_at: Unix epoch timestamp of creation.
    :param updated_at: Unix epoch timestamp of the last
        update, or ``None`` if never updated.
    """

    id: str | None
    object: str = "session.policy"
    name: str
    type: str
    handler: str
    factory_params: dict[str, Any] | None = None
    enabled: bool = True
    source: str = "session"
    created_at: int
    updated_at: int | None = None


_DOTTED_PATH_RE = r"^[a-zA-Z_]\w*(\.[a-zA-Z_]\w*)+$"


class CreateSessionPolicyRequest(BaseModel):
    """
    Request body for ``POST /v1/sessions/{session_id}/policies``.

    :param name: Human-readable policy name. Must be unique
        within the session, e.g.
        ``"block_non_feature_branch_push"``.
    :param type: Handler discriminator: ``"python"`` or
        ``"url"``.
    :param handler: Dotted import path (python) or HTTPS URL
        (url), e.g.
        ``"github_mcp_policy.block_non_misc_push"``
        or ``"https://example.com/policies/eval"``.
    :param factory_params: Optional dict of kwargs passed to the
        handler when it is a factory function. Only valid for
        ``type="python"``, e.g. ``{"limit": 10}``.
    """

    name: str
    type: str
    handler: str
    factory_params: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_type_and_handler(self) -> CreateSessionPolicyRequest:
        """Reject unknown policy types and validate handler format.

        For ``type="url"``, requires an ``https://`` URL.
        For ``type="python"``, requires a valid dotted import path
        (at least two segments, e.g. ``"pkg.module"``).

        :returns: The validated request unchanged.
        :raises ValueError: If ``type`` is invalid, or ``handler``
            does not match the expected format for the type.
        """
        if self.type not in ("python", "url"):
            raise ValueError(f"type must be 'python' or 'url', got '{self.type}'")
        if self.type == "url":
            if not self.handler.startswith("https://"):
                raise ValueError("handler must be an https:// URL for type 'url'")
        elif self.type == "python":
            if not re.match(_DOTTED_PATH_RE, self.handler):
                raise ValueError(
                    "handler must be a valid dotted import path "
                    "(e.g. 'pkg.module.func') for type 'python'"
                )
        return self


class UpdateSessionPolicyRequest(BaseModel):
    """
    Request body for ``PATCH /v1/sessions/{session_id}/policies/{policy_id}``.

    All fields are optional; ``None`` fields are left unchanged.
    Unknown fields (including ``type``, which is immutable) are
    rejected with ``422``.

    :param name: New policy name. ``None`` leaves it unchanged.
    :param handler: New handler path or URL. ``None`` leaves it
        unchanged.
    :param enabled: New enabled flag. ``None`` leaves it
        unchanged.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    handler: str | None = None
    enabled: bool | None = None


# ── Default Policies ──────────────────────────────────────────────


class DefaultPolicyObject(BaseModel):
    """
    API representation of a server-wide default policy.

    Returned by all CRUD endpoints under ``/v1/policies``.

    :param id: Opaque policy identifier, e.g. ``"dpol_abc123"``.
    :param object: Fixed resource type, always
        ``"default_policy"``.
    :param name: Human-readable policy name,
        e.g. ``"block_non_feature_branch_push"``.
    :param type: Handler discriminator: ``"python"`` or
        ``"url"``.
    :param handler: Dotted import path (python) or HTTP URL
        (url), e.g. ``"github_mcp_policy.block_push"`` or
        ``"https://example.com/policies/eval"``.
    :param factory_params: Dict of kwargs passed to the handler
        when it is a factory function. ``None`` for direct
        callables and ``type="url"`` handlers.
    :param enabled: Whether the engine consults this policy.
    :param created_at: Unix epoch timestamp of creation.
    :param updated_at: Unix epoch timestamp of the last
        update, or ``None`` if never updated.
    :param created_by: User ID of the admin who created this
        policy, or ``None`` in single-user mode.
    """

    id: str
    object: str = "default_policy"
    name: str
    type: str
    handler: str
    factory_params: dict[str, Any] | None = None
    enabled: bool = True
    created_at: int
    updated_at: int | None = None
    created_by: str | None = None


class CreateDefaultPolicyRequest(BaseModel):
    """
    Request body for ``POST /v1/policies``.

    :param name: Human-readable policy name. Must be globally
        unique, e.g. ``"block_non_feature_branch_push"``.
    :param type: Handler discriminator: ``"python"``, ``"url"``,
    :param handler: Dotted import path (python) or HTTPS URL
        (url), e.g.
        ``"github_mcp_policy.block_non_misc_push"``
        or ``"https://example.com/policies/eval"``.
    :param factory_params: Optional dict of kwargs passed to the
        handler when it is a factory function. Only valid for
        ``type="python"``, e.g. ``{"limit": 10}``.
    """

    name: str
    type: str
    handler: str
    factory_params: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_type_and_handler(self) -> CreateDefaultPolicyRequest:
        """Reject unknown policy types and validate handler format.

        Same validation rules as :class:`CreateSessionPolicyRequest`.

        :returns: The validated request unchanged.
        :raises ValueError: If ``type`` is invalid, or ``handler``
            does not match the expected format for the type.
        """
        if self.type not in ("python", "url"):
            raise ValueError(f"type must be 'python' or 'url', got '{self.type}'")
        if self.type == "url":
            if not self.handler.startswith("https://"):
                raise ValueError("handler must be an https:// URL for type 'url'")
        elif self.type == "python":
            if not re.match(_DOTTED_PATH_RE, self.handler):
                raise ValueError(
                    "handler must be a valid dotted import path "
                    "(e.g. 'pkg.module.func') for type 'python'"
                )
        return self


class UpdateDefaultPolicyRequest(BaseModel):
    """
    Request body for ``PATCH /v1/policies/{policy_id}``.

    All fields are optional; ``None`` fields are left unchanged.
    Unknown fields (including ``type``, which is immutable) are
    rejected with ``422``.

    :param name: New policy name. ``None`` leaves it unchanged.
    :param handler: New handler path or URL. ``None`` leaves it
        unchanged.
    :param enabled: New enabled flag. ``None`` leaves it
        unchanged.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    handler: str | None = None
    enabled: bool | None = None


# ── Files ───────────────────────────────────────────────────────


class FileObject(BaseModel):
    """
    API representation of an uploaded file.

    :param id: Unique file identifier, e.g. ``"file_abc123"``.
    :param object: Fixed resource type, always ``"file"``.
    :param filename: Original filename, e.g. ``"report.pdf"``.
    :param bytes: File size in bytes.
    :param created_at: Unix epoch timestamp of upload.
    """

    id: str
    object: str = "file"
    filename: str
    bytes: int
    created_at: int


class CopyFilesRequest(BaseModel):
    """
    Request to copy files from a lineage ancestor into a session.

    The destination session is the path parameter; ``source_session_id``
    must be a STRICT ancestor of the destination up its
    ``parent_conversation_id`` chain (spawn lineage) — the destination may
    not name itself as the source. The copy creates new child-scoped rows —
    it does not grant cross-session read access.

    :param source_session_id: Session that owns the source files, e.g.
        ``"conv_parent"``. Must be a strict ancestor of the destination.
    :param file_ids: Non-empty, unique ids of the source-owned files to
        copy, e.g. ``["file_abc123"]``.
    """

    source_session_id: str
    file_ids: list[Annotated[str, Field(min_length=1)]] = Field(
        min_length=1,
        json_schema_extra={"uniqueItems": True},
    )


class CopiedFile(BaseModel):
    """
    A single copied file's new identity and preserved metadata.

    :param new_id: The new child-scoped file id, e.g. ``"file_def456"``.
    :param filename: The copied file's name, carried over from the source.
    :param content_type: The copied file's MIME type, preserved from the
        source row so the caller need not re-fetch it or guess from the
        filename. ``None`` when the source row had no recorded type.
    """

    new_id: str
    filename: str
    content_type: str | None = None


class CopyFilesResponse(BaseModel):
    """
    Result of a lineage-scoped file copy.

    :param object: Fixed type, always ``"session.files.copied"``.
    :param session_id: Destination session that now owns the copies.
    :param mapping: Map of source ``file_id`` to the copied file's new
        identity and preserved metadata (id, filename, content type), so a
        caller can attach the copy without a follow-up metadata fetch.
    """

    object: str = "session.files.copied"
    session_id: str
    mapping: dict[str, CopiedFile]


# ── Session Resources ───────────────────────────────────────────


class SessionResourceObject(BaseModel):
    """
    API representation of a session-scoped resource handle.

    :param id: Opaque resource identifier, e.g. ``"default"`` or
        ``"terminal_bash_s1"``.
    :param object: Fixed resource type, always ``"session.resource"``.
    :param type: Resource kind, initially ``"environment"``,
        ``"terminal"``, or ``"file"``.
    :param session_id: Owning session/conversation id.
    :param name: Human-readable display name. Not required to be
        globally unique.
    :param metadata: Resource-type-specific metadata.
    :param environment: For terminal resources, the environment id the
        terminal actually runs in. Omitted for non-terminal resources.
    """

    id: str
    object: Literal["session.resource"]
    type: Literal["environment", "terminal", "file"]
    session_id: str
    name: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    environment: str | None = None

    model_config = ConfigDict(extra="forbid", strict=True)


class SessionResourceListPage(BaseModel):
    """Strict runner resource-list wire contract."""

    object: Literal["list"]
    data: list[SessionResourceObject]
    first_id: str | None
    last_id: str | None
    has_more: bool

    model_config = ConfigDict(extra="forbid", strict=True)


class SessionResourcePaginatedList(BaseModel):
    """Public paginated list of session resources."""

    object: Literal["list"] = "list"
    data: list[SessionResourceObject] = Field(default_factory=list)
    first_id: str | None = None
    last_id: str | None = None
    has_more: bool = False


class TerminalShellState(BaseModel):
    """Whether a session terminal runs anything besides its login shell.

    Only what a close confirmation needs: never a pid, an argument or another process.
    """

    state: Literal["idle", "busy", "unknown"] = Field(
        description="`idle`: only the login shell runs, with no other process; a loop of "
        "shell builtins still reads idle. `busy`: something else does. `unknown`: it "
        "couldn't be told in time, or the terminal doesn't run a shell; treat it as busy."
    )
    foreground: str | None = Field(
        default=None,
        description="When busy, the foreground job's command name, e.g. `vim`; cleaned and "
        "at most 32 characters. Null when it can't be told.",
    )
    background_jobs: int | None = Field(
        default=None,
        ge=0,
        description="When busy, how many other jobs run. Null when jobs can't be told apart, "
        "as in a sandboxed pane.",
    )


# ── Conversations ───────────────────────────────────────────────


class ConversationObject(BaseModel):
    """
    API representation of a conversation.

    :param id: Unique conversation identifier,
        e.g. ``"conv_abc123"``.
    :param object: Fixed resource type, always
        ``"conversation"``.
    :param title: Optional user-assigned conversation title.
    :param created_at: Unix epoch timestamp of creation.
    :param updated_at: Unix epoch timestamp of the last
        update, e.g. ``1774118400``.
    :param labels: Session-scoped guardrails labels, mirroring
        the runtime ``Conversation.labels`` dict. Empty dict when
        the PolicyEngine hasn't written any labels yet. Exposed so
        the REPL's Ctrl+O debug overlay can render them at parity
        with the legacy ``omnigent run`` Ctrl+G overview.
    """

    id: str
    object: str = "conversation"
    title: str | None = None
    created_at: int
    updated_at: int
    labels: dict[str, str] = Field(default_factory=dict)


class ConversationDeleted(BaseModel):
    """
    Confirmation payload returned after deleting a conversation.

    :param id: ID of the deleted conversation,
        e.g. ``"conv_abc123"``.
    :param object: Fixed resource type, always
        ``"conversation.deleted"``.
    :param deleted: Always ``True``.
    """

    id: str
    object: str = "conversation.deleted"
    deleted: bool = True


class ChildSessionSummary(BaseModel):
    """
    Summary of a sub-agent (child) session under a parent session.

    Powers ``GET /v1/sessions/{id}/child_sessions``. Lets the web /
    REPL debug surface enumerate sub-agent calls spawned from a
    parent session without parsing parent ``function_call_output``
    JSON handles (the legacy TUI Ctrl+O path). The endpoint is the
    canonical "historical truth" source; the existing transient
    ``session.created`` SSE event handles live incremental updates.

    Fields are derived from the child :class:`Conversation` plus its
    latest :class:`Task` (newest by ``created_at``).

    :param id: Child conversation/session identifier,
        e.g. ``"conv_child123"``.
    :param object: Fixed resource type, always
        ``"child_session"``.
    :param parent_session_id: Parent conversation id (echo of the
        route's ``session_id`` path parameter), e.g.
        ``"conv_parent987"``. Stable join key for clients that
        cache child rows across multiple parents.
    :param title: Sub-agent title, ``"{agent_type}:{session_name}"``
        as written by :func:`omnigent.tools.builtins.spawn._spawn_one`,
        e.g. ``"researcher:auth"``. ``None`` only for legacy /
        malformed rows; the spawn path always sets it.
    :param tool: UI-facing sub-agent label. For Omnigent-spawned
        children this is derived from the prefix of ``title`` before
        the first ``":"``, e.g. ``"researcher"``. For Codex-native
        children this is the Codex-assigned ``agent_nickname`` when
        available, then ``agent_role``, then ``"Codex"``. Falls back
        to the raw title for legacy / malformed rows; ``None`` only
        when ``title`` itself is ``None`` or empty.
    :param session_name: Sub-agent instance name, the suffix of
        ``title`` after the first ``":"``, e.g. ``"auth"``. ``None``
        if ``title`` is ``None`` or missing a colon.
    :param kind: Conversation kind discriminator, always
        ``"sub_agent"`` for rows surfaced by this endpoint.
    :param created_at: Unix epoch timestamp of child creation.
    :param updated_at: Unix epoch timestamp of the child's most
        recent update.
    :param agent_id: Agent id recorded on the latest task,
        e.g. ``"ag_abc123"``. ``None`` if the child has no tasks
        yet (rare — ``_spawn_one`` creates a task atomically with
        the conversation).
    :param agent_name: Agent type recorded on the latest task,
        e.g. ``"researcher"``. Mirrors the ``tool`` prefix in
        ``title`` and is provided alongside it because the title
        is a denormalized string while ``agent_name`` is the
        durable per-task value.
    :param current_task_id: Latest task id for the child
        (newest by ``created_at``), e.g. ``"task_abc123"``.
        ``None`` if no tasks exist.
    :param current_task_status: Status of the latest task,
        e.g. ``"completed"``, ``"in_progress"``, ``"failed"``.
        ``None`` if no tasks exist.
    :param busy: ``True`` when the child's session loop is live.
        Mirrors the algorithm used by ``GET /v1/sessions/{id}`` to
        compute ``status``: read the live in-memory cache first
        (``"running"``/``"waiting"`` → busy), and fall back to the
        latest task's status on cache miss (``"queued"`` /
        ``"in_progress"`` → busy). For NO_DBOS sessions the tasks
        table is not populated during active runs, so the cache
        consult is what keeps the rail's "Working" badge correct.
    :param labels: Session-scoped guardrails labels on the child
        conversation (mirrors :class:`ConversationObject.labels`).
    :param last_task_error: Error details from the child's most recent
        failed run, e.g.
        ``{"code": "required_terminal_exited", "message": "..."}``.
        ``None`` when the child has no durable failure detail. This is
        the typed projection of runner-owned failure labels; clients
        should not parse those labels directly.
    :param last_message_preview: Single-line preview of the most
        recent message item in the child's conversation, truncated
        to ~150 chars with a trailing ellipsis when longer. ``None``
        when the child has no message items yet (rare — the spawn
        tool immediately commits a user message). Lets the UI
        render a real-time "what's the sub-agent saying right now"
        line without fetching the child's full item history.
    :param pending_elicitations_count: Number of approval / input
        prompts the child is currently blocked on, read from the
        server's :mod:`omnigent.runtime.pending_elicitations`
        index. ``> 0`` means the sub-agent is parked awaiting user
        input — the Agents rail renders an "awaiting input" badge so
        a fanned-out sub-agent that needs attention is visible
        without opening its chat. Mirrors
        :attr:`SessionListItem.pending_elicitations_count`.
    :param routed_model: Model this sub-agent runs on when one was pinned
        for it, e.g. ``"databricks-claude-opus-4-8"``. Read from the
        child's ``model_override`` — the field intelligent routing writes
        when it picks a model for a spawned child. ``None`` when the child
        inherits the parent/spec model.
    :param routing_decision_id: Identifier of the routing decision that
        produced :attr:`routed_model`, mirroring
        ``RoutingDecisionData.decision_id``. Read from the child's
        ``omnigent.routing.decision_id`` label, stamped when routing pins
        the model. ``None`` when the child was not routed.
    :param depth: Levels below the queried session, ``1`` for a direct
        child. Set only by ``?descendants=true``, so a client can tell the
        server returned the whole subtree; ``None`` otherwise.
    """

    id: str
    object: str = "child_session"
    parent_session_id: str
    title: str | None = None
    task_summary: str | None = None
    tool: str | None = None
    session_name: str | None = None
    kind: str = "sub_agent"
    created_at: int
    updated_at: int
    agent_id: str | None = None
    agent_name: str | None = None
    current_task_id: str | None = None
    current_task_status: str | None = None
    busy: bool = False
    labels: dict[str, str] = Field(default_factory=dict)
    last_task_error: dict[str, str] | None = None
    last_message_preview: str | None = None
    pending_elicitations_count: int = 0
    routed_model: str | None = None
    routing_decision_id: str | None = None
    depth: int | None = None


# ── Responses ───────────────────────────────────────────────────


class ErrorResponse(BaseModel):
    """
    The body every failed request carries: a single ``error`` object.

    Mirrors what the FastAPI exception handler emits for an
    :class:`~omnigent.errors.OmnigentError`, so documented error responses
    and the runtime envelope stay the same shape.

    :param error: Machine-readable detail about the failure.
    """

    error: ErrorDetail


class CreateResponseRequest(BaseModel):
    """
    Internal request body the harness scaffold builds for each turn.

    Originally the ``POST /v1/responses`` request schema; that route
    was removed but the harness scaffold still synthesizes this shape
    internally to drive an executor turn.

    :param model: Agent name to invoke, e.g.
        ``"research-agent"``. Must match a registered agent.
    :param input: User input — either a plain string (converted
        to a single ``input_text`` block) or a list of content
        blocks, e.g.
        ``[{"type": "input_text", "text": "Hello"}]``.
    :param stream: If ``True``, return an SSE stream instead of
        blocking until completion.
    :param background: If ``True``, the task runs in the
        background and the caller may poll for results.
    :param store: Must be ``True`` (persisted responses). The
        server rejects ``False``.
    :param instructions: Per-request system instructions. Composed
        ADDITIVELY with the agent's own instructions rather than
        replacing them — appended after the agent's text, matching how
        ``omnigent/runtime/prompt.py`` assembles the system prompt and
        what ``docs/AGENT_YAML_SPEC.md`` documents.
    :param previous_response_id: ID of the prior response in the
        conversation thread, e.g. ``"resp_abc123"``. Enables
        multi-turn continuation and steering.
    :param conversation: Explicit conversation reference for
        fork validation. Must match the conversation that owns
        ``previous_response_id``.
    :param reasoning: Reasoning configuration,
        e.g. ``{"effort": "medium"}``.
    :param model_override: Optional per-request LLM model override,
        e.g. ``"openai/gpt-5.4-mini"``. Distinct from ``model``
        (agent name). Substitutes for the spec's ``llm.model`` for
        this single request. Drives the REPL's ``/model`` command.
    :param context_management: Compaction strategy objects,
        e.g. ``[{"type": "compaction", ...}]``.
    :param temperature: Ignored — agent controls this. Silently
        dropped.
    :param top_p: Ignored — agent controls this. Silently
        dropped.
    :param tools: Optional list of client-specified tools in standard
        OpenAI function format. When the LLM invokes one, the
        ``function_call`` output items are returned to the caller (the
        response completes) rather than being executed server-side. The
        caller handles execution and continues via
        ``previous_response_id``. Returns 400 if any entry is malformed
        or missing ``function.name``, e.g.
        ``[{"type": "function", "function": {"name": "get_weather",
        "description": "...", "parameters": {...}}}]``.
    :param tool_choice: Ignored — agent controls this. Silently
        dropped.
    :param max_output_tokens: Output token cap, e.g. ``32``.
        Executors that support a cap apply it; others ignore it.
    :param frequency_penalty: Ignored — agent controls this.
        Silently dropped.
    :param presence_penalty: Ignored — agent controls this.
        Silently dropped.
    :param parallel_tool_calls: Ignored — agent controls this.
        Silently dropped.
    :param max_tool_calls: Ignored — agent controls this.
        Silently dropped.
    :param top_logprobs: Ignored — agent controls this. Silently
        dropped.
    """

    # Optional when previous_response_id is set; server resolves the agent
    # from the prior task. Required for fresh conversations (no prior task).
    model: str | None = None
    # Heterogeneous content blocks (input_text, input_image, input_file)
    # or a plain string shorthand; shape varies by block type.
    input: str | list[dict[str, Any]]
    stream: bool = False
    background: bool = False
    store: bool = True
    instructions: str | None = None
    previous_response_id: str | None = None
    # Correlation id for a mid-turn injection (RUNNER_MESSAGE_INGEST.md
    # Part B). Stamped by the runner when it forwards a buffered message
    # as a live injection; echoed back by the executor adapter in an
    # ``injection.consumed`` marker once the executor actually consumes
    # the message, so the runner can drop the buffered copy and not
    # re-deliver it in a continuation turn. ``None`` for fresh turns.
    injection_id: str | None = None
    # Server-side identity of the native web input, independent of native transcript matching.
    input_stable_id: str | None = None
    pending_id: str | None = None
    delivery_attempt_id: str | None = None
    input_enqueued_at_ms: int | None = None
    # Runner-validated authorization for one delivery, separate from user content/history.
    authorized_native_shell_command: str | None = None
    conversation: ConversationRef | None = None
    # Reasoning config, e.g. {"effort": "low"|"medium"|"high"}
    reasoning: dict[str, str] | None = None
    # Per-request LLM model override (distinct from ``model``, which
    # carries the agent name). See class docstring for semantics.
    model_override: str | None = None
    # Compaction strategy objects, e.g. [{"type": "compaction", ...}]
    context_management: list[dict[str, Any]] | None = None
    # Ignored fields — agent controls these; silently dropped.
    # Typed loosely because we only need to accept and discard them.
    temperature: float | None = None
    top_p: float | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: dict[str, Any] | str | None = None
    max_output_tokens: int | None = None
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    parallel_tool_calls: bool | None = None
    max_tool_calls: int | None = None
    top_logprobs: int | None = None

    @model_validator(mode="after")
    def _require_model_for_new_conversations(self) -> CreateResponseRequest:
        """
        Enforce that ``model`` is provided when starting a fresh conversation.

        When ``previous_response_id`` is not set the server has no prior task
        from which to resolve the agent, so ``model`` is required. Omitting it
        produces a 422 at the API boundary rather than a cryptic runtime error
        deep in the route handler.

        :returns: ``self`` unchanged when the invariant holds.
        :raises ValueError: When ``model`` is ``None`` and
            ``previous_response_id`` is not set.
        """
        if self.model is None and not self.previous_response_id:
            raise ValueError("model is required when previous_response_id is not set")
        return self


class ToolResult(BaseModel):
    """
    A single tool result submitted by the client via PATCH.

    :param call_id: The tool call ID that this result
        corresponds to, e.g. ``"call_abc123"``.
    :param output: The tool's string output,
        e.g. ``'["paper1.pdf", "paper2.pdf"]'``.
    """

    call_id: str
    output: str


class ElicitationResult(BaseModel):
    """
    Consumer reply to an outstanding elicitation.

    Field names + semantics mirror MCP's ``ElicitResult`` verbatim.
    Omnigent clients deliver this shape inside the session-scoped
    ``approval`` event body, alongside the ``elicitation_id``
    correlation key.

    :param action: User action per MCP semantics. ``"accept"`` =
        approved (form submitted / confirmation given).
        ``"decline"`` = explicit refusal. ``"cancel"`` = dismissed
        without an explicit choice (also the verdict the server
        synthesizes on elicitation timeout).
    :param content: Form data when ``action == "accept"`` and the
        ``requestedSchema`` had fields. ``None`` (or omitted) for
        binary approve/reject elicitations and for ``decline`` /
        ``cancel`` actions. Values are restricted to JSON scalars
        and string lists per the MCP spec.
    :param meta: Optional MCP result metadata. Codex uses
        ``_meta.persist`` to distinguish one-time, session-scoped,
        and persistent MCP tool approvals.
    """

    action: Literal["accept", "decline", "cancel"]
    # ``str | int | float | bool | list[str] | None`` mirrors MCP's
    # ElicitResult.content value type — keep them aligned so an MCP
    # client can bridge to our endpoint without translation.
    content: dict[str, str | int | float | bool | list[str] | None] | None = None
    meta: dict[str, Any] | None = Field(default=None, alias="_meta")

    # ``_meta`` must serialize under its alias so the verdict survives the
    # resolve route's dump -> re-validate round-trip, but an unset ``_meta``
    # must not appear at all: hook replies are compared verbatim.
    model_config = ConfigDict(serialize_by_alias=True)

    @model_serializer(mode="wrap")
    def _omit_unset_meta(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Drop ``_meta`` when unset, keeping other ``None`` fields intact."""
        data = handler(self)
        if self.meta is None:
            data.pop("_meta", None)
            data.pop("meta", None)
        return data


# ── Sessions (/v1/sessions) ────────────────────────────────────


class SessionEventInput(BaseModel):
    """
    A single client-submitted event/input item for a session.

    Used both as an element of ``initial_items`` on session
    creation and as the body of ``POST /v1/sessions/{id}/events``.
    Carries a discriminator (``type``) and a free-form ``data``
    payload whose shape is interpreted by the route layer based
    on ``type`` (e.g. user message, function-call output,
    approval, interrupt).

    :param model_override: Optional per-event LLM model override
        used when this event starts a fresh agent turn. Distinct
        from the session's bound agent; it substitutes for the
        agent spec's ``llm.model`` for that turn.
    :param type: Discriminator for the event/input kind, e.g.
        ``"message"``, ``"function_call_output"``, ``"interrupt"``.
    :param data: Type-specific payload. Shape varies by ``type``;
        for ``"message"`` this looks like
        ``{"role": "user", "content": [{"type": "input_text",
        "text": "Hello"}]}``. For ``"interrupt"`` this is
        typically ``{}``.
    :param tools: Optional OpenAI function-tool dicts registered
        when this event creates a new task. Mirrors
        :attr:`CreateResponseRequest.tools`, e.g. ``[{"type":
        "function", "function": {"name": "get_weather",
        "description": "...", "parameters": {...}}}]``. Ignored
        when the event steers into an active task: that task's
        tools are fixed at start time.
    :param created_by: Optional internal attribution actor for runner-
        originated events that are triggered by a prior human turn.
    :param workflow_run_id: Optional plan-entry ID limiting a user message to
        that workflow run. A superseded run is rejected with HTTP 409.
    """

    type: str
    # Heterogeneous payload; route layer validates the shape per ``type``.
    # Defaults to {} for payload-less control events (interrupt,
    # stop_session); item-typed events still fail loud per-type.
    data: dict[str, Any] = Field(default_factory=dict)
    model_override: str | None = None
    tools: list[dict[str, Any]] | None = None
    created_by: str | None = None
    workflow_run_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")

    @field_validator("data")
    @classmethod
    def reject_framework_blocks(cls, data: dict[str, Any]) -> dict[str, Any]:
        reject_authored_framework_notices(data)
        return data


class SessionStartupInput(SessionEventInput):
    """A first user input the server accepts durably before provisioning a host."""

    @model_validator(mode="after")
    def _validate_startup_input(self) -> Self:
        from omnigent.entities.conversation import MessageData

        if self.type not in ("message", "slash_command"):
            raise ValueError("initial_input must be a message or skill invocation")
        if self.created_by is not None:
            raise ValueError("initial_input attribution comes from the authenticated creator")
        if self.type == "message":
            message = MessageData.model_validate(self.data)
            if message.role != "user":
                raise ValueError("initial_input must be a user message")
        elif (
            self.data.get("kind") != "skill"
            or not isinstance(self.data.get("name"), str)
            or not self.data["name"].strip()
            or not isinstance(self.data.get("arguments", ""), str)
        ):
            raise ValueError("initial_input slash_command requires a skill name and arguments")
        return self


class SessionGitOptions(BaseModel):
    """
    Git worktree options for ``POST /v1/sessions``.

    Requires ``host_id`` to be set (and therefore ``workspace``, which
    is interpreted as the source repository directory). Two modes,
    selected by ``existing_worktree``:

    - **create** (default): the server creates a git worktree on the
      host for a new branch and starts the runner in that worktree
      instead of the picked directory.
    - **bind** (``existing_worktree=True``): ``workspace`` already IS a
      pre-existing worktree; no worktree is created. ``branch_name`` is
      recorded as the session's ``git_branch`` for display and opt-in
      cleanup, and ``base_branch`` must not be set.

    See designs/SESSION_GIT_WORKTREE.md.

    :param branch_name: In create mode, the new branch to create and
        check out, e.g. ``"feature/login"``. In bind mode, the branch
        already checked out in the existing worktree. Validated against
        git ref-format rules; invalid names fail with ``invalid_input``.
    :param base_branch: Optional base ref to branch from, e.g.
        ``"main"`` or ``"origin/main"``. ``None`` branches from the
        source repository's current ``HEAD``. Create mode only —
        invalid with ``existing_worktree``.
    :param existing_worktree: When ``True``, bind to the pre-existing
        worktree at ``workspace`` instead of creating one (see above).
    :param existing_branch: When ``True``, ``branch_name`` already
        exists and the host checks it out into a fresh worktree (the
        deleted-worktree recreate path) instead of creating a new
        branch. Create mode only; invalid with ``existing_worktree``
        and with ``base_branch`` (an existing branch has no base to
        fork).
    """

    branch_name: str
    base_branch: str | None = None
    existing_worktree: bool = False
    existing_branch: bool = False

    @model_validator(mode="after")
    def _check_existing_worktree(self) -> SessionGitOptions:
        """Reject incoherent mode combinations (422).

        ``base_branch`` selects the ref a *new* branch forks from; it is
        meaningless when binding to a worktree that already exists or
        when checking out an existing branch. ``existing_worktree`` and
        ``existing_branch`` are distinct modes and cannot combine.

        :returns: The validated instance.
        :raises ValueError: If the flags combine incoherently.
        """
        if self.existing_worktree and self.base_branch is not None:
            raise ValueError("base_branch cannot be set when existing_worktree is true")
        if self.existing_branch and self.base_branch is not None:
            raise ValueError("base_branch cannot be set when existing_branch is true")
        if self.existing_branch and self.existing_worktree:
            raise ValueError("existing_branch and existing_worktree cannot both be true")
        return self


# Upper bound on repositories a single managed session may clone. Generous for
# the realistic multi-repo case (a handful) while bounding three things a larger
# set would grow: the sandbox's parallel git-clone fan-out on a small node, the
# per-repo relaunch labels (one each, carried in every session snapshot), and an
# abusive request.
# ponytail: bump this one constant if larger repo sets ever need supporting.
_MAX_MANAGED_WORKSPACES = 10
# Shape of a server-minted host id (``uuid.uuid4().hex``); a managed create's
# ``host_id`` must match it.
_MANAGED_HOST_ID_RE = re.compile(r"[0-9a-f]{32}")


class _SandboxProfileSelection(BaseModel):
    sandbox_profile_id: str | None = Field(default=None, min_length=1, max_length=64)
    sandbox_profile_revision: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def _check_sandbox_profile_selection(self) -> Self:
        if self.sandbox_profile_revision is not None and self.sandbox_profile_id is None:
            raise ValueError("sandbox_profile_revision requires sandbox_profile_id")
        if self.sandbox_profile_id is not None:
            if getattr(self, "host_type", None) != "managed":
                raise ValueError("sandbox_profile_id requires host_type 'managed'")
            if getattr(self, "parent_session_id", None) is not None:
                raise ValueError("Child sessions inherit their parent's sandbox profile")
        return self


class _SessionCreateRequestBase(_SandboxProfileSelection):
    """
    JSON request body for ``POST /v1/sessions``.

    Creates a new session bound to an existing agent (looked up by
    durable agent ID, NOT name) and optionally seeds its input queue.

    The Alpha runner-state bundled create flow adds a multipart shape
    to the same endpoint; this JSON body remains the existing
    session-create contract for clients that already uploaded an agent.

    :param agent_id: Durable identifier of the agent to bind,
        e.g. ``"ag_abc123"``. Must match a registered agent.
    :param initial_items: Initial queued events/inputs, typically a
        single user ``"message"``.
    :param workflow_id: Saved workflow to copy into the session journal before
        any initial input runs. Requires an owned workflow with a saved plan.
    :param title: Optional human-readable title for the session,
        e.g. ``"debugging auth flow"``.
    :param labels: Initial guardrails labels to set on the session.
    :param parent_session_id: Parent session for sub-agent spawns.
        When set, the server inherits the parent's ``runner_id``
        affinity and sets ``parent_conversation_id`` on the child
        conversation. ``None`` for top-level sessions.
    :param sub_agent_name: For sub-agent sessions, the sub-agent
        type name within the parent's spec tree, e.g.
        ``"summarizer"``. The runner uses this to load the correct
        sub-spec instead of the parent's. ``None`` for top-level.
    :param host_type: How the session's host is obtained.
        ``"external"`` (the default, and the pre-existing behavior):
        the session runs on a host the caller manages — either a
        host they registered via ``omnigent host`` (pass
        ``host_id``) or a caller-managed runner (no ``host_id``).
        ``"managed"``: the SERVER provisions a sandbox host from its
        ``sandbox:`` config and binds the session to it —
        ``host_id`` and ``workspace`` must NOT be set (the server
        chooses both). Provisioning happens in the BACKGROUND: the
        create returns immediately with ``host_id`` / ``workspace``
        still null, and they appear on the session snapshot once
        the sandbox host registers. A message posted before then
        waits for the launch to settle instead of failing with
        "no runner bound".
    :param host_id: Optional host to launch the runner on, e.g.
        ``"host_a1b2c3d4..."``. When set, the server triggers the
        host launch flow (generate binding token, write runner_id,
        send launch frame). ``None`` for CLI-initiated sessions.
        With ``host_type: "managed"`` it instead names the NEW sandbox
        host: 32 lowercase hex characters (the shape of
        ``uuid.uuid4().hex``), so the caller can route the create, and
        every request after it, by that id from the start. Send it only
        when ``GET /v1/info`` reports ``request_managed_sandbox_host_id``;
        older servers reject it. The server
        registers the host under it and records it in the
        ``omnigent.sandbox.requested_host_id`` label, since the
        session's ``host_id`` stays null until the host binds. ``None``
        lets the server mint one. Not with
        ``parent_session_id`` (a child runs on its parent's host). An id
        naming an existing host, or sharing its ``managed-<first 8 hex>``
        name with one of the caller's hosts, fails with ``409``.
    :param sandbox_provider: Which configured sandbox provider to
        provision on, e.g. ``"modal"`` — one of the names ``GET /v1/info``
        reports in ``sandbox_providers``. Only valid with
        ``host_type: "managed"``; ``None`` takes the server's first.
    :param workspace: Where the session works. For external hosts:
        an absolute path on the host where the runner should start,
        e.g. ``"/Users/corey/universe/src/foo"``. Required when
        ``host_id`` is set; the server validates that the path
        exists, falls within the agent's ``os_env.cwd`` boundary,
        and contains any subdirectory the agent expects (per
        designs/SESSION_WORKSPACE_SELECTION.md). Tilde paths
        (``~/foo``) and relative paths are rejected — the server
        does not expand ``~``. Optional for CLI-initiated sessions
        that record their starting cwd for display. For
        ``host_type: "managed"``: optionally a git repository URL
        with a ``#<branch>`` fragment, e.g.
        ``"https://github.com/org/repo#main"`` or
        ``"git@github.com:org/repo.git"`` — the server clones it
        inside the sandbox and the cloned directory becomes the
        stored session workspace (paths are rejected; ``None``
        gives an empty server-created workspace).
    :param workspaces: ``host_type: "managed"`` only — clone SEVERAL
        repositories into one sandbox. A list of git repository URLs
        (each optionally ``#<branch>``), same grammar as ``workspace``.
        The server clones them in parallel as siblings under the
        sandbox workspace; the agent starts in that parent directory
        (or, when the list has exactly one entry, directly inside that
        repo — matching single-``workspace`` behaviour). Mutually
        exclusive with ``workspace``; ``None`` or ``[]`` means no repo.
    :param git: Optional git worktree options. When set, the server
        creates a worktree for a new branch on the host and starts
        the runner in it; ``workspace`` is then interpreted as the
        source repository directory. Requires ``host_id``. ``None``
        starts the runner directly in ``workspace``. See
        designs/SESSION_GIT_WORKTREE.md.
    :param terminal_launch_args: Optional pass-through CLI args for a
        native terminal wrapper (claude / codex), e.g.
        ``["--permission-mode", "bypassPermissions"]`` (the web UI's
        permission-mode selector). Set at create-time so the runner has
        them on the session row before it auto-launches the terminal.
        Bounds (count / length) are validated server-side. ``None`` for
        non-native sessions. Mirrors the multipart create path
        (:class:`SessionCreateMetadata`). See
        designs/NATIVE_RUNNER_SERVER_LAUNCH.md.
    :param permission_mode: Optional native permission mode for the new
        session's harness, e.g. ``"approve-for-me"`` for Codex, which the
        server turns into launch args. Set by ``sys_session_create``. Modes
        that skip approval are refused, and it can't be combined with
        ``terminal_launch_args`` or ``sub_agent_name``. ``None`` keeps the
        agent's default.
    :param model_override: Optional per-session LLM model override to
        persist at create time, e.g. ``"databricks-claude-sonnet-4-6"``.
        Set by ``sys_session_send``'s per-dispatch ``model`` arg so the
        value is on the session row before the runner launches the
        harness (native CLIs read it as ``--model`` at terminal launch;
        SDK harnesses via the spawn env). Validated server-side against
        a conservative model-id charset. ``None`` = harness default.
    :param reasoning_effort: Optional per-session reasoning-effort
        override to persist at create time, e.g. ``"high"``. Set by the
        web UI's new-chat model/effort picker (claude-native today) so
        the value is on the session row before the runner launches the
        harness — native Claude Code reads it as ``--effort`` at terminal
        launch; SDK harnesses via the spawn env. Validated server-side
        against the shared effort vocabulary; provider-specific support
        is enforced downstream at launch. ``None`` = harness default.
        Mirrors the multipart create path (:class:`SessionCreateMetadata`).
    :param cost_control_mode_override: Optional per-session
        cost-control switch to persist at create time: ``"on"``
        activates the spec's configured cost-control mode, ``"off"``
        disables cost control for this session. ``None`` (the
        default) defers to the spec default. Set by the web UI's
        new-session "Cost Optimized" option; read by the cost-control
        advisor pipeline at turn start.
    :param subagent_routing_override: Optional per-session
        subagent-routing switch to persist at create time: ``"on"``
        routes subagent spawns, ``"off"`` leaves them unrouted.
        ``None`` (the default) lets the create route stamp ``"on"``
        when the session starts on Smart Routing, and otherwise leaves
        the session on Default. An explicit value always wins. Mutable
        mid-session via ``PATCH /v1/sessions/{id}``.
    :param harness_override: Optional per-session brain-harness
        override to persist at create time, e.g. ``"pi"`` or
        ``"openai-agents"``. Set by the web UI's new-chat harness
        picker; the runner uses it instead of the agent spec's
        ``executor.config.harness`` when spawning the harness for
        this session. Validated server-side: must canonicalize into
        ``OMNIGENT_HARNESSES`` and the bound agent must be an
        ``executor.type: omnigent`` spec. ``None`` (the default) uses
        the spec's declared harness. Create-time only — there is no
        PATCH path, since the harness process spawns on the first
        turn.
    :param automatic_approval: Whether a top-level session starts in its
        harness's automatic-review mode (Claude Code ``auto``, Codex
        ``approve-for-me``, Cursor ``auto-review``, Devin ``smart``), applied
        after the harness is resolved. ``None`` (the default) turns it on only
        for a Smart Routing create, in the routed harness's mode, and ``true``
        asks for it on any other create. ``false`` starts a Smart Routing create
        in the routed harness's explicit manual mode (Claude Code ``default``,
        Codex ``ask-for-approval``; harnesses without such a flag keep their
        default) and changes nothing on any other create.
        ``terminal_launch_args``, ``permission_mode`` and an agent spec's own
        mode win. Ignored for child, worker, automation and Factory role
        sessions, which keep their own permission rules, and for harnesses
        without such a mode. A CLI that refuses the mode at launch, as Claude
        Code does when its settings turn auto mode off, starts in its default.
    :param smart_routing_message: The user's first-message text, used to
        route the harness at create time. Only read on the top-level
        Smart Routing path (``harness_override: "auto"`` on a native
        wrapper agent), where the terminal launches as soon as the
        session row exists and so the harness must be decided before it.
        Routing-only: not persisted or dispatched — the client sends the
        real message after the create returns. ``None`` everywhere else,
        including the bundle-agent auto path, which routes on the first
        message event instead.
    """

    inference_configuration_revision: str | None = None

    # Declared here, in the legacy field position, so validation errors keep
    # main's ordering. Concrete public models narrow the wire type below.
    agent_id: Any
    project_id: str | None = None
    # A role in a Factory project to start this session as; ignored where Factory is off.
    project_identity_id: str | None = None
    initial_items: list[SessionEventInput] = Field(default_factory=list)
    initial_input: SessionStartupInput | None = None
    workflow_id: str | None = None
    mcp_registry_services: list[McpRegistryServiceId] = Field(
        default_factory=list, max_length=MAX_MCP_REGISTRY_SERVICES
    )
    title: str | None = Field(default=None, max_length=USER_SESSION_TITLE_MAX_CHARS)
    labels: dict[str, str] = Field(default_factory=dict)
    sibling_source_id: str | None = None
    parent_session_id: str | None = None
    sub_agent_name: str | None = None
    host_type: Literal["external", "managed"] = "external"
    host_id: str | None = None
    # A managed create's ``host_id``, moved here at validation so ``host_id``
    # keeps meaning the caller's existing host everywhere downstream.
    requested_host_id: SkipJsonSchema[str | None] = None
    sandbox_provider: str | None = None
    workspace: str | None = None
    workspaces: list[str] | None = None
    git: SessionGitOptions | None = None
    terminal_launch_args: list[str] | None = None
    permission_mode: str | None = Field(default=None, min_length=1, max_length=64)
    automatic_approval: Annotated[bool, Strict()] | None = None
    model_override: str | None = None
    reasoning_effort: str | None = None
    cost_control_mode_override: str | None = None
    subagent_routing_override: str | None = None
    harness_override: str | None = None
    smart_routing_message: str | None = None

    @model_validator(mode="after")
    def _check_startup_input(self) -> Self:
        if self.initial_input is not None and (self.host_type != "managed" or self.initial_items):
            raise ValueError(
                "initial_input requires host_type=managed "
                "and cannot be combined with initial_items"
            )
        return self

    @model_validator(mode="after")
    def _check_git_requires_host(self) -> Self:
        """
        Reject ``git`` without ``host_id`` at validation time.

        Worktree creation runs on a host (the server has no
        filesystem), so ``git`` is meaningless without ``host_id``.
        Failing here returns 422 instead of letting the request reach
        the worktree path and fail late.

        :returns: The validated instance.
        :raises ValueError: If ``git`` is set but ``host_id`` is not.
        """
        if self.git is not None and self.host_id is None and self.project_id is None:
            raise ValueError("git worktree creation requires host_id")
        return self

    @model_validator(mode="before")
    @classmethod
    def _move_managed_host_id(cls, data: Any) -> Any:
        """
        Move a managed create's ``host_id`` into ``requested_host_id``.

        :param data: The raw request body.
        :returns: The body, with a managed ``host_id`` moved.
        """
        if (
            isinstance(data, dict)
            and data.get("host_type") == "managed"
            and data.get("host_id") is not None
        ):
            return {**data, "host_id": None, "requested_host_id": data["host_id"]}
        return data

    @model_validator(mode="after")
    def _check_managed_host_fields(self) -> Self:
        """
        Enforce the per-``host_type`` workspace and host-id contract.

        A managed session's host is provisioned by the server, so its
        ``host_id`` (already moved to ``requested_host_id``) can only name
        the new host. Its ``workspace``, when given, must be a git
        repository URL (optionally ``#<branch>``) the server clones
        into the sandbox — a path points at nothing in a sandbox that
        doesn't exist yet. Conversely, a repository-URL workspace on
        an external host is rejected: there, ``workspace`` is an
        absolute path on the host. Failing at validation returns a
        422 with the field named instead of silently ignoring the
        caller's intent.

        :returns: The validated instance.
        :raises ValueError: On a malformed managed ``host_id`` (or one on
            a child create), a managed
            workspace/workspaces that isn't a valid repository URL,
            ``workspace`` and ``workspaces`` set together, too many
            ``workspaces``, or an external repository-URL workspace.
        """
        # Lazy import: schemas is imported by nearly every module, so
        # pulling the (FastAPI/click-importing) managed-hosts module in
        # at module scope would risk import cycles.
        from omnigent.server.managed_hosts import is_repo_workspace, parse_repo_workspace

        if self.host_type == "managed":
            if self.requested_host_id is not None and not _MANAGED_HOST_ID_RE.fullmatch(
                self.requested_host_id
            ):
                raise ValueError(
                    "host_type 'managed' takes a host_id of 32 lowercase hex characters"
                )
            if self.requested_host_id is not None and self.parent_session_id is not None:
                raise ValueError(
                    "host_id does not apply to a managed child session; "
                    "it runs on its parent's host"
                )
            if self.workspace is not None and self.workspaces is not None:
                raise ValueError(
                    "set either 'workspace' (one repository) or 'workspaces' "
                    "(several) for host_type 'managed', not both"
                )
            if self.workspaces is not None and len(self.workspaces) > _MAX_MANAGED_WORKSPACES:
                raise ValueError(
                    f"host_type 'managed' takes at most {_MAX_MANAGED_WORKSPACES} "
                    f"repositories in 'workspaces' (got {len(self.workspaces)})"
                )
            for candidate in self.managed_repo_workspaces():
                try:
                    parse_repo_workspace(candidate)
                except ValueError as exc:
                    raise ValueError(
                        "host_type 'managed' takes git repository URLs "
                        f"(optionally '#<branch>') as workspace(s): {exc}"
                    ) from exc
            return self
        if self.requested_host_id is not None:
            raise ValueError("requested_host_id only applies to host_type 'managed'")
        if self.sandbox_provider is not None:
            raise ValueError(
                "sandbox_provider only applies to host_type 'managed' — "
                "external hosts are not server-provisioned"
            )
        if self.workspaces:
            raise ValueError(
                "'workspaces' (multi-repo clone) requires host_type 'managed' — "
                "external hosts take a single absolute path in 'workspace'"
            )
        if self.workspace is not None and is_repo_workspace(self.workspace):
            raise ValueError(
                "a repository-URL workspace requires host_type 'managed' — "
                "external hosts take an absolute path on the host"
            )
        return self

    def managed_repo_workspaces(self) -> list[str]:
        """
        The managed session's repository workspaces as a normalized list.

        ``workspaces`` when given, else the single ``workspace`` as a
        one-element list, else empty. ``workspace`` and ``workspaces``
        are mutually exclusive (:meth:`_check_managed_host_fields`), so at
        most one source is populated. Meaningful only for
        ``host_type: "managed"`` (an external ``workspace`` is a host path,
        not a repo URL); callers gate on that.

        :returns: Raw repository-URL strings (each optionally
            ``#<branch>``); empty for an empty sandbox workspace.
        """
        if self.workspaces:
            return list(self.workspaces)
        if self.workspace is not None:
            return [self.workspace]
        return []


class SessionCreateRequest(_SessionCreateRequestBase):
    """Legacy create shape, preserving required-string ``agent_id``."""

    agent_id: str


class ProjectSessionCreateRequest(_SessionCreateRequestBase):
    """Project-opted create shape whose agent may be filled by the server.

    The public legacy :class:`SessionCreateRequest` deliberately keeps
    ``agent_id`` required so requests without ``project_id`` retain their exact
    validation and OpenAPI contract.
    """

    agent_id: str | None = None


SessionCreateInput = SessionCreateRequest | ProjectSessionCreateRequest


class SessionCreateMetadata(_SandboxProfileSelection):
    """
    Metadata JSON part for multipart ``POST /v1/sessions``.

    The uploaded agent tarball supplies the agent spec. This JSON
    part carries only session-level metadata so request metadata
    cannot disagree with the agent bundle.

    :param title: Optional human-readable title for the session,
        e.g. ``"debugging auth flow"``.
    :param labels: Initial guardrails labels to set on the
        session. Empty dict (the default) starts with no labels.
    :param reasoning_effort: Optional per-session reasoning-effort
        hint. Accepted metadata values are ``"none"``,
        ``"minimal"``, ``"low"``, ``"medium"``, ``"high"``,
        ``"xhigh"``, ``"max"``, and ``"ultra"``. Provider-specific support is
        validated when a turn executes. ``None`` means use the agent
        default.
    :param model_override: Optional per-session LLM model override, e.g.
        ``"databricks-claude-sonnet-4-6"``; the same session-level field as
        the JSON create's ``model_override``, so the bundle's model stays
        its default. Validated against the shared model-id charset.
        ``None`` means use the agent default.
    :param host_id: Optional host to launch the runner on, e.g.
        ``"host_a1b2c3d4..."``. When set, the server generates a
        binding token, writes the expected runner_id to the session
        row, and sends a ``host.launch_runner`` frame to the host.
        ``None`` for CLI-initiated sessions where the caller
        manages runner spawning. With ``host_type: "managed"`` it
        instead names the NEW sandbox host (32 lowercase hex, as on
        the JSON create) and is moved to ``requested_host_id``.
    :param workspace: Absolute path on the host where the runner
        should start, e.g. ``"/Users/corey/universe/src/foo"``.
        Required when ``host_id`` is set; validated against the
        uploaded agent's ``os_env.cwd`` boundary at session create
        (per designs/SESSION_WORKSPACE_SELECTION.md). Optional
        otherwise.
    :param workspaces: Repository URLs to clone into a managed sandbox.
    :param git: Optional external-host worktree creation or binding options.
    :param terminal_launch_args: Optional pass-through CLI args for a
        native terminal wrapper (claude / codex), e.g.
        ``["--dangerously-skip-permissions"]``. Set at create-time so
        the runner has them before it boots. Bounds (count / length)
        are validated server-side. ``None`` for non-native sessions.
        See designs/NATIVE_RUNNER_SERVER_LAUNCH.md.
    :param parent_session_id: Optional parent session id, e.g.
        ``"conv_abc123"``. When set, the new session is created as a
        sub-agent child of that session (``kind="sub_agent"``) and
        inherits the parent's runner binding for co-location. The
        caller must have READ access to the parent. ``None``
        creates a top-level session.
    :param host_type: How the session's host is obtained — ``"external"``
        (the default: the caller manages the runner, e.g. a local
        ``omnigent run``) or ``"managed"`` (the server provisions a
        sandbox host). The uploaded bundle's session-scoped agent runs
        on the provisioned sandbox; its spec is fetched by the managed
        runner over its tunnel, same as any session-scoped agent.
    :param sandbox_provider: Which configured sandbox provider to
        provision on ``host_type: "managed"`` (one of the server's
        ``sandbox_providers``); ``None`` takes the server's first. Only
        valid with ``host_type: "managed"``.
    """

    inference_configuration_revision: str | None = None

    mcp_registry_services: list[McpRegistryServiceId] = Field(
        default_factory=list, max_length=MAX_MCP_REGISTRY_SERVICES
    )

    title: str | None = Field(default=None, max_length=USER_SESSION_TITLE_MAX_CHARS)
    project_id: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    reasoning_effort: str | None = None
    model_override: str | None = None
    host_id: str | None = None
    # A managed create's ``host_id``, moved here at validation (mirrors SessionCreateRequest).
    requested_host_id: SkipJsonSchema[str | None] = None
    workspace: str | None = None
    workspaces: list[str] | None = None
    git: SessionGitOptions | None = None
    terminal_launch_args: list[str] | None = None
    sibling_source_id: str | None = None
    parent_session_id: str | None = None
    host_type: Literal["external", "managed"] = "external"
    sandbox_provider: str | None = None

    model_config = ConfigDict(extra="forbid")

    initial_input: SessionStartupInput | None = None

    @model_validator(mode="after")
    def _check_startup_input(self) -> Self:
        if self.initial_input is not None and self.host_type != "managed":
            raise ValueError("initial_input requires host_type=managed")
        return self

    @model_validator(mode="before")
    @classmethod
    def _move_managed_host_id(cls, data: Any) -> Any:
        """
        Move a managed create's ``host_id`` into ``requested_host_id``.

        :param data: The raw metadata object.
        :returns: The metadata, with a managed ``host_id`` moved.
        """
        if (
            isinstance(data, dict)
            and data.get("host_type") == "managed"
            and data.get("host_id") is not None
        ):
            return {**data, "host_id": None, "requested_host_id": data["host_id"]}
        return data

    @model_validator(mode="after")
    def _check_managed_bundle_fields(self) -> SessionCreateMetadata:
        """
        Enforce the multipart per-``host_type`` contract.

        Mirrors :meth:`SessionCreateRequest._check_managed_host_fields`
        for the bundle-upload path: a managed session's host is
        server-provisioned, so a caller-supplied ``host_id`` contradicts
        it, and a managed ``workspace`` (when given) must be a git
        repository URL (optionally ``#<branch>``) the server clones into
        the sandbox — a filesystem path points at nothing in a sandbox
        that doesn't exist yet. ``sandbox_provider`` only applies to a
        managed host. A repository-URL workspace on an external host is
        rejected symmetrically.

        :returns: The validated instance.
        :raises ValueError: On ``"managed"`` + ``host_id``, a managed
            workspace that isn't a valid repository URL, ``sandbox_provider``
            without ``"managed"``, or an external repository-URL workspace.
        """
        # Lazy import: schemas is imported nearly everywhere, so pulling
        # the FastAPI/click-importing managed-hosts module in at module
        # scope would risk import cycles.
        from omnigent.server.managed_hosts import is_repo_workspace, parse_repo_workspace

        if self.host_type == "managed":
            if self.requested_host_id is not None and not _MANAGED_HOST_ID_RE.fullmatch(
                self.requested_host_id
            ):
                raise ValueError(
                    "host_type 'managed' takes a host_id of 32 lowercase hex characters"
                )
            if self.requested_host_id is not None and self.parent_session_id is not None:
                raise ValueError(
                    "host_id does not apply to a managed child session; "
                    "it runs on its parent's host"
                )
            if self.git is not None:
                raise ValueError("git worktrees require an existing external host")
            if self.workspace is not None and self.workspaces is not None:
                raise ValueError(
                    "set either 'workspace' (one repository) or 'workspaces' "
                    "(several) for host_type 'managed', not both"
                )
            if self.workspaces is not None and len(self.workspaces) > _MAX_MANAGED_WORKSPACES:
                raise ValueError(
                    f"host_type 'managed' takes at most {_MAX_MANAGED_WORKSPACES} "
                    f"repositories in 'workspaces' (got {len(self.workspaces)})"
                )
            for candidate in self.managed_repo_workspaces():
                try:
                    parse_repo_workspace(candidate)
                except ValueError as exc:
                    raise ValueError(
                        "host_type 'managed' takes a git repository URL "
                        f"(optionally '#<branch>') in each workspace: {exc}"
                    ) from exc
            return self
        if self.requested_host_id is not None:
            raise ValueError("requested_host_id only applies to host_type 'managed'")
        if self.sandbox_provider is not None:
            raise ValueError(
                "sandbox_provider only applies to host_type 'managed' — "
                "external hosts are not server-provisioned"
            )
        if self.workspaces:
            raise ValueError(
                "'workspaces' (multi-repo clone) requires host_type 'managed' — "
                "external hosts take a single absolute path in 'workspace'"
            )
        if self.workspace is not None and is_repo_workspace(self.workspace):
            raise ValueError(
                "a repository-URL workspace requires host_type 'managed' — "
                "external hosts take an absolute path on the host"
            )
        if self.git is not None and self.host_id is None:
            raise ValueError("git worktree creation requires host_id")
        return self

    def managed_repo_workspaces(self) -> list[str]:
        if self.workspaces:
            return list(self.workspaces)
        if self.workspace is not None:
            return [self.workspace]
        return []


class CreatedSessionResponse(BaseModel):
    """
    Response body for multipart ``POST /v1/sessions``.

    :param session_id: Identifier of the newly created session,
        e.g. ``"conv_abc123"``.
    :param agent_id: Identifier of the session-scoped agent created
        from the uploaded bundle, e.g. ``"ag_abc123"``.
    :param agent_name: Agent name loaded from the uploaded bundle's
        spec, e.g. ``"code-assistant"``.
    """

    session_id: str
    agent_id: str
    agent_name: str


class SessionLabelsResponse(BaseModel):
    """
    Lightweight response body for ``GET /v1/sessions/{id}/labels``.

    :param id: Session identifier, e.g. ``"conv_abc123"``.
    :param labels: Session-scoped guardrails labels. Empty dict when
        no labels have been written.
    """

    id: str
    labels: dict[str, str] = Field(default_factory=dict)


class SandboxStatus(BaseModel):
    """
    Managed-sandbox launch progress for a ``host_type="managed"`` session.

    Carried on the session snapshot only while the session's
    background sandbox launch is in flight or has failed; ``None``
    for sessions without a managed launch and once the launch
    succeeds (the session then looks like any host-bound session).

    :param stage: Current launch stage, e.g. ``"provisioning"`` —
        one of :data:`SandboxLaunchStage`, in pipeline order:
        ``provisioning`` (creating the sandbox; ``action_required``
        while it also needs the user to act) → ``cloning``
        (cloning the repository workspace; skipped when the session
        has none) → ``starting`` (starting the in-sandbox host) →
        ``connecting`` (launching the agent runner) → ``ready`` /
        ``failed``.
    :param provider: Sandbox provider being launched, or ``None`` when unknown.
    :param details: What the user needs to do when
        ``stage == "action_required"``, e.g. ``"Sign in on your laptop."``.
        ``None`` otherwise.
    :param error: Failure detail when ``stage == "failed"``, e.g.
        ``"managed sandbox launch failed: spend limit reached"``.
        ``None`` otherwise.
    """

    stage: SandboxLaunchStage
    error: str | None = None
    provider: str | None = None
    details: str | None = None


class NativeUsageBaseline(BaseModel):
    """Own-session cumulative usage for resuming a native usage reporter.

    Excludes spawned sessions. Input includes cache reads, matching the native
    usage event contract rather than the display's separate token buckets.
    """

    cumulative_input_tokens: int = Field(default=0, ge=0)
    cumulative_output_tokens: int = Field(default=0, ge=0)
    cumulative_cache_read_input_tokens: int = Field(default=0, ge=0)
    cumulative_cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class SessionFamily(BaseModel):
    id: str
    representative_id: str | None
    representative_title: str | None = None
    pinned: bool = False
    pinned_at: str | None = None


class SessionResponse(BaseModel):
    """
    API representation of a session.

    Returned by ``POST /v1/sessions``, ``GET /v1/sessions/{id}``,
    and ``PATCH /v1/sessions/{id}``.

    :param id: Unique session identifier (also the underlying
        conversation ID), e.g. ``"conv_abc123"``.
    :param agent_id: Durable identifier of the bound agent,
        e.g. ``"ag_abc123"``. Stable across renames of the
        agent.
    :param agent_name: Human-readable name of the bound agent,
        e.g. ``"research-agent"``. Loaded from the agent row at
        snapshot-build time. ``None`` when the agent row cannot
        be found (deleted or orphaned session).
    :param status: Session lifecycle status. One of
        ``"idle"`` (no loop running), ``"running"`` (loop
        executing), ``"waiting"`` (loop parked on background
        work / sub-agents), or ``"failed"`` (terminal failure).
        Read paths collapse ``"waiting"`` -> ``"running"``, because headless
        clients poll this field to tell when a run is done; the literal stays
        a superset so a server that forwards the raw status never 500s.
    :param background_agents: Background agents a finished claude-native
        turn left running, while the session waits on them. :attr:`status`
        still reads ``"running"`` then, so older clients keep treating the run
        as unfinished; clients that know this field show the session as
        waiting, with its composer free. ``None`` otherwise.
    :param waiting: ``True`` while the session's turn has ended but it waits on
        background work, such as sub-agents or workers it started. :attr:`status`
        still reads ``"running"`` then; clients that know this field treat the
        turn as finished, so the composer is free. ``False`` otherwise.
    :param background_task_count: Background shells (claude-native) still
        running as of the last status edge, so a reload re-shows "N shells
        still running" even though the session has settled to ``"idle"``.
        ``None`` (the default / omitted) when no shells are tracked.
    :param background_tasks: Per-shell detail for the running tally above,
        so a reload can restore each shell's description/command. ``None`` when
        none are tracked (or when an older runner reported only the count).
    :param created_at: Unix epoch seconds of creation.
    :param title: Optional human-readable title, e.g.
        ``"debugging auth flow"``. ``None`` when unset.
    :param labels: Session-scoped guardrails labels. Empty dict
        when no labels have been written.
    :param runner_id: Runner currently bound to this session, e.g.
        ``"runner_abc123"``. ``None`` until a client binds one via
        ``PATCH /v1/sessions/{id}``.
    :param host_id: Host that launched (or should launch) the
        runner for this session, e.g. ``"host_a1b2c3d4..."``.
        ``None`` for CLI-initiated sessions.
    :param runner_online: Strict runner liveness — ``True`` iff a
        runner tunnel is currently registered for this session.
        This is the sole reachability signal: ``True`` means the
        client can chat normally. It does **not** fold in
        host-relaunch optimism (a dead runner on a live host reads
        ``False`` here, not ``True``) — the open-session view pairs
        it with ``host_online`` to decide what to show. ``None``
        when the server has no runner liveness lookup wired.
    :param host_online: Whether the session's host tunnel is live
        (status online and fresh within the host liveness TTL).
        ``None`` when the session has no ``host_id`` (CLI/local).
        Used to choose what the open view shows when
        ``runner_online`` is ``False`` — host alive ⇒ "send a
        message to wake the runner"; host dead ⇒ "reconnect /
        fork". The web client also uses it to time releasing sends held
        for an offline host. Never participates in the reachability decision.
    :param host_resumable: Whether this session is bound to a dormant
        managed host the server can wake in place (its provider sets
        :attr:`SandboxLauncher.can_resume`). The open view reads it only
        when ``host_online`` is ``False``, to split a confirmed host-down
        into a recoverable "asleep" state (send a message — the relaunch
        path resumes the sandbox) versus the terminal ``host_offline``
        dead-end (reconnect from your machine / fork). ``False`` for
        non-managed or non-resumable hosts.
    :param reasoning_effort: Per-session reasoning-effort hint.
        Accepted metadata values are ``"none"``, ``"minimal"``,
        ``"low"``, ``"medium"``, ``"high"``, ``"xhigh"``, and
        ``"max"``. Provider-specific support is validated when a
        turn executes. ``None`` means use the agent default.
    :param items: Committed conversation items in chronological
        order. Empty for a freshly created session.
    :param sub_agent_name: For sub-agent sessions, the sub-agent
        type name within the parent's spec tree, e.g.
        ``"summarizer"``. ``None`` for top-level sessions.
    :param parent_session_id: For sub-agent sessions, the parent
        conversation's id, e.g. ``"conv_parent987"``. ``None`` for
        top-level sessions. Lets clients identify a session as a
        child and link back to its parent without an extra
        round-trip — the same conversation row exposes this via
        ``parent_conversation_id`` internally.
    :param root_conversation_id: The id of this session's spawn-tree
        root, e.g. ``"conv_root1"``. Equals ``id`` for top-level
        sessions; for sub-agents it points at the top-level ancestor.
        Lets orchestration tools (e.g. ``sys_session_close``) confirm
        a target shares the caller's spawn tree over the REST path.
        ``None`` only when the underlying row predates the
        ``root_conversation_id`` column (not expected post-migration).
    :param permission_level: The requesting user's numeric
        permission level on this session: ``1`` = read, ``2`` =
        edit, ``3`` = manage. ``None`` when permissions are
        disabled (single-user mode without a permission store).
    :param llm_model: The model this session is actually on. When the
        harness has reported one (``reported_model``, written by
        ``external_model_change``), that verbatim value serves here
        and is the only model value clients display; otherwise the
        bound agent spec's model, e.g.
        ``"anthropic/claude-sonnet-4-6"``. ``None`` when neither
        exists.
    :param harness: The bound agent's canonical harness, e.g.
        ``"claude-sdk"`` or ``"openai-agents"``. Lets the client
        render the active credential for the correct provider
        family instead of inferring it from the model string (which
        is wrong when the agent declares no model). ``None`` when
        the agent cannot be looked up.
    :param permission_mode: The permission mode the session is in, in its
        harness's vocabulary, e.g. ``"auto"`` or ``"approve-for-me"`` (the
        names ``sys_session_create`` takes). Follows a switch made while it
        runs to a mode that keeps approval; a mode that skips approval shows
        only when the session's launch settings select it. ``None`` when the
        harness has no permission modes or the mode cannot be told.
    :param model_override: Per-session LLM model override,
        e.g. ``"claude-opus-4-7"``. ``None`` means no override is
        active (the agent's ``llm_model`` applies). Set via
        ``PATCH /v1/sessions/{id}`` or the REPL's ``/model``
        command; both write the same column so the web UI and
        the TUI stay in sync.
    :param cost_control_mode_override: Per-session cost-control
        switch: ``"on"`` activates the spec's configured cost-control
        mode, ``"off"`` disables cost control for this session.
        ``None`` means no override is active (the spec default
        applies). Set at create time or via
        ``PATCH /v1/sessions/{id}`` (the web "Cost Optimized"
        toggle); read by the cost-control advisor pipeline.
    :param subagent_routing_override: Per-session subagent-routing
        switch, two-state: ``"on"`` routes subagent spawns, and ``"off"``
        or ``None`` (unset) both leave them unrouted — the in-session
        "Subagent routing" row renders either as "Default". ``None`` on
        a row created before this became explicit inherits nothing.
        Stamped ``"on"`` at create for Smart Routing sessions; also set
        via ``PATCH /v1/sessions/{id}``.
    :param share_workspace_files: Whether the owner opted into letting
        view-level collaborators browse the workspace (Files/Changes/GitHub
        surfaces). ``False`` by default — read grants share the conversation
        only. The web share dialog reads this to render the toggle, and the
        rail reads it to decide whether to mount the file surfaces for a
        view-only viewer.
    :param context_window: The model's context window size in tokens
        as looked up server-side from litellm's registry (or from the
        ``AP_CONTEXT_WINDOW_OVERRIDE`` env var), e.g. ``200_000``.
        ``None`` when the model is not in litellm's registry and no
        override is set.
    :param last_total_tokens: Total token count (input + output) from
        the most recently completed task's ``usage``, e.g. ``45231``.
        ``None`` when no task has completed yet. Lets clients seed
        their context-ring on conversation resume without waiting for
        the next ``response.completed`` SSE event.
    :param total_cost_usd: Cumulative LLM spend for this session in
        USD, e.g. ``0.42``. ``None`` when the session is **unpriced**
        — no turn has been priced yet (the model is absent from the
        pricing catalog, or no usage has been recorded) — so clients
        render "—" rather than a misleading ``$0.00``. Server-computed
        (cache-aware for relay/codex, exact billing for claude-native),
        the same total the cost-budget policy gates on. Lets clients
        seed their cost indicator on resume without waiting for the
        next ``session.usage`` SSE event.
        Also ``None`` when ``usage_included`` is ``False``.
    :param cost_hidden: ``True`` when the operator set ``OMNIGENT_HIDE_COST``;
        clients then clear any cached cost instead of keeping it. ``None``
        otherwise.
    :param usage_by_model: Per-model breakdown of the same subtree usage,
        keyed by the raw harness model id, e.g.
        ``{"claude-sonnet-4-6": ModelUsage(input_tokens=12000, ...)}``.
        ``None`` when no per-model usage has been recorded (older sessions
        recorded before this field existed, or before the first turn). Lets
        the UI show which models a session spent its tokens / budget on.
        Also ``None`` when ``usage_included`` is ``False``.
    :param usage_included: ``False`` when the caller skipped usage aggregation
        with ``include_usage=false``. Both usage fields are then unknown,
        not zero or this session's own-only spend. Display clients can load
        them with a separate ``GET /v1/sessions/{id}`` using
        ``include_usage=true``, ``include_items=false``,
        ``include_liveness=false``, and ``refresh_state=false``.
    :param native_usage_baseline: Own cumulative usage baseline for Pi, Claude
        native and Codex side chats, excluding descendants. Available even when
        display usage aggregation is skipped; ``None`` for other harnesses or
        older servers.
    :param last_task_error: Error details from the most recently
        failed task. Only present when ``status == "failed"`` and
        the task stored an error. Lets clients display the failure
        reason on historical load without relying on the transient
        ``response.error`` SSE event (which may have been emitted
        before the web client subscribed). Format mirrors the
        ``RetryErrorDetail`` SSE shape:
        ``{"code": "executor_error", "message": "..."}``. A
        ``runner_rejected_event`` failure also carries ``item_id``, the
        persisted item the runner refused, so a web client whose POST
        answer was lost can match the refusal to its own send.
        ``None`` in all other cases.
    :param external_session_id: Runtime-native session id this
        conversation wraps, e.g. a Claude Code session uuid for
        ``omnigent claude`` sessions. ``None`` for regular
        AP-only conversations. Populated by the wrapper bridge.
    :param terminal_launch_args: Pass-through CLI args the native
        terminal wrapper (claude / codex) was launched with, e.g.
        ``["--dangerously-skip-permissions"]``. ``None`` for
        non-native sessions or a native session launched with none.
        Lets the launcher reproduce the command on resume.
    :param pending_elicitations: Outstanding approval prompts on
        this session at the moment the snapshot was built — the
        original ``response.elicitation_request`` event dicts.
        Lets the UI render the ApprovalCard on cold load, since
        the live SSE stream has no replay and a prompt emitted
        before the user opened the chat would otherwise vanish.
        Empty list when no prompts are outstanding. Sourced from
        the Omnigent server's in-memory
        :mod:`omnigent.runtime.pending_elicitations` index.
    :param pending_inputs: Accepted messages awaiting consumption, each
        ``{"pending_id", "content"}``. Includes durable managed-startup
        inputs and native messages awaiting a transcript receipt. Clients
        restore their pending bubbles from this list after reconnecting.
        Ordinary native sends use the in-memory
        :mod:`omnigent.runtime.pending_inputs` index; startup inputs also
        survive server restart in the conversation store.
    :param dropped_pending_inputs: Waiting messages the in-memory index dropped
        past its per-session cap, as counted by the replica that served the
        read. ``0`` when none were dropped.
    :param failed_inputs: Durable managed-startup inputs that were never
        delivered, e.g. because the sandbox host did not come online. Same
        shape as ``pending_inputs``, in submission order; their file blocks
        keep ids that still resolve under this session. Each also carries
        ``preceding_item_ids`` and ``following_item_ids``: up to 20 ids each
        of the transcript items saved just before it (newest first) and just
        after it (oldest first). Empty when nothing failed.
    :param workspace: Absolute path on disk where the runner cd's,
        e.g. ``"/Users/corey/universe/src/foo"``. Set when the
        session was bound to a host workspace at create-time, or
        when the CLI captured ``os.getcwd()`` at session-create.
        Always ``None`` when not yet validated against a host. When a
        git worktree was created for the session, this is the
        worktree directory path.
    :param git_branch: Git branch checked out in the session's
        worktree, e.g. ``"feature/login"``. Set only when the
        session was created with a server-created git worktree;
        ``None`` otherwise. The Web UI uses a non-``None`` value to
        offer the "delete local branch" cleanup checkbox on session
        delete. See designs/SESSION_GIT_WORKTREE.md.
    :param archived: Whether the session is archived. Archived
        sessions are hidden from the default sidebar listing and
        surface only behind the "Show archived" toggle. ``False``
        for normal sessions. Toggled via ``PATCH /v1/sessions/{id}``.
    :param todos: Current native Plan items reported by a harness. Each has
        ``content``, ``status``, and ``activeForm``. Persisted in conversation
        metadata; empty before the first report or after an explicit clear.
    :param background_work_running: Whether work outlives the session's turn,
        as the session list reports it.
    :param blocked_on: Why a ``running`` session's agent is parked on a terminal
        prompt, e.g. ``"permission prompt"``, as the session list reports it.
        ``None`` when it isn't parked.
    :param model_options: Runner-owned model-picker options for native
        sessions. Claude supplies launch-time gateway aliases; Codex includes
        each model's supported reasoning efforts. Empty while unavailable.
    :param terminal_pending: ``True`` while the runner is auto-creating
        a terminal-first session's terminal (claude-native /
        codex-native), so the Web UI shows a spinner on the Terminal
        pill instead of a silent greyed-out button. Cleared to
        ``False`` once the terminal lands or auto-create fails; from
        then on the client relies purely on whether a terminal resource
        exists. Sourced from the Omnigent server's in-memory
        ``_session_terminal_pending_cache`` at snapshot build time, so a
        client connecting mid-spin-up still sees the spinner.
    :param sandbox_status: Managed-sandbox launch progress while the
        session's background sandbox launch is in flight or has
        failed — see :class:`SandboxStatus`. ``None`` for sessions
        without a managed launch and once the launch succeeds.
        Sourced from the Omnigent server's in-memory
        ``_session_sandbox_status_cache`` at snapshot build time, so
        a client opening the session mid-launch sees the current
        stage.
    :param active_response_id: Response id of the turn currently in
        flight, or ``None`` when the session is idle. Sourced from the
        server's ``_session_active_response_cache`` at snapshot build
        time so a client connecting mid-turn can reopen a streaming
        ``activeResponse`` — the SSE stream is snapshot + live tail with
        no replay, so the turn-start ``running`` edge that carried this
        id is not re-sent on reconnect. Today only native-terminal
        forwarders (claude-native) stamp a turn id on their status
        edges; other harnesses leave this ``None``.
    :param updated_at: Unix epoch timestamp of the last persisted session
        activity. Advances when conversation items are appended and on session
        metadata edits (rename, agent switch, archive); a mid-stall rename
        therefore resets the clock, so an orchestrator treating this as a pure
        item-append heartbeat should account for that. Can be compared across
        snapshots independently of lifecycle status.
    """

    family: SessionFamily | None = None
    id: str
    agent_id: str
    agent_name: str | None = None
    status: Literal["idle", "running", "waiting", "failed"]
    background_agents: list[BackgroundTaskInfo] | None = None
    waiting: bool = False
    background_task_count: int | None = None
    background_tasks: list[BackgroundTaskInfo] | None = None
    created_at: int
    updated_at: int | None = None
    title: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    runner_id: str | None = None
    host_id: str | None = None
    # Derived from the parent runner's live handshake, never persisted on the child.
    side_chat_settings_supported: bool = False
    runner_online: bool | None = None
    host_online: bool | None = None
    host_resumable: bool = False
    reasoning_effort: str | None = None
    items: list[ConversationItem] = Field(default_factory=list)
    permission_level: int | None = None
    sub_agent_name: str | None = None
    kind: str = "default"
    parent_session_id: str | None = None
    root_conversation_id: str | None = None
    llm_model: str | None = None
    harness: str | None = None
    permission_mode: str | None = None
    model_override: str | None = None
    cost_control_mode_override: str | None = None
    subagent_routing_override: str | None = None
    share_workspace_files: bool = False
    context_window: int | None = None
    last_total_tokens: int | None = None
    total_cost_usd: float | None = None
    cost_hidden: bool | None = None
    usage_by_model: dict[str, ModelUsage] | None = None
    usage_included: bool = True
    native_usage_baseline: NativeUsageBaseline | None = None
    last_task_error: dict[str, str] | None = None
    external_session_id: str | None = None
    terminal_launch_args: list[str] | None = None
    pending_elicitations: list[dict[str, Any]] = Field(default_factory=list)
    # Durable startup inputs plus ordinary native inputs awaiting a receipt.
    # Each {"pending_id", "content"} restores a pending bubble on reconnect.
    pending_inputs: list[dict[str, Any]] = Field(default_factory=list)
    # Additive: older clients ignore it. Per process, like pending_inputs.
    dropped_pending_inputs: int = 0
    # Startup inputs that were never delivered, shown as undelivered messages.
    failed_inputs: list[dict[str, Any]] = Field(default_factory=list)
    workspace: str | None = None
    git_branch: str | None = None
    archived: bool = False
    todos: list[dict[str, Any]] = Field(default_factory=list)
    background_work_running: bool = False
    blocked_on: str | None = None
    model_options: list[NativeModelOption] = Field(default_factory=list)
    inference_configured: bool = False
    inference_error: str | None = None
    terminal_pending: bool = False
    sandbox_profile: SandboxProfileSummary | None = None
    sandbox_status: SandboxStatus | None = None
    # Per-MCP-server startup state for native harness sessions
    # (codex-native), present while the harness boots its MCP servers or
    # when servers were cancelled/failed. ``None`` otherwise. Sourced from
    # ``_session_mcp_startup_cache`` at snapshot build time so a client
    # opening the session mid-startup sees the startup band.
    mcp_startup: dict[str, McpServerStartup] | None = None
    active_response_id: str | None = None
    # First-class project this session is filed under, or ``None`` when
    # unfiled. Set/cleared via ``PATCH /v1/sessions/{id}`` and filtered on
    # ``GET /v1/sessions?project=``.
    project_id: str | None = None
    # The session whose Workspace rail lists this one as a side chat; ``None``
    # otherwise, including side chats from before the rail was server-listed.
    side_chat_parent_id: str | None = None
    # Whether the viewer may start side chats here: only the owner of the
    # session's root can. ``None`` where the response doesn't compute it.
    side_chat_allowed: bool | None = None


class UpdateSessionRequest(BaseModel):
    """
    Request body for ``PATCH /v1/sessions/{id}``.

    The Alpha runner-state pivot makes this endpoint the mutable
    session affinity primitive when ``runner_id`` is provided. The
    server validates that the runner is online, then replaces
    ``conversations.runner_id``. Existing session metadata updates
    remain supported for clients that update title, labels, or
    reasoning effort through the sessions API.

    :param runner_id: Identifier of a registered runner, e.g.
        ``"runner_abc123"``. ``None`` leaves runner binding
        unchanged.
    :param title: New title, e.g. ``"debugging auth flow"``.
        ``None`` leaves unchanged.
    :param labels: Guardrails labels to upsert. Merges with existing
        labels; keys not present are left untouched.
    :param reasoning_effort: Per-session reasoning-effort hint.
        Accepted metadata values are ``"none"``, ``"minimal"``,
        ``"low"``, ``"medium"``, ``"high"``, ``"xhigh"``, and
        ``"max"``. Provider-specific support is validated when a
        turn executes. Clear aliases such as ``"default"`` remove
        the session override. ``None`` leaves unchanged.
    :param model_override: Per-session LLM model override, e.g.
        ``"claude-opus-4-7"``. The value is forwarded as-is to the
        executor at turn start; the server does not enumerate valid
        models. Clear aliases such as ``"default"``, ``"off"``, or
        ``"reset"`` remove the override (matching the REPL's
        ``/model`` semantics). ``None`` leaves unchanged.
    :param collaboration_mode: Codex-native collaboration-mode string.
        ``"plan"`` enters Plan mode and ``"default"`` returns to Default
        mode for subsequent Codex turns. Only valid for sessions stamped
        with the codex-native wrapper label. Omitted leaves unchanged.
    :param permission_mode: Owner-only Claude-native permission mode to switch a
        running session to, e.g. ``"auto"``. Only the modes Claude Code's
        shift+tab cycle can reach are accepted (``default``,
        ``acceptEdits``, ``plan``, ``auto``) — ``dontAsk`` and
        ``bypassPermissions`` are launch-only. Only valid for sessions
        stamped with the claude-native wrapper label. Unlike the other
        fields here the switch is applied by the live TUI, so a failure
        to reach the mode is surfaced as an error rather than persisted.
        Omitted leaves unchanged.
    :param approval_mode: Codex-native approval mode to switch a running
        session to, one of ``"ask-for-approval"``, ``"approve-for-me"``,
        ``"full-access"``, ``"read-only"`` — Codex's own ``/permissions``
        presets (the set is codex-version-dependent, so an older build may not
        offer every one). Only valid for sessions stamped with the codex-native
        wrapper label. The runner applies it by driving Codex's ``/permissions``
        popup and confirms the switch echoed before returning, so a failure to
        reach the mode surfaces as an error. The confirmed mode is stored on the
        read-back label only (Codex owns the durable approval state), so it is
        not written to ``terminal_launch_args``. Omitted leaves unchanged.
    :param cost_control_mode_override: Per-session cost-control
        switch: ``"on"`` activates the spec's configured cost-control
        mode, ``"off"`` disables cost control for this session.
        Explicit JSON ``null`` clears the override back to the spec
        default; omitting the field leaves it unchanged (``"off"`` is
        a real value here, so the field's *presence* — not a clear
        alias — is the clear signal, unlike ``model_override``).
    :param subagent_routing_override: Per-session subagent-routing
        switch: ``"on"`` routes subagent spawns, ``"off"`` leaves them
        unrouted. Explicit JSON ``null`` clears the override, which lands
        the session on Default (the same behavior as ``"off"`` — nothing
        is inherited); omitting the field leaves it unchanged (same
        presence-is-the-clear-signal rule as
        ``cost_control_mode_override``). Effective on the next spawn, so
        it can be changed at any point in a session.
    :param share_workspace_files: Opt-in that lets people with *view*
        (read-only) access browse the session's workspace files. ``True``
        turns sharing on, ``False`` turns it off (back to edit-only, the
        default), ``None`` leaves it unchanged. Manage-gated — it sits with
        the grant/revoke and public-access controls that decide who can see
        the session. Never widens absolute-path browsing, which stays
        owner-only.
    :param external_session_id: Runtime-native session id captured
        by a wrapper bridge (e.g. Claude Code's session uuid for
        ``omnigent claude`` sessions). Idempotent on same-value
        writes; the server rejects attempts to overwrite an
        already-set different value with ``invalid_input`` to
        surface programmer errors. ``None`` leaves unchanged.
    :param terminal_launch_args: Per-session native-terminal
        pass-through args, e.g. ``["--dangerously-skip-permissions"]``.
        Updating this field requires session ownership.
        A list (including ``[]``) replaces the stored value wholesale
        — resume is last-write-wins, never an append. Bounds (count /
        length) are validated server-side. ``None`` leaves unchanged.
    :param silent: When ``True``, persist metadata changes but skip
        the runner-side side effects — specifically the
        native ``/effort`` / ``/model`` / Codex collaboration-mode
        forwards into the live runtime. Used by automatic bind-time
        handoffs (web's sticky-pref apply on session switch, the
        REPL's pre-create ``/model`` snapshot) where injecting a
        visible slash command into a freshly-spawned pane would
        render as an unexpected "Command model X" item before the
        user has sent anything. Default ``False`` preserves the
        user-driven picker / ``/model`` behaviour where the live
        forward IS the desired feedback.
    :param archived: New archived state. ``True`` archives (hides the
        session from the default sidebar listing), ``False`` unarchives,
        ``None`` leaves unchanged. Owner-only (unlike ``title``, which
        needs only edit access).
    :param delete_worktree: With ``archived=True``, also remove the
        session's server-created git worktree directory once the archive
        teardown runs (after the Undo grace). The branch is kept. Ignored
        for sessions with no worktree; rejected (400) without
        ``archived=True``.
    :param project_id: File this session into a first-class project (see
        ``designs/PROJECTS_PRD.md``). A non-empty id moves the session into
        that project; the empty string ``""`` unfiles it. **Omitting** the
        field leaves membership unchanged; an explicit ``null`` is rejected
        (400) so it can't silently unfile. Owner-only: because projects are
        owner-private, only the session owner may file it, and only into a
        project they own — the server verifies both.
    """

    runner_id: str | None = None
    family_pinned: bool | None = None
    nest_source_id: str | None = None
    title: str | None = Field(default=None, max_length=USER_SESSION_TITLE_MAX_CHARS)
    labels: dict[str, str] | None = None
    reasoning_effort: str | None = None
    model_override: str | None = None
    collaboration_mode: str | None = None
    permission_mode: str | None = None
    approval_mode: str | None = None
    cost_control_mode_override: str | None = None
    subagent_routing_override: str | None = None
    share_workspace_files: bool | None = None
    external_session_id: str | None = None
    terminal_launch_args: list[str] | None = None
    archived: bool | None = None
    delete_worktree: bool = False
    project_id: str | None = None
    silent: bool = False

    model_config = ConfigDict(extra="forbid")


class AutomaticSessionRenameRequest(BaseModel):
    """Proposed title for a framework or agent-initiated rename."""

    title: str = Field(min_length=2, max_length=DEFAULT_GENERATED_TITLE_MAX_CHARS)

    model_config = ConfigDict(extra="forbid")


class AutomaticSessionRenameResponse(BaseModel):
    """Result of a conditional automatic session rename."""

    renamed: bool
    title: str | None = None
    reason: Literal["not_top_level", "no_seed", "title_changed", "generation_failed"] | None = None


class ResetSessionModelOverrideRequest(BaseModel):
    """Reset a launch-time model selection only while that selection is current."""

    expected_model_override: str = Field(min_length=1)

    model_config = ConfigDict(extra="forbid")


class ResetSessionModelOverrideResponse(BaseModel):
    """Whether the launch-time selection was still current and was cleared."""

    reset: bool


class BackgroundSessionTitleRequest(BaseModel):
    """Private runner request for isolated background title inference."""

    prompt: str = Field(min_length=1, max_length=20_000)
    # Fits the server's and the session owner's 4,000-character guidance plus framing.
    additional_instructions: str | None = Field(default=None, max_length=10_000)
    agent_id: str | None = None
    model_override: str | None = None
    harness_override: str | None = None
    sub_agent_name: str | None = None

    model_config = ConfigDict(extra="forbid")


class BackgroundSessionTitleResponse(BaseModel):
    """Private runner result for background title inference."""

    status: Literal["generated", "unsupported"]
    title: str | None = None


class CodexGoalObject(BaseModel):
    """
    Current Codex goal state for a Codex-native session.

    Mirrors Codex app-server's ``ThreadGoal`` shape using Omnigent's
    snake-case API convention. ``created_at`` and ``updated_at`` are optional
    because older app-server documentation examples omit them even though the
    current protocol includes them.

    :param thread_id: Codex app-server thread id, e.g. ``"thr_123"``.
    :param objective: Goal objective text, e.g.
        ``"Finish the migration and keep tests green"``.
    :param status: Raw Codex goal lifecycle status, e.g. ``"active"``.
    :param token_budget: Optional token budget, e.g. ``40000``.
        ``None`` means no explicit budget is set.
    :param tokens_used: Tokens spent while pursuing this goal, e.g. ``1024``.
    :param time_used_seconds: Wall-clock seconds spent on this goal,
        e.g. ``60``.
    :param created_at: Unix timestamp when the goal was created, e.g.
        ``1776272400``. ``None`` when not provided by Codex.
    :param updated_at: Unix timestamp when the goal was last updated, e.g.
        ``1776272460``. ``None`` when not provided by Codex.
    """

    thread_id: str
    objective: str
    status: str
    token_budget: Annotated[int, Strict(), Field(gt=0)] | None = None
    tokens_used: Annotated[int, Strict(), Field(ge=0)]
    time_used_seconds: Annotated[int, Strict(), Field(ge=0)]
    created_at: int | None = None
    updated_at: int | None = None


class CodexGoalResponse(BaseModel):
    """
    Response body for reading or setting a Codex-native session goal.

    :param goal: Current goal state, or ``None`` when the session has no
        persisted Codex goal.
    """

    goal: CodexGoalObject | None


class CodexGoalReadResponse(CodexGoalResponse):
    """Goal read with explicit availability from the native backend.

    :param available: Whether the backend confirmed the goal, including its
        absence. An unavailable read must not replace the caller's snapshot.
    """

    available: Annotated[bool, Strict()]

    @model_validator(mode="after")
    def _validate_unavailable_goal(self) -> Self:
        if not self.available and self.goal is not None:
            raise ValueError("An unavailable goal read cannot contain a goal")
        return self


class SetCodexGoalRequest(BaseModel):
    """
    Request body for ``PUT /v1/sessions/{id}/codex_goal``.

    :param objective: Goal objective text, e.g.
        ``"Finish the migration and keep tests green"``. Must be non-empty
        after trimming and no longer than 4000 characters, matching Codex
        app-server's goal contract.
    :param token_budget: Optional positive token budget, e.g. ``40000``.
        Explicit JSON ``null`` clears the Codex goal budget; omitting the
        field leaves it absent from the forwarded request.
    :param status: Optional user-selected goal status. ``"active"`` starts or
        resumes the goal, and ``"paused"`` stores it paused. Omit this field
        to preserve Codex's current lifecycle state.
    """

    objective: str = Field(min_length=1, max_length=4000)
    token_budget: Annotated[int, Strict(), Field(gt=0)] | None = None
    status: Literal["active", "paused"] | None = None

    model_config = ConfigDict(extra="forbid")


class UpdateCodexGoalStatusRequest(BaseModel):
    """
    Request body for ``PATCH /v1/sessions/{id}/codex_goal/status``.

    Codex app-server represents pause/resume as ``thread/goal/set`` status
    updates. Omnigent exposes the two user-driven transitions explicitly:
    ``"paused"`` pauses an active goal, and ``"active"`` resumes a paused,
    blocked, or usage-limited goal.

    :param status: Target Codex goal status, either ``"paused"`` or
        ``"active"``.
    """

    status: Literal["active", "paused"]

    model_config = ConfigDict(extra="forbid")


class ClearCodexGoalResponse(BaseModel):
    """
    Response body for ``DELETE /v1/sessions/{id}/codex_goal``.

    :param cleared: ``True`` when Codex removed an existing goal; ``False``
        when no goal was present.
    """

    cleared: bool


def _check_managed_sandbox_target(host_id: str | None, workspaces: list[str]) -> None:
    """
    Validate the new sandbox a managed fork or host move asks for.

    :param host_id: Requested id for the new sandbox host, or ``None``.
    :param workspaces: Repository URLs (each optionally ``#<branch>``) to
        clone into the sandbox; empty for an empty one.
    :raises ValueError: On a malformed ``host_id``, or a workspace that
        isn't a valid repository URL.
    """
    # Lazy import: schemas is imported by nearly every module, so
    # pulling the (FastAPI/click-importing) managed-hosts module in
    # at module scope would risk import cycles.
    from omnigent.server.managed_hosts import parse_repo_workspace

    if host_id is not None and not _MANAGED_HOST_ID_RE.fullmatch(host_id):
        raise ValueError("host_type 'managed' takes a host_id of 32 lowercase hex characters")
    for workspace in workspaces:
        try:
            parse_repo_workspace(workspace)
        except ValueError as exc:
            raise ValueError(
                "host_type 'managed' takes a git repository URL "
                f"(optionally '#<branch>') for each workspace: {exc}"
            ) from exc


class SessionForkRequest(_SandboxProfileSelection):
    """
    Request body for ``POST /v1/sessions/{source_id}/fork``.

    Creates a deep copy of an existing session's items into a new
    session. All fields are optional.

    :param title: Title for the forked session. When ``None``, the
        server derives ``"Fork of <source_title>"``.
    :param agent_id: Built-in agent to bind the fork to, switching it
        away from the source's agent/harness (e.g. fork a Claude session
        into a Codex one, or a Claude-SDK session into Claude Code). When
        ``None``, the fork keeps the source's agent. Must be a built-in
        agent (one listed by ``GET /v1/agents``).
    :param up_to_response_id: Truncation point for the copied history,
        e.g. ``"resp_abc123"``. When set, only items up to and including
        the last item of that response are copied — items after it are
        dropped from the fork. When ``None`` (default), the full history
        is copied.
    :param model_override: Per-session LLM model override to apply to the
        fork, e.g. ``"claude-opus-4-7"``. **Omitting** the field inherits
        the source's model (same as today, within the same provider
        family); an explicit value overrides it, and a clear alias
        (``"default"``, ``"off"``, ``"reset"``) resets the fork to the
        bound agent's default. Validated against a conservative model-id
        charset. Set by the web fork dialog's model picker.
    :param reasoning_effort: Per-session reasoning-effort override to apply
        to the fork, e.g. ``"high"``. **Omitting** the field inherits the
        source's effort; an explicit value overrides it, and a clear alias
        (``"default"``, ``"off"``, ``"reset"``) resets it. Validated
        against the shared effort vocabulary; provider support is enforced
        at launch. Set by the web fork dialog's effort picker.
    :param terminal_launch_args: Per-session native-terminal pass-through
        args to apply to the fork, e.g. ``["--permission-mode", "auto"]``
        (the fork dialog's permission-/approval-mode selector).
        **Omitting** the field keeps today's behavior — the source's args
        are carried on a same-agent fork and dropped on an agent switch. A
        list (including ``[]``, which clears them) replaces them wholesale.
        Bounds (count / length) are validated server-side.
    :param codex_bypass_sandbox: Opt-in for the DANGEROUS codex-native
        full-bypass (``--dangerously-bypass-approvals-and-sandbox``) on the
        fork. The source's bypass label is ALWAYS dropped on a fork (a
        bypass-armed source can never silently re-arm its clone), so this is
        the only way a fork enables it — an explicit, banner-gated opt-in
        from the dialog, mirroring the new-session approval selector. ``True``
        stamps ``omnigent.codex_native.bypass_sandbox`` on the fork; ``False``
        / omitted leaves the fork in Codex's normal approval/sandbox stance.
        Only meaningful for a codex-native target; ignored otherwise.
    :param host_type: How the fork's host is obtained — ``"external"``
        (the default: the caller binds one afterwards, via
        ``POST /v1/hosts/{host_id}/runners`` from the web dialog or
        ``PATCH /v1/sessions/{id}`` from the REPL) or ``"managed"`` (the
        server provisions a sandbox host for the fork, the same
        background launch a ``host_type: "managed"`` create schedules).
    :param sandbox_provider: Which configured sandbox provider to
        provision on ``host_type: "managed"`` (one of the server's
        ``sandbox_providers``); ``None`` takes the server's first. Only
        valid with ``host_type: "managed"``.
    :param host_id: Id for the fork's new sandbox host, with the same shape,
        capability gate, label and ``409`` as a managed create's ``host_id``.
        ``None`` lets the server mint one. Only valid with
        ``host_type: "managed"``.
    :param workspace: Git repository URL (optionally ``#<branch>``) the
        server clones into the fork's sandbox as its working directory,
        e.g. ``"https://github.com/org/repo#release-1.2"``. **Omitting**
        both workspace fields inherits all repositories the source session
        recorded, so cloning a sandbox session preserves its checkouts; an
        explicit value overrides it and an explicit ``null`` gives the
        fork an empty sandbox. Only valid with ``host_type: "managed"`` —
        an external fork's directory is chosen when it binds a host.
    :param workspaces: Repository URLs (each optionally ``#<branch>``) to
        clone into the fork's sandbox, replacing the source's repositories.
        Send only when ``GET /v1/info`` reports ``session_fork_workspaces``.
        Several repositories require a provider with ``multi_repo`` support.
        Mutually exclusive with ``workspace``; explicitly sending ``[]`` or
        ``null`` gives the fork an empty sandbox. Only valid with
        ``host_type: "managed"``.
    """

    title: str | None = Field(default=None, max_length=USER_SESSION_TITLE_MAX_CHARS)
    agent_id: str | None = None
    up_to_response_id: str | None = None
    model_override: str | None = None
    reasoning_effort: str | None = None
    terminal_launch_args: list[str] | None = None
    codex_bypass_sandbox: bool = False
    host_type: Literal["external", "managed"] = "external"
    sandbox_provider: str | None = None
    host_id: str | None = None
    workspace: str | None = None
    workspaces: list[str] | None = None
    # Marks the fork as a side chat: it is stamped with the side-chat label so
    # it is hidden from the left sidebar (it surfaces only as a Workspace-rail
    # side-chat tab). It may share its parent's runner.
    side_chat: bool = False

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _check_managed_fork_fields(self) -> Self:
        """
        Enforce the per-``host_type`` contract for a fork.

        Mirrors :meth:`_SessionCreateRequestBase._check_managed_host_fields`:
        a managed fork's workspace(s), when given, must be git repository
        URLs (optionally ``#<branch>``) the server clones into the sandbox —
        a filesystem path points at nothing in a sandbox that doesn't exist
        yet. Both ``sandbox_provider`` and ``workspace`` are meaningless on
        an external fork, which picks its host and directory afterwards.
        Failing at validation returns a 422 with the field named instead of
        silently ignoring the caller's intent.

        :returns: The validated instance.
        :raises ValueError: On a managed workspace that isn't a valid
            repository URL, a malformed managed ``host_id``, or
            conflicting or oversized workspace selections, or ``host_id`` /
            ``sandbox_provider`` / workspace(s) without ``host_type: "managed"``.
        """
        if self.host_type == "managed":
            if {"workspace", "workspaces"} <= self.model_fields_set:
                raise ValueError(
                    "set either 'workspace' (one repository) or 'workspaces' "
                    "(several) for host_type 'managed', not both"
                )
            if self.workspaces is not None and len(self.workspaces) > _MAX_MANAGED_WORKSPACES:
                raise ValueError(
                    f"host_type 'managed' takes at most {_MAX_MANAGED_WORKSPACES} "
                    f"repositories in 'workspaces' (got {len(self.workspaces)})"
                )
            _check_managed_sandbox_target(
                self.host_id,
                self.workspaces or ([self.workspace] if self.workspace is not None else []),
            )
            return self
        if self.host_id is not None:
            raise ValueError(
                "host_id only applies to host_type 'managed' — an external "
                "fork binds its host afterwards"
            )
        if self.sandbox_provider is not None:
            raise ValueError(
                "sandbox_provider only applies to host_type 'managed' — "
                "external hosts are not server-provisioned"
            )
        if self.workspace is not None:
            raise ValueError(
                "workspace only applies to host_type 'managed' — an external "
                "fork picks its directory when it binds a host"
            )
        if "workspaces" in self.model_fields_set:
            raise ValueError(
                "workspaces only applies to host_type 'managed' — an external "
                "fork picks its directory when it binds a host"
            )
        return self


class SessionManagedHostRequest(BaseModel):
    """
    Request body for ``POST /v1/sessions/{session_id}/managed-host``.

    Moves an existing session onto a new server-provisioned sandbox — the
    sandbox counterpart of ``POST /v1/hosts/{host_id}/runners``, which
    binds a connected host. The fields mean what they do on a managed fork.

    :param sandbox_provider: Which configured sandbox provider to
        provision (one of the server's ``sandbox_providers``); ``None``
        takes the server's first.
    :param host_id: Id for the new sandbox host, 32 lowercase hex
        characters; ``None`` lets the server mint one.
    :param workspace: Git repository URL (optionally ``#<branch>``) cloned
        into the sandbox as the session's working directory, e.g.
        ``"https://github.com/org/repo#main"``; ``None`` gives the session
        an empty sandbox.
    """

    sandbox_provider: str | None = None
    host_id: str | None = None
    workspace: str | None = None

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _check_sandbox_target(self) -> Self:
        """
        Reject a malformed host id or a non-repository workspace with a 422.

        :returns: The validated instance.
        :raises ValueError: See :func:`_check_managed_sandbox_target`.
        """
        _check_managed_sandbox_target(
            self.host_id, [self.workspace] if self.workspace is not None else []
        )
        return self


class SessionRewindRequest(BaseModel):
    """
    Request body for ``POST /v1/sessions/{session_id}/rewind``.

    :param item_id: The session's user prompt to rewind to, e.g.
        ``"msg_abc123"``. The new session keeps only the history before it.
    """

    item_id: str = Field(min_length=1, max_length=256)

    model_config = ConfigDict(extra="forbid")


class SessionRewindAttachment(BaseModel):
    """
    A file the chosen ``/rewind`` prompt attached, as the rewound session holds it.

    Exactly one of *file_id*, *image_url* and *file_data* is set.

    :param type: The prompt's content block type, ``"input_file"`` or
        ``"input_image"``.
    :param file_id: The rewound session's copy of the file, e.g. ``"file_abc"``;
        read it from ``/v1/sessions/{session_id}/resources/files/{file_id}``.
    :param image_url: An image the prompt carried inline instead of as a stored
        file, as a ``data:image/...`` URI (e.g. from a session imported from
        another harness); the client uploads it on send like any attachment.
    :param file_data: A document the prompt carried inline instead of as a
        stored file, as a base64 ``data:`` URI, e.g.
        ``"data:application/pdf;base64,..."``; uploaded on send like
        *image_url*.
    :param filename: The attachment's name, e.g. ``"diagram.png"``.
    """

    type: Literal["input_file", "input_image"]
    file_id: str | None = None
    image_url: str | None = None
    file_data: str | None = None
    filename: str


class SessionRewindResponse(BaseModel):
    """
    Result of ``POST /v1/sessions/{session_id}/rewind``.

    :param session_id: The rewound session that continues the work, e.g.
        ``"conv_new"``. The source session gets a notice linking to it.
    :param prompt: Text of the chosen prompt, for the client to put back in
        the composer, e.g. ``"Add a test for the parser"``.
    :param attachments: The prompt's attachments, in prompt order, for the
        client to put back in the composer; empty when it had none.
    :param attachments_incomplete: Some attachments could not be restored;
        warn the user to attach them again before sending.
    """

    session_id: str
    prompt: str
    attachments: list[SessionRewindAttachment] = Field(default_factory=list)
    attachments_incomplete: bool = False


class ContextBreakdownAttachment(BaseModel):
    """
    One attachment still in a session's live conversation history.

    :param file_id: Uploaded file id, e.g. ``"file_abc123"``; ``None`` for
        bytes sent inline in the message.
    :param filename: Display name, e.g. ``"report.pdf"``; ``None`` when unknown.
    :param content_type: Stored MIME type, e.g. ``"image/png"``.
    :param bytes: Stored or inline-decoded size in bytes; ``None`` when
        unknown (the file is gone or the block is a remote URL).
    :param delivery: ``"inline"`` (sent to the model), ``"workspace"``
        (saved to disk, as a native harness does with each attachment it can
        decode; only its path reaches the model) or ``"missing"`` (not
        delivered: the file record is gone, or a native harness could not
        write the block to disk).
    :param estimated_tokens: Estimated prompt tokens for an inline
        attachment; ``None`` when its type has no reliable estimate (e.g. a
        PDF) or it is not inline.
    """

    file_id: str | None = None
    filename: str | None = None
    content_type: str | None = None
    bytes: int | None = None
    delivery: Literal["inline", "workspace", "missing"]
    estimated_tokens: int | None = None


class ContextBreakdownMeasured(BaseModel):
    """
    The provider-reported usage a breakdown is relative to.

    :param total_tokens: Tokens the last turn's request used, e.g. ``48200``.
    :param context_window: The model's window in tokens, e.g. ``200000``;
        ``None`` when it is not known.
    """

    total_tokens: int
    context_window: int | None = None


class ContextBreakdownCategory(BaseModel):
    """
    One row of a context breakdown.

    :param kind: What the row covers: ``"system_prompt"`` (instructions
        Omnigent composes), ``"skills"`` (the skill listing inside them),
        ``"tools"`` (tool schemas), ``"attachments"`` (inline attachments),
        ``"history"`` (earlier messages and tool calls/results),
        ``"message"`` (the current message, itemized only by a runner),
        ``"other"`` (the measured total minus the itemized rows) or
        ``"free"`` (the window minus the measured total).
    :param tokens: The row's size in tokens; ``None`` when it has no figure.
    :param source: ``"measured"`` (from the provider's report),
        ``"estimated"`` (from content size, or derived from an estimate) or
        ``"unknown"`` (no figure).
    :param origin: Who produced the row: the ``"server"`` from stored
        content, or the ``"runner"`` from the request it sent.
    :param count: Items the row covers, e.g. ``2`` attachments; ``None``
        when a count does not apply.
    :param detail: A short explanation to show under the row, e.g.
        ``"12 messages and tool calls"``.
    """

    kind: Literal[
        "system_prompt", "skills", "tools", "attachments", "history", "message", "other", "free"
    ]
    tokens: int | None = None
    source: Literal["measured", "estimated", "unknown"]
    origin: Literal["runner", "server"] = "server"
    count: int | None = None
    detail: str | None = None


class SessionContextBreakdown(BaseModel):
    """
    Response for ``GET /v1/sessions/{session_id}/context-breakdown``.

    One resolved view: the server picks each row's figure and computes the
    remainder, so clients only render ``categories`` in order. Content a
    harness adds itself (its own system prompt, tool schemas, project
    instructions) is only visible as part of the ``"other"`` row.

    :param session_id: The session, e.g. ``"conv_abc123"``.
    :param measured: The provider-reported usage read with this breakdown;
        ``None`` when the harness has reported none, in which case there is
        no ``"other"`` or ``"free"`` row.
    :param categories: The rows, in display order.
    :param estimates_exceed_measured: The itemized estimates add up to more
        than the measured total, so they run high and ``"other"`` is ``0``.
    :param attachments: Attachments in the live history, oldest first.
    :param bytes_per_token: Ratio behind the text estimates, e.g. ``4``.
    """

    session_id: str
    measured: ContextBreakdownMeasured | None = None
    categories: list[ContextBreakdownCategory] = Field(default_factory=list)
    estimates_exceed_measured: bool = False
    attachments: list[ContextBreakdownAttachment] = Field(default_factory=list)
    bytes_per_token: int


class ReadStatePutRequest(BaseModel):
    """
    Request body for ``PUT /v1/sessions/{session_id}/read-state``.

    Sets the *calling user's* read tracking for one session. Mirrors the
    two values the web client keeps per session: a "last seen" wall-clock
    baseline (seconds since epoch) and an explicit "marked unread"
    override. The unread dot shows when ``updated_at > last_seen`` and the
    session is finished; ``unread`` separately pins the override so the
    thread the user is *viewing* (or a running one) still surfaces the dot
    where the automatic "seen" logic would otherwise suppress it.

    :param last_seen: Wall-clock baseline in seconds, e.g. ``1717000000``.
        Marking seen sets this to "now"; marking unread pins it to
        ``updated_at - 1`` so the row reads unseen.
    :param unread: Whether this session is explicitly flagged unread for
        the caller.
    """

    last_seen: int
    unread: bool

    model_config = ConfigDict(extra="forbid")


class SessionPullRequestSummary(BaseModel):
    """
    The first pull request linked to a session, for list surfaces.

    Stored on the server from what the session's host last reported, so it
    is available while the host is offline.

    :param url: The PR's URL.
    :param provider: Git provider id, e.g. ``"github"``.
    :param provider_display: The provider's labels (``display_name``,
        ``request_name``, ``number_prefix``), or ``None`` for an unknown provider.
    :param repository: Base repository, e.g. ``"owner/repo"``.
    :param number: The PR number.
    :param title: The last title the host looked up, or ``None``.
    :param state: ``"OPEN"``, ``"MERGED"`` or ``"CLOSED"`` as last fetched, or
        ``None`` before the host fetched the PR.
    :param is_draft: Whether the PR was a draft when last fetched.
    :param state_checked_at: Epoch seconds of the request that last fetched the
        PR's state, or ``None`` before one did. Open PRs older than five minutes
        are refreshed when their host is online; clients show older ones as stale.
    """

    url: str
    provider: str
    provider_display: dict[str, str] | None = None
    repository: str
    number: int
    title: str | None = None
    state: str | None = None
    is_draft: bool = False
    state_checked_at: float | None = None


class SessionPullRequest(SessionPullRequestSummary):
    """
    A pull request linked to a session, as ``GET /v1/sessions/{id}/pull-requests`` lists it.

    :param host: Forge host, e.g. ``"github.com"``.
    :param relationship: How the PR joined the session: ``"created"``,
        ``"worked_on"``, ``"attached"``, or ``"inferred"`` from the branch.
    :param first_seen_at: Epoch seconds the session first saw the PR.
    :param last_seen_at: Epoch seconds of the PR's latest activity in the session.
    """

    host: str
    relationship: Literal["created", "worked_on", "attached", "inferred"]
    first_seen_at: float
    last_seen_at: float


class SessionRepositoryBranch(BaseModel):
    """Current branch and remote availability for one managed repository.

    ``pushed`` is true when the branch exists at the original clone URL,
    false when confirmed absent, and null when availability is unknown.
    It does not indicate whether local commits or working-tree changes are pushed.
    """

    url: str
    branch: str | None = None
    pushed: bool | None = None


class SessionRepositoryBranchList(BaseModel):
    """Managed repositories in their original launch order."""

    repositories: list[SessionRepositoryBranch]


class SessionPullRequestList(BaseModel):
    """
    A page of a session's linked pull requests in display order, keyed by URL.

    :param synced: Whether the server has imported the session's PRs from its
        host. Until then an empty list means "not known yet", not "none".
    """

    object: Literal["list"] = "list"
    data: list[SessionPullRequest] = Field(default_factory=list)
    first_id: str | None = None
    last_id: str | None = None
    has_more: bool = False
    synced: bool = False


class SessionJournalPage(BaseModel):
    """
    One page of a session's journal, for ``GET /v1/sessions/{id}/journal``.
    """

    object: Literal["list"] = "list"
    data: list[SessionJournalEntry] = Field(default_factory=list)
    first_id: str | None = None
    last_id: str | None = None
    has_more: bool = False


class WorkflowStep(BaseModel):
    """
    One step of a saved workflow, in the journal plan's step format.

    :param id: Stable step ID, e.g. ``"build"``: lowercase letters, digits,
        ``-`` and ``_``, starting with a letter or digit; at most 64 characters.
    :param name: One line of at most 80 characters, e.g. ``"Build"``.
    :param goal: The step's description in Markdown, e.g. what it reads, does and
        produces, or ``None``.
    :param depends_on: IDs of the steps that must be done before it.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    goal: str | None = None
    depends_on: list[str] = Field(default_factory=list)


class WorkflowSummary(BaseModel):
    """
    A saved workflow as a list page returns it, without its steps.

    :param id: Workflow ID, bare 32-character hex.
    :param object: Discriminator; always ``"workflow"``.
    :param name: One line, unique among the owner's workflows.
    :param description: What the workflow is for.
    :param created_at: Unix epoch seconds when it was saved.
    :param updated_at: Unix epoch seconds of the last write.
    :param is_draft: Derived from whether the saved plan has no steps.
    :param viewer_role: ``"owner"``, or ``"viewer"`` for someone it is shared with, who
        may view, run and copy it but not change it.
    :param owner_display_name: The owner's name for a viewer; ``None`` for the owner.
    :param shareable: Whether the workflow itself can be shared where the server shares
        workflows (``/v1/info`` ``workflow_sharing``); ``False`` for one whose grants
        the server cannot keep.
    """

    id: str
    object: Literal["workflow"] = "workflow"
    name: str
    description: str
    created_at: int
    updated_at: int
    is_draft: bool = False
    viewer_role: Literal["owner", "viewer"] = "owner"
    owner_display_name: str | None = None
    shareable: bool = True


class WorkflowObject(WorkflowSummary):
    """
    A saved workflow with its steps, the plan a run copies into a journal.

    :param steps: The workflow's graph.
    :param planning_session_id: The conversation for proposing revisions, separate from runs.
    :param description_source: The planning conversation's journal entry for the proposal
        the description was saved from or kept over, until the description is written
        otherwise.
    """

    steps: list[WorkflowStep]
    planning_session_id: str | None = None
    description_source: str | None = None


class WorkflowList(BaseModel):
    """
    One page of the caller's workflows by name, for ``GET /v1/workflows``.

    :param object: Discriminator; always ``"list"``.
    :param data: The page's workflows, without their steps.
    :param first_id: The page's first workflow ID, or ``None`` when empty.
    :param last_id: The page's last workflow ID, retained for older clients.
    :param next_cursor: Pass it as ``after`` for the next page. Retains the name
        boundary if that workflow is renamed or deleted; ``None`` on the last page.
    :param has_more: Whether another page follows.
    """

    object: Literal["list"] = "list"
    data: list[WorkflowSummary] = Field(default_factory=list)
    first_id: str | None = None
    last_id: str | None = None
    next_cursor: str | None = None
    has_more: bool = False


class SharedWorkflowList(BaseModel):
    """
    One page of the workflows other people shared with the caller, for
    ``GET /v1/workflows/shared``, ordered by ID.

    :param object: Discriminator; always ``"list"``.
    :param data: The page's workflows, without their steps, each with ``viewer_role``
        ``"viewer"`` and its owner's ``owner_display_name``.
    :param next_cursor: Pass it as ``after`` for the next page; ``None`` on the last
        page. A page can be short, even empty, while it is set.
    """

    object: Literal["list"] = "list"
    data: list[WorkflowSummary] = Field(default_factory=list)
    next_cursor: str | None = None


class WorkflowRunProgress(BaseModel):
    """
    Where a run's latest plan stands within its invocation, counted by each
    step's newest status.

    :param total: Steps in that plan, e.g. ``5``.
    :param started: Steps in progress.
    :param done: Steps done.
    :param needs_input: Steps waiting for the user.
    :param failed: Steps that failed.
    """

    total: int
    started: int = 0
    done: int = 0
    needs_input: int = 0
    failed: int = 0


class WorkflowRunStarter(BaseModel):
    """
    The session that started a workflow run.

    :param session_id: That session's ID.
    :param title: Its title; empty when it has none yet.
    """

    session_id: str
    title: str


class WorkflowRunAutomation(BaseModel):
    """
    The automation whose scheduled run started a workflow run.

    :param id: The automation's ID, e.g. ``"0123456789abcdef0123456789abcdef"``.
    :param name: Its name, e.g. ``"Nightly triage"``.
    """

    id: str
    name: str


class WorkflowRun(BaseModel):
    """
    One run of a saved workflow: a session that started it.

    :param id: The run's ID: that of the plan entry that started it.
    :param workflow_id: The saved workflow the run follows.
    :param plan_graph_revision: Stable graph ID, or the earliest position of the
        unchanged legacy graph. ``None`` when authoritative context is unavailable.
    :param session_id: The session that ran it.
    :param title: The session's title; empty when it has none yet.
    :param started_at: Unix epoch seconds when the run's plan was written.
    :param is_current: Whether this is the session's current run, which can take actions.
    :param session_status: The session's status, ``"idle"``, ``"running"`` or
        ``"failed"``, including active direct sub-agents.
    :param background_work_running: Whether background work outlives the session's turn.
    :param sandbox_launching: Whether the session's sandbox is still launching, so
        the run is starting; ``False`` once it is up and for a failed launch.
    :param archived: Whether the session is archived.
    :param progress: Where the run's steps stand.
    :param steps: The latest plan's steps within this invocation.
    :param statuses: Each of those steps' newest status entry; a step with
        none yet is left out.
    :param workflow_name: The workflow's name when it is the caller's own;
        ``None`` for someone else's workflow or a deleted one.
    :param started_by: The session that started it, when another session did
        and the caller can read that session.
    :param automation: The automation whose scheduled run started its session,
        when the caller owns that automation or it is shared with them.
    :param descendant_runs: The first page of the workflow runs below this one:
        those of the sessions its session started while it was current, then
        theirs, each right after the run that started it. Empty on the runs
        listed here.
    :param descendant_run_count: How many workflow runs are below this one, on
        every page.
    :param descendant_runs_cursor: Continues ``descendant_runs`` from
        ``GET /v1/workflows/{workflow_id}/runs/{id}/descendant_runs``;
        ``None`` when they are all here.
    :param descendant_runs_active: Whether any run below this one, on any
        page, is working or waiting for input.
    """

    id: str
    workflow_id: str
    plan_graph_revision: str | int | None = None
    session_id: str
    title: str
    started_at: int
    is_current: bool = False
    session_status: Literal["idle", "running", "failed"]
    background_work_running: bool = False
    sandbox_launching: bool = False
    archived: bool = False
    progress: WorkflowRunProgress
    steps: list[WorkflowStep] = Field(default_factory=list)
    statuses: list[SessionJournalEntry] = Field(default_factory=list)
    workflow_name: str | None = None
    started_by: WorkflowRunStarter | None = None
    automation: WorkflowRunAutomation | None = None
    descendant_runs: list[WorkflowRun] = Field(default_factory=list)
    descendant_run_count: int = 0
    descendant_runs_cursor: str | None = None
    descendant_runs_active: bool = False


class WorkflowRunList(BaseModel):
    """
    One page of a saved workflow's runs, newest first, for
    ``GET /v1/workflows/{id}/runs``.

    :param object: Discriminator; always ``"list"``.
    :param data: The page's runs in sessions the caller can read.
    :param next_cursor: Pass it as ``before`` for the next page; ``None`` on
        the last page.
    """

    object: Literal["list"] = "list"
    data: list[WorkflowRun] = Field(default_factory=list)
    next_cursor: str | None = None


class CreateWorkflowRequest(BaseModel):
    """
    Request body for ``POST /v1/workflows``.

    :param name: One line of at most 80 characters, unique among the caller's
        workflows.
    :param description: What the workflow is for, at most 2,000 characters and
        2,000 stored bytes after compression and the deployment's storage envelope.
    :param steps: Empty or omitted to create a draft. Otherwise a graph with unique
        step IDs, dependencies inside it, no cycles, and at most 100 steps.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str
    steps: list[WorkflowStep] = Field(default_factory=list)


class UpdateWorkflowRequest(BaseModel):
    """
    Request body for ``PATCH /v1/workflows/{workflow_id}``; ``None`` keeps a field.

    :param name: A new name.
    :param description: A new description, subject to the same character and
        stored-byte limits as creation.
    :param expected_description: Apply ``description`` only while the stored
        description is still this text, so one written meanwhile stays.
    :param description_source: The journal entry ID of the planning-chat proposal
        ``description`` was saved from or kept over; a description written without one
        clears it.
    :param steps: New steps, replacing the old ones.
    :param planning_session_id: The private owned session for iterating on the plan.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description: str | None = None
    expected_description: str | None = None
    description_source: str | None = None
    steps: list[WorkflowStep] | None = None
    planning_session_id: str | None = None


class WorkflowDeleted(BaseModel):
    """
    Response for ``DELETE /v1/workflows/{workflow_id}``.

    :param id: The deleted workflow's ID.
    :param object: Discriminator; always ``"workflow.deleted"``.
    :param deleted: Always ``True``.
    """

    id: str
    object: Literal["workflow.deleted"] = "workflow.deleted"
    deleted: Literal[True] = True


class SessionJournalAppendRequest(BaseModel):
    """
    Body of ``POST /v1/sessions/{id}/journal``, sent by the session's runner.

    :param kind: The kind the agent writes.
    :param content: The kind's fields, e.g. ``{"status": "done", "text": "PR merged"}``.
    :param step: The plan step the entry is about.
    :param idempotency_key: Names the write, e.g. ``"tool:<tool call ID>"``; a
        retry with the same key returns the first attempt's entry.
    :param workflow_id: The saved workflow associated with a plan.
    :param start_run: False when saving the current plan as a workflow, preserving
        its progress; True when invoking a saved workflow again.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["status", "note", "plan"]
    content: dict[str, Any]
    step: str | None = None
    idempotency_key: str = Field(min_length=1, max_length=128)
    workflow_id: str | None = None
    start_run: bool = True


class SessionJournalInputRequest(BaseModel):
    """
    Body of ``POST /v1/sessions/{id}/journal/input-requests``, sent by the session's runner.

    :param step: The task in the current plan that waits for the answer, e.g. ``"deploy"``.
    :param questions: 1 to 3 questions, each with a ``question``, a short
        ``header``, 2 to 4 ``options`` (``label``, optional ``description``) and
        an optional ``recommended`` option label.
    :param idempotency_key: Names the request, e.g. ``"tool:<tool call ID>"``; a
        retry with the same key reuses the first attempt's status and question.
    """

    model_config = ConfigDict(extra="forbid")

    step: str
    questions: list[dict[str, Any]]
    idempotency_key: str = Field(min_length=1, max_length=128)


class SessionJournalInputRequested(BaseModel):
    """
    Response of ``POST /v1/sessions/{id}/journal/input-requests``.

    :param entry: The task's ``needs_input`` status.
    :param elicitation_id: The question's elicitation; the runner waits for its answer.
    """

    entry: SessionJournalEntry
    elicitation_id: str


class SessionListItem(BaseModel):
    """
    Lightweight session summary for ``GET /v1/sessions`` list responses.

    Same shape as :class:`SessionResponse` minus ``items``.

    :param id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param agent_id: Durable identifier of the bound agent.
    :param agent_name: Human-readable name of the bound agent,
        e.g. ``"research-agent"``. ``None`` when the agent row
        cannot be found.
    :param harness: Canonical effective harness, including per-session overrides.
    :param status: Derived session lifecycle status.
    :param created_at: Unix epoch seconds of creation.
    :param updated_at: Unix epoch seconds of last update.
    :param title: Optional human-readable title.
    :param labels: Session-scoped guardrails labels.
    :param runner_id: Runner currently bound to the session.
    :param host_id: Host that launched the runner for this session.
    :param runner_online: Strict runner liveness — ``True`` iff a
        runner tunnel is currently registered for this session.
        Matches ``GET /health``'s ``runner_online`` value. Strict:
        a dead runner on a live host reads ``False`` here (no
        host-relaunch optimism folded in), unlike the legacy
        conflated value. ``None`` when the server has no runner
        liveness lookup wired.
    :param host_online: Whether the session's host tunnel is live
        (status online and fresh within the host liveness TTL).
        ``None`` when the session has no ``host_id`` (CLI/local).
        Distinguishes "runner down but host can relaunch" from
        "host offline" for the open-session view; not used by the
        sidebar.
    :param reasoning_effort: Per-session reasoning-effort hint.
    :param permission_level: The requesting user's numeric
        permission level on this session: ``1`` = read, ``2`` =
        edit, ``3`` = manage. ``None`` when permissions are
        disabled.
    :param owner: The user_id of the session owner, or ``None``
        when permissions are disabled. Included so the sidebar
        can display the owner without a separate API call.
    :param external_session_id: Runtime-native session id this
        conversation wraps, e.g. a Claude Code session uuid for
        ``omnigent claude`` sessions. ``None`` for regular
        AP-only conversations. Lets the sidebar / picker render
        a runtime badge without a follow-up GET.
    :param shared_with_others: Whether the requesting user owns this
        session and has granted access to another user (the public link
        alone doesn't count). ``None`` when the requester isn't the owner
        or permissions are disabled, so the grant list never leaks to
        non-owners.
    :param pending_elicitations_count: Number of approval prompts
        currently waiting on this session. Powers the sidebar's
        "needs attention" badge so a user with several sessions
        running can tell which ones are blocked on them without
        opening each chat. Sourced from the Omnigent server's in-memory
        :mod:`omnigent.runtime.pending_elicitations` index,
        which mirrors every ``response.elicitation_request`` event
        passing through ``session_stream`` and decrements when a
        verdict is dispatched. ``0`` when the session has no
        outstanding elicitations.
    :param pending_elicitations_revision: Changes on every park and resolve
        of this session's prompts, so a client sees a re-asked prompt even when
        the count reads the same. Clients fall back to the count and
        ``updated_at`` when a server omits it.
    :param background_work_running: ``True`` while work outlives the
        session's ended turn, such as a background shell or a Codex goal that
        keeps running between turns. The sidebar shows such a session as
        working; ``status`` stays as reported, so the session still takes a new
        message. ``False`` while the session's runner is offline.
    :param blocked_on: Why the session's agent is parked on a terminal prompt,
        e.g. ``"permission prompt"``, from the last status edge, truncated to
        128 characters. The sidebar shows such a session as needing input even
        when no web card exists for the prompt. ``None`` when it is not parked
        or its runner is offline.
    :param workspace: Absolute path on disk where the runner cd's,
        e.g. ``"/Users/corey/universe/src/foo"``. ``None`` for
        sessions that haven't been bound to a host workspace.
    :param git_branch: Git branch checked out in the session's
        worktree, e.g. ``"feature/login"``. Set only when the
        session was created with a server-created git worktree;
        ``None`` otherwise. The Web UI uses a non-``None`` value to
        offer the "delete local branch" cleanup checkbox on session
        delete. See designs/SESSION_GIT_WORKTREE.md.
    :param archived: Whether the session is archived. Archived
        sessions are returned by ``GET /v1/sessions`` only when the
        request passes ``include_archived=true``; the sidebar groups
        them into a dedicated "Archived" section. ``False`` for
        normal sessions.
    :param comments_count: Total number of review comments (any
        status) on this session. Together with
        ``comments_updated_at`` it forms a change fingerprint: an
        add or edit bumps the timestamp, a delete changes the count,
        so the web client can invalidate its cached comment list
        when either field changes in a ``WS /v1/sessions/updates``
        frame. ``0`` when the session has no comments or the server
        has no comment store wired.
    :param comments_updated_at: Unix epoch **microseconds** of the
        most recently mutated comment on this session (max
        ``updated_at`` across its comments). Microsecond precision
        keeps back-to-back mutations within one second
        distinguishable while staying an exact integer in JavaScript;
        clients only compare it for change. ``None`` when the session
        has no comments or the server has no comment store wired.
    :param viewer_last_seen: The *requesting user's* "last seen"
        wall-clock baseline in seconds for this session, or ``None``
        when they have never seen it. Per-viewer (built from the
        server's in-memory per-user read-state, written by
        ``PUT /v1/sessions/{id}/read-state``); the unread dot shows
        when ``updated_at > viewer_last_seen`` and the session is
        finished. In-memory only — resets on a server restart.
    :param viewer_unread: Whether the *requesting user* explicitly
        marked this session unread. Per-viewer; lifts the active-row
        dot suppression on the client. ``False`` by default.
    :param viewer_read_state_revision: Epoch-microsecond revision of the
        *requesting user's* latest read-state write for this session, or
        ``None``. Increases with every write on the serving replica;
        in-memory only.
    :param search_snippet: Excerpt of the chat content that matched the
        request's ``search_query``, centered on the match with ``…``
        marking elided ends, so the search UI can show *where* a session
        matched in its body. Present whenever the query hit an item body
        (even if the title also matched); ``None`` on non-search reads and
        when only the title matched.
    :param pull_request: The session's first linked pull request, or
        ``None`` when it has none.
    :param pull_requests_synced: Whether the server has imported the session's
        PRs from its host, so a missing ``pull_request`` means "none" rather than
        "not known yet". ``None`` on servers without PR storage.
    """

    family: SessionFamily | None = None
    id: str
    agent_id: str
    agent_name: str | None = None
    harness: str | None = None
    status: Literal["idle", "running", "waiting", "failed"]
    created_at: int
    updated_at: int
    title: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    runner_id: str | None = None
    host_id: str | None = None
    runner_online: bool | None = None
    host_online: bool | None = None
    reasoning_effort: str | None = None
    permission_level: int | None = None
    owner: str | None = None
    external_session_id: str | None = None
    shared_with_others: bool | None = None
    pending_elicitations_count: int = 0
    # Changes on every park and resolve of this session's prompts, even when the
    # count reads the same (a re-ask within one stream tick). Clients key their
    # prompt snapshot on it. Absent from older servers.
    pending_elicitations_revision: int = 0
    background_work_running: bool = False
    blocked_on: str | None = None
    workspace: str | None = None
    git_branch: str | None = None
    archived: bool = False
    comments_count: int = 0
    comments_updated_at: int | None = None
    viewer_last_seen: int | None = None
    viewer_unread: bool = False
    viewer_read_state_revision: int | None = None
    search_snippet: str | None = None
    parent_session_id: str | None = None
    # First-class project this session is filed under, or ``None`` when
    # unfiled. Lets the sidebar group sessions by project without a follow-up
    # GET.
    project_id: str | None = None
    pull_request: SessionPullRequestSummary | None = None
    pull_requests_synced: bool | None = None


class SessionPageBoundary(BaseModel):
    """Last visible primary-page row, before family context is appended."""

    id: str
    created_at: int
    updated_at: int


class SessionList(BaseModel):
    """Paginated list of sessions; ``data`` is a page of ``SessionListItem``."""

    object: Literal["list"] = "list"
    data: list[SessionListItem] = Field(default_factory=list)
    first_id: str | None = None
    last_id: str | None = None
    has_more: bool = False
    page_boundary: SessionPageBoundary | None = None


class AgentCost(BaseModel):
    """
    Display cost of one agent in a session tree.

    :param id: Session id, e.g. ``"conv_child123"``.
    :param cost_usd: Priced USD cost of this agent including its sub-agents
        (the same total its own session reports), or ``None`` when nothing
        in that subtree is priced.
    :param estimated_cost_usd: When ``cost_usd`` is ``None``, an ancestor
        harness's transcript estimate for this agent, which that ancestor's
        total already includes; otherwise ``None``.
    """

    id: str
    cost_usd: float | None = None
    estimated_cost_usd: float | None = None


class AgentCostList(BaseModel):
    """A page of costs for a session and its descendants; ``data`` lists ``AgentCost``."""

    object: Literal["list"] = "list"
    data: list[AgentCost] = Field(default_factory=list)
    first_id: str | None = None
    last_id: str | None = None
    has_more: bool = False


class ChildSessionList(BaseModel):
    """Paginated list of child sessions; ``data`` is a page of ``ChildSessionSummary``."""

    object: Literal["list"] = "list"
    data: list[ChildSessionSummary] = Field(default_factory=list)
    first_id: str | None = None
    last_id: str | None = None
    has_more: bool = False


class _SessionItemCommon(BaseModel):
    """Store-assigned fields shared by every flattened session item."""

    id: str = Field(description='Store-assigned item ID, e.g. ``"msg_abc123"``.')
    response_id: str = Field(description="ID of the task/response that produced this item.")
    status: str = Field(description='Item status, e.g. ``"completed"``.')
    created_at: int = Field(description="Unix epoch seconds of creation.")
    created_by: str | None = Field(
        default=None,
        description="Identity of the human author; omitted for agent, tool, and system items.",
    )


class SessionContentBlock(BaseModel):
    """
    One ``content`` or ``summary`` block of a message or reasoning item.

    Blocks are heterogeneous (``input_text``, ``output_text``,
    ``input_image``, ``summary_text``, ...), so kinds other than text
    carry extra keys.

    :param type: Block kind, e.g. ``"input_text"`` or ``"output_text"``.
    :param text: Text body of a text block; absent for other kinds.
    """

    model_config = ConfigDict(extra="allow")

    type: str
    text: str | None = None


class SessionMessageItem(_SessionItemCommon):
    """
    ``message`` item as returned by ``GET /v1/sessions/{id}/items``.

    Mirrors ``MessageData`` field for field. The entity keeps the blocks
    as free-form dicts, so this variant spells out the typed block shape
    instead of inheriting it.

    :param type: Always ``"message"``.
    :param role: ``"user"`` or ``"assistant"``.
    :param content: Content blocks in order.
    :param model: Agent name; present on assistant messages, absent on
        user messages.
    :param is_meta: ``True`` for durable context hidden from user-facing
        transcripts; omitted when ``False``.
    :param user_authored: ``True`` for confirmed or conservatively
        preserved user input; omitted when ``False``.
    :param origin: What sent a user message no human typed, e.g. ``"loop"``
        for a recurring prompt; omitted when unset.
    :param subagent_return_id: Native task id of an explicitly completed
        child; omitted when unset.
    :param interrupted: ``True`` for a partial assistant response from an
        interrupted turn; omitted when ``False``.
    :param stream_message_id: Native live-preview stream finalized by this
        assistant message.
    :param phase: Assistant-only harness label, e.g. ``"commentary"``;
        omitted when unset.
    :param startup_options: Request options kept while a startup input
        awaits delivery; omitted when unset.
    """

    type: Literal["message"]
    role: Literal["user", "assistant"]
    content: list[SessionContentBlock]
    model: str | None = None
    is_meta: bool = False
    user_authored: bool = False
    origin: str | None = None
    subagent_return_id: str | None = None
    interrupted: bool = False
    stream_message_id: str | None = None
    phase: str | None = None
    startup_options: StartupInputOptions | None = None


class SessionFunctionCallItem(_SessionItemCommon, FunctionCallData):
    """``function_call`` item: common fields plus ``FunctionCallData``."""

    type: Literal["function_call"]


class SessionFunctionCallOutputItem(_SessionItemCommon, FunctionCallOutputData):
    """``function_call_output`` item: common fields plus ``FunctionCallOutputData``."""

    type: Literal["function_call_output"]


class SessionErrorItem(_SessionItemCommon, ErrorData):
    """``error`` item: common fields plus ``ErrorData``."""

    type: Literal["error"]


class SessionReasoningItem(_SessionItemCommon):
    """
    ``reasoning`` item as returned by ``GET /v1/sessions/{id}/items``.

    Mirrors ``ReasoningData`` field for field, with its text blocks typed
    as ``SessionContentBlock`` like message content.

    :param type: Always ``"reasoning"``.
    :param model: Agent name.
    :param summary: Summary text blocks,
        e.g. ``[{"type": "summary_text", "text": "..."}]``.
    :param content: Raw reasoning text blocks; absent when redacted.
    :param encrypted_content: Encrypted reasoning content; absent when none.
    """

    type: Literal["reasoning"]
    model: str
    summary: list[SessionContentBlock]
    content: list[SessionContentBlock] | None = None
    encrypted_content: str | None = None


class SessionCompactionItem(_SessionItemCommon, CompactionData):
    """``compaction`` item: common fields plus ``CompactionData``."""

    type: Literal["compaction"]


class SessionNativeToolItem(_SessionItemCommon, NativeToolData):
    """``native_tool`` item: common fields plus ``NativeToolData``."""

    type: Literal["native_tool"]


class SessionResourceEventItem(_SessionItemCommon, ResourceEventData):
    """``resource_event`` item: common fields plus ``ResourceEventData``."""

    type: Literal["resource_event"]


class SessionRoutingDecisionItem(_SessionItemCommon, RoutingDecisionData):
    """``routing_decision`` item: common fields plus ``RoutingDecisionData``."""

    type: Literal["routing_decision"]


class SessionSlashCommandItem(_SessionItemCommon, SlashCommandData):
    """``slash_command`` item: common fields plus ``SlashCommandData``."""

    type: Literal["slash_command"]


class SessionTerminalCommandItem(_SessionItemCommon, TerminalCommandData):
    """``terminal_command`` item: common fields plus ``TerminalCommandData``."""

    type: Literal["terminal_command"]


class SessionItem(
    RootModel[
        Annotated[
            SessionMessageItem
            | SessionFunctionCallItem
            | SessionFunctionCallOutputItem
            | SessionErrorItem
            | SessionReasoningItem
            | SessionCompactionItem
            | SessionNativeToolItem
            | SessionResourceEventItem
            | SessionRoutingDecisionItem
            | SessionSlashCommandItem
            | SessionTerminalCommandItem,
            Field(discriminator="type"),
        ]
    ]
):
    """One record of ``GET /v1/sessions/{id}/items``; ``type`` selects the variant."""


class SessionItemList(BaseModel):
    """Paginated list of session items; ``data`` is a page of ``SessionItem``."""

    object: Literal["list"] = "list"
    data: list[SessionItem] = Field(default_factory=list)
    first_id: str | None = None
    last_id: str | None = None
    has_more: bool = False


class SideChatSummary(BaseModel):
    """
    A side chat listed in its parent session's Workspace rail.

    :param id: Side-chat session id, e.g. ``"conv_side123"``.
    :param object: Fixed resource type, always ``"side_chat"``.
    :param created_at: Unix epoch seconds when the side chat was created.
    :param title: The side chat's title, when available.
    :param source_response_id: The parent response the side chat was forked from, e.g.
        ``"resp_abc123"``; the parent's transcript links the side chat under it. ``None``
        when the side chat was not started from a response.
    """

    id: str
    object: Literal["side_chat"] = "side_chat"
    created_at: int
    title: str | None = None
    source_response_id: str | None = None


class SideChatList(BaseModel):
    """Paginated list of side chats; ``data`` is a page of ``SideChatSummary``."""

    object: Literal["list"] = "list"
    data: list[SideChatSummary] = Field(default_factory=list)
    first_id: str | None = None
    last_id: str | None = None
    has_more: bool = False


# ── Permissions ────────────────────────────────────────────────────


class GrantPermissionRequest(BaseModel):
    """
    Request body for ``PUT /v1/sessions/{id}/permissions``.

    :param user_id: The user to grant access to, e.g.
        ``"alice@example.com"`` or ``"__public__"`` for public
        access subject to the server's public permission ceiling.
    :param level: Numeric permission level: ``1`` = read,
        ``2`` = edit, ``3`` = manage.
    :param ensure_minimum: Preserve a stronger existing grant atomically.
    """

    user_id: str
    level: int = Field(ge=1, le=3)
    ensure_minimum: bool = False


class PermissionObject(BaseModel):
    """
    API representation of a session permission grant.

    :param user_id: The grantee, e.g. ``"alice@example.com"``.
    :param conversation_id: The session, e.g.
        ``"conv_abc123"``.
    :param level: Numeric permission level (1=read, 2=edit,
        3=manage).
    """

    user_id: str
    conversation_id: str
    level: int


# ─────────────────────────────────────────────────────────────────────
# STREAM EVENTS — typed Pydantic union for SSE event boundary
# ─────────────────────────────────────────────────────────────────────
#
# Every event the server emits over its SSE endpoints is a Pydantic
# class with a ``type: Literal[...]`` discriminator, and the
# ``ServerStreamEvent`` annotated union routes raw event dicts to the
# right concrete model. The single definition lives in
# ``omnigent_client.wire`` so the client can validate envelopes without
# this package; this module re-exports it for server and runtime code.
#
# The SSE endpoint is:
#
# * ``GET /v1/sessions/{id}/stream`` — session live-tail (multiplexes
#   the underlying response stream and surfaces queue/interrupt
#   semantics).
#
# Two event families coexist:
#
# * ``session.*`` — session-scoped lifecycle events
#   (:class:`SessionStatusEvent`, :class:`SessionInputConsumedEvent`,
#   :class:`SessionInterruptedEvent`, :class:`SessionCreatedEvent`).
# * ``response.*`` — pass-through Responses-API events emitted by the
#   executor; the session stream multiplexes them unchanged.
#
# Channel split (per ``designs/session_rearchitecture.md`` §3 "Two
# channels"). Each event variant is conceptually either *transient*
# or *persistent*:
#
# * Transient (SSE-only) — text/reasoning deltas, turn lifecycle
#   events, ``session.*`` lifecycle events, retry/heartbeat/error
#   signals, ``approval_required``. Fire-and-forget on the SSE
#   stream — NOT persisted.
# * Persistent (POST + SSE replay) — assistant messages, tool calls,
#   tool results, and compaction summaries. Persist-then-publish is
#   enforced inside ``_persist_and_stream``.
#
# Wire-shape note: the server today emits some events with a flat
# shape (``{"type": ..., <fields>}``) and others with a nested
# ``{"type": ..., "data": {...}}`` envelope. The Pydantic models
# match the wire shapes verbatim — see each model's docstring for the
# emit site reference.
#
# Forward-compatibility note: every event model uses ``ConfigDict(
# extra="ignore")`` so harnesses (or AP) can add new fields to an
# event in a future contract revision without breaking older
# parsers — see ``designs/SERVER_HARNESS_CONTRACT.md`` §Validation
# discipline (loose by default).
# ─────────────────────────────────────────────────────────────────────


# ── Runner-internal events (not in ServerStreamEvent) ──────────────


class InjectionConsumedEvent(_SSEEventBase):
    """
    Runner-internal marker: a mid-turn injection was consumed.

    Emitted by the executor adapter (``_watch_injections``) once the
    inner executor accepts a live mid-turn injection into the running
    turn. It rides the harness→runner turn stream and is intercepted by
    the runner's proxy_stream relay: the runner drops the buffered copy
    of the matching message so it is NOT re-delivered as a continuation
    turn (RUNNER_MESSAGE_INGEST.md Part B). This event is **never**
    published to the client session stream or relayed upstream — it is
    purely a runner-internal exactly-once handshake.

    :param type: Always ``"injection.consumed"``.
    :param injection_id: Correlation id the runner stamped on the
        forwarded injection, e.g. ``"inj_ab12cd34ef56"``. Matches the
        ``injection_id`` on the buffered message the runner drops.
    :param delivery_unconfirmed: ``True`` when the harness may hold the
        message but could not confirm it, so the runner tells the person to
        check the native terminal instead of resending it.
    """

    type: Literal["injection.consumed"]
    injection_id: str
    delivery_unconfirmed: bool = False


# ── Discriminated union ─────────────────────────────────────────────


# Frozen set of every wire ``type`` literal across the union.
# Derived from :data:`ServerStreamEvent` so adding a new event variant
# to the union automatically updates the drift-detection set — there
# is no second list to keep in sync.
#
# ``ServerStreamEvent`` is ``Annotated[A | B | ..., Field(...)]``;
# ``get_args`` returns ``(A | B | ..., FieldInfo)``. The first element
# is the union, whose own ``get_args`` yields the variant classes.
_KNOWN_EVENT_TYPES: frozenset[str] = frozenset(
    # ``model_fields["type"].annotation`` is the ``Literal[...]``
    # carried by each variant; ``.__args__[0]`` extracts the
    # single string literal.
    cls.model_fields["type"].annotation.__args__[0]
    for cls in get_args(get_args(ServerStreamEvent)[0])
)


def is_known_event(name: str) -> bool:
    """
    Return whether ``name`` is a wire ``type`` literal in the union.

    Used by the drift-detection test
    (``tests/server/test_stream_events.py``): integration tests
    patch :func:`omnigent.runtime.session_stream.publish` to
    call this on every emitted ``event["type"]``; any string not
    in the union fails the test, catching new emissions that
    bypassed the source of truth.

    :param name: Candidate wire name to check, e.g.
        ``"response.output_text.delta"``.
    :returns: ``True`` if ``name`` is the ``type`` literal of a
        :data:`ServerStreamEvent` variant, ``False`` otherwise.
    """
    return name in _KNOWN_EVENT_TYPES


# Events the harness may emit on its per-turn SSE stream that are
# runner-internal: the runner intercepts and consumes them (matching by
# ``type`` on the raw frame, see ``omnigent/runner/app.py`` proxy_stream)
# and never relays them to clients. They are deliberately NOT part of the
# public :data:`ServerStreamEvent` union / openapi. This alias types the
# scaffold's per-turn event queue, which carries both the public events and
# these internal markers. See ``designs/RUNNER_MESSAGE_INGEST.md`` Part B.


class PolicyEvaluationRequestEvent(_SSEEventBase):
    """
    Runner-internal marker: harness requests policy evaluation.

    Emitted by the executor adapter before or after an LLM call so
    the runner can evaluate ``LLM_REQUEST`` / ``LLM_RESPONSE``
    policies on the Omnigent server. The runner intercepts this event in
    ``proxy_stream``, calls the Omnigent server's
    ``POST /sessions/{id}/policies/evaluate`` endpoint, and posts
    the verdict back to the harness as a ``policy_verdict`` inbound
    event. This event is **never** relayed to external clients —
    it is purely a runner↔harness handshake.

    :param type: Always ``"policy_evaluation.requested"``.
    :param evaluation_id: Unique correlation id for this
        evaluation, e.g. ``"poleval_abc123"``. The runner echoes
        it back in the ``policy_verdict`` inbound event so the
        scaffold can resolve the correct parked Future.
    :param phase: Proto-style phase string, e.g.
        ``"PHASE_LLM_REQUEST"`` or ``"PHASE_LLM_RESPONSE"``.
    :param data: Event data dict passed to the Omnigent server's
        policy evaluate endpoint, e.g.
        ``{"model": "gpt-4o", "messages_count": 42}``.
    """

    type: Literal["policy_evaluation.requested"]
    evaluation_id: str
    phase: str
    data: dict[str, Any]


class SubagentStartedEvent(_SSEEventBase):
    """
    Runner-internal marker: the harness agent spawned a sub-agent.

    ACP agents that delegate report it in their own dialect (see
    :mod:`omnigent.inner.acp_subagents`); the executor normalizes that to a
    :class:`~omnigent.inner.executor.SubAgentStarted`, which the adapter emits as
    this event. The runner intercepts it in ``proxy_stream`` and POSTs
    ``external_subagent_start`` to the Omnigent server, minting a child session so
    the web "Subagents" panel lists one row per child. **Never** relayed to
    external clients — the client learns of the child via ``session.created``.

    :param type: Always ``"subagent.started"``.
    :param child_key: Stable, per-turn-unique id for the sub-agent — the
        idempotency key when the child is minted and the correlation key for the
        later :class:`SubagentCompletedEvent`.
    :param title: Short human label for the row, e.g. ``"mathutils"``.
    :param task: The instruction the sub-agent was given.
    """

    type: Literal["subagent.started"]
    child_key: str
    title: str
    task: str = ""


class SubagentCompletedEvent(_SSEEventBase):
    """
    Runner-internal marker: a previously-announced sub-agent finished.

    Emitted by the adapter from a
    :class:`~omnigent.inner.executor.SubAgentCompleted`. The runner records the
    outcome on the child session minted for the matching ``child_key`` (status +
    the summary as its output). **Never** relayed to external clients.

    :param type: Always ``"subagent.completed"``.
    :param child_key: Matches the :attr:`SubagentStartedEvent.child_key`.
    :param ok: Whether the sub-agent reported success.
    :param summary: The sub-agent's closing summary.
    """

    type: Literal["subagent.completed"]
    child_key: str
    ok: bool = True
    summary: str = ""


class SubagentToolCallEvent(_SSEEventBase):
    """
    Runner-internal marker: an ACP sub-agent ran a tool call.

    Emitted by the adapter from a
    :class:`~omnigent.inner.executor.SubAgentToolCall` — a call the sub-agent
    made inside its delegated work, which belongs in the child's transcript, not
    the parent stream. The runner appends it as a ``function_call`` conversation
    item on the child session minted for the matching ``child_key``. **Never**
    relayed to external clients.

    :param type: Always ``"subagent.tool_call"``.
    :param child_key: Matches the :attr:`SubagentStartedEvent.child_key`.
    :param call_id: The tool call's id, used as the child item's ``call_id``.
    :param name: Human tool label for the card, e.g. ``"Wrote mathutils.py"``.
    :param arguments: JSON-encoded arguments string (the tool's raw input).
    """

    type: Literal["subagent.tool_call"]
    child_key: str
    call_id: str
    name: str
    arguments: str = ""


class HarnessModelOptionsEvent(_SSEEventBase):
    """
    Runner-internal marker: the models the harness agent itself offers.

    Emitted by the adapter from a
    :class:`~omnigent.inner.executor.ModelOptionsReported`. The runner POSTs it to
    the server as ``external_model_options`` so the session's model picker lists
    them. **Never** relayed to external clients.

    :param type: Always ``"harness.model_options"``.
    :param models: Picker rows; ``isDefault`` marks the model a reset returns to.
    """

    type: Literal["harness.model_options"]
    models: list[NativeModelOption]


HarnessStreamEvent = (
    ServerStreamEvent
    | InjectionConsumedEvent
    | PolicyEvaluationRequestEvent
    | HarnessModelOptionsEvent
    | SubagentStartedEvent
    | SubagentCompletedEvent
    | SubagentToolCallEvent
)


# ── User settings ─────────────────────────────────────────────────


class ManagedMemorySettings(BaseModel):
    """The caller's workspace-wide choice, independent of service availability."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(strict=True)


class SessionTitleInstructionsRequest(BaseModel):
    """Replace the caller's title instructions; null or blank clears them.

    The stripped value may hold at most 4,000 characters. The raw bound only
    caps request size before stripping.
    """

    instructions: str | None = Field(..., max_length=16_000)

    model_config = ConfigDict(extra="forbid")


class SessionTitleInstructionsResponse(BaseModel):
    """The caller's saved title instructions and the limit the server enforces."""

    instructions: str | None
    max_chars: int


# ── Projects ──────────────────────────────────────────────────────


class ProjectOrderRequest(BaseModel):
    """Rank owned project IDs; unranked projects append in discovery order.

    Null selects alphabetical mode without erasing the remembered manual IDs.
    The serialized preference must fit in 65,535 bytes after compression and
    framing; lists below the 10,000-ID limit can still exceed this byte limit.
    """

    ordered_project_ids: (
        list[Annotated[str, Field(min_length=32, max_length=32, pattern="^[0-9a-f]{32}$")]] | None
    ) = Field(..., max_length=10000)


class ProjectOrderResponse(BaseModel):
    """Current sorting mode and the manual order retained in either mode."""

    sort_mode: Literal["alphabetical", "manual"]
    ordered_project_ids: list[str] | None


class ProjectObject(BaseModel):
    """
    A first-class project (see ``designs/PROJECTS_PRD.md``).

    :param id: Project id (bare 32-char hex).
    :param object: Discriminator; always ``"project"``.
    :param name: Human-readable project name, unique per owner.
    :param created_at: Unix epoch seconds at creation.
    :param updated_at: Unix epoch seconds of the last write, or ``None``.
    :param config: Default session settings as an opaque JSON object (host,
        workspace, harness, model, reasoning effort, git base-branch, …). Empty
        when the project stores no defaults. The key vocabulary is owned by the
        client; the server persists and returns it whole. Values are hints the
        new-chat dialog pre-fills, not enforced requirements.
    """

    id: str
    object: Literal["project"] = "project"
    name: str
    created_at: int
    updated_at: int | None = None
    config: dict[str, Any] = Field(default_factory=dict)


class SharedProjectObject(ProjectObject):
    """A shared project with the caller's permission level."""

    shared: Literal[True] = True
    permission_level: int
    owner_id: str | None = None


class ProjectList(BaseModel):
    """Response for ``GET /v1/projects``.

    :param object: Discriminator; always ``"list"``.
    :param data: The caller's projects.
    """

    object: Literal["list"] = "list"
    data: list[ProjectObject]
    shared_projects: list[SharedProjectObject] | None = None
    shared_next_cursor: str | None = None


class SessionProjectSummary(BaseModel):
    """A first-class project folder in ``GET /v1/sessions/projects``.

    :param id: Required project id.
    :param name: Project display name.
    :param icon: Chosen emoji icon from ``config``, or ``None`` when unset.
    :param muted: Whether the owner muted the project's notifications.
    :param factory_enabled: Whether the project's config enables Factory.
    """

    id: str
    name: str
    icon: str | None = None
    muted: bool = False
    factory_enabled: bool = False


class CreateProjectRequest(BaseModel):
    """
    Request body for ``POST /v1/projects``.

    :param name: Human-readable project name. Trimmed; must be non-empty and
        at most 100 characters; unique among the caller's projects.
    :param config: Optional default session settings (opaque JSON object).
        Omitted / empty stores no defaults.
    :param factory_enabled: Whether the caller intends to turn on Factory after
        creation. This lets the server validate connected-host runtime defaults
        before the project row is written; Factory opt-in remains a separate route.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    config: dict[str, Any] = Field(default_factory=dict)
    factory_enabled: Annotated[bool, Strict()] = False

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        """Trim and bound the project name.

        :param value: The raw name from the request.
        :returns: The trimmed name.
        :raises ValueError: If empty/whitespace-only or over 100 chars.
        """
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("name must not be empty")
        if len(trimmed) > 100:
            raise ValueError("name must be at most 100 characters")
        return trimmed


class UpdateProjectRequest(BaseModel):
    """
    Request body for ``PATCH /v1/projects/{project_id}``.

    All fields optional; ``None`` leaves a field unchanged.

    :param name: New project name. ``None`` leaves it unchanged; otherwise
        trimmed, non-empty, at most 100 characters.
    :param config: New config object to replace the stored one. ``None`` leaves
        it unchanged; an empty object ``{}`` clears the stored defaults.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    config: dict[str, Any] | None = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str | None) -> str | None:
        """Trim and bound the project name when provided.

        :param value: The raw name from the request, or ``None``.
        :returns: The trimmed name, or ``None``.
        :raises ValueError: If provided but empty/whitespace-only or over 100.
        """
        if value is None:
            return None
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("name must not be empty")
        if len(trimmed) > 100:
            raise ValueError("name must be at most 100 characters")
        return trimmed
