"""Voice capabilities, server credentials, per-user settings and read-aloud routes."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Any

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.types import Receive, Scope, Send

from omnigent.debug_logging import debug_event
from omnigent.errors import OmnigentError
from omnigent.server.auth import AuthProvider
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.server.routes._origin import require_trusted_origin
from omnigent.server.routes._voice_policy import (
    authorized_cloud_settings,
    require_voice_user,
)
from omnigent.server.voice import (
    DEFAULT_TTS_SPEED,
    MAX_KEYTERMS,
    MAX_TTS_INPUT_CHARS,
    MAX_TTS_SPEED,
    MIN_TTS_SPEED,
    PROVIDER_BROWSER,
    VOICE_SECRET_NAMES,
    delete_voice_credential,
    load_voice_config,
    store_voice_credential,
    voice_capabilities,
)
from omnigent.server.voice_stt import VoiceProviderError
from omnigent.server.voice_tts import (
    SynthesisProvider,
    SynthesisRequest,
    SynthesisStream,
    resolve_tts_provider,
)
from omnigent.stores.user_settings_store import UserSettingsStore

_logger = logging.getLogger(__name__)

MAX_TTS_CONCURRENT_ENV = "OMNIGENT_VOICE_MAX_TTS_STREAMS"
DEFAULT_MAX_TTS_STREAMS = 4
_MAX_CREDENTIAL_BODY_BYTES = 4096


def _max_tts_streams() -> int:
    raw = os.environ.get(MAX_TTS_CONCURRENT_ENV, "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_TTS_STREAMS
    return value if value > 0 else DEFAULT_MAX_TTS_STREAMS


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > max_bytes:
                raise HTTPException(
                    status_code=413, detail="Voice credential payload exceeds size limit."
                )
        except ValueError:
            pass
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > max_bytes:
            raise HTTPException(
                status_code=413, detail="Voice credential payload exceeds size limit."
            )
    return bytes(chunks)


class VoiceTTSRequestBody(BaseModel):
    """Request payload for ``POST /v1/voice/tts``."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=MAX_TTS_INPUT_CHARS)
    truncated: bool = False
    profile: str | None = Field(default=None, max_length=128)
    provider: str | None = Field(default=None, max_length=64)
    model: str | None = Field(default=None, max_length=128)
    voice: str | None = Field(default=None, max_length=64)
    speed: float | None = Field(default=None, ge=MIN_TTS_SPEED, le=MAX_TTS_SPEED)


class VoiceSettingsPayload(BaseModel):
    """Per-user non-secret voice preferences."""

    model_config = ConfigDict(extra="forbid")

    stt_profile: str = Field(default="local", max_length=128)
    tts_profile: str = Field(default="local", max_length=128)
    stt_provider: str = Field(default="auto", max_length=64)
    stt_model: str | None = Field(default=None, max_length=128)
    stt_language: str | None = Field(default=None, max_length=24)
    stt_keyterms: list[str] = Field(default_factory=list, max_length=MAX_KEYTERMS)
    tts_provider: str = Field(default="browser", max_length=64)
    tts_model: str | None = Field(default=None, max_length=128)
    tts_voice: str | None = Field(default=None, max_length=64)
    tts_speed: float = Field(default=DEFAULT_TTS_SPEED, ge=MIN_TTS_SPEED, le=MAX_TTS_SPEED)
    cloud_opt_in: bool = False


def _http_status_for_voice_error(code: str) -> int:
    if code in {"empty_text", "invalid_voice", "unsupported_provider", "unknown_profile"}:
        return 400
    if code == "identity_required":
        return 401
    if code in {"auth_failed", "api_key_missing", "settings_unavailable"}:
        return 503
    if code in {"voice_disabled", "cloud_disabled", "provider_disabled"}:
        return 403
    if code == "rate_limited":
        return 429
    if code == "model_unavailable":
        return 400
    if code in {"timeout", "upstream_unavailable", "connection_failed"}:
        return 502
    return 502


class VoiceCredentialPayload(BaseModel):
    """Write-only API key update payload for a cloud voice provider."""

    model_config = ConfigDict(extra="forbid")

    api_key: str = Field(min_length=8, max_length=512, json_schema_extra={"writeOnly": True})


async def _open_synthesis_stream(
    receive: Receive, provider: SynthesisProvider, options: SynthesisRequest
) -> SynthesisStream:
    opening = asyncio.create_task(provider.synthesize(options))

    async def watch_disconnect() -> None:
        while (await receive())["type"] != "http.disconnect":
            continue
        opening.cancel()

    watcher = asyncio.create_task(watch_disconnect())
    stream = None
    try:
        try:
            stream = await opening
        finally:
            watcher.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.gather(watcher, return_exceptions=True)
        if not watcher.cancelled():
            raise asyncio.CancelledError
        return stream
    except BaseException:
        if stream is not None:
            with anyio.CancelScope(shield=True):
                await stream.aclose()
        raise


def _guarded_chunks(stream: SynthesisStream, started: float) -> AsyncIterator[bytes]:
    async def _iter() -> AsyncIterator[bytes]:
        first_byte_s: float | None = None
        total_bytes = 0
        failed = False
        try:
            async for chunk in stream.chunks:
                if first_byte_s is None:
                    first_byte_s = round(time.monotonic() - started, 3)
                total_bytes += len(chunk)
                yield chunk
        except BaseException:
            failed = True
            raise
        finally:
            phase = "error" if failed else "complete"
            _logger.info(
                "voice tts %s: provider=%s first_byte_s=%s bytes=%d total_s=%.3f",
                phase,
                stream.provider_id,
                first_byte_s,
                total_bytes,
                time.monotonic() - started,
                extra=debug_event(
                    "voice_tts",
                    phase=phase,
                    provider=stream.provider_id,
                    first_byte_s=first_byte_s,
                    bytes=total_bytes,
                ),
            )

    return _iter()


class _VoiceStreamResponse(StreamingResponse):
    """Stream synthesized audio while scoping slot acquisition strictly to ASGI execution."""

    def __init__(
        self,
        *,
        provider_id: str,
        open_stream: Callable[[Receive], Awaitable[SynthesisStream]],
        slots: asyncio.Semaphore,
    ) -> None:
        super().__init__(self._empty_body())
        self._provider_id = provider_id
        self._open_stream = open_stream
        self._slots = slots

    @staticmethod
    async def _empty_body() -> AsyncIterator[bytes]:
        if False:  # pragma: no cover
            yield b""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._slots.locked():
            error_resp = JSONResponse(
                status_code=429,
                content={"detail": "Too many concurrent read-aloud requests; try again shortly."},
            )
            await error_resp(scope, receive, send)
            return

        await self._slots.acquire()
        started = time.monotonic()
        stream: SynthesisStream | None = None
        try:
            try:
                stream = await self._open_stream(receive)
            except asyncio.CancelledError:
                raise
            except VoiceProviderError as exc:
                _logger.warning(
                    "voice tts rejected: provider=%s code=%s",
                    self._provider_id,
                    exc.code,
                    extra=debug_event(
                        "voice_tts",
                        phase="error",
                        provider=self._provider_id,
                        error_code=exc.code,
                    ),
                )
                error_resp = JSONResponse(
                    status_code=_http_status_for_voice_error(exc.code),
                    content={"detail": exc.safe_message},
                )
                await error_resp(scope, receive, send)
                return
            except Exception:
                _logger.exception(
                    "voice tts failed unexpectedly: provider=%s",
                    self._provider_id,
                    extra=debug_event("voice_tts", phase="error", provider=self._provider_id),
                )
                error_resp = JSONResponse(
                    status_code=502,
                    content={"detail": "Voice synthesis failed."},
                )
                await error_resp(scope, receive, send)
                return

            headers = {"Cache-Control": "no-store", "X-Voice-Provider": stream.provider_id}
            if stream.truncated:
                headers["X-Omnigent-TTS-Truncated"] = "true"
            self.media_type = stream.content_type
            self.init_headers(headers)
            self.body_iterator = _guarded_chunks(stream, started)
            await super().__call__(scope, receive, send)
        finally:
            try:
                if stream is not None:
                    with anyio.CancelScope(shield=True):
                        await stream.aclose()
            finally:
                self._slots.release()


def create_voice_router(
    *,
    auth_provider: AuthProvider | None = None,
    server_config: Mapping[str, Any] | None = None,
    user_settings_store: UserSettingsStore | None = None,
    tts_provider_resolver: Callable[[str], SynthesisProvider] | None = None,
) -> APIRouter:
    """Build the router carrying voice capabilities, TTS, and user voice settings."""
    router = APIRouter()
    tts_slots = asyncio.Semaphore(_max_tts_streams())

    @router.get("/voice/capabilities")
    async def get_voice_capabilities(request: Request) -> dict[str, Any]:
        """Return sanitized voice capabilities and server-authorized profiles."""
        _, single_user = require_voice_user(request, auth_provider)
        return await asyncio.to_thread(
            voice_capabilities,
            server_config,
            single_user=single_user,
            can_manage_credentials=single_user,
        )

    @router.put(
        "/voice/providers/{provider}/credential",
        dependencies=[Depends(require_trusted_origin), Depends(require_json_content_type)],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": VoiceCredentialPayload.model_json_schema()}
                },
            }
        },
    )
    async def save_provider_credential(
        request: Request,
        provider: str,
    ) -> dict[str, Any]:
        """Store a cloud voice provider API key write-only on the server."""
        _, single_user = require_voice_user(request, auth_provider)
        if not single_user:
            raise HTTPException(
                status_code=403,
                detail="Server voice credentials can only be configured in single-user mode.",
            )
        normalized_provider = provider.strip().lower()
        if normalized_provider not in VOICE_SECRET_NAMES:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported voice credential provider: {provider!r}",
            )
        cfg = load_voice_config(server_config)
        if not cfg.enabled or not cfg.allow_cloud:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Cloud voice credentials cannot be configured while cloud voice is disabled."
                ),
            )
        provider_cfg = cfg.cloud_provider(normalized_provider)
        if provider_cfg and provider_cfg.api_key_ref:
            raise HTTPException(409, "The server configuration owns this credential.")
        raw_body = await _read_bounded_body(request, _MAX_CREDENTIAL_BODY_BYTES)
        try:
            body = VoiceCredentialPayload.model_validate_json(raw_body)
        except ValidationError:
            raise HTTPException(422, "Invalid voice credential payload.") from None
        try:
            await asyncio.to_thread(store_voice_credential, normalized_provider, body.api_key)
        except json.JSONDecodeError:
            raise HTTPException(
                503, "The server could not update the provider credential."
            ) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (OmnigentError, OSError):
            raise HTTPException(
                503, "The server could not update the provider credential."
            ) from None
        _logger.info(
            "voice provider credential updated: provider=%s",
            normalized_provider,
            extra=debug_event("voice_credential", phase="saved", provider=normalized_provider),
        )
        return await asyncio.to_thread(
            voice_capabilities, server_config, can_manage_credentials=True, single_user=True
        )

    @router.delete(
        "/voice/providers/{provider}/credential",
        dependencies=[Depends(require_trusted_origin)],
    )
    async def remove_provider_credential(
        request: Request,
        provider: str,
    ) -> dict[str, Any]:
        """Delete a stored cloud voice provider API key from the server secret store."""
        _, single_user = require_voice_user(request, auth_provider)
        if not single_user:
            raise HTTPException(
                status_code=403,
                detail="Server voice credentials can only be removed in single-user mode.",
            )
        normalized_provider = provider.strip().lower()
        if normalized_provider not in VOICE_SECRET_NAMES:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported voice credential provider: {provider!r}",
            )
        provider_cfg = load_voice_config(server_config).cloud_provider(normalized_provider)
        if provider_cfg and provider_cfg.config_owns_stored_key:
            raise HTTPException(409, "The server configuration owns this credential.")
        try:
            await asyncio.to_thread(delete_voice_credential, normalized_provider)
        except (OmnigentError, OSError, ValueError):
            raise HTTPException(503, "The server could not complete credential removal.") from None
        _logger.info(
            "voice provider credential removed: provider=%s",
            normalized_provider,
            extra=debug_event("voice_credential", phase="removed", provider=normalized_provider),
        )
        return await asyncio.to_thread(
            voice_capabilities, server_config, can_manage_credentials=True, single_user=True
        )

    @router.get("/settings/voice")
    async def get_voice_settings(request: Request) -> dict[str, Any]:
        """Read the caller's saved non-secret voice preferences."""
        user_id, _ = require_voice_user(request, auth_provider)
        if user_settings_store is None:
            raise HTTPException(503, "Voice settings storage is unavailable.")
        return await asyncio.to_thread(
            user_settings_store.get_voice_settings,
            user_id=user_id,
            config=load_voice_config(server_config),
        )

    @router.put("/settings/voice", dependencies=[Depends(require_json_content_type)])
    async def save_voice_settings(request: Request, body: VoiceSettingsPayload) -> dict[str, Any]:
        """Save the caller's non-secret voice preferences."""
        user_id, _ = require_voice_user(request, auth_provider)
        payload = body.model_dump(exclude_unset=True)
        if user_settings_store is None:
            raise HTTPException(503, "Voice settings storage is unavailable.")
        try:
            return await asyncio.to_thread(
                user_settings_store.save_voice_settings,
                payload,
                user_id=user_id,
                config=load_voice_config(server_config),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post(
        "/voice/tts",
        dependencies=[Depends(require_json_content_type)],
        response_class=StreamingResponse,
        responses={
            200: {
                "content": {
                    mime: {"schema": {"type": "string", "format": "binary"}}
                    for mime in ("audio/wav", "audio/mpeg")
                },
                "headers": {
                    "X-Omnigent-TTS-Truncated": {
                        "description": "Present when playback includes the truncation notice.",
                        "schema": {"type": "boolean"},
                    }
                },
            }
        },
    )
    async def synthesize_speech(request: Request, body: VoiceTTSRequestBody) -> StreamingResponse:
        """Stream synthesized audio for read-aloud without creating an agent turn."""
        user_id, single_user = require_voice_user(request, auth_provider)
        cfg = load_voice_config(server_config)
        if not cfg.enabled:
            raise HTTPException(
                status_code=403, detail="Voice synthesis is disabled on this server."
            )

        role_spec = None
        if body.profile:
            profile = cfg.profiles.get(body.profile.strip())
            if profile is None:
                raise HTTPException(
                    status_code=400, detail=f"Unknown voice profile: {body.profile!r}"
                )
            role_spec = profile.synthesis
            if role_spec is None or (
                body.provider and body.provider.strip().lower() != role_spec.provider
            ):
                raise HTTPException(400, "The profile does not authorize this synthesis provider.")

        provider_id = (body.provider or "").strip().lower() or (
            role_spec.provider if role_spec else ""
        )
        if not provider_id or provider_id == PROVIDER_BROWSER:
            raise HTTPException(
                status_code=400,
                detail="Browser speech synthesis runs client-side; specify a server TTS provider.",
            )

        cloud_cfg = cfg.cloud_provider(provider_id)
        if cloud_cfg is not None:
            try:
                await asyncio.to_thread(
                    authorized_cloud_settings,
                    cfg,
                    provider_id,
                    named_profile=role_spec is not None,
                    single_user=single_user,
                    user_id=user_id,
                    store=user_settings_store,
                )
            except VoiceProviderError as exc:
                raise HTTPException(
                    _http_status_for_voice_error(exc.code), exc.safe_message
                ) from exc

        requested_model = (body.model or "").strip() or None
        requested_voice = (body.voice or "").strip() or None
        if role_spec and not cfg.custom_cloud_allowed(single_user):
            allowed_model = role_spec.model or (cloud_cfg.default_tts_model if cloud_cfg else None)
            allowed_voice = role_spec.voice or (cloud_cfg.default_voice if cloud_cfg else None)
            allowed_speed = role_spec.speed if role_spec.speed is not None else DEFAULT_TTS_SPEED
            if any(
                value is not None and value != allowed
                for value, allowed in (
                    (requested_model, allowed_model),
                    (requested_voice, allowed_voice),
                    (body.speed, allowed_speed),
                )
            ):
                raise HTTPException(403, "The server has not enabled custom cloud voice settings.")

        model = requested_model or (role_spec.model if role_spec else None)
        voice = requested_voice or (role_spec.voice if role_spec else None)
        speed = (
            body.speed
            if body.speed is not None
            else (
                role_spec.speed if role_spec and role_spec.speed is not None else DEFAULT_TTS_SPEED
            )
        )

        if tts_slots.locked():
            raise HTTPException(
                status_code=429,
                detail="Too many concurrent read-aloud requests; try again shortly.",
            )

        options = SynthesisRequest(
            text=body.text,
            truncated=body.truncated,
            enable_logging=role_spec.enable_logging if role_spec else None,
            model=model,
            voice=voice,
            speed=speed,
        )

        async def _open(receive: Receive) -> SynthesisStream:
            if tts_provider_resolver is not None:
                provider = tts_provider_resolver(provider_id)
            else:
                provider = resolve_tts_provider(provider_id, server_config=server_config)
            return await _open_synthesis_stream(receive, provider, options)

        return _VoiceStreamResponse(
            provider_id=provider_id,
            open_stream=_open,
            slots=tts_slots,
        )

    return router
