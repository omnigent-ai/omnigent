"""Unit tests for the adaptive local dictation engine and speech segmenter."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from omnigent.server import dictation, dictation_local, dictation_segmenter


@pytest.fixture(autouse=True)
def _clean_local_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate tests from ambient dictation environment variables."""
    monkeypatch.delenv(dictation.ENGINE_ENV, raising=False)
    monkeypatch.delenv(dictation.MODEL_DIR_ENV, raising=False)


def test_detect_model_spec_all_supported_families(tmp_path: Path) -> None:
    """Auto-detection recognizes all six supported local ASR model families."""
    cohere_dir = tmp_path / "cohere"
    cohere_dir.mkdir()
    for name in ("cohere-encoder.int8.onnx", "cohere-decoder.int8.onnx", "tokens.txt"):
        (cohere_dir / name).touch()
    spec = dictation_local.detect_model_spec(cohere_dir)
    assert spec is not None and spec.family == "cohere_onnx"

    transducer_dir = tmp_path / "nemotron"
    transducer_dir.mkdir()
    for name in ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt"):
        (transducer_dir / name).touch()
    spec = dictation_local.detect_model_spec(transducer_dir)
    assert spec is not None and spec.family == "sherpa_online_transducer"

    whisper_dir = tmp_path / "whisper-tiny"
    whisper_dir.mkdir()
    for name in ("tiny-encoder.int8.onnx", "tiny-decoder.int8.onnx", "tiny-tokens.txt"):
        (whisper_dir / name).touch()
    spec = dictation_local.detect_model_spec(whisper_dir)
    assert spec is not None and spec.family == "sherpa_whisper"

    moonshine_dir = tmp_path / "moonshine"
    moonshine_dir.mkdir()
    for name in (
        "preprocess.onnx",
        "encode.int8.onnx",
        "uncached_decode.int8.onnx",
        "cached_decode.int8.onnx",
        "tokens.txt",
    ):
        (moonshine_dir / name).touch()
    spec = dictation_local.detect_model_spec(moonshine_dir)
    assert spec is not None and spec.family == "sherpa_moonshine"

    sense_dir = tmp_path / "sherpa-onnx-sense-voice-int8"
    sense_dir.mkdir()
    for name in ("model.int8.onnx", "tokens.txt"):
        (sense_dir / name).touch()
    spec = dictation_local.detect_model_spec(sense_dir)
    assert spec is not None and spec.family == "sherpa_sense_voice"

    para_dir = tmp_path / "paraformer-zh"
    para_dir.mkdir()
    for name in ("model.int8.onnx", "tokens.txt"):
        (para_dir / name).touch()
    spec = dictation_local.detect_model_spec(para_dir)
    assert spec is not None and spec.family == "sherpa_paraformer"

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert dictation_local.detect_model_spec(empty_dir) is None


def test_local_availability_via_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """OMNIGENT_DICTATION_ENGINE=local probes detected model family runtime."""
    for name in ("cohere-encoder.int8.onnx", "cohere-decoder.int8.onnx", "tokens.txt"):
        (tmp_path / name).touch()
    monkeypatch.setenv(dictation.ENGINE_ENV, dictation.ENGINE_LOCAL)
    monkeypatch.setenv(dictation.MODEL_DIR_ENV, str(tmp_path))

    monkeypatch.setattr(dictation_local.importlib.util, "find_spec", lambda name: object())
    assert dictation.engine_availability() == (True, None)

    monkeypatch.setattr(
        dictation_local.importlib.util,
        "find_spec",
        lambda name: None if name == "onnxruntime" else object(),
    )
    assert dictation.engine_availability() == (False, dictation.REASON_EXTRA_NOT_INSTALLED)


def test_find_quietest_split_locates_pause_midpoint() -> None:
    """Pause-midpoint splitter finds the silent gap inside loud audio."""
    sr = dictation.SAMPLE_RATE
    loud = np.full(sr, 0.4, dtype=np.float32)
    quiet_start, quiet_end = int(sr * 0.70), int(sr * 0.80)
    loud[quiet_start:quiet_end] = 0.0
    cut = dictation_segmenter.find_quietest_split(loud, start_ratio=0.5, end_ratio=0.95)
    assert quiet_start <= cut <= quiet_end


def test_transcribe_with_bisection_recovers_from_long_chunk_failure() -> None:
    """Overlong chunks failing in an offline model bisect recursively and join text."""
    seen_lengths: list[int] = []

    def flaky_transcribe(samples: Any) -> str:
        seen_lengths.append(len(samples))
        if len(samples) > 6000:
            raise RuntimeError("InputTooLong")
        return f"chunk({len(samples)})"

    audio = np.ones(10000, dtype=np.float32)
    result = dictation_segmenter.transcribe_with_bisection(flaky_transcribe, audio)
    parts = result.split()
    assert len(parts) >= 2
    assert seen_lengths[0] == 10000


def test_segmenter_prefill_preserves_leading_audio() -> None:
    """Prefill retains quiet chunks immediately preceding speech onset."""
    captured: list[int] = []

    def record(samples: Any) -> str:
        captured.append(len(samples))
        return "ok"

    stream = dictation_segmenter.SpeechSegmenterStream(record, prefill_chunks=2, min_speech_s=0.1)
    quiet = b"\x00" * (1600 * 2)  # 100 ms
    t = np.arange(3200, dtype=np.float32) / dictation.SAMPLE_RATE
    loud = (0.3 * np.sin(2.0 * np.pi * 440.0 * t) * 32767.0).astype(np.int16).tobytes()

    stream.feed_pcm16(quiet)
    stream.feed_pcm16(quiet)
    stream.feed_pcm16(loud)
    assert stream.finish() == "ok"
    # 2 prefill chunks (3200 samples) + 200 ms speech (3200 samples) = 6400 samples
    assert captured == [6400]


def test_multi_worker_offline_sherpa_engine_runs_in_parallel(tmp_path: Path) -> None:
    """Offline sherpa worker pool executes concurrent clips across workers."""
    barrier = threading.Barrier(2, timeout=2.0)

    class _BarrierWorker:
        def transcribe_samples(self, samples: Any) -> str:
            del samples
            barrier.wait()
            return "decoded"

    spec = dictation_local.ModelSpec(family="sherpa_whisper", model_dir=tmp_path, files={})
    engine = dictation_local._MultiWorkerOfflineSherpaEngine(
        spec, workers=[_BarrierWorker(), _BarrierWorker()]
    )
    clips = [np.zeros(400, dtype=np.float32), np.zeros(400, dtype=np.float32)]
    assert engine.transcribe_batch(clips) == ["decoded", "decoded"]


def test_detect_gguf_model_prefers_cohere_and_default_engine_is_local(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """GGUF detection prefers Cohere weights and unset engine defaults to local."""
    from omnigent.server import dictation_gguf

    (tmp_path / "whisper-tiny.gguf").touch()
    (tmp_path / "cohere-transcribe-2.0-nano-Q8_0.gguf").touch()

    spec = dictation_local.detect_model_spec(tmp_path)
    assert spec is not None
    assert spec.family == "gguf_transcribe_cpp"
    assert spec.files["gguf"].name == "cohere-transcribe-2.0-nano-Q8_0.gguf"

    # Default engine (unset OMNIGENT_DICTATION_ENGINE) resolves to adaptive local.
    assert dictation._selected_engine_name() == dictation.ENGINE_LOCAL

    fake_lib = tmp_path / "libtranscribe.so"
    fake_lib.touch()
    monkeypatch.setenv(dictation.MODEL_DIR_ENV, str(tmp_path))
    monkeypatch.setenv(dictation_gguf.TRANSCRIBE_LIBRARY_ENV, str(fake_lib))
    monkeypatch.setattr(dictation_local.importlib.util, "find_spec", lambda name: object())
    assert dictation.engine_availability() == (True, None)

    monkeypatch.delenv(dictation_gguf.TRANSCRIBE_LIBRARY_ENV, raising=False)
    monkeypatch.setattr(dictation_local, "find_transcribe_library", lambda: None)
    assert dictation.engine_availability() == (False, dictation.REASON_EXTRA_NOT_INSTALLED)
