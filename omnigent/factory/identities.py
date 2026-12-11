"""A project's identities as Factory acts on them, and who may do what (§7.2).

Anyone who can read the board lists identities. A Manager creates them and edits
their names, project-specific instructions and the run and placement overrides.
Only the owner changes the overrides that choose what runs with their credentials.
Only the owner, and agents on the owner's account, see those overrides and an
identity's agent; everyone else sees only which of them are set.
A Manager in person edits protected identities (the Lead, and the chosen router
and reviewers), deletes, retires and restores identities, and chooses the router
and reviewers.
An agent acts at its user's level, may edit only unprotected identities an agent
created, and never sets owner-only overrides.

Each function takes a caller that has passed the Factory gate, and re-checks the
level it needs, so routes and tools share one set of rules.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from sqlalchemy.orm import Session

from omnigent.db.utils import now_epoch
from omnigent.entities import Agent, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import LEVEL_NAMES, FactoryCaller, not_found
from omnigent.factory.agent_rules import find_agent, require_identity_agent, resolved_agent_id
from omnigent.factory.identity_store import (
    IDENTITY_PAGE_MAX,
    OWNER_ONLY_OVERRIDE_KEYS,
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
from omnigent.factory.project_settings import factory_settings, validate_reviewers
from omnigent.factory.role_launch import (
    role_launch_mode,
    role_offered_permission_modes,
    role_permission_args,
    spec_declared_mode,
)
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.ticket_store import parse_id
from omnigent.harness_aliases import canonicalize_harness
from omnigent.models.model_catalog import spec_harness
from omnigent.native.native_coding_agents import native_coding_agent_for_agent_name
from omnigent.native.permission_modes import (
    APPROVAL_SKIPPING_PERMISSION_MODES,
    created_session_launch_args,
)
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.spec import AgentSpec

_logger = logging.getLogger(__name__)

# An agent's parsed spec, or None when the agent or its spec can't be read.
_AgentAndSpec = tuple[Agent | None, AgentSpec | None]


class _RolePermission(NamedTuple):
    """A role's harness and permission modes, as its next session resolves them."""

    harness: str | None
    saved_mode: str | None
    effective_mode: str | None


def _identity_not_found() -> OmnigentError:
    return OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)


def _role_agent_id(
    factory: FactoryRuntime, project: Project, identity_agent_id: str | None
) -> str | None:
    """The agent a role's sessions run: its own usable agent, else the project's."""
    return resolved_agent_id(factory, project, identity_agent_id) or project.config.get("agent_id")


def _role_agent_and_spec(
    factory: FactoryRuntime,
    project: Project,
    identity_agent_id: str | None,
    cache: dict[str, _AgentAndSpec],
) -> _AgentAndSpec:
    """A role's agent and parsed spec, read once per distinct agent id.

    A spec that can't be loaded leaves the role's permission fields unknown; it doesn't
    fail the request that reads or saves the role.
    """
    key = identity_agent_id or ""
    if key not in cache:
        agent_id = _role_agent_id(factory, project, identity_agent_id)
        agent = find_agent(factory, agent_id) if agent_id is not None else None
        spec = None
        if agent is not None and factory.agent_cache is not None:
            try:
                spec = factory.agent_cache.load_spec(
                    agent.id, agent.bundle_location, expand_env=agent.operator_authored
                )
            except (OmnigentError, KeyError, ValueError, ImportError, OSError):
                _logger.warning("agent %r spec failed to load", agent.id)
        cache[key] = (agent, spec)
    return cache[key]


def _role_permission(
    factory: FactoryRuntime,
    project: Project,
    overrides: Mapping[str, Any],
    identity_agent_id: str | None,
    cache: dict[str, _AgentAndSpec],
) -> _RolePermission:
    """Resolve the harness and modes the create path would use for these overrides.

    The role's override wins, then the project's mode, then its agent's mode when the
    agent runs on this harness, then the harness default.
    """
    agent, spec = _role_agent_and_spec(factory, project, identity_agent_id, cache)
    if agent is None:
        # Launch falls back to a default agent here, which this view can't pick, so the role's
        # harness and modes are unknown.
        return _RolePermission(None, None, None)
    if spec is None and factory.agent_cache is not None:
        # The agent exists but its spec failed to load, so none of the role's modes are known.
        return _RolePermission(None, None, None)
    native = native_coding_agent_for_agent_name(agent.name) if agent is not None else None
    declared = spec_harness(spec)
    declared = canonicalize_harness(declared) or declared
    setting = overrides.get("harness") or project.config.get("harness")
    if native is not None:
        harness: str | None = native.harness
    elif setting:
        harness = canonicalize_harness(setting) or setting
    else:
        harness = declared
    saved = overrides.get("permission_mode")
    saved = saved if isinstance(saved, str) else None
    project_mode = project.config.get("permission_mode")
    project_mode = project_mode if isinstance(project_mode, str) else None
    spec_mode = None
    if spec is not None and declared == harness:
        declared_mode = spec_declared_mode(harness, spec.executor.config)
        spec_mode = declared_mode if isinstance(declared_mode, str) and declared_mode else None
    # Normalized as launch does, so an alias such as codex "default" shows its real mode.
    effective = role_launch_mode(harness, saved or project_mode or spec_mode)
    return _RolePermission(harness, saved, effective)


def _require_offered_mode(
    factory: FactoryRuntime, project: Project, overrides: Mapping[str, Any], agent_id: str | None
) -> None:
    """Refuse a saved mode its role's harness doesn't support, as the launch would."""
    mode = overrides["permission_mode"]
    if mode in APPROVAL_SKIPPING_PERMISSION_MODES:
        return  # The store refuses these with its own message.
    agents: dict[str, _AgentAndSpec] = {}
    if _role_agent_and_spec(factory, project, agent_id, agents)[0] is None:
        raise OmnigentError(
            "Choose an agent for this role before setting its permission mode, "
            "or leave it inherited.",
            code=ErrorCode.INVALID_INPUT,
        )
    permission = _role_permission(factory, project, overrides, agent_id, agents)
    if permission.harness is None:
        return  # Without a harness there is nothing to check the mode against; launch refuses it.
    # The create path checks every requested mode against its harness before the role's rules.
    try:
        created_session_launch_args(permission.harness, mode)
    except ValueError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
    role_permission_args(permission.harness, mode)


def _permission_view(
    factory: FactoryRuntime,
    project: Project,
    identity: ProjectIdentity,
    cache: dict[str, _AgentAndSpec],
) -> dict[str, Any]:
    """The role's saved, effective and harness modes, and the modes its harness offers."""
    permission = _role_permission(
        factory, project, identity.session_overrides, identity.agent_id, cache
    )
    return {
        "saved_permission_mode": permission.saved_mode,
        "effective_permission_mode": permission.effective_mode,
        "effective_harness": permission.harness,
        "available_permission_modes": role_offered_permission_modes(permission.harness),
    }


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
) -> dict[str, Any]:
    project = project or caller.project
    return {
        **identity_view(
            identity,
            factory_settings(project.config),
            router_identity(factory, project),
            owner=caller.is_owner,
        ),
        **_permission_view(factory, project, identity, {}),
    }


def list_identities(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    *,
    after: str | None,
    limit: int,
) -> dict[str, Any]:
    """One page of the project's identities, oldest first, and its router."""
    project = caller.project
    page = factory.identities.list_identities(project.id, after=after, limit=limit)
    complete = after is None and page.next_cursor is None
    all_identities = (
        page.items if complete else factory.identities.list_identities(project.id).items
    )
    router_id = router_identity(factory, project, all_identities)
    settings = factory_settings(project.config)
    agents: dict[str, _AgentAndSpec] = {}
    return {
        "object": "list",
        "data": [
            {
                **identity_view(
                    item,
                    settings,
                    router_id,
                    owner=caller.is_owner,
                ),
                **_permission_view(factory, project, item, agents),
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
    factory: FactoryRuntime, caller: FactoryCaller, identity_id: str
) -> dict[str, Any]:
    identity = factory.identities.get_identity(caller.project.id, identity_id)
    if identity is None:
        raise _identity_not_found()
    return _view(factory, caller, identity)


def create_identity(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    *,
    name: str,
    instructions: str = "",
    session_overrides: Mapping[str, Any] | None = None,
    agent_id: object = UNCHANGED_AGENT,
) -> dict[str, Any]:
    """Add an identity (Manager or more); an agent's is marked as agent-created."""
    _require_level(caller, LEVEL_MANAGE, "Adding an identity")
    factory.require_coordination(caller.source_session_id, "Adding identities")
    agent_id, session_overrides = identity_agent_input(agent_id, session_overrides)
    # Anyone else is refused the key itself by the store.
    if isinstance(agent_id, str) and _owner_in_person(caller):
        require_identity_agent(factory, caller.project, agent_id, name)
    identity = factory.identities.create_identity(
        caller.project.id,
        actor_user_id=caller.user_id,
        name=name,
        instructions=instructions,
        session_overrides=session_overrides,
        created_by_session_id=caller.source_session_id,
        agent_id=agent_id,
    )
    return _view(factory, caller, identity)


def update_identity(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    identity_id: str,
    *,
    name: str | None = None,
    instructions: str | None = None,
    session_overrides: Mapping[str, Any] | None = None,
    agent_id: object = UNCHANGED_AGENT,
) -> dict[str, Any]:
    """Rename an identity or change its instructions or overrides (Manager or more;
    a person for protected identities, the owner for credential-bearing overrides).

    A rename keeps the identity's id, so whatever refers to it by id follows.
    """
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
    if isinstance(agent_id, str) and _owner_in_person(caller):
        current = current or factory.identities.get_identity(caller.project.id, identity_id)
        if current is None:
            raise _identity_not_found()
        require_identity_agent(factory, caller.project, agent_id, current.name)
    if (
        session_overrides is not None
        and isinstance(session_overrides.get("permission_mode"), str)
        and _owner_in_person(caller)
    ):
        # Only a changed mode is checked; a stored one re-sent with other edits is left alone.
        current = current or factory.identities.get_identity(caller.project.id, identity_id)
        if current is None:
            raise _identity_not_found()
        stored_mode = current.session_overrides.get("permission_mode")
        if session_overrides["permission_mode"] != stored_mode:
            checked_agent_id = current.agent_id if agent_id is UNCHANGED_AGENT else agent_id
            _require_offered_mode(
                factory,
                caller.project,
                session_overrides,
                checked_agent_id if isinstance(checked_agent_id, str) else None,
            )
    identity = factory.identities.update_identity(
        caller.project.id,
        identity_id,
        actor_user_id=caller.user_id,
        by_agent=caller.source_session_id is not None,
        agent_id=agent_id,
        name=name,
        instructions=instructions,
        session_overrides=session_overrides,
    )
    if identity is None:
        raise _identity_not_found()
    return _view(factory, caller, identity)


def delete_identity(
    factory: FactoryRuntime, caller: FactoryCaller, identity_id: str
) -> dict[str, Any]:
    """Delete a non-Lead identity (a Manager in person); its sessions stay in the project."""
    _require_level(caller, LEVEL_MANAGE, "Deleting an identity", human_only=True)
    key = identity_key(identity_id)
    if key is None or not factory.identities.delete_identity(
        caller.project.id,
        key,
        actor_user_id=caller.user_id,
        by_agent=caller.source_session_id is not None,
    ):
        raise _identity_not_found()
    return {"object": "project.identity.deleted", "id": api_identity_id(key), "deleted": True}


def retire_identity(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    identity_id: str,
    *,
    reason: str,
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
    return _view(factory, caller, identity, project=project)


def restore_identity(
    factory: FactoryRuntime, caller: FactoryCaller, identity_id: str
) -> dict[str, Any]:
    """Bring back a retired identity."""
    _require_level(caller, LEVEL_MANAGE, "Restoring an identity", human_only=True)
    project = caller.project
    identity = factory.identities.get_identity(project.id, identity_id)
    if identity is None:
        raise _identity_not_found()
    if identity.is_lead:
        return _view(factory, caller, identity, project=project)
    restored = factory.settings.set_retired(
        project.id,
        identity.id,
        actor_user_id=caller.user_id,
        retirement=None,
        actor_level=caller.level,
    )
    if restored is None:
        raise not_found()
    return _view(factory, caller, identity, project=restored)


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
    factory: FactoryRuntime, caller: FactoryCaller, identity_ids: str | Sequence[str] | None
) -> dict[str, Any]:
    """Choose the identities whose sessions may approve changes: one id, or a list of
    them. ``None`` or an empty list leaves approving to the owner in person. A Manager
    or the owner may choose them, in person.

    Work that goes to one reviewer, such as a ticket that moves into review, goes to
    the first one listed.
    """
    _require_level(
        caller,
        LEVEL_MANAGE,
        "Choosing who reviews the project's changes",
        human_only=True,
    )
    chosen = [identity_ids] if isinstance(identity_ids, str) else list(identity_ids or ())
    keys: list[str] = []
    for identity_id in chosen:
        key = identity_key(identity_id)
        if key is None:
            raise _identity_not_found()
        keys.append(key)

    def authorize(project: Project, session: Session) -> None:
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
        changes=reviewer_settings(validate_reviewers(keys)),
        actor_level=caller.level,
        authorize=authorize,
    )
    if project is None:
        raise not_found()
    return {
        "object": "project.reviewer",
        **_reviewers_view(factory_settings(project.config), "identity_id", "identity_ids"),
    }
