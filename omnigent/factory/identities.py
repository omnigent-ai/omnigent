"""A project's identities as Factory acts on them, and who may do what (§7.2).

Anyone who can read the board lists identities. A Manager creates them and edits
their names, project-specific instructions and the run and placement overrides.
Only the owner changes the overrides that choose what runs with their credentials.
Only the owner, and agents on the owner's account, see those overrides and an
identity's agent; everyone else sees only which of them are set.
A Manager in person edits protected identities (the Lead, and the chosen router
and reviewers), deletes, retires and restores identities, and chooses the router
and reviewers.
An agent acts at its own principal's level and never sets owner-only overrides.
The current router may edit protected identities' names and instructions; other
agents may edit only unprotected identities, whoever created them.

Each function takes a caller that has passed the Factory gate, and re-checks the
level it needs, so routes and tools share one set of rules.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from fastapi import HTTPException, Request
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlProjectIdentity, current_workspace_id
from omnigent.db.envelope_rows import get_envelope_row
from omnigent.db.utils import now_epoch
from omnigent.entities import Agent, Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import LEVEL_NAMES, FactoryCaller, agent_caller, not_found
from omnigent.factory.agent_rules import (
    find_agent,
    require_spec_keeps_approval,
    usable_by_identities,
)
from omnigent.factory.identity_store import (
    IDENTITY_PAGE_MAX,
    LEAD_IDENTITY_UUID,
    OWNER_ONLY_OVERRIDE_KEYS,
    REVIEWER_CHOICE_OPEN_SETTING,
    REVIEWER_SETTING,
    ROUTER_SETTING,
    UNCHANGED_AGENT,
    ProjectIdentity,
    api_identity_id,
    effective_router,
    identity_agent_input,
    identity_key,
    retired_identities,
    reviewer_identities,
    reviewer_settings,
)
from omnigent.factory.project_settings import factory_enabled, factory_settings, validate_reviewers
from omnigent.factory.role_agents import (
    PreparedAgent,
    effective_native_copy,
    minted_role_agent_id,
    native_role_copy_source,
    prepare_role_agent,
    role_agent_id,
    split_agent_reference,
)
from omnigent.factory.role_launch import (
    ROLE_FRESH_UNSET,
    MissingRolePermissionDefault,
    UnsupportedRolePermissionMode,
    is_top_level_role_session,
    role_chosen_permission_mode,
    role_create_permission_args,
    role_permission_harness,
    role_saved_permission_mode,
)
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.session_overlay import (
    SANDBOX_HOST_CHOICE,
    uses_sandbox_placement,
    with_project_defaults,
)
from omnigent.factory.ticket_store import parse_id
from omnigent.native.permission_modes import (
    APPROVAL_SKIPPING_PERMISSION_MODES,
    PERMISSION_LAUNCH_ARGS,
)
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.server.launch_resolver import (
    AUTO_HARNESS_SENTINEL,
    _spec_harness,
    _spec_routes_its_own_harness,
    canonical_harness_override,
    require_harness_override_executor,
    resolve_launch_harness,
)
from omnigent.spec import AgentSpec
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.host_store import Host

_logger = logging.getLogger(__name__)


def _identity_not_found() -> OmnigentError:
    return OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)


class _RoleAgents:
    """One request's agent rows, including misses and host-specific default choices."""

    def __init__(
        self,
        factory: FactoryRuntime,
        project: Project,
        request: Request | None,
        *,
        router_session: Conversation | None = None,
    ):
        self.factory = factory
        self.project = project
        self.host_store = getattr(request.app.state, "host_store", None) if request else None
        self.hosts: dict[str, Host] | None = None
        self.request = request
        self.router_session = router_session
        self.agents: dict[str, Agent | None] = {}
        self.by_name: dict[str, Agent | None] = {}
        self.defaults: dict[str | None, Agent | None] = {}
        self.specs: dict[str, AgentSpec | None] = {}

    def prefetch(self, identities: Sequence[ProjectIdentity]) -> None:
        """Load the page's launch choices together, including misses."""
        store = self.factory.agent_store
        if not identities or store is None:
            return
        references = {
            identity.id: split_agent_reference(self.project, identity.id, identity.agent_id)
            for identity in identities
        }
        requested = {agent_id for pair in references.values() for agent_id in pair if agent_id}
        project_agent = self.project.config.get("agent_id")
        if isinstance(project_agent, str):
            requested.add(project_agent)
        canonical = {key: parse_id(key) for key in requested}
        agent_ids = {agent_id for agent_id in canonical.values() if agent_id}
        agents = store.get_many(list(agent_ids), include_project=True)
        for key, agent_id in canonical.items():
            self.agents[agent_id or key] = agents.get(agent_id) if agent_id else None
        for agent in agents.values():
            if agent.operator_authored:
                self.by_name[agent.name] = agent

        # Only roles without a role or project agent need the host's default.
        if not project_agent and self.host_store is not None:
            host_ids: set[str] = set()
            for identity in identities:
                if references[identity.id][0]:
                    continue
                host_id = self._launch_settings(identity.session_overrides).get("host_id")
                if isinstance(host_id, str) and (parsed := parse_id(host_id)):
                    host_ids.add(parsed)
            self.hosts = self.host_store.get_hosts(host_ids)

    def _launch_settings(self, overrides: Mapping[str, Any]) -> dict[str, Any]:
        managed = uses_sandbox_placement(overrides, self.project.config)
        settings = with_project_defaults(overrides, self.project.config, managed=managed)
        if managed or overrides.get("host_id") == SANDBOX_HOST_CHOICE:
            settings["host_id"] = SANDBOX_HOST_CHOICE
        return settings

    def get(self, agent_id: str) -> Agent | None:
        agent_id = parse_id(agent_id) or agent_id
        if agent_id not in self.agents:
            agent = find_agent(self.factory, agent_id)
            self.agents[agent_id] = agent
            if agent and agent.operator_authored:
                self.by_name[agent.name] = agent
        return self.agents[agent_id]

    def resolve(
        self,
        agent_id: str | None,
        settings: Mapping[str, Any],
        role_copy: tuple[str, str] | None = None,
    ) -> Agent | None:
        """The agent a session with these settings runs, as Start resolves it.

        *role_copy* is the role's identity id and its stored automatic copy, which
        :func:`effective_native_copy` judges against the host's native default.
        """
        if agent_id:
            agent = self.get(agent_id)
            if agent and usable_by_identities(agent, self.project):
                return agent
        project_agent = self.project.config.get("agent_id")
        if project_agent:
            if not isinstance(project_agent, str):
                return None
            agent = self.get(project_agent)
            return agent if agent and usable_by_identities(agent, self.project) else None
        if agent_id:
            # A deleted assignment requires an explicit replacement.
            return None
        host_default = self._host_default(settings)
        if role_copy is None:
            return host_default
        identity_id, copy_id = role_copy
        return effective_native_copy(
            self.project, identity_id, copy_id, host_default, self.get(copy_id)
        )

    def _host_default(self, settings: Mapping[str, Any]) -> Agent | None:
        """The native default the settings' host resolves, or ``None``."""
        from omnigent.factory.identity_sessions import default_project_agent

        host_id = settings.get("host_id")
        if host_id is not None and not isinstance(host_id, str):
            return None
        if host_id not in self.defaults:
            host = None
            if self.host_store is not None and host_id and host_id != SANDBOX_HOST_CHOICE:
                from omnigent.server.routes._host_launch import require_host_owner

                try:
                    host = require_host_owner(
                        self.hosts.get(parse_id(host_id) or "")
                        if self.hosts is not None
                        else self.host_store.get_host(host_id),
                        user_id=self.project.user_id,
                    )
                except HTTPException:
                    self.defaults[host_id] = None
                    return None
            agent, _ = default_project_agent(
                self.request,
                self.factory,
                host_id,
                project=self.project,
                configured_harnesses=host.configured_harnesses if host else None,
                by_name=self.by_name,
                router_session=self.router_session,
            )
            self.defaults[host_id] = agent
            if agent:
                self.agents[agent.id] = agent
        return self.defaults[host_id]

    def project_harness(self, *, memory_only: bool = True) -> str | None:
        """Resolve the named project agent without loading a cold spec on reads."""
        saved = self.project.config.get("harness")
        if isinstance(saved, str) and saved:
            return saved
        configured = self.project.config.get("agent_id")
        if not isinstance(configured, str):
            return None
        agent = self.get(configured)
        if agent is None or not usable_by_identities(agent, self.project):
            return None
        try:
            spec = self.spec(agent, memory_only=memory_only, quiet=True)
        except OmnigentError:
            return None
        return resolve_launch_harness(agent, None, spec)

    def spec(
        self, agent: Agent, *, memory_only: bool = False, quiet: bool = False
    ) -> AgentSpec | None:
        failure_key = (current_workspace_id(), agent.id)
        revision = (agent.version, agent.bundle_location)
        failures = self.factory.identity_spec_failures
        if agent.id not in self.specs:
            cache = self.factory.agent_cache
            spec = None
            if cache is not None:
                try:
                    spec = (
                        cache.peek_spec(agent.id, agent.bundle_location)
                        if memory_only
                        else cache.load_spec(
                            agent.id, agent.bundle_location, expand_env=agent.operator_authored
                        )
                    )
                    if spec is not None:
                        failures.pop(failure_key, None)
                except Exception:
                    failures[failure_key] = revision
                    if quiet:
                        _logger.warning("agent %r spec failed to load", agent.id)
                    else:
                        _logger.exception("agent %r spec failed to load", agent.id)
            if spec is not None or (not memory_only and cache is not None):
                self.specs[agent.id] = spec
        spec = self.specs.get(agent.id)
        if spec is None:
            if memory_only and failures.get(failure_key) != revision:
                return None
            raise OmnigentError(
                "This role's agent can't be read right now, so its permission mode can't be "
                "checked. Leave it inherited or try again later.",
                code=ErrorCode.INVALID_INPUT,
            )
        return spec

    def validate(
        self,
        name: str,
        agent_id: object,
        overrides: Mapping[str, Any] | None,
        current: ProjectIdentity | None = None,
    ) -> None:
        """Check changed launch choices while allowing an unreadable role to be reset."""
        current_reference = (
            split_agent_reference(self.project, current.id, current.agent_id)
            if current
            else (None, None)
        )
        if isinstance(agent_id, str) and (current is None or agent_id != current.agent_id):
            agent = self.get(agent_id)
            if agent is None or not usable_by_identities(agent, self.project):
                raise OmnigentError(
                    "An identity can run one of your agents, one of this project's "
                    "or a server agent",
                    code=ErrorCode.INVALID_INPUT,
                )
            spec = self.spec(agent)
            assert spec is not None
            require_spec_keeps_approval(spec, name)
        previous = current.session_overrides if current else {}
        proposed = overrides if overrides is not None else previous
        mode = proposed.get("permission_mode")
        if mode is None and "harness" not in proposed:
            return
        if mode is not None and (
            not isinstance(mode, str) or mode in APPROVAL_SKIPPING_PERMISSION_MODES
        ):
            return
        if current is None:
            selected = (agent_id if isinstance(agent_id, str) else None, None)
        else:
            stored = current.agent_id if agent_id is UNCHANGED_AGENT else agent_id
            selected = split_agent_reference(
                self.project, current.id, stored if isinstance(stored, str) else None
            )
        if (
            current
            and selected == current_reference
            and previous.get("harness") == proposed.get("harness")
            and previous.get("host_id") == proposed.get("host_id")
            and (mode is None or mode == previous.get("permission_mode"))
        ):
            if mode is None:
                return
            # Pinning a model or disabling Smart Routing can make the harness concrete.
            before = self._launch_settings(previous)
            after = self._launch_settings(proposed)
            if all(before.get(key) == after.get(key) for key in ("model", "cost_control")):
                return
        role_copy = (current.id, selected[1]) if current and selected[1] else None
        harness, _ = self.launch(
            selected[0],
            proposed,
            name,
            role_copy=role_copy,
            has_own_agent=bool(selected[0])
            and not (
                current
                and selected[0] == current.agent_id
                and agent_is_role_copy(self.project, current)
            ),
        )
        if mode is not None and harness is not None:
            role_create_permission_args(harness, mode)

    def launch(
        self,
        agent_id: str | None,
        overrides: Mapping[str, Any],
        name: str,
        *,
        memory_only: bool = False,
        role_copy: tuple[str, str] | None = None,
        has_own_agent: bool | None = None,
    ) -> tuple[str | None, AgentSpec | None]:
        settings = self._launch_settings(overrides)
        agent = self.resolve(agent_id, settings, role_copy)
        if agent is None:
            raise OmnigentError(
                "Choose an agent for this role before setting its permission mode, "
                "or leave it inherited.",
                code=ErrorCode.INVALID_INPUT,
            )
        spec = self.spec(agent, memory_only=memory_only)
        if has_own_agent is None:
            has_own_agent = agent_id is not None and role_copy is None
        if agent_id is not None and agent.id != parse_id(agent_id):
            has_own_agent = False
        settings = with_project_defaults(
            overrides,
            self.project.config,
            managed=uses_sandbox_placement(overrides, self.project.config),
            has_own_agent=has_own_agent,
            agent_harness=resolve_launch_harness(agent, None, spec),
            project_agent_harness=self.project_harness(),
        )
        override = settings.get("harness")
        if _spec_routes_its_own_harness(
            spec,
            cost_control_mode_override=settings.get("cost_control"),
            harness_override=override,
            model_override=settings.get("model"),
        ):
            override = AUTO_HARNESS_SENTINEL
        if override is not None:
            if not isinstance(override, str):
                raise OmnigentError(
                    "A role's harness must be a string", code=ErrorCode.INVALID_INPUT
                )
            if override != AUTO_HARNESS_SENTINEL:
                override = canonical_harness_override(override)
            if spec is not None:
                require_harness_override_executor(
                    agent, spec, auto=override == AUTO_HARNESS_SENTINEL
                )
        # Smart Routing chooses a concrete permission vocabulary only at Start.
        harness = (
            None
            if override == AUTO_HARNESS_SENTINEL
            else resolve_launch_harness(agent, override, spec)
        )
        if spec is not None:
            require_spec_keeps_approval(spec, name, harness_override=harness)
        return harness, spec

    def permission_agent(self, identity: ProjectIdentity) -> Agent | None:
        """Resolve the row that decides whether the role inherits project permissions."""
        explicit, automatic = split_agent_reference(self.project, identity.id, identity.agent_id)
        return self.resolve(
            explicit or automatic, self._launch_settings(identity.session_overrides)
        )

    def session_permission_spec(
        self,
        identity: ProjectIdentity,
        conversation: Conversation,
        *,
        memory_only: bool = True,
    ) -> tuple[AgentSpec | None, bool, Agent | None]:
        """Reuse agent rows and read the cached spec, loading its bundle only when requested."""
        explicit, automatic = split_agent_reference(self.project, identity.id, identity.agent_id)
        candidates = (
            explicit or automatic,
            self.project.config.get("agent_id"),
            conversation.agent_id,
        )
        agent_ids = {
            parsed for key in candidates if isinstance(key, str) and (parsed := parse_id(key))
        }
        if not agent_ids:
            return None, True, None
        store, cache = self.factory.agent_store, self.factory.agent_cache
        if store is None or cache is None:
            return None, False, None
        unresolved = agent_ids - self.agents.keys()
        if unresolved:
            loaded = store.get_many(list(unresolved), include_project=True)
            self.agents.update({key: loaded.get(key) for key in unresolved})
        settings = self._launch_settings(identity.session_overrides)
        if explicit is None and automatic is None and not self.project.config.get("agent_id"):
            # This session already selected its host default; do not look it up again at init.
            session_agent_id = parse_id(conversation.agent_id or "")
            self.defaults[settings.get("host_id")] = self.agents.get(session_agent_id or "")
        agent = None
        try:
            agent = self.permission_agent(identity)
            _, spec = self.launch(
                explicit or automatic,
                identity.session_overrides,
                identity.name,
                memory_only=memory_only,
                has_own_agent=identity.agent_id is not None
                and not agent_is_role_copy(self.project, identity),
            )
        except OmnigentError:
            return None, False, agent
        return spec, spec is not None, agent

    def permission_view(self, identity: ProjectIdentity, *, owner: bool) -> dict[str, Any]:
        """Keep the saved choice visible even when the next start cannot be resolved."""
        saved = identity.session_overrides.get("permission_mode")
        view: dict[str, Any] = {
            "saved_permission_mode": saved if isinstance(saved, str) else None,
            "effective_harness": None,
            "effective_permission_mode": None,
            "available_permission_modes": [],
        }
        unknown = view.copy()
        try:
            explicit, automatic = split_agent_reference(
                self.project, identity.id, identity.agent_id
            )
            role_copy = (identity.id, automatic) if automatic else None
            agent = self.resolve(
                explicit, self._launch_settings(identity.session_overrides), role_copy
            )
            settings = identity_launch_settings(
                self.project,
                replace(
                    identity,
                    session_overrides={
                        key: value
                        for key, value in identity.session_overrides.items()
                        if key != "permission_mode"
                    },
                ),
                agent=agent,
            )
            harness, spec = self.launch(
                explicit,
                identity.session_overrides,
                identity.name,
                # An automatic copy's harness is its bundle's, which a name cannot tell after an
                # edit, so its spec is loaded when it is not in memory.
                memory_only=automatic is None,
                role_copy=role_copy,
                has_own_agent=identity.agent_id is not None
                and not agent_is_role_copy(self.project, identity),
            )
            # A pending route or unverified executor has no permission vocabulary yet.
            if (spec is None and settings.get("harness") is not None) or (
                spec is not None and harness is None
            ):
                return unknown
            view["effective_harness"] = harness
            modes = PERMISSION_LAUNCH_ARGS.get(harness or "", {})
            if spec is None and harness is None:
                modes = {
                    mode: args
                    for choices in PERMISSION_LAUNCH_ARGS.values()
                    for mode, args in choices.items()
                }
            view["available_permission_modes"] = [
                mode
                for mode, args in modes.items()
                if mode not in APPROVAL_SKIPPING_PERMISSION_MODES
                and (spec is None or args)
                and (spec is not None or owner)
            ]
            if spec is None:
                return view
            if not modes:
                mode = (
                    saved
                    or settings.get("permission_mode")
                    or (
                        spec.executor.config.get("permission_mode")
                        if _spec_harness(spec) == harness
                        else None
                    )
                )
                if isinstance(mode, str) and mode not in APPROVAL_SKIPPING_PERMISSION_MODES:
                    view["effective_permission_mode"] = mode
                return view
            try:
                view["effective_permission_mode"] = role_saved_permission_mode(
                    harness or "",
                    saved,
                    identity_permission_modes(self.project, identity, agent=agent, spec=spec)[1],
                    spec=spec,
                )
            except (MissingRolePermissionDefault, UnsupportedRolePermissionMode):
                return view
        except OmnigentError as exc:
            _logger.info("Could not resolve permission display for role %s: %s", identity.id, exc)
            return unknown
        except Exception:
            _logger.exception("Could not resolve permission display for role %s", identity.id)
            return unknown
        return view


def _require_level(
    caller: FactoryCaller, level: int, action: str, *, human_only: bool = False
) -> None:
    if caller.level < level:
        raise OmnigentError(
            f"{action} needs {LEVEL_NAMES[level]} access to the project",
            code=ErrorCode.FORBIDDEN,
        )

    if human_only and (
        caller.source_session_id is not None
        or caller.level_cap is not None
        or (caller.user_id is None and caller.project.user_id is not None)
    ):
        raise OmnigentError(f"{action} needs a Manager acting in person", code=ErrorCode.FORBIDDEN)


def _owner_in_person(caller: FactoryCaller) -> bool:
    # The owner is the project's user, whatever level sharing gives anyone else.
    return caller.project.user_id == caller.user_id and caller.source_session_id is None


def _require_owner_in_person(caller: FactoryCaller, action: str) -> None:
    if not _owner_in_person(caller):
        raise OmnigentError(
            f"Only the project owner, in person, can {action}", code=ErrorCode.FORBIDDEN
        )


def router_identity(
    factory: FactoryRuntime, project: Project, oldest: list[ProjectIdentity] | None = None
) -> str | None:
    """The stored id of the identity that receives *project*'s routed events.

    :param oldest: The project's identities, oldest first, when the caller has read
        them all; otherwise one page is read, which the count cap makes complete.
    """
    if oldest is None:
        oldest = factory.identities.list_identities(project.id, limit=IDENTITY_PAGE_MAX).items
    return effective_router(factory_settings(project.config), [item.id for item in oldest])


def agent_is_role_copy(project: Project, identity: ProjectIdentity) -> bool:
    """Whether the identity's agent is the one its role was given: a copy of
    the default the project names NOW, or an automatic copy of a native default.

    An automatic native copy inherits: the role's next start gives it a copy of
    whatever default the project names, or runs the host's native default when none
    is named, so it reads as the project's default either way. The comparisons are
    pure derivations from the role — no agent read at all — so nothing else can
    collide with them: a chosen agent, a fork, another role's copy never carries
    these ids. A role still on its copy of a default the project has since replaced
    reads as a choice too, which is what it runs.
    """
    if identity.agent_id is None:
        return False
    if native_role_copy_source(project, identity.id, identity.agent_id) is not None:
        return True
    configured = project.config.get("agent_id")
    if not isinstance(configured, str):
        return False
    configured = parse_id(configured)
    if configured is None:
        return False
    return identity.agent_id == role_agent_id(
        current_workspace_id(), project.id, identity.id, configured
    )


def identity_permission_modes(
    project: Project,
    identity: ProjectIdentity,
    *,
    agent: Agent | None = None,
    spec: AgentSpec | None = None,
) -> tuple[str | None, str | None]:
    """Keep role and project choices separate, using a known selected agent when available."""
    project_settings = identity_launch_settings(
        project,
        replace(
            identity,
            session_overrides={
                key: value
                for key, value in identity.session_overrides.items()
                if key != "permission_mode"
            },
        ),
        agent=agent,
        spec=spec,
    )
    return identity.session_overrides.get("permission_mode"), project_settings.get(
        "permission_mode"
    )


def role_fresh_permission_mode(
    factory: FactoryRuntime | None, conversation: Conversation
) -> str | None:
    """Read this role's choices, returning ROLE_FRESH_UNSET when neither tier decides.

    Read agent rows only for a stored assignment; never load a bundle. None means unavailable.
    """
    if (
        factory is None
        or not is_top_level_role_session(conversation)
        or conversation.project_id is None
    ):
        return None
    try:
        if not factory.may_be_enabled():
            return None
        project = factory.project(conversation.project_id, refresh_gate=False)
        identity = factory.identities.get_identity(
            conversation.project_id, conversation.labels[PROJECT_IDENTITY_LABEL_KEY]
        )
        if (
            project is None
            or identity is None
            or not factory.enabled_for(project.user_id)
            or not factory_enabled(project.config)
        ):
            _logger.info("Role permission settings are unavailable for %s", conversation.id)
            return None
        agent = None
        if identity.agent_id is not None:
            if factory.agent_store is None:
                return None
            agents = _RoleAgents(factory, project, None)
            agents.prefetch([identity])
            agent = agents.permission_agent(identity)
        role_mode, project_mode = identity_permission_modes(project, identity, agent=agent)
        if (
            role_chosen_permission_mode(
                role_permission_harness(conversation) or "", role_mode, project_mode
            )
            is None
        ):
            return ROLE_FRESH_UNSET
        return role_saved_permission_mode(
            role_permission_harness(conversation) or "", role_mode, project_mode
        )
    except Exception as exc:
        _logger.info(
            "Could not resolve fresh permission mode for %s: %s",
            conversation.id,
            exc,
            exc_info=True,
        )
        return None


def identity_launch_settings(
    project: Project,
    identity: ProjectIdentity,
    *,
    managed: bool = False,
    agent: Agent | None = None,
    spec: AgentSpec | None = None,
    project_agent_harness: str | None = None,
    request_fields: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge stored settings for both the permission display and session creation."""
    return with_project_defaults(
        identity.session_overrides,
        project.config,
        managed=managed,
        has_own_agent=identity.agent_id is not None
        and not agent_is_role_copy(project, identity)
        and (agent is None or agent.id == parse_id(identity.agent_id)),
        agent_harness=resolve_launch_harness(agent, None, spec) if agent is not None else None,
        project_agent_harness=project_agent_harness,
        request_fields=request_fields,
    )


def identity_view(
    identity: ProjectIdentity,
    settings: Mapping[str, Any],
    router_id: str | None,
    *,
    owner: bool,
) -> dict[str, Any]:
    """An identity as the API shows it; ``instructions`` are its project-specific ones.

    A retired identity offers no active session, though one still running isn't stopped.

    :param owner: Whether the caller is the project's owner, in person or through one
        of the owner's agents. Everyone else gets no owner-only overrides and no agent
        reference, at the top level or inside ``session_overrides``. ``owner_set`` still
        names the protected keys that are set, so the board can show that the owner set
        them.
    """
    retired = retired_identities(settings).get(identity.id)
    owner_set = set(identity.session_overrides) & OWNER_ONLY_OVERRIDE_KEYS
    if identity.agent_id is not None:
        owner_set.add("agent_id")
    return {
        "object": "project.identity",
        "id": api_identity_id(identity.id),
        "project_id": identity.project_id,
        "name": identity.name,
        "is_lead": identity.is_lead,
        "instructions": identity.instructions,
        "session_overrides": {
            key: value
            for key, value in identity.session_overrides.items()
            if owner or key not in OWNER_ONLY_OVERRIDE_KEYS | {"agent_id"}
        },
        "owner_set": sorted(owner_set),
        **({"agent_id": identity.agent_id} if owner else {}),
        "active_session_id": None if retired else identity.active_session_id,
        "created_by_session_id": identity.created_by_session_id,
        "created_at": identity.created_at,
        "updated_at": identity.updated_at,
        "router": identity.id == router_id,
        "reviewer": identity.id in reviewer_identities(settings),
        "retired": retired,
    }


def _view(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    identity: ProjectIdentity,
    *,
    project: Project | None = None,
    agents: _RoleAgents,
) -> dict[str, Any]:
    project = project or caller.project
    return {
        **identity_view(
            identity,
            factory_settings(project.config),
            router_identity(factory, project),
            owner=caller.is_owner,
        ),
        "agent_is_role_copy": agent_is_role_copy(project, identity),
        **agents.permission_view(identity, owner=caller.is_owner),
    }


def list_identities(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    *,
    after: str | None,
    limit: int,
    launch_request: Request | None = None,
    sandbox_placements: dict[str, bool] | None = None,
    loaded_hosts: dict[str, Host] | None = None,
) -> dict[str, Any]:
    """One page of the project's identities, oldest first, and its router."""
    project = caller.project
    agents = _RoleAgents(factory, project, launch_request)
    page = factory.identities.list_identities(project.id, after=after, limit=limit)
    agents.prefetch(page.items)
    complete = after is None and page.next_cursor is None
    all_identities = (
        page.items if complete else factory.identities.list_identities(project.id).items
    )
    router_id = router_identity(factory, project, all_identities)
    settings = factory_settings(project.config)
    if sandbox_placements is not None:
        sandbox_placements.update(
            {
                api_identity_id(item.id): uses_sandbox_placement(
                    item.session_overrides, project.config
                )
                for item in page.items
            }
        )
    result = {
        "object": "list",
        "data": [
            {
                **identity_view(
                    item,
                    settings,
                    router_id,
                    owner=caller.is_owner,
                ),
                "agent_is_role_copy": agent_is_role_copy(project, item),
                **agents.permission_view(item, owner=caller.is_owner),
            }
            for item in page.items
        ],
        "next_cursor": page.next_cursor,
        "router_identity_id": api_identity_id(router_id) if router_id else None,
        **_reviewers_view(
            settings,
            "reviewer_identity_id",
            "reviewer_identity_ids",
            present=[item.id for item in all_identities],
        ),
    }
    if loaded_hosts is not None:
        loaded_hosts.update(agents.hosts or {})
    return result


def _reviewers_view(
    settings: Mapping[str, Any], first: str, every: str, *, present: Sequence[str] | None = None
) -> dict[str, Any]:
    """The project's reviewers as the API shows them: *first* holds the first one, or
    ``None``, as before a project could name several, and *every* holds them all."""
    reviewers = [
        api_identity_id(identity_id)
        for identity_id in reviewer_identities(settings, present=present)
    ]
    return {first: reviewers[0] if reviewers else None, every: reviewers}


def get_identity(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    identity_id: str,
    *,
    launch_request: Request | None = None,
) -> dict[str, Any]:
    identity = factory.identities.get_identity(caller.project.id, identity_id)
    if identity is None:
        raise _identity_not_found()
    return _view(
        factory, caller, identity, agents=_RoleAgents(factory, caller.project, launch_request)
    )


def _canonical_agent_choice(agent_id: object) -> object:
    """A supplied agent id in the spelling persistence stores, so every comparison sees one id.

    An id that does not parse is left as it is: the agent lookup then refuses it.
    """
    if isinstance(agent_id, str):
        return parse_id(agent_id) or agent_id
    return agent_id


def _refuse_automatic_copy(
    factory: FactoryRuntime,
    project: Project,
    agent_id: str,
    current_agent_id: str | None,
    identity_id: str | None,
) -> None:
    """Refuse an owner's explicit choice of an automatic native copy, a role's own or any
    other role's.

    Factory sets those copies itself: a role's start moves its copy with the host's
    default, so a choice of one would be overwritten, or mistaken for an inherited
    default. Keeping the role's current agent is no new choice and passes. The copies
    are recognized by derivation from the project's roles, so the bounded role list
    is read — a check on an explicit choice only, never on a start.

    :raises OmnigentError: ``INVALID_INPUT`` when *agent_id* is an automatic copy.
    """
    if agent_id == current_agent_id:
        return
    role_ids = [
        item.id
        for item in factory.identities.list_identities(project.id, limit=IDENTITY_PAGE_MAX).items
    ]
    if identity_id is not None and identity_id not in role_ids:
        role_ids.append(identity_id)
    if any(
        native_role_copy_source(project, role_id, agent_id) is not None for role_id in role_ids
    ):
        raise OmnigentError(
            "That agent is a role's automatic copy of a native default, which follows its "
            "role's host. Choose another agent, or Project default.",
            code=ErrorCode.INVALID_INPUT,
        )


def create_identity(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    *,
    name: str,
    instructions: str = "",
    session_overrides: Mapping[str, Any] | None = None,
    launch_request: Request | None = None,
    agent_id: object = UNCHANGED_AGENT,
) -> dict[str, Any]:
    """Add an identity (Manager or more); an agent's is marked as agent-created.

    A role no one gives an agent gets its own, a copy of the one it would run
    anyway; a chosen agent stays by reference (see :mod:`omnigent.factory.role_agents`).
    """
    _require_level(caller, LEVEL_MANAGE, "Adding an identity")
    factory.require_coordination(caller.source_session_id, "Adding identities")
    agent_id, session_overrides = identity_agent_input(agent_id, session_overrides)
    agent_id = _canonical_agent_choice(agent_id)
    agents = _RoleAgents(factory, caller.project, launch_request)
    if _owner_in_person(caller):
        agents.validate(name, agent_id, session_overrides)
        if isinstance(agent_id, str):
            _refuse_automatic_copy(factory, caller.project, agent_id, None, None)
    minted: PreparedAgent | None = None
    # The identity's id is drawn up front so the role's own agent — whose id
    # derives from it — can be prepared before the row exists.
    identity_id = uuid.uuid4().hex
    if not isinstance(agent_id, str):
        # The role's agent bundle is copied next; refuse the create first, by
        # every check the store makes, so no bundle is copied for a role the
        # store is sure to refuse. The store re-runs each check under its lock.
        factory.identities.check_identity_creation(
            caller.project.id,
            actor_user_id=caller.principal_id,
            name=name,
            instructions=instructions,
            session_overrides=session_overrides,
            created_by_session_id=caller.source_session_id,
            agent_id=agent_id,
            # The caller already holds this project; the precheck re-reads
            # nothing it can take from the snapshot. The create re-runs every
            # check under the project's lock.
            project=caller.project,
        )
        minted = prepare_role_agent(factory, caller.project, identity_id)
    identity = factory.identities.create_identity(
        caller.project.id,
        actor_user_id=caller.principal_id,
        name=name,
        instructions=instructions,
        session_overrides=session_overrides,
        created_by_session_id=caller.source_session_id,
        agent_id=agent_id,
        identity_id=identity_id,
        minted_agent=minted,
    )
    factory.queue_usage(
        "role.created",
        project_id=caller.project.id,
        user_id=None if caller.source_session_id else caller.user_id,
        session_id=caller.source_session_id,
        subject_id=identity.id,
    )
    return _view(factory, caller, identity, agents=agents)


def _own_copy_for_reset(factory: FactoryRuntime, project: Project, identity_id: str) -> str | None:
    """The role's own copy of the default the project names NOW, for a reset
    to "Project default".

    The copy is reused when it already exists and minted when it does not, by
    the one helper that resolves the current default, derives the role's id
    from it and stores the copy — so a default that changed gives the role a
    copy of the new one, never a retained copy of the old. ``None`` when the
    project names no copyable default, or the role does not exist: the reset
    then means plain inheritance, as it always did.
    """
    key = identity_key(identity_id)
    if key is None or factory.identities.get_identity(project.id, key) is None:
        # No role to reset; its update answers, not this.
        return None
    return minted_role_agent_id(factory, project, key)


def update_identity(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    identity_id: str,
    *,
    name: str | None = None,
    instructions: str | None = None,
    session_overrides: Mapping[str, Any] | None = None,
    launch_request: Request | None = None,
    agent_id: object = UNCHANGED_AGENT,
) -> dict[str, Any]:
    """Rename an identity or change its instructions or overrides (Manager or more;
    a person or current router for protected text, the owner for credential overrides).

    A rename keeps the identity's id, so whatever refers to it by id follows.
    """
    if caller.source_session_id is not None:
        caller = agent_caller(
            factory,
            caller.project,
            caller.source_session_id,
            caller.user_id,
            caller.level_cap,
            require_current_role=True,
            credential_owner=caller.principal_id,
        )
    _require_level(caller, LEVEL_MANAGE, "Editing an identity")
    factory.require_coordination(caller.source_session_id, "Editing identities")
    current: ProjectIdentity | None = None
    if (
        agent_id is UNCHANGED_AGENT
        and session_overrides is not None
        and "agent_id" in session_overrides
    ):
        current = factory.identities.get_identity(caller.project.id, identity_id)
        if current is None:
            raise _identity_not_found()
        nested = session_overrides["agent_id"]
        nested_id = parse_id(nested) if isinstance(nested, str) else None
        if (nested is None and current.agent_id is None) or (
            nested_id is not None and nested_id == current.agent_id
        ):
            session_overrides = {
                key: value for key, value in session_overrides.items() if key != "agent_id"
            }
    agent_id, session_overrides = identity_agent_input(agent_id, session_overrides)
    agent_id = _canonical_agent_choice(agent_id)
    if agent_id is None and _owner_in_person(caller):
        # "Project default" returns the role to its own copy of the default —
        # the copy creation mints, re-minted here if the role's was released —
        # so a role that ever had one keeps having one, and the label reads
        # the default again. A project without a copyable default keeps the
        # plain inheritance the clear always meant.
        own_copy = _own_copy_for_reset(factory, caller.project, identity_id)
        if own_copy is not None:
            agent_id = own_copy
    agents = _RoleAgents(factory, caller.project, launch_request)
    if _owner_in_person(caller) and (
        agent_id is not UNCHANGED_AGENT
        or isinstance((session_overrides or {}).get("permission_mode"), str)
        or isinstance((session_overrides or {}).get("harness"), str)
    ):
        current = current or factory.identities.get_identity(caller.project.id, identity_id)
        if current is None:
            raise _identity_not_found()
        agents.validate(current.name, agent_id, session_overrides, current)
        if isinstance(agent_id, str):
            _refuse_automatic_copy(factory, caller.project, agent_id, current.agent_id, current.id)

    def record_update(before: ProjectIdentity, after: ProjectIdentity) -> None:
        fields = [
            field
            for field in ("name", "instructions", "agent_id")
            if getattr(before, field) != getattr(after, field)
        ]
        fields.extend(
            field
            for field in ("model", "effort", "scope")
            if before.session_overrides.get(field) != after.session_overrides.get(field)
        )
        if fields:
            factory.queue_usage(
                "role.updated",
                project_id=caller.project.id,
                user_id=None if caller.source_session_id else caller.user_id,
                session_id=caller.source_session_id,
                subject_id=after.id,
                props={"fields": fields},
            )

    identity = factory.identities.update_identity(
        caller.project.id,
        identity_id,
        actor_user_id=caller.principal_id,
        by_agent=caller.source_session_id is not None,
        caller_session_id=caller.source_session_id,
        agent_id=agent_id,
        name=name,
        instructions=instructions,
        session_overrides=session_overrides,
        on_updated=record_update,
    )
    if identity is None:
        raise _identity_not_found()
    return _view(factory, caller, identity, agents=agents)


def delete_identity(
    factory: FactoryRuntime, caller: FactoryCaller, identity_id: str
) -> dict[str, Any]:
    """Delete a non-Lead identity (a Manager in person); its sessions stay in the
    project, so its agent row stays with them."""
    _require_level(caller, LEVEL_MANAGE, "Deleting an identity", human_only=True)
    key = identity_key(identity_id)
    if key is None or not factory.identities.delete_identity(
        caller.project.id,
        key,
        actor_user_id=caller.user_id,
        by_agent=caller.source_session_id is not None,
    ):
        raise _identity_not_found()
    factory.queue_usage(
        "role.deleted",
        project_id=caller.project.id,
        user_id=None if caller.source_session_id else caller.user_id,
        session_id=caller.source_session_id,
        subject_id=key,
    )
    return {"object": "project.identity.deleted", "id": api_identity_id(key), "deleted": True}


def retire_identity(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    identity_id: str,
    *,
    reason: str,
    launch_request: Request | None = None,
) -> dict[str, Any]:
    """Retire an identity: it keeps its row and name but starts no sessions."""
    _require_level(caller, LEVEL_MANAGE, "Retiring an identity", human_only=True)
    identity = factory.identities.get_identity(caller.project.id, identity_id)
    if identity is None:
        raise _identity_not_found()
    project = factory.settings.set_retired(
        caller.project.id,
        identity.id,
        actor_user_id=caller.user_id,
        retirement={"retired_at": now_epoch(), "reason": reason.strip()},
        actor_level=caller.level,
    )
    if project is None:
        raise not_found()
    return _view(
        factory,
        caller,
        identity,
        project=project,
        agents=_RoleAgents(factory, project, launch_request),
    )


def restore_identity(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    identity_id: str,
    *,
    launch_request: Request | None = None,
) -> dict[str, Any]:
    """Bring back a retired identity."""
    _require_level(caller, LEVEL_MANAGE, "Restoring an identity", human_only=True)
    project = caller.project
    identity = factory.identities.get_identity(project.id, identity_id)
    if identity is None:
        raise _identity_not_found()
    if identity.is_lead:
        return _view(
            factory,
            caller,
            identity,
            project=project,
            agents=_RoleAgents(factory, project, launch_request),
        )
    restored = factory.settings.set_retired(
        project.id,
        identity.id,
        actor_user_id=caller.user_id,
        retirement=None,
        actor_level=caller.level,
    )
    if restored is None:
        raise not_found()
    return _view(
        factory,
        caller,
        identity,
        project=restored,
        agents=_RoleAgents(factory, restored, launch_request),
    )


def set_router(
    factory: FactoryRuntime, caller: FactoryCaller, identity_id: str | None
) -> dict[str, Any]:
    """Choose the identity that receives routed events; ``None`` returns to the
    default: the Lead, else the oldest identity that isn't retired."""
    _require_level(
        caller, LEVEL_MANAGE, "Choosing who receives the project's routed events", human_only=True
    )
    key = identity_key(identity_id) if identity_id is not None else None
    if identity_id is not None and key is None:
        raise _identity_not_found()
    project = factory.settings.update(
        caller.project.id,
        actor_user_id=caller.user_id,
        changes={ROUTER_SETTING: key},
        actor_level=caller.level,
    )
    if project is None:
        raise not_found()
    router_id = router_identity(factory, project)
    return {
        "object": "project.router",
        "identity_id": api_identity_id(router_id) if router_id else None,
        "chosen": key is not None,
    }


def set_reviewer(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    identity_ids: str | Sequence[str] | None,
    *,
    by_lead: bool = False,
) -> dict[str, Any]:
    """Choose the identities whose sessions may approve changes: one id, or a list of
    them. ``None`` or an empty list leaves approving to the owner in person. A Manager
    or the owner may choose them, in person.

    With *by_lead*, the project's Lead chooses them through its tool, which has checked
    that the call comes from the Lead's own session: only on a project set up since the
    Lead could, while no one has set or cleared them, and never the Lead itself. Any
    choice ends that, so changing them after it stays with a person. Additional reviewers
    in that initial choice must have been created by a person.

    Work that goes to one reviewer, such as a ticket that moves into review, goes to
    the first one listed.
    """
    _require_level(
        caller,
        LEVEL_MANAGE,
        "Choosing who reviews the project's changes",
        human_only=not by_lead,
    )
    chosen = [identity_ids] if isinstance(identity_ids, str) else list(identity_ids or ())
    keys: list[str] = []
    for identity_id in chosen:
        key = identity_key(identity_id)
        if key is None:
            raise _identity_not_found()
        keys.append(key)
    if by_lead and LEAD_IDENTITY_UUID in keys:
        raise OmnigentError(
            "The Lead can't review the project's changes", code=ErrorCode.INVALID_INPUT
        )

    def authorize(project: Project, session: Session) -> None:
        # Read on the locked row, so two choices at once can't both find none chosen.
        settings = factory_settings(project.config)
        if by_lead and (
            settings.get(REVIEWER_SETTING) is not None
            or settings.get(REVIEWER_CHOICE_OPEN_SETTING) is not True
        ):
            raise OmnigentError(
                "The Lead can choose only a new project's first reviewers, and this project's "
                "are the owner's to choose: they can do it in the Team panel",
                code=ErrorCode.FORBIDDEN,
            )
        if by_lead:
            for identity_id in keys[1:]:
                identity = get_envelope_row(
                    session, SqlProjectIdentity, (current_workspace_id(), project.id, identity_id)
                )
                if identity is not None and identity.created_by_session_id is not None:
                    raise OmnigentError(
                        "Extra reviewers must be identities created by a person",
                        code=ErrorCode.INVALID_INPUT,
                    )
        if project.user_id == caller.user_id:
            return
        level = factory.project_level(project, caller.user_id, session=session)
        if level is None:
            raise not_found()
        if level < LEVEL_MANAGE:
            raise OmnigentError(
                "Choosing who reviews the project's changes needs Manager access to the project",
                code=ErrorCode.FORBIDDEN,
            )

    project = factory.settings.update(
        caller.project.id,
        actor_user_id=caller.user_id,
        # Any choice, the Lead's or a person's, even an empty one, ends the Lead's.
        changes={
            **reviewer_settings(validate_reviewers(keys)),
            REVIEWER_CHOICE_OPEN_SETTING: None,
        },
        actor_level=caller.level,
        authorize=authorize,
    )
    if project is None:
        raise not_found()
    return {
        "object": "project.reviewer",
        **_reviewers_view(factory_settings(project.config), "identity_id", "identity_ids"),
    }
