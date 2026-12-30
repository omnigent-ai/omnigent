"""Reject known-unavailable harnesses before creating a session."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_aliases import canonicalize_harness, native_terminal_name
from omnigent.harness_availability import HARNESS_TMUX_UNAVAILABLE, harness_launch_availability
from omnigent.host.frames import CAP_CODEX_PLAN_AT_LAUNCH
from omnigent.onboarding.provider_config import _EXECUTOR_TYPE_HARNESS_ALIASES
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY
from omnigent.stores.host_store import HostStore
from omnigent.util.tmux_compat import MIN_TMUX_VERSION_HINT

if TYPE_CHECKING:
    from fastapi import Request

    from omnigent.server.host_registry import HostRegistry


async def validate_create_harness_readiness(
    *,
    harness: str | None,
    host_id: str | None,
    parent_session_id: str | None,
    inherited_runner_id: str | None,
    user_id: str | None,
    conversation_store: ConversationStore,
    host_store: HostStore | None,
    parent: Conversation | None = None,
) -> None:
    """Check resolved placement after parent authorization and before persistence.

    Children on an existing runner use their ancestor's host. Legacy hosts
    without readiness reports remain unknown; host launch checks still apply.
    """
    from omnigent.server.routes._host_launch import resolve_host_owner

    if host_store is None or not harness or harness == "auto":
        return
    if inherited_runner_id is not None:
        from omnigent.runner.routing import routing_host_id

        if parent is None and parent_session_id:
            parent = await asyncio.to_thread(
                conversation_store.get_conversation, parent_session_id
            )
        host_id = (
            await asyncio.to_thread(
                routing_host_id, parent, conversation_store, max_ancestor_reads=16
            )
            if parent is not None
            else None
        )
        host = await asyncio.to_thread(host_store.get_host, host_id) if host_id else None
    elif host_id:
        host = await asyncio.to_thread(
            resolve_host_owner, user_id=user_id, host_id=host_id, host_store=host_store
        )
    else:
        host = None
    if host is None:
        return
    # Sharing a parent session does not grant access to its host telemetry.
    if user_id is not None and host.user_id != user_id:
        return
    available, reason = harness_launch_availability(harness, host.configured_harnesses)
    if available is not False:
        return
    if reason == HARNESS_TMUX_UNAVAILABLE:
        raise OmnigentError(
            f"Harness {harness!r} needs tmux {MIN_TMUX_VERSION_HINT} or newer on the target "
            "host. Install or upgrade tmux there (macOS: `brew install tmux`), then check "
            "the harness again. If Omnigent still can't find it, quit and reopen the "
            "Omnigent app, or choose another harness.",
            code=ErrorCode.HARNESS_NOT_CONFIGURED,
        )
    raise OmnigentError(
        f"Harness {harness!r} is not configured on the target host ({reason}). "
        "Install or configure the harness on that host, or choose an available harness.",
        code=ErrorCode.HARNESS_NOT_CONFIGURED,
    )


def _profile_harness_id(harness: str) -> str:
    """Fold aliases and executor-type spellings (``claude_sdk``) to one harness id."""
    canonical = canonicalize_harness(harness) or harness
    return _EXECUTOR_TYPE_HARNESS_ALIASES.get(canonical, canonical)


def new_sandbox_harnesses(
    request: Request,
    *,
    host_type: str,
    sandbox_provider: str | None,
    inherits_runner: bool,
    parent_session_id: str | None,
) -> tuple[str, ...] | None:
    """The harnesses a create's new sandbox provider ships, or ``None`` when ungated.

    Only a new top-level session that provisions a sandbox is gated. A child, or a
    continuation on its source's runner, runs under that session's setup: its runner, or
    a saved profile reference that keeps no harness list.
    """
    deployment = getattr(request.app.state, "sandbox_config", None)
    if (
        host_type != "managed"
        or inherits_runner
        or parent_session_id is not None
        or deployment is None
    ):
        return None
    config = deployment.for_provider(sandbox_provider)
    return config.shipped_harnesses if config is not None else None


def validate_sandbox_profile_harness(
    *,
    harness: str | None,
    sandbox_profile: Mapping[str, Any] | None,
    provider_harnesses: Sequence[str] | None = None,
) -> None:
    """Refuse a harness the new sandbox's image doesn't ship.

    A new sandbox has no host readiness report yet, so a declaration is the only
    signal before launch. The selected profile's list wins; without one, the provider's
    ``shipped_harnesses`` decide. Nothing declared means nothing is gated.
    """
    if not harness or harness == "auto":
        return
    profile_harnesses = sandbox_profile.get("harnesses") if sandbox_profile is not None else None
    shipped = profile_harnesses if profile_harnesses is not None else provider_harnesses
    if shipped is None:
        return
    if _profile_harness_id(harness) in {_profile_harness_id(item) for item in shipped}:
        return
    if sandbox_profile is None or profile_harnesses is None:
        raise OmnigentError(
            f"Harness {harness!r} isn't installed on this sandbox. Choose another harness.",
            code=ErrorCode.HARNESS_NOT_CONFIGURED,
        )
    raise OmnigentError(
        f"Harness {harness!r} isn't installed on the "
        f"{sandbox_profile.get('name') or sandbox_profile.get('id')!r} sandbox profile. "
        "Choose another harness or sandbox profile.",
        code=ErrorCode.HARNESS_NOT_CONFIGURED,
    )


def require_codex_plan_launch_support(
    *,
    harness: str | None,
    host_id: str | None,
    labels: Mapping[str, str],
    host_registry: HostRegistry | None,
) -> None:
    """Refuse a Plan-mode Codex create on a connected host whose runner would start in Default.

    Call only after host ownership is authorized so the 409 never reveals another
    user's host build.
    """
    if (
        host_id is None
        or host_registry is None
        or native_terminal_name(harness) != "codex"
        or labels.get(CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY) != "plan"
    ):
        return
    if not host_registry.host_may_support(host_id, CAP_CODEX_PLAN_AT_LAUNCH):
        raise OmnigentError(
            "This host is too old to start a Codex session in Plan mode. Update "
            "omnigent on the host and reconnect it, or turn Plan mode off, then try again.",
            code=ErrorCode.CONFLICT,
        )
