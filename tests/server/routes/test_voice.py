"""Route and integration tests for voice capabilities, cloud dictation WS, TTS, and settings."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.dictation import ENGINE_ENV, MODEL_DIR_ENV, FakeDictationEngine
from omnigent.server.dictation_worker import create_worker_app
from omnigent.server.routes.dictation import create_dictation_router
from omnigent.server.routes.voice import create_voice_router
from omnigent.server.voice import (
    ALLOW_CLOUD_ENV,
    ELEVENLABS_API_KEY_ENV,
    OPENAI_API_KEY_ENV,
    PROVIDER_ELEVENLABS,
    PROVIDER_FAKE,
    PROVIDER_OPENAI,
    load_voice_config,
)
from omnigent.server.voice_stt import DictationStreamEvent, STTStreamOptions, VoiceProviderError
from omnigent.server.voice_tts import (
    ElevenLabsTTSEngine,
    FakeTTSEngine,
    OpenAITTSEngine,
    SynthesisRequest,
)
from omnigent.stores.user_settings_store import UserSettingsStore


@pytest.fixture
def voice_store(tmp_path: Path) -> UserSettingsStore:
    from omnigent.db.db_models import ConversationBase
    from omnigent.db.utils import get_or_create_engine

    db_uri = f"sqlite:///{tmp_path / 'voice_settings.db'}"
    ConversationBase.metadata.create_all(get_or_create_engine(db_uri))
    return UserSettingsStore(db_uri)


class _NoIdentityAuthProvider:
    def get_user_id(self, request: object) -> None:
        del request
        return


class _FixedUserAuthProvider:
    def __init__(self, user_id: str) -> None:
        self._user_id = user_id

    def get_user_id(self, request: object) -> str:
        del request
        return self._user_id


class _StubPermissionStore:
    def __init__(self, admins: set[str]) -> None:
        self._admins = admins

    def is_admin(self, user_id: str) -> bool:
        return user_id in self._admins


@pytest.fixture(autouse=True)
def _isolate_voice_secret_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep voice credential tests hermetic from the host OS keychain."""
    monkeypatch.setenv("OMNIGENT_DISABLE_KEYRING", "1")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "omnigent-config"))


class _FakeAsyncSTTStream:
    """In-memory AsyncDictationStreamHandle for route-level WS contract tests."""

    def __init__(self, provider_id: str, options: STTStreamOptions | None) -> None:
        self.provider_id = provider_id
        self.options = options
        self.closed = False
        self.bytes_seen = 0
        self._queue: asyncio.Queue[DictationStreamEvent | None] = asyncio.Queue()

    async def start(self) -> None:
        return None

    async def feed_pcm16(self, data: bytes) -> None:
        self.bytes_seen += len(data)
        if self.bytes_seen == 3200:
            await self._queue.put(DictationStreamEvent(kind="partial", text="hello"))
        elif self.bytes_seen >= 6400:
            await self._queue.put(DictationStreamEvent(kind="final", text="Hello world."))

    async def finish(self) -> str:
        await self._queue.put(None)
        return "trailing words"

    async def close(self) -> None:
        self.closed = True
        await self._queue.put(None)

    async def events(self) -> AsyncIterator[DictationStreamEvent]:
        while True:
            ev = await self._queue.get()
            if ev is None:
                return
            yield ev


class _FakeAsyncSTTEngine:
    def __init__(self, provider_id: str) -> None:
        self.provider_id = provider_id
        self.last_stream: _FakeAsyncSTTStream | None = None

    def create_async_stream(self, options: STTStreamOptions | None = None) -> _FakeAsyncSTTStream:
        self.last_stream = _FakeAsyncSTTStream(self.provider_id, options)
        return self.last_stream


async def test_voice_capabilities_are_separate_from_public_info(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Only the voice endpoint exposes provider capabilities."""
    monkeypatch.setenv(MODEL_DIR_ENV, str(tmp_path))
    monkeypatch.delenv(ENGINE_ENV, raising=False)
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "sk-super-secret-do-not-expose")
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "el-super-secret-do-not-expose")
    monkeypatch.setenv(ALLOW_CLOUD_ENV, "1")

    resp = await client.get("/v1/info")
    assert resp.status_code == 200
    raw_text = resp.text
    assert "sk-super-secret-do-not-expose" not in raw_text
    assert "el-super-secret-do-not-expose" not in raw_text

    body = resp.json()
    # Default dictation_available stays False when local sherpa models aren't installed.
    assert body["dictation_available"] is False
    assert "voice" not in body
    resp = await client.get("/v1/voice/capabilities")
    assert resp.status_code == 200
    assert "sk-super-secret-do-not-expose" not in resp.text
    assert "el-super-secret-do-not-expose" not in resp.text
    voice_info = resp.json()
    assert voice_info["enabled"] is True
    assert voice_info["allow_cloud"] is True
    assert voice_info["default_profile"] == "local"

    stt_by_id = {p["id"]: p for p in voice_info["transcription_providers"]}
    assert stt_by_id["openai"]["available"] is True
    assert stt_by_id["openai"]["external_data"] is True
    assert "gpt-live-transcribe" in stt_by_id["openai"]["models"]
    assert stt_by_id["elevenlabs"]["available"] is True
    assert "scribe_v3_live" in stt_by_id["elevenlabs"]["models"]
    assert stt_by_id["sherpa"]["available"] is False

    tts_by_id = {p["id"]: p for p in voice_info["synthesis_providers"]}
    assert tts_by_id["browser"]["available"] is True
    assert tts_by_id["openai"]["available"] is True
    assert tts_by_id["elevenlabs"]["available"] is True


@pytest.mark.parametrize("flush_fails", [False, True])
@pytest.mark.parametrize("provider", [PROVIDER_OPENAI, PROVIDER_ELEVENLABS])
def test_dictation_ws_routes_opt_in_cloud_provider_and_options(
    provider: str,
    voice_store: UserSettingsStore,
    flush_fails: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WS /v1/dictation/stream?provider=... streams async partials, finals, and stop tail."""
    store = voice_store
    store.save_voice_settings(
        {"stt_keyterms": ["example"], "cloud_opt_in": True}, user_id="speaker"
    )
    if flush_fails:

        async def finish(stream: _FakeAsyncSTTStream) -> str:
            await stream._queue.put(DictationStreamEvent(kind="final", text="Approved words."))
            raise VoiceProviderError("timeout", "Final segment timed out.")

        monkeypatch.setattr(_FakeAsyncSTTStream, "finish", finish)

    engine = _FakeAsyncSTTEngine(provider)
    app = FastAPI()
    app.include_router(
        create_dictation_router(
            auth_provider=_FixedUserAuthProvider("speaker"),
            server_config={"voice": {"allow_cloud": True}},
            engine_provider=FakeDictationEngine,
            cloud_engine_resolver=lambda requested: engine,
            user_settings_store=store,
        ),
        prefix="/v1",
    )

    with (
        TestClient(app) as tc,
        tc.websocket_connect(f"/v1/dictation/stream?provider={provider}&language=en") as ws,
    ):
        assert json.loads(ws.receive_text()) == {"type": "ready"}
        ws.send_bytes(b"\x00" * 3200)
        assert json.loads(ws.receive_text()) == {"type": "partial", "text": "hello"}
        ws.send_bytes(b"\x00" * 3200)
        ws.send_text(json.dumps({"type": "stop"}))
        assert json.loads(ws.receive_text()) == {"type": "final", "text": "Hello world."}
        if flush_fails:
            assert ws.receive_json() == {"type": "final", "text": "Approved words."}
            assert ws.receive_json() == {"type": "error", "message": "Final segment timed out."}
            assert ws.receive()["type"] == "websocket.close"
        else:
            assert ws.receive_json() == {"type": "stopped", "text": "trailing words"}

    assert engine.last_stream is not None
    assert engine.last_stream.closed is True
    assert engine.last_stream.options is not None
    assert engine.last_stream.options.language == "en"
    assert engine.last_stream.options.keyterms == ("example",)


def test_dictation_ws_rejects_unknown_provider_and_disabled_cloud(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unknown or disabled providers fail closed without falling back to another engine."""
    monkeypatch.setenv(ALLOW_CLOUD_ENV, "0")
    app = FastAPI()
    app.include_router(create_dictation_router(engine_provider=FakeDictationEngine), prefix="/v1")

    with TestClient(app) as tc:
        with tc.websocket_connect("/v1/dictation/stream?provider=openai") as ws:
            frame = json.loads(ws.receive_text())
            assert frame["type"] == "error"
            assert "cloud_disabled" in frame["message"] or "unavailable" in frame["message"]

        with tc.websocket_connect("/v1/dictation/stream?provider=evil-url-provider") as ws:
            frame = json.loads(ws.receive_text())
            assert frame["type"] == "error"


def test_voice_tts_route_streams_sanitized_audio_and_enforces_auth(
    voice_store: UserSettingsStore,
) -> None:
    """POST /v1/voice/tts streams audio, sanitizes speech text, and rejects unauthed callers."""
    voice_store.save_voice_settings({"cloud_opt_in": True}, user_id="user-1")
    fake_tts = FakeTTSEngine()
    app = FastAPI()
    app.include_router(
        create_voice_router(
            auth_provider=_FixedUserAuthProvider("user-1"),
            user_settings_store=voice_store,
            tts_provider_resolver=lambda pid: fake_tts,
            server_config={
                "voice": {
                    "profiles": {
                        "test-profile": {"synthesis": {"provider": "openai", "speed": 1.3}}
                    }
                }
            },
        ),
        prefix="/v1",
    )

    with TestClient(app) as tc:
        resp = tc.post(
            "/v1/voice/tts",
            json={
                "provider": PROVIDER_FAKE,
                "text": "Done! Token sk-proj-secretvalue1234567890.\n```py\nsecret()\n```",
                "speed": 1.1,
            },
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("audio/wav")
        assert resp.headers["cache-control"] == "no-store"
        assert resp.content.startswith(b"RIFF")
        assert fake_tts.last_sanitized_text is not None
        assert "sk-proj-secretvalue1234567890" not in fake_tts.last_sanitized_text
        assert "Code block omitted." in fake_tts.last_sanitized_text

        long_reply = tc.post("/v1/voice/tts", json={"profile": "test-profile", "text": "a" * 5000})
        assert long_reply.headers["X-Omnigent-TTS-Truncated"] == "true"
        assert fake_tts.last_request and fake_tts.last_request.speed == 1.3
        assert len(fake_tts.last_sanitized_text) == 4096
        assert fake_tts.last_sanitized_text.endswith("... reply truncated for read-aloud")
        shortened = tc.post(
            "/v1/voice/tts",
            json={"profile": "test-profile", "text": "Short safe prefix", "truncated": True},
        )
        assert shortened.headers["X-Omnigent-TTS-Truncated"] == "true"
        assert fake_tts.last_sanitized_text.endswith("... reply truncated for read-aloud")
        assert (
            tc.post(
                "/v1/voice/tts", json={"profile": "local", "provider": "openai", "text": "Hello"}
            ).status_code
            == 400
        )
        assert (
            tc.post(
                "/v1/voice/tts",
                content='{"text":"Hello","provider":"openai"}',
                headers={"Content-Type": "text/plain"},
            ).status_code
            == 415
        )

        # Browser provider is client-side only; server rejects cleanly.
        bad = tc.post("/v1/voice/tts", json={"provider": "browser", "text": "Hello"})
        assert bad.status_code == 400

    from omnigent.errors import ErrorCode, OmnigentError

    unauthed_app = FastAPI()
    unauthed_app.include_router(
        create_voice_router(auth_provider=_NoIdentityAuthProvider()), prefix="/v1"
    )
    with TestClient(unauthed_app, raise_server_exceptions=True) as tc:
        for call in (
            lambda: tc.get("/v1/voice/capabilities"),
            lambda: tc.post("/v1/voice/tts", json={"provider": "openai", "text": "Hi"}),
            lambda: tc.get("/v1/settings/voice"),
        ):
            with pytest.raises(OmnigentError) as exc:
                call()
            assert exc.value.code == ErrorCode.UNAUTHORIZED


@pytest.mark.parametrize("operation", ["dictation", "read-aloud"])
@pytest.mark.parametrize("close_on", ["send", "recv"])
async def test_openai_invalid_key_close_reports_credential_guidance(
    monkeypatch: pytest.MonkeyPatch, operation: str, close_on: str
) -> None:
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close

    from omnigent.server.voice_stt import OpenAIRealtimeSTTEngine
    from tests.server.test_voice_stt import _ScriptedFakeWs

    monkeypatch.setenv(OPENAI_API_KEY_ENV, "invalid-example-key")
    config = load_voice_config().openai
    assert config is not None
    rejection = ConnectionClosedError(Close(3000, "invalid_request_error.invalid_api_key"), None)

    def reject_send(ws: _ScriptedFakeWs, message: dict[str, Any]) -> None:
        raise rejection

    socket = _ScriptedFakeWs(on_send=reject_send if close_on == "send" else None)
    if close_on == "recv":
        socket.push_error(rejection)

    async def connect(url: str, headers: dict[str, str], timeout: float) -> _ScriptedFakeWs:
        return socket

    with pytest.raises(VoiceProviderError, match="Check the server API key") as error:
        if operation == "dictation":
            engine = OpenAIRealtimeSTTEngine(config, ws_connector=connect)
            await engine.create_async_stream().start()
        else:
            await OpenAITTSEngine(config, ws_connector=connect).synthesize(SynthesisRequest("Hi"))
    assert error.value.code == "auth_failed"
    assert socket.closed


@pytest.mark.parametrize(
    "voice,wire_voice", [("coral", "coral"), ("voice_example", {"id": "voice_example"})]
)
async def test_realtime_synthesis_reads_text_and_streams_pcm_as_wave(
    monkeypatch: pytest.MonkeyPatch,
    voice: str,
    wire_voice: str | dict[str, str],
) -> None:
    import wave
    from io import BytesIO

    from tests.server.test_voice_stt import _ScriptedFakeWs

    monkeypatch.setenv(OPENAI_API_KEY_ENV, "test-tts-key")
    cfg = load_voice_config(
        {"voice": {"providers": {"openai": {"voices": ["coral", "voice_example"]}}}}
    )
    assert cfg.openai is not None
    socket = _ScriptedFakeWs()
    socket.push({"type": "session.created"})
    socket.push({"type": "session.updated"})
    socket.push({"type": "response.output_audio.delta", "delta": "AQACAA=="})
    socket.push({"type": "response.done", "response": {"status": "completed"}})

    async def connect(url: str, headers: dict[str, str], timeout: float) -> _ScriptedFakeWs:
        assert url == "wss://api.openai.com/v1/realtime?model=gpt-realtime-2.1-mini"
        assert headers == {"Authorization": "Bearer test-tts-key"}
        assert timeout > 0
        return socket

    engine = OpenAITTSEngine(cfg.openai, ws_connector=connect)
    stream = await engine.synthesize(SynthesisRequest(text="Read this.", voice=voice, speed=1.2))
    session = socket.sent[0]["session"]
    assert session["output_modalities"] == ["audio"]
    assert session["tools"] == []
    assert session["audio"]["output"] == {
        "format": {"type": "audio/pcm", "rate": 24000},
        "voice": wire_voice,
        "speed": 1.2,
    }
    assert socket.sent[1]["response"]["input"][0]["content"] == [
        {"type": "input_text", "text": "Read this."}
    ]
    assert stream.content_type == "audio/wav"
    audio = b"".join([chunk async for chunk in stream.chunks])
    with wave.open(BytesIO(audio)) as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (24000, 1, 2)
        assert wav.readframes(2) == b"\x01\x00\x02\x00"
    assert socket.closed


async def test_elevenlabs_tts_streams_audio_and_classifies_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "el-tts-secret-456")
    cfg = load_voice_config()
    assert cfg.elevenlabs is not None
    seen_requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def el_handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(
            (str(request.url), dict(request.headers), json.loads(request.content.decode()))
        )
        return httpx.Response(200, headers={"content-type": "audio/mpeg"}, content=b"ID3el-mp3")

    el_engine = ElevenLabsTTSEngine(
        cfg.elevenlabs,
        http_client_factory=lambda timeout, verify: httpx.AsyncClient(
            transport=httpx.MockTransport(el_handler), timeout=timeout
        ),
    )
    el_stream = await el_engine.synthesize(
        SynthesisRequest(
            text="Hello from ElevenLabs.",
            model="eleven_flash_v2_5",
            voice="EXAVITQu4vr4xnSDxMaL",
            speed=1.0,
            enable_logging=False,
        )
    )
    el_audio = b"".join([chunk async for chunk in el_stream.chunks])
    assert el_audio == b"ID3el-mp3"
    assert (
        seen_requests[0][0]
        == "https://api.elevenlabs.io/v1/text-to-speech/EXAVITQu4vr4xnSDxMaL/stream?enable_logging=false"
    )
    assert seen_requests[0][2]["voice_settings"] == {"speed": 1.0}
    assert seen_requests[0][1]["xi-api-key"] == "el-tts-secret-456"

    # Rate limit error is classified cleanly without leaking credentials.
    rate_limited_engine = ElevenLabsTTSEngine(
        cfg.elevenlabs,
        http_client_factory=lambda timeout, verify: httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    429,
                    json={
                        "error": {"code": "rate_limit_exceeded", "message": "sk-tts-secret-123"}
                    },
                )
            ),
            timeout=timeout,
        ),
    )
    with pytest.raises(VoiceProviderError) as exc:
        await rate_limited_engine.synthesize(SynthesisRequest(text="Rate limited test."))
    assert exc.value.code == "rate_limited"
    assert "sk-tts-secret-123" not in str(exc.value)


def test_voice_settings_persistence_round_trip(voice_store: UserSettingsStore) -> None:
    """GET/PUT /v1/settings/voice persists normalized non-secret user preferences."""
    config = {
        "voice": {
            "default_profile": "device",
            "profiles": {
                "device": {
                    "transcription": {"provider": "sherpa"},
                    "synthesis": {"provider": "browser"},
                }
            },
        }
    }
    app = FastAPI()
    app.include_router(
        create_voice_router(user_settings_store=voice_store, server_config=config), prefix="/v1"
    )
    with TestClient(app) as tc:
        initial = tc.get("/v1/settings/voice")
        assert initial.status_code == 200
        assert initial.json()["stt_provider"] == "sherpa"
        assert initial.json()["stt_profile"] == "device"
        assert initial.json()["tts_provider"] == "browser"
        assert initial.json()["cloud_opt_in"] is False
        assert tc.put("/v1/settings/voice", json={"profile": "obsolete"}).status_code == 422

        saved = tc.put(
            "/v1/settings/voice",
            json={
                "stt_profile": "custom",
                "tts_profile": "custom",
                "stt_provider": "openai",
                "stt_model": "gpt-live-transcribe",
                "stt_language": "en-GB",
                "stt_keyterms": ["Omnigent", "Keel", "Omnigent"],
                "tts_provider": "elevenlabs",
                "tts_model": "eleven_flash_v2_5",
                "tts_voice": "EXAVITQu4vr4xnSDxMaL",
                "tts_speed": 1.15,
                "cloud_opt_in": True,
            },
        )
        assert saved.status_code == 200
        data = saved.json()
        assert data["stt_provider"] == "openai"
        assert data["stt_keyterms"] == ["Omnigent", "Keel"]
        assert data["tts_provider"] == "elevenlabs"
        assert data["cloud_opt_in"] is True

        reloaded = tc.get("/v1/settings/voice")
        assert reloaded.status_code == 200
        assert reloaded.json() == data
        assert data["stt_profile"] == data["tts_profile"] == "custom"
        tc.put("/v1/settings/voice", json={"cloud_opt_in": False, "stt_profile": "device"})
        updated = tc.put("/v1/settings/voice", json={"tts_speed": 1.1}).json()
        assert updated["cloud_opt_in"] is False
        assert updated["stt_profile"] == "device"
        assert updated["stt_provider"] == "sherpa"
        assert updated["tts_profile"] == "custom"
        conflict = tc.put(
            "/v1/settings/voice",
            json={"tts_profile": "device", "tts_provider": "elevenlabs", "cloud_opt_in": True},
        )
        assert conflict.status_code == 400
        assert tc.get("/v1/settings/voice").json() == updated
        selected = tc.put("/v1/settings/voice", json={"tts_profile": "device"})
        assert selected.status_code == 200
        assert selected.json()["tts_provider"] == "browser"


def test_voice_provider_credential_write_only_lifecycle_and_admin_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Write-only credential endpoints save/remove keys immediately and gate non-admins."""
    from omnigent.errors import ErrorCode, OmnigentError

    monkeypatch.delenv(OPENAI_API_KEY_ENV, raising=False)
    monkeypatch.delenv(ELEVENLABS_API_KEY_ENV, raising=False)
    monkeypatch.delenv(ALLOW_CLOUD_ENV, raising=False)
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    admin_app = FastAPI()
    admin_app.include_router(
        create_voice_router(
            auth_provider=UnifiedAuthProvider("header", local_single_user=True),
            permission_store=_StubPermissionStore({"admin-user"}),  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )
    with TestClient(admin_app) as tc:
        before = tc.get("/v1/voice/capabilities").json()
        openai_before = next(
            p for p in before["transcription_providers"] if p["id"] == PROVIDER_OPENAI
        )
        assert openai_before["available"] is False
        assert openai_before["credential_source"] == "none"
        assert openai_before["can_manage_credentials"] is True

        secret = "sk-live-write-only-test-key-987654321"
        invalid = tc.put("/v1/voice/providers/openai/credential", json={"api_key": secret * 64})
        assert invalid.status_code == 422
        assert secret not in invalid.text

        saved_resp = tc.put(
            "/v1/voice/providers/openai/credential",
            json={"api_key": secret},
        )
        assert saved_resp.status_code == 200
        assert secret not in saved_resp.text
        openai_after = next(
            p for p in saved_resp.json()["transcription_providers"] if p["id"] == PROVIDER_OPENAI
        )
        assert openai_after["available"] is True
        assert openai_after["credential_source"] == "keychain"

        # Invalid provider name fails closed.
        bad = tc.put(
            "/v1/voice/providers/unknown/credential",
            json={"api_key": secret},
        )
        assert bad.status_code == 400

        # Deleting removes the stored key immediately.
        deleted_resp = tc.delete("/v1/voice/providers/openai/credential")
        assert deleted_resp.status_code == 200
        openai_deleted = next(
            p for p in deleted_resp.json()["transcription_providers"] if p["id"] == PROVIDER_OPENAI
        )
        assert openai_deleted["available"] is False
        assert openai_deleted["credential_source"] == "none"

    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER")
    member_app = FastAPI()
    member_app.include_router(
        create_voice_router(
            auth_provider=_FixedUserAuthProvider("admin-user"),
            permission_store=_StubPermissionStore({"admin-user"}),  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )
    with TestClient(member_app, raise_server_exceptions=True) as tc:
        caps = tc.get("/v1/voice/capabilities").json()
        openai_member = next(
            p for p in caps["transcription_providers"] if p["id"] == PROVIDER_OPENAI
        )
        assert openai_member["can_manage_credentials"] is False
        with pytest.raises(OmnigentError) as exc:
            tc.put(
                "/v1/voice/providers/openai/credential",
                json={"api_key": "sk-blocked-member-key-123456"},
            )
        assert exc.value.code == ErrorCode.FORBIDDEN
        with pytest.raises(OmnigentError) as exc:
            tc.delete("/v1/voice/providers/openai/credential")
        assert exc.value.code == ErrorCode.FORBIDDEN


@pytest.mark.parametrize(
    "path", ["", "?provider=auto", "?profile=local", "?profile=local&provider=openai"]
)
def test_implicit_cloud_dictation_is_denied(path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENGINE_ENV, PROVIDER_OPENAI)
    app = FastAPI()
    app.include_router(create_dictation_router(), prefix="/v1")
    with TestClient(app) as tc, tc.websocket_connect("/v1/dictation/stream" + path) as ws:
        assert ws.receive_json()["type"] == "error"


def test_worker_only_serves_configured_legacy_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENGINE_ENV, "fake")
    with TestClient(create_worker_app()) as tc:
        with tc.websocket_connect("/v1/dictation/stream?provider=openai") as ws:
            assert ws.receive_json()["type"] == "error"
        with tc.websocket_connect("/v1/dictation/stream") as ws:
            assert ws.receive_json()["type"] == "ready"


def test_unavailable_voice_store_reports_failure() -> None:
    app = FastAPI()
    app.include_router(create_voice_router(), prefix="/v1")
    with TestClient(app) as tc:
        assert tc.get("/v1/settings/voice").status_code == 503
        assert tc.put("/v1/settings/voice", json={}).status_code == 503
        assert tc.put("/v1/settings/voice", json={"tts_provider": "fake"}).status_code == 422


def test_config_owned_credential_never_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.onboarding.secrets import store_secret

    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "ambient-test-key")
    monkeypatch.delenv("TEST_VOICE_KEY", raising=False)
    store_secret("voice_openai_api_key", "saved-test-key")
    config = {
        "voice": {
            "providers": {
                "openai": {"api_key_ref": "env:TEST_VOICE_KEY", "base_url": "https://example.test"}
            }
        }
    }
    app = FastAPI()
    app.include_router(create_voice_router(server_config=config), prefix="/v1")
    with TestClient(app) as tc:
        provider = next(
            p
            for p in tc.get("/v1/voice/capabilities").json()["synthesis_providers"]
            if p["id"] == "openai"
        )
        assert not provider["available"]
        assert provider["credential_source"] == "config"
        assert provider["has_stored_credential"]
        assert (
            tc.put(
                "/v1/voice/providers/openai/credential", json={"api_key": "replacement"}
            ).status_code
            == 409
        )
        assert tc.delete("/v1/voice/providers/openai/credential").status_code == 200
        cfg = load_voice_config(config)
        assert cfg.openai and cfg.openai.base_url == "https://api.openai.com"
        assert cfg.openai.resolve_api_key() is None


def test_accounts_mode_cannot_manage_keys_on_a_local_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError

    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    accounts = UnifiedAuthProvider("accounts", local_single_user=True)
    monkeypatch.setattr(accounts, "get_user_id", lambda request: "member")
    app = FastAPI()
    app.include_router(
        create_voice_router(
            auth_provider=accounts,
            permission_store=_StubPermissionStore(set()),
        )
    )
    with TestClient(app) as tc:
        caps = tc.get("/voice/capabilities").json()
        assert not any(p.get("can_manage_credentials") for p in caps["synthesis_providers"])
        for method in ("PUT", "DELETE"):
            with pytest.raises(OmnigentError) as denied:
                tc.request(
                    method, "/voice/providers/openai/credential", json={"api_key": "example-value"}
                )
            assert denied.value.code == ErrorCode.FORBIDDEN


def test_authenticated_server_without_permission_store_cannot_write_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError

    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    app = FastAPI()
    app.include_router(
        create_voice_router(auth_provider=_FixedUserAuthProvider("member")), prefix="/v1"
    )
    with TestClient(app) as tc, pytest.raises(OmnigentError) as denied:
        tc.delete("/v1/voice/providers/openai/credential")
    assert denied.value.code == ErrorCode.FORBIDDEN


async def test_disconnect_cancels_synthesis_before_first_audio(
    voice_store: UserSettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from starlette.types import Message

    monkeypatch.setenv("OMNIGENT_VOICE_MAX_TTS_STREAMS", "1")
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class WaitingProvider:
        provider_id = "openai"

        async def synthesize(self, options: SynthesisRequest) -> Any:
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

    provider = WaitingProvider()
    app = FastAPI()
    app.include_router(
        create_voice_router(
            auth_provider=_FixedUserAuthProvider("reader"),
            server_config={"voice": {"allow_cloud": True}},
            user_settings_store=voice_store,
            tts_provider_resolver=lambda _: provider,
        )
    )
    voice_store.save_voice_settings({"cloud_opt_in": True}, user_id="reader")

    body = json.dumps({"provider": "openai", "text": "Hello"}).encode()
    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "path": "/voice/tts",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
    }

    async def receive() -> Message:
        if not started.is_set() and not received.is_set():
            received.set()
            return {"type": "http.request", "body": body}
        await started.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        pytest.fail("Audio was sent after disconnect")

    for _ in range(2):
        received = asyncio.Event()
        started.clear()
        cancelled.clear()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(app(scope, receive, send), timeout=2)
        assert cancelled.is_set()


async def test_read_aloud_releases_slot_before_first_body_write() -> None:
    from starlette.types import Message

    from omnigent.server.routes.voice import _VoiceStreamResponse
    from omnigent.server.voice_tts import SynthesisStream

    slots = asyncio.Semaphore(1)
    await slots.acquire()
    closed = asyncio.Event()

    async def chunks() -> AsyncIterator[bytes]:
        yield b"audio"

    async def receive() -> Message:
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        assert message["type"] == "http.response.start"
        raise asyncio.CancelledError

    stream = SynthesisStream("test", "audio/mpeg", chunks(), close_fn=closed.set)
    response = _VoiceStreamResponse(stream, stream.chunks, slots)
    with pytest.raises(asyncio.CancelledError):
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    assert closed.is_set()
    assert not slots.locked()


def test_idle_cloud_take_releases_provider(
    monkeypatch: pytest.MonkeyPatch, voice_store: UserSettingsStore
) -> None:
    from omnigent.server.routes import dictation

    monkeypatch.setattr(dictation, "_CLOUD_IDLE_TIMEOUT_S", 0.05)
    engine = _FakeAsyncSTTEngine("openai")
    app = FastAPI()
    voice_store.save_voice_settings({"cloud_opt_in": True}, user_id="speaker")
    app.include_router(
        create_dictation_router(
            auth_provider=_FixedUserAuthProvider("speaker"),
            user_settings_store=voice_store,
            server_config={"voice": {"allow_cloud": True}},
            cloud_engine_resolver=lambda provider: engine,
        )
    )
    with TestClient(app) as tc, tc.websocket_connect("/dictation/stream?provider=openai") as ws:
        assert ws.receive_json()["type"] == "ready"
        assert "timed out" in ws.receive_json()["message"]
        assert ws.receive()["type"] == "websocket.close"
    assert engine.last_stream and engine.last_stream.closed


def test_cloud_authorization_precedes_provider_resolution(voice_store: UserSettingsStore) -> None:
    config = {
        "voice": {
            "profiles": {
                "paid": {
                    "transcription": {"provider": "openai"},
                    "synthesis": {"provider": "openai"},
                }
            }
        }
    }
    auth = _FixedUserAuthProvider("speaker")
    stt = _FakeAsyncSTTEngine("openai")
    tts = FakeTTSEngine()
    app = FastAPI()
    app.include_router(
        create_voice_router(
            server_config=config,
            auth_provider=auth,
            user_settings_store=voice_store,
            tts_provider_resolver=lambda provider: tts,
        )
    )
    app.include_router(
        create_dictation_router(
            server_config=config,
            auth_provider=auth,
            user_settings_store=voice_store,
            cloud_engine_resolver=lambda provider: stt,
        )
    )
    with TestClient(app) as tc:
        voice_store.save_voice_settings({"cloud_opt_in": True}, user_id="speaker")
        assert (
            tc.post("/voice/tts", json={"provider": "openai", "text": "Hello"}).status_code == 403
        )
        with tc.websocket_connect("/dictation/stream?provider=openai") as ws:
            assert ws.receive_json()["type"] == "error"
        assert tc.post("/voice/tts", json={"profile": "paid", "text": "Hello"}).status_code == 200
        assert tc.put("/settings/voice", json={"cloud_opt_in": False}).status_code == 200
        assert tc.post("/voice/tts", json={"profile": "paid", "text": "Hello"}).status_code == 403
        with tc.websocket_connect("/dictation/stream?profile=paid") as ws:
            assert ws.receive_json()["type"] == "error"
        assert stt.last_stream is None

    anonymous = FastAPI()
    anonymous.include_router(
        create_voice_router(server_config=config, user_settings_store=voice_store)
    )
    with TestClient(anonymous) as tc:
        assert tc.post("/voice/tts", json={"profile": "paid", "text": "Hello"}).status_code == 401


def test_configured_keychain_entry_cannot_be_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.onboarding.secrets import load_secret, store_secret

    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "true")
    name = "voice_openai_api_key"
    store_secret(name, "example-key")
    app = FastAPI()
    app.include_router(
        create_voice_router(
            server_config={"voice": {"providers": {"openai": {"api_key_ref": f"keychain:{name}"}}}}
        )
    )
    with TestClient(app) as tc:
        caps = tc.get("/voice/capabilities").json()
        assert not next(p for p in caps["synthesis_providers"] if p["id"] == "openai")[
            "has_stored_credential"
        ]
        assert tc.delete("/voice/providers/openai/credential").status_code == 409
        assert load_secret(name) == "example-key"


def test_inaccessible_stored_key_does_not_use_an_ambient_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import keyring.errors

    monkeypatch.delenv("OMNIGENT_DISABLE_KEYRING")
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "ambient-example")

    def locked(service: str, name: str) -> str:
        raise keyring.errors.KeyringLocked()

    monkeypatch.setattr(keyring, "get_password", locked)
    cfg = load_voice_config({"voice": {"allow_cloud": True}})
    assert cfg.openai and cfg.openai.resolve_api_key() is None


def test_explicit_fake_requires_the_configured_fake_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENGINE_ENV, "remote")
    app = FastAPI()
    app.include_router(create_dictation_router(engine_provider=FakeDictationEngine))
    with TestClient(app) as tc, tc.websocket_connect("/dictation/stream?provider=fake") as ws:
        assert ws.receive_json()["type"] == "error"
