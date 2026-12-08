"""Streaming dictation route: the transcription WebSocket.

This module hosts the server-side speech-to-text surface behind the
composer mic button (``designs/server-dictation.md``):

- ``WS /v1/dictation/stream`` — one connection per dictation take.

Availability is advertised as ``dictation_available`` on ``GET /v1/info``
(the web UI's boot-time capability probe); cloud voice capabilities are
advertised on ``GET /v1/voice/capabilities``.

Wire protocol on the WebSocket
------------------------------

- **Client → server, binary frames**: raw 16 kHz mono s16le PCM. The
  browser worklet downsamples from the capture rate before sending.
- **Selection**: the main server accepts optional ``profile`` and ``provider``
  query parameters. Omit both to request the configured default engine.
- **Client → server, text frames**: JSON control messages.
  ``{"type": "stop"}`` asks the server to flush trailing audio and
  finish the take. Unknown shapes are ignored so future control
  messages don't break older servers.
- **Server → client, text frames**: JSON events.
    - ``{"type": "ready"}`` — sent once after the engine is ready;
      the client may start streaming audio.
    - ``{"type": "partial", "text": ...}`` — revisable in-progress
      utterance, throttled server-side.
    - ``{"type": "final", "text": ...}`` — a committed transcript
      segment. The client appends it and clears its partial region.
    - ``{"type": "stopped", "text": ...}`` — reply to ``stop``: the
      flushed tail utterance (possibly empty). The server closes the
      socket after sending it.
    - ``{"type": "error", "message": ...}`` — fatal; the server closes.

Auth
----

Dictation is not session-scoped — the new-chat composer dictates before
any session exists — so the check is identity-level only, matching
``GET /v1/harnesses``: when an auth provider is configured the caller
must be authenticated (the WebSocket handshake carries identity via the
ingress/dev proxy exactly like the terminal-attach socket); in
single-user/dev mode the route is open. Cloud takes also require the
caller's saved opt-in and a server-authorized provider or profile.

Capacity
--------

Decoding is CPU-bound, so concurrent takes are capped (default 2,
``OMNIGENT_DICTATION_MAX_STREAMS``). Over-cap connections are accepted
and immediately closed with code 1013 (try again later) so the client
can distinguish "busy" from "broken".
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable, Mapping
from typing import Any, Final

import anyio
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, WebSocketException
from starlette import status

from omnigent.debug_logging import debug_event
from omnigent.server.auth import AuthProvider
from omnigent.server.dictation import (
    ENGINE_REMOTE,
    ENGINE_SHERPA,
    DictationEngine,
    DictationStreamHandle,
    _selected_engine_name,
    get_engine,
    max_streams,
)
from omnigent.server.routes._voice_policy import (
    authorized_cloud_settings,
    is_single_voice_user,
    resolve_voice_user_id,
)
from omnigent.server.voice import (
    PROVIDER_AUTO,
    load_voice_config,
    normalize_keyterms,
    normalize_language,
)
from omnigent.server.voice_stt import (
    MAX_STT_FRAME_BYTES,
    AsyncDictationEngine,
    AsyncDictationStreamHandle,
    STTStreamOptions,
    VoiceProviderError,
    get_cloud_engine,
)
from omnigent.stores.user_settings_store import UserSettingsStore

_logger = logging.getLogger(__name__)

_WS_CLOSE_TRY_AGAIN_LATER: Final[int] = 1013
_WS_CLOSE_INTERNAL_ERROR: Final[int] = 1011

#: Minimum interval between partial-transcript pushes. Keeps the socket
#: chatty enough for live text without a frame per audio chunk.
_PARTIAL_INTERVAL_S: Final[float] = 0.15
_CLOUD_IDLE_TIMEOUT_S: Final[float] = 30.0


def _resolve_stream_request(
    websocket: WebSocket,
    *,
    default_resolver: Callable[[], DictationEngine],
    user_settings_store: UserSettingsStore | None,
    user_id: str | None,
    single_user: bool,
    worker: bool,
    server_config: Mapping[str, Any] | None,
    cloud_engine_resolver: Callable[[str], AsyncDictationEngine] | None,
) -> tuple[DictationEngine | AsyncDictationEngine, STTStreamOptions | None]:
    """Resolve explicit cloud selections and preserve the configured legacy engine."""
    qp = websocket.query_params
    profile_id = (qp.get("profile") or "").strip()
    provider = (qp.get("provider") or "").strip().lower()
    if worker and (profile_id or provider):
        raise VoiceProviderError(
            "unsupported_provider", "The worker serves its configured engine."
        )

    cfg = load_voice_config(server_config)
    if not cfg.enabled and not worker:
        raise VoiceProviderError("voice_disabled", "Voice dictation is disabled on this server.")
    role = None
    if profile_id:
        profile = cfg.profiles.get(profile_id)
        if profile is None:
            raise VoiceProviderError("unknown_profile", "Unknown voice profile.")
        role = profile.transcription
        if role is None or (provider and provider != role.provider):
            raise VoiceProviderError(
                "unsupported_provider", "The profile does not authorize this provider."
            )
        provider = role.provider

    if not provider or provider == PROVIDER_AUTO:
        name = _selected_engine_name()
        if cfg.is_cloud_provider(name):
            raise VoiceProviderError(
                "cloud_selection_required", "Select a cloud dictation provider explicitly."
            )
        return default_resolver(), None

    if cfg.is_cloud_provider(provider):
        settings = authorized_cloud_settings(
            cfg,
            provider,
            named_profile=role is not None,
            single_user=single_user,
            user_id=user_id,
            store=user_settings_store,
        )
        engine = (
            cloud_engine_resolver(provider)
            if cloud_engine_resolver
            else get_cloud_engine(provider, cfg)
        )
        return (
            engine,
            STTStreamOptions(
                model=role.model if role else qp.get("model"),
                language=role.language if role else normalize_language(qp.get("language")),
                keyterms=role.keyterms
                if role
                else normalize_keyterms(settings.get("stt_keyterms")),
                enable_logging=role.enable_logging if role else None,
                turn_detection=role.turn_detection if role else qp.get("turn_detection"),
            ),
        )

    if provider == _selected_engine_name():
        return default_resolver(), None
    if provider in {ENGINE_SHERPA, ENGINE_REMOTE}:
        return get_engine(provider), None

    raise VoiceProviderError(
        "unsupported_provider", f"Unsupported dictation provider: {provider!r}"
    )


def create_dictation_router(
    *,
    auth_provider: AuthProvider | None = None,
    engine_provider: Callable[[], DictationEngine] | None = None,
    user_settings_store: UserSettingsStore | None = None,
    worker: bool = False,
    server_config: Mapping[str, Any] | None = None,
    cloud_engine_resolver: Callable[[str], AsyncDictationEngine] | None = None,
) -> APIRouter:
    """Build the router carrying the dictation stream route.

    Wired into the FastAPI app under the ``/v1`` prefix in
    :func:`omnigent.server.app.create_app`.

    :param auth_provider: Optional provider used to authenticate the
        WebSocket handshake. ``None`` preserves single-user/dev
        behavior (open).
    :param engine_provider: Engine factory override for tests. Defaults
        to :func:`omnigent.server.dictation.get_engine`, which resolves
        the configured engine and loads models on first use.
    :param server_config: Optional resolved server configuration for
        provider-neutral voice profiles and cloud STT adapters.
    :param cloud_engine_resolver: Optional test hook returning an
        :class:`AsyncDictationEngine` for a cloud provider ID.
    :returns: An :class:`APIRouter` carrying the stream route.
    """
    router = APIRouter()
    resolve_engine = engine_provider or get_engine
    # Router-scoped so each app (and each test app) gets its own cap.
    slots = asyncio.Semaphore(max_streams())

    @router.websocket("/dictation/stream")
    async def dictation_stream(websocket: WebSocket) -> None:
        """Transcribe one dictation take (see module docstring)."""
        raw_user_id = auth_provider.get_user_id(websocket) if auth_provider else None
        if auth_provider is not None and raw_user_id is None:
            raise WebSocketException(
                code=status.WS_1008_POLICY_VIOLATION,
                reason="authentication required",
            )
        user_id = resolve_voice_user_id(auth_provider, raw_user_id)
        single_user = is_single_voice_user(auth_provider, user_id)
        await websocket.accept()
        _logger.info(
            "dictation stream connected",
            extra=debug_event("dictation_stream", phase="connected"),
        )

        if slots.locked():
            await websocket.close(
                code=_WS_CLOSE_TRY_AGAIN_LATER,
                reason="dictation is at capacity; try again shortly",
            )
            return

        async with slots:
            # Engine construction loads model weights — seconds on first
            # use. Run it off-loop; later takes reuse the shared engine.
            sync_handle: DictationStreamHandle | None = None
            async_handle: AsyncDictationStreamHandle | None = None
            try:
                engine, stream_options = await asyncio.to_thread(
                    _resolve_stream_request,
                    websocket,
                    default_resolver=resolve_engine,
                    worker=worker,
                    user_id=user_id,
                    single_user=single_user,
                    user_settings_store=user_settings_store,
                    server_config=server_config,
                    cloud_engine_resolver=cloud_engine_resolver,
                )
                if isinstance(engine, AsyncDictationEngine):
                    async_handle = await asyncio.to_thread(
                        engine.create_async_stream, stream_options
                    )
                    try:
                        await async_handle.start()
                    except BaseException:
                        with anyio.CancelScope(shield=True):
                            await async_handle.close()
                        raise
                else:
                    sync_handle = await asyncio.to_thread(engine.create_stream)
            except VoiceProviderError as exc:
                _logger.warning(
                    "dictation provider unavailable: code=%s",
                    exc.code,
                    extra=debug_event(
                        "dictation_stream",
                        phase="error",
                        stage="engine_init",
                        error_code=exc.code,
                    ),
                )
                with contextlib.suppress(RuntimeError):
                    await websocket.send_text(
                        json.dumps({"type": "error", "message": exc.safe_message})
                    )
                    await websocket.close(code=_WS_CLOSE_INTERNAL_ERROR)
                return
            except Exception:
                _logger.exception(
                    "dictation engine failed to initialize",
                    extra=debug_event("dictation_stream", phase="error", stage="engine_init"),
                )
                with contextlib.suppress(RuntimeError):
                    await websocket.send_text(
                        json.dumps({"type": "error", "message": "dictation engine unavailable"})
                    )
                    await websocket.close(code=_WS_CLOSE_INTERNAL_ERROR)
                return
            # Release the take on every exit — normal stop, abrupt browser
            # disconnect, or a crash mid-send.
            try:
                await websocket.send_text(json.dumps({"type": "ready"}))
                if async_handle is not None:
                    await _pump_async_dictation(websocket, async_handle)
                elif sync_handle is not None:
                    await _pump_dictation(websocket, sync_handle)
            finally:
                _logger.info(
                    "dictation stream disconnected",
                    extra=debug_event("dictation_stream", phase="disconnected"),
                )
                # Shield cleanup so abrupt disconnect cancellation never leaks a take.
                with anyio.CancelScope(shield=True):
                    if async_handle is not None:
                        with contextlib.suppress(Exception):
                            await async_handle.close()
                    elif sync_handle is not None:
                        try:
                            await asyncio.to_thread(sync_handle.close)
                        except Exception:  # noqa: BLE001 - fall back to a direct close
                            with contextlib.suppress(Exception):
                                sync_handle.close()

    return router


async def _pump_async_dictation(
    websocket: WebSocket,
    handle: AsyncDictationStreamHandle,
) -> None:
    """Shuttle audio in and asynchronous cloud transcript events out."""
    send_lock = asyncio.Lock()
    done_event = asyncio.Event()
    fatal_error: list[str] = []

    async def _send_json(payload: dict[str, Any]) -> None:
        async with send_lock:
            await websocket.send_text(json.dumps(payload))

    async def _emit_loop() -> None:
        last_partial_sent = ""
        last_partial_at = 0.0
        try:
            async for event in handle.events():
                if done_event.is_set():
                    return
                if event.kind == "final":
                    if event.text:
                        await _send_json({"type": "final", "text": event.text})
                    last_partial_sent = ""
                    last_partial_at = 0.0
                elif event.kind == "partial":
                    now = time.monotonic()
                    if event.text != last_partial_sent and (
                        now - last_partial_at >= _PARTIAL_INTERVAL_S or not last_partial_sent
                    ):
                        await _send_json({"type": "partial", "text": event.text})
                        last_partial_sent = event.text
                        last_partial_at = now
                elif event.kind == "error":
                    message = event.message or "dictation failed"
                    fatal_error.append(message)
                    with contextlib.suppress(RuntimeError, WebSocketDisconnect):
                        await _send_json({"type": "error", "message": message})
                        await websocket.close(code=_WS_CLOSE_INTERNAL_ERROR)
                    done_event.set()
                    return
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - socket closed or emit failed
            done_event.set()

    emitter = asyncio.create_task(_emit_loop(), name="omnigent-dictation-emit")
    try:
        deadline = time.monotonic() + _CLOUD_IDLE_TIMEOUT_S
        while not done_event.is_set():
            receive_task = asyncio.create_task(websocket.receive())
            done_waiter = asyncio.create_task(done_event.wait())
            tasks = (receive_task, done_waiter)
            try:
                finished, _ = await asyncio.wait(
                    tasks,
                    timeout=max(0.0, deadline - time.monotonic()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            if not finished or deadline <= time.monotonic():
                raise VoiceProviderError("timeout", "Dictation timed out waiting for audio.")
            if done_waiter in finished and receive_task not in finished:
                return
            message = receive_task.result()
            if message.get("type") == "websocket.disconnect":
                return

            data = message.get("bytes")
            if data is not None:
                if len(data) > MAX_STT_FRAME_BYTES:
                    raise VoiceProviderError(
                        "frame_too_large", "Audio frame exceeds maximum allowed size."
                    )
                if data:
                    deadline = time.monotonic() + _CLOUD_IDLE_TIMEOUT_S
                await handle.feed_pcm16(data)
                continue

            text_frame = message.get("text")
            if text_frame is None:
                continue
            try:
                control = json.loads(text_frame)
            except ValueError:
                continue
            if isinstance(control, dict) and control.get("type") == "stop":
                try:
                    tail = await handle.finish()
                except Exception:
                    await handle.close()
                    await emitter
                    raise
                await emitter
                if not fatal_error and not done_event.is_set():
                    await _send_json({"type": "stopped", "text": tail})
                    await websocket.close()
                return
    except WebSocketDisconnect:
        return
    except VoiceProviderError as exc:
        if not fatal_error:
            with contextlib.suppress(RuntimeError, WebSocketDisconnect):
                await _send_json({"type": "error", "message": exc.safe_message})
                await websocket.close(code=_WS_CLOSE_INTERNAL_ERROR)
    except Exception:
        _logger.exception(
            "async dictation stream failed",
            extra=debug_event("dictation_stream", phase="error", stage="pump_async"),
        )
        if not fatal_error:
            with contextlib.suppress(RuntimeError, WebSocketDisconnect):
                await _send_json({"type": "error", "message": "dictation failed"})
                await websocket.close(code=_WS_CLOSE_INTERNAL_ERROR)
    finally:
        done_event.set()
        if not emitter.done():
            emitter.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await emitter


async def _pump_dictation(websocket: WebSocket, handle: DictationStreamHandle) -> None:
    """Shuttle audio in and transcript events out until stop/disconnect.

    :param websocket: The accepted browser-facing WebSocket.
    :param handle: The per-connection recognizer stream.
    """
    last_partial_sent = ""
    last_partial_at = 0.0
    try:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                return

            data = message.get("bytes")
            if data is not None:
                update = await asyncio.to_thread(handle.feed_pcm16, data)
                if update.finalized:
                    await websocket.send_text(
                        json.dumps({"type": "final", "text": update.finalized})
                    )
                    last_partial_sent = ""
                    last_partial_at = 0.0
                now = time.monotonic()
                if (
                    update.partial != last_partial_sent
                    and now - last_partial_at >= _PARTIAL_INTERVAL_S
                ):
                    await websocket.send_text(
                        json.dumps({"type": "partial", "text": update.partial})
                    )
                    last_partial_sent = update.partial
                    last_partial_at = now
                continue

            text_frame = message.get("text")
            if text_frame is None:
                continue
            try:
                control = json.loads(text_frame)
            except ValueError:
                continue
            if isinstance(control, dict) and control.get("type") == "stop":
                tail = await asyncio.to_thread(handle.finish)
                await websocket.send_text(json.dumps({"type": "stopped", "text": tail}))
                await websocket.close()
                return
            # Unknown control messages are ignored for forward compat.
    except WebSocketDisconnect:
        return
    except Exception:
        _logger.exception(
            "dictation stream failed",
            extra=debug_event("dictation_stream", phase="error", stage="pump"),
        )
        with contextlib.suppress(RuntimeError):
            await websocket.send_text(json.dumps({"type": "error", "message": "dictation failed"}))
            await websocket.close(code=_WS_CLOSE_INTERNAL_ERROR)
