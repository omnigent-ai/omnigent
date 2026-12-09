"""Pydantic models for the API layer — request/response shapes AND
SSE stream events.

This module is split into two sections, separated by a clearly marked
delineator further down:

1. Request and response body schemas for the JSON endpoints.
2. SSE event payload models — the discriminated union that every
   event the server emits over its SSE endpoints validates against.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal, Self, get_args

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
from omnigent.entities.project import (
    PROJECT_IDENTITY_MAX_COUNT,
    SETUP_PROPOSAL_REASON_MAX_CHARS,
    SETUP_ROLE_SUMMARY_MAX_CHARS,
)
from omnigent.entities.project_ticket import UpdateTicketStages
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
    ``env`` is still fully excluded.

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
        ``"pending"``, or ``"disabled"``; other harness values pass through.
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
    :param reconnect_error: On a reconnect response, the harness's reason the
        reconnect failed, or ``None`` when it succeeded.
    """

    live: bool
    reason: Literal["not_running", "unsupported", "unavailable"] | None = None
    detail: str | None = None
    servers: list[LiveMCPServerStatus] = Field(default_factory=list)
    reconnect_error: str | None = None


class ReconnectLiveMCPServerRequest(BaseModel):
    """Body for reconnecting one MCP server in a session's running harness."""

    model_config = ConfigDict(extra="forbid")

    # A blank name can never match a server, so reject it before asking the runner.
    name: str = Field(min_length=1, max_length=256, pattern=r"\S")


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
    # Default native permission mode for new sessions; null restores the harness default.
    permission_mode: str | None = Field(default=None, min_length=1, max_length=64)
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
    permission_mode: str | None = None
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
    project_id: str | None = Field(
        default=None,
        description="The project a role's agent belongs to; null for every other agent.",
    )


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


class ConversationRef(BaseModel):
    """
    Lightweight reference to a conversation, used in request and
    response bodies where only the conversation ID is needed.

    :param id: Conversation identifier, e.g. ``"conv_abc123"``.
    """

    id: str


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


class UsageDetails(BaseModel):
    """
    Breakdown of output token usage.

    :param reasoning_tokens: Number of tokens consumed by
        chain-of-thought reasoning.
    """

    reasoning_tokens: int = 0


class Usage(BaseModel):
    """
    Token usage statistics for a response.

    :param input_tokens: Number of input (prompt) tokens consumed.
    :param output_tokens: Number of output (completion) tokens
        generated.
    :param output_tokens_details: Breakdown of output token usage
        (e.g. reasoning tokens).
    :param total_tokens: Sum of input and output tokens across all
        LLM sub-calls for this turn (billing total).
    :param context_tokens: Context-fill estimate for the next turn —
        set only by executors that make multiple LLM sub-calls per
        turn (e.g. ``openai-agents``).  For single-call executors
        this is absent and ``total_tokens`` serves the same purpose.
        The toolbar context ring and ``/context`` command use this
        field when present, falling back to ``total_tokens``.
    :param cache_read_input_tokens: Prompt tokens served from a
        provider prompt cache (cache hit), billed at a reduced rate.
        Reported by Anthropic-style providers as a count *separate*
        from ``input_tokens`` (which carries only the non-cached
        portion); ``0`` when the provider does not break out cache
        usage. Consumed by the cache-aware server-side cost path.
    :param cache_creation_input_tokens: Prompt tokens written to the
        provider prompt cache (cache creation), billed at a premium
        rate. Like ``cache_read_input_tokens``, this is separate from
        ``input_tokens``; ``0`` when not reported.
    :param model: The LLM model the harness actually used for this
        turn, e.g. ``"claude-opus-4-8"`` or ``"databricks-gpt-5-5"``.
        Reported by relay executors so the server-side cost path can
        price the turn even when the agent spec pins no ``llm.model``
        (e.g. supervisors that delegate / use the harness default).
        ``None`` when the executor doesn't report it; the cost path
        then falls back to the session override / spec model.
    :param cost_usd: Authoritative per-turn cost in USD reported
        directly by the harness/provider (e.g. GitHub Copilot's
        AI-credit total). When present, the server-side cost path uses
        it in preference to the catalog token-price estimate; ``None``
        when the harness doesn't report a cost (the common case, where
        cost is computed from token counts x catalog pricing).
    """

    input_tokens: int = 0
    output_tokens: int = 0
    output_tokens_details: UsageDetails = Field(default_factory=UsageDetails)
    total_tokens: int = 0
    context_tokens: int | None = None
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    model: str | None = None
    cost_usd: float | None = None


class ErrorDetail(BaseModel):
    """
    Machine-readable error information attached to a failed response.

    :param code: Error code string, e.g. ``"server_error"``,
        ``"invalid_input"``.
    :param message: Human-readable error description. Always populated; older
        clients render this verbatim.
    :param title: Optional short headline naming what went wrong, e.g.
        ``"Claude Code can't run as root"``. Present when the runner
        recognized the failure (see ``omnigent.runner.launch_failure``); lets
        the UI show a clear card title instead of the raw ``code``.
    :param cause: Optional one/two-sentence explanation of why it failed.
        Paired with ``title``.
    :param remediation: Optional concrete next step to fix it, e.g. a command
        to run. ``None`` when there is no single clear fix.
    :param undelivered: ``True`` when the harness reports it never received the
        message this turn carried (it failed before delivery), so the sender's
        queued copy is the only record of it; absent otherwise.
    """

    code: str
    message: str
    title: str | None = None
    cause: str | None = None
    remediation: str | None = None
    undelivered: bool | None = None


class ErrorResponse(BaseModel):
    """
    The body every failed request carries: a single ``error`` object.

    Mirrors what the FastAPI exception handler emits for an
    :class:`~omnigent.errors.OmnigentError`, so documented error responses
    and the runtime envelope stay the same shape.

    :param error: Machine-readable detail about the failure.
    """

    error: ErrorDetail


class IncompleteDetails(BaseModel):
    """
    Details explaining why a response is incomplete.

    :param reason: Reason the response stopped early, e.g.
        ``"max_output_tokens"``, ``"max_tool_calls"``.
    """

    reason: str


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


class ResponseObject(BaseModel):
    """
    API representation of a response (task execution result).

    :param id: Unique response identifier, e.g.
        ``"resp_abc123"``.
    :param object: Fixed resource type, always ``"response"``.
    :param status: Lifecycle status, one of ``"queued"``,
        ``"in_progress"``, ``"completed"``, ``"failed"``,
        ``"incomplete"``, ``"cancelled"``.
    :param model: Agent name that produced this response,
        e.g. ``"research-agent"``.
    :param created_at: Unix epoch timestamp of creation.
    :param completed_at: Unix epoch timestamp of completion, or
        ``None`` if not yet complete.
    :param output: Heterogeneous output items (messages,
        reasoning, function_calls) serialized as dicts; shape
        varies by item type. Empty for non-completed responses.
    :param background: Whether this response was created as a
        background task.
    :param store: Whether this response is persisted. Always
        ``True``.
    :param usage: Token usage statistics, or ``None`` if not
        yet available.
    :param previous_response_id: ID of the prior response in
        the conversation thread, or ``None`` for the first turn.
    :param conversation: Reference to the owning conversation.
    :param instructions: Per-request system instructions composed
        additively with the agent's own, or ``None``.
    :param reasoning: Reasoning configuration,
        e.g. ``{"effort": "medium"}``.
    :param error: Error details if the response failed.
    :param incomplete_details: Details if the response is
        incomplete (e.g. hit token limit).
    """

    id: str
    object: str = "response"
    status: str
    model: str
    created_at: int
    completed_at: int | None = None
    # Heterogeneous output items (messages, reasoning, function_calls);
    # shape varies by item type.
    output: list[dict[str, Any]] = Field(default_factory=list)
    background: bool = False
    store: bool = True
    usage: Usage | None = None
    previous_response_id: str | None = None
    conversation: ConversationRef | None = None
    instructions: str | None = None
    reasoning: dict[str, str] | None = None
    error: ErrorDetail | None = None
    incomplete_details: IncompleteDetails | None = None


class FailedResponseObject(BaseModel):
    """Response payload for failures raised before response allocation.

    Transport and setup failures can terminate a turn before the harness has
    assigned the metadata required by :class:`ResponseObject`. The remaining
    fields mirror that model so fully allocated failures retain their complete
    wire representation.

    :param id: Unique response identifier, e.g. ``"resp_abc123"``, or
        ``None`` when allocation did not complete.
    :param object: Fixed resource type, always ``"response"``.
    :param status: Lifecycle status, normally ``"failed"``.
    :param model: Agent name that produced the response, e.g.
        ``"research-agent"``, or ``None`` when resolution did not complete.
    :param created_at: Unix epoch timestamp of creation, or ``None`` when the
        response failed before creation.
    :param completed_at: Unix epoch timestamp of completion, or ``None``.
    :param output: Heterogeneous serialized output items accumulated before
        failure.
    :param background: Whether the response was created as a background task.
    :param store: Whether the response is persisted.
    :param usage: Token usage statistics, or ``None`` when unavailable.
    :param previous_response_id: ID of the prior response, or ``None``.
    :param conversation: Reference to the owning conversation, or ``None``.
    :param instructions: Per-request instructions override, or ``None``.
    :param reasoning: Reasoning configuration, or ``None``.
    :param error: Error details describing the failure, or ``None``.
    :param incomplete_details: Incomplete-response details, or ``None``.
    """

    id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    object: str = "response"
    status: str
    model: str | None = Field(default=None, exclude_if=lambda value: value is None)
    created_at: int | None = Field(default=None, exclude_if=lambda value: value is None)
    completed_at: int | None = None
    output: list[dict[str, Any]] = Field(default_factory=list)
    background: bool = False
    store: bool = True
    usage: Usage | None = None
    previous_response_id: str | None = None
    conversation: ConversationRef | None = None
    instructions: str | None = None
    reasoning: dict[str, str] | None = None
    error: ErrorDetail | None = None
    incomplete_details: IncompleteDetails | None = None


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
        typically ``{}``. For ``"compact"`` it may carry
        ``{"instructions": "Keep every open ticket"}``, focus text for
        harnesses whose compaction takes it, such as Claude Code.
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
        ``terminal_launch_args`` or ``sub_agent_name``. With ``None``, a
        session an agent starts takes its creator's mode, else the agent's
        own, else the harness's auto mode.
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
    model_override: str | None = None
    reasoning_effort: str | None = None
    cost_control_mode_override: str | None = None
    subagent_routing_override: str | None = None
    harness_override: str | None = None
    smart_routing_message: str | None = None
    project_main_session: bool = False
    expected_main_session_id: str | None = None

    @model_validator(mode="after")
    def _check_project_main_session(self) -> Self:
        if self.project_main_session:
            if not self.project_id or self.parent_session_id or self.sibling_source_id:
                raise ValueError("A main session must be a top-level project session")
            if "expected_main_session_id" not in self.model_fields_set:
                raise ValueError("expected_main_session_id is required for a main session")
            if self.initial_items:
                raise ValueError("Send main-session messages after session creation")
        elif "expected_main_session_id" in self.model_fields_set and self.expected_main_session_id:
            raise ValueError("expected_main_session_id requires project_main_session")
        return self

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
    project_main_session: bool = False
    expected_main_session_id: str | None = None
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
    def _check_project_main_session(self) -> Self:
        if self.project_main_session:
            if not self.project_id or self.parent_session_id or self.sibling_source_id:
                raise ValueError("A main session must be a top-level project session")
            if "expected_main_session_id" not in self.model_fields_set:
                raise ValueError("expected_main_session_id is required for a main session")
        elif self.expected_main_session_id is not None:
            raise ValueError("expected_main_session_id requires project_main_session")
        return self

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


# Stages of a managed-sandbox launch, in pipeline order: the sandbox
# is provisioned, the repository workspace is cloned into it (skipped
# when the session has no repo workspace), the in-sandbox host starts
# and registers, and the agent runner is launched on it. ``ready`` and
# ``failed`` are terminal. ``action_required`` is a provisioning-time
# warning: the user needs to do what the status's ``details`` say.
SandboxLaunchStage = Literal[
    "provisioning",
    "action_required",
    "cloning",
    "starting",
    "connecting",
    "ready",
    "failed",
]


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


class ModelUsage(BaseModel):
    """
    Cumulative token/cost usage attributed to a single LLM model.

    One value in the ``usage_by_model`` map on :class:`SessionResponse` /
    :class:`SessionUsageEvent`, keyed by the raw harness-reported model id
    (e.g. ``"claude-sonnet-4-6"``, ``"databricks-gpt-5-5"``). Counts are
    summed over the session's subtree (itself + sub-agent descendants), so a
    parent folds in sub-agents that ran a different model. Token buckets
    mirror the flat per-session breakdown.

    :param input_tokens: Cumulative non-cached input (prompt) tokens for this
        model over the subtree, e.g. ``12000``. ``None`` when not recorded.
    :param output_tokens: Cumulative output (completion) tokens, e.g.
        ``3400``. ``None`` when not recorded.
    :param total_tokens: Cumulative total tokens (counts cache buckets too,
        as the harness reports), e.g. ``15400``. ``None`` when not recorded.
    :param cache_read_input_tokens: Cumulative tokens read from the prompt
        cache, e.g. ``8000``. ``None`` when not recorded.
    :param cache_creation_input_tokens: Cumulative tokens written to the
        prompt cache, e.g. ``2000``. ``None`` when not recorded.
    :param total_cost_usd: Cumulative USD spend attributed to this model,
        e.g. ``0.42``. Present **only when this model's turns were priced**
        (same "priced ⟺ key present" contract as the session total); ``None``
        when the model is unpriced, so the sum of priced per-model costs
        equals the session ``total_cost_usd``.
    """

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cache_read_input_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    total_cost_usd: float | None = None


class BackgroundTaskInfo(BaseModel):
    """
    One still-running background shell or agent from the claude-native ``Stop`` hook.

    Claude Code leaves finished shells in the hook's ``background_tasks``
    array, so the list surfaced here is filtered to the non-terminal ones —
    its length matches the ``background_task_count`` tally. Every field is
    best-effort: the hook shape is external, so an entry missing one field
    still yields a usable row (e.g. a ``description`` with no ``command``).

    :param id: Opaque per-task identifier, e.g. ``"abc123"``.
    :param type: Task kind, e.g. ``"shell"`` or ``"subagent"``.
    :param status: Per-task status, e.g. ``"running"``.
    :param description: Human-readable label, e.g. ``"Wait for CI"``.
    :param command: Command the shell is running, e.g. ``"sleep 120"``.
    """

    id: str | None = None
    type: str | None = None
    status: str | None = None
    description: str | None = None
    command: str | None = None


class SessionFamily(BaseModel):
    """
    The sibling family a session belongs to.

    :param active_count: Its sessions that aren't archived. Once this reaches
        ``member_limit``, the family refuses new members.
    :param archived_count: Its archived sessions. A new member takes the slot of
        the one archived longest ago, which leaves the family without being
        deleted; the family's original session never leaves.
    :param member_limit: The most sessions a family holds, archived ones included.
    """

    id: str
    representative_id: str | None
    representative_title: str | None = None
    pinned: bool = False
    pinned_at: str | None = None
    active_count: int | None = None
    archived_count: int | None = None
    member_limit: int | None = None


class QueueClassStats(BaseModel):
    """
    Messages of one kind waiting for a session, and what became of them lately.

    :param queued: How many wait now.
    :param cap: The most that may wait, or ``None`` when merging and expiry bound it.
    :param oldest_queued_at: Unix time the oldest waiting one arrived, if any.
    :param merged_15m: Folded into a later message in the last 15 minutes.
    :param dropped_15m: Expired unread in the last 15 minutes.
    :param refused_15m: Refused at the cap in the last 15 minutes.
    """

    queued: int = 0
    cap: int | None = None
    oldest_queued_at: float | None = None
    merged_15m: int = 0
    dropped_15m: int = 0
    refused_15m: int = 0


class PersonQueueStats(QueueClassStats):
    """:param cap_per_person: The most one person may have waiting."""

    cap_per_person: int


class QueueStats(BaseModel):
    """
    How far a session is behind its incoming messages, from this server's memory.

    Counts reset when the server restarts. The utilization fields are ``None`` on a
    server that holds no record of the session's turns.

    :param person_by_sender: Waiting messages per person, by user id.
    :param arrived_15m: Messages that arrived in the last 15 minutes.
    :param taken_15m: Messages the agent took in the last 15 minutes.
    :param busy_5m_s: Seconds spent in a turn over the last 10 minutes. The name
        predates the longer window and is kept for older clients.
    :param queued_while_busy_5m_s: Seconds of that with messages waiting, over the
        same 10 minutes.
    :param queued_for_s: Seconds messages have waited without a break, up to now;
        ``0`` when none wait.
    :param utilization_state: ``idle``, ``ok`` (busy under 75%), ``busy`` (75% or
        more) or ``over`` (working, with messages waiting 10 minutes or more without
        a break).
    """

    person: PersonQueueStats
    peer: QueueClassStats
    automatic: QueueClassStats
    timer: QueueClassStats
    person_by_sender: dict[str, int] = Field(default_factory=dict)
    arrived_15m: int = 0
    taken_15m: int = 0
    busy_5m_s: float | None = None
    queued_while_busy_5m_s: float | None = None
    queued_for_s: float | None = None
    utilization_state: Literal["idle", "ok", "busy", "over"] | None = None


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
        Used only to choose what the open view shows when
        ``runner_online`` is ``False`` — host alive ⇒ "send a
        message to wake the runner"; host dead ⇒ "reconnect /
        fork". Never participates in the reachability decision.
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
    :param native_usage_baseline: Own cumulative token baseline for Pi and Codex
        side chats, excluding descendants. Available even when display usage
        aggregation is skipped; ``None`` for other harnesses or older servers.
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
        ``{"pending_id", "content", "created_by"?, "created_at"?, "queued"?}``.
        Includes native messages awaiting a transcript receipt, then saved
        messages in delivery order: people's before other sessions'. Saved
        automatic updates are left out.
        ``created_at`` is when the message was queued, in unix seconds.
        ``queued`` is ``true`` for a person's saved message still waiting for
        the agent to take it in. Clients restore their pending bubbles from
        this list after reconnecting. Ordinary native sends use the in-memory
        :mod:`omnigent.runtime.pending_inputs` index; saved inputs also survive
        server restart in the conversation store.
    :param failed_inputs: Durable managed-startup inputs that were never
        delivered, e.g. because the sandbox host did not come online. Same
        shape as ``pending_inputs``, in submission order; their file blocks
        keep ids that still resolve under this session. Empty when nothing
        failed.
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
    model_override: str | None = None
    cost_control_mode_override: str | None = None
    subagent_routing_override: str | None = None
    share_workspace_files: bool = False
    context_window: int | None = None
    last_total_tokens: int | None = None
    total_cost_usd: float | None = None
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
    # Startup inputs that were never delivered, shown as undelivered messages.
    failed_inputs: list[dict[str, Any]] = Field(default_factory=list)
    # How far the session is behind its incoming messages.
    queue_stats: QueueStats | None = None
    workspace: str | None = None
    git_branch: str | None = None
    archived: bool = False
    todos: list[dict[str, Any]] = Field(default_factory=list)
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
    # unfiled. Distinct from the legacy ``omni_project`` label (surfaced in
    # ``labels``); set/cleared via ``PATCH /v1/sessions/{id}`` and filtered on
    # ``GET /v1/sessions?project=``.
    project_id: str | None = None
    # The session whose Workspace rail lists this one as a side chat; ``None``
    # otherwise, including side chats from before the rail was server-listed.
    side_chat_parent_id: str | None = None
    # Whether the viewer may start side chats here: only the owner of the
    # session's root can. ``None`` where the response doesn't compute it.
    side_chat_allowed: bool | None = None
    # Computed from the project's designated session, not inherited by workers.
    project_main_session: bool = False
    # Deprecated response alias; remove in 0.25.0.
    project_orchestrator: bool = False
    # The project's mandate, only when requested with ``include_project_mandate``.
    project_mandate: str | None = None
    # The owner's charter for the Lead, on the Lead's own session and only when
    # requested with ``include_project_mandate``.
    project_lead_charter: str | None = None
    # The identity this session works for, when it is that identity's active
    # session: ``{"id", "name"}``, plus ``instructions`` for runner requests.
    project_identity: dict[str, str] | None = None
    # Whether this session is the project's router (the Lead by default), which
    # receives routed ticket events and coordinates the board.
    project_router: bool = False
    # When this side chat was forked from the project's Lead or an identity's
    # active session: that role's ``{"id", "name"}``, plus ``instructions``
    # (the charter or persona) for runner requests, and ``lead_session_id``. The fork
    # never holds the role, except that ``scheduled_run`` marks an in-progress run of
    # the role's own automation, which acts as the role.
    project_side_chat_role: dict[str, str] | None = None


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
        project they own — the server verifies both. Independent of the
        legacy ``omni_project`` label, which is set via ``labels``.
    """

    runner_id: str | None = None
    family_pinned: bool | None = None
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


class FailedInputActionResponse(BaseModel):
    """
    Result of sending again or dismissing one undelivered message.

    :param changed: ``False`` when the message was no longer undelivered,
        e.g. another client already acted on it; clients re-read the session.
    """

    changed: bool


class PendingInputStatusResponse(BaseModel):
    """
    What became of one queued message, as far as the answering server process knows.

    :param pending_id: The id the send returned, e.g. ``"pending_a1b2c3"``.
    :param status: ``queued`` while it waits for the agent, ``delivered`` once the
        agent recorded it, ``not_delivered`` when it can no longer arrive, or
        ``unknown`` when this process has no record of it (too old, or a restart since).
    :param stage: How far a queued message got, e.g. ``"forward_accepted"``.
    :param reason: Short cause code for a message that was not delivered.
    :param settled_seconds_ago: Seconds since it was delivered or given up on.
    """

    pending_id: str
    status: Literal["queued", "delivered", "not_delivered", "unknown"]
    stage: str | None = None
    reason: str | None = None
    settled_seconds_ago: int | None = None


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


JournalEntryKind = Literal["status", "note", "dispatch", "dispatch_result", "plan", "plan_status"]


class SessionJournalAuthor(BaseModel):
    """
    Who wrote a journal entry, derived from its kind and, for plans, its source.

    :param type: ``"agent"`` for the session's agent, ``"omnigent"`` for
        entries Omnigent writes.
    """

    type: Literal["agent", "omnigent"]


class SessionJournalEntry(BaseModel):
    """
    One entry of a session's journal.

    :param id: Entry ID, a bare 32-character hex UUID.
    :param position: The entry's place in the journal: 0, 1, 2, …
    :param created_at: Unix epoch seconds when it was appended.
    :param scheduled_task_run_id: The automation run the session was serving,
        or ``None``.
    :param step: The plan step it is about, e.g. ``"propose"``, or ``None``.
    :param kind: The entry kind; ``content`` holds its fields.
    :param content: e.g. ``{"status": "done", "text": "PR merged"}`` for a
        status, ``{"body": "…"}`` for a note, or ``{"version": 2, "source":
        "agent", "steps": [...]}`` for a plan.
    :param workflow_id: The saved workflow the entry was written under, or
        ``None``: set on the plan that starts a run of it, and on the statuses
        and notes written while that plan is current.
    """

    id: str
    position: int
    created_at: int
    scheduled_task_run_id: str | None = None
    step: str | None = None
    author: SessionJournalAuthor
    kind: JournalEntryKind
    content: dict[str, Any]
    workflow_id: str | None = None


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

    :param id: Workflow ID, a bare 32-character hex UUID.
    :param object: Discriminator; always ``"workflow"``.
    :param name: One line, unique among the owner's workflows.
    :param description: What the workflow is for.
    :param created_at: Unix epoch seconds when it was saved.
    :param updated_at: Unix epoch seconds of the last write.
    :param is_draft: Derived from whether the saved plan has no steps.
    """

    id: str
    object: Literal["workflow"] = "workflow"
    name: str
    description: str
    created_at: int
    updated_at: int
    is_draft: bool = False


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
    # This server's view of how far the session is behind; None when it holds no record.
    utilization_state: Literal["idle", "ok", "busy", "over"] | None = None
    host_online: bool | None = None
    reasoning_effort: str | None = None
    permission_level: int | None = None
    owner: str | None = None
    external_session_id: str | None = None
    shared_with_others: bool | None = None
    pending_elicitations_count: int = 0
    background_work_running: bool = False
    blocked_on: str | None = None
    workspace: str | None = None
    git_branch: str | None = None
    archived: bool = False
    comments_count: int = 0
    comments_updated_at: int | None = None
    viewer_last_seen: int | None = None
    viewer_unread: bool = False
    # Epoch seconds the session last needed its owner's eyes (a person-started
    # turn ended, or it asked for human input); 0 = never. Always sent.
    attention_at: int = 0
    search_snippet: str | None = None
    parent_session_id: str | None = None
    # First-class project this session is filed under, or ``None`` when
    # unfiled. Lets the sidebar group sessions by project without a follow-up
    # GET. Distinct from the legacy ``omni_project`` label in ``labels``.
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
    """

    id: str
    object: Literal["side_chat"] = "side_chat"
    created_at: int
    title: str | None = None


class SideChatList(BaseModel):
    """Paginated list of side chats; ``data`` is a page of ``SideChatSummary``."""

    object: Literal["list"] = "list"
    data: list[SideChatSummary] = Field(default_factory=list)
    first_id: str | None = None
    last_id: str | None = None
    has_more: bool = False


class SessionUsage(BaseModel):
    """
    One session's rolled-up LLM spend for the ``GET /v1/usage`` report.

    ``cost_usd`` is the subtree total — the session plus every sub-agent it
    spawned — read from ``session_usage`` via
    :func:`omnigent.runtime.policies.builder.load_session_usage`. It is the
    authoritative session figure (the same value the web session sidebar
    shows as "Session cost" and the daily rollup records).

    ``models`` is the per-model cost breakdown, mirroring the web session
    sidebar's per-model list. Deliberately **not guaranteed to sum to
    ``cost_usd``**: native harnesses report a single cumulative session
    total and the server attributes it to the currently-active model, so on
    a session that switched models mid-run each model's bucket is a snapshot
    of the running total rather than that model's own spend. The header
    ``cost_usd`` stays authoritative; the per-model values are shown
    faithfully as recorded (same convention as the web UI).

    :param id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param created_at: Unix epoch seconds of creation.
    :param updated_at: Unix epoch seconds of last activity.
    :param title: Optional human-readable title.
    :param cost_usd: Authoritative cumulative USD spend for this session's
        subtree.
    :param models: Per-model recorded cost, keyed by the raw harness model
        id (e.g. ``{"claude-opus-4-8": 14.03}``). Empty when no per-model
        cost was recorded. May not sum to ``cost_usd`` (see above).
    """

    id: str
    created_at: int
    updated_at: int
    title: str | None = None
    cost_usd: float = 0.0
    models: dict[str, float] = Field(default_factory=dict)
    harness: str | None = None
    other_harnesses: list[str] | None = None
    llm_model: str | None = None
    agent_name: str | None = None


class DailyCost(BaseModel):
    """One day's LLM spend for the daily timeline chart."""

    day: str
    cost_usd: float = 0.0


class UsageReport(BaseModel):
    """
    Aggregated LLM usage for the calling user, powering ``omni usage``.

    The cost summary is sourced from the per-user daily-cost rollup
    (``user_daily_cost``), which attributes spend to the UTC calendar day it
    occurred on. Windows are therefore calendar-day buckets summed back from
    today — ``cost_today`` / ``cost_last_7d`` / ``cost_last_30d`` — not
    rolling wall-clock hours, so a weeks-old session touched today is not
    counted wholly in "today".

    The ``sessions`` list is a separate detail view built from each session's
    cumulative ``session_usage`` (newest activity first), so the summary and
    the per-session list come from different sources and are not guaranteed
    to tie out to the cent (the summary counts every priced turn ever
    recorded for the user; the list only covers the user's currently-listed
    top-level sessions).

    :param cost_today: Total spend on the current UTC day.
    :param cost_last_7d: Total spend over the last 7 UTC days (incl. today).
    :param cost_last_30d: Total spend over the last 30 UTC days (incl. today).
    :param total_cost_usd: All-time total spend from the daily rollup.
    :param sessions: Per-session detail, newest activity first.
    """

    object: Literal["usage_report"] = "usage_report"
    cost_today: float = 0.0
    cost_last_7d: float = 0.0
    cost_last_30d: float = 0.0
    total_cost_usd: float = 0.0
    daily_costs: list[DailyCost] = Field(default_factory=list)
    sessions: list[SessionUsage] = Field(default_factory=list)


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
    :param new_account: Set on a new share when nobody uses the server under
        ``user_id`` yet (no session or project owned, no sign-in recorded):
        someone new, or a mistyped address.
    """

    user_id: str
    conversation_id: str
    level: int
    new_account: bool = False


# ─────────────────────────────────────────────────────────────────────
# STREAM EVENTS — typed Pydantic union for SSE event boundary
# ─────────────────────────────────────────────────────────────────────
#
# Single source of truth for the omnigent SSE event stream. Every
# event the server emits over its two SSE endpoints is modeled below
# as a Pydantic class with a ``type: Literal[...]`` discriminator, and
# the ``ServerStreamEvent`` annotated union routes raw event dicts to
# the right concrete model. Server, runtime, REPL/TUI, and SDK all
# import these names from this module so wire-name renames and
# payload changes are a one-edit change.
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
# below match the wire shapes verbatim — see each model's docstring
# for the emit site reference.
# ─────────────────────────────────────────────────────────────────────


# ── Module-level constants (rule 34) ──────────────────────────────

# Forward-compatibility note: every event model uses ``ConfigDict(
# extra="ignore")`` so harnesses (or AP) can add new fields to an
# event in a future contract revision without breaking older
# parsers — see ``designs/SERVER_HARNESS_CONTRACT.md`` §Validation
# discipline (loose by default).


class _SSEEventBase(BaseModel):
    """
    Common base for every SSE event payload model.

    All events share two ambient fields:

    - ``type``: the event-type discriminator literal (defined per
      subclass so :data:`ServerStreamEvent` can dispatch).
    - ``sequence_number``: monotonic per-stream sequence number
      assigned by the SSE serializer at emit time
      (``_format_sse`` in ``omnigent/server/routes/sessions.py``).
      Producers leave it ``None``; the route serializer populates
      it on the wire. ``None`` on session-scoped events emitted
      directly by the runtime (the session stream does not number
      events).

    Subclasses MUST declare ``type`` as ``Literal[...]`` so the
    discriminated-union machinery can route incoming dicts. The
    ``model_config`` is forward-compatible — see the module
    docstring for the rationale.

    :param sequence_number: Per-stream monotonic counter assigned
        by the SSE serializer, e.g. ``42``. ``None`` on the
        producer side (before serialization) and on session-scoped
        events that the runtime publishes directly without
        sequencing.
    """

    sequence_number: int | None = None

    model_config = ConfigDict(extra="ignore")


# ── Session-scoped events (session.*) ──────────────────────────────


class SessionStatusEvent(_SSEEventBase):
    """
    Session lifecycle status transition.

    Emitted by the runtime / session route handler at every
    transition between ``launching`` / ``running`` / ``waiting`` /
    ``idle`` / ``failed``. Wire shape is
    FLAT (not enveloped): ``{"type": "session.status",
    "conversation_id": "...", "status": "...",
    "sequence_number": null}``.

    The ``waiting`` value is emitted by the runtime's parent agent
    loop when it parks on the ``async_work_complete`` drain
    (``_drain_async_completions(block_for_one=True)`` in
    ``omnigent/runtime/workflow.py``) — i.e. while the parent
    turn is suspended waiting for background tools or sub-agents
    to complete. Per the session-rearchitecture spec §3
    ("Event types and direction"), ``waiting`` is the
    session-status companion of the spec's ``turn.waiting``
    transient — clients should render the session as actively
    blocked-on-async-work, distinct from ``running``. When the
    drain wakes (a child completed), the runtime emits a follow-up
    ``running`` to resume.

    :param type: Always ``"session.status"``.
    :param conversation_id: The conversation/session identifier
        whose status changed, e.g. ``"conv_abc123"``.
    :param status: New session status. ``"launching"`` (session or
        child task created, but no concrete harness start observed),
        ``"idle"`` (no loop running), ``"running"`` (loop executing),
        ``"waiting"`` (parent turn parked on the async-work drain, or a
        claude-native turn that ended with a background agent running), or
        ``"failed"`` (terminal failure).
    :param response_id: Optional active response id for terminal-backed
        integrations, e.g. ``"codex_turn_abc123"``. Clients use it to
        associate coarse session status edges with the assistant bubble
        they describe. ``None`` for ordinary in-process runtime edges.
    :param error: Machine-readable failure detail, present only
        when ``status == "failed"``. Carries the message the
        runner attached when a turn died — most importantly a
        SETUP-phase failure (spec resolution, spawn-env build)
        that ends the turn before any ``response.failed`` event
        is emitted. ``None`` for every non-failed transition.
        Clients render ``error.message`` as the terminal error
        line; without it a setup failure shows as a silent end.
    :param background_task_count: Background shells still running at this
        edge (claude-native ``Stop`` hook). ``None`` when the edge carries no
        information (leave the sticky tally untouched); ``0`` clears it.
    :param background_tasks: Per-shell detail backing that tally, so the UI
        can name each running shell. ``None`` when the edge reports no detail
        (an older runner may send only the count).
    :param background_agents: On a claude-native ``waiting`` edge, the
        background agents the finished turn left running, so the UI can say
        what the session still waits on. ``None`` on every other edge.
    :param blocked_on: Short human phrase naming what a still-``running``
        session is parked on, e.g. ``"permission prompt"`` or
        ``"dialog open"``. Set by terminal-backed integrations whose agent
        can block on a dialog the web UI does not mirror, so the client can
        say *why* nothing is moving instead of showing a bare spinner.
        ``None`` whenever the session is not parked. Unrelated to the
        ``waiting`` status above, which means the turn has ended and only
        background work remains.

    Category: **transient** (SSE-only). Status is rederived on
    reconnect from the cached last-relayed turn lifecycle event
    or by re-querying the runner; not persisted by the runtime.
    """

    type: Literal["session.status"]
    conversation_id: str
    status: Literal["idle", "launching", "running", "waiting", "failed"]
    response_id: str | None = None
    error: ErrorDetail | None = None
    background_task_count: int | None = None
    background_tasks: list[BackgroundTaskInfo] | None = None
    background_agents: list[BackgroundTaskInfo] | None = None
    blocked_on: str | None = None


class SessionUsageEvent(_SSEEventBase):
    """
    Token-usage update from a terminal-backed integration.

    Emitted after an ``external_session_usage`` POST from an
    out-of-AP runtime (e.g. the ``omnigent claude`` transcript
    forwarder). Either field may be absent; clients should leave
    cached values untouched for missing fields.

    :param type: Always ``"session.usage"``.
    :param conversation_id: Session identifier.
    :param context_tokens: ``input + cache_creation + cache_read``
        from the latest assistant ``message.usage``. ``None`` on a
        window-only broadcast.
    :param context_window: Resolved window in tokens (e.g. 200_000
        normally, 1_000_000 with ``opus[1m]`` / ``sonnet[1m]``).
        ``None`` on a tokens-only broadcast.
    :param total_cost_usd: Cumulative session spend in USD after this
        update, e.g. ``0.42`` — the server-computed total the
        cost-budget policy gates on. Present **only when the session
        is priced**; omitted (``None``, stripped by ``exclude_none``)
        when unpriced or on a broadcast that carries no cost change,
        so the client keeps its prior value (the snapshot seeds the
        initial "—" for an unpriced session). Once a session is priced
        the total only grows, so it never reverts to unpriced.
    :param usage_by_model: Per-model breakdown of the same subtree usage
        after this update, keyed by raw harness model id, e.g.
        ``{"claude-sonnet-4-6": ModelUsage(input_tokens=12000, ...)}``.
        ``None`` (stripped by ``exclude_none``) on a broadcast that carries
        no per-model change, so the client keeps its cached map.

    Category: **transient** (SSE-only). On reconnect, clients seed
    the ring from the session snapshot's ``last_total_tokens`` and
    ``context_window``, the cost indicator from ``total_cost_usd``,
    and the per-model token breakdown from ``usage_by_model``.
    """

    type: Literal["session.usage"]
    conversation_id: str
    context_tokens: int | None = None
    context_window: int | None = None
    total_cost_usd: float | None = None
    usage_by_model: dict[str, ModelUsage] | None = None


class SessionModelEvent(_SSEEventBase):
    """
    Active-model report from a harness integration.

    Emitted after an ``external_model_change`` POST from a native
    forwarder or when an SDK relay reports its concrete model in terminal
    response usage. Every surface re-renders its model display from this.

    :param type: Always ``"session.model"``.
    :param conversation_id: Session identifier, e.g. ``"conv_abc123"``.
    :param model: The model the harness reports the session is on,
        VERBATIM in the harness's own spelling, e.g.
        ``"claude-opus-4-8[1m]"`` or ``"gpt-5.6-luna"`` — never
        collapsed to a picker alias.

    Category: **transient** (SSE-only). The server also writes
    ``reported_model`` on the conversation (served on the snapshot's
    ``llm_model``), so on reconnect clients restore the display from
    the snapshot rather than from a replayed event.
    """

    type: Literal["session.model"]
    conversation_id: str
    model: str


class SessionTitleEvent(_SSEEventBase):
    """
    Session-title update from a terminal-backed integration.

    Emitted after an ``external_session_title`` POST from the
    ``omnigent claude`` transcript forwarder when the operator renames
    the session inside the Claude Code pane (``/rename``). Lets the web
    session list show the new name without a reload.

    :param type: Always ``"session.title"``.
    :param conversation_id: Session identifier, e.g. ``"conv_abc123"``.
    :param title: Title the session is now on, e.g. ``"auth-refactor"``.

    Category: **transient** (SSE-only). The server also writes ``title``
    on the conversation, so on reconnect clients restore the name from
    the session snapshot rather than from a replayed event.
    """

    type: Literal["session.title"]
    conversation_id: str
    title: str


class SessionReasoningEffortEvent(_SSEEventBase):
    """
    Active reasoning-effort update from a terminal-backed integration.

    Emitted after an ``external_reasoning_effort_change`` POST from a native
    terminal forwarder when the user changes the thinking level inside the
    terminal UI. Lets the web effort picker reflect a TUI-side switch without
    a reload.

    :param type: Always ``"session.reasoning_effort"``.
    :param conversation_id: Session identifier, e.g. ``"conv_abc123"``.
    :param reasoning_effort: Reasoning effort now active for the session, e.g.
        ``"medium"``, or ``None`` when Codex cleared to its default.

    Category: **transient** (SSE-only). The server also writes
    ``reasoning_effort`` on the conversation, so on reconnect clients restore
    the selection from the session snapshot rather than from a replayed event.
    """

    type: Literal["session.reasoning_effort"]
    conversation_id: str
    reasoning_effort: str | None = None


class SessionCollaborationModeEvent(_SSEEventBase):
    """
    Active collaboration-mode update from a Codex-native session.

    Emitted after the web UI toggles Codex collaboration mode, and after the
    Codex forwarder observes a ``thread/settings/updated`` notification from
    the native Codex TUI. Lets connected clients show a clear Plan-mode
    indicator without a reload.

    :param type: Always ``"session.collaboration_mode"``.
    :param conversation_id: Session identifier, e.g. ``"conv_abc123"``.
    :param mode: The active collaboration mode string, e.g. ``"plan"`` or
        ``"default"``.

    Category: **transient** (SSE-only). The server also writes
    ``omnigent.codex_native.collaboration_mode`` on the conversation labels,
    so reconnect clients restore the same state from the session snapshot.
    """

    type: Literal["session.collaboration_mode"]
    conversation_id: str
    mode: str


class SessionPermissionModeEvent(_SSEEventBase):
    """
    Active permission-mode update from a claude-native session.

    Emitted after the web UI switches the mode, and after the Claude forwarder
    observes a different mode in the pane footer — a shift+tab pressed inside
    the TUI, which Omnigent has no other way to see. Lets the composer's mode
    picker track the pane without a reload.

    :param type: Always ``"session.permission_mode"``.
    :param conversation_id: Session identifier, e.g. ``"conv_abc123"``.
    :param permission_mode: The active mode, e.g. ``"auto"`` or ``"plan"``.

    Category: **transient** (SSE-only). The server also writes
    ``omnigent.claude_native.permission_mode`` on the conversation labels, so
    reconnecting clients restore the same state from the session snapshot.
    """

    type: Literal["session.permission_mode"]
    conversation_id: str
    permission_mode: str


class SessionCodexApprovalModeEvent(_SSEEventBase):
    """
    Active approval/sandbox-mode update from a codex-native session.

    Emitted after the web UI switches the mode, and after the Codex forwarder
    observes a ``thread/settings/updated`` notification — an approval change the
    user made inside Codex's ``/permissions`` popup, which Omnigent has no other
    way to see. Lets the composer's approval picker track the thread without a
    reload.

    :param type: Always ``"session.codex_approval_mode"``.
    :param conversation_id: Session identifier, e.g. ``"conv_abc123"``.
    :param approval_mode: The active mode, one of ``"ask-for-approval"``,
        ``"approve-for-me"``, ``"full-access"``, ``"read-only"``.

    Category: **transient** (SSE-only). The server also writes
    ``omnigent.codex_native.approval_mode`` on the conversation labels (and
    ``terminal_launch_args``), so reconnecting clients restore the same state
    from the session snapshot.
    """

    type: Literal["session.codex_approval_mode"]
    conversation_id: str
    approval_mode: str


class SessionBackgroundTasksEvent(_SSEEventBase):
    """
    Background tasks of a session changed between its turns.

    Emitted when a codex-native forwarder's listing of its thread's background
    terminals changes. Claude's shells ride on its turn's ``session.status``
    edge instead, because Claude reports them only when a turn ends.

    :param type: Always ``"session.background_tasks"``.
    :param conversation_id: Session identifier, e.g. ``"conv_abc123"``.
    :param background_task_count: Background tasks still running, e.g. ``1``.
        ``0`` clears the composer's indicator.
    :param background_tasks: Detail for each counted task, e.g. its command.

    Category: **transient** (SSE-only). The session snapshot carries the same
    tally, so reconnecting clients restore it.
    """

    type: Literal["session.background_tasks"]
    conversation_id: str
    background_task_count: int
    background_tasks: list[BackgroundTaskInfo] = Field(default_factory=list)


class SessionAgentChangedEvent(_SSEEventBase):
    """
    The session's bound agent changed.

    Emitted after a session's MCP servers are edited (the agent's bundle
    is rewritten). Connected clients re-derive their cached session state
    (bound agent, harness presentation labels) from a fresh snapshot.

    :param type: Always ``"session.agent_changed"``.
    :param conversation_id: Session identifier, e.g. ``"conv_abc123"``.
    :param agent_id: The agent bound to the session, e.g. ``"ag_abc123"``.
    :param agent_name: Display name of that agent, e.g. ``"claude-native-ui"``.

    Category: **transient** (SSE-only). The change is persisted, so on
    reconnect clients read it from the session snapshot.
    """

    type: Literal["session.agent_changed"]
    conversation_id: str
    agent_id: str
    agent_name: str


class SessionTodosEvent(_SSEEventBase):
    """
    Plan/TODO update from a native terminal-backed session.

    Emitted after an ``external_session_todos`` POST from a native
    harness forwarder, which captures structured Plan updates from
    Claude or Codex and forwards them to the Omnigent server. Lets web
    render a live todo panel in the right column without polling.

    :param type: Always ``"session.todos"``.
    :param conversation_id: Session identifier,
        e.g. ``"conv_abc123"``.
    :param todos: Current native Plan/TODO items from a harness.
        Each entry is a raw dict with ``content`` (str),
        ``status`` (``"pending"`` | ``"in_progress"`` |
        ``"completed"``), and ``activeForm`` (str, display activity)
        keys, e.g. ``[{"content": "Fix the bug", "status":
        "in_progress", "activeForm": "Fixing the bug"}]``.

    Category: **transient** (SSE-only). On reconnect, clients seed
    the panel from the session snapshot's ``todos`` field, which is
    restored from persisted metadata at snapshot build time.
    """

    type: Literal["session.todos"]
    conversation_id: str
    todos: list[dict[str, Any]]


class SessionTerminalPendingEvent(_SSEEventBase):
    """
    Terminal spin-up status for a terminal-first session.

    Two sources emit this event:

    1. The Omnigent server at ``POST /v1/sessions`` for host-launched
       terminal-first sessions — the earliest possible point, before
       the runner even starts, so the spinner appears immediately on
       session create rather than after the runner boots.
    2. The Omnigent relay when the runner's ``session.terminal_pending`` frame
       arrives — covers non-host-launched sessions (e.g. server-dispatched
       sub-agents) and carries the authoritative ``pending=False`` clear
       emitted by the runner's ``finally`` block.

    Together they allow web to show a spinner on the Terminal pill
    while the backend boots the terminal instead of a silent greyed-out
    button, and to distinguish "still starting up" from "no terminal"
    (killed or never created).

    :param type: Always ``"session.terminal_pending"``.
    :param conversation_id: Session identifier,
        e.g. ``"conv_abc123"``.
    :param pending: ``True`` while the terminal is being created;
        ``False`` once it lands or auto-create fails.

    Category: **transient** (SSE-only). On reconnect, clients seed the
    spinner from the session snapshot's ``terminal_pending`` field,
    which is populated by ``_session_terminal_pending_cache`` at
    snapshot build time.
    """

    type: Literal["session.terminal_pending"]
    conversation_id: str
    pending: bool


class SessionInputsFailedEvent(_SSEEventBase):
    """
    The server gave up on one or more of the session's queued inputs.

    Emitted when a saved input fails without a session status change, e.g.
    a native submission whose transcript receipt never came. Clients re-read
    the snapshot's ``failed_inputs`` so the bubble shows as not delivered.

    :param type: Always ``"session.inputs.failed"``.
    :param conversation_id: Session identifier, e.g. ``"conv_abc123"``.

    Category: **transient** (SSE-only). On reconnect, clients read
    ``failed_inputs`` from the session snapshot.
    """

    type: Literal["session.inputs.failed"]
    conversation_id: str


class SessionSandboxStatusEvent(_SSEEventBase):
    """
    Managed-sandbox launch progress for a ``host_type="managed"`` session.

    A managed create returns before its sandbox exists; the Omnigent
    server emits this event as the background launch pipeline advances
    so the Web UI can show live provisioning progress on the session
    page instead of a silent dead chat: sandbox provision → repository
    clone → host startup → runner connect → ready, or a terminal
    failure with the reason.

    :param type: Always ``"session.sandbox_status"``.
    :param conversation_id: Session identifier,
        e.g. ``"conv_abc123"``.
    :param stage: The launch stage just entered, e.g.
        ``"provisioning"`` — see :class:`SandboxStatus` for the full
        pipeline order.
    :param provider: Sandbox provider being launched, or ``None`` when unknown.
    :param details: What the user needs to do when
        ``stage == "action_required"``, e.g. ``"Sign in on your laptop."``.
        ``None`` otherwise.
    :param error: Failure detail when ``stage == "failed"``, e.g.
        ``"managed sandbox launch failed: spend limit reached"``.
        ``None`` otherwise.

    Category: **transient** (SSE-only). On reconnect, clients seed the
    progress indicator from the session snapshot's ``sandbox_status``
    field, which is populated by ``_session_sandbox_status_cache`` at
    snapshot build time.
    """

    type: Literal["session.sandbox_status"]
    conversation_id: str
    stage: SandboxLaunchStage
    error: str | None = None
    provider: str | None = None
    details: str | None = None


class McpServerStartup(BaseModel):
    """
    One MCP server's startup state within a ``session.mcp_startup`` event.

    :param status: Latest startup state reported by the harness, mirroring
        Codex's ``McpServerStartupState`` enum.
    :param error: Failure detail when ``status == "failed"``, e.g.
        ``"handshaking with MCP server failed"``. ``None`` otherwise.
    """

    status: Literal["starting", "ready", "failed", "cancelled"]
    error: str | None = None


class SessionMcpStartupEvent(_SSEEventBase):
    """
    Per-MCP-server startup progress for a native harness session.

    A codex-native session brings up its configured MCP servers when its
    Codex thread starts; slow or failing servers previously left the web
    session looking hung with no signal. The native forwarder mirrors
    Codex's ``mcpServer/startupStatus/updated`` notifications as
    ``external_mcp_startup`` posts, republished here so the web UI can
    show which servers are still starting and which failed or were
    cancelled.

    :param type: Always ``"session.mcp_startup"``.
    :param conversation_id: Session identifier,
        e.g. ``"conv_abc123"``.
    :param servers: Latest per-server startup map, e.g.
        ``{"safe": {"status": "starting", "error": None}}``.

    Category: **transient** (SSE + snapshot cache). Not persisted; a
    client connecting mid-startup seeds from the session snapshot's
    ``mcp_startup`` field and updates live off this event.
    """

    type: Literal["session.mcp_startup"]
    conversation_id: str
    servers: dict[str, McpServerStartup]


class SessionModelOptionsEvent(_SSEEventBase):
    """
    Signal that a native session's model catalog has resolved.

    Model options are fetched from the bound runner and cached on the session
    snapshot. The initial snapshot can return an empty list while this
    background fetch is in flight; this event tells connected clients to
    re-read the snapshot and apply its now-populated ``model_options``.

    Carries no payload beyond the conversation id. The snapshot's
    ``model_options`` field remains the source of truth.

    :param type: Always ``"session.model_options"``.
    :param conversation_id: Session identifier,
        e.g. ``"conv_abc123"``.

    Category: **transient** (SSE-only). On reconnect, clients seed
    Native model / effort controls from the session snapshot.
    """

    type: Literal["session.model_options"]
    conversation_id: str


class SessionInputConsumedPayload(BaseModel):
    """
    Inner payload of a :class:`SessionInputConsumedEvent`.

    Emitted by the sessions route handler at the moment a client
    input is persisted into ``conversation_items``. Carries the
    persisted-item shape so clients can render the input (e.g.
    the user's message bubble) at the moment of acceptance.

    :param item_id: Stable identifier of the conversation item
        just persisted, e.g. ``"item_abc123"``.
    :param type: The item type discriminator — ``"message"`` for
        user messages, ``"function_call_output"`` for tool
        results, etc. Mirrors
        :class:`omnigent.server.schemas.SessionEventInput`'s
        ``type`` field.
    :param data: Decoded item payload, e.g.
        ``{"role": "user", "content": [{"type": "input_text",
        "text": "Hello"}]}``. Heterogeneous and ``type``-specific.
    :param created_by: Email of the human actor who posted the item,
        e.g. ``"alice@example.com"``. ``None`` for agent/tool/system
        items and single-user mode. Mirrors
        :meth:`ConversationItem.to_api_dict` for live attribution.
    :param cleared_pending_id: When this consumed message drains a
        :mod:`omnigent.runtime.pending_inputs` entry (a native-
        terminal web message round-tripping back from the transcript),
        the drained entry's id, e.g. ``"pending_a1b2c3"``. Lets a
        client drop the matching optimistic bubble by id instead of
        by position. ``None`` for non-native messages and for messages
        that matched no pending entry (e.g. typed directly in the TUI).
    """

    item_id: str
    type: str
    # Heterogeneous payload — concrete shape varies by ``type``
    # (matches :class:`SessionEventInput.data`).
    data: dict[str, Any]
    created_by: str | None = None
    cleared_pending_id: str | None = None

    model_config = ConfigDict(extra="ignore")


class SessionInputConsumedEvent(_SSEEventBase):
    """
    A queued input item was materialized into conversation history.

    Emitted by ``POST /v1/sessions/{id}/events`` once per accepted
    input item at the moment it is persisted into conversation
    history (either onto a steered active turn or as the seed item
    of a freshly-started one). Wire shape uses the NESTED envelope:
    ``{"type": "session.input.consumed", "data":
    <:class:`SessionInputConsumedPayload`>, "sequence_number":
    null}``.

    The event name is **provisional** — it may be renamed in a
    future revision. Consumers should reference
    :data:`SessionInputConsumedEvent` (or its ``type`` literal)
    rather than hardcoding the wire string.

    :param type: Always ``"session.input.consumed"``.
    :param data: The decoded queued-item payload — see
        :class:`SessionInputConsumedPayload`.
    """

    type: Literal["session.input.consumed"]
    data: SessionInputConsumedPayload


class SessionInterruptedPayload(BaseModel):
    """
    Inner payload of a :class:`SessionInterruptedEvent`.

    Built by ``_publish_interrupted`` in
    ``omnigent/server/routes/sessions.py``.

    :param requested_at: Unix epoch seconds when the interrupt
        request reached the server, e.g. ``1704067200``.
    :param response_id: Optional active response id for terminal-backed
        integrations, e.g. ``"codex_turn_abc123"``.
    """

    requested_at: int
    response_id: str | None = None

    model_config = ConfigDict(extra="ignore")


class SessionInterruptedEvent(_SSEEventBase):
    """
    User-triggered cancel reached the loop.

    Emitted by ``_publish_interrupted`` in
    ``omnigent/server/routes/sessions.py`` when a client posts
    a ``{"type": "interrupt"}`` to ``POST
    /v1/sessions/{id}/events``. Co-emitted with
    :class:`IncompleteEvent` (with the underlying response carrying
    ``incomplete_details.reason == "user_interrupt"``) so off-the-
    shelf Responses parsers still close cleanly. Wire shape uses
    the NESTED envelope verbatim from the existing emit site.

    :param type: Always ``"session.interrupted"``.
    :param data: The interrupt metadata — see
        :class:`SessionInterruptedPayload`.
    """

    type: Literal["session.interrupted"]
    data: SessionInterruptedPayload


class SessionCreatedEvent(_SSEEventBase):
    """
    A child (sub-agent) session was spawned from this session.

    Emitted by ``omnigent/tools/builtins/spawn.py:_spawn_one``
    onto the **parent** session's conversation stream after the
    child conversation row is created and the child task has been
    started. Per the session-rearchitecture spec §3 ("Event types
    and direction") and §7 ("Flow: client interacts with
    sub-agent"), this lets clients watching the parent session's
    SSE subscribe directly to the child's stream without polling
    history for the tunneled ``function_call`` item.

    The wire shape is FLAT (not enveloped):
    ``{"type": "session.created", "conversation_id": <parent>,
    "child_session_id": <child>, "agent_id": <agent or None>,
    "parent_session_id": <parent>, "sequence_number": null}``.

    The existing tunneled ``function_call`` ConversationItem
    (carried inside :class:`OutputItemDoneEvent`) is retained
    for compatibility — clients that don't yet implement the
    "subscribe to child stream" pattern can keep rendering sub-
    agent calls from the parent's persistent history.

    :param type: Always ``"session.created"``.
    :param conversation_id: The PARENT session/conversation id —
        this event rides the parent's stream, e.g.
        ``"conv_parent123"``.
    :param child_session_id: The newly-created child session id,
        e.g. ``"conv_child456"``. Same as ``conversation_id`` on
        the child's own stream when consumers pivot to it.
    :param agent_id: Registered agent id the child runs as,
        e.g. ``"agent_xyz"``. ``None`` is permitted only for
        legacy spawn paths that did not record an agent id;
        new code MUST set it.
    :param parent_session_id: Echo of ``conversation_id`` for
        consumers that key on a dedicated "parent" field rather
        than the carrier ``conversation_id``. Always equal to
        ``conversation_id``; included for forward-compat with
        clients that may relay these events across stream
        boundaries.

    Category: **transient** (SSE-only). The corresponding durable
    record of "a child session exists" lives in the conversation
    store as the child conversation row itself
    (``parent_conversation_id`` foreign key) and the parent's
    tunneled ``function_call`` item — reconnecting clients
    discover children by walking the parent's persisted history,
    not by replaying this event.
    """

    type: Literal["session.created"]
    conversation_id: str
    child_session_id: str
    agent_id: str | None = None
    parent_session_id: str | None = None


# Why a session's work moved to another session (``session.superseded``).
SupersessionReason = Literal["clear", "rewind"]


class SessionSupersededEvent(_SSEEventBase):
    """
    This conversation was superseded by another and clients should
    follow to it.

    Emitted by ``_publish_session_superseded`` in
    ``omnigent/server/routes/sessions.py`` when the claude-native
    forwarder rotates a session away on a Claude ``/clear`` (the old
    conversation keeps its history but the live terminal moves to a
    fresh conversation — see ``_post_clear_supersession`` in
    ``omnigent/claude_native_forwarder.py``). A client actively viewing
    the superseded conversation auto-redirects to ``target_conversation_id``.

    Category: **transient** (SSE-only), live-only by design. There is no
    SSE replay: a client that connects after the rotation does not get
    this event. The durable counterpart is the persisted notice message
    appended to the old conversation (a ``message`` item linking to the
    new conversation), which a reloading client renders instead of being
    force-redirected.

    The wire shape is FLAT (not enveloped):
    ``{"type": "session.superseded", "conversation_id": <old>,
    "target_conversation_id": <new>, "reason": "clear"}``.

    :param type: Always ``"session.superseded"``.
    :param conversation_id: The superseded (old) conversation id this
        event rides the stream of, e.g. ``"conv_old"``.
    :param target_conversation_id: The conversation to follow to, e.g.
        ``"conv_new"``.
    :param reason: Why the session was superseded: ``"clear"`` (a
        ``/clear``) or ``"rewind"`` (a ``/rewind`` onto a truncated fork).
    """

    type: Literal["session.superseded"]
    conversation_id: str
    target_conversation_id: str
    reason: SupersessionReason = "clear"


class SessionBtwSidechatEvent(_SSEEventBase):
    """
    A Claude Code ``/btw`` side-chat exchange to show transiently.

    ``/btw`` opens an ephemeral side conversation whose answer Claude Code
    keeps only in its in-TUI overlay — it is never written to the session
    transcript. The claude-native forwarder scrapes the settled overlay
    from the pane and emits this event so the managed web UI can show the
    same ephemeral overlay (dismissed with Escape), WITHOUT adding a
    persisted side-chat turn to the main conversation.

    Category: **transient** (SSE-only), live-only by design. Nothing is
    persisted and there is no SSE replay, so a reload drops the overlay —
    matching the terminal, where Escape closes it and leaves no history.

    The wire shape is FLAT (not enveloped):
    ``{"type": "session.btw_sidechat", "conversation_id": <id>,
    "question": <str>, "answer": <str>, "truncated": <bool>}``.

    :param type: Always ``"session.btw_sidechat"``.
    :param conversation_id: The conversation whose stream this rides.
    :param question: The ``/btw`` request line as typed, e.g.
        ``"/btw is this backward compatible?"``.
    :param answer: The side-chat answer text.
    :param truncated: True when the pane clipped a longer answer; the web
        overlay notes it and points at the terminal for the full text.
    """

    type: Literal["session.btw_sidechat"]
    conversation_id: str
    question: str
    answer: str
    truncated: bool = False


# ── Response pass-through events (response.*) ──────────────────────


class OutputTextDeltaEvent(_SSEEventBase):
    """
    Incremental assistant-text token emitted during streaming.

    Wire shape matches the existing raw-dict emit at
    ``omnigent/runtime/workflow.py:1352-1356``.

    :param type: Always ``"response.output_text.delta"``.
    :param delta: The text fragment for this chunk, e.g.
        ``"Hello"``.
    :param message_id: For native terminal streaming, the provider's stable
        per-message id, e.g. ``"2ca51d97-2f0f-493a-aed7-85a5b56c5747"``.
        ``None`` for ordinary in-process task streaming, where deltas group
        by the active response.
    :param index: 0-based chunk order within the message, e.g. ``3``.
        Used to suppress repeated chunks; ``None`` for in-process streaming.
    :param final: Optional provider completion marker for the message.
    """

    type: Literal["response.output_text.delta"]
    delta: str
    message_id: str | None = None
    index: int | None = None
    final: bool | None = None


class ToolOutputDeltaEvent(_SSEEventBase):
    """Incremental output from an in-progress function call.

    :param type: Always ``"response.function_call_output.delta"``.
    :param call_id: Function-call correlation id.
    :param delta: Command stdout/stderr fragment.
    """

    type: Literal["response.function_call_output.delta"]
    call_id: str
    delta: str


class ReasoningStartedEvent(_SSEEventBase):
    """
    Marker emitted once when a reasoning block begins.

    Fired even when the reasoning content itself is encrypted /
    redacted (so no delta events follow), letting clients render
    a "thinking…" indicator regardless of provider verification
    status. Wire shape matches ``omnigent/runtime/workflow.py:1350``.

    :param type: Always ``"response.reasoning.started"``.
    """

    type: Literal["response.reasoning.started"]


class ReasoningTextDeltaEvent(_SSEEventBase):
    """
    Incremental reasoning-text token (full chain-of-thought).

    Only emitted by providers that surface reasoning content
    (e.g. OpenAI o-series with appropriate verification). Wire
    shape matches ``omnigent/runtime/workflow.py:1358-1364``.

    :param type: Always ``"response.reasoning_text.delta"``.
    :param delta: The reasoning text fragment, e.g.
        ``"Considering the user's intent..."``.
    """

    type: Literal["response.reasoning_text.delta"]
    delta: str


class ReasoningSummaryTextDeltaEvent(_SSEEventBase):
    """
    Incremental reasoning-summary token.

    Emitted when ``reasoning.summary`` is configured on the
    request. Wire shape matches
    ``omnigent/runtime/workflow.py:1370-1373``.

    :param type: Always ``"response.reasoning_summary_text.delta"``.
    :param delta: The summary text fragment, e.g. ``"Will use
        the search tool to gather context."``.
    """

    type: Literal["response.reasoning_summary_text.delta"]
    delta: str


class OutputItemDoneEvent(_SSEEventBase):
    """
    A conversation output item completed during the turn.

    Carries any item type the conversation persists (message,
    function_call, function_call_output, reasoning, compaction,
    native_tool, …). The ``item`` payload's wire shape merges
    common fields (``id``, ``type``, ``status``) with the
    type-specific data fields — it is NOT nested as
    ``{type, data}``.

    :param type: Always ``"response.output_item.done"``.
    :param item: The completed item dict. Heterogeneous and
        item-type-specific; see
        ``omnigent/entities/conversation.py`` for the
        per-type ``*Data`` shapes that drive serialization.
        Example for a function_call item: ``{"id": "fc_abc123",
        "type": "function_call", "status": "action_required",
        "name": "search.web", "arguments": "{\\"q\\": \\"foo\\"}",
        "call_id": "call_xyz"}``.
    """

    type: Literal["response.output_item.done"]
    # ``dict[str, Any]`` because items are heterogeneous and
    # type-specific (their per-type ``*Data`` shapes already
    # live in entities/conversation.py via ITEM_TYPE_TO_DATA_CLS).
    # Modeling each variant here would duplicate that mapping;
    # consumers that need typed item data parse via
    # ``parse_item_data(item["type"], item)``.
    item: dict[str, Any]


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
    """

    type: Literal["injection.consumed"]
    injection_id: str


class OutputFileDoneEvent(_SSEEventBase):
    """
    A streamed file output completed materializing.

    Emitted by ``_emit_file_annotation_events`` in
    ``omnigent/runtime/workflow.py`` once per file annotation in
    the assistant's output. ``filename`` and ``content_type`` are
    only populated when the originating annotation carried them.

    :param type: Always ``"response.output_file.done"``.
    :param file_id: Identifier of the materialized file,
        e.g. ``"file_abc123"``.
    :param filename: Original filename if the annotation supplied
        one, e.g. ``"report.pdf"``. ``None`` otherwise.
    :param content_type: MIME content type if the annotation
        supplied one, e.g. ``"application/pdf"``. ``None``
        otherwise.
    """

    type: Literal["response.output_file.done"]
    file_id: str
    filename: str | None = None
    content_type: str | None = None


class HeartbeatEvent(_SSEEventBase):
    """
    Keepalive event emitted on a fixed cadence during streaming.

    Lets consumers detect stalled producers via missed-interval
    timing. Cadence is set by ``_HEARTBEAT_INTERVAL_S`` in
    ``omnigent/runtime/workflow.py`` (15 seconds at the time of
    writing). Wire shape matches the existing emit at
    ``omnigent/runtime/workflow.py:4636-4639``.

    Per ``designs/SERVER_HARNESS_CONTRACT.md`` §Heartbeats, the
    event MAY carry timing metadata so consumers can do richer
    dead-detection than "did anything arrive":

    - ``server_time`` is the producer's wall-clock at emission,
      letting consumers detect clock drift between producer and
      consumer.
    - ``last_event_seq`` is the ``sequence_number`` of the most
      recent NON-heartbeat event (or ``None`` when this is the
      first heartbeat before any user-visible event), letting
      consumers detect dropped events on reconnect.

    Both fields are optional on the wire (``None`` round-trips as
    omitted) so older AP→harness pairs that pre-date the field
    addition still parse cleanly.

    :param type: Always ``"response.heartbeat"``.
    :param server_time: ISO 8601 UTC timestamp at emission, e.g.
        ``"2026-04-27T15:30:00Z"``. ``None`` when the producer
        chose not to populate it (legacy emitters).
    :param last_event_seq: Sequence number of the last non-
        heartbeat event seen on the same stream, e.g. ``42``.
        ``None`` before any user-visible event has fired (first
        heartbeat of the turn, before deltas land), or when the
        producer chose not to populate it.
    """

    type: Literal["response.heartbeat"]
    server_time: str | None = None
    last_event_seq: int | None = None


class SessionHeartbeatEvent(_SSEEventBase):
    """
    Idle-stream keepalive on ``GET /v1/sessions/{id}/stream``.

    Emitted by the session-stream route on a fixed cadence whenever
    the underlying publish queue has been quiet (no turn in flight,
    no resource events). Distinct from :class:`HeartbeatEvent`
    (``response.heartbeat``), which is per-turn and is driven by
    the runtime workflow while a response is producing output.

    Why this exists: the session stream stays open across many turns
    and through idle periods (waiting for the user to type). Without
    a periodic emit, intermediate proxies, OS-level sockets, and the
    client's SSE read-timeout can leave a half-open stream
    undetected for minutes after a network event (laptop sleep,
    Wi-Fi handoff). The heartbeat puts a regular byte on the wire
    so the client's read-timeout and the server's
    ``request.is_disconnected()`` check both fire promptly.

    Consumers MAY ignore the payload entirely (the bytes crossing
    the wire are sufficient). The optional ``server_time`` mirrors
    :class:`HeartbeatEvent` for symmetry and debugging.

    :param type: Always ``"session.heartbeat"``.
    :param server_time: ISO 8601 UTC timestamp at emission, e.g.
        ``"2026-05-25T10:30:00Z"``. ``None`` when the producer
        chose not to populate it.
    """

    type: Literal["session.heartbeat"]
    server_time: str | None = None


class PresenceViewer(BaseModel):
    """
    One user currently viewing a session (holding its SSE stream open).

    :param user_id: The viewer's authenticated identity,
        e.g. ``"alice@example.com"``. Never the reserved single-user
        ``"local"`` sentinel — presence only tracks distinct human
        actors (see ``attribution_user``).
    :param joined_at: ISO 8601 UTC timestamp of when the user joined,
        e.g. ``"2026-06-10T17:00:00Z"``. Stable across reconnects
        within the server's leave-grace window.
    :param idle: Whether every stream the user holds reports an idle
        (backgrounded) tab. The web greys idle viewers' avatars.
    """

    user_id: str
    joined_at: str
    idle: bool = False


class SessionPresenceEvent(_SSEEventBase):
    """
    The session's viewer list changed — full state, not a delta.

    Emitted on ``GET /v1/sessions/{id}/stream`` whenever a user
    joins, leaves (after the server-side grace window absorbs
    reconnect churn), or flips their idle aggregate, and once to
    each newly-connected stream as a snapshot-on-connect. Every
    event carries the COMPLETE viewer list so clients replace their
    state wholesale — missed events self-heal on the next event or
    reconnect. Viewers are scoped to the session *tree* (the root
    conversation and every sub-agent conversation under it), so a
    user on a sub-agent page and a user on the root page appear in
    each other's lists. See ``omnigent/server/presence.py`` and
    ``designs/UI/PRESENCE.md``.

    :param type: Always ``"session.presence"``.
    :param conversation_id: The conversation whose stream delivered
        this event — the root or a sub-agent conversation, e.g.
        ``"conv_abc123"``. Matches the streamed conversation (not
        necessarily the tree's root) so clients can guard events by
        the conversation they are viewing.
    :param viewers: All users currently viewing any conversation in
        the session tree (including the receiving user — the web
        filters self out for display), ordered by join time.
    """

    type: Literal["session.presence"]
    conversation_id: str
    viewers: list[PresenceViewer]


class ElicitationRequestParams(BaseModel):
    """
    Inner ``params`` block of a :class:`ElicitationRequestEvent`.

    The standard fields (``mode``, ``message``, ``requestedSchema``,
    ``url``) mirror MCP's ``ElicitRequestFormParams`` /
    ``ElicitRequestUrlParams`` byte-for-byte (Principle 8 — adopt
    MCP's wire shape verbatim where it overlaps). The
    AP-specific extensions (``phase``, ``policy_name``,
    ``content_preview``, ``target_session_id``) carry policy-engine
    context and mirrored-child routing for the consumer's renderer;
    MCP's ``extra="allow"`` config permits them under the same params
    block. Wire shape matches
    ``omnigent/runtime/policies/approval.py:175``.

    :param mode: MCP-standard discriminator. ``"form"`` collects
        structured input via ``requestedSchema``; ``"url"``
        directs upstream to an external URL for OAuth /
        out-of-band interaction.
    :param message: Human-readable prompt the consumer renders,
        e.g. ``"Approve running 'rm -rf /tmp/cache'?"``.
    :param requestedSchema: JSON-Schema dict for form mode (or
        ``None`` for url mode). camelCase preserved per MCP
        spec, e.g.
        ``{"type": "object", "properties": {"approve":
        {"type": "boolean"}}}``.
    :param url: External URL for url mode (or ``None`` for form
        mode), e.g. ``"https://oauth.example.com/authorize?..."``.
    :param phase: Omnigent policy-engine phase the elicitation
        belongs to, e.g. ``"pre_tool_use"``.
    :param policy_name: Omnigent policy that triggered the
        elicitation, e.g. ``"approve_shell_commands"``.
    :param content_preview: Truncated preview of the underlying
        request payload (≤1024 chars in current AP), for the
        consumer's renderer.
    :param target_session_id: AP session whose resolve endpoint owns
        this elicitation, e.g. ``"conv_child123"``. Present when a
        child/sub-agent prompt is mirrored into an ancestor stream;
        ``None`` means resolve against the current session.
    """

    mode: Literal["form", "url"] = "form"
    message: str
    requestedSchema: dict[str, Any] | None = None
    url: str | None = None
    # AP-specific extensions — allowed under MCP's
    # ``extra="allow"`` policy on the inner params object. Strict
    # MCP clients ignore unknown fields here.
    phase: str | None = None
    policy_name: str | None = None
    content_preview: str | None = None
    target_session_id: str | None = None

    # MCP's ElicitRequestParams uses ``extra="allow"``; mirror
    # that here so MCP-shaped passthrough (an MCP server's
    # ``elicitation/create`` traversing harness → Omnigent → client)
    # preserves any fields the MCP server added.
    model_config = ConfigDict(extra="allow")


class ElicitationRequestEvent(_SSEEventBase):
    """
    Synchronous request for a decision from upstream.

    Emitted by Omnigent (or, under the new contract, by a harness)
    when the LLM / a tool / a policy needs a verdict before
    proceeding. The consumer replies via
    ``POST /v1/sessions/{session_id}/events`` with
    ``type == "approval"`` and
    :class:`omnigent.server.schemas.ElicitationResult` fields in
    ``data``. This preserves MCP request/reply correlation by id
    without threading elicitations through PATCH.

    Wire shape matches the existing emit at
    ``omnigent/runtime/policies/approval.py:175``.

    :param type: Always ``"response.elicitation_request"``.
    :param elicitation_id: Unique correlation id for this
        request — appears in the consumer's approval event payload,
        e.g. ``"elicit_abc123"``.
    :param method: MCP method literal — always
        ``"elicitation/create"`` (the value of
        ``_MCP_ELICITATION_METHOD`` in
        ``omnigent/runtime/policies/approval.py``).
    :param params: The MCP-shaped params block carrying the
        prompt and (form-mode only) the requested schema.
    """

    type: Literal["response.elicitation_request"]
    elicitation_id: str
    # MCP method constant — kept as Literal so the discriminator
    # accepts only the MCP-standard value; harnesses that emit a
    # different method literal will fail validation loudly.
    method: Literal["elicitation/create"] = "elicitation/create"
    params: ElicitationRequestParams


class UiOpenFileEvent(_SSEEventBase):
    """Ask current session viewers to open a workspace-relative file; never replayed."""

    type: Literal["ui.open_file"]
    path: str


class BrowserActionRequestEvent(_SSEEventBase):
    """
    Request that the desktop renderer perform one browser action.

    Emitted by the server ``POST /v1/sessions/{id}/browser/action_request``
    route when a runner-side ``browser_*`` tool dispatch needs the
    Omnigent desktop app's embedded browser to act. The event fans out
    on the session stream to every subscribed renderer; each renderer
    first POSTs ``/browser/action_claim/{action_id}`` and only the
    winning claimant executes the action and POSTs the result back to
    ``/browser/action_result/{action_id}``. The claim lease prevents
    double execution when more than one renderer is subscribed.

    :param type: Always ``"browser.action_request"``.
    :param action_id: Unique correlation id for this request, e.g.
        ``"baction_abc123"``. Echoed on the claim and result routes.
    :param action: The browser action to perform — the ``browser_``
        tool name with the prefix stripped, e.g. ``"navigate"``,
        ``"snapshot"``, ``"click"``, ``"type"``, ``"screenshot"``.
    :param args: Action arguments forwarded from the tool call, e.g.
        ``{"url": "https://example.com"}``.
    """

    type: Literal["browser.action_request"]
    action_id: str
    action: str
    args: dict[str, Any]


class ElicitationResolvedEvent(_SSEEventBase):
    """
    Signal that a previously-published elicitation is no longer
    outstanding, even though no UI ``approval`` verdict was
    delivered through ``POST /v1/sessions/{id}/events``.

    Emitted by the runner when its own ``_pending_approvals``
    Future is popped without a verdict (the runner's wait timed
    out, the turn was cancelled, the harness exited) so the AP
    server's :mod:`omnigent.runtime.pending_elicitations`
    index can decrement the sidebar badge in lockstep with the
    underlying awaiter's lifecycle. Without this signal, the AP
    server has no way to learn that the prompt is dead and the
    badge stays stuck.

    Idempotent on the consumer side: the Omnigent server's index
    decrement is a no-op when the id isn't tracked, so the
    runner can fire-and-forget on every Future cleanup.

    :param type: Always ``"response.elicitation_resolved"``.
    :param elicitation_id: Correlation id of the elicitation
        being cleared, e.g. ``"elicit_abc123"``. Must match the
        id of a prior :class:`ElicitationRequestEvent`.
    :param action: Optional MCP verdict recorded when the
        resolution carried a human decision (``"accept"`` /
        ``"decline"`` / ``"cancel"``). ``None`` for resolutions
        without a verdict — timeout, severed wait, or a runner
        that predates verdict carriage — so consumers can say "no
        verdict was recorded" rather than guessing one.
    :param reason: Why a verdict-less resolution happened, when
        known. ``"unanswered"``: the hook stopped waiting (a severed
        poll never re-parked, the ask timed out) before anyone
        answered, so the prompt is gone rather than decided and the
        UI can say so instead of implying it was resolved elsewhere.
        ``None`` when a verdict is present or the reason is unknown.
    """

    type: Literal["response.elicitation_resolved"]
    elicitation_id: str
    action: Literal["accept", "decline", "cancel"] | None = None
    reason: Literal["unanswered"] | None = None


class PolicyDeniedEvent(_SSEEventBase):
    """
    Signal that a policy DENY was enforced on a native harness turn.

    A native harness (Claude Code, Codex, ...) routes each tool call and
    prompt through Omnigent's policy engine via the vendor command-hook
    (``POST /v1/sessions/{id}/policies/evaluate``). The DENY verdict is
    returned synchronously to that hook, so unlike the SDK/wrap path there is
    no stream-visible signal that a native action was blocked — only the
    *effect* (the blocked tool never runs). This event surfaces the decision
    itself on the session stream so observers (the web UI, the capability
    bench) can see a native DENY as a positive signal rather than infer it
    from an absence.

    Fire-and-forget and observational: it does not gate the turn (the hook
    response already did that) and carries no correlation id.

    :param type: Always ``"response.policy_denied"``.
    :param conversation_id: Session/conversation id the DENY applies to,
        e.g. ``"conv_abc123"``.
    :param reason: Human-readable deny reason from the deciding policy, e.g.
        ``"Blocked by policy."``.
    :param phase: The policy phase the DENY landed on, e.g. ``"tool_call"``.
    """

    type: Literal["response.policy_denied"]
    conversation_id: str
    reason: str = ""
    phase: str = ""


class CreatedEvent(_SSEEventBase):
    """
    Initial event emitted at the start of every streaming response.

    Carries the freshly-allocated
    :class:`omnigent.server.schemas.ResponseObject` (status will
    be ``"queued"`` or ``"in_progress"`` depending on whether the
    task started immediately).

    :param type: Always ``"response.created"``.
    :param response: The newly-allocated response object.
    """

    type: Literal["response.created"]
    response: ResponseObject


class QueuedEvent(_SSEEventBase):
    """
    Optional event emitted between ``created`` and ``in_progress``
    for background tasks that are queued before they start.

    Foreground streaming responses skip this event.

    :param type: Always ``"response.queued"``.
    :param response: The response object with
        ``status="queued"``.
    """

    type: Literal["response.queued"]
    response: ResponseObject


class InProgressEvent(_SSEEventBase):
    """
    Event emitted once the task transitions to in-progress.

    Always follows ``response.created`` (and ``response.queued``
    for background tasks).

    :param type: Always ``"response.in_progress"``.
    :param response: The response object with
        ``status="in_progress"``.
    """

    type: Literal["response.in_progress"]
    response: ResponseObject


class CompletedEvent(_SSEEventBase):
    """
    Terminal event for a successfully completed turn.

    Carries the final
    :class:`omnigent.server.schemas.ResponseObject`.

    :param type: Always ``"response.completed"``.
    :param response: The final response object with
        ``status="completed"``.
    """

    type: Literal["response.completed"]
    response: ResponseObject


class FailedEvent(_SSEEventBase):
    """
    Terminal event for a turn that ended with an error.

    Carries a :class:`omnigent.server.schemas.FailedResponseObject`
    whose ``error`` field describes the failure. Response metadata may
    be absent when the failure occurs before response allocation.

    :param type: Always ``"response.failed"``.
    :param source: Where the fault originated -- ``"llm"`` for
        inference/context errors, ``"harness"`` for Claude Code/harness
        process failures, ``"execution"`` for runner configuration
        or infrastructure failures.
    :param response: The failure response object with ``status="failed"``
        and ``error`` populated.
    """

    type: Literal["response.failed"]
    source: Literal["llm", "execution", "tool", "harness"] = "execution"
    response: ResponseObject | FailedResponseObject


class CancelledEvent(_SSEEventBase):
    """
    Terminal event for a turn cancelled before completion.

    :param type: Always ``"response.cancelled"``.
    :param response: The final response object with
        ``status="cancelled"``.
    """

    type: Literal["response.cancelled"]
    response: ResponseObject


class IncompleteEvent(_SSEEventBase):
    """
    Terminal event for a turn that ended without completing
    (e.g. hit the iteration cap or token budget).

    :param type: Always ``"response.incomplete"``.
    :param response: The final response object with
        ``status="incomplete"`` and ``incomplete_details``
        populated describing the reason.
    """

    type: Literal["response.incomplete"]
    response: ResponseObject


class RetryErrorDetail(BaseModel):
    """
    Error block carried by :class:`RetryEvent` and :class:`ErrorEvent`.

    Mirrors the shape that ``llm_retry.py`` and ``tool_retry.py``
    emit today — flat ``code`` / ``message`` plus an optional
    ``detail`` for provider-specific structured fields.

    :param code: Stable error classifier, e.g. ``"timeout"``,
        ``"rate_limit"``.
    :param message: Human-readable summary, e.g.
        ``"Connection timed out after 30s"``.
    :param detail: Optional provider-specific structured fields
        (e.g. ``{"status_code": 429, "retry_after": 5}``);
        ``None`` when the classifier had no extra context.
    """

    code: str
    message: str
    detail: dict[str, Any] | None = None

    model_config = ConfigDict(extra="ignore")


class RetryEvent(_SSEEventBase):
    """
    A retryable failure was caught and a retry is scheduled.

    Emitted by ``omnigent/runtime/llm_retry.py`` (LLM calls)
    and ``omnigent/runtime/tool_retry.py`` (tool calls) before
    sleeping for the backoff delay. Wire shape matches
    ``llm_retry.py:329-340`` and ``tool_retry.py:168-180``.

    :param type: Always ``"response.retry"``.
    :param source: Origin of the retried failure — ``"llm"`` for
        LLM-call retries, ``"tool"`` for tool-call retries.
    :param tool_name: Tool identifier when ``source == "tool"``,
        e.g. ``"search.web"``. ``None`` for LLM retries.
    :param attempt: 1-based count of the upcoming attempt
        (i.e. attempt that will run AFTER this delay), e.g.
        ``2`` for the first retry.
    :param max_attempts: Total tries allowed by the retry policy,
        e.g. ``3``. Lets clients render "attempt 2 of 3".
    :param delay_seconds: Seconds the producer will sleep before
        retrying, rounded to two decimals, e.g. ``1.5``.
    :param error: Classified error description for the failure
        being retried.
    """

    type: Literal["response.retry"]
    source: Literal["llm", "tool"]
    tool_name: str | None = None
    attempt: int
    max_attempts: int
    delay_seconds: float
    error: RetryErrorDetail


class ErrorEvent(_SSEEventBase):
    """
    Non-recoverable error reported during the turn.

    Emitted from multiple sites in
    ``omnigent/runtime/workflow.py`` — terminal LLM failures
    (``_emit_llm_error_event``), execution timeouts
    (``_handle_execution_timeout``), and the agent-loop catch-all
    (``except Exception``). Wire shape matches those emits.

    :param type: Always ``"response.error"``.
    :param source: Origin of the error -- ``"llm"`` for LLM-call
        failures, ``"execution"`` for timeouts, ``"tool"`` for
        tool failures, ``"harness"`` for harness process failures.
    :param tool_name: Tool identifier when ``source == "tool"``;
        ``None`` for the other sources.
    :param error: Classified error description.
    """

    type: Literal["response.error"]
    source: Literal["llm", "execution", "tool", "harness"]
    tool_name: str | None = None
    error: RetryErrorDetail


class CompactionInProgressEvent(_SSEEventBase):
    """
    Conversation history is being compacted.

    Emitted by ``omnigent/runtime/compaction.py`` while a
    compaction step runs so clients can render a "summarizing
    history…" indicator. Wire shape matches ``compaction.py:765``.

    A long compaction is announced repeatedly (once per status poll), so
    clients must treat every event carrying the same ``started_at`` as one
    compaction — refreshing their indicator rather than stacking another.

    :param type: Always ``"response.compaction.in_progress"``.
    :param started_at: Unix epoch timestamp (seconds) when this compaction
        was first reported in progress. Stable across repeated progress
        events for the same compaction, so clients can anchor an elapsed
        counter to the true start — including after a page reload. ``None``
        when the emitter does not track it.
    """

    type: Literal["response.compaction.in_progress"]
    started_at: int | None = None


class CompactionCompletedEvent(_SSEEventBase):
    """
    Conversation history compaction has finished.

    Emitted after compaction completes — either by the server after
    ``compact_conversation_now()`` (explicit ``/compact``), or by a
    harness that compacted its own internal context. Clients that
    rendered a "Compacting…" spinner on
    :class:`CompactionInProgressEvent` should upgrade it to the
    permanent "Conversation compacted" marker on this event.

    When emitted by a harness, ``summary`` and ``summary_model``
    are populated so the runner can persist a compaction item for
    session resume. When emitted by the server's explicit
    ``/compact`` path, those fields are ``None``.

    :param type: Always ``"response.compaction.completed"``.
    :param total_tokens: Tiktoken estimate of the post-compaction
        message context size, e.g. ``8421``. Used by clients to
        update the context-ring immediately without waiting for the
        next ``response.completed`` usage report. ``None`` when
        token counting is unavailable.
    :param summary: Text summary of the compacted conversation,
        or ``None`` for server-side compaction (already persisted).
    :param summary_model: Model used for summarization, or ``None``
        if truncation-based or server-side.
    """

    type: Literal["response.compaction.completed"]
    total_tokens: int | None = None
    summary: str | None = None
    summary_model: str | None = None
    compacted_messages: list[dict[str, Any]] | None = None


class CompactionFailedEvent(_SSEEventBase):
    """
    Conversation history compaction failed.

    Emitted by ``omnigent/server/routes/sessions.py`` when
    ``compact_conversation_now()`` raises. Clients that rendered a
    "Compacting…" spinner on :class:`CompactionInProgressEvent`
    should dismiss it without leaving a permanent marker, since the
    conversation history was not modified.

    :param type: Always ``"response.compaction.failed"``.
    """

    type: Literal["response.compaction.failed"]


class ClientTaskCancelEvent(_SSEEventBase):
    """
    Server-side request that the client cancel a tunneled tool call.

    Emitted by ``omnigent/runtime/workflow.py`` when a parent
    cancellation needs to propagate to a long-running async client
    tool. Wire shape matches ``workflow.py:4258-4266``.

    :param type: Always ``"response.client_task.cancel"``.
    :param task_id: Identifier of the client-side task being
        cancelled, e.g. ``"resp_async_abc"``.
    :param call_id: Synthetic ``call_id`` the SDK uses to
        reconcile the local task; ``None`` when no pending tool
        call row exists for the task.
    """

    type: Literal["response.client_task.cancel"]
    task_id: str
    call_id: str | None = None


# ── Session resource lifecycle events (Phase 1d) ─────────────────────


class SessionResourceCreatedEvent(_SSEEventBase):
    """
    A session resource was created.

    Emitted when a terminal is launched, a file is uploaded, or
    any other resource is materialized under a session. Wire shape
    is FLAT: ``{"type": "session.resource.created",
    "resource": <SessionResourceObject-like dict>}``.

    :param type: Always ``"session.resource.created"``.
    :param resource: The newly created resource object.
    """

    type: Literal["session.resource.created"]
    resource: dict[str, Any]


class SessionResourceDeletedEvent(_SSEEventBase):
    """
    A session resource was deleted.

    Emitted when a terminal is closed, a file is deleted, or
    any other resource is removed from a session.

    :param type: Always ``"session.resource.deleted"``.
    :param resource_id: Opaque id of the deleted resource.
    :param resource_type: Type of the deleted resource,
        e.g. ``"terminal"``, ``"file"``.
    :param session_id: Owning session/conversation id.
    """

    type: Literal["session.resource.deleted"]
    resource_id: str
    resource_type: str
    session_id: str


class SessionChildSessionUpdatedEvent(_SSEEventBase):
    """
    A child (sub-agent) session's status changed — pushed to the PARENT.

    Lets the parent's resource rail update a child's status without
    polling ``GET …/child_sessions``. Carries the full
    :class:`ChildSessionSummary` so the web patches its cache directly.

    :param type: Always ``"session.child_session.updated"``.
    :param conversation_id: The PARENT (carrier) session id.
    :param child_session_id: The child session id, e.g.
        ``"conv_child_abc123"``.
    :param child: A PARTIAL :class:`ChildSessionSummary` — the
        snapshot-on-connect sends the full summary, while live runner
        deltas carry only the fields that changed (a status delta omits
        ``last_message_preview``; a preview delta carries only it). The
        web merges present fields over the cached row, so the payload is
        an open dict rather than the strict model.
    """

    type: Literal["session.child_session.updated"]
    conversation_id: str
    child_session_id: str
    child: dict[str, Any]


class SessionJournalAppendedEvent(_SSEEventBase):
    """
    An entry was appended to the session's journal.

    Transient: the journal itself is the source of truth, and a client that
    reconnects catches up with ``GET …/journal?order=asc&after=<last entry ID>``.

    :param type: Always ``"session.journal.appended"``.
    :param conversation_id: The session whose journal grew.
    :param entry: The new entry.
    """

    type: Literal["session.journal.appended"]
    conversation_id: str
    entry: SessionJournalEntry


class SessionChangedFilesInvalidatedEvent(_SSEEventBase):
    """
    The session's changed-files list may have changed — refetch it.

    A coarse "something changed" signal (per-file events aren't available
    for git-mode workspaces) emitted by the runner after a file-mutating
    tool. The web treats it as a refetch trigger for the changed-files
    panel; transient (not persisted — the REST list is source of truth).

    :param type: Always ``"session.changed_files.invalidated"``.
    :param session_id: Owning session/conversation id.
    :param environment_id: Environment whose changes were invalidated,
        e.g. ``"default"``.
    """

    type: Literal["session.changed_files.invalidated"]
    session_id: str
    # "default" is the canonical primary-environment id
    # (DEFAULT_ENVIRONMENT_ID); the changed-files panel only tracks that
    # environment, so it's the sole expected value, not an invented one.
    environment_id: str = "default"


class SessionTerminalActivityEvent(_SSEEventBase):
    """
    A terminal's pane produced output (runner-determined activity pulse).

    Powers the web "active" badge for any terminal without a client PTY
    attach — the runner's per-terminal pane watcher emits this when the
    pane content changes. Transient (a live pulse; not persisted, not in
    the connect snapshot).

    :param type: Always ``"session.terminal.activity"``.
    :param session_id: Owning session/conversation id.
    :param terminal_id: Opaque terminal resource id, e.g.
        ``"terminal_zsh_s1"``.
    """

    type: Literal["session.terminal.activity"]
    session_id: str
    terminal_id: str


class TurnStartedEvent(_SSEEventBase):
    """
    Emitted when the runner starts a new turn for a session.

    :param type: Fixed literal ``"turn.started"``.
    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    """

    type: Literal["turn.started"]
    session_id: str


class TurnCompletedEvent(_SSEEventBase):
    """
    Emitted when a turn finishes successfully with no pending work.

    :param type: Fixed literal ``"turn.completed"``.
    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    """

    type: Literal["turn.completed"]
    session_id: str


class TurnFailedEvent(_SSEEventBase):
    """
    Emitted when a turn fails due to an LLM error, timeout, or crash.

    :param type: Fixed literal ``"turn.failed"``.
    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param error: Error details, e.g.
        ``{"message": "LLM timeout", "type": "TimeoutError"}``.
    """

    type: Literal["turn.failed"]
    session_id: str
    error: dict[str, Any] = Field(default_factory=dict)


class TurnCancelledEvent(_SSEEventBase):
    """
    Emitted when a turn is interrupted by the user or system.

    :param type: Fixed literal ``"turn.cancelled"``.
    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    """

    type: Literal["turn.cancelled"]
    session_id: str


# ── Discriminated union ─────────────────────────────────────────────


# ServerStreamEvent: every event a stream consumer (AP-as-harness-
# client OR an external client of AP) may receive on either of
# AP's two SSE endpoints. Pydantic dispatches on the ``type``
# field via ``Field(discriminator="type")``; each variant's
# ``Literal[...]`` pins the correct branch.
#
# Usage:
#     from pydantic import TypeAdapter
#     from omnigent.server.schemas import ServerStreamEvent
#     adapter = TypeAdapter(ServerStreamEvent)
#     event = adapter.validate_python(raw_dict)
#     # ``event`` is now the concrete typed model.
#
# Renamed from ``ResponseStreamEvent`` to disambiguate from the
# OpenAI SDK's identically-named type used inside
# ``omnigent.llms.types``.
ServerStreamEvent = Annotated[
    # ── Transient (SSE-only) — session.* lifecycle ─────────────
    SessionStatusEvent
    | SessionUsageEvent
    | SessionModelEvent
    | SessionTitleEvent
    | SessionReasoningEffortEvent
    | SessionCollaborationModeEvent
    | SessionPermissionModeEvent
    | SessionCodexApprovalModeEvent
    | SessionBackgroundTasksEvent
    | SessionAgentChangedEvent
    | SessionTodosEvent
    | SessionTerminalPendingEvent
    | SessionInputsFailedEvent
    | SessionSandboxStatusEvent
    | SessionMcpStartupEvent
    | SessionModelOptionsEvent
    | SessionInputConsumedEvent
    | SessionInterruptedEvent
    | SessionCreatedEvent
    | SessionSupersededEvent
    | SessionBtwSidechatEvent
    | SessionPresenceEvent
    # ── Transient (SSE-only) — session resource lifecycle ─────
    | SessionResourceCreatedEvent
    | SessionResourceDeletedEvent
    | SessionChildSessionUpdatedEvent
    | SessionJournalAppendedEvent
    | SessionChangedFilesInvalidatedEvent
    | SessionTerminalActivityEvent
    # ── Transient (SSE-only) — incremental token deltas ────────
    | OutputTextDeltaEvent
    | ToolOutputDeltaEvent
    | ReasoningStartedEvent
    | ReasoningTextDeltaEvent
    | ReasoningSummaryTextDeltaEvent
    # ── Persistent (POST + SSE replay) — wraps conv-store items
    | OutputItemDoneEvent
    # ── Transient (SSE-only) — file annotations / keepalive ────
    | OutputFileDoneEvent
    | HeartbeatEvent
    | SessionHeartbeatEvent
    # ── Transient (SSE-only) — synchronous decision request ────
    | ElicitationRequestEvent
    | ElicitationResolvedEvent
    # ── Transient (SSE-only) — embedded-browser action request ─
    | BrowserActionRequestEvent
    | UiOpenFileEvent
    # ── Transient (SSE-only) — native policy DENY signal ───────
    | PolicyDeniedEvent
    # ── Transient (SSE-only) — Responses-API turn lifecycle ────
    | CreatedEvent
    | QueuedEvent
    | InProgressEvent
    | CompletedEvent
    | FailedEvent
    | CancelledEvent
    | IncompleteEvent
    # ── Transient (SSE-only) — operational signals ─────────────
    | RetryEvent
    | ErrorEvent
    | CompactionInProgressEvent
    | CompactionCompletedEvent
    | CompactionFailedEvent
    | ClientTaskCancelEvent
    | TurnStartedEvent
    | TurnCompletedEvent
    | TurnFailedEvent
    | TurnCancelledEvent,
    Field(discriminator="type"),
]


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


HarnessStreamEvent = (
    ServerStreamEvent
    | InjectionConsumedEvent
    | PolicyEvaluationRequestEvent
    | SubagentStartedEvent
    | SubagentCompletedEvent
    | SubagentToolCallEvent
)


# ── User settings ─────────────────────────────────────────────────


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


class MandateProposalObject(BaseModel):
    """
    A proposed change to a project's mandate, awaiting the owner.

    :param id: Proposal id (bare 32-char hex).
    :param text: The proposed addition, section replacement (blank deletes the
        section) or full new mandate.
    :param created_at: Unix epoch seconds when it was proposed.
    :param session_id: The proposing session, or ``None`` when the owner proposed it.
    :param mode: ``append``, ``replace_section`` or ``replace_all``.
    :param section: The heading title a ``replace_section`` proposal targets.
    :param current_text: The mandate text accepting it would remove, for a
        removed/added diff: empty for an append, ``None`` when its section is gone.
    :param stale: Whether that text changed since the proposal was written;
        a stale proposal can't be accepted.
    """

    id: str
    text: str
    created_at: int
    session_id: str | None = None
    mode: Literal["append", "replace_section", "replace_all"] = "append"
    section: str | None = None
    current_text: str | None = ""
    stale: bool = False


class ProposeMandateRequest(BaseModel):
    """
    Request body for ``POST /v1/projects/{project_id}/mandate/proposals``.

    :param text: Trimmed. For ``append``, the addition (1 to 2,000 UTF-8 bytes).
        For ``replace_section``, the section's new text including its heading line,
        or blank to delete it. For ``replace_all``, the full new mandate. It reaches
        no session's instructions until the owner accepts it.
    :param mode: ``append`` (default), ``replace_section`` or ``replace_all``.
    :param section: The existing heading title ``replace_section`` targets, e.g. ``"Stages"``.
    """

    model_config = ConfigDict(extra="forbid")

    text: str
    mode: Literal["append", "replace_section", "replace_all"] = "append"
    section: str | None = None


class IdentityProposalObject(BaseModel):
    """
    New persona text for a role, or a new Lead charter, awaiting the project owner.

    :param id: Proposal id (bare 32-char hex).
    :param identity_id: The role's id, or ``"orchestrator"`` for the Lead's charter.
    :param identity_name: The role's current name, ``"Lead"`` for the charter, or
        ``None`` once the role is gone.
    :param instructions: The proposed full text.
    :param current_instructions: The live text accepting it would replace, for a
        removed/added diff, or ``None`` once the role is gone.
    :param reason: Why, in plain language.
    :param stale: Whether the live text changed since it was proposed, or its role
        is gone; a stale proposal can only be dismissed.
    :param created_at: Unix epoch seconds when it was proposed.
    :param created_by: The person it was proposed as, if signed in.
    :param session_id: The proposing agent session, or ``None`` for a person.
    :param proposed_by: Who proposed it, for display: a role's name, ``"Lead"``,
        ``"an agent"``, or the person's sign-in.
    :param ticket_id: The ticket that asked for it, if any.
    """

    id: str
    identity_id: str
    identity_name: str | None = None
    instructions: str
    current_instructions: str | None = None
    reason: str
    stale: bool = False
    created_at: int
    created_by: str | None = None
    session_id: str | None = None
    proposed_by: str | None = None
    ticket_id: str | None = None


class IdentityProposalListResponse(BaseModel):
    """Pending identity proposals, oldest first."""

    object: Literal["list"] = "list"
    data: list[IdentityProposalObject]


class ProposeIdentityChangeRequest(BaseModel):
    """
    Request body for ``POST /v1/projects/{project_id}/identities/{identity_id}/proposals``.

    :param instructions: The full new persona (or Lead charter), at most 8,000 UTF-8
        bytes. It replaces the current text only when the project owner accepts it.
    :param reason: Why, in plain language, for the owner (1 to 1,000 characters).
    :param ticket_id: The ticket that asked for it. Accepting or dismissing it then
        posts the owner's comment there.
    """

    model_config = ConfigDict(extra="forbid")

    instructions: str
    reason: str
    ticket_id: str | None = None


class ProjectRouterObject(BaseModel):
    """The persona that receives a project's ticket events, digests and escalations."""

    identity_id: str
    name: str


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
    :param mandate: Owner-written guidance (markdown) loaded into every agent
        session in the project to set its bounds, or ``None`` when unset.
    :param mandate_proposals: Proposed additions awaiting the owner, oldest first.
    :param description: The project's charter for people reading it (mission,
        scope, out of scope, how we'll know it's working, starting roster), or
        ``None`` when unset. Only the owner or the Lead edits it; it never
        reaches agent instructions.
    """

    id: str
    object: Literal["project"] = "project"
    name: str
    created_at: int
    updated_at: int | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    mandate: str | None = None
    mandate_proposals: list[MandateProposalObject] = Field(default_factory=list)
    description: str | None = None
    main_session_id: str | None = None
    main_session_state: Literal["absent", "missing", "archived", "active", "unavailable"] = (
        "absent"
    )
    # The owning user; ``None`` in single-user mode.
    owner_user_id: str | None = None
    # True when the project is shared with the caller rather than owned by them.
    shared: bool = False
    # Deprecated response alias; remove in 0.25.0.
    orchestrator_session_id: str | None = None
    # The owner's chosen router persona (``"orchestrator"`` is the Lead), or None.
    router_identity_id: str | None = None
    # Whether the owner removed the built-in Lead persona.
    lead_removed: bool = False
    # Who receives routed events now, after fallbacks: ``{"identity_id", "name"}``.
    router: ProjectRouterObject | None = None


class ProjectRoutingRequest(BaseModel):
    """Owner-only routing settings, ``PUT /v1/projects/{project_id}/routing``.

    :param router_identity_id: Persona id to route to, ``"orchestrator"`` for the
        Lead, or ``None`` for the default (the Lead, else the first persona).
    :param lead_removed: Remove (``True``) or restore (``False``) the built-in Lead.
    """

    model_config = ConfigDict(extra="forbid")

    router_identity_id: str | None = None
    lead_removed: bool = False


class ProjectShareObject(BaseModel):
    """A user a project is shared with; members read and write everything in it.

    :param user_id: The member, e.g. ``"alice@example.com"``.
    :param created_at: Unix epoch seconds when the share was added.
    :param created_by: The owner or Manager who added it.
    :param role: ``"member"``, or ``"manager"`` for one who may also invite and
        remove ordinary members.
    """

    object: Literal["project.share"] = "project.share"
    user_id: str
    created_at: int
    created_by: str | None = None
    role: Literal["member", "manager"] = "member"


class ProjectShareList(BaseModel):
    """Response for ``GET /v1/projects/{project_id}/shares``."""

    object: Literal["list"] = "list"
    owner_user_id: str | None = None
    viewer_role: Literal["owner", "manager", "member"] | None = None
    data: list[ProjectShareObject]


class ShareProjectRequest(BaseModel):
    """Body for ``POST /v1/projects/{project_id}/shares``.

    :param user_id: The user to share with, as the server identifies them
        (e.g. the email the sign-in proxy asserts).
    :param role: ``"member"`` (default), or ``"manager"``, which only the owner may grant.
    """

    user_id: str = Field(min_length=1, max_length=128)
    role: Literal["member", "manager"] = "member"


class UpdateProjectShareRequest(BaseModel):
    """Body for ``PATCH /v1/projects/{project_id}/shares/{member_id}``; owner-only.

    :param role: The member's new role: ``"member"`` or ``"manager"``.
    """

    role: Literal["member", "manager"]


class OfferProjectTransferRequest(BaseModel):
    """Body for ``POST /v1/projects/{project_id}/transfer``; the owner, in person, only.

    :param user_id: The member to hand the project to, as listed in its shares.
    :param old_owner_role: What the owner becomes on acceptance: ``"manager"``
        (default) or ``"leave"`` to drop out of the project.
    :param keep_old_owner_approver: Keep the owner on the product-approver list.
    """

    user_id: str = Field(min_length=1, max_length=128)
    old_owner_role: Literal["manager", "leave"] = "manager"
    keep_old_owner_approver: bool = False


class AcceptProjectTransferRequest(BaseModel):
    """Body for ``POST /v1/projects/{project_id}/transfer/{transfer_id}/accept``.

    :param new_name: The project's name in the new owner's projects. Needed only
        when they already own a project with its current name.
    """

    new_name: str | None = Field(default=None, min_length=1, max_length=256)


class ProjectList(BaseModel):
    """Response for ``GET /v1/projects``.

    :param object: Discriminator; always ``"list"``.
    :param data: The caller's projects.
    """

    object: Literal["list"] = "list"
    data: list[ProjectObject]


class SessionProjectSummary(BaseModel):
    """One entry of ``GET /v1/sessions/projects`` — a sidebar project folder.

    Every first-class project the caller can open, plus legacy
    ``omni_project`` label-projects whose name no first-class project has.
    Names need not be unique: links and lookups go by ``id``.

    :param id: First-class project id when one exists, or ``None`` for a
        label-only project not yet promoted to the ``projects`` table.
    :param name: Project name (the folder's display name).
    :param icon: The project's chosen emoji icon (a unicode grapheme), read
        from its ``config``; ``None`` when unset or for a label-only folder,
        so the sidebar falls back to the default folder glyph.
    :param owner_user_id: The owner of a first-class project, which tells
        same-named projects apart; ``None`` for a label-only folder or a
        single-user server.
    :param home_page: The ID of the HTML project file the project opens on in
        place of its board, read from its ``config``; ``None`` when unset.
    """

    id: str | None = None
    name: str
    icon: str | None = None
    owner_user_id: str | None = None
    home_page: str | None = None


class CreateProjectRequest(BaseModel):
    """
    Request body for ``POST /v1/projects``.

    :param name: Human-readable project name. Trimmed; must be non-empty and
        at most 100 characters; unique among the caller's projects.
    :param config: Optional default session settings (opaque JSON object).
        Omitted / empty stores no defaults.
    :param mandate: Optional guidance loaded into every agent session in the
        project. Trimmed; at most 12,000 UTF-8 bytes; blank stores none.
    :param description: Optional charter for people reading the project.
        Trimmed; at most 8,000 UTF-8 bytes; blank stores none. People only;
        an agent's create is refused.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    config: dict[str, Any] = Field(default_factory=dict)
    mandate: str | None = None
    description: str | None = None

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
    :param mandate: New mandate text. ``None`` leaves it unchanged; blank text
        clears it. Trimmed; at most 12,000 UTF-8 bytes.
    :param description: New project description (charter for people). ``None``
        leaves it unchanged; blank text clears it. Trimmed; at most 8,000 UTF-8
        bytes. Only the owner, or an agent tool called from the Lead's session,
        may change it.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    config: dict[str, Any] | None = None
    mandate: str | None = None
    description: str | None = None
    main_session_id: str | None = None
    expected_main_session_id: str | None = None

    @model_validator(mode="after")
    def _check_main_assignment(self) -> Self:
        if "main_session_id" in self.model_fields_set:
            if not self.main_session_id:
                raise ValueError("main_session_id must name an existing session")
            if "expected_main_session_id" not in self.model_fields_set:
                raise ValueError(
                    "expected_main_session_id is required for main-session assignment"
                )
        elif "expected_main_session_id" in self.model_fields_set:
            raise ValueError("expected_main_session_id requires main_session_id")
        return self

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


class ProjectRoleScope(BaseModel):
    """A role's scope: what it owns and what it leaves to others.

    :param owns: Areas the role is accountable for, e.g. ``"visual design"``.
    :param excludes: Areas it doesn't own, e.g. ``"the roadmap"``.
    """

    model_config = ConfigDict(extra="forbid")

    owns: list[str] = Field(default_factory=list, max_length=12)
    excludes: list[str] = Field(default_factory=list, max_length=12)


class SetupRoleRequest(BaseModel):
    """One role in a proposed project setup.

    :param name: Its role name, unique in the project, e.g. ``"Backend Engineer"``.
    :param summary: One line on what it owns, shown on the owner's review.
    :param instructions: Its complete persona (at most 8,000 bytes).
    :param scope: What it owns and doesn't, if known.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=60)
    summary: str = Field(min_length=1, max_length=SETUP_ROLE_SUMMARY_MAX_CHARS)
    instructions: str = Field(min_length=1)
    scope: ProjectRoleScope | None = None


class ProposeSetupRequest(BaseModel):
    """A whole project setup for the owner to apply: roles plus optional parts.

    :param reason: Why, in plain language, e.g. ``"From your setup interview."``.
    :param roles: New roles to hire, in order; the project mustn't have them yet.
    :param description: The complete new description; omit to leave it.
    :param mandate: The complete new mandate; omit to leave it.
    :param stages: The complete new board stages, as for a stage edit; omit to leave them.
    :param done: Close the Lead's setup once the owner decided every part; send no parts.
    """

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=SETUP_PROPOSAL_REASON_MAX_CHARS)
    roles: list[SetupRoleRequest] = Field(
        default_factory=list, max_length=PROJECT_IDENTITY_MAX_COUNT
    )
    description: str | None = None
    mandate: str | None = None
    stages: UpdateTicketStages | None = None
    done: bool = False


class ImportSetupRequest(BaseModel):
    """Copy another project's team into a setup proposal the owner then reviews.

    :param source_project_id: The project to copy from; the caller must own it or be a member.
    :param roles: Names of its roles to copy; ``None`` copies every role this team lacks.
    :param stages: Copy its board stages; only onto a board with no tickets.
    :param mandate: Copy its mandate, replacing this project's.
    :param description: Copy its description, replacing this project's.
    """

    model_config = ConfigDict(extra="forbid")

    source_project_id: str = Field(min_length=1, max_length=64)
    roles: list[str] | None = Field(default=None, max_length=PROJECT_IDENTITY_MAX_COUNT)
    stages: bool = True
    mandate: bool = False
    description: bool = False


class ApplySetupRequest(BaseModel):
    """Which parts of a pending setup the owner applies, with any persona edits.

    :param description: Apply the proposed description.
    :param mandate: Apply the proposed mandate.
    :param stages: Apply the proposed stages.
    :param roles: Names of the roles to hire; ``None`` hires every proposed role.
    :param instructions: The owner's edited persona for a role, by role name.
    :param names: The owner's new name for a role, by its proposed name.
    :param description_text: The owner's edited description, applied instead.
    :param mandate_text: The owner's edited mandate, applied instead.
    :param stages_document: The owner's edited stages, applied instead.
    """

    model_config = ConfigDict(extra="forbid")

    description: bool = True
    mandate: bool = True
    stages: bool = True
    roles: list[str] | None = Field(default=None, max_length=PROJECT_IDENTITY_MAX_COUNT)
    instructions: dict[str, str] = Field(
        default_factory=dict, max_length=PROJECT_IDENTITY_MAX_COUNT
    )
    names: dict[str, Annotated[str, Field(max_length=60)]] = Field(
        default_factory=dict, max_length=PROJECT_IDENTITY_MAX_COUNT
    )
    description_text: str | None = None
    mandate_text: str | None = None
    stages_document: UpdateTicketStages | None = None


class RejectSetupRequest(BaseModel):
    """Which parts of a pending setup the owner rejects, with an optional note for the Lead.

    :param description: Reject the proposed description.
    :param mandate: Reject the proposed mandate.
    :param stages: Reject the proposed stages.
    :param roles: Names of proposed roles to reject.
    :param note: Why, passed to the Lead, e.g. ``"We don't need QA yet."``.
    """

    model_config = ConfigDict(extra="forbid")

    description: bool = False
    mandate: bool = False
    stages: bool = False
    roles: list[str] = Field(default_factory=list, max_length=PROJECT_IDENTITY_MAX_COUNT)
    note: str | None = Field(default=None, max_length=500)


class RetireIdentityRequest(BaseModel):
    """Why a role is being retired; shown to the owner in their Inbox notice."""

    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=500)


class ProjectIdentityRequest(BaseModel):
    """Create or edit a project identity (a named persistent role).

    :param name: Display name, unique within the project, e.g. ``"PM"``.
    :param instructions: Persona appended to the identity's sessions.
    :param agent_id: Default agent for its sessions; empty clears it.
    :param model: Default model override; empty clears it.
    :param effort: Default reasoning effort; empty clears it.
    :param scope: What the role owns and doesn't; empty lists clear it.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    instructions: str | None = None
    agent_id: str | None = None
    model: str | None = None
    effort: str | None = None
    scope: ProjectRoleScope | None = None


class ProjectIdentityBranchRequest(BaseModel):
    """Start a branch of a role: a second session for one thread of its work.

    :param title: The branch session's title, e.g. ``"Lead · Kasey's export"``.
    """

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=200)


class ProjectIdentityBranchResponse(BaseModel):
    """The branch session, the role's main session, and whether working state was copied."""

    session_id: str
    main_session_id: str
    identity_id: str
    working_state_copied: bool


class ProjectIdentitySessionRequest(BaseModel):
    """Open an identity's session, starting one when it has none.

    :param expected_session_id: The active session the caller saw, so two
        clicks cannot each start a session (single-tracked).
    """

    model_config = ConfigDict(extra="forbid")

    expected_session_id: str | None = None
