"""Shared validation for creating session-like conversations.

The interactive session route and scheduled tasks both persist values that
eventually cross runner or host boundaries. Keep the security-sensitive checks
in one place so scheduled task create/update/fire cannot drift from
``POST /v1/sessions``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.factory.session_overlay import SANDBOX_HOST_CHOICE, identity_launch_label_updates
from omnigent.harness_aliases import canonicalize_harness
from omnigent.models.model_override import validate_model_override
from omnigent.native.permission_modes import APPROVAL_SKIPPING_PERMISSION_MODES
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import LEVEL_EDIT, RESERVED_USER_LOCAL, local_single_user_enabled
from omnigent.server.proactive_agent import reject_proactive_agent_id
from omnigent.server.routes._auth_helpers import require_access
from omnigent.stores import AgentStore, ConversationStore, PermissionStore
from omnigent.stores.host_store import host_is_live
from omnigent.stores.project_store import ProjectStore
from omnigent.util.reasoning_effort import EFFORT_VALUES, validate_effort

if TYPE_CHECKING:
    from omnigent.entities import Conversation, Project
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.spec import AgentSpec

_logger = logging.getLogger(__name__)

_WHITESPACE_NORMALIZING_HARNESSES = frozenset({"cursor", "genie", "acp", *ACP_CLI_HARNESSES})


def require_exact_permission_mode(mode: object, *, harness: str | None) -> None:
    """Explain an unverifiable spelling when the approval guard has already refused it."""
    if (
        isinstance(mode, str)
        and mode != mode.strip()
        and canonicalize_harness(harness) not in _WHITESPACE_NORMALIZING_HARNESSES
    ):
        raise OmnigentError(
            f"Unrecognized permission_mode {mode!r}; use an exact supported value "
            "without surrounding whitespace so approval behavior can be verified.",
            code=ErrorCode.INVALID_INPUT,
        )


def permission_mode_skips_approval(mode: str | None, *, harness: str | None) -> bool:
    """Judge normalized launch modes conservatively for exact-value harnesses."""
    harness = canonicalize_harness(harness)
    if mode is None:
        return harness == "cursor"
    normalized = mode.strip()
    if harness == "cursor":
        normalized = normalized or "auto"
        if normalized == "auto":
            return True
    elif harness == "genie":
        normalized = normalized or "full-access"
    elif mode != normalized and harness not in _WHITESPACE_NORMALIZING_HARNESSES:
        # Other launch paths retain exact values or have no known normalization contract.
        return True
    return normalized in APPROVAL_SKIPPING_PERMISSION_MODES


@dataclass(frozen=True)
class ProjectCreateResolution:
    """Project-aware request values after defaulting.

    :param project_identity_active_session_id: The identity's active session when it
        was read, for binding the new session only if no other start bound one since.
    """

    body: Any
    project_id: str | None = None
    project_identity_id: str | None = None
    project_identity_active_session_id: str | None = None
    project: Project | None = None
    factory_active: bool | None = None
    # Server-set labels, applied after the create's reserved-label check.
    launch_labels: dict[str, str] = dataclass_field(default_factory=dict)


class IdentitySessionTaken(OmnigentError):
    """Another start of the same identity bound its session first.

    :param winner_id: The session now working as the identity.
    """

    def __init__(self, winner_id: str) -> None:
        super().__init__(
            f"Another start of this identity won; its session is {winner_id}",
            code=ErrorCode.CONFLICT,
        )
        self.winner_id = winner_id


def server_sandbox_providers(request: Any) -> tuple[str, ...]:
    """The sandbox providers this server can launch, to check a saved provider against.

    :param request: The create request, whose app carries ``sandbox_config``.
    :returns: Launchable provider names; empty when managed sandboxes are off.
    """
    sandbox_config = getattr(request.app.state, "sandbox_config", None)
    return sandbox_config.launchable_providers() if sandbox_config is not None else ()


async def resolve_project_session_create(
    *,
    body: Any,
    user_id: str | None,
    project_store: ProjectStore | None,
    launchable_sandbox_providers: Collection[str] = (),
    factory: FactoryRuntime | None = None,
    source_session_id: str | None = None,
    from_agent: bool = False,
) -> ProjectCreateResolution:
    """Apply opt-in project defaults before any create-side validation.

    Field presence, rather than value, controls defaulting.  Consequently an
    explicit JSON ``null`` remains explicit and is never replaced by a project
    hint.  Unknown and foreign projects deliberately share one 404 response.
    A saved sandbox provider is inherited only when it is in
    ``launchable_sandbox_providers``; an unconfigured one is ignored.

    With *factory* given and Factory on for the project owner, a requested
    ``project_identity_id`` layers that identity's overrides between the request
    and the project's defaults. Elsewhere the field is ignored, as before.
    *source_session_id* (the verified agent session a server route starts an
    identity's session for) and *from_agent* (whether a runner sent the request)
    decide which identities it may start.
    """
    fields_set = set(body.model_fields_set)
    project_id = getattr(body, "project_id", None)
    if project_id is None:
        if getattr(body, "agent_id", None) is None and "agent_id" in body.__class__.model_fields:
            raise OmnigentError("agent_id is required", code=ErrorCode.INVALID_INPUT)
        return ProjectCreateResolution(body=body)
    if project_store is None:
        raise OmnigentError(
            "Project not found",
            code=ErrorCode.NOT_FOUND,
        )
    project = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
    if project is None:
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)

    if "project_id" not in fields_set:
        # Scope-derived filing must not opt into saved launch defaults.
        if getattr(body, "agent_id", None) is None and "agent_id" in body.__class__.model_fields:
            raise OmnigentError("agent_id is required", code=ErrorCode.INVALID_INPUT)
        return ProjectCreateResolution(body=body, project_id=project_id, project=project)

    # Nested agents inherit filing, while the composer or MCP chooses their placement.
    config = {} if getattr(body, "sibling_source_id", None) else project.config
    # A child runs on its parent's host, so the project's new-target defaults don't apply.
    managed = (
        getattr(body, "host_type", None) == "managed"
        and getattr(body, "parent_session_id", None) is None
    )
    repository = saved_managed_repository(config) if managed else None
    identity_id = getattr(body, "project_identity_id", None)
    identity_updates: dict[str, Any] = {}
    identity_active: str | None = None
    factory_active = None
    if identity_id is not None and factory is not None and factory.enabled_for(project.user_id):
        if getattr(body, "parent_session_id", None) is not None:
            raise OmnigentError(
                "An identity session cannot have a parent session", code=ErrorCode.INVALID_INPUT
            )
        start = await asyncio.to_thread(
            factory.identity_session_fields,
            project,
            identity_id,
            explicit=fields_set,
            request_fields=(
                {"harness_override": getattr(body, "harness_override", None)}
                if "harness_override" in fields_set
                else None
            ),
            source_session_id=source_session_id,
            from_agent=from_agent,
            managed=managed,
        )
        factory_active = True
        identity_id, identity_updates = start.identity_id, start.fields
        identity_active = start.active_session_id
        from omnigent.factory.role_launch import require_role_launch_flags

        require_role_launch_flags(project.config.get("terminal_launch_args"))
        require_role_launch_flags(getattr(body, "terminal_launch_args", None))
    else:
        identity_id = None
    updates: dict[str, Any] = dict(identity_updates)
    for field in ("agent_id", "workspace", "git"):
        if repository is not None and field in ("workspace", "git"):
            continue
        if (
            field not in fields_set
            and field not in updates
            and field in config
            and field in body.__class__.model_fields
        ):
            updates[field] = config[field]
    if repository is not None and not {"workspace", "workspaces"} & fields_set:
        updates["workspaces"] = [repository]
    saved_provider = config.get("sandbox_provider")
    if (
        managed
        and "sandbox_provider" not in fields_set
        # A chosen profile resolves under the server default when no provider is sent.
        and getattr(body, "sandbox_profile_id", None) is None
        and isinstance(saved_provider, str)
        and saved_provider in launchable_sandbox_providers
    ):
        updates["sandbox_provider"] = saved_provider
    # Kept out of the request's labels, which the create's reserved-label check reads.
    launch_labels = identity_launch_label_updates(updates.pop("labels", None))
    resolved_data = body.model_dump()
    resolved_data.update(updates)
    # Re-validate project hints because config is intentionally stored as
    # opaque JSON and may not match the session-create field types.
    try:
        resolved = body.__class__.model_validate(resolved_data)
    except ValidationError as exc:
        first = exc.errors(include_context=False)[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or "configuration"
        raise OmnigentError(
            f"Invalid project config field {field!r}: {first['msg']}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc

    if getattr(resolved, "agent_id", None) is None and "agent_id" in body.__class__.model_fields:
        raise OmnigentError("agent_id is required", code=ErrorCode.INVALID_INPUT)
    if "agent_id" in updates:
        # The request's own agent_id was checked by its route; a project's saved
        # agent is the caller's to edit, so it must not name the hidden agent either.
        reject_proactive_agent_id(resolved.agent_id)
    if getattr(resolved, "git", None) is not None and getattr(resolved, "host_id", None) is None:
        raise OmnigentError(
            "git worktree creation requires host_id",
            code=ErrorCode.INVALID_INPUT,
        )

    return ProjectCreateResolution(
        body=resolved,
        project_id=project_id,
        project_identity_id=identity_id,
        project_identity_active_session_id=identity_active,
        project=project,
        factory_active=factory_active,
        launch_labels=launch_labels,
    )


async def authorize_role_continuation(
    request: Any,
    body: Any,
    *,
    user_id: str | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> Conversation | None:
    """Resolve a copied native snapshot against its owned, stored predecessor.

    The copied labels that the server writes itself, such as the identity and the
    level cap, must match the source's, and are then dropped from *body*.
    """
    from omnigent.factory.role_launch import (
        ROLE_CONTINUATION_SOURCE_LABEL_KEY,
        role_requires_approval,
    )
    from omnigent.runner.identity import (
        ORCHESTRATION_SOURCE_HEADER,
        RUNNER_TUNNEL_TOKEN_HEADER,
        token_bound_runner_id,
    )
    from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
    from omnigent.server.session_orchestration import require_owned_session
    from omnigent.stores.conversation_store import (
        CREATED_BY_SESSION_LABEL_KEY,
        PROJECT_IDENTITY_LABEL_KEY,
        PROJECT_IDENTITY_PENDING_LABEL_KEY,
        ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    )
    from omnigent.stores.sandbox_profile_store import PROFILE_LABEL_KEYS

    source_id = body.labels.pop(ROLE_CONTINUATION_SOURCE_LABEL_KEY, None)
    if source_id is None:
        return None
    if permission_store is not None and user_id is not None:
        source = await asyncio.to_thread(
            require_owned_session, source_id, user_id, conversation_store, permission_store
        )
    else:
        source = await asyncio.to_thread(conversation_store.get_conversation, source_id)
    from omnigent.server.session_level_cap import has_level_cap

    if source is None or not (
        role_requires_approval(source.labels) or has_level_cap(source.labels)
    ):
        raise OmnigentError("Role continuation source is unavailable", code=ErrorCode.NOT_FOUND)
    token = request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER)
    if ORCHESTRATION_SOURCE_HEADER in request.headers or (
        token is not None
        and (not source.runner_id or token_bound_runner_id(token) != source.runner_id)
    ):
        raise OmnigentError(
            "Role continuation requires its bound runner", code=ErrorCode.FORBIDDEN
        )
    # The legacy native create has only these fields; placement is transferred later.
    if body.model_fields_set - {"agent_id", "labels", "title", "project_id", "workspace", "git"}:
        raise OmnigentError(
            "Role continuation cannot change launch settings", code=ErrorCode.INVALID_INPUT
        )
    if (
        body.agent_id != source.agent_id
        or body.project_id not in (None, source.project_id)
        or body.workspace is not None
        or body.git is not None
        or PROJECT_IDENTITY_PENDING_LABEL_KEY in source.labels
    ):
        raise OmnigentError(
            "Role continuation must retain its source", code=ErrorCode.INVALID_INPUT
        )
    # A client copies its source's labels. The server writes the copied level cap
    # itself, from the source (see ``continuation_level_cap``).
    for key in (
        PROJECT_IDENTITY_LABEL_KEY,
        PROJECT_IDENTITY_PENDING_LABEL_KEY,
        ROLE_APPROVAL_REQUIRED_LABEL_KEY,
        CREATED_BY_SESSION_LABEL_KEY,
        _TURN_LEVEL_CAP_LABEL,
        *(PROFILE_LABEL_KEYS if has_level_cap(source.labels) else ()),
    ):
        if key in body.labels:
            if body.labels[key] != source.labels.get(key):
                raise OmnigentError(
                    "Role continuation labels do not match its source",
                    code=ErrorCode.INVALID_INPUT,
                )
            del body.labels[key]
    from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL, FORWARDED_INPUTS_CLOSED_LABEL

    # The copies are never trusted: the create reads only the source's stored entries
    # (see ``close_for_continuation``), and the continuation starts with none. They are
    # dropped with the switch off too, since a source keeps them when it is turned off.
    body.labels.pop(FORWARDED_INPUT_CAP_LABEL, None)
    body.labels.pop(FORWARDED_INPUTS_CLOSED_LABEL, None)
    return source


def saved_managed_repository(config: dict[str, Any]) -> str | None:
    """The project's saved repository as a managed workspace, or ``None``.

    A malformed saved value is ignored rather than failing the create, since
    config is opaque client JSON.

    :param config: The project's opaque config object.
    :returns: ``url`` or ``url#branch``, e.g. ``"https://git.example.com/team/app.git#main"``.
    """
    from omnigent.server.managed_hosts import parse_project_repository

    if "repository" not in config:
        return None
    try:
        parsed = parse_project_repository(config["repository"])
    except ValueError:
        return None
    return parsed.url if parsed.branch is None else f"{parsed.url}#{parsed.branch}"


def validate_acp_spec_models(
    spec: AgentSpec, model_override: str | None = None, harness_override: str | None = None
) -> None:
    """Validate portable model choices; the runner validates its local ACP default."""
    from dataclasses import replace

    from omnigent.models.model_catalog import validate_acp_model

    if harness_override:
        spec = replace(
            spec,
            executor=replace(
                spec.executor, config={**spec.executor.config, "harness": harness_override}
            ),
        )
    default_model = spec.executor.model
    if not default_model:
        embedded = spec.executor.config.get("acp_agent")
        if isinstance(embedded, dict):
            default_model = embedded.get("model")
    validate_acp_model(spec, default_model)
    validate_acp_model(spec, model_override)


def validate_session_model_metadata(
    *,
    model_override: str | None,
    reasoning_effort: str | None,
) -> tuple[str | None, str | None]:
    """Validate persisted model metadata shared by sessions and schedules."""
    # The persisted override reaches native CLIs as a ``--model`` argv element
    # at terminal launch, so reject shell-/flag-shaped values before any
    # session row or scheduled task row persists it.
    validated_model: str | None = None
    if model_override is not None:
        try:
            validated_model = validate_model_override(model_override)
        except ValueError as exc:
            raise OmnigentError(
                f"invalid model_override: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc

    # Persisted effort reaches native CLIs as a ``--effort`` argv element at
    # terminal launch (and SDK harnesses via the spawn env). Validate against
    # the shared vocabulary before any row persists it; provider-specific
    # support is enforced downstream at launch, mirroring the multipart
    # metadata create path.
    validated_effort: str | None = None
    if reasoning_effort is not None:
        try:
            validated_effort = validate_effort(
                reasoning_effort,
                "session metadata",
                EFFORT_VALUES,
            )
        except ValueError as exc:
            raise OmnigentError(
                f"invalid reasoning_effort: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
    return validated_model, validated_effort


def require_user_agent_visible(agent: Any, user_id: str | None) -> None:
    """404 a user agent no session uses (an install, or one whose sessions were
    deleted) for anyone but its owner.

    Mirrors the ``GET /v1/agents?scope=user`` owner filter, so an agent id
    guessed or copied from another user cannot be bound either; an unowned one
    binds for no one. Server agents pass through, and so do agents a session
    uses: those are authorized against that session instead.
    """
    # Single-user schedules store the local owner as None; installs stamp "local".
    if user_id is None and local_single_user_enabled():
        user_id = RESERVED_USER_LOCAL
    if not agent.operator_authored and agent.session_id is None and agent.created_by != user_id:
        raise OmnigentError(f"Agent not found: {agent.id!r}", code=ErrorCode.NOT_FOUND)


async def validate_session_agent(
    *,
    user_id: str | None,
    agent_id: str,
    agent_store: AgentStore,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
) -> Any:
    """Load a bindable agent and authorize session-scoped agent access."""
    agent = await asyncio.to_thread(agent_store.get, agent_id)
    if agent is None:
        raise OmnigentError(
            f"Agent not found: {agent_id!r}",
            code=ErrorCode.NOT_FOUND,
        )
    require_user_agent_visible(agent, user_id)

    # Binding a session-scoped agent into a new session shares its mutable agent
    # row, so the caller needs EDIT on the owning session. READ would let a
    # read-only collaborator run, and then change, another user's private agent.
    if agent.session_id is not None:
        # Single-user servers persist the local owner as NULL (scheduled tasks
        # store user_id=None), but session grants are keyed by the "local"
        # sentinel — the same identity POST /v1/sessions checks. Resolve None to
        # it here so a session-scoped agent authorizes, instead of tripping the
        # require_access unauthenticated guard. Multi-user servers leave None as
        # None, which still correctly 401s.
        access_user = user_id
        if access_user is None and local_single_user_enabled():
            access_user = RESERVED_USER_LOCAL
        if agent.created_by is not None and agent.created_by == access_user:
            return agent  # Its owner can always use it.
        try:
            await require_access(
                access_user,
                agent.session_id,
                LEVEL_EDIT,
                permission_store,
                conversation_store,
            )
        except OmnigentError as denied:
            if denied.code not in (ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND):
                raise
            # Forks of the owner's sessions share the row, so the lookup above
            # may pick one of several roots; EDIT on any of them is enough.
            if not await _can_edit_another_root(
                agent, access_user, permission_store, conversation_store
            ):
                raise
    return agent


# ponytail: checks the first 50 roots using the agent; a caller who can edit only a
# later one is refused (forking that session still works).
_SHARED_AGENT_ROOT_SCAN = 50


async def _can_edit_another_root(
    agent: Any,
    user_id: str | None,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
) -> bool:
    """Whether *user_id* has EDIT on a session other than ``agent.session_id`` using it."""
    roots = await asyncio.to_thread(
        conversation_store.list_session_roots_for_agent, agent.id, _SHARED_AGENT_ROOT_SCAN
    )
    for root in roots:
        if root == agent.session_id:
            continue
        try:
            await require_access(user_id, root, LEVEL_EDIT, permission_store, conversation_store)
        except OmnigentError:
            continue
        return True
    return False


def _require_absolute_host_workspace(workspace: str | None) -> str:
    """
    Enforce the shape checks shared by every host-workspace validation.

    :param workspace: Caller-supplied workspace, or ``None``.
    :returns: The workspace, guaranteed present and absolute.
    :raises OmnigentError: ``INVALID_INPUT`` when the workspace is
        missing or not an absolute path.
    """
    if workspace is None:
        raise OmnigentError(
            "workspace required when host_id is set",
            code=ErrorCode.INVALID_INPUT,
        )
    from omnigent.server.routes._workspace_validation import _is_windows_absolute_path

    if not workspace.startswith("/") and not _is_windows_absolute_path(workspace):
        raise OmnigentError(
            "workspace must be an absolute path starting with /",
            code=ErrorCode.INVALID_INPUT,
        )
    return workspace


def _project_uses_managed_runtime(config: Mapping[str, Any]) -> bool:
    """Whether a project provisions its workspace instead of naming a connected host."""
    return config.get("host_type") == "managed" or config.get("host_id") == SANDBOX_HOST_CHOICE


def factory_project_runtime_target(config: Mapping[str, Any]) -> tuple[Any, Any, Any]:
    """Return the fields that choose a Factory project's runtime target."""
    return (config.get("host_type"), config.get("host_id"), config.get("workspace"))


async def validate_factory_project_runtime_config(
    config: Mapping[str, Any],
    *,
    user_id: str | None,
    host_store: Any | None,
) -> str | None:
    """Validate the saved runtime target for a Factory project.

    Managed projects provision their own workspace. Connected-host projects
    require one owned host and one absolute directory path. Runtime-unchanged settings
    edits skip this helper at the route boundary; launch still verifies the live path.

    :returns: The canonical connected-host workspace, or ``None`` for managed projects.
    """
    if _project_uses_managed_runtime(config):
        return None

    host_id = config.get("host_id")
    workspace = config.get("workspace")
    if not isinstance(host_id, str) or not host_id.strip():
        raise OmnigentError(
            "Factory projects need a host and a working directory on it",
            code=ErrorCode.INVALID_INPUT,
        )
    if not isinstance(workspace, str) or not workspace.strip():
        raise OmnigentError(
            "Choose a working directory on the selected host",
            code=ErrorCode.INVALID_INPUT,
        )

    workspace = _require_absolute_host_workspace(workspace)
    if host_store is not None:
        from omnigent.server.routes._host_launch import resolve_host_owner

        await asyncio.to_thread(
            resolve_host_owner,
            user_id=user_id,
            host_id=host_id,
            host_store=host_store,
        )
    return workspace


async def _authorize_host_for_workspace(
    *,
    user_id: str | None,
    host_id: str,
    host_store: Any | None,
    host_registry: Any,
    host: Any | None = None,
) -> str | None:
    """
    Authorize host ownership and classify a wrong-replica landing.

    Ownership runs FIRST — before any agent-spec load or the
    ``host.stat`` round-trip the caller performs next. A non-owner must
    be rejected (403/404 via the shared ``require_host_owner``) before
    we touch the host or even read the agent bundle (cross-user host
    probe).

    :param user_id: Authenticated caller, or ``None`` when auth is off.
    :param host_id: Target host id.
    :param host_store: Persistent host registrations; ``None`` skips
        the ownership check (minimal test wirings).
    :param host_registry: Live host tunnels on this replica.
    :param host: The host's row, if the caller read it this request.
    :returns: The host's display name for error messages, or ``None``.
    :raises WrongReplicaError: When the host is live but its tunnel is on
        another replica.
    """
    from omnigent.server.routes._host_launch import require_host_owner

    if host_store is None:
        return None
    if host is None:
        host = await asyncio.to_thread(host_store.get_host, host_id)
    host = require_host_owner(host, user_id=user_id)
    # Wrong-replica classification, same as the /v1/hosts/* endpoints and
    # RunnerRouter: validate_workspace does a local host_registry miss
    # → "host is offline" (invalid_input), which the client can't recover
    # from. If the host is live per the store but its tunnel isn't on this
    # replica, the create landed on the wrong replica — surface WRONG_REPLICA
    # naming the slice key that re-addresses it. A genuinely offline host
    # falls through to the invalid_input case. Both are 400; the distinct
    # code, not the status, is what tells the client to re-address rather
    # than give up. Safe to raise here: workspace validation runs BEFORE
    # create_conversation, so no orphan row is left.
    if host_registry is not None and host_registry.get(host_id) is None and host_is_live(host):
        raise WrongReplicaError(
            f"host {host.name or host_id!r} is on another replica", host_id=host_id
        )
    return host.name


async def _canonical_workspace_or_invalid_input(
    *,
    host_registry: Any,
    host_id: str,
    workspace: str,
    spec_cwd: str | None,
    host_name: str | None,
) -> str:
    """Run the seven-step validation, mapping failures to ``INVALID_INPUT``."""
    from omnigent.server.routes._workspace_validation import (
        WorkspaceValidationError,
        validate_workspace,
    )

    try:
        return await validate_workspace(
            host_registry=host_registry,
            host_id=host_id,
            workspace=workspace,
            spec_cwd=spec_cwd,
            host_name_for_errors=host_name,
        )
    except WorkspaceValidationError as exc:
        raise OmnigentError(
            exc.message,
            code=ErrorCode.INVALID_INPUT,
        ) from exc


async def validate_existing_host_workspace(
    *,
    user_id: str | None,
    host_id: str,
    workspace: str | None,
    agent: Any,
    agent_cache: AgentCache | None,
    host_store: Any | None,
    host_registry: Any | None,
    host: Any | None = None,
) -> str:
    """Validate a connected-host workspace against the agent's os_env boundary. *host* is
    the host's row, if the caller read it this request."""
    workspace = _require_absolute_host_workspace(workspace)
    if agent_cache is None:
        # Should never happen in production — the route factory always wires
        # an agent cache. Fail loud rather than silently skipping validation,
        # which would let bad workspaces through.
        raise OmnigentError(
            "workspace validation requires an agent cache",
            code=ErrorCode.INTERNAL_ERROR,
        )
    if host_registry is None:
        raise OmnigentError(
            "host registry is not configured on this server",
            code=ErrorCode.INTERNAL_ERROR,
        )

    host_name = await _authorize_host_for_workspace(
        user_id=user_id,
        host_id=host_id,
        host_store=host_store,
        host_registry=host_registry,
        host=host,
    )

    # Read the agent's os_env.cwd — None when the spec has no os_env block
    # (headless agents). Headless agents have no filesystem access at all but
    # still get launched on hosts for sessions that don't need it; treat their
    # cwd as relative-equivalent so the boundary is unrestricted.
    spec_cwd: str | None = None
    if agent.bundle_location is not None:
        try:
            loaded = await asyncio.to_thread(
                agent_cache.load,
                agent.id,
                agent.bundle_location,
                expand_env=agent.operator_authored,
            )
            os_env = getattr(loaded.spec, "os_env", None)
            spec_cwd = getattr(os_env, "cwd", None) if os_env is not None else None
        except Exception as exc:
            _logger.exception("Failed to load agent spec for workspace validation")
            raise OmnigentError(
                f"failed to load agent spec: {exc}",
                code=ErrorCode.INTERNAL_ERROR,
            ) from exc

    return await _canonical_workspace_or_invalid_input(
        host_registry=host_registry,
        host_id=host_id,
        workspace=workspace,
        spec_cwd=spec_cwd,
        host_name=host_name,
    )


async def validate_uploaded_bundle_host_workspace(
    *,
    request: Any,
    user_id: str | None,
    host_id: str,
    workspace: str | None,
    spec_cwd: str | None,
    host_store: Any | None,
    host_registry: Any | None,
) -> str:
    """
    Validate a connected-host workspace for a bundle-upload create.

    The multipart ``POST /v1/sessions`` form carries the agent spec in
    the request itself, so — unlike
    :func:`validate_existing_host_workspace` — there is no registered
    agent row or cache entry to load the boundary from; the caller
    passes the freshly parsed spec's ``os_env.cwd`` directly. Shares
    every other check (shape, ownership-before-host-contact,
    wrong-replica classification, the seven-step host validation) so
    the two create forms cannot drift.

    :param request: Originating request for the optional host check.
    :param user_id: Authenticated caller, or ``None`` when auth is off.
    :param host_id: Caller-supplied external host id.
    :param workspace: Caller-supplied absolute path on the host.
    :param spec_cwd: ``os_env.cwd`` from the uploaded bundle's spec,
        or ``None`` when the spec has no os_env block.
    :param host_store: Persistent host registrations.
    :param host_registry: Live host tunnels on this replica.
    :returns: The canonical workspace path to persist on the session
        row.
    :raises OmnigentError: On any validation failure; ``INTERNAL_ERROR``
        when the server has no host registry.
    """
    workspace = _require_absolute_host_workspace(workspace)
    if host_registry is None:
        raise OmnigentError(
            "host registry is not configured on this server",
            code=ErrorCode.INTERNAL_ERROR,
        )
    host_name = await _authorize_host_for_workspace(
        user_id=user_id,
        host_id=host_id,
        host_store=host_store,
        host_registry=host_registry,
    )
    from omnigent.server.routes._request_host_check import check_request_host

    await check_request_host(request, user_id, host_id)
    return await _canonical_workspace_or_invalid_input(
        host_registry=host_registry,
        host_id=host_id,
        workspace=workspace,
        spec_cwd=spec_cwd,
        host_name=host_name,
    )
