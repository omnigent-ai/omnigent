"""Reject known-unavailable harnesses before creating a session."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING

import httpx

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_aliases import native_terminal_name
from omnigent.harness_availability import HARNESS_TMUX_UNAVAILABLE, harness_launch_availability
from omnigent.host.frames import CAP_CODEX_PLAN_AT_LAUNCH
from omnigent.server.routes.sandbox_inference import configured_snapshot
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY
from omnigent.stores.host_store import HostStore
from omnigent.util.tmux_compat import MIN_TMUX_VERSION_HINT

if TYPE_CHECKING:
    from omnigent.runner.routing import RunnerRouter
    from omnigent.server.host_registry import HostRegistry

_logger = logging.getLogger(__name__)
# The runner may list the launch's models with Codex before it answers.
_CODEX_MODEL_AVAILABILITY_TIMEOUT_S = 10.0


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


async def require_codex_child_model_available(
    conversation: Conversation,
    *,
    requested_model: str | None,
    harness: str | None,
    runner_router: RunnerRouter | None,
) -> None:
    """Refuse a Codex child whose requested model its runner's launch does not list.

    Call after the child is persisted, so the runner can resolve its spec, and
    only for an unbound launch, which the server has no model list for. An
    undecided or failed check admits the child; its launch still falls back.
    """
    model = requested_model.strip() if requested_model is not None else None
    if (
        not model
        or conversation.model_override != model
        or native_terminal_name(harness) != "codex"
        or configured_snapshot(conversation.inference_snapshot)
    ):
        return
    from omnigent.server.routes._sessions.helpers import _get_runner_client

    runner_client = await _get_runner_client(
        conversation.id, runner_router, conversation=conversation
    )
    if runner_client is None:
        return
    try:
        # Tunnel transports ignore HTTPX timeouts; bound headers and body consumption.
        response = await asyncio.wait_for(
            runner_client.post(
                f"/v1/sessions/{conversation.id}/codex-model-availability",
                json={
                    "model": model,
                    "terminal_launch_args": conversation.terminal_launch_args or [],
                },
                timeout=_CODEX_MODEL_AVAILABILITY_TIMEOUT_S,
            ),
            timeout=_CODEX_MODEL_AVAILABILITY_TIMEOUT_S,
        )
        result = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ConnectionError, ValueError, TimeoutError):
        _logger.warning(
            "Codex model availability check failed for session %s",
            conversation.id,
            exc_info=True,
        )
        return
    if not isinstance(result, dict) or result.get("available") is not False:
        return
    listed = result.get("models")
    models = (
        [model for model in listed if isinstance(model, str)] if isinstance(listed, list) else []
    )
    offered = f" Available models: {', '.join(models)}." if models else ""
    raise OmnigentError(
        f"Model {model!r} is not available for this agent's Codex launch.{offered}",
        code=ErrorCode.INVALID_INPUT,
    )
