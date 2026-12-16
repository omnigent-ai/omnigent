"""HTTP routes for Multi-AI Huddles (``/v1/huddles``)."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from omnigent.entities import (
    DEFAULT_HUDDLE_MAX_ROUNDS,
    HUDDLE_DEFAULT_MODEL,
    MAX_HUDDLE_MAX_ROUNDS,
    MAX_HUDDLE_PARTICIPANTS,
    MIN_HUDDLE_MAX_ROUNDS,
    Conversation,
    HuddleMode,
    HuddleRole,
    HuddleState,
)
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.server.auth import LEVEL_EDIT, AuthProvider
from omnigent.server.feature_flags import Feature
from omnigent.server.huddles.orchestrator import HuddleCoordinator, HuddleParticipantSpec
from omnigent.server.routes._auth_helpers import require_access, require_user
from omnigent.server.schemas import SessionGitOptions
from omnigent.stores.agent_store import AgentStore
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore

_MAX_NAME_CHARS = 80
_MAX_STANCE_CHARS = 500
_MAX_PROMPT_CHARS = 100_000


class HuddleParticipantInput(BaseModel):
    """Input describing one participant in a new or updated Huddle."""

    id: str | None = None
    harness: str = Field(min_length=1, max_length=64)
    # Omitted or empty runs the harness's default model.
    model: str | None = Field(default=None, max_length=200)
    display_name: str | None = Field(default=None, max_length=_MAX_NAME_CHARS)
    role: HuddleRole | None = None
    stance: str | None = Field(default=None, max_length=_MAX_STANCE_CHARS)
    # Required for harnesses with no built-in agent, e.g. SDK harnesses.
    agent_id: str | None = None


class CreateHuddleRequest(BaseModel):
    """Request body for ``POST /v1/huddles``."""

    mode: HuddleMode = "forum"
    prompt: str = Field(min_length=1, max_length=_MAX_PROMPT_CHARS)
    participants: list[HuddleParticipantInput] = Field(
        min_length=1, max_length=MAX_HUDDLE_PARTICIPANTS
    )
    max_rounds: int = Field(
        default=DEFAULT_HUDDLE_MAX_ROUNDS,
        ge=MIN_HUDDLE_MAX_ROUNDS,
        le=MAX_HUDDLE_MAX_ROUNDS,
    )
    title: str | None = Field(default=None, max_length=200)
    host_id: str | None = None
    workspace: str | None = None
    # Same worktree options as ``POST /v1/sessions``; needs ``host_id``.
    git: SessionGitOptions | None = None
    project_id: str | None = None


class HuddleMessageRequest(BaseModel):
    """Request body for ``POST /v1/huddles/{huddle_id}/messages``."""

    prompt: str = Field(min_length=1, max_length=_MAX_PROMPT_CHARS)


class UpdateHuddleConfigRequest(BaseModel):
    """Request body for ``PATCH /v1/huddles/{huddle_id}/config``."""

    max_rounds: int | None = Field(
        default=None,
        ge=MIN_HUDDLE_MAX_ROUNDS,
        le=MAX_HUDDLE_MAX_ROUNDS,
    )
    participants: list[HuddleParticipantInput] | None = Field(
        default=None, max_length=MAX_HUDDLE_PARTICIPANTS
    )


class UpdateHuddleParticipantRequest(BaseModel):
    """Body for ``PATCH /v1/huddles/{id}/participants/{participant_id}``."""

    # ``True`` has the agent sit out the rounds; ``False`` has it rejoin them.
    paused: bool


class PickHuddleWinnerRequest(BaseModel):
    """Request body for ``POST /v1/huddles/{huddle_id}/winner``."""

    participant_id: str


class HuddleActionResponse(BaseModel):
    """Standard response envelope returned by huddle lifecycle endpoints."""

    id: str
    dissolved: bool = False
    session_id: str | None = None
    huddle: dict[str, Any] | None = None


class PickWinnerResponse(BaseModel):
    """Response returned by ``POST /v1/huddles/{huddle_id}/winner``."""

    winner_participant_id: str
    child_session_id: str


def _require_huddles_enabled(request: Request) -> None:
    if not request.app.state.feature_flags.enabled(Feature.HUDDLES):
        raise OmnigentError("Huddles feature is disabled", code=ErrorCode.NOT_FOUND)


def create_huddles_router(
    *,
    coordinator: HuddleCoordinator,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    permission_store: PermissionStore | None = None,
    auth_provider: AuthProvider | None = None,
    host_store: Any = None,
    host_registry: Any = None,
    project_store: Any = None,
) -> APIRouter:
    """Create the ``/v1/huddles`` FastAPI router."""
    router = APIRouter()

    async def _require_edit(request: Request, huddle_id: str) -> tuple[str | None, Conversation]:
        """Authorize an edit-level action and return the caller and the huddle."""
        user_id = require_user(request, auth_provider)
        if user_id is not None:
            await require_access(
                user_id, huddle_id, LEVEL_EDIT, permission_store, conversation_store
            )
        conv = await asyncio.to_thread(conversation_store.get_conversation, huddle_id)
        if conv is None:
            raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
        return user_id, conv

    async def _require_host_here(conv: Conversation) -> None:
        """
        Refuse to start a loop on a server process that cannot reach the huddle's host.

        Turns are dispatched in process, so the loop must run where the host
        is connected. A host connected elsewhere answers ``wrong_replica``,
        which makes the client re-send to the right process.
        """
        if conv.host_id is None or host_registry is None:
            return
        if host_registry.get(conv.host_id) is not None:
            return
        if host_store is not None:
            from omnigent.stores.host_store import host_is_live

            host = await asyncio.to_thread(host_store.get_host, conv.host_id)
            if host is not None and host_is_live(host):
                raise WrongReplicaError(
                    f"host {host.name or conv.host_id!r} is on another replica",
                    host_id=conv.host_id,
                )
        raise OmnigentError(
            "The huddle's host is offline; reconnect the host and try again",
            code=ErrorCode.CONFLICT,
        )

    async def _resolve_participant(
        entry: HuddleParticipantInput,
        *,
        user_id: str | None,
        host_id: str | None,
        default_role: HuddleRole = "participant",
    ) -> HuddleParticipantSpec:
        """Validate one roster entry the way session create validates its agent and harness."""
        from omnigent.db.utils import builtin_agent_id
        from omnigent.harness_aliases import canonicalize_harness
        from omnigent.native.native_coding_agents import native_coding_agent_for_harness
        from omnigent.server.routes._session_create_validation import (
            validate_session_agent,
            validate_session_model_metadata,
        )
        from omnigent.server.routes._session_harness_readiness import (
            validate_create_harness_readiness,
        )
        from omnigent.server.routes._sessions.helpers import _validated_harness_override

        harness = canonicalize_harness(entry.harness) or entry.harness.strip()
        agent_id = entry.agent_id
        if agent_id is None:
            native = native_coding_agent_for_harness(harness)
            if native is None:
                raise OmnigentError(
                    f"No built-in agent runs harness {entry.harness!r}; pass agent_id",
                    code=ErrorCode.INVALID_INPUT,
                )
            agent_id = builtin_agent_id(native.agent_name)
        agent = await validate_session_agent(
            user_id=user_id,
            agent_id=agent_id,
            agent_store=agent_store,
            permission_store=permission_store,
            conversation_store=conversation_store,
        )
        harness = await asyncio.to_thread(_validated_harness_override, harness, agent) or harness
        model = (entry.model or "").strip() or HUDDLE_DEFAULT_MODEL
        if model != HUDDLE_DEFAULT_MODEL:
            validate_session_model_metadata(model_override=model, reasoning_effort=None)
        await validate_create_harness_readiness(
            harness=harness,
            host_id=host_id,
            parent_session_id=None,
            inherited_runner_id=None,
            user_id=user_id,
            conversation_store=conversation_store,
            host_store=host_store,
        )
        return HuddleParticipantSpec(
            id=entry.id,
            harness=harness,
            model=model,
            agent_id=agent.id,
            display_name=entry.display_name,
            role=entry.role or default_role,
            stance=entry.stance,
        )

    @router.post("/huddles", status_code=201, response_model=HuddleActionResponse)
    async def create_huddle(
        request: Request,
        body: CreateHuddleRequest,
    ) -> HuddleActionResponse:
        _require_huddles_enabled(request)
        user_id = require_user(request, auth_provider)

        if body.project_id is not None:
            project = (
                await asyncio.to_thread(project_store.get, body.project_id, user_id=user_id)
                if project_store is not None
                else None
            )
            if project is None:
                raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)

        workspace = body.workspace.strip() if body.workspace else None
        if body.host_id is not None:
            from omnigent.server.routes._session_create_validation import (
                validate_uploaded_bundle_host_workspace,
            )

            # Ownership, wrong-replica and on-host checks; returns the host's
            # canonical path. Participants have no spec boundary of their own.
            workspace = await validate_uploaded_bundle_host_workspace(
                user_id=user_id,
                host_id=body.host_id,
                workspace=workspace,
                spec_cwd=None,
                host_store=host_store,
                host_registry=host_registry,
            )
        elif body.git is not None:
            raise OmnigentError("git requires host_id", code=ErrorCode.INVALID_INPUT)

        participants = [
            await _resolve_participant(entry, user_id=user_id, host_id=body.host_id)
            for entry in body.participants
        ]

        git_branch: str | None = None
        labels: dict[str, str] = {}
        created_worktree_path: str | None = None
        if body.git is not None and body.host_id is not None:
            if body.git.existing_worktree:
                from omnigent.host.git_worktree import WorktreeError, validate_branch_name

                try:
                    validate_branch_name(body.git.branch_name)
                    git_branch = body.git.branch_name
                except WorktreeError as exc:
                    raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
            else:
                from omnigent.server.routes._host_worktree import (
                    WORKTREE_ROOT_LABEL_KEY,
                    worktree_root_fingerprint,
                )
                from omnigent.server.routes._sessions.helpers import _create_session_worktree

                created = await _create_session_worktree(
                    host_id=body.host_id,
                    source_repo=workspace,
                    git=body.git,
                    request=request,
                )
                created_worktree_path = created.worktree_path
                workspace = created.workspace or created.worktree_path
                git_branch = created.branch
                # Marks the worktree as Omnigent-made, so deleting the huddle
                # with its branch removes exactly this worktree.
                labels[WORKTREE_ROOT_LABEL_KEY] = worktree_root_fingerprint(created.worktree_path)

        try:
            parent, state = await coordinator.create_huddle(
                mode=body.mode,
                prompt=body.prompt,
                participants=participants,
                max_rounds=body.max_rounds,
                title=body.title,
                host_id=body.host_id,
                workspace=workspace,
                git_branch=git_branch,
                project_id=body.project_id,
                labels=labels,
                owner_user_id=user_id,
            )
        except BaseException:
            if created_worktree_path is not None and body.host_id is not None and git_branch:
                from omnigent.server.routes._sessions.helpers import (
                    _remove_session_worktree_best_effort,
                )

                with contextlib.suppress(Exception):
                    await asyncio.shield(
                        _remove_session_worktree_best_effort(
                            host_id=body.host_id,
                            worktree_path=created_worktree_path,
                            branch=git_branch,
                            delete_branch=True,
                            host_registry=host_registry,
                            reason="huddle-create-failed",
                        )
                    )
            raise

        from omnigent.server.routes._sessions.helpers import _grant_default_public

        await _grant_default_public(
            request.app.state,
            permission_store,
            parent.id,
            managed=False,
            workspace=workspace,
            host_id=body.host_id,
        )
        return HuddleActionResponse(
            id=parent.id,
            dissolved=False,
            session_id=parent.id,
            huddle=state.model_dump(mode="json"),
        )

    @router.post("/huddles/{huddle_id}/messages", response_model=HuddleActionResponse)
    async def post_huddle_message(
        request: Request,
        huddle_id: str,
        body: HuddleMessageRequest,
    ) -> HuddleActionResponse:
        _require_huddles_enabled(request)
        user_id, conv = await _require_edit(request, huddle_id)
        await _require_host_here(conv)
        state = await coordinator.post_user_message(huddle_id, body.prompt, acting_user_id=user_id)
        return HuddleActionResponse(
            id=huddle_id,
            session_id=huddle_id,
            huddle=state.model_dump(mode="json"),
        )

    @router.post("/huddles/{huddle_id}/pause", response_model=HuddleActionResponse)
    async def pause_huddle(
        request: Request,
        huddle_id: str,
    ) -> HuddleActionResponse:
        _require_huddles_enabled(request)
        user_id, _ = await _require_edit(request, huddle_id)
        state = await coordinator.pause(huddle_id, acting_user_id=user_id)
        return HuddleActionResponse(
            id=huddle_id,
            session_id=huddle_id,
            huddle=state.model_dump(mode="json"),
        )

    @router.post("/huddles/{huddle_id}/resume", response_model=HuddleActionResponse)
    async def resume_huddle(
        request: Request,
        huddle_id: str,
    ) -> HuddleActionResponse:
        _require_huddles_enabled(request)
        user_id, conv = await _require_edit(request, huddle_id)
        await _require_host_here(conv)
        state = await coordinator.resume(huddle_id, acting_user_id=user_id)
        return HuddleActionResponse(
            id=huddle_id,
            session_id=huddle_id,
            huddle=state.model_dump(mode="json"),
        )

    @router.patch("/huddles/{huddle_id}/config", response_model=HuddleActionResponse)
    async def update_huddle_config(
        request: Request,
        huddle_id: str,
        body: UpdateHuddleConfigRequest,
    ) -> HuddleActionResponse:
        _require_huddles_enabled(request)
        user_id, conv = await _require_edit(request, huddle_id)

        participants: list[HuddleParticipantSpec] | None = None
        if body.participants is not None:
            if conv.huddle_state is None:
                raise OmnigentError("Session is not a Huddle", code=ErrorCode.INVALID_INPUT)
            current = {
                participant.id: participant
                for participant in HuddleState.model_validate(conv.huddle_state).participants
            }
            participants = []
            for entry in body.participants:
                existing = current.get(entry.id) if entry.id else None
                model = (entry.model or "").strip() or HUDDLE_DEFAULT_MODEL
                if (
                    existing is not None
                    and existing.agent_id
                    and (entry.harness, model) == (existing.harness, existing.model)
                ):
                    # Unchanged agent: nothing to re-validate against the host.
                    participants.append(
                        HuddleParticipantSpec(
                            id=existing.id,
                            harness=existing.harness,
                            model=existing.model,
                            agent_id=existing.agent_id,
                            display_name=entry.display_name,
                            role=existing.role,
                            stance=entry.stance,
                        )
                    )
                    continue
                participants.append(
                    await _resolve_participant(
                        entry,
                        user_id=user_id,
                        host_id=conv.host_id,
                        default_role=existing.role if existing is not None else "participant",
                    )
                )
            if any(spec.id is None or spec.id not in current for spec in participants):
                # New sessions (and their directories) are created on the host.
                await _require_host_here(conv)

        result = await coordinator.update_config(
            huddle_id,
            max_rounds=body.max_rounds,
            participants=participants,
            acting_user_id=user_id,
        )
        if result.get("dissolved"):
            survivor_id = str(result["session_id"])
            return HuddleActionResponse(
                id=survivor_id,
                dissolved=True,
                session_id=survivor_id,
                huddle=None,
            )
        return HuddleActionResponse(
            id=huddle_id,
            dissolved=False,
            session_id=huddle_id,
            huddle=result.get("huddle"),
        )

    @router.patch(
        "/huddles/{huddle_id}/participants/{participant_id}",
        response_model=HuddleActionResponse,
    )
    async def update_huddle_participant(
        request: Request,
        huddle_id: str,
        participant_id: str,
        body: UpdateHuddleParticipantRequest,
    ) -> HuddleActionResponse:
        """Pause or resume one agent; allowed while the huddle is running."""
        _require_huddles_enabled(request)
        user_id, _ = await _require_edit(request, huddle_id)
        state = await coordinator.set_participant_paused(
            huddle_id, participant_id, body.paused, acting_user_id=user_id
        )
        return HuddleActionResponse(
            id=huddle_id,
            session_id=huddle_id,
            huddle=state.model_dump(mode="json"),
        )

    @router.post("/huddles/{huddle_id}/verdict", response_model=HuddleActionResponse)
    async def call_debate_verdict(
        request: Request,
        huddle_id: str,
    ) -> HuddleActionResponse:
        _require_huddles_enabled(request)
        user_id, conv = await _require_edit(request, huddle_id)
        await _require_host_here(conv)
        state = await coordinator.call_verdict(huddle_id, acting_user_id=user_id)
        return HuddleActionResponse(
            id=huddle_id,
            session_id=huddle_id,
            huddle=state.model_dump(mode="json"),
        )

    @router.post("/huddles/{huddle_id}/winner", response_model=PickWinnerResponse)
    async def pick_competition_winner(
        request: Request,
        huddle_id: str,
        body: PickHuddleWinnerRequest,
    ) -> PickWinnerResponse:
        _require_huddles_enabled(request)
        await _require_edit(request, huddle_id)
        result = await coordinator.pick_winner(huddle_id, body.participant_id)
        return PickWinnerResponse(
            winner_participant_id=result["winner_participant_id"],
            child_session_id=result["child_session_id"],
        )

    return router
