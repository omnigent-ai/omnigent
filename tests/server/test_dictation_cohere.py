"""Unit and route tests for the Cohere Transcribe 2 Nano dictation engine.

All tests except the last are hermetic and require no ONNX model weights
or ``onnxruntime`` installation. The final test exercises the real
``CohereDictationEngine`` end-to-end when ``onnxruntime`` and model files
are present on disk.
"""

from __future__ import annotations

import concurrent.futures
import json
import threading
import time
import wave
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.server import dictation, dictation_cohere
from omnigent.server.routes.dictation import create_dictation_router


@pytest.fixture(autouse=True)
def _clean_cohere_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate tests from ambient dictation environment variables."""
    for env_var in (
        dictation.ENGINE_ENV,
        dictation.MODEL_DIR_ENV,
        dictation.MAX_STREAMS_ENV,
        dictation_cohere.COHERE_LANGUAGE_ENV,
        dictation_cohere.COHERE_TRANSCRIPT_MODE_ENV,
        dictation_cohere.COHERE_PROVIDERS_ENV,
        dictation_cohere.COHERE_THREADS_ENV,
        dictation_cohere.COHERE_WORKERS_ENV,
    ):
        monkeypatch.delenv(env_var, raising=False)


def _touch_cohere_files(model_dir: Path, *, int8: bool = True) -> None:
    suffix = ".int8.onnx" if int8 else ".onnx"
    (model_dir / f"cohere-encoder{suffix}").touch()
    (model_dir / f"cohere-decoder{suffix}").touch()
    (model_dir / "tokens.txt").touch()


def _pcm16_tone(duration_s: float, *, amplitude: float = 0.25) -> bytes:
    num_samples = int(dictation.SAMPLE_RATE * duration_s)
    t = np.arange(num_samples, dtype=np.float32) / dictation.SAMPLE_RATE
    wave_f32 = amplitude * np.sin(2.0 * np.pi * 440.0 * t)
    return (wave_f32 * 32767.0).astype(np.int16).tobytes()


def _pcm16_silence(duration_s: float) -> bytes:
    return b"\x00" * (int(dictation.SAMPLE_RATE * duration_s) * 2)


def test_availability_missing_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing onnxruntime reports extra_not_installed."""
    monkeypatch.setenv(dictation.ENGINE_ENV, dictation.ENGINE_COHERE)
    monkeypatch.setattr(dictation_cohere.importlib.util, "find_spec", lambda name: None)
    assert dictation.engine_availability() == (False, dictation.REASON_EXTRA_NOT_INSTALLED)


def test_availability_missing_models(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Installed runtime with empty model dir reports models_missing."""
    monkeypatch.setenv(dictation.ENGINE_ENV, dictation.ENGINE_COHERE)
    monkeypatch.setenv(dictation.MODEL_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(dictation_cohere.importlib.util, "find_spec", lambda name: object())
    assert dictation.engine_availability() == (False, dictation.REASON_MODELS_MISSING)


def test_availability_ready_and_prefers_int8(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Populated model dir reports available and prefers int8 over fp32."""
    _touch_cohere_files(tmp_path, int8=False)
    _touch_cohere_files(tmp_path, int8=True)
    monkeypatch.setenv(dictation.ENGINE_ENV, dictation.ENGINE_COHERE)
    monkeypatch.setenv(dictation.MODEL_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(dictation_cohere.importlib.util, "find_spec", lambda name: object())

    assert dictation.engine_availability() == (True, None)
    files = dictation_cohere.cohere_model_files(tmp_path)
    assert files is not None
    assert files["encoder"].name == "cohere-encoder.int8.onnx"
    assert files["decoder"].name == "cohere-decoder.int8.onnx"


def test_select_execution_providers_adapts_to_platform() -> None:
    """Best accelerator is preferred with CPUExecutionProvider fallback."""
    assert dictation_cohere.select_execution_providers(
        ["CoreMLExecutionProvider", "CPUExecutionProvider"]
    ) == ["CoreMLExecutionProvider", "CPUExecutionProvider"]

    assert dictation_cohere.select_execution_providers(
        ["CUDAExecutionProvider", "CPUExecutionProvider"]
    ) == ["CUDAExecutionProvider", "CPUExecutionProvider"]

    assert dictation_cohere.select_execution_providers(
        ["DmlExecutionProvider", "CPUExecutionProvider"]
    ) == ["DmlExecutionProvider", "CPUExecutionProvider"]

    assert dictation_cohere.select_execution_providers(["CPUExecutionProvider"]) == [
        "CPUExecutionProvider"
    ]

    assert dictation_cohere.select_execution_providers(
        ["CUDAExecutionProvider", "CPUExecutionProvider"], override="cpu"
    ) == ["CPUExecutionProvider"]


def test_resolve_worker_topology_adapts_to_cores_and_accelerator() -> None:
    """CPU hosts partition cores across workers; accelerators keep 1 worker."""
    cpu_4 = dictation_cohere.resolve_worker_topology(cpu_count=4, stream_cap=2)
    assert cpu_4 == dictation_cohere.WorkerTopology(workers=2, intra_op_threads=2)

    cpu_16 = dictation_cohere.resolve_worker_topology(cpu_count=16, stream_cap=4)
    assert cpu_16 == dictation_cohere.WorkerTopology(workers=4, intra_op_threads=4)

    gpu_8 = dictation_cohere.resolve_worker_topology(
        cpu_count=8, stream_cap=4, has_accelerator=True
    )
    assert gpu_8 == dictation_cohere.WorkerTopology(workers=1, intra_op_threads=8)

    override = dictation_cohere.resolve_worker_topology(
        cpu_count=8, stream_cap=2, workers_override="3", threads_override="2"
    )
    assert override == dictation_cohere.WorkerTopology(workers=3, intra_op_threads=2)


def test_compute_nemo_mel_shape_and_validation() -> None:
    """NeMo mel extractor produces finite (1, 128, T) float32 features."""
    samples = np.random.default_rng(0).standard_normal(dictation.SAMPLE_RATE).astype(np.float32)
    mel = dictation_cohere.compute_nemo_mel(samples)
    assert mel.dtype == np.float32
    assert mel.shape[0] == 1
    assert mel.shape[1] == 128
    assert mel.shape[2] == 101
    assert np.all(np.isfinite(mel))

    with pytest.raises(ValueError, match="at least two"):
        dictation_cohere.compute_nemo_mel(np.zeros(10, dtype=np.float32))


def test_prompt_building_and_token_decoding(tmp_path: Path) -> None:
    """Prompt builder maps auto -> <|unklang|> and decoder handles UTF-8 bytes."""
    tokens_file = tmp_path / "tokens.txt"
    tokens_file.write_text(
        "\n".join(
            [
                "<|endoftext|> 3",
                "<|startoftranscript|> 4",
                "<|pnc|> 5",
                "<|startofcontext|> 7",
                "<|en|> 62",
                "<|unklang|> 63",
                "<|verbatim|> 221",
                "<|clean|> 222",
                "\u2581 10",
                "\u2581Hello 11",
                "<0x2C> 12",
                "\u2581world 13",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    symbols, id_to_token = dictation_cohere.load_tokens(tokens_file)
    assert dictation_cohere.build_prompt_ids(
        symbols, language="en", transcript_mode="verbatim"
    ) == [
        10,
        7,
        4,
        5,
        221,
        62,
    ]
    assert dictation_cohere.build_prompt_ids(
        symbols, language="auto", transcript_mode="clean"
    ) == [
        10,
        7,
        4,
        5,
        222,
        63,
    ]
    with pytest.raises(ValueError, match="unsupported Cohere language"):
        dictation_cohere.build_prompt_ids(symbols, language="xx")
    with pytest.raises(ValueError, match="unsupported Cohere transcript mode"):
        dictation_cohere.build_prompt_ids(symbols, transcript_mode="invalid")

    decoded = dictation_cohere.decode_token_ids([4, 11, 12, 13, 3], id_to_token)
    assert decoded == "Hello, world"


class _StubWorker:
    """Deterministic worker double for stream and concurrency tests."""

    def __init__(self, reply: str = "Hello world.", delay_s: float = 0.0) -> None:
        self._reply = reply
        self._delay_s = delay_s
        self.calls = 0

    def transcribe_samples(self, samples: Any) -> str:
        del samples
        self.calls += 1
        if self._delay_s:
            time.sleep(self._delay_s)
        return self._reply


def test_stream_vad_endpointing_and_finish() -> None:
    """Leading silence is ignored, trailing pause finalizes, finish flushes tail."""
    worker = _StubWorker(reply="Test transcript.")
    engine = dictation_cohere.CohereDictationEngine(Path("."), workers=[worker])
    stream = engine.create_stream()

    # Leading silence produces no decode call.
    update = stream.feed_pcm16(_pcm16_silence(0.5))
    assert update == dictation.DictationUpdate(partial="", finalized=None)
    assert worker.calls == 0

    # Speech followed by a pause triggers endpoint finalization.
    stream.feed_pcm16(_pcm16_tone(0.4))
    update = stream.feed_pcm16(_pcm16_silence(1.3))
    assert update == dictation.DictationUpdate(partial="", finalized="Test transcript.")
    assert worker.calls == 1

    # Another speech burst flushed via finish().
    stream.feed_pcm16(_pcm16_tone(0.4))
    assert stream.finish() == "Test transcript."
    assert worker.calls == 2

    # close() is idempotent and suppresses further output.
    stream.close()
    stream.close()
    assert stream.finish() == ""


def test_multi_worker_pool_runs_concurrently() -> None:
    """Two workers execute two concurrent transcriptions in parallel, not serially."""
    barrier = threading.Barrier(2, timeout=2.0)

    class _BarrierWorker:
        def transcribe_samples(self, samples: Any) -> str:
            del samples
            barrier.wait()
            return "parallel ok"

    engine = dictation_cohere.CohereDictationEngine(
        Path("."), workers=[_BarrierWorker(), _BarrierWorker()]
    )
    clips = [np.zeros(400, dtype=np.float32), np.zeros(400, dtype=np.float32)]
    results = engine.transcribe_batch(clips)
    assert results == ["parallel ok", "parallel ok"]

    # Also verify concurrent stream calls don't serialize behind a single lock.
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        futs = [executor.submit(engine.transcribe_samples, clip) for clip in clips]
        assert [fut.result(timeout=2.0) for fut in futs] == ["parallel ok", "parallel ok"]


def test_cohere_engine_over_dictation_websocket_route() -> None:
    """CohereDictationEngine works end-to-end through WS /v1/dictation/stream."""
    worker = _StubWorker(reply="Dictated via Cohere.")
    engine = dictation_cohere.CohereDictationEngine(Path("."), workers=[worker])

    app = FastAPI()
    app.include_router(create_dictation_router(engine_provider=lambda: engine), prefix="/v1")

    with TestClient(app) as tc, tc.websocket_connect("/v1/dictation/stream") as ws:
        assert json.loads(ws.receive_text()) == {"type": "ready"}
        ws.send_bytes(_pcm16_tone(0.4))
        ws.send_bytes(_pcm16_silence(1.3))
        assert json.loads(ws.receive_text()) == {"type": "final", "text": "Dictated via Cohere."}
        ws.send_text(json.dumps({"type": "stop"}))
        assert json.loads(ws.receive_text()) == {"type": "stopped", "text": ""}


def test_cohere_engine_transcribes_real_wav_if_installed() -> None:
    """Real-model smoke test; skips cleanly on CI when weights are absent."""
    pytest.importorskip("onnxruntime")
    model_dir = dictation_cohere.cohere_model_dir()
    if dictation_cohere.cohere_model_files(model_dir) is None:
        pytest.skip(f"no Cohere Transcribe 2 Nano model in {model_dir}")
    wavs = sorted((model_dir / "test_wavs").glob("en_us-*.wav"))
    if not wavs:
        pytest.skip("model dir has no English test wav")

    engine = dictation_cohere.CohereDictationEngine(model_dir, language="en")
    stream = engine.create_stream()
    with wave.open(str(wavs[0]), "rb") as wav:
        assert wav.getframerate() == dictation.SAMPLE_RATE
        pcm = wav.readframes(wav.getnframes())

    texts: list[str] = []
    chunk = dictation.SAMPLE_RATE * 2 // 10
    for idx in range(0, len(pcm), chunk):
        update = stream.feed_pcm16(pcm[idx : idx + chunk])
        if update.finalized:
            texts.append(update.finalized)
    tail = stream.finish()
    if tail:
        texts.append(tail)
    transcript = " ".join(texts)
    assert len(transcript.split()) >= 5, transcript
