"""Streaming dictation route: the transcription WebSocket.

This module hosts the server-side speech-to-text surface behind the
composer mic button (``designs/server-dictation.md``):

- ``WS /v1/dictation/stream`` — one connection per dictation take.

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

The new-chat composer can dictate before a session exists. When an auth
provider is configured, the caller must authenticate at the WebSocket
handshake. In single-user/dev mode the handshake can be open. Cloud takes
also require the caller's saved consent and a server-authorized provider or profile.

Capacity
--------

Decoding is CPU-bound, so concurrent takes are capped (default 2,
``OMNIGENT_DICTATION_MAX_STREAMS``). Over-cap connections are accepted
and immediately closed with code 1013 (try again later) so the client
can distinguish "busy" from "broken".

Timing
------

Each take logs one ``dictation_take`` summary: ready latency, audio
seconds received versus decode seconds (real-time factor), how far
decode trailed real time when ``stop`` arrived, and the tail flush time.
The ``relay`` field identifies streams forwarded to a remote worker. For
relayed takes, decode timings measure relay operations; the worker's own
``dictation_take`` log carries the actual decode time and real-time factor.
For startup-preload configuration, see ``designs/server-dictation.md``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

import anyio
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, WebSocketException
from starlette import status

from omnigent.debug_logging import debug_event
from omnigent.server.auth import AuthProvider
from omnigent.server.dictation import (
    ENGINE_REMOTE,
    ENGINE_SHERPA,
    SAMPLE_RATE,
    DictationEngine,
    DictationStreamHandle,
    _RemoteStream,
    _selected_engine_name,
    get_cloud_engine,
    get_engine,
    max_streams,
    preload_engine_in_background,
)
from omnigent.server.routes._voice_policy import authorized_cloud_settings, is_single_voice_user
from omnigent.server.voice import (
    PROVIDER_AUTO,
    PROVIDER_ELEVENLABS,
    PROVIDER_OPENAI,
    load_voice_config,
    normalize_keyterms,
    normalize_language,
)
from omnigent.server.voice_stt import (
    AsyncDictationEngine,
    AsyncDictationStreamHandle,
    STTStreamOptions,
    VoiceProviderError,
)
from omnigent.stores.user_settings_store import UserSettingsStore

_logger = logging.getLogger(__name__)

_WS_CLOSE_TRY_AGAIN_LATER: Final[int] = 1013
_WS_CLOSE_INTERNAL_ERROR: Final[int] = 1011

#: Minimum interval between partial-transcript pushes. Keeps the socket
#: chatty enough for live text without a frame per audio chunk.
_PARTIAL_INTERVAL_S: Final[float] = 0.15
_CLOUD_IDLE_TIMEOUT_S: Final[float] = 30.0
_PCM_BYTES_PER_SECOND: Final[int] = SAMPLE_RATE * 2


@dataclass
class _TakeTiming:
    """Per-take latency counters, logged once when the take ends."""

    accepted_at: float
    relay: bool = False
    provider: str | None = None
    ready_s: float | None = None
    first_partial_s: float | None = None
    audio_bytes: int = 0
    decode_s: float = 0.0
    first_audio_at: float | None = None
    stop_lag_s: float | None = None
    finish_s: float | None = None

    @property
    def audio_s(self) -> float:
        return self.audio_bytes / _PCM_BYTES_PER_SECOND

    def note_stop(self, now: float) -> None:
        """Record how far decode trailed real-time audio when stop arrived.

        Frames arrive in order, so by the time ``stop`` is read every frame
        has decoded; positive lag means decode fell behind the speaker.
        """
        if self.first_audio_at is not None:
            self.stop_lag_s = max(0.0, now - self.first_audio_at - self.audio_s)

    def note_first_partial(self, now: float) -> None:
        """Record latency from first audio to first partial transcript."""
        if self.first_partial_s is None and self.first_audio_at is not None:
            self.first_partial_s = max(0.0, now - self.first_audio_at)

    def log(self) -> None:
        audio_s = self.audio_s
        rtf = self.decode_s / audio_s if audio_s else None
        fields: dict[str, Any] = {
            "relay": self.relay,
            "ready_s": _round(self.ready_s),
            "audio_s": round(audio_s, 3),
            "decode_s": round(self.decode_s, 3),
            "rtf": _round(rtf),
            "stop_lag_s": _round(self.stop_lag_s),
            "finish_s": _round(self.finish_s),
        }
        if self.provider:
            fields["provider"] = self.provider
        if self.first_partial_s is not None:
            fields["first_partial_s"] = _round(self.first_partial_s)
        _logger.info(
            "dictation take: %s",
            " ".join(f"{key}={value}" for key, value in fields.items()),
            extra=debug_event("dictation_take", **fields),
        )


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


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
) -> tuple[DictationEngine | AsyncDictationEngine, STTStreamOptions | None, str]:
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
        if name in {PROVIDER_OPENAI, PROVIDER_ELEVENLABS}:
            raise VoiceProviderError(
                "cloud_selection_required", "Select a cloud dictation provider explicitly."
            )
        return default_resolver(), None, name

    if provider in {PROVIDER_OPENAI, PROVIDER_ELEVENLABS}:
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
            provider,
        )

    if provider == _selected_engine_name():
        return default_resolver(), None, provider
    if provider in {ENGINE_SHERPA, ENGINE_REMOTE}:
        return get_engine(provider), None, provider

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
    preload_engine_in_background(resolve_engine)

    @router.websocket("/dictation/stream")
    async def dictation_stream(websocket: WebSocket) -> None:
        """Transcribe one dictation take (see module docstring)."""
        user_id = auth_provider.get_user_id(websocket) if auth_provider else None
        if auth_provider is not None and user_id is None:
            raise WebSocketException(
                code=status.WS_1008_POLICY_VIOLATION,
                reason="authentication required",
            )
        await websocket.accept()
        timing = _TakeTiming(accepted_at=time.monotonic())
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
                engine, stream_options, provider_name = await asyncio.to_thread(
                    _resolve_stream_request,
                    websocket,
                    default_resolver=resolve_engine,
                    worker=worker,
                    user_id=user_id,
                    single_user=is_single_voice_user(auth_provider, user_id),
                    user_settings_store=user_settings_store,
                    server_config=server_config,
                    cloud_engine_resolver=cloud_engine_resolver,
                )
                timing.provider = provider_name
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
                    timing.relay = isinstance(sync_handle, _RemoteStream)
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
                timing.ready_s = time.monotonic() - timing.accepted_at
                if async_handle is not None:
                    await _pump_async_dictation(websocket, async_handle, timing)
                elif sync_handle is not None:
                    await _pump_dictation(websocket, sync_handle, timing)
            finally:
                timing.log()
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
    timing: _TakeTiming,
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
                    timing.note_first_partial(now)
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
                started = time.monotonic()
                if timing.first_audio_at is None:
                    timing.first_audio_at = started - len(data) / _PCM_BYTES_PER_SECOND
                if data:
                    deadline = time.monotonic() + _CLOUD_IDLE_TIMEOUT_S
                await handle.feed_pcm16(data)
                timing.decode_s += time.monotonic() - started
                timing.audio_bytes += len(data)
                continue

            text_frame = message.get("text")
            if text_frame is None:
                continue
            try:
                control = json.loads(text_frame)
            except ValueError:
                continue
            if isinstance(control, dict) and control.get("type") == "stop":
                started = time.monotonic()
                timing.note_stop(started)
                try:
                    tail = await handle.finish()
                except Exception:
                    await handle.close()
                    await emitter
                    raise
                await emitter
                timing.finish_s = time.monotonic() - started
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


async def _pump_dictation(
    websocket: WebSocket, handle: DictationStreamHandle, timing: _TakeTiming
) -> None:
    """Shuttle audio in and transcript events out until stop/disconnect.

    :param websocket: The accepted browser-facing WebSocket.
    :param handle: The per-connection recognizer stream.
    :param timing: The take's latency counters, updated in place.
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
                started = time.monotonic()
                if timing.first_audio_at is None:
                    timing.first_audio_at = started - len(data) / _PCM_BYTES_PER_SECOND
                update = await asyncio.to_thread(handle.feed_pcm16, data)
                timing.decode_s += time.monotonic() - started
                timing.audio_bytes += len(data)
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
                started = time.monotonic()
                timing.note_stop(started)
                tail = await asyncio.to_thread(handle.finish)
                timing.finish_s = time.monotonic() - started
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
