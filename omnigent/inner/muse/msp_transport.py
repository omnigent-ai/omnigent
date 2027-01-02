"""Concrete :class:`MuseTransport` backed by the vendored MSP client."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, cast

from omnigent.harness_startup_config import resolve_harness_path
from omnigent.inner.agent_env import clean_agent_env

from .msp_client import (
    MspApprovalRequested,
    MspClient,
    MspConnectionClosed,
    MspError,
    MspItemUpdate,
    MspProtocolError,
    MspTextDelta,
    MspTokenUsage,
    MspTurnCompleted,
)
from .muse_executor import (
    MuseApprovalChoice,
    MuseApprovalRequested,
    MuseCompactionCompleted,
    MuseEvent,
    MuseImageInput,
    MuseInputPart,
    MuseReasoningDelta,
    MuseTextDelta,
    MuseTextInput,
    MuseToolCall,
    MuseTransportError,
    MuseTurnFinished,
    MuseTurnStarted,
)
from .runtime_config import PROVIDERS
from .sandbox_launch import MuseLaunch, MuseSandbox, MuseSandboxError

JsonObject = dict[str, Any]
_DEFAULT_TURN_IDLE_TIMEOUT = 300.0
logger = logging.getLogger(__name__)


def _spawn_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the deny-by-default environment supplied to ``muse serve``."""
    return clean_agent_env(source=source)


def _package_version() -> str:
    try:
        return version("omnigent")
    except PackageNotFoundError:
        return "0.0.0"


def _object(value: object) -> JsonObject:
    return dict(value) if isinstance(value, dict) else {}


def _first_str(*values: object) -> str | None:
    return next((value for value in values if isinstance(value, str) and value), None)


def _cleanup_abandoned_launch(task: asyncio.Future[MuseLaunch]) -> None:
    if not task.cancelled() and task.exception() is None:
        launch = task.result()
        launch.cleanup()
        stop_helpers = getattr(launch, "stop_helpers", None)
        if callable(stop_helpers):
            stop_helpers()


class MspTransport:
    """Adapt one owned ``muse serve`` process to executor-level events."""

    def __init__(
        self,
        client: MspClient | None = None,
        *,
        executable: str | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        env_passthrough: Sequence[str] = (),
        provider: str | None = None,
        idle_timeout: float = _DEFAULT_TURN_IDLE_TIMEOUT,
        sandbox: MuseSandbox | None = None,
    ) -> None:
        if idle_timeout <= 0:
            raise ValueError("idle_timeout must be greater than zero")
        if sandbox is not None and cwd is not None and Path(cwd).resolve() != sandbox.workspace:
            raise ValueError(
                f"cwd {cwd!r} differs from the sandbox workspace "
                f"{str(sandbox.workspace)!r}; a sandboxed Muse runs in its workspace"
            )
        self._client = client
        self._executable = executable
        self._cwd = cwd
        self._env = env
        self._env_passthrough = tuple(env_passthrough)
        self._provider = provider
        self._idle_timeout = idle_timeout
        self._sandbox = sandbox
        self._stop_launch_helpers: Callable[[], None] | None = None
        self._spawn_lock = asyncio.Lock()
        self._approval_requirements: dict[tuple[str, str], JsonObject] = {}
        self._item_kinds: dict[str, str] = {}
        self._active_provider: str | None = None

    @classmethod
    async def spawn(
        cls,
        *,
        executable: str | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        env_passthrough: Sequence[str] = (),
        provider: str | None = None,
        idle_timeout: float = _DEFAULT_TURN_IDLE_TIMEOUT,
        sandbox: MuseSandbox | None = None,
    ) -> MspTransport:
        transport = cls(
            executable=executable,
            cwd=cwd,
            env=env,
            env_passthrough=env_passthrough,
            provider=provider,
            idle_timeout=idle_timeout,
            sandbox=sandbox,
        )
        transport._client = await transport._spawn_client()
        return transport

    async def _get_client(self) -> MspClient:
        # Concurrent callers after a respawn must share one host, not each
        # start (and leak) their own.
        async with self._spawn_lock:
            if self._client is None:
                self._client = await self._spawn_client()
            return self._client

    async def _spawn_client(self) -> MspClient:
        binary = (
            self._executable
            or resolve_harness_path("muse")
            or os.environ.get("OMNIGENT_MUSE_PATH")
            or "muse"
        )
        args = ["serve"]
        if self._provider is not None:
            args.extend(("--provider", self._provider))
        env = clean_agent_env(extra_allowed=self._env_passthrough, source=self._env)
        argv, cwd = [binary, *args], self._cwd
        cleanup: Callable[[], None] | None = None
        stop_helpers: Callable[[], None] | None = None
        if self._sandbox is not None:
            # Rebuilt from the same resolved sandbox on every (re)spawn. The
            # launch does file work (login copy, launcher script) and may start
            # parent-side egress/git-SSH helpers, so it runs off the event loop.
            pending = asyncio.ensure_future(
                asyncio.to_thread(self._sandbox.launch, binary, args, env)
            )
            try:
                launch = await asyncio.shield(pending)
            except asyncio.CancelledError:
                # The thread still finishes; remove the launcher and stop helpers.
                pending.add_done_callback(_cleanup_abandoned_launch)
                raise
            except (MuseSandboxError, OSError) as exc:
                raise MuseTransportError(
                    f"cannot launch sandboxed Muse: {exc}", transport_dead=True
                ) from exc
            argv, cwd, env = list(launch.argv), launch.cwd, launch.env
            cleanup = launch.cleanup
            candidate = getattr(launch, "stop_helpers", None)
            if callable(candidate):
                stop_helpers = cast(Callable[[], None], candidate)
        try:
            client = await MspClient.spawn(
                argv,
                cwd=cwd,
                env=env,
                client_version=_package_version(),
                client_title="Omnigent Muse",
            )
        except BaseException:
            if stop_helpers is not None:
                stop_helpers()
            raise
        finally:
            if cleanup is not None:
                cleanup()
        client.set_server_request_handler(self._server_request_handler)
        previous_helpers, self._stop_launch_helpers = (
            self._stop_launch_helpers,
            stop_helpers,
        )
        if previous_helpers is not None:
            previous_helpers()
        return client

    @staticmethod
    async def _server_request_handler(method: str, params: JsonObject) -> JsonObject:
        del params
        if method == "approval/request":
            return {}
        raise MspError(
            -32601,
            f"unsupported Muse host request {method}",
            kind="method_not_found",
        )

    @property
    def active_provider(self) -> str | None:
        """Provider Muse reported for the current session, if any."""
        return self._active_provider

    async def start_session(
        self,
        *,
        workspace_root: str | None,
        model: str | None,
        approval_mode: str,
        mcp_servers: dict[str, JsonObject] | None = None,
    ) -> str:
        try:
            client = await self._get_client()
            session = await client.start_session(
                workspace_root=workspace_root,
                model_id=model,
                approval_mode=approval_mode,
                mcp_servers=mcp_servers,
            )
            session_id = _first_str(session.get("sessionId"), session.get("id"))
            if session_id is None:
                raise MspProtocolError("session/start returned no session id")
            # Nullable in MSP: a logged-out host may not have resolved a provider.
            # Only known provider ids are kept, so host-supplied text never
            # reaches user-facing auth diagnostics; anything else is unreported.
            provider_id = _first_str(session.get("providerId"))
            self._active_provider = provider_id if provider_id in PROVIDERS else None
            return session_id
        except (MspConnectionClosed, MspError, MspProtocolError) as exc:
            raise await self._handle_error(exc) from exc

    async def set_model(self, session_id: str, model: str) -> None:
        try:
            client = await self._get_client()
            result = await client.set_model(session_id, model)
        except MspError as exc:
            # A rejected session/setModel leaves the established session and
            # its previous model intact.
            raise self._error(exc, preserve_session=True) from exc
        except (MspConnectionClosed, MspProtocolError) as exc:
            raise await self._handle_error(exc) from exc
        status = result.get("status")
        if status in {"rejected", "failed"}:
            reason = _first_str(result.get("reason"), result.get("message"))
            detail = f": {reason}" if reason else ""
            raise MuseTransportError(
                f"Muse rejected session/setModel ({status}){detail}",
                preserve_session=True,
            )

    @staticmethod
    def _wire_parts(
        *, text: str | None, parts: Sequence[MuseInputPart] | None
    ) -> list[JsonObject]:
        if parts is not None and text is not None:
            raise ValueError("pass either parts or text, not both")
        if parts is None:
            if text is None:
                raise ValueError("either parts or text must be provided")
            return [{"type": "text", "text": text}]
        wire: list[JsonObject] = []
        for part in parts:
            if isinstance(part, MuseTextInput):
                wire.append({"type": "text", "text": part.text})
            elif isinstance(part, MuseImageInput):
                wire.append(
                    {
                        "type": "image",
                        "mediaType": part.media_type,
                        "base64Data": part.base64_data,
                    }
                )
        return wire

    async def run_turn(
        self,
        session_id: str,
        *,
        parts: Sequence[MuseInputPart] | None = None,
        text: str | None = None,
        reasoning_effort: str | None = None,
    ) -> AsyncIterator[MuseEvent]:
        wire_parts = self._wire_parts(text=text, parts=parts)
        try:
            client = await self._get_client()
            with client.open_stream(session_id) as stream:
                try:
                    turn_id = await client.send_turn(
                        session_id,
                        wire_parts,
                        reasoning_effort=reasoning_effort,
                    )
                except MspError as exc:
                    # A rejected turn/start request leaves the established
                    # session idle and available for another turn.
                    raise self._error(exc, preserve_session=True) from exc
                yield MuseTurnStarted(turn_id)
                latest_usage: JsonObject = {}
                events = stream.follow(turn_id)
                while True:
                    try:
                        async with asyncio.timeout(self._idle_timeout):
                            event = await anext(events)
                    except StopAsyncIteration:
                        break
                    except TimeoutError as exc:
                        raise MuseTransportError(
                            f"Muse turn produced no events for {self._idle_timeout:g}s",
                            retryable=True,
                        ) from exc
                    if isinstance(event, MspTextDelta):
                        kind = self._item_kinds.get(event.item_id)
                        if kind == "reasoning" or (
                            event.field is not None and event.field.startswith("summary.")
                        ):
                            yield MuseReasoningDelta(event.delta)
                        elif kind in {None, "agentMessage"} and event.field in {
                            None,
                            "text",
                        }:
                            yield MuseTextDelta(event.delta)
                    elif isinstance(event, MspItemUpdate):
                        item_event = self._item(event)
                        if item_event is not None:
                            yield item_event
                    elif isinstance(event, MspTokenUsage):
                        latest_usage = self._usage(
                            prompt_tokens=event.prompt_tokens,
                            output_tokens=event.output_tokens,
                            total_tokens=event.total_tokens,
                        )
                    elif isinstance(event, MspApprovalRequested):
                        yield self._approval(event)
                    elif isinstance(event, MspTurnCompleted):
                        usage = (
                            self._usage(
                                prompt_tokens=event.usage.get("inputTokens"),
                                output_tokens=event.usage.get("outputTokens"),
                                total_tokens=event.usage.get("totalTokens"),
                                cached_tokens=event.usage.get("cachedTokens"),
                                reasoning_tokens=event.usage.get("reasoningTokens"),
                            )
                            or latest_usage
                        )
                        state = event.terminal or "completed"
                        if state in {"canceled", "retracted"}:
                            state = "cancelled"
                        elif event.error_kind is not None and state == "completed":
                            state = "failed"
                        yield MuseTurnFinished(
                            turn_id=event.turn_id or turn_id,
                            state=state,
                            usage=usage,
                            error=event.error_message or event.reason,
                            error_kind=event.error_kind,
                            retryable=event.error_retryable is True,
                        )
        except (MspConnectionClosed, MspError, MspProtocolError) as exc:
            raise await self._handle_error(exc) from exc

    async def decide_approval(self, session_id: str, approval_id: str, choice_id: str) -> None:
        key = (session_id, approval_id)
        requirement_id = self._approval_requirements.get(
            key,
            {"approvalId": approval_id, "sourceIndex": 0},
        )
        try:
            client = await self._get_client()
            await client.decide_approval(session_id, approval_id, choice_id, requirement_id)
        except (MspConnectionClosed, MspError, MspProtocolError) as exc:
            raise await self._handle_error(exc) from exc
        self._approval_requirements.pop(key, None)

    async def steer_turn(
        self,
        session_id: str,
        turn_id: str,
        *,
        parts: Sequence[MuseInputPart],
    ) -> bool:
        try:
            client = await self._get_client()
            result = await client.steer_turn(
                session_id,
                turn_id,
                self._wire_parts(text=None, parts=parts),
            )
        except (MspConnectionClosed, MspError, MspProtocolError) as exc:
            raise await self._handle_error(exc) from exc
        return result.get("status") == "accepted"

    async def interrupt_turn(self, session_id: str, turn_id: str | None) -> bool:
        try:
            client = await self._get_client()
            result = await client.interrupt_turn(session_id, turn_id=turn_id)
        except (MspConnectionClosed, MspError, MspProtocolError) as exc:
            raise await self._handle_error(exc) from exc
        status = result.get("status")
        return status not in {"noop", "notRunning", "not_running", False}

    async def close(self) -> None:
        await self._discard_client()

    async def _discard_client(self) -> None:
        client, self._client = self._client, None
        stop_helpers, self._stop_launch_helpers = self._stop_launch_helpers, None
        self._approval_requirements.clear()
        self._item_kinds.clear()
        try:
            if client is not None:
                await client.close()
        finally:
            if stop_helpers is not None:
                stop_helpers()

    async def _handle_error(
        self, exc: Exception, *, preserve_session: bool = False
    ) -> MuseTransportError:
        transport_dead = isinstance(exc, MspConnectionClosed)
        if transport_dead:
            try:
                await self._discard_client()
            except Exception:
                # Preserve the connection failure that proved the transport dead.
                logger.debug("Muse dead client cleanup failed", exc_info=True)
        return self._error(
            exc,
            preserve_session=preserve_session,
            transport_dead=transport_dead,
        )

    def _approval(self, event: MspApprovalRequested) -> MuseApprovalRequested:
        raw = event.raw
        requirement_id = _object(raw.get("currentRequirementId"))
        if not requirement_id:
            requirement_id = {"approvalId": event.approval_id, "sourceIndex": 0}
        self._approval_requirements[(event.session_id, event.approval_id)] = requirement_id
        raw_choices = raw.get("availableChoices") or []
        choices: list[MuseApprovalChoice] = []
        if isinstance(raw_choices, Sequence) and not isinstance(raw_choices, str):
            for value in raw_choices:
                choice = _object(value)
                choice_id = _first_str(choice.get("choiceId"), choice.get("id"))
                if choice_id is None:
                    continue
                label = _first_str(choice.get("label"), choice.get("title")) or choice_id
                decision = _first_str(
                    choice.get("decision"), choice.get("kind"), choice.get("value")
                )
                scope = _first_str(choice.get("scope")) or "once"
                choices.append(
                    MuseApprovalChoice(
                        choice_id,
                        label,
                        self._decision(decision or choice_id),
                        scope.lower(),
                    )
                )
        return MuseApprovalRequested(
            approval_id=event.approval_id,
            tool_name=_first_str(raw.get("toolName")) or "muse_action",
            arguments=raw.get("rawArgs", raw.get("arguments", raw.get("subject", {}))),
            choices=tuple(choices),
        )

    @staticmethod
    def _decision(value: str) -> str:
        normalized = value.lower()
        if normalized.startswith(("approved", "allow", "approve", "accept")):
            return "allow"
        if normalized.startswith(("denied", "deny", "reject", "abort", "timedout")):
            return "deny"
        if any(word in normalized for word in ("deny", "reject", "abort")):
            return "deny"
        if any(word in normalized for word in ("allow", "approve", "accept")):
            return "allow"
        return normalized

    def _item(self, event: MspItemUpdate) -> MuseToolCall | MuseCompactionCompleted | None:
        item = event.item
        item_id = _first_str(item.get("itemId"), item.get("callId"))
        kind = _first_str(item.get("kind"))
        if item_id is not None and kind is not None:
            self._item_kinds[item_id] = kind
        if kind == "compaction":
            if event.phase != "completed" or item.get("outcome") != "compacted":
                return None
            tokens = item.get("tokensAfter", item.get("tokensBefore"))
            return MuseCompactionCompleted(
                summary=_first_str(item.get("fallbackText"))
                or "[Muse compaction: context was compacted]",
                token_count=(
                    tokens if isinstance(tokens, int) and not isinstance(tokens, bool) else 0
                ),
            )
        if kind != "toolCall" or item_id is None:
            return None
        status = _first_str(item.get("status")) or (
            "started" if event.phase == "started" else "completed"
        )
        state = {
            "in_progress": "inProgress",
            "succeeded": "completed",
            "timed_out": "timedOut",
        }.get(status, status)
        return MuseToolCall(
            call_id=_first_str(item.get("callId"), item_id) or item_id,
            name=_first_str(item.get("tool")) or "tool",
            arguments=item.get("args", {}),
            state=state,
            output=item.get("visibleOutput"),
            error=_first_str(item.get("failureReason"), item.get("failureKind")),
            duration_ms=float(item.get("durationMs", 0) or 0),
        )

    @staticmethod
    def _usage(
        *,
        prompt_tokens: int | None,
        output_tokens: int | None,
        total_tokens: int | None,
        cached_tokens: int | None = None,
        reasoning_tokens: int | None = None,
    ) -> JsonObject:
        usage: JsonObject = {}
        if prompt_tokens is not None:
            usage["inputTokens"] = prompt_tokens
        if output_tokens is not None:
            usage["outputTokens"] = output_tokens
        if total_tokens is not None:
            usage["totalTokens"] = total_tokens
        if cached_tokens is not None:
            usage["cachedTokens"] = cached_tokens
        if reasoning_tokens is not None:
            usage["reasoningTokens"] = reasoning_tokens
        return usage

    @staticmethod
    def _error(
        exc: Exception,
        *,
        preserve_session: bool = False,
        transport_dead: bool = False,
    ) -> MuseTransportError:
        retryable = isinstance(exc, MspConnectionClosed) or (
            isinstance(exc, MspError) and exc.retryable is True
        )
        return MuseTransportError(
            str(exc),
            retryable=retryable,
            preserve_session=preserve_session,
            transport_dead=transport_dead,
        )
