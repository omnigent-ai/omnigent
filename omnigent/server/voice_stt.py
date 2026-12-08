"""Provider-neutral async streaming STT adapters (OpenAI Realtime + ElevenLabs Scribe).

Implements the streaming transcription contract from ``designs/provider-neutral-voice.md``:

- Stateful PCM16 resampler (16 kHz client stream → 24 kHz OpenAI Realtime)
  that preserves phase and trailing samples across chunk boundaries.
- Additive :class:`AsyncDictationStreamHandle` protocol with bounded event
  queues, independent receive loops, segment deduplication, late-frame
  suppression, and sanitized error classification.
- OpenAI Realtime and ElevenLabs Scribe adapters with server-held credentials and verified TLS.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import inspect
import json
import logging
import sys
import time
from array import array
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import urlencode

from websockets.exceptions import ConnectionClosed

from omnigent.server.dictation import SAMPLE_RATE
from omnigent.server.voice import (
    OPENAI_MANUAL_ONLY_STT_MODELS,
    PROVIDER_ELEVENLABS,
    PROVIDER_OPENAI,
    CloudProviderConfig,
    VoiceServerConfig,
    build_tls_ssl_context,
    is_openai_manual_only_stt_model,
    normalize_keyterms,
    normalize_language,
    resolve_turn_detection,
    to_websocket_base_url,
)

_transport_logger = logging.Logger("omnigent.voice.transport")  # noqa: LOG001 - keep it unregistered
_transport_logger.disabled = True

OPENAI_PCM_RATE = 24_000
ELEVENLABS_PCM_RATE = SAMPLE_RATE  # 16 kHz native

MAX_EVENT_QUEUE_SIZE = 128
MAX_DEDUP_SEGMENTS = 256
MAX_ITEM_DELTA_CHARS = 16_384
MAX_STT_FRAME_BYTES = 65_536
MAX_AUDIO_SECONDS = 600.0
OPENAI_MIN_COMMIT_BYTES = OPENAI_PCM_RATE * 2 // 10
ELEVENLABS_MANUAL_WINDOW_BYTES = 30 * ELEVENLABS_PCM_RATE * 2
ELEVENLABS_MAX_KEYTERM_CHARS = 1_000
DEFAULT_CONNECT_TIMEOUT_S = 12.0
DEFAULT_STOP_TIMEOUT_S = 8.0


class Pcm16Resampler:
    """Stateful mono signed 16-bit PCM linear resampler (no numpy required).

    Preserves fractional read position, last sample, and any odd trailing byte
    across chunk boundaries so streaming chunks resample seamlessly without
    dropping tail audio.
    """

    def __init__(self, in_rate: int = SAMPLE_RATE, out_rate: int = OPENAI_PCM_RATE) -> None:
        if in_rate <= 0 or out_rate <= 0:
            raise ValueError("sample rates must be positive")
        self._in_rate = in_rate
        self._out_rate = out_rate
        self._step = in_rate / out_rate
        self._carry_byte = b""
        self._prev_sample: int | None = None
        self._pos = 0.0

    def process(self, data: bytes) -> bytes:
        """Resample one chunk of little-endian s16le mono PCM."""
        if not data:
            return b""
        buf = self._carry_byte + data
        if len(buf) % 2:
            self._carry_byte = buf[-1:]
            buf = buf[:-1]
        else:
            self._carry_byte = b""
        if not buf:
            return b""
        if self._in_rate == self._out_rate:
            return buf

        samples = array("h")
        samples.frombytes(buf)
        if not samples:
            return b""
        if sys.byteorder != "little":
            samples.byteswap()

        # Prepend previous tail sample so interpolation across chunk boundary is continuous.
        if self._prev_sample is not None:
            work = array("h", [self._prev_sample])
            work.extend(samples)
        else:
            work = samples

        out = array("h")
        pos = self._pos
        limit = len(work) - 1
        while pos < limit:
            idx = int(pos)
            frac = pos - idx
            s0 = work[idx]
            s1 = work[idx + 1]
            val = round(s0 + (s1 - s0) * frac)
            if val > 32767:
                val = 32767
            elif val < -32768:
                val = -32768
            out.append(val)
            pos += self._step

        self._pos = pos - limit
        self._prev_sample = work[-1]
        if sys.byteorder != "little":
            out.byteswap()
        return out.tobytes()

    def flush(self) -> bytes:
        """Emit the final tail sample if interpolation stopped just before the end."""
        self._carry_byte = b""
        if self._in_rate == self._out_rate or self._prev_sample is None:
            self._prev_sample = None
            self._pos = 0.0
            return b""
        out = array("h")
        if self._pos < 1.0:
            out.append(self._prev_sample)
        self._prev_sample = None
        self._pos = 0.0
        if sys.byteorder != "little":
            out.byteswap()
        return out.tobytes()


@dataclass(frozen=True)
class STTStreamOptions:
    """Validated per-take options for a streaming STT session."""

    model: str | None = None
    language: str | None = None
    keyterms: tuple[str, ...] = ()
    turn_detection: str | None = None
    enable_logging: bool | None = None


@dataclass(frozen=True)
class DictationStreamEvent:
    """Normalized streaming transcript or error event."""

    kind: Literal["partial", "final", "error"]
    text: str = ""
    segment_id: str | None = None
    error_code: str | None = None
    message: str | None = None


@runtime_checkable
class AsyncDictationStreamHandle(Protocol):
    """Async streaming STT handle with independent receive events."""

    provider_id: str

    async def start(self) -> None:
        """Establish upstream connection and complete handshake."""
        ...

    async def feed_pcm16(self, data: bytes) -> None:
        """Feed a chunk of 16 kHz mono s16le PCM to the provider."""
        ...

    async def finish(self) -> str:
        """Commit/flush trailing audio and return remaining unemitted tail text."""
        ...

    async def close(self) -> None:
        """Close the upstream connection immediately without flushing (idempotent)."""
        ...

    def events(self) -> AsyncIterator[DictationStreamEvent]:
        """Yield normalized transcript and error events as they arrive."""
        ...


@runtime_checkable
class AsyncDictationEngine(Protocol):
    """Factory for async streaming dictation handles."""

    provider_id: str

    def create_async_stream(
        self, options: STTStreamOptions | None = None
    ) -> AsyncDictationStreamHandle:
        """Create a new async recognizer stream (not yet connected)."""
        ...


class VoiceProviderError(RuntimeError):
    """Sanitized provider failure with a stable error classification."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.safe_message = message


def classify_provider_error(
    *,
    provider: str,
    status_code: int | None = None,
    vendor_code: str | None = None,
    vendor_type: str | None = None,
) -> tuple[str, str]:
    """Map raw HTTP/vendor codes to safe, operator-actionable error messages.

    Never echoes raw vendor payloads, secrets, or tokens.
    """
    code_lower = (vendor_code or "").lower()
    type_lower = (vendor_type or "").lower()
    label = (
        "OpenAI"
        if provider == PROVIDER_OPENAI
        else ("ElevenLabs" if provider == PROVIDER_ELEVENLABS else provider)
    )

    if (
        status_code in {401, 403}
        or "auth" in code_lower
        or "api_key" in code_lower
        or "unauthorized" in code_lower
        or "forbidden" in code_lower
        or "auth" in type_lower
    ):
        return (
            "auth_failed",
            f"{label} voice authentication failed. Check the server API key configuration.",
        )
    if (
        status_code == 429
        or "rate_limit" in code_lower
        or "quota" in code_lower
        or "insufficient_quota" in code_lower
        or "rate_limit" in type_lower
        or "quota" in type_lower
    ):
        return (
            "rate_limited",
            f"{label} voice rate limit or quota exceeded. "
            "Try again shortly or check your account credits.",
        )
    if status_code == 404 or (
        "model" in code_lower
        and ("not_found" in code_lower or "invalid" in code_lower or "unsupported" in code_lower)
    ):
        return (
            "model_unavailable",
            f"The selected {label} voice model is unavailable for this account.",
        )
    if status_code is not None and status_code >= 500:
        return (
            "upstream_unavailable",
            f"{label} voice service is temporarily unavailable.",
        )
    return ("provider_error", f"{label} voice request failed.")


def openai_realtime_close_error(exc: ConnectionClosed) -> VoiceProviderError:
    """OpenAI can report a startup error code in the peer's close frame."""
    reason = exc.rcvd.reason if exc.rcvd is not None else None
    code, message = classify_provider_error(provider=PROVIDER_OPENAI, vendor_code=reason)
    return VoiceProviderError(code, message)


# Type alias for injectable WebSocket connector used by production and tests.
WsConnector = Callable[[str, dict[str, str], float], Awaitable[Any]]


@functools.lru_cache(maxsize=1)
def _ws_headers_kwarg() -> str:
    import websockets

    sig = inspect.signature(websockets.connect)
    return "additional_headers" if "additional_headers" in sig.parameters else "extra_headers"


async def default_ws_connect(url: str, headers: dict[str, str], open_timeout: float) -> Any:
    """Connect an async WebSocket using verified TLS for ``wss://`` endpoints."""
    import websockets

    kwargs: dict[str, Any] = {
        "ssl": build_tls_ssl_context(url),
        "logger": _transport_logger,
        "open_timeout": open_timeout,
        "close_timeout": 3.0,
        "max_size": 4 * 1024 * 1024,
        _ws_headers_kwarg(): headers,
    }
    return await websockets.connect(url, **kwargs)


class _CloudSTTStreamBase:
    """Shared bounded queue, deduplication, and lifecycle mechanics for cloud STT."""

    provider_id: str

    def __init__(
        self,
        *,
        provider_id: str,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
        stop_timeout_s: float = DEFAULT_STOP_TIMEOUT_S,
        max_audio_s: float = MAX_AUDIO_SECONDS,
        ws_connector: WsConnector | None = None,
    ) -> None:
        self.provider_id = provider_id
        self._connect_timeout_s = connect_timeout_s
        self._stop_timeout_s = stop_timeout_s
        self._max_audio_bytes = int(max_audio_s * SAMPLE_RATE * 2)
        self._ws_connector = ws_connector or default_ws_connect

        self._ws: Any = None
        self._reader_task: asyncio.Task[None] | None = None
        self._queue: asyncio.Queue[DictationStreamEvent | None] = asyncio.Queue(
            maxsize=MAX_EVENT_QUEUE_SIZE + 2
        )
        self._audio_bytes_sent = 0
        self._started = False
        self._stopping = False
        self._closed = False
        self._error: VoiceProviderError | None = None
        self._finish_event = asyncio.Event()

    def _enqueue_event(self, event: DictationStreamEvent) -> None:
        if self._error is not None or self._closed:
            return
        if self._queue.qsize() >= MAX_EVENT_QUEUE_SIZE:
            if event.kind == "final":
                self._emit_error(
                    "transcript_overflow", "Dictation transcript delivery is too slow."
                )
            return
        self._queue.put_nowait(event)

    def _emit_partial(self, text: str, *, segment_id: str | None = None) -> None:
        if not self._stopping:
            self._enqueue_event(
                DictationStreamEvent(kind="partial", text=text, segment_id=segment_id)
            )

    def _emit_final(self, text: str, *, segment_id: str | None = None) -> None:
        cleaned = text.strip()
        if self._closed or not cleaned:
            return
        self._enqueue_event(
            DictationStreamEvent(kind="final", text=cleaned, segment_id=segment_id)
        )

    def _emit_error(self, code: str, message: str) -> None:
        if self._closed or self._error is not None:
            return
        self._error = VoiceProviderError(code, message)
        self._finish_event.set()
        if not self._stopping:
            self._queue.put_nowait(
                DictationStreamEvent(kind="error", error_code=code, message=message)
            )

    async def _flush(self) -> None:
        raise NotImplementedError

    async def finish(self) -> str:
        if self._closed:
            return ""
        self._stopping = True
        try:
            if self._error is not None:
                raise self._error
            await asyncio.wait_for(self._flush(), timeout=self._stop_timeout_s)
            if self._error is not None:
                raise self._error
            return ""
        except VoiceProviderError:
            raise
        except TimeoutError:
            raise VoiceProviderError("timeout", "Timed out finalizing dictation.") from None
        except Exception:  # noqa: BLE001 - sanitize transport error
            raise VoiceProviderError(
                "connection_failed", "Failed to finalize dictation."
            ) from None
        finally:
            await self.close()

    def _check_audio_budget(self, data: bytes) -> None:
        if self._error is not None:
            raise self._error
        if self._closed or self._stopping:
            return
        self._audio_bytes_sent += len(data)
        if self._audio_bytes_sent > self._max_audio_bytes:
            err = VoiceProviderError(
                "duration_limit",
                "Dictation session reached the maximum audio duration limit.",
            )
            self._error = err
            raise err

    async def events(self) -> AsyncIterator[DictationStreamEvent]:
        while True:
            event = await self._queue.get()
            if event is None:
                return
            yield event

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._finish_event.set()
        reader = self._reader_task
        self._reader_task = None
        if reader is not None and not reader.done():
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
        ws = self._ws
        self._ws = None
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        self._queue.put_nowait(None)


class _OpenAIRealtimeSTTStream(_CloudSTTStreamBase):
    """One dictation take streamed to OpenAI Realtime transcription."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        options: STTStreamOptions,
        manual_only_models: tuple[str, ...] = tuple(OPENAI_MANUAL_ONLY_STT_MODELS),
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
        stop_timeout_s: float = DEFAULT_STOP_TIMEOUT_S,
        ws_connector: WsConnector | None = None,
    ) -> None:
        super().__init__(
            provider_id=PROVIDER_OPENAI,
            connect_timeout_s=connect_timeout_s,
            stop_timeout_s=stop_timeout_s,
            ws_connector=ws_connector,
        )
        self._base_url = base_url
        self._api_key = api_key
        self._options = options
        self._manual_only_models = manual_only_models
        self._resampler = Pcm16Resampler(in_rate=SAMPLE_RATE, out_rate=OPENAI_PCM_RATE)
        self._emitted_segments: set[str] = set()
        self._emitted_segment_order: deque[str] = deque()
        self._item_deltas: dict[str, list[str]] = {}
        self._item_delta_chars: dict[str, int] = {}
        self._successors: dict[str | None, str] = {}
        self._transcripts: dict[str, str] = {}
        self._last_item: str | None = None
        self._vad_items: set[str] = set()
        self._appended_pcm_bytes = 0
        self._vad_audio_end_ms = 0
        self._awaiting_commit = False

    def _build_session_update(self) -> dict[str, Any]:
        model = self._options.model
        live = is_openai_manual_only_stt_model(model, prefixes=self._manual_only_models)
        transcription: dict[str, Any] = {"model": model}
        if self._options.language:
            language = self._options.language.lower()
            if not language.startswith("zh-"):
                language = language.split("-", 1)[0]
            if live:
                transcription["languages"] = [language]
            else:
                transcription["language"] = language
        if self._options.keyterms:
            if live:
                if any("<" in term or ">" in term for term in self._options.keyterms):
                    raise VoiceProviderError(
                        "invalid_keyterms", "OpenAI keywords cannot contain angle brackets."
                    )
                transcription["keywords"] = list(self._options.keyterms)
            else:
                transcription["prompt"] = ", ".join(self._options.keyterms)

        if self._options.turn_detection == "manual":
            turn_detection: dict[str, Any] | None = None
        else:
            turn_detection = {
                "type": "server_vad",
                "threshold": 0.5,
                "prefix_padding_ms": 300,
                "silence_duration_ms": 1200,
            }

        return {
            "type": "session.update",
            "session": {
                "type": "transcription",
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": OPENAI_PCM_RATE},
                        "transcription": transcription,
                        "turn_detection": turn_detection,
                    }
                },
            },
        }

    async def start(self) -> None:
        ws_base = to_websocket_base_url(self._base_url)
        url = f"{ws_base}/v1/realtime?intent=transcription"
        headers = {"Authorization": f"Bearer {self._api_key}"}
        try:
            self._ws = await self._ws_connector(url, headers, self._connect_timeout_s)
        except TimeoutError:
            raise VoiceProviderError(
                "timeout", "Timed out connecting to OpenAI transcription."
            ) from None
        except Exception as exc:  # noqa: BLE001 - sanitize transport error
            status_code = getattr(exc, "status_code", None)
            if status_code is None and hasattr(exc, "response"):
                status_code = getattr(exc.response, "status_code", None)
            code, msg = classify_provider_error(provider=PROVIDER_OPENAI, status_code=status_code)
            raise VoiceProviderError(code, msg) from None

        try:
            deadline = time.monotonic() + self._connect_timeout_s
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            await asyncio.wait_for(
                self._ws.send(json.dumps(self._build_session_update())),
                timeout=remaining,
            )
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                raw = await asyncio.wait_for(self._ws.recv(), timeout=remaining)
                if not isinstance(raw, str):
                    continue
                event = _safe_json_loads(raw)
                if event is None:
                    continue
                etype = str(event.get("type", ""))
                if etype == "session.updated":
                    break
                if etype == "error":
                    err_obj = event.get("error") if isinstance(event.get("error"), dict) else {}
                    code, msg = classify_provider_error(
                        provider=PROVIDER_OPENAI,
                        vendor_code=str(err_obj.get("code", "")),
                        vendor_type=str(err_obj.get("type", "")),
                    )
                    raise VoiceProviderError(code, msg)
        except BaseException as exc:
            await self.close()
            if isinstance(exc, ConnectionClosed):
                raise openai_realtime_close_error(exc) from None
            if isinstance(exc, TimeoutError):
                raise VoiceProviderError(
                    "timeout",
                    "Timed out waiting for OpenAI transcription session handshake.",
                ) from None
            if isinstance(exc, (asyncio.CancelledError, VoiceProviderError)):
                raise
            if isinstance(exc, Exception):
                raise VoiceProviderError(
                    "connection_failed",
                    "Failed to initialize OpenAI transcription session.",
                ) from None
            raise

        self._started = True
        self._reader_task = asyncio.create_task(
            self._read_loop(), name="omnigent-openai-stt-reader"
        )

    async def _read_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            while not self._closed:
                raw = await ws.recv()
                if self._closed:
                    return
                if not isinstance(raw, str):
                    continue
                event = _safe_json_loads(raw)
                if event is None:
                    continue
                self._handle_vendor_event(event)
                if self._error is not None:
                    return
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - network drop or close ends the take cleanly
            if not self._closed:
                self._emit_error(
                    "connection_failed",
                    "OpenAI transcription connection closed unexpectedly.",
                )

    def _record_successor(self, prev_item_id: str | None, item_id: str) -> None:
        if prev_item_id == self._last_item or prev_item_id not in self._emitted_segments:
            target_prev = prev_item_id
        else:
            target_prev = self._last_item
        seen: set[str | None] = set()
        while target_prev in self._successors and self._successors[target_prev] != item_id:
            if target_prev in seen:
                break
            seen.add(target_prev)
            target_prev = self._successors[target_prev]
        self._successors[target_prev] = item_id

    def _handle_vendor_event(self, event: Mapping[str, Any]) -> None:
        etype = str(event.get("type", ""))
        if etype == "conversation.item.input_audio_transcription.delta":
            item_id = str(event.get("item_id") or "")
            delta = str(event.get("delta") or "")
            if not delta:
                return
            if item_id not in self._item_deltas:
                if len(self._item_deltas) >= MAX_DEDUP_SEGMENTS:
                    oldest = next(iter(self._item_deltas))
                    self._item_deltas.pop(oldest, None)
                    self._item_delta_chars.pop(oldest, None)
                self._item_deltas[item_id] = []
                self._item_delta_chars[item_id] = 0
            used = self._item_delta_chars[item_id]
            remaining_chars = MAX_ITEM_DELTA_CHARS - used
            if remaining_chars > 0:
                clipped = delta[:remaining_chars]
                self._item_deltas[item_id].append(clipped)
                self._item_delta_chars[item_id] = used + len(clipped)
            accumulated = "".join(self._item_deltas[item_id])
            self._emit_partial(accumulated.strip(), segment_id=item_id or None)
            return

        if etype == "input_audio_buffer.speech_stopped":
            item_id = event.get("item_id")
            if item_id is not None:
                self._vad_items.add(str(item_id))
                if len(self._vad_items) > MAX_DEDUP_SEGMENTS:
                    self._emit_error("transcript_overflow", "Too many pending dictation segments.")
                    return
            audio_end = event.get("audio_end_ms")
            if isinstance(audio_end, (int, float)) and not isinstance(audio_end, bool):
                self._vad_audio_end_ms = int(audio_end)
            return

        if etype in {
            "conversation.item.input_audio_transcription.completed",
            "input_audio_buffer.committed",
        }:
            raw_item_id = event.get("item_id")
            if raw_item_id is None:
                return
            item_id = str(raw_item_id)
            if item_id in self._emitted_segments:
                return
            if etype == "input_audio_buffer.committed":
                raw_prev = event.get("previous_item_id")
                prev_item_id = str(raw_prev) if raw_prev not in (None, "") else None
                self._record_successor(prev_item_id, item_id)
                if item_id in self._vad_items:
                    self._vad_items.remove(item_id)
                else:
                    self._awaiting_commit = False
            else:
                self._item_deltas.pop(item_id, None)
                self._item_delta_chars.pop(item_id, None)
                self._transcripts[item_id] = str(event.get("transcript") or "")
            while (
                item := self._successors.get(self._last_item)
            ) is not None and item in self._transcripts:
                del self._successors[self._last_item]
                self._last_item = item
                self._emitted_segments.add(item)
                self._emitted_segment_order.append(item)
                if len(self._emitted_segment_order) > MAX_DEDUP_SEGMENTS:
                    self._emitted_segments.discard(self._emitted_segment_order.popleft())
                self._emit_final(self._transcripts.pop(item), segment_id=item)
            if max(len(self._successors), len(self._transcripts)) > MAX_DEDUP_SEGMENTS:
                self._emit_error("transcript_overflow", "Too many pending dictation segments.")
            self._finish_event.set()
            return

        if etype == "conversation.item.input_audio_transcription.failed":
            error = event.get("error")
            err_obj = error if isinstance(error, dict) else {}
            code, msg = classify_provider_error(
                provider=PROVIDER_OPENAI,
                vendor_code=str(err_obj.get("code", "")),
                vendor_type=str(err_obj.get("type", "")),
            )
            self._emit_error(code, msg)
            return

        if etype == "error":
            error = event.get("error")
            err_obj = error if isinstance(error, dict) else {}
            vendor_code = str(err_obj.get("code", ""))
            if (
                self._stopping
                and vendor_code == "input_audio_buffer_commit_empty"
                and self._vad_audio_end_ms * SAMPLE_RATE * 2 >= self._audio_bytes_sent * 1000
            ):
                self._awaiting_commit = False
                self._finish_event.set()
                return
            code, msg = classify_provider_error(
                provider=PROVIDER_OPENAI,
                vendor_code=vendor_code,
                vendor_type=str(err_obj.get("type", "")),
            )
            self._emit_error(code, msg)

    async def feed_pcm16(self, data: bytes) -> None:
        self._check_audio_budget(data)
        if not data or self._closed or self._stopping or self._ws is None:
            return
        for offset in range(0, len(data), MAX_STT_FRAME_BYTES):
            if self._closed or self._stopping or self._ws is None:
                return
            part = data[offset : offset + MAX_STT_FRAME_BYTES]
            resampled = await asyncio.to_thread(self._resampler.process, part)
            if not resampled:
                continue
            payload = {
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(resampled).decode("ascii"),
            }
            try:
                await self._ws.send(json.dumps(payload))
                self._appended_pcm_bytes += len(resampled)
            except Exception:  # noqa: BLE001 - sanitize transport error
                self._emit_error(
                    "connection_failed", "Failed to stream audio to OpenAI transcription."
                )
                raise VoiceProviderError(
                    "connection_failed", "Failed to stream audio to OpenAI transcription."
                ) from None

    async def _flush(self) -> None:
        ws = self._ws
        if ws is None:
            return
        if self._audio_bytes_sent * 1000 > self._vad_audio_end_ms * SAMPLE_RATE * 2:
            tail_pcm = self._resampler.flush()
            vad_end_bytes = self._vad_audio_end_ms * OPENAI_PCM_RATE * 2 // 1000
            remaining_bytes = self._appended_pcm_bytes + len(tail_pcm) - vad_end_bytes
            tail_pcm += bytes(max(0, OPENAI_MIN_COMMIT_BYTES - max(0, remaining_bytes)))
            if tail_pcm:
                await ws.send(
                    json.dumps(
                        {
                            "type": "input_audio_buffer.append",
                            "audio": base64.b64encode(tail_pcm).decode("ascii"),
                        }
                    )
                )
            self._awaiting_commit = True
            await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
        while self._awaiting_commit or self._successors or self._transcripts or self._vad_items:
            if self._error is not None:
                raise self._error
            self._finish_event.clear()
            await self._finish_event.wait()


class _ElevenLabsScribeSTTStream(_CloudSTTStreamBase):
    """One dictation take streamed to ElevenLabs Scribe Realtime."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        options: STTStreamOptions,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
        stop_timeout_s: float = DEFAULT_STOP_TIMEOUT_S,
        ws_connector: WsConnector | None = None,
    ) -> None:
        super().__init__(
            provider_id=PROVIDER_ELEVENLABS,
            connect_timeout_s=connect_timeout_s,
            stop_timeout_s=stop_timeout_s,
            ws_connector=ws_connector,
        )
        self._base_url = base_url
        self._api_key = api_key
        self._options = options
        self._carry_byte = b""
        self._uncommitted_bytes = 0
        self._pending_commits = 0

    def _build_url(self) -> str:
        ws_base = to_websocket_base_url(self._base_url)
        params: dict[str, str | tuple[str, ...] | None] = {
            "model_id": self._options.model,
            "audio_format": "pcm_16000",
            "commit_strategy": "manual",
        }
        if self._options.enable_logging is not None:
            params["enable_logging"] = str(self._options.enable_logging).lower()
        if self._options.language:
            params["language_code"] = self._options.language.split("-", 1)[0].lower()
        if self._options.keyterms:
            if sum(map(len, self._options.keyterms)) > ELEVENLABS_MAX_KEYTERM_CHARS:
                raise VoiceProviderError(
                    "invalid_keyterms", "ElevenLabs keyterms exceed 1,000 characters."
                )
            if self._options.enable_logging is not False:
                params["keyterms"] = self._options.keyterms
        return f"{ws_base}/v1/speech-to-text/realtime?{urlencode(params, doseq=True)}"

    def _check_event(self, event: Mapping[str, Any]) -> None:
        kind = event.get("message_type")
        if self._options.enable_logging is False:
            config = event.get("config")
            if (
                kind == "session_started"
                and (not isinstance(config, Mapping) or config.get("enable_logging") is not False)
            ) or (
                kind == "warning"
                and "Zero retention mode was requested (enable_logging=false) but was not applied"
                in str(event.get("warning", ""))
            ):
                raise VoiceProviderError(
                    "retention_unavailable",
                    "ElevenLabs could not confirm zero-retention audio logging settings.",
                )

        if kind == "unaccepted_terms":
            raise VoiceProviderError(
                kind, "Accept the ElevenLabs account terms before starting dictation."
            )
        if kind == "queue_overflow":
            raise VoiceProviderError(
                kind, "ElevenLabs could not process incoming audio in time. Start a new take."
            )
        if kind in {
            "error",
            "auth_error",
            "quota_exceeded",
            "rate_limited",
            "commit_throttled",
            "input_error",
            "transcriber_error",
            "resource_exhausted",
            "session_time_limit_exceeded",
            "invalid_request",
            "chunk_size_exceeded",
            "insufficient_audio_activity",
        }:
            raise VoiceProviderError(
                *classify_provider_error(provider=PROVIDER_ELEVENLABS, vendor_code=kind)
            )

    async def start(self) -> None:
        url = self._build_url()
        headers = {"xi-api-key": self._api_key}
        try:
            self._ws = await self._ws_connector(url, headers, self._connect_timeout_s)
        except TimeoutError:
            raise VoiceProviderError(
                "timeout", "Timed out connecting to ElevenLabs transcription."
            ) from None
        except Exception as exc:  # noqa: BLE001 - sanitize transport error
            status_code = getattr(exc, "status_code", None)
            if status_code is None and hasattr(exc, "response"):
                status_code = getattr(exc.response, "status_code", None)
            code, msg = classify_provider_error(
                provider=PROVIDER_ELEVENLABS, status_code=status_code
            )
            raise VoiceProviderError(code, msg) from None

        try:
            waiting_for_keyterms = False
            deadline = time.monotonic() + self._connect_timeout_s
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                raw = await asyncio.wait_for(self._ws.recv(), timeout=remaining)
                if not isinstance(raw, str):
                    continue
                event = _safe_json_loads(raw)
                if event is None:
                    continue
                self._check_event(event)
                kind = event.get("message_type")
                if kind == "session_started" and not waiting_for_keyterms:
                    config = event.get("config")
                    if (
                        isinstance(config, Mapping)
                        and config.get("commit_strategy", "manual") != "manual"
                    ):
                        raise VoiceProviderError(
                            "invalid_turn_detection", "ElevenLabs did not accept manual commits."
                        )
                    if self._options.enable_logging is not False or not self._options.keyterms:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    await asyncio.wait_for(
                        self._ws.send(
                            json.dumps(
                                {
                                    "message_type": "update_keyterms",
                                    "keyterms": self._options.keyterms,
                                }
                            )
                        ),
                        timeout=remaining,
                    )
                    waiting_for_keyterms = True
                elif waiting_for_keyterms and kind == "keyterms_updated":
                    break
                elif waiting_for_keyterms and kind == "keyterms_update_rejected":
                    raise VoiceProviderError(
                        "invalid_keyterms", "ElevenLabs rejected the dictation vocabulary."
                    )
        except BaseException as exc:
            await self.close()
            if isinstance(exc, ConnectionClosed):
                reason = exc.rcvd.reason if exc.rcvd is not None else None
                code, msg = classify_provider_error(
                    provider=PROVIDER_ELEVENLABS, vendor_code=reason
                )
                raise VoiceProviderError(code, msg) from None
            if isinstance(exc, TimeoutError):
                raise VoiceProviderError(
                    "timeout",
                    "Timed out waiting for ElevenLabs transcription handshake.",
                ) from None
            if isinstance(exc, (asyncio.CancelledError, VoiceProviderError)):
                raise
            if isinstance(exc, Exception):
                raise VoiceProviderError(
                    "connection_failed",
                    "Failed to initialize ElevenLabs transcription session.",
                ) from None
            raise

        self._started = True
        self._reader_task = asyncio.create_task(
            self._read_loop(), name="omnigent-elevenlabs-stt-reader"
        )

    async def _read_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            while not self._closed:
                raw = await ws.recv()
                if self._closed:
                    return
                if not isinstance(raw, str):
                    continue
                event = _safe_json_loads(raw)
                if event is None:
                    continue
                self._handle_vendor_event(event)
                if self._error is not None:
                    return
        except VoiceProviderError as exc:
            self._emit_error(exc.code, exc.safe_message)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - network drop ends the take cleanly
            if not self._closed:
                self._emit_error(
                    "connection_failed",
                    "ElevenLabs transcription connection closed unexpectedly.",
                )

    def _handle_vendor_event(self, event: Mapping[str, Any]) -> None:
        self._check_event(event)
        kind = event.get("message_type")
        if kind == "partial_transcript":
            self._emit_partial(str(event.get("text") or "").strip())
        elif kind == "committed_transcript":
            if not self._pending_commits:
                raise VoiceProviderError(
                    "unexpected_commit", "ElevenLabs returned an unexpected transcript segment."
                )
            self._emit_final(str(event.get("text") or ""))
            self._pending_commits -= 1
            if not self._pending_commits:
                self._finish_event.set()

    async def feed_pcm16(self, data: bytes) -> None:
        self._check_audio_budget(data)
        if not data or self._closed or self._stopping or self._ws is None:
            return
        buf = self._carry_byte + data
        if len(buf) % 2:
            self._carry_byte = buf[-1:]
            buf = buf[:-1]
        else:
            self._carry_byte = b""
        if not buf:
            return

        offset = 0
        while offset < len(buf):
            size = min(len(buf) - offset, ELEVENLABS_MANUAL_WINDOW_BYTES - self._uncommitted_bytes)
            self._uncommitted_bytes += size
            commit = self._uncommitted_bytes == ELEVENLABS_MANUAL_WINDOW_BYTES
            await self._send_chunk(buf[offset : offset + size], commit=commit)
            offset += size

    async def _send_chunk(self, data: bytes, *, commit: bool) -> None:
        if commit:
            self._uncommitted_bytes = 0
            self._pending_commits += 1
            self._finish_event.clear()
        try:
            await self._ws.send(
                json.dumps(
                    {
                        "message_type": "input_audio_chunk",
                        "audio_base_64": base64.b64encode(data).decode("ascii"),
                        "sample_rate": ELEVENLABS_PCM_RATE,
                        "commit": commit,
                    }
                )
            )
        except Exception:  # noqa: BLE001 - sanitize transport error
            raise VoiceProviderError(
                "connection_failed", "Failed to stream audio to ElevenLabs transcription."
            ) from None

    async def _flush(self) -> None:
        if self._uncommitted_bytes:
            await self._send_chunk(b"", commit=True)
        if self._pending_commits:
            await self._finish_event.wait()


class OpenAIRealtimeSTTEngine:
    """Async streaming STT engine backed by OpenAI Realtime Transcription."""

    provider_id = PROVIDER_OPENAI

    def __init__(
        self,
        config: CloudProviderConfig,
        *,
        ws_connector: WsConnector | None = None,
    ) -> None:
        self._config = config
        self._ws_connector = ws_connector

    def create_async_stream(
        self, options: STTStreamOptions | None = None
    ) -> _OpenAIRealtimeSTTStream:
        api_key = self._config.resolve_api_key()
        if not api_key:
            raise VoiceProviderError(
                "auth_failed", "OpenAI API key is not configured on the server."
            )
        resolved = _resolve_stt_options(self._config, options)
        return _OpenAIRealtimeSTTStream(
            base_url=self._config.base_url,
            api_key=api_key,
            options=resolved,
            manual_only_models=self._config.manual_only_stt_models,
            connect_timeout_s=self._config.timeout_s,
            ws_connector=self._ws_connector,
        )


class ElevenLabsScribeSTTEngine:
    """Async streaming STT engine backed by ElevenLabs Scribe Realtime."""

    provider_id = PROVIDER_ELEVENLABS

    def __init__(
        self,
        config: CloudProviderConfig,
        *,
        ws_connector: WsConnector | None = None,
    ) -> None:
        self._config = config
        self._ws_connector = ws_connector

    def create_async_stream(
        self, options: STTStreamOptions | None = None
    ) -> _ElevenLabsScribeSTTStream:
        api_key = self._config.resolve_api_key()
        if not api_key:
            raise VoiceProviderError(
                "auth_failed", "ElevenLabs API key is not configured on the server."
            )
        resolved = _resolve_stt_options(self._config, options)
        return _ElevenLabsScribeSTTStream(
            base_url=self._config.base_url,
            api_key=api_key,
            options=resolved,
            connect_timeout_s=self._config.timeout_s,
            ws_connector=self._ws_connector,
        )


def _resolve_stt_options(
    config: CloudProviderConfig,
    options: STTStreamOptions | None,
) -> STTStreamOptions:
    requested_model = options.model.strip() if options and options.model else ""
    if requested_model and not config.allows_stt_model(requested_model):
        raise VoiceProviderError(
            "model_unavailable",
            f"Model {requested_model!r} is not enabled for {config.provider_id} transcription.",
        )
    model = requested_model or config.default_stt_model
    language = normalize_language(options.language) if options else None
    keyterms = normalize_keyterms(options.keyterms) if options else ()
    try:
        turn_detection = resolve_turn_detection(
            config.provider_id,
            model,
            options.turn_detection if options else None,
            manual_only_models=config.manual_only_stt_models,
        )
    except ValueError as exc:
        raise VoiceProviderError("invalid_turn_detection", str(exc)) from None
    return STTStreamOptions(
        model=model,
        language=language,
        keyterms=keyterms,
        turn_detection=turn_detection,
        enable_logging=options.enable_logging
        if options and options.enable_logging is not None
        else config.enable_logging,
    )


CloudEngineFactory = Callable[[CloudProviderConfig], AsyncDictationEngine]

_CLOUD_STT_ENGINES: dict[str, CloudEngineFactory] = {
    PROVIDER_OPENAI: OpenAIRealtimeSTTEngine,
    PROVIDER_ELEVENLABS: ElevenLabsScribeSTTEngine,
}


def get_cloud_engine(name: str, config: VoiceServerConfig) -> AsyncDictationEngine:
    """Resolve an enabled cloud streaming STT adapter by provider name."""
    factory = _CLOUD_STT_ENGINES.get(name)
    provider = config.cloud_provider(name)
    if factory is None or provider is None:
        raise VoiceProviderError("unsupported_provider", "Unknown cloud dictation provider.")
    reason = provider.disabled_reason(voice_enabled=config.enabled, allow_cloud=config.allow_cloud)
    if reason:
        raise VoiceProviderError(reason, f"Cloud transcription unavailable: {reason}")
    return factory(provider)


def _safe_json_loads(raw: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None
