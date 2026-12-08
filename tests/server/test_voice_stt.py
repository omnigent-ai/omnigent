"""Contract and failure tests for streaming STT adapters and PCM resampling.

Covers both OpenAI Realtime Transcription and ElevenLabs Scribe Realtime
against hermetic in-memory WebSocket fakes (no network calls, no vendor keys):

- Stateful 16 kHz → 24 kHz PCM16 resampling across chunk boundaries and flush.
- Handshake wire payloads (headers, session.update, query params, keyterms).
- Revisable partials, multiple ordered finals, duplicate/replay deduplication,
  empty audio, trailing tail commit on ``finish()``, and late-frame suppression.
- Failure classification (auth denied, rate limited, model unavailable, timeout,
  mid-take disconnect) with secret-redaction checks.
- Local-only mode (``allow_cloud=False``) and non-loopback TLS enforcement.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from array import array
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from omnigent.server import voice
from omnigent.server.voice import (
    ALLOW_CLOUD_ENV,
    ELEVENLABS_API_KEY_ENV,
    OPENAI_API_KEY_ENV,
    PROVIDER_ELEVENLABS,
    PROVIDER_OPENAI,
    load_voice_config,
    sanitize_text_for_speech,
    validate_provider_url,
)
from omnigent.server.voice_stt import (
    DictationStreamEvent,
    ElevenLabsScribeSTTEngine,
    OpenAIRealtimeSTTEngine,
    Pcm16Resampler,
    STTStreamOptions,
    VoiceProviderError,
    default_ws_connect,
    get_cloud_engine,
)


@pytest.fixture(autouse=True)
def _isolate_voice_secret_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """Keep voice credential tests hermetic from the host OS keychain."""
    monkeypatch.setenv("OMNIGENT_DISABLE_KEYRING", "1")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "omnigent-config"))


class _ScriptedFakeWs:
    """In-memory async WebSocket stand-in for deterministic STT protocol tests."""

    def __init__(self, *, on_send: Any = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.incoming: asyncio.Queue[str | Exception] = asyncio.Queue()
        self.closed = False
        self._on_send = on_send

    def push(self, payload: dict[str, Any]) -> None:
        self.incoming.put_nowait(json.dumps(payload))

    def push_error(self, exc: Exception) -> None:
        self.incoming.put_nowait(exc)

    async def send(self, data: str) -> None:
        if self.closed:
            raise RuntimeError("socket closed")
        parsed = json.loads(data)
        self.sent.append(parsed)
        if self._on_send is not None:
            self._on_send(self, parsed)

    async def recv(self) -> str:
        item = await self.incoming.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True
        self.incoming.put_nowait(RuntimeError("closed"))


def _pcm_chunk(samples: list[int]) -> bytes:
    arr = array("h", samples)
    return arr.tobytes()


def test_resampler_16k_to_24k_preserves_length_odd_bytes_and_tail() -> None:
    """16 kHz → 24 kHz resamples 1.5x across odd-split chunks without losing tails."""
    resampler = Pcm16Resampler(in_rate=16_000, out_rate=24_000)
    raw = _pcm_chunk([i * 100 for i in range(160)])  # 10 ms at 16 kHz = 160 samples
    # Split on an odd byte boundary to verify carry-byte alignment.
    part1 = resampler.process(raw[:75])
    part2 = resampler.process(raw[75:199])
    part3 = resampler.process(raw[199:])
    tail = resampler.flush()

    combined = part1 + part2 + part3 + tail
    assert len(combined) % 2 == 0
    out_samples = array("h")
    out_samples.frombytes(combined)
    # 160 input samples at 1.5x produces ~240 output samples (within +/- 2 boundary samples).
    assert 238 <= len(out_samples) <= 241
    assert out_samples[0] == 0
    assert out_samples[-1] >= 15_800


def test_validate_provider_url_requires_tls() -> None:
    assert validate_provider_url("https://api.openai.com") == "https://api.openai.com"
    for url in ("http://127.0.0.1:9999", "ws://localhost:8100"):
        with pytest.raises(ValueError, match="TLS"):
            validate_provider_url(url, allow_ws=True)
    with pytest.raises(ValueError, match="TLS"):
        validate_provider_url("http://api.example.com")
    with pytest.raises(ValueError, match="TLS"):
        validate_provider_url("ws://api.example.com", allow_ws=True)


def test_sanitize_text_for_speech_omits_code_tables_urls_and_secrets() -> None:
    """Speech-safe mode removes code blocks, tables, URLs, and redacts secrets."""
    raw = (
        "## Deployment summary\n\n"
        "Use key sk-proj-supersecretkey1234567890 and Bearer tok_abcdefghijklmnop.\n\n"
        "```python\nprint('hello')\n```\n\n"
        "| Service | Status |\n"
        "| --- | --- |\n"
        "| api | ok |\n\n"
        "See [docs](https://example.com/docs) or https://example.com/raw."
    )
    spoken = sanitize_text_for_speech(raw)
    assert "sk-proj-supersecretkey1234567890" not in spoken
    assert "tok_abcdefghijklmnop" not in spoken
    assert "redacted secret" in spoken
    assert "Code block omitted." in spoken
    assert "print('hello')" not in spoken
    assert "Table omitted." in spoken
    assert "https://example.com" not in spoken
    assert "docs" in spoken

    spoken = sanitize_text_for_speech(
        "Summary\n\n    private_query()\n\n"
        "|Name|\n|---|\n|private_cell|\nAuthorization: Basic YTpi"
    )
    assert "private_query" not in spoken
    assert "private_cell" not in spoken
    assert "YTpi" not in spoken

    markdown = (
        "**Password:** hidden-value\n"
        "~~~~python\n```\nprivate_line\n~~~\nmore_code\n~~~~~\nPublic summary"
    )
    spoken = sanitize_text_for_speech(markdown)
    assert "hidden-value" not in spoken
    assert "private_line" not in spoken and "more_code" not in spoken
    assert "Public summary" in spoken

    for private in (
        "Password: `river maple cedar`",
        "Password: ``river `maple` cedar``",
        "> > ~~~py\n> > river maple cedar\n> > ~~~",
        "1. ~~~sql\n   SELECT 'river maple cedar'\n   ~~~",
        "1.\t~~~sql\n\tSELECT 'river maple cedar'\n\t~~~",
        "> - ```sql\n>   SELECT 'river maple cedar'\n>   ```",
        "`docker login --password 'river maple cedar'`",
        "postgresql+driver://river:maple@db.example.org/cedar",
    ):
        safe = sanitize_text_for_speech(private + "\nPublic summary")
        assert not any(part in safe for part in ("river", "maple", "cedar", "db.example.org"))
        assert "Public summary" in safe

    sensitive = "password='two words' sk_abcdefghijklmnop ----"
    assert "two words" not in sanitize_text_for_speech(sensitive)
    assert "abcdefghijklmnop" not in sanitize_text_for_speech(sensitive)
    pem_header = "-----" + "BEGIN PRIVATE KEY-----"
    pem_footer = "-----" + "END PRIVATE KEY-----"
    assert "private material" not in sanitize_text_for_speech(
        f"{pem_header}\nprivate material\n{pem_footer}"
    )


def test_local_only_mode_disables_cloud_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    """OMNIGENT_VOICE_ALLOW_CLOUD=0 prevents cloud provider resolution even with keys."""
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "sk-test-1234567890")
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "el-test-1234567890")
    monkeypatch.setenv(ALLOW_CLOUD_ENV, "0")

    caps = voice.voice_capabilities()
    assert caps["allow_cloud"] is False
    for provider in (*caps["transcription_providers"], *caps["synthesis_providers"]):
        if provider["id"] in {"openai", "elevenlabs"}:
            assert provider["available"] is False
            assert provider["unavailable_reason"] == voice.REASON_CLOUD_DISABLED

    with pytest.raises(VoiceProviderError) as exc:
        get_cloud_engine(PROVIDER_OPENAI, load_voice_config())
    assert exc.value.code == voice.REASON_CLOUD_DISABLED


async def test_openai_stt_contract_flow_revisions_dedup_and_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenAI adapter sends GA handshake, resamples 24k PCM, dedupes finals, commits tail."""
    secret = "sk-test-secret-openai-999"
    monkeypatch.setenv(OPENAI_API_KEY_ENV, secret)
    monkeypatch.delenv(ALLOW_CLOUD_ENV, raising=False)

    captured_connect: dict[str, Any] = {}
    ws_holder: list[_ScriptedFakeWs] = []

    def on_send(ws: _ScriptedFakeWs, msg: dict[str, Any]) -> None:
        if msg.get("type") == "session.update":
            ws.push({"type": "session.updated"})
        elif msg.get("type") == "input_audio_buffer.commit":
            ws.push(
                {
                    "type": "input_audio_buffer.committed",
                    "item_id": "item_tail",
                    "previous_item_id": "item_2",
                }
            )
            ws.push(
                {
                    "type": "conversation.item.input_audio_transcription.completed",
                    "item_id": "item_tail",
                    "transcript": "final tail segment",
                }
            )

    async def fake_connect(url: str, headers: dict[str, str], timeout: float) -> _ScriptedFakeWs:
        captured_connect["url"] = url
        captured_connect["headers"] = headers
        ws = _ScriptedFakeWs(on_send=on_send)
        ws_holder.append(ws)
        return ws

    cfg = load_voice_config()
    assert cfg.openai is not None
    engine = OpenAIRealtimeSTTEngine(cfg.openai, ws_connector=fake_connect)
    stream = engine.create_async_stream(
        STTStreamOptions(model="gpt-4o-transcribe", language="en", keyterms=("Omnigent", "Keel"))
    )
    await stream.start()
    ws = ws_holder[0]

    assert captured_connect["url"] == "wss://api.openai.com/v1/realtime?intent=transcription"
    assert captured_connect["headers"] == {"Authorization": f"Bearer {secret}"}
    session_update = ws.sent[0]
    assert session_update["type"] == "session.update"
    assert session_update["session"]["type"] == "transcription"
    assert session_update["session"]["audio"]["input"]["format"] == {
        "type": "audio/pcm",
        "rate": 24_000,
    }
    assert session_update["session"]["audio"]["input"]["transcription"] == {
        "model": "gpt-4o-transcribe",
        "language": "en",
        "prompt": "Omnigent, Keel",
    }

    # Feed 16 kHz PCM and verify resampled 24 kHz base64 chunk sent.
    await stream.feed_pcm16(_pcm_chunk([1000] * 160))
    append_msgs = [m for m in ws.sent if m.get("type") == "input_audio_buffer.append"]
    assert len(append_msgs) == 1
    decoded = base64.b64decode(append_msgs[0]["audio"])
    assert len(decoded) > 320  # 160 samples (320 B) upsampled to ~240 samples (~480 B)

    # Empty chunk is a safe no-op.
    await stream.feed_pcm16(b"")

    # Revisions, multiple finals, and duplicate item_id replay.
    ws.push(
        {
            "type": "conversation.item.input_audio_transcription.delta",
            "item_id": "item_1",
            "delta": "Deploy ",
        }
    )
    ws.push(
        {
            "type": "conversation.item.input_audio_transcription.delta",
            "item_id": "item_1",
            "delta": "Keel",
        }
    )
    ws.push({"type": "input_audio_buffer.speech_stopped", "item_id": "item_1", "audio_end_ms": 5})
    ws.push({"type": "input_audio_buffer.speech_stopped", "item_id": "item_2", "audio_end_ms": 10})
    ws.push(
        {"type": "input_audio_buffer.committed", "item_id": "item_2", "previous_item_id": "item_1"}
    )
    ws.push(
        {"type": "input_audio_buffer.committed", "item_id": "item_1", "previous_item_id": None}
    )
    ws.push(
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "item_2",
            "transcript": "Check status.",
        }
    )

    ws.push(
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "item_1",
            "transcript": "Deploy Keel.",
        }
    )
    # Duplicate completion for same item_id must be ignored.
    ws.push(
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "item_1",
            "transcript": "Deploy Keel.",
        }
    )
    events_iter = stream.events()
    received: list[DictationStreamEvent] = []
    for _ in range(4):
        received.append(await asyncio.wait_for(events_iter.__anext__(), timeout=2.0))

    assert [(e.kind, e.text) for e in received] == [
        ("partial", "Deploy"),
        ("partial", "Deploy Keel"),
        ("final", "Deploy Keel."),
        ("final", "Check status."),
    ]

    # Feed trailing audio and verify commit returns the tail text cleanly.
    await stream.feed_pcm16(_pcm_chunk([500] * 80))
    assert await stream.finish() == ""
    assert [event.text async for event in events_iter if event.kind == "final"] == [
        "final tail segment"
    ]
    pending_samples = sum(
        len(base64.b64decode(msg["audio"])) // 2
        for msg in ws.sent[2:]
        if msg["type"] == "input_audio_buffer.append"
    )
    assert pending_samples >= 2400
    assert ws.closed is True

    # Late frames after finish/close are ignored.
    ws.push(
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "item_late",
            "transcript": "must be ignored",
        }
    )
    assert await stream.finish() == ""


@pytest.mark.parametrize(
    (
        "turn_detection",
        "logging_default",
        "logging_override",
        "expected_logging",
    ),
    [
        ("manual", None, None, None),
        (None, True, None, "true"),
        ("manual", True, False, "false"),
    ],
)
async def test_elevenlabs_stt_contract_flow_revisions_and_delayed_commit(
    monkeypatch: pytest.MonkeyPatch,
    turn_detection: str | None,
    logging_default: bool | None,
    logging_override: bool | None,
    expected_logging: str | None,
) -> None:
    """ElevenLabs Scribe adapter sends xi-api-key, 16k PCM, replacement partials, commit."""
    secret = "el-test-secret-key-999"
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, secret)
    monkeypatch.delenv(ALLOW_CLOUD_ENV, raising=False)

    captured_connect: dict[str, Any] = {}
    ws_holder: list[_ScriptedFakeWs] = []

    def on_send(ws: _ScriptedFakeWs, msg: dict[str, Any]) -> None:
        if msg["message_type"] == "update_keyterms":
            assert msg["keyterms"] == ["Omnigent"]
            ws.push({"message_type": "keyterms_updated", "keyterm_count": 1})
        elif msg.get("commit") and not msg["audio_base_64"]:
            ws.push({"message_type": "committed_transcript", "text": "committed tail"})

    async def fake_connect(url: str, headers: dict[str, str], timeout: float) -> _ScriptedFakeWs:
        captured_connect["url"] = url
        captured_connect["headers"] = headers
        ws = _ScriptedFakeWs(on_send=on_send)
        ws.push(
            {
                "message_type": "session_started",
                "session_id": "s1",
                "config": {"enable_logging": expected_logging != "false"},
            }
        )
        ws_holder.append(ws)
        return ws

    provider = {} if logging_default is None else {"enable_logging": logging_default}
    cfg = load_voice_config({"voice": {"providers": {"elevenlabs": provider}}})
    assert cfg.elevenlabs is not None
    engine = ElevenLabsScribeSTTEngine(cfg.elevenlabs, ws_connector=fake_connect)
    stream = engine.create_async_stream(
        STTStreamOptions(
            model="scribe_v3_live",
            language="en-GB",
            keyterms=("Omnigent",),
            turn_detection=turn_detection,
            enable_logging=logging_override,
        )
    )
    await stream.start()
    ws = ws_holder[0]

    assert "model_id=scribe_v3_live" in captured_connect["url"]
    assert "audio_format=pcm_16000" in captured_connect["url"]
    assert "language_code=en" in captured_connect["url"]
    assert captured_connect["headers"] == {"xi-api-key": secret}

    query = parse_qs(urlsplit(captured_connect["url"]).query)
    assert query.get("keyterms") == (None if expected_logging == "false" else ["Omnigent"])
    assert query["commit_strategy"] == ["manual"]
    assert query.get("enable_logging") == (
        [expected_logging] if expected_logging is not None else None
    )
    await stream.feed_pcm16(bytes(20 * 16_000 * 2))
    await stream.feed_pcm16(_pcm_chunk([250] * 160))
    chunks = [msg for msg in ws.sent if msg["message_type"] == "input_audio_chunk"]
    assert len(chunks) == 2
    assert all(not msg["commit"] and "previous_text" not in msg for msg in chunks)
    await stream.feed_pcm16(_pcm_chunk([3, -2] * 2400))

    ws.push({"message_type": "partial_transcript", "text": "check the"})
    ws.push({"message_type": "partial_transcript", "text": "check the logs"})

    events_iter = stream.events()
    for expected in ("check the", "check the logs"):
        event = await asyncio.wait_for(anext(events_iter), timeout=2.0)
        assert (event.kind, event.text) == ("partial", expected)

    earlier = {
        "message_type": "committed_transcript",
        "text": "Earlier segment.",
    }
    await stream.feed_pcm16(bytes(10 * 16_000 * 2))
    ws.push(earlier)
    assert await asyncio.wait_for(anext(events_iter), timeout=2.0) == DictationStreamEvent(
        kind="final", text="Earlier segment."
    )
    assert await asyncio.wait_for(stream.finish(), timeout=2) == ""
    assert [event.text async for event in events_iter if event.kind == "final"] == [
        "committed tail"
    ]
    assert ws.closed is True


@pytest.mark.parametrize(
    ("provider", "vendor_error", "expected_code"),
    [
        (
            PROVIDER_OPENAI,
            {"type": "error", "error": {"code": "invalid_api_key", "message": "sk-secret"}},
            "auth_failed",
        ),
        (
            PROVIDER_OPENAI,
            {"type": "error", "error": {"code": "rate_limit_exceeded", "message": "too fast"}},
            "rate_limited",
        ),
        (
            PROVIDER_ELEVENLABS,
            {"message_type": "unaccepted_terms", "error": "private"},
            "unaccepted_terms",
        ),
        (
            PROVIDER_ELEVENLABS,
            {"message_type": "auth_error", "error": "bad xi-api-key"},
            "auth_failed",
        ),
        (
            PROVIDER_ELEVENLABS,
            {"message_type": "quota_exceeded", "error": "out of credits"},
            "rate_limited",
        ),
    ],
)
async def test_cloud_stt_handshake_error_classification_and_sanitization(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    vendor_error: dict[str, Any],
    expected_code: str,
) -> None:
    """Auth and rate-limit errors fail closed with sanitized messages (never leaking secrets)."""
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "sk-never-leak-this")
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "el-never-leak-this")
    monkeypatch.delenv(ALLOW_CLOUD_ENV, raising=False)

    async def fake_connect(url: str, headers: dict[str, str], timeout: float) -> _ScriptedFakeWs:
        ws = _ScriptedFakeWs()
        if provider == PROVIDER_OPENAI:
            ws.push({"type": "session.created"})
        ws.push(vendor_error)
        return ws

    cfg = load_voice_config()
    assert cfg.openai is not None and cfg.elevenlabs is not None
    engine = (
        OpenAIRealtimeSTTEngine(cfg.openai, ws_connector=fake_connect)
        if provider == PROVIDER_OPENAI
        else ElevenLabsScribeSTTEngine(cfg.elevenlabs, ws_connector=fake_connect)
    )
    stream = engine.create_async_stream()
    with pytest.raises(VoiceProviderError) as exc:
        await stream.start()
    assert exc.value.code == expected_code
    assert "sk-never-leak-this" not in exc.value.safe_message
    assert "el-never-leak-this" not in exc.value.safe_message
    assert "sk-secret" not in exc.value.safe_message


async def test_openai_default_session_and_failed_finalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "test-credential")
    monkeypatch.delenv(ALLOW_CLOUD_ENV, raising=False)

    def on_send(ws: _ScriptedFakeWs, msg: dict[str, Any]) -> None:
        if msg["type"] == "session.update":
            audio = msg["session"]["audio"]["input"]
            assert audio["turn_detection"] is None
            assert audio["transcription"] == {
                "model": "gpt-live-transcribe",
                "languages": ["en"],
                "keywords": ["Example"],
            }
            ws.push({"type": "session.updated"})
        if msg["type"] == "input_audio_buffer.commit":
            ws.push(
                {
                    "type": "input_audio_buffer.committed",
                    "item_id": "first",
                    "previous_item_id": None,
                }
            )
            ws.push(
                {
                    "type": "input_audio_buffer.committed",
                    "item_id": "second",
                    "previous_item_id": "first",
                }
            )
            ws.push(
                {
                    "type": "conversation.item.input_audio_transcription.completed",
                    "item_id": "first",
                    "transcript": "Finished sentence.",
                }
            )
            ws.push(
                {
                    "type": "conversation.item.input_audio_transcription.failed",
                    "item_id": "second",
                    "error": {"code": "invalid_request_error"},
                }
            )

    ws = _ScriptedFakeWs(on_send=on_send)

    async def connect(url: str, headers: dict[str, str], timeout: float) -> _ScriptedFakeWs:
        return ws

    cfg = load_voice_config()
    assert cfg.openai is not None
    engine = OpenAIRealtimeSTTEngine(cfg.openai, ws_connector=connect)
    stream = engine.create_async_stream(STTStreamOptions(language="en-GB", keyterms=("Example",)))
    await stream.start()
    await stream.feed_pcm16(bytes(3200))
    ws.push(
        {
            "type": "conversation.item.input_audio_transcription.delta",
            "item_id": "first",
            "delta": "unfinished",
        }
    )
    event = await asyncio.wait_for(anext(stream.events()), timeout=2.0)
    assert event.text == "unfinished"
    with pytest.raises(VoiceProviderError) as error:
        await stream.finish()
    assert error.value.code == "provider_error"
    assert [event.text async for event in stream.events()] == ["Finished sentence."]
    assert ws.closed


async def test_elevenlabs_keyterms_limit_precedes_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "test-credential")
    cfg = load_voice_config()
    assert cfg.elevenlabs is not None

    async def connect(url: str, headers: dict[str, str], timeout: float) -> _ScriptedFakeWs:
        raise AssertionError("Rejected vocabulary must stay on the server")

    engine = ElevenLabsScribeSTTEngine(cfg.elevenlabs, ws_connector=connect)
    stream = engine.create_async_stream(
        STTStreamOptions(keyterms=tuple("a" * 62 + str(index) for index in range(20)))
    )
    with pytest.raises(VoiceProviderError) as error:
        await stream.start()
    assert error.value.code == "invalid_keyterms"


@pytest.mark.parametrize("value", ["false", "invalid", False])
def test_cloud_policy_fails_closed(value: object) -> None:
    assert not load_voice_config({"voice": {"allow_cloud": value}}).allow_cloud
    assert not load_voice_config({"voice": {"enabled": value}}).enabled
    cfg = load_voice_config({"voice": {"providers": {"openai": {"enabled": value}}}})
    assert cfg.openai and not cfg.openai.enabled


async def test_elevenlabs_retention_warning_stops_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "test-credential")
    ws = _ScriptedFakeWs()

    async def connect(url: str, headers: dict[str, str], timeout: float) -> _ScriptedFakeWs:
        ws.push({"message_type": "session_started", "config": {"enable_logging": False}})
        return ws

    cfg = load_voice_config()
    assert cfg.elevenlabs is not None
    engine = ElevenLabsScribeSTTEngine(cfg.elevenlabs, ws_connector=connect)
    stream = engine.create_async_stream(STTStreamOptions(enable_logging=False))
    await stream.start()
    ws.push(
        {
            "message_type": "warning",
            "warning": (
                "Zero retention mode was requested (enable_logging=false) but was not applied. "
                "This session is still being logged."
            ),
        }
    )
    event = await asyncio.wait_for(anext(stream.events()), timeout=2.0)
    assert event.error_code == "retention_unavailable"
    with pytest.raises(VoiceProviderError, match="logging"):
        await stream.feed_pcm16(bytes(3200))
    assert not ws.sent
    await stream.close()


@pytest.mark.parametrize("config", [{}, {"enable_logging": True}, {"enable_logging": None}])
async def test_retention_must_be_confirmed_before_sending_audio(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, object]
) -> None:
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "test-credential")
    ws = _ScriptedFakeWs()
    ws.push({"message_type": "session_started", "config": config})

    async def connect(url: str, *args: object) -> _ScriptedFakeWs:
        assert "PrivateHint" not in url
        return ws

    provider_config = load_voice_config().elevenlabs
    assert provider_config is not None
    engine = ElevenLabsScribeSTTEngine(provider_config, ws_connector=connect)
    stream = engine.create_async_stream(
        STTStreamOptions(enable_logging=False, keyterms=("PrivateHint",))
    )
    with pytest.raises(VoiceProviderError, match="logging"):
        await stream.start()
    assert ws.closed and not ws.sent


async def test_scribe_waits_for_every_requested_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "test-credential")
    stop_commit = asyncio.Event()

    def on_send(ws: _ScriptedFakeWs, message: dict[str, Any]) -> None:
        if message["commit"] and not message["audio_base_64"]:
            stop_commit.set()

    ws = _ScriptedFakeWs(on_send=on_send)
    ws.push({"message_type": "session_started"})

    async def connect(*args: object) -> _ScriptedFakeWs:
        return ws

    provider = load_voice_config().elevenlabs
    assert provider is not None
    stream = ElevenLabsScribeSTTEngine(provider, ws_connector=connect).create_async_stream(
        STTStreamOptions(turn_detection="manual")
    )
    await stream.start()
    audio = bytes(60 * 16_000 * 2) + _pcm_chunk([123] * 1_600)
    await stream.feed_pcm16(audio)
    finish = asyncio.create_task(stream.finish())
    await asyncio.wait_for(stop_commit.wait(), timeout=2)
    ws.push({"message_type": "committed_transcript", "text": ""})
    ws.push({"message_type": "committed_transcript", "text": "Earlier words."})
    events = stream.events()
    assert (await asyncio.wait_for(anext(events), timeout=2)).text == "Earlier words."
    assert not finish.done()
    ws.push({"message_type": "committed_transcript", "text": "Final words."})
    assert await asyncio.wait_for(finish, timeout=2) == ""
    assert [event.text async for event in events] == ["Final words."]
    assert b"".join(base64.b64decode(msg["audio_base_64"]) for msg in ws.sent) == audio


@pytest.mark.parametrize("failure", ["timeout", "queue_overflow"])
async def test_delayed_scribe_final_does_not_confirm_later_audio(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "test-credential")

    def on_send(ws: _ScriptedFakeWs, msg: dict[str, Any]) -> None:
        if msg["commit"] and not msg["audio_base_64"]:
            ws.push({"message_type": "committed_transcript", "text": "First."})
            if failure != "timeout":
                ws.push({"message_type": failure, "error": "private transcript"})

    ws = _ScriptedFakeWs(on_send=on_send)
    ws.push({"message_type": "session_started"})

    async def connect(*args: object) -> _ScriptedFakeWs:
        return ws

    config = load_voice_config().elevenlabs
    assert config is not None
    engine = ElevenLabsScribeSTTEngine(config, ws_connector=connect)
    stream = engine.create_async_stream()
    stream._stop_timeout_s = 0.05
    await stream.start()
    await stream.feed_pcm16(bytes(30 * 16_000 * 2))
    await stream.feed_pcm16(_pcm_chunk([250] * 16000))
    with pytest.raises(VoiceProviderError) as raised:
        await stream.finish()
    assert raised.value.code == failure
    assert "private transcript" not in str(raised.value)
    assert [event.text async for event in stream.events()] == ["First."]


@pytest.mark.parametrize("role", ["transcription", "synthesis"])
@pytest.mark.parametrize("logging_scope", ["profile", "role"])
def test_profiles_cannot_require_zero_retention_for_openai(role: str, logging_scope: str) -> None:
    policy = {"enable_logging": False}
    profile = {
        "transcription": {"provider": "elevenlabs"},
        "synthesis": {"provider": "elevenlabs"},
        role: {"provider": "openai", **(policy if logging_scope == "role" else {})},
        **(policy if logging_scope == "profile" else {}),
    }
    cfg = load_voice_config({"voice": {"profiles": {"mixed": profile}}})
    assert "mixed" not in cfg.profiles


@pytest.mark.parametrize(
    ("provider", "mode"),
    [("openai", "semantic_vad"), ("elevenlabs", "semantic_vad"), ("elevenlabs", "server_vad")],
)
def test_unsupported_turn_detection_excludes_profile(provider: str, mode: str) -> None:
    role = {"provider": provider, "turn_detection": mode}
    cfg = load_voice_config({"voice": {"profiles": {"unsupported": {"transcription": role}}}})
    assert "unsupported" not in cfg.profiles


def test_explicit_openai_vad_requires_a_compatible_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "test-api-key")
    config = load_voice_config(
        {
            "voice": {
                "profiles": {
                    "invalid": {
                        "transcription": {"provider": "openai", "turn_detection": "server_vad"}
                    },
                    "default": {"transcription": {"provider": "openai"}},
                    "vad": {
                        "transcription": {
                            "provider": "openai",
                            "turn_detection": "server_vad",
                            "model": "gpt-4o-transcribe",
                        }
                    },
                }
            }
        }
    )
    assert "invalid" not in config.profiles
    assert config.profiles["default"].transcription.turn_detection == "manual"
    assert config.profiles["vad"].transcription.turn_detection == "server_vad"
    assert config.openai
    with pytest.raises(VoiceProviderError, match="manual commits"):
        OpenAIRealtimeSTTEngine(config.openai).create_async_stream(
            STTStreamOptions(turn_detection="server_vad")
        )


def test_custom_is_reserved_for_individual_voice_settings() -> None:
    cfg = load_voice_config(
        {
            "voice": {
                "profiles": {"custom": {"synthesis": {"provider": "openai"}}},
                "default_profile": "custom",
            }
        }
    )
    assert "custom" not in cfg.profiles
    assert cfg.default_profile == "local"


async def test_voice_websocket_keeps_handshake_and_payloads_out_of_debug_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    import websockets

    from omnigent.inner.egress.ca import ensure_ca
    from omnigent.inner.egress.certs import HostCertCache

    ca, key = ensure_ca(cache_dir=tmp_path)
    tls = HostCertCache(ca, key).get_ssl_context("localhost")
    monkeypatch.setattr(voice.certifi, "where", lambda: str(ca))
    monkeypatch.setenv("no_proxy", "localhost")
    caplog.set_level(logging.DEBUG)

    async def echo(socket: Any) -> None:
        await socket.send(await socket.recv())

    async with websockets.serve(
        echo,
        "127.0.0.1",
        0,
        ssl=tls,
        logger=logging.Logger("test-peer", logging.WARNING),  # noqa: LOG001 - isolate peer logging
    ) as peer:
        port = peer.sockets[0].getsockname()[1]
        ws = await default_ws_connect(
            f"wss://localhost:{port}/?hint=private-hint", {"xi-api-key": "private-credential"}, 3
        )
        try:
            await ws.send("private dictated words")
            assert await ws.recv() == "private dictated words"
        finally:
            await ws.close()
    for private in ("private-hint", "private-credential", "private dictated words"):
        assert private not in caplog.text


async def test_stt_adapter_resilience_future_models_pinning_and_tolerant_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """STT adapters pass novel future models through unpinned and tolerate unknown events."""
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "test-openai-key")
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "test-el-key")

    cfg = load_voice_config()
    assert cfg.openai is not None and cfg.elevenlabs is not None

    # OpenAI STT accepts novel future model in unpinned mode & ignores unknown events/missing keys.
    ws = _ScriptedFakeWs()
    ws.push({"type": "session.created", "extra": "ignored"})
    ws.push({"type": "session.updated", "extra": "ignored"})
    ws.push({"type": "future.upstream.event", "payload": {"k": "v"}})
    ws.push({"type": "input_audio_buffer.speech_stopped"})  # missing item_id / audio_end_ms
    ws.push({"type": "input_audio_buffer.committed"})  # missing item_id

    async def connect(*args: object) -> _ScriptedFakeWs:
        return ws

    stream = OpenAIRealtimeSTTEngine(cfg.openai, ws_connector=connect).create_async_stream(
        STTStreamOptions(model="gpt-transcribe-2099")
    )
    await stream.start()
    await stream.close()
    assert (
        ws.sent[0]["session"]["audio"]["input"]["transcription"]["model"] == "gpt-transcribe-2099"
    )

    # ElevenLabs STT accepts novel future model in unpinned mode.
    el_urls: list[str] = []
    el_ws = _ScriptedFakeWs()
    el_ws.push({"message_type": "session_started", "future_key": 123})
    el_ws.push({"message_type": "future_server_metric"})

    async def connect_el(url: str, *args: object) -> _ScriptedFakeWs:
        el_urls.append(url)
        return el_ws

    el_stream = ElevenLabsScribeSTTEngine(
        cfg.elevenlabs, ws_connector=connect_el
    ).create_async_stream(STTStreamOptions(model="scribe_v9_future"))
    await el_stream.start()
    await el_stream.close()
    assert "model_id=scribe_v9_future" in el_urls[0]

    # Admin-pinned stt_models enforces closed allowlist.
    pinned_cfg = load_voice_config(
        {"voice": {"providers": {"openai": {"stt_models": ["gpt-4o-transcribe"]}}}}
    )
    assert pinned_cfg.openai is not None
    with pytest.raises(VoiceProviderError) as pinned_err:
        OpenAIRealtimeSTTEngine(pinned_cfg.openai).create_async_stream(
            STTStreamOptions(model="gpt-transcribe-2099")
        )
    assert pinned_err.value.code == "model_unavailable"


@pytest.mark.parametrize("provider", [PROVIDER_OPENAI, PROVIDER_ELEVENLABS])
@pytest.mark.parametrize("failure_mode", ["recv_timeout", "send_timeout"])
async def test_stt_handshake_timeouts_raise_voice_provider_error(
    monkeypatch: pytest.MonkeyPatch, provider: str, failure_mode: str
) -> None:
    """STT handshake recv/send timeouts convert to VoiceProviderError and close WS."""
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "test-openai-key")
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "test-el-key")

    class _HangingWs(_ScriptedFakeWs):
        async def send(self, data: str) -> None:
            if failure_mode == "send_timeout":
                await asyncio.sleep(5.0)
            await super().send(data)

    ws = _HangingWs()
    if provider == PROVIDER_ELEVENLABS and failure_mode == "send_timeout":
        ws.push({"message_type": "session_started", "config": {"enable_logging": False}})

    async def connect(*args: object) -> _HangingWs:
        return ws

    cfg = load_voice_config()
    assert cfg.openai is not None and cfg.elevenlabs is not None
    if provider == PROVIDER_OPENAI:
        stream = OpenAIRealtimeSTTEngine(cfg.openai, ws_connector=connect).create_async_stream()
    else:
        stream = ElevenLabsScribeSTTEngine(
            cfg.elevenlabs, ws_connector=connect
        ).create_async_stream(STTStreamOptions(enable_logging=False, keyterms=("Omnigent",)))
    stream._connect_timeout_s = 0.05

    with pytest.raises(VoiceProviderError) as exc:
        await stream.start()
    assert exc.value.code == "timeout"
    assert ws.closed


async def test_elevenlabs_handshake_connection_closed_converts_to_voice_provider_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ElevenLabs handshake ConnectionClosed maps to VoiceProviderError instead of escaping raw."""
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close

    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "test-el-key")
    ws = _ScriptedFakeWs()
    ws.push_error(ConnectionClosedError(Close(3000, "unauthorized"), None))

    async def connect(*args: object) -> _ScriptedFakeWs:
        return ws

    cfg = load_voice_config().elevenlabs
    assert cfg is not None
    stream = ElevenLabsScribeSTTEngine(cfg, ws_connector=connect).create_async_stream()
    with pytest.raises(VoiceProviderError) as exc:
        await stream.start()
    assert exc.value.code == "auth_failed"
    assert ws.closed


async def test_openai_stt_empty_and_duplicate_previous_item_id_and_bounded_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty/duplicate previous_item_id never stalls; deltas and VAD state stay bounded."""
    from omnigent.server.voice_stt import MAX_DEDUP_SEGMENTS, MAX_ITEM_DELTA_CHARS

    monkeypatch.setenv(OPENAI_API_KEY_ENV, "test-openai-key")
    ws = _ScriptedFakeWs(
        on_send=lambda sock, msg: (
            sock.push({"type": "session.updated"}) if msg.get("type") == "session.update" else None
        )
    )

    async def connect(*args: object) -> _ScriptedFakeWs:
        return ws

    cfg = load_voice_config().openai
    assert cfg is not None
    stream = OpenAIRealtimeSTTEngine(cfg, ws_connector=connect).create_async_stream(
        STTStreamOptions(model="gpt-4o-transcribe")
    )
    await stream.start()

    # Empty string previous_item_id normalizes to None; duplicate previous_item_id chains cleanly.
    ws.push({"type": "input_audio_buffer.committed", "item_id": "a", "previous_item_id": ""})
    ws.push({"type": "input_audio_buffer.committed", "item_id": "b", "previous_item_id": ""})
    ws.push(
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "b",
            "transcript": "Second.",
        }
    )
    ws.push(
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "a",
            "transcript": "First.",
        }
    )
    events = stream.events()
    first = await asyncio.wait_for(anext(events), timeout=2.0)
    second = await asyncio.wait_for(anext(events), timeout=2.0)
    assert [(first.kind, first.text), (second.kind, second.text)] == [
        ("final", "First."),
        ("final", "Second."),
    ]

    # Per-item delta chars and key count stay bounded.
    stream._handle_vendor_event(
        {
            "type": "conversation.item.input_audio_transcription.delta",
            "item_id": "huge",
            "delta": "x" * (MAX_ITEM_DELTA_CHARS + 500),
        }
    )
    assert stream._item_delta_chars["huge"] == MAX_ITEM_DELTA_CHARS
    for idx in range(MAX_DEDUP_SEGMENTS + 10):
        stream._handle_vendor_event(
            {
                "type": "conversation.item.input_audio_transcription.delta",
                "item_id": f"item-{idx}",
                "delta": "a",
            }
        )
    assert len(stream._item_deltas) <= MAX_DEDUP_SEGMENTS

    # _vad_items overflow emits transcript_overflow error.
    for idx in range(MAX_DEDUP_SEGMENTS + 2):
        stream._handle_vendor_event(
            {"type": "input_audio_buffer.speech_stopped", "item_id": f"vad-{idx}"}
        )
    assert stream._error is not None and stream._error.code == "transcript_overflow"
    await stream.close()


async def test_openai_dated_live_transcribe_snapshot_uses_manual_mode_and_wire_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dated snapshots like gpt-live-transcribe-2026-06 match prefix capability checks."""
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "test-openai-key")
    cfg = load_voice_config().openai
    assert cfg is not None

    with pytest.raises(VoiceProviderError, match="manual commits"):
        OpenAIRealtimeSTTEngine(cfg).create_async_stream(
            STTStreamOptions(model="gpt-live-transcribe-2026-06", turn_detection="server_vad")
        )

    ws = _ScriptedFakeWs(
        on_send=lambda sock, msg: (
            sock.push({"type": "session.updated"}) if msg.get("type") == "session.update" else None
        )
    )

    async def connect(*args: object) -> _ScriptedFakeWs:
        return ws

    stream = OpenAIRealtimeSTTEngine(cfg, ws_connector=connect).create_async_stream(
        STTStreamOptions(
            model="gpt-live-transcribe-2026-06", language="en", keyterms=("Omnigent",)
        )
    )
    await stream.start()
    await stream.close()
    audio_in = ws.sent[0]["session"]["audio"]["input"]
    assert audio_in["turn_detection"] is None
    assert audio_in["transcription"] == {
        "model": "gpt-live-transcribe-2026-06",
        "languages": ["en"],
        "keywords": ["Omnigent"],
    }


def test_invalid_voice_model_ids_are_dropped_with_warnings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """normalize_voice_settings and load_voice_config reject path-traversal model IDs and warn."""
    normalized = voice.normalize_voice_settings(
        {"stt_model": "../bad", "tts_model": "bad..model", "tts_voice": "bad/voice"}
    )
    assert normalized["stt_model"] is None
    assert normalized["tts_model"] is None
    assert normalized["tts_voice"] is None

    caplog.set_level(logging.WARNING, logger="omnigent.server.voice")
    cfg = load_voice_config(
        {
            "voice": {
                "default_profile": "missing",
                "providers": {
                    "openai": {"stt_models": ["../bad", "gpt-4o-transcribe"]},
                },
                "profiles": {
                    "bad_profile": {"transcription": {"provider": "openai", "model": "../evil"}},
                },
            }
        }
    )
    assert cfg.openai is not None
    assert cfg.openai.stt_models == ("gpt-4o-transcribe",)
    assert "bad_profile" not in cfg.profiles
    assert cfg.default_profile == "local"
    assert any("ignoring invalid voice model id" in rec.message for rec in caplog.records)
    assert any("ignoring invalid voice profile" in rec.message for rec in caplog.records)
    assert any("ignoring unknown voice.default_profile" in rec.message for rec in caplog.records)
