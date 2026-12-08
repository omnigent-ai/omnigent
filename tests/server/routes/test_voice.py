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
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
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
            server_config={"voice": {"allow_cloud": True, "allow_custom_cloud": True}},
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


def test_voice_settings_persistence_round_trip(
    voice_store: UserSettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET/PUT /v1/settings/voice persists normalized non-secret user preferences."""
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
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


def test_unavailable_voice_store_reports_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    app = FastAPI()
    app.include_router(create_voice_router(), prefix="/v1")
    with TestClient(app) as tc:
        assert tc.get("/v1/settings/voice").status_code == 503
        assert tc.put("/v1/settings/voice", json={}).status_code == 503
        assert tc.put("/v1/settings/voice", json={"tts_speed": 99.0}).status_code == 422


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
            server_config={"voice": {"allow_cloud": True, "allow_custom_cloud": True}},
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
    closed = asyncio.Event()
    opened = False

    async def chunks() -> AsyncIterator[bytes]:
        yield b"audio"

    async def open_stream(receive: Any) -> SynthesisStream:
        nonlocal opened
        del receive
        opened = True
        return SynthesisStream("test", "audio/mpeg", chunks(), close_fn=closed.set)

    async def receive() -> Message:
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        assert message["type"] == "http.response.start"
        raise asyncio.CancelledError

    response = _VoiceStreamResponse(provider_id="test", open_stream=open_stream, slots=slots)
    # Constructing the response must neither acquire a slot nor open the upstream stream.
    assert not slots.locked()
    assert not opened
    with pytest.raises(asyncio.CancelledError):
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    assert opened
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
            server_config={"voice": {"allow_cloud": True, "allow_custom_cloud": True}},
            cloud_engine_resolver=lambda provider: engine,
        )
    )
    with TestClient(app) as tc, tc.websocket_connect("/dictation/stream?provider=openai") as ws:
        assert ws.receive_json()["type"] == "ready"
        assert "timed out" in ws.receive_json()["message"]
        assert ws.receive()["type"] == "websocket.close"
    assert engine.last_stream and engine.last_stream.closed


def test_cloud_authorization_precedes_provider_resolution(
    voice_store: UserSettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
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

    from omnigent.errors import ErrorCode, OmnigentError

    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)
    anonymous = FastAPI()
    anonymous.include_router(
        create_voice_router(server_config=config, user_settings_store=voice_store)
    )
    with TestClient(anonymous) as tc:
        for call in (
            lambda: tc.get("/voice/capabilities"),
            lambda: tc.get("/settings/voice"),
            lambda: tc.put("/settings/voice", json={"cloud_opt_in": True}),
            lambda: tc.post("/voice/tts", json={"profile": "paid", "text": "Hello"}),
            lambda: tc.put(
                "/voice/providers/openai/credential",
                json={"api_key": "sk-test-credential-123456"},
            ),
            lambda: tc.delete("/voice/providers/openai/credential"),
        ):
            with pytest.raises(OmnigentError) as exc:
                call()
            assert exc.value.code == ErrorCode.UNAUTHORIZED


def test_explicit_fake_requires_the_configured_fake_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENGINE_ENV, "remote")
    app = FastAPI()
    app.include_router(create_dictation_router(engine_provider=FakeDictationEngine))
    with TestClient(app) as tc, tc.websocket_connect("/dictation/stream?provider=fake") as ws:
        assert ws.receive_json()["type"] == "error"


def test_voice_settings_round_trip_conversation_instructions(
    voice_store: UserSettingsStore,
) -> None:
    app = FastAPI()
    app.include_router(
        create_voice_router(
            auth_provider=_FixedUserAuthProvider("alice"),
            user_settings_store=voice_store,
        ),
        prefix="/v1",
    )
    with TestClient(app) as tc:
        saved = tc.put(
            "/v1/settings/voice",
            json={"conversation_instructions": "  Be concise.\x00 Use British English.  "},
        )
        assert saved.status_code == 200
        assert saved.json()["conversation_instructions"] == "Be concise. Use British English."

        fetched = tc.get("/v1/settings/voice")
        assert fetched.status_code == 200
        assert fetched.json()["conversation_instructions"] == "Be concise. Use British English."

        too_long = tc.put(
            "/v1/settings/voice",
            json={"conversation_instructions": "a" * 501},
        )
        assert too_long.status_code == 422

        cleared = tc.put("/v1/settings/voice", json={"conversation_instructions": "   "})
        assert cleared.status_code == 200
        assert cleared.json()["conversation_instructions"] is None


async def test_tts_adapter_resilience_future_ids_pinning_and_tolerant_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TTS adapters pass novel upstream IDs through unless admin-pinned, and parse tolerantly."""
    from omnigent.server.voice import voice_capabilities
    from tests.server.test_voice_stt import _ScriptedFakeWs

    monkeypatch.setenv(OPENAI_API_KEY_ENV, "test-tts-key")
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "test-el-key")

    unpinned_cfg = load_voice_config()
    assert unpinned_cfg.openai is not None and unpinned_cfg.elevenlabs is not None

    # OpenAI TTS: novel built-in voice ("juniper") serializes as a string, NOT {"id": ...}.
    socket = _ScriptedFakeWs()
    socket.push({"type": "session.created", "future_field": True})
    socket.push({"type": "future.upstream.notice"})
    socket.push({"type": "session.updated"})
    socket.push({"type": "response.output_audio.delta", "delta": "AQACAA=="})
    socket.push({"type": "response.done", "response": {"status": "completed", "extra": 1}})

    seen_urls: list[str] = []

    async def connect(url: str, headers: dict[str, str], timeout: float) -> _ScriptedFakeWs:
        seen_urls.append(url)
        return socket

    stream = await OpenAITTSEngine(unpinned_cfg.openai, ws_connector=connect).synthesize(
        SynthesisRequest(text="Hello.", model="gpt-realtime-2099", voice="juniper")
    )
    assert "model=gpt-realtime-2099" in seen_urls[0]
    assert socket.sent[0]["session"]["audio"]["output"]["voice"] == "juniper"
    _ = b"".join([chunk async for chunk in stream.chunks])

    # Malformed response.done (missing response object) raises VoiceProviderError, not KeyError.
    bad_socket = _ScriptedFakeWs()
    bad_socket.push({"type": "session.updated"})
    bad_socket.push({"type": "response.done"})

    async def connect_bad(*args: Any) -> _ScriptedFakeWs:
        return bad_socket

    with pytest.raises(VoiceProviderError) as malformed:
        await OpenAITTSEngine(unpinned_cfg.openai, ws_connector=connect_bad).synthesize(
            SynthesisRequest(text="Hello.")
        )
    assert malformed.value.code == "provider_error"

    # ElevenLabs TTS: novel model + voice ID pass through unpinned.
    seen_el: list[tuple[str, dict[str, Any]]] = []

    def el_handler(req: httpx.Request) -> httpx.Response:
        seen_el.append((str(req.url), json.loads(req.content)))
        return httpx.Response(200, headers={"content-type": "audio/mpeg"}, content=b"ID3")

    el_engine = ElevenLabsTTSEngine(
        unpinned_cfg.elevenlabs,
        http_client_factory=lambda timeout, verify: httpx.AsyncClient(
            transport=httpx.MockTransport(el_handler), timeout=timeout
        ),
    )
    el_stream = await el_engine.synthesize(
        SynthesisRequest(text="Hello.", model="eleven_future_v9", voice="futureVoiceId99")
    )
    _ = b"".join([chunk async for chunk in el_stream.chunks])
    assert "/v1/text-to-speech/futureVoiceId99/stream" in seen_el[0][0]
    assert seen_el[0][1]["model_id"] == "eleven_future_v9"

    # Explicit admin pinning rejects non-pinned models/voices and sets allows_custom_* = False.
    pinned_config = {
        "voice": {
            "allow_cloud": True,
            "providers": {
                "openai": {"tts_models": ["gpt-realtime-2.1-mini"], "voices": ["coral"]},
            },
        }
    }
    caps = voice_capabilities(pinned_config, single_user=True)
    openai_tts_cap = next(p for p in caps["synthesis_providers"] if p["id"] == "openai")
    assert openai_tts_cap["allows_custom_models"] is False
    assert openai_tts_cap["allows_custom_voices"] is False
    assert openai_tts_cap["min_speed"] == 0.5
    assert openai_tts_cap["max_speed"] == 1.5

    el_tts_cap = next(p for p in caps["synthesis_providers"] if p["id"] == "elevenlabs")
    assert el_tts_cap["allows_custom_models"] is True
    assert el_tts_cap["allows_custom_voices"] is True
    assert el_tts_cap["min_speed"] == 0.7
    assert el_tts_cap["max_speed"] == 1.2

    pinned_cfg = load_voice_config(pinned_config)
    assert pinned_cfg.openai is not None
    with pytest.raises(VoiceProviderError) as pinned_err:
        await OpenAITTSEngine(pinned_cfg.openai, ws_connector=connect).synthesize(
            SynthesisRequest(text="Hello.", model="gpt-realtime-2099", voice="coral")
        )
    assert pinned_err.value.code == "model_unavailable"


def test_multi_user_named_tts_profile_allows_resolved_defaults_and_rejects_overrides(
    voice_store: UserSettingsStore,
) -> None:
    """Named TTS profiles compare against resolved provider defaults, not raw None."""
    voice_store.save_voice_settings({"cloud_opt_in": True}, user_id="reader")
    fake_tts = FakeTTSEngine()
    config = {
        "voice": {
            "allow_cloud": True,
            "profiles": {"standard": {"synthesis": {"provider": "openai"}}},
        }
    }
    app = FastAPI()
    app.include_router(
        create_voice_router(
            auth_provider=_FixedUserAuthProvider("reader"),
            server_config=config,
            user_settings_store=voice_store,
            tts_provider_resolver=lambda _: fake_tts,
        ),
        prefix="/v1",
    )
    with TestClient(app) as tc:
        # Sending explicit provider defaults (including whitespace) succeeds in multi-user mode.
        ok = tc.post(
            "/v1/voice/tts",
            json={
                "profile": "standard",
                "text": "Hello.",
                "model": " gpt-realtime-2.1-mini ",
                "voice": " coral ",
                "speed": 1.0,
            },
        )
        assert ok.status_code == 200
        # Non-default overrides are still rejected when custom cloud is disabled.
        assert (
            tc.post(
                "/v1/voice/tts",
                json={"profile": "standard", "text": "Hello.", "speed": 1.25},
            ).status_code
            == 403
        )
        assert (
            tc.post(
                "/v1/voice/tts",
                json={"profile": "standard", "text": "Hello.", "voice": "alloy"},
            ).status_code
            == 403
        )
        assert (
            tc.post(
                "/v1/voice/tts",
                json={"profile": "standard", "text": "Hello.", "model": "gpt-realtime-2099"},
            ).status_code
            == 403
        )
        # Extra unknown fields fail closed (ConfigDict(extra="forbid")).
        assert (
            tc.post(
                "/v1/voice/tts",
                json={"profile": "standard", "text": "Hello.", "unexpected": True},
            ).status_code
            == 422
        )


def test_single_user_auth_none_consistency_across_all_voice_endpoints(
    voice_store: UserSettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With auth_provider=None and OMNIGENT_LOCAL_SINGLE_USER=1, all routes use local user."""
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    fake_tts = FakeTTSEngine()
    fake_stt = _FakeAsyncSTTEngine("openai")
    app = FastAPI()
    app.include_router(
        create_voice_router(
            auth_provider=None,
            user_settings_store=voice_store,
            tts_provider_resolver=lambda _: fake_tts,
        ),
        prefix="/v1",
    )
    app.include_router(
        create_dictation_router(
            auth_provider=None,
            user_settings_store=voice_store,
            cloud_engine_resolver=lambda _: fake_stt,
        ),
        prefix="/v1",
    )
    with TestClient(app) as tc:
        assert tc.get("/v1/voice/capabilities").status_code == 200
        assert tc.put("/v1/settings/voice", json={"cloud_opt_in": True}).status_code == 200
        assert (
            tc.post("/v1/voice/tts", json={"provider": "openai", "text": "Hello."}).status_code
            == 200
        )
        with tc.websocket_connect("/v1/dictation/stream?provider=openai") as ws:
            assert ws.receive_json() == {"type": "ready"}
            ws.send_text(json.dumps({"type": "stop"}))
            assert ws.receive_json() == {"type": "stopped", "text": "trailing words"}


def test_settings_partial_update_rejects_profile_provider_desync_and_non_json(
    voice_store: UserSettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Partial PUT updating provider without clearing a named profile fails closed with 400."""
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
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
        # Non-JSON Content-Type rejected by require_json_content_type.
        assert (
            tc.put(
                "/v1/settings/voice",
                content='{"cloud_opt_in":true}',
                headers={"Content-Type": "text/plain"},
            ).status_code
            == 415
        )
        # Seed named profile "device" for both roles.
        assert (
            tc.put(
                "/v1/settings/voice", json={"stt_profile": "device", "tts_profile": "device"}
            ).status_code
            == 200
        )
        # Updating stt_provider or tts_provider without switching to custom profile is rejected.
        assert tc.put("/v1/settings/voice", json={"stt_provider": "openai"}).status_code == 400
        assert tc.put("/v1/settings/voice", json={"tts_provider": "openai"}).status_code == 400
        current = tc.get("/v1/settings/voice").json()
        assert current["stt_profile"] == "device"
        assert current["stt_provider"] == "sherpa"
        assert current["tts_profile"] == "device"
        assert current["tts_provider"] == "browser"
        # Switching to custom alongside provider succeeds, including open tts_provider strings.
        assert (
            tc.put(
                "/v1/settings/voice",
                json={"tts_profile": "custom", "tts_provider": "future-tts-vendor"},
            ).status_code
            == 200
        )


def test_allow_custom_cloud_is_explicit_and_separate_from_allow_cloud(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Writing allow_cloud: true explicitly no longer enables custom cloud in multi-user mode."""
    from omnigent.server.voice import ALLOW_CUSTOM_CLOUD_ENV

    monkeypatch.delenv(ALLOW_CLOUD_ENV, raising=False)
    monkeypatch.delenv(ALLOW_CUSTOM_CLOUD_ENV, raising=False)

    explicit_default = load_voice_config({"voice": {"allow_cloud": True}})
    assert explicit_default.allow_cloud is True
    assert explicit_default.allow_custom_cloud is False
    assert explicit_default.custom_cloud_allowed(single_user=True) is True
    assert explicit_default.custom_cloud_allowed(single_user=False) is False

    custom_yaml = load_voice_config({"voice": {"allow_cloud": True, "allow_custom_cloud": True}})
    assert custom_yaml.custom_cloud_allowed(single_user=False) is True

    monkeypatch.setenv(ALLOW_CUSTOM_CLOUD_ENV, "1")
    custom_env = load_voice_config({"voice": {"allow_cloud": True}})
    assert custom_env.custom_cloud_allowed(single_user=False) is True
    blocked_cloud = load_voice_config(
        {"voice": {"allow_cloud": False, "allow_custom_cloud": True}}
    )
    assert blocked_cloud.custom_cloud_allowed(single_user=False) is False
    assert blocked_cloud.custom_cloud_allowed(single_user=True) is False


async def test_openai_tts_malformed_error_close_suppression_and_total_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenAI TTS parses malformed errors safely, suppresses close errors, and bounds duration."""
    from omnigent.server import voice_tts
    from tests.server.test_voice_stt import _ScriptedFakeWs

    monkeypatch.setenv(OPENAI_API_KEY_ENV, "test-tts-key")
    cfg = load_voice_config().openai
    assert cfg is not None

    for bad_error in (
        {"type": "error", "error": "plain-string-error"},
        {"type": "error", "error": {"code": 429, "type": 100}},
    ):
        socket = _ScriptedFakeWs()
        socket.push({"type": "session.updated"})
        socket.push(bad_error)

        async def broken_close(sock: _ScriptedFakeWs = socket) -> None:
            sock.closed = True
            raise RuntimeError("broken transport on close")

        socket.close = broken_close  # type: ignore[method-assign]

        async def connect(*args: Any, sock: _ScriptedFakeWs = socket) -> _ScriptedFakeWs:
            return sock

        with pytest.raises(VoiceProviderError) as exc:
            await OpenAITTSEngine(cfg, ws_connector=connect).synthesize(SynthesisRequest("Hello."))
        assert exc.value.code == "provider_error"
        assert socket.closed

    # Total synthesis wall-clock deadline cuts off a slow trickling OpenAI stream.
    monkeypatch.setattr(voice_tts, "_TTS_TOTAL_TIMEOUT_S", 0.05)
    slow_ws = _ScriptedFakeWs()
    slow_ws.push({"type": "session.updated"})
    slow_ws.push({"type": "response.output_audio.delta", "delta": "AQACAA=="})

    async def connect_slow(*args: Any) -> _ScriptedFakeWs:
        return slow_ws

    stream = await OpenAITTSEngine(cfg, ws_connector=connect_slow).synthesize(
        SynthesisRequest("Hello.")
    )
    with pytest.raises(VoiceProviderError) as timeout_err:
        _ = [chunk async for chunk in stream.chunks]
    assert timeout_err.value.code == "timeout"
    assert slow_ws.closed


async def test_elevenlabs_tts_total_deadline_stops_trickling_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ElevenLabs TTS enforces total wall-clock synthesis timeout on trickling HTTP streams."""
    from omnigent.server import voice_tts

    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "test-el-key")
    monkeypatch.setattr(voice_tts, "_TTS_TOTAL_TIMEOUT_S", 0.05)
    cfg = load_voice_config().elevenlabs
    assert cfg is not None

    class _TrickleStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"ID3"
            await asyncio.sleep(1.0)
            yield b"late"

    engine = ElevenLabsTTSEngine(
        cfg,
        http_client_factory=lambda timeout, verify: httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200, headers={"content-type": "audio/mpeg"}, stream=_TrickleStream()
                )
            ),
            timeout=timeout,
        ),
    )
    stream = await engine.synthesize(SynthesisRequest("Hello."))
    with pytest.raises(VoiceProviderError) as exc:
        _ = [chunk async for chunk in stream.chunks]
    assert exc.value.code == "timeout"


async def test_tts_guarded_chunks_logs_error_phase_on_midstream_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Mid-stream failure logs phase='error' instead of falsely reporting phase='complete'."""
    import logging

    from omnigent.server.routes.voice import _guarded_chunks
    from omnigent.server.voice_tts import SynthesisStream

    async def failing_chunks() -> AsyncIterator[bytes]:
        yield b"chunk1"
        raise VoiceProviderError("timeout", "Upstream stalled.")

    stream = SynthesisStream(
        provider_id="openai", content_type="audio/wav", chunks=failing_chunks()
    )
    caplog.set_level(logging.INFO, logger="omnigent.server.routes.voice")
    with pytest.raises(VoiceProviderError):
        _ = [chunk async for chunk in _guarded_chunks(stream, 0.0)]
    assert any("voice tts error:" in rec.message for rec in caplog.records)
    assert not any("voice tts complete:" in rec.message for rec in caplog.records)


def test_dictation_ws_rejects_oversized_binary_frame(
    voice_store: UserSettingsStore,
) -> None:
    """Oversized client audio frames fail closed instead of stalling the event loop."""
    from omnigent.server.voice_stt import MAX_STT_FRAME_BYTES

    voice_store.save_voice_settings({"cloud_opt_in": True}, user_id="speaker")
    engine = _FakeAsyncSTTEngine("openai")
    app = FastAPI()
    app.include_router(
        create_dictation_router(
            auth_provider=_FixedUserAuthProvider("speaker"),
            server_config={"voice": {"allow_cloud": True, "allow_custom_cloud": True}},
            cloud_engine_resolver=lambda _: engine,
            user_settings_store=voice_store,
        ),
        prefix="/v1",
    )
    with TestClient(app) as tc, tc.websocket_connect("/v1/dictation/stream?provider=openai") as ws:
        assert ws.receive_json() == {"type": "ready"}
        ws.send_bytes(b"\x00" * (MAX_STT_FRAME_BYTES + 2))
        frame = ws.receive_json()
        assert frame["type"] == "error"
        assert "maximum allowed size" in frame["message"]
        assert ws.receive()["type"] == "websocket.close"
    assert engine.last_stream is not None and engine.last_stream.closed


def test_voice_settings_validates_conversation_profile_modes_and_model_id(
    voice_store: UserSettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Section 3.6: Validate conversation_profile, literal modes, model ID, profile strip."""
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "sk-live-test-key-12345678")
    config = {
        "voice": {
            "allow_cloud": True,
            "profiles": {
                "team": {"conversation": {"provider": "openai-live", "voice": "ash"}},
                "stt-only": {"transcription": {"provider": "sherpa"}},
            },
        }
    }
    app = FastAPI()
    app.include_router(
        create_voice_router(
            auth_provider=_FixedUserAuthProvider("alice"),
            user_settings_store=voice_store,
            server_config=config,
        ),
        prefix="/v1",
    )
    with TestClient(app) as tc:
        # Invalid Literal values for conversation_mode / conversation_turn_mode return 422.
        assert (
            tc.put("/v1/settings/voice", json={"conversation_mode": "invalid"}).status_code == 422
        )
        assert (
            tc.put("/v1/settings/voice", json={"conversation_turn_mode": "invalid"}).status_code
            == 422
        )
        # Unknown or non-conversation profile returns 400.
        assert (
            tc.put("/v1/settings/voice", json={"conversation_profile": "unknown"}).status_code
            == 400
        )
        assert (
            tc.put("/v1/settings/voice", json={"conversation_profile": "stt-only"}).status_code
            == 400
        )
        # Valid conversation profile and custom profile succeed.
        ok = tc.put(
            "/v1/settings/voice",
            json={
                "conversation_mode": "live",
                "conversation_turn_mode": "silence",
                "conversation_profile": "team",
                "conversation_model": "../escape",
                "cloud_opt_in": True,
            },
        )
        assert ok.status_code == 200
        data = ok.json()
        assert data["conversation_profile"] == "team"
        assert data["conversation_mode"] == "live"
        assert data["conversation_turn_mode"] == "silence"
        assert data["conversation_model"] is None  # rejected traversal id

        # Profile with surrounding whitespace is stripped cleanly on POST /v1/voice/sessions.
        sess = tc.post(
            "/v1/voice/sessions",
            json={"target_session_id": "chat_1", "profile": "  team  "},
        )
        assert sess.status_code == 201
        assert sess.json()["voice"] == "ash"


def test_live_auto_dispatch_policy_defaults_overrides_capabilities_and_settings(
    voice_store: UserSettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """live_auto_dispatch_allowed defaults by mode, honors YAML/env overrides, and advertises."""
    from omnigent.server.voice import ALLOW_LIVE_AUTO_DISPATCH_ENV, voice_capabilities

    monkeypatch.delenv(ALLOW_LIVE_AUTO_DISPATCH_ENV, raising=False)

    # Defaults: True on single-user, False on multi-user.
    default_cfg = load_voice_config()
    assert default_cfg.allow_live_auto_dispatch is None
    assert default_cfg.live_auto_dispatch_allowed(single_user=True) is True
    assert default_cfg.live_auto_dispatch_allowed(single_user=False) is False
    assert voice_capabilities(single_user=True)["live_auto_dispatch_allowed"] is True
    assert voice_capabilities(single_user=False)["live_auto_dispatch_allowed"] is False

    # Explicit YAML override beats mode default in both directions.
    yaml_enabled = load_voice_config({"voice": {"allow_live_auto_dispatch": True}})
    assert yaml_enabled.allow_live_auto_dispatch is True
    assert yaml_enabled.live_auto_dispatch_allowed(single_user=False) is True
    assert yaml_enabled.live_auto_dispatch_allowed(single_user=True) is True

    yaml_disabled = load_voice_config({"voice": {"allow_live_auto_dispatch": False}})
    assert yaml_disabled.allow_live_auto_dispatch is False
    assert yaml_disabled.live_auto_dispatch_allowed(single_user=True) is False
    assert yaml_disabled.live_auto_dispatch_allowed(single_user=False) is False

    # Env var overrides YAML.
    monkeypatch.setenv(ALLOW_LIVE_AUTO_DISPATCH_ENV, "1")
    env_enabled = load_voice_config({"voice": {"allow_live_auto_dispatch": False}})
    assert env_enabled.live_auto_dispatch_allowed(single_user=False) is True

    monkeypatch.setenv(ALLOW_LIVE_AUTO_DISPATCH_ENV, "0")
    env_disabled = load_voice_config({"voice": {"allow_live_auto_dispatch": True}})
    assert env_disabled.live_auto_dispatch_allowed(single_user=True) is False
    monkeypatch.delenv(ALLOW_LIVE_AUTO_DISPATCH_ENV, raising=False)

    # Capabilities endpoint and settings round-trip for conversation_live_dispatch.
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    app = FastAPI()
    app.include_router(
        create_voice_router(
            auth_provider=None,
            user_settings_store=voice_store,
            server_config={"voice": {"allow_cloud": True}},
        ),
        prefix="/v1",
    )
    with TestClient(app) as tc:
        caps = tc.get("/v1/voice/capabilities")
        assert caps.status_code == 200
        assert caps.json()["live_auto_dispatch_allowed"] is True

        initial = tc.get("/v1/settings/voice")
        assert initial.status_code == 200
        assert initial.json()["conversation_live_dispatch"] == "confirm"

        invalid_dispatch = tc.put(
            "/v1/settings/voice", json={"conversation_live_dispatch": "invalid"}
        )
        assert invalid_dispatch.status_code == 422

        auto = tc.put("/v1/settings/voice", json={"conversation_live_dispatch": "auto"})
        assert auto.status_code == 200
        assert auto.json()["conversation_live_dispatch"] == "auto"
        assert tc.get("/v1/settings/voice").json()["conversation_live_dispatch"] == "auto"

        reset = tc.put("/v1/settings/voice", json={"conversation_live_dispatch": None})
        assert reset.status_code == 200
        assert reset.json()["conversation_live_dispatch"] == "confirm"


def test_live_voice_context_mode_vad_and_truncation_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """load_voice_config resolves context mode, semantic_vad, eagerness, and retention_ratio."""
    from omnigent.server.voice import (
        LIVE_CONTEXT_MODE_ENV,
        OPENAI_LIVE_TURN_DETECTION_ENV,
        OPENAI_LIVE_VAD_EAGERNESS_ENV,
    )

    monkeypatch.delenv(LIVE_CONTEXT_MODE_ENV, raising=False)
    monkeypatch.delenv(OPENAI_LIVE_TURN_DETECTION_ENV, raising=False)
    monkeypatch.delenv(OPENAI_LIVE_VAD_EAGERNESS_ENV, raising=False)

    defaults = load_voice_config()
    assert defaults.live_context_mode == "sanitized"
    assert defaults.openai is not None
    assert defaults.openai.live_turn_detection == "server_vad"
    assert defaults.openai.live_vad_eagerness == "auto"
    assert defaults.openai.live_truncation_retention_ratio == 0.8

    yaml_cfg = load_voice_config(
        {
            "voice": {
                "live_context_mode": "metadata_only",
                "providers": {
                    "openai": {
                        "live_turn_detection": "semantic_vad",
                        "live_vad_eagerness": "high",
                        "live_truncation_retention_ratio": 0.65,
                    }
                },
            }
        }
    )
    assert yaml_cfg.live_context_mode == "metadata_only"
    assert yaml_cfg.openai is not None
    assert yaml_cfg.openai.live_turn_detection == "semantic_vad"
    assert yaml_cfg.openai.live_vad_eagerness == "high"
    assert yaml_cfg.openai.live_truncation_retention_ratio == 0.65

    # None explicitly disables truncation; out-of-range values fall back to 0.8.
    disabled_trunc = load_voice_config(
        {"voice": {"providers": {"openai": {"live_truncation_retention_ratio": None}}}}
    )
    assert disabled_trunc.openai is not None
    assert disabled_trunc.openai.live_truncation_retention_ratio is None

    for bad_ratio in (0.05, 1.5, True, "bad"):
        bad_cfg = load_voice_config(
            {"voice": {"providers": {"openai": {"live_truncation_retention_ratio": bad_ratio}}}}
        )
        assert bad_cfg.openai is not None
        assert bad_cfg.openai.live_truncation_retention_ratio == 0.8

    # Env vars override YAML; invalid values fall back cleanly.
    monkeypatch.setenv(LIVE_CONTEXT_MODE_ENV, "metadata_only")
    monkeypatch.setenv(OPENAI_LIVE_TURN_DETECTION_ENV, "semantic_vad")
    monkeypatch.setenv(OPENAI_LIVE_VAD_EAGERNESS_ENV, "medium")
    env_cfg = load_voice_config(
        {
            "voice": {
                "live_context_mode": "sanitized",
                "providers": {
                    "openai": {
                        "live_turn_detection": "server_vad",
                        "live_vad_eagerness": "low",
                    }
                },
            }
        }
    )
    assert env_cfg.live_context_mode == "metadata_only"
    assert env_cfg.openai is not None
    assert env_cfg.openai.live_turn_detection == "semantic_vad"
    assert env_cfg.openai.live_vad_eagerness == "medium"

    monkeypatch.setenv(LIVE_CONTEXT_MODE_ENV, "invalid_mode")
    monkeypatch.setenv(OPENAI_LIVE_TURN_DETECTION_ENV, "invalid_vad")
    monkeypatch.setenv(OPENAI_LIVE_VAD_EAGERNESS_ENV, "invalid_eagerness")
    fallback_cfg = load_voice_config()
    assert fallback_cfg.live_context_mode == "sanitized"
    assert fallback_cfg.openai is not None
    assert fallback_cfg.openai.live_turn_detection == "server_vad"
    assert fallback_cfg.openai.live_vad_eagerness == "auto"
