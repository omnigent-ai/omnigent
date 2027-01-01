"""Skill discovery for new-session and existing-session composers."""

from __future__ import annotations

import asyncio
import logging
import secrets

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from omnigent.entities import Agent
from omnigent.harness_aliases import canonicalize_harness
from omnigent.host.frames import (
    CAP_MEMORY_IMPORT_SKILL,
    CAP_ORCHESTRATOR_SKILL,
    CAP_SESSION_SKILLS,
    CAP_WORKFLOWS,
    HostSkillsFrame,
    HostSkillsResultFrame,
    encode_host_frame,
)
from omnigent.memory_availability import without_memory_tools
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.agent_session_scope import require_session_scope
from omnigent.server.auth import LEVEL_EDIT, AuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes._auth_helpers import require_access_and_level, require_user
from omnigent.server.routes._host_access import HostAccessCheck
from omnigent.server.routes._host_launch import host_absent_error, resolve_host_owner
from omnigent.server.routes._session_create_validation import validate_session_agent
from omnigent.server.routes._sessions.helpers import _resolve_subagent_spec
from omnigent.server.schemas import SkillSummary
from omnigent.server.session_instructions import current_session_skills
from omnigent.spec.skill_sources import framework_skills
from omnigent.spec.types import AgentSpec
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store import PermissionStore

_SKILLS_TIMEOUT_S = 15.0
_BUNDLE_UNREADABLE_WARNING = (
    "Some agent skills may be missing: the host could not read this session's agent bundle"
)
_logger = logging.getLogger(__name__)


class SkillsResponse(BaseModel):
    """User-invocable skill metadata discovered on a host."""

    skills: list[SkillSummary]
    # Sources the host could not read; non-empty means ``skills`` is incomplete.
    warnings: list[str] = Field(default_factory=list)


def create_skills_router(
    host_registry: HostRegistry,
    host_store: HostStore,
    conversation_store: ConversationStore,
    *,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> APIRouter:
    """Build the discovery route, mounted under ``/v1``."""
    router = APIRouter(
        dependencies=[Depends(HostAccessCheck(auth_provider, check_query_host_id=True))]
    )

    @router.get("/skills")
    async def get_skills(
        request: Request,
        session_id: str | None = Query(None, min_length=1),
        host_id: str | None = Query(None, min_length=1),
        harness: str | None = Query(None, min_length=1),
        path: str | None = Query(None, min_length=1),
        agent_id: str | None = Query(None, min_length=1),
    ) -> SkillsResponse:
        """Discover skills using a session or an explicit host, harness, and directory.

        ``session_id`` requires session edit access and uses the saved host,
        workspace, and agent bundle, including its filters and sub-agent scope.
        Otherwise, supply ``host_id``, ``harness``, and ``path``; host ownership
        is required. Optional ``agent_id`` applies the selected agent's filter
        and bundled skills, with the same access check as session creation.
        The two forms cannot be combined. ``warnings`` names sources the host
        could not read, so an incomplete catalog is distinguishable from an
        empty one.
        """
        user_id = require_user(request, auth_provider)
        agent_version = sub_agent_name = None
        spec: AgentSpec | None = None
        host = session_agent = None
        conv = None
        if session_id is not None:
            await require_session_scope(request, session_id, "read")
            if any(value is not None for value in (host_id, harness, path, agent_id)):
                raise HTTPException(
                    status_code=422,
                    detail="Provide session_id alone, or host_id, harness, and path",
                )
            access = await require_access_and_level(
                user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
            )
            conv = access.conversation
            if conv is None:
                conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise HTTPException(status_code=404, detail="session not found")
            if conv.host_id is None or not conv.workspace:
                raise HTTPException(status_code=409, detail="session host is not ready")
            host_id, path, harness = conv.host_id, conv.workspace, "session"
            agent = (
                await asyncio.to_thread(agent_store.get, conv.agent_id)
                if agent_store is not None and conv.agent_id is not None
                else None
            )
            if agent is None:
                raise HTTPException(status_code=404, detail="session agent not found")
            agent_id, agent_version, sub_agent_name = (
                agent.id,
                str(agent.version),
                conv.sub_agent_name,
            )
            session_agent = agent
        else:
            if host_id is None or harness is None or path is None:
                raise HTTPException(
                    status_code=422, detail="Provide session_id or host_id, harness, and path"
                )
            host = await asyncio.to_thread(
                resolve_host_owner, user_id=user_id, host_id=host_id, host_store=host_store
            )
            harness = canonicalize_harness(harness) or harness
            if agent_id is not None:
                if agent_store is None or agent_cache is None:
                    raise HTTPException(
                        status_code=503, detail="agent discovery is not configured"
                    )
                agent = await validate_session_agent(
                    user_id=user_id,
                    agent_id=agent_id,
                    agent_store=agent_store,
                    permission_store=permission_store,
                    conversation_store=conversation_store,
                )
                loaded = await asyncio.to_thread(
                    agent_cache.load,
                    agent.id,
                    agent.bundle_location,
                    expand_env=agent.operator_authored,
                )
                spec, agent_version = loaded.spec, str(agent.version)

        conn = host_registry.get(host_id)
        if conn is None:
            if host is None:
                host = await asyncio.to_thread(host_store.get_host, host_id)
            if host is not None:
                raise host_absent_error(host)
            raise HTTPException(status_code=503, detail="session host is offline")
        flags = getattr(request.app.state, "feature_flags", FeatureFlags())
        workflows_enabled = CAP_WORKFLOWS in conn.hello.capabilities and flags.enabled(
            Feature.WORKFLOWS
        )
        # An older host's runner has neither the skill nor its subscription tool. The
        # same live predicate as /v1/info, so a server without automations lists none.
        triggers_available = getattr(request.app.state, "session_triggers_available", None)
        session_triggers_enabled = bool(
            CAP_ORCHESTRATOR_SKILL in conn.hello.capabilities
            and triggers_available is not None
            and triggers_available()
        )
        # The skills a feature offers this session alone, e.g. a Factory Lead's
        # ``setup-project``. An older host's runner doesn't keep them, so it lists none.
        session_skills = (
            sorted(await asyncio.to_thread(current_session_skills, conv))
            if conv is not None and CAP_SESSION_SKILLS in conn.hello.capabilities
            else []
        )
        result = await request_host_skills(
            host_registry=host_registry,
            host_conn=conn,
            harness=harness,
            path=path,
            session_id=session_id,
            agent_id=agent_id,
            agent_version=agent_version,
            sub_agent_name=sub_agent_name,
            skills_filter=spec.skills_filter if spec is not None else "all",
            workflows_enabled=workflows_enabled,
            session_triggers_enabled=session_triggers_enabled,
            session_skills=session_skills,
        )
        requested_session_id = session_id
        fallback_warnings: list[str] = []
        if (
            session_agent is not None
            and result.status == "failed"
            and result.error_code == "discovery_failed"
        ):
            spec = await _load_session_spec(agent_cache, session_agent, sub_agent_name)
            if spec is not None:
                # Scan only the workspace and merge bundled skills from the server's copy;
                # skills from the bundle's own .agents/skills and plugins are lost.
                _logger.warning(
                    "host %s could not discover skills for session %s (%s); "
                    "scanning its workspace without the bundle",
                    host_id,
                    session_id,
                    result.error,
                )
                harness_kind = spec.executor.harness_kind
                requested_session_id = None
                fallback_warnings.append(_BUNDLE_UNREADABLE_WARNING)
                result = await request_host_skills(
                    host_registry=host_registry,
                    host_conn=conn,
                    harness=canonicalize_harness(harness_kind) or harness_kind,
                    path=path,
                    agent_id=agent_id,
                    agent_version=agent_version,
                    skills_filter=spec.skills_filter,
                )
        if result.status != "ok":
            raise HTTPException(
                status_code={"invalid_path": 400, "not_directory": 404, "rate_limited": 503}.get(
                    result.error_code or "", 502
                ),
                detail=result.error or "host skill discovery failed",
            )
        if session_id is not None and result.session_id != requested_session_id:
            raise HTTPException(
                status_code=502, detail="update the host to discover session skills"
            )
        if spec is not None and result.agent_id != agent_id:
            raise HTTPException(status_code=502, detail="update the host to discover agent skills")
        skills = [SkillSummary.model_validate(skill) for skill in result.skills]
        if spec is not None:
            # Hidden bundled skills also reserve their names against host collisions.
            reserved = {skill.name for skill in spec.skills}
            skills = [
                SkillSummary(
                    name=skill.name, description=skill.description, display_name=skill.display_name
                )
                for skill in spec.skills
                if skill.user_invocable
            ] + [skill for skill in skills if skill.name not in reserved]
            # The stored spec doesn't know whether this server has memory; the runner's
            # copy turns the memory group off the same way. An older host's runner
            # has no memory skill to load, so it is listed only for hosts that ship it.
            memory_available = getattr(request.app.state, "memory_available", None)
            framework_spec = (
                spec
                if memory_available is not None
                and memory_available()
                and CAP_MEMORY_IMPORT_SKILL in conn.hello.capabilities
                else without_memory_tools(spec)
            )
            # Framework skills come last, as in resolve_session_skills; the menu lists
            # only those people invoke.
            listed = reserved | {skill.name for skill in skills}
            # Reads and parses the bundled skill files, so off the event loop.
            bundled = await asyncio.to_thread(
                framework_skills,
                framework_spec,
                workflows_enabled=workflows_enabled,
                session_triggers_enabled=session_triggers_enabled,
                session_skills=frozenset(session_skills),
            )
            skills += [
                SkillSummary(name=skill.name, description=skill.description)
                for skill in bundled
                if skill.user_invocable and skill.name not in listed
            ]
        return SkillsResponse(skills=skills, warnings=[*result.warnings, *fallback_warnings])

    return router


async def _load_session_spec(
    agent_cache: AgentCache | None, agent: Agent, sub_agent_name: str | None
) -> AgentSpec | None:
    """Resolve a session's effective spec from the server's copy of its bundle."""
    if agent_cache is None:
        return None
    try:
        if sub_agent_name:
            return await asyncio.to_thread(
                _resolve_subagent_spec,
                agent=agent,
                sub_agent_name=sub_agent_name,
                agent_cache=agent_cache,
            )
        loaded = await asyncio.to_thread(
            agent_cache.load, agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
    except Exception:
        # The fallback is best effort: any failure keeps the host's error instead of a 500.
        _logger.warning("could not load agent %s for skill discovery", agent.id, exc_info=True)
        return None
    return loaded.spec


async def request_host_skills(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    harness: str,
    path: str,
    session_id: str | None = None,
    agent_id: str | None = None,
    agent_version: str | None = None,
    sub_agent_name: str | None = None,
    skills_filter: str | list[str] = "all",
    workflows_enabled: bool = False,
    session_triggers_enabled: bool = False,
    session_skills: list[str] | None = None,
) -> HostSkillsResultFrame:
    """Request skill metadata over the host tunnel, with bounded waiting and cleanup."""
    request_id = secrets.token_hex(8)
    future: asyncio.Future[HostSkillsResultFrame] = asyncio.get_running_loop().create_future()
    host_conn.pending_skills[request_id] = future
    try:
        host_registry.send_text(
            host_conn,
            encode_host_frame(
                HostSkillsFrame(
                    request_id=request_id,
                    harness=harness,
                    path=path,
                    session_id=session_id,
                    agent_id=agent_id,
                    agent_version=agent_version,
                    sub_agent_name=sub_agent_name,
                    skills_filter=skills_filter,
                    workflows_enabled=workflows_enabled,
                    session_triggers_enabled=session_triggers_enabled,
                    session_skills=session_skills or [],
                )
            ),
        )
        return await asyncio.wait_for(future, timeout=_SKILLS_TIMEOUT_S)
    except ConnectionError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"host '{host_conn.host_id}' connection lost",
        ) from exc
    except TimeoutError as exc:
        raise HTTPException(
            status_code=504,
            detail=(
                f"host '{host_conn.host_id}' did not discover skills "
                f"within {_SKILLS_TIMEOUT_S:.0f}s"
            ),
        ) from exc
    finally:
        host_conn.pending_skills.pop(request_id, None)
