"""GGUF engine discovery and speech segmentation tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from omnigent.server import dictation, dictation_gguf, dictation_segmenter

np = pytest.importorskip("numpy")


def test_gguf_availability(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(dictation.ENGINE_ENV, "gguf")
    monkeypatch.setenv(dictation.MODEL_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(dictation_gguf, "find_transcribe_library", lambda: None)
    assert dictation.engine_availability() == (False, dictation.REASON_EXTRA_NOT_INSTALLED)
    monkeypatch.setattr(
        dictation_gguf, "find_transcribe_library", lambda: tmp_path / "libtranscribe.so"
    )
    assert dictation.engine_availability() == (False, dictation.REASON_MODELS_MISSING)
    (tmp_path / "another.gguf").touch()
    preferred = tmp_path / "cohere-transcribe-2.0-nano-Q8_0.gguf"
    preferred.touch()
    assert dictation_gguf.find_gguf_model(tmp_path) == preferred
    assert dictation.engine_availability() == (True, None)


@pytest.mark.parametrize(
    ("mode", "supported", "expected"),
    [
        ("verbatim", False, 0),
        ("clean", False, 0),
        ("verbatim", True, 1),
        ("clean", True, 2),
        ("default", True, 0),
    ],
)
@pytest.mark.parametrize(
    ("language", "expected_language"),
    [(None, None), ("auto", None), (" AUTO ", None), ("", None), ("en", b"en"), ("zh", b"zh")],
)
def test_gguf_inference(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
    supported: bool,
    expected: int,
    language: str | None,
    expected_language: bytes | None,
) -> None:
    """Exercise the registry and session lifecycle without loading native code."""
    model = tmp_path / "model.gguf"
    model.touch()
    monkeypatch.delenv(dictation.ENGINE_ENV, raising=False)
    monkeypatch.setenv(dictation.MODEL_DIR_ENV, str(model))
    monkeypatch.setattr(dictation, "_engine", None)
    monkeypatch.setattr(
        dictation_gguf, "find_transcribe_library", lambda: tmp_path / "libtranscribe.so"
    )
    monkeypatch.setenv("OMNIGENT_DICTATION_TRANSCRIPT_MODE", mode)
    if language is None:
        monkeypatch.delenv("OMNIGENT_DICTATION_LANGUAGE", raising=False)
    else:
        monkeypatch.setenv("OMNIGENT_DICTATION_LANGUAGE", language)
    lib = Mock()
    lib.transcribe_model_supports.return_value = supported
    lib.transcribe_model_load_file.return_value = 0
    lib.transcribe_model_backend.return_value = b"cpu"
    lib.transcribe_session_init.return_value = 0
    lib.transcribe_run.return_value = 0
    lib.transcribe_full_text.return_value = b" hello "
    monkeypatch.setattr(dictation_gguf, "_bind_library", lambda path: lib)

    engine = dictation.get_engine()
    assert isinstance(engine, dictation_gguf.GgufDictationEngine)
    assert engine.transcribe_samples(np.zeros(1600)) == "hello"
    assert lib.transcribe_run.call_args.args[2] == 1600
    assert lib.transcribe_model_supports.call_args.args[1] == 11
    assert lib.transcribe_run.call_args.args[3]._obj.transcript_style == expected
    assert lib.transcribe_run.call_args.args[3]._obj.language == expected_language
    engine.close()
    engine.close()
    lib.transcribe_session_free.assert_called_once()
    lib.transcribe_model_free.assert_called_once()


def test_gguf_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dictation_gguf.os, "cpu_count", lambda: 12)
    for value in ("", "bad", "0", "-1"):
        monkeypatch.setenv("OMNIGENT_DICTATION_THREADS", value)
        assert dictation_gguf._resolve_gguf_threads() == 8
    monkeypatch.setenv("OMNIGENT_DICTATION_THREADS", "3")
    assert dictation_gguf._resolve_gguf_threads() == 3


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
