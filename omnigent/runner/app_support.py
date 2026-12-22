"""Small helpers shared by the runner app and the modules split out of it."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, overload

import httpx

from omnigent.debug_logging import runner_primary_session_id
from omnigent.entities.scheduled_task import ScheduledRunLogContext
from omnigent.errors import (
    CodexSignerConfigurationError,
    HarnessConfigurationError,
    KimiAuthConfigurationError,
    OmnigentError,
)
from omnigent.inner.native_attachments import (
    framework_notice_block,
    has_unresolved_file_id,
    resolve_file_id_block,
)
from omnigent.inner.sandbox import HarnessSandboxValidationError
from omnigent.models.model_resolver import ModelResolutionError
from omnigent.process_logging import process_log_reference
from omnigent.runner.native import ResolvedSpec
from omnigent.spec.types import AgentSpec
from omnigent.util.json_types import JsonObject as _JsonObject

if TYPE_CHECKING:
    from omnigent.harnesses.claude_native.bridge import ClaudeNativeToolRelay

_logger = logging.getLogger("omnigent.runner.app")


class _TurnMessage(dict[str, Any]):
    """Keep input attribution through buffering/requeueing, outside the wire payload."""

    def __init__(self, body: _JsonObject, scheduled_run: ScheduledRunLogContext | None) -> None:
        super().__init__(body)
        self.scheduled_run = scheduled_run


def _message_scheduled_run(body: Mapping[str, Any] | None) -> ScheduledRunLogContext | None:
    """Internal wakes and ordinary dictionaries have no automation attribution."""
    return body.scheduled_run if isinstance(body, _TurnMessage) else None


def _queue_ahead_of_automations(
    buffer: list[Any], body: Mapping[str, Any], *, keep_first: bool = False
) -> None:
    """
    Buffer *body*: a person's message goes ahead of automations' messages, in arrival order.

    :param keep_first: The first buffered message keeps its place, such as one a sign-in
        refused, which was already being sent.
    """
    if _message_scheduled_run(body) is None:
        for index in range(1 if keep_first else 0, len(buffer)):
            if _message_scheduled_run(buffer[index]) is not None:
                buffer.insert(index, body)
                return
    buffer.append(body)


def _shared_scheduled_run(
    bodies: Sequence[Mapping[str, Any]],
) -> ScheduledRunLogContext | None:
    """Return the shared occurrence, or None when input contexts differ."""
    if not bodies:
        return None
    run = _message_scheduled_run(bodies[0])
    return run if all(_message_scheduled_run(body) == run for body in bodies) else None


def _client_safe_error_detail(exc: BaseException, *, context: str) -> str:
    """
    Log *exc* in full and return a detail string safe for clients.

    Raw exception text (``str(exc)``) can embed absolute paths, internal
    hostnames, PIDs, and other server-side state. The runner is reached via
    the AP server proxy and its error bodies are relayed to the caller, so
    the cause is logged here for operators while the HTTP response carries
    only fixed guidance for recognized errors. The structured ``error`` code
    that accompanies the detail already names the failure category for the caller.

    The runner's own log path is named so the reader can go read the cause
    instead of hunting for it; it is home-relative (``~/…``) so it points
    somewhere without leaking the account name.

    :param exc: The caught exception, e.g. a ``RuntimeError`` from a harness
        spawn or an ``InvalidPath`` from path validation.
    :param context: Short operator-facing label for the failing operation,
        e.g. ``"harness spawn"``. Appears only in the server log.
    :returns: A non-sensitive string safe to return to clients, e.g.
        ``"Request failed on the runner; see the runner log for details:
        ~/.omnigent/logs/runner/runner-conv_ab12.log"``.
    """
    _logger.warning(
        "%s failed: %s",
        context,
        exc,
        exc_info=exc,
        extra={"session_id": runner_primary_session_id()},
    )
    log_reference = process_log_reference("runner")
    detail = f"Request failed on the runner; see the runner log for details: {log_reference}"
    policy_error = exc.__cause__ if isinstance(exc, OmnigentError) else exc
    for candidate in (exc, policy_error):
        if isinstance(
            candidate,
            (CodexSignerConfigurationError, HarnessConfigurationError, KimiAuthConfigurationError),
        ):
            return f"{candidate.client_message} {detail}"
    if isinstance(policy_error, HarnessSandboxValidationError):
        return f"{policy_error.client_message} {detail}"
    if isinstance(exc, OmnigentError) and isinstance(policy_error, ModelResolutionError):
        return (
            "No default model could be resolved. Set 'executor.model' in the agent YAML "
            "or a provider 'models.default', or retry when model discovery is available. "
            f"{detail}"
        )
    return detail


_SpecEntry: TypeAlias = AgentSpec | ResolvedSpec
SpecResolver: TypeAlias = Callable[[str, str | None], Awaitable[_SpecEntry | None]]
_ResourceType: TypeAlias = Literal["environment", "terminal", "file"]


@overload
def _unwrap_spec_entry(entry: None) -> None: ...


@overload
def _unwrap_spec_entry(entry: _SpecEntry) -> AgentSpec: ...


def _unwrap_spec_entry(entry: _SpecEntry | None) -> AgentSpec | None:
    """Return the agent spec from a runner app cache entry."""
    return entry.spec if isinstance(entry, ResolvedSpec) else entry


class _BodyRequest:
    """Minimal stand-in for a Starlette ``Request`` exposing only ``json()``.

    Lets internal callers reuse a route handler that consumes the request
    solely for its JSON body (e.g. ``create_session_terminal``) without
    constructing a real ASGI ``Request``. Not a general Request substitute.
    """

    def __init__(self, body: _JsonObject) -> None:
        self._body = body

    async def json(self) -> _JsonObject:
        return self._body


@dataclasses.dataclass(frozen=True)
class _CommentRelayBinding:
    """A running comment relay plus the agent and bridge it was built for.

    A relay advertises the tool surface of one agent spec and writes it into
    one bridge directory. Recording both lets
    ``_ensure_comment_relay_started`` notice that the session moved to a
    different agent and replace the relay, instead of leaving the previous
    agent's surface advertised to the new harness.

    :param relay: The relay currently serving the session.
    :param spec_entry: Resolved spec the advertised surface was built from,
        compared by identity: the session spec cache hands back the same
        object until an agent switch or an agent update evicts it, so a
        changed object means the surface has to be rebuilt. ``None`` when
        the spec could not be resolved and the fallback surface was used.
    :param bridge_dir: Directory the relay wrote ``tool_relay.json`` into,
        e.g. ``Path("/tmp/omnigent-bridge/conv_abc123")``.
    :param workflows_enabled: Whether the workflow tools were advertised.
    :param routing_available: The routing stamp the advertised surface was built
        under; the advisor is advertised only while it is ``True``.
    :param host_chrome: Whether the browser tools were advertised as the host's
        Chrome performs them.
    """

    relay: ClaudeNativeToolRelay
    spec_entry: _SpecEntry | None
    bridge_dir: Path
    workflows_enabled: bool = False
    routing_available: bool = False
    host_chrome: bool = False
    memory_suppressed: bool = False


def _require_full_native_lock_coverage(
    dispatch: dict[str, dict[str, asyncio.Lock]],
) -> dict[str, dict[str, asyncio.Lock]]:
    """Fail fast if the native terminal lock dispatch is missing a harness.

    The launch and ensure paths index this map by ``agent.key``; a native
    harness absent from it raises ``KeyError`` mid terminal-ensure and surfaces
    to the user as a "malformed runner response (HTTP 500)". Asserting coverage
    at app construction catches a newly-added native harness that was not wired
    here immediately, rather than only when someone starts that harness.

    Scoped to the BUILT-IN native providers, not the merged registry: a
    community-contributed native harness wires its own launcher and must not be
    forced into this built-in dispatch (that would turn a localized per-launch
    failure into the whole runner failing to construct).
    """
    from omnigent.harness_plugins import _BUILTIN_NATIVE_PROVIDERS

    missing = {provider.key for provider in _BUILTIN_NATIVE_PROVIDERS} - set(dispatch)
    if missing:
        raise RuntimeError(
            f"native terminal lock dispatch is missing built-in harness(es): {sorted(missing)}"
        )
    return dispatch


async def _resolve_forwarded_message_content(
    content: list[_JsonObject],
    *,
    session_id: str,
    server_client: httpx.AsyncClient,
) -> list[_JsonObject]:
    """Resolve server-uploaded ``file_id`` blocks inside the runner.

    Remote Omnigent servers can forward session messages with raw file IDs
    because their file store is not available to the out-of-process
    runner. The runner can still fetch bytes through the session-scoped
    file resource endpoint and inline them before handing content to a
    harness. Blocks already resolved by the server pass through.
    """
    if not any(isinstance(block, dict) and has_unresolved_file_id(block) for block in content):
        return content

    resolved: list[_JsonObject] = []
    changed = False
    for block in content:
        result = None
        if isinstance(block, dict) and has_unresolved_file_id(block):
            result = await resolve_file_id_block(
                block, session_id=session_id, client=server_client
            )
        if result is None:
            resolved.append(block)
        else:
            new_block, notice = result
            resolved.append(new_block)
            if notice is not None:
                resolved.append(framework_notice_block(notice))
            changed = True

    return resolved if changed else content
